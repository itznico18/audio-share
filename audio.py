
"""Process-excluded WASAPI capture and multi-device audio fan-out."""

import os
import sys
import threading

# flexaudio's native WASAPI backend is bundled beside this plugin. Keep it
# ahead of Fenn's shared plugin library path so a partial package install
# cannot shadow the working native module.
_VENDOR_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
if _VENDOR_DIR not in sys.path:
    sys.path.insert(0, _VENDOR_DIR)

import flexaudio
import numpy as np
import pyaudiowpatch as pyaudio


FRAMES = 512
BASE_MS = 40
MAX_DELAY_MS = 10000
DRIFT_LIMIT = 0.002
CAPTURE_RATE = 48000
CAPTURE_CHANNELS = 2
CAPTURE_CHUNK_MS = 20


def _noop(level, message):
    pass


def to_stereo(raw, channels):
    data = np.frombuffer(raw, dtype=np.int16)

    if channels <= 0:
        raise ValueError("Capture device reported no input channels")

    usable = len(data) - (len(data) % channels)

    if usable == 0:
        return np.empty((0, 2), dtype=np.int16)

    frames = data[:usable].reshape(-1, channels)

    if channels == 1:
        return np.repeat(frames, 2, axis=1)

    return frames[:, :2].copy()


class Resampler:
    """Stateful linear asynchronous resampler."""

    def __init__(self, source_rate, output_rate, channels):
        self.base_step = float(source_rate) / float(output_rate)
        self.channels = channels
        self.phase = 0.0
        self.previous = np.zeros((1, channels), dtype=np.float32)

    def process(self, frames, speed=1.0):
        if len(frames) == 0:
            return np.empty((0, self.channels), dtype=np.float32)

        step = self.base_step / speed
        data = np.concatenate((self.previous, frames), axis=0)
        block_end = len(frames)

        if self.phase >= block_end:
            count = 0
        else:
            count = max(
                0,
                int(np.ceil((block_end - self.phase) / step - 1e-12))
            )

        positions = self.phase + np.arange(count, dtype=np.float64) * step
        left = positions.astype(np.int64)
        fraction = (positions - left).astype(np.float32)[:, None]
        right = np.minimum(left + 1, block_end)

        out = data[left] * (1.0 - fraction) + data[right] * fraction

        self.phase = self.phase + count * step - block_end
        self.previous = data[-1:].copy()

        return out


class Ring:
    """Single-producer/single-consumer circular buffer."""

    def __init__(self, capacity_frames, channels):
        self.data = np.zeros((capacity_frames, channels), dtype=np.int16)
        self.capacity = capacity_frames
        self.channels = channels
        self.read_at = 0
        self.write_at = 0
        self.count = 0

    def drop_oldest(self, frames):
        frames = min(max(0, int(frames)), self.count)
        self.read_at = (self.read_at + frames) % self.capacity
        self.count -= frames

    def write(self, block):
        frames = len(block)

        if not frames:
            return

        if frames >= self.capacity:
            block = block[-self.capacity:]
            frames = self.capacity
            self.read_at = self.write_at = self.count = 0

        if self.count + frames > self.capacity:
            self.drop_oldest(self.count + frames - self.capacity)

        end = self.write_at + frames

        if end <= self.capacity:
            self.data[self.write_at:end] = block
        else:
            first = self.capacity - self.write_at
            self.data[self.write_at:] = block[:first]
            self.data[:end - self.capacity] = block[first:]

        self.write_at = end % self.capacity
        self.count += frames

    def read(self, frames):
        frames = min(int(frames), self.count)

        if frames <= 0:
            return np.empty((0, self.channels), dtype=np.int16)

        end = self.read_at + frames

        if end <= self.capacity:
            result = self.data[self.read_at:end].copy()
        else:
            first = self.capacity - self.read_at
            result = np.concatenate(
                (self.data[self.read_at:], self.data[:end - self.capacity]),
                axis=0
            )

        self.read_at = end % self.capacity
        self.count -= frames

        return result


class Sink:
    """One output endpoint."""

    def __init__(self, p, device, source_rate, volume, delay_ms, log=_noop):
        self.p = p
        self.device = device
        self.source_rate = source_rate
        self.log = log

        self.delay_ms = max(0, min(MAX_DELAY_MS, int(delay_ms)))
        self.channels = (
            2 if int(device.get("maxOutputChannels", 0)) >= 2 else 1
        )

        self.rate = source_rate
        self.gain = max(0.0, min(1.0, float(volume) / 100.0))
        self.current_gain = self.gain

        self.ready = False
        self.alive = True
        self.primed = False
        self.error = None
        self.underruns = 0

        self.lock = threading.Lock()
        self.ring = None
        self.resampler = None
        self.speed = 1.0
        self.stream = None

        self._open()

    def _target_frames(self):
        wanted = int((BASE_MS + self.delay_ms) * self.rate / 1000.0)
        return max(FRAMES, wanted)

    def _open(self):
        own_rate = int(
            self.device.get("defaultSampleRate", self.source_rate)
        )

        rates = [self.source_rate]

        if own_rate != self.source_rate:
            rates.append(own_rate)

        errors = []

        for rate in rates:
            stream = None

            try:
                self.rate = rate

                capacity = max(
                    rate * 2,
                    self._target_frames() + rate // 2
                )

                self.ring = Ring(capacity, self.channels)
                self.resampler = Resampler(
                    self.source_rate,
                    rate,
                    self.channels
                )

                stream = self.p.open(
                    format=pyaudio.paInt16,
                    channels=self.channels,
                    rate=rate,
                    output=True,
                    output_device_index=self.device["index"],
                    frames_per_buffer=FRAMES,
                    stream_callback=self._output_callback,
                    start=False,
                )

                self.stream = stream
                self.ready = True
                stream.start_stream()
                return

            except Exception as exc:
                errors.append(f"{rate} Hz: {exc}")
                self.ready = False
                self.stream = None

                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass

        self.error = "; ".join(errors) or "Could not open output stream"
        self.log("warn", f"{self.device['name']}: {self.error}")

    def push(self, stereo):
        if not self.ready or not self.alive or not len(stereo):
            return

        samples = stereo.astype(np.float32)

        if self.channels == 1:
            samples = samples.mean(axis=1, keepdims=True)

        with self.lock:
            target = self._target_frames()
            buffered = self.ring.count

        error_seconds = (buffered - target) / float(self.rate)

        desired_speed = min(
            1.0 + DRIFT_LIMIT,
            max(1.0 - DRIFT_LIMIT, 1.0 + error_seconds * 0.03)
        )

        self.speed += (desired_speed - self.speed) * 0.05

        converted = self.resampler.process(samples, self.speed)
        block = np.clip(converted, -32768, 32767).astype(np.int16)

        with self.lock:
            self.ring.write(block)

    def _output_callback(self, _in_data, frame_count, _time_info, _status):
        try:
            with self.lock:
                if (
                    not self.primed
                    and self.ring.count >= self._target_frames()
                ):
                    self.primed = True

                available = (
                    min(frame_count, self.ring.count)
                    if self.primed else 0
                )

                audio = self.ring.read(available)

            out = np.zeros((frame_count, self.channels), dtype=np.int16)

            if available:
                out[:available] = audio

                if available < frame_count:
                    self.underruns += 1
                    fade = min(
                        available,
                        max(1, int(self.rate * 0.004))
                    )

                    ramp = np.linspace(
                        1.0, 0.0, fade, dtype=np.float32
                    )[:, None]

                    out[available - fade:available] = (
                        out[available - fade:available].astype(np.float32)
                        * ramp
                    ).astype(np.int16)

            gain = np.linspace(
                self.current_gain,
                self.gain,
                frame_count,
                dtype=np.float32
            )[:, None]

            self.current_gain = self.gain

            out = np.clip(
                out.astype(np.float32) * gain,
                -32768,
                32767
            ).astype(np.int16)

            return out.tobytes(), pyaudio.paContinue

        except Exception as exc:
            self.error = str(exc)
            return (
                bytes(frame_count * self.channels * 2),
                pyaudio.paContinue
            )

    def update(self, volume, delay_ms):
        self.gain = max(0.0, min(1.0, float(volume) / 100.0))
        self.delay_ms = max(0, min(MAX_DELAY_MS, int(delay_ms)))

    def stop(self):
        self.alive = False
        self.ready = False

        stream, self.stream = self.stream, None

        if stream is not None:
            try:
                stream.stop_stream()
            except Exception:
                pass

            try:
                stream.close()
            except Exception:
                pass


class Engine:
    """System capture excluding this process plus one sink per destination."""

    def __init__(self, log=_noop):
        self.log = log
        self.p = pyaudio.PyAudio()

        self.cap = None
        self.rate = 48000
        self.channels = 2

        self.sinks = {}
        self._sinks_lock = threading.Lock()

        self._worker_stop = None
        self._worker = None
        self._capture_error = None
        self.capture_name = None

    def default_dev(self):
        """Return the current Windows default output on the WASAPI host API."""
        api = self.p.get_host_api_info_by_type(pyaudio.paWASAPI)
        index = api.get("defaultOutputDevice", -1)
        if index is None or int(index) < 0:
            raise RuntimeError("Windows has no default WASAPI output device")
        return self.p.get_device_info_by_index(int(index))

    def is_default_output(self, device):
        default_index = int(self.default_dev()["index"])
        return int(device.get("index", -2)) == default_index

    @staticmethod
    def _outputs_for(p):
        api = p.get_host_api_info_by_type(pyaudio.paWASAPI)
        default_index = int(api.get("defaultOutputDevice", -1))
        result = []

        for local_index in range(api["deviceCount"]):
            dev = p.get_device_info_by_host_api_device_index(
                api["index"],
                local_index
            )
            if (
                dev.get("maxOutputChannels", 0) > 0
                and not dev.get("isLoopbackDevice")
                and int(dev.get("index", -2)) != default_index
            ):
                result.append(dev)

        return default_index, result

    def outputs(self):
        return self._outputs_for(self.p)[1]

    def _process_audio(self, stop_event, ready_event):
        """Create, poll, and stop flexaudio on this same owning thread."""
        capture = None
        try:
            capture = flexaudio.open(
                "system",
                exclude_self=True,
                output_rate=CAPTURE_RATE,
                output_channels=CAPTURE_CHANNELS,
                chunk_ms=CAPTURE_CHUNK_MS,
            )
            self.capture_name = "WASAPI system mix (Fenn process excluded)"
            self.log("info", f"Audio Share capture: {self.capture_name}")
            ready_event.set()

            while not stop_event.is_set():
                try:
                    chunk = capture.poll_chunk()
                except BaseException as exc:
                    if not stop_event.is_set():
                        self._capture_error = exc
                        self.log("error", f"Process-excluded WASAPI capture failed: {exc}")
                        stop_event.set()
                    break

                if chunk is None:
                    stop_event.wait(0.002)
                    continue

                try:
                    samples = np.frombuffer(chunk.data, dtype="<f4")
                    usable = len(samples) - (len(samples) % CAPTURE_CHANNELS)
                    if usable == 0:
                        continue
                    stereo = np.clip(
                        samples[:usable].reshape(-1, CAPTURE_CHANNELS) * 32768.0,
                        -32768.0,
                        32767.0,
                    ).astype(np.int16)

                    with self._sinks_lock:
                        sinks = tuple(self.sinks.values())
                    for sink in sinks:
                        sink.push(stereo)
                except Exception as exc:
                    self.log("warn", f"Audio fan-out: {exc}")
        except BaseException as exc:
            self._capture_error = exc
            self.log("error", f"Could not start process-excluded WASAPI capture: {exc}")
        finally:
            ready_event.set()
            if capture is not None:
                try:
                    capture.stop()
                except BaseException as exc:
                    if not stop_event.is_set():
                        self.log("warn", f"WASAPI capture shutdown: {exc}")

    def _open_capture(self):
        """Capture system audio while excluding Fenn's own playback process."""
        stop_event = threading.Event()
        ready_event = threading.Event()
        self._capture_error = None
        worker = threading.Thread(
            target=self._process_audio,
            args=(stop_event, ready_event),
            name="audio-share-fanout",
            daemon=True,
        )
        self._worker_stop = stop_event
        self._worker = worker
        worker.start()

        if not ready_event.wait(timeout=5.0):
            stop_event.set()
            worker.join(timeout=1.0)
            self._worker_stop = None
            self._worker = None
            raise RuntimeError("Timed out opening process-excluded WASAPI capture")

        if self._capture_error is not None:
            error = self._capture_error
            stop_event.set()
            worker.join(timeout=1.0)
            self._worker_stop = None
            self._worker = None
            raise RuntimeError(f"Process-excluded WASAPI capture failed: {error}") from error

        self.rate = CAPTURE_RATE
        self.channels = CAPTURE_CHANNELS
        self.cap = True

    def _stop_capture(self):
        self.cap = None
        stop_event = self._worker_stop
        worker = self._worker
        self._worker_stop = None
        self._worker = None
        if stop_event is not None:
            stop_event.set()
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=1.0)

    def sync(self, master, wanted):
        wanted = wanted if master else {}

        with self._sinks_lock:
            removed = [
                self.sinks.pop(name)
                for name in list(self.sinks)
                if name not in wanted
            ]

        for sink in removed:
            sink.stop()

        if wanted and self.cap is None:
            self._open_capture()

        for name, (device, volume, delay_ms) in wanted.items():
            with self._sinks_lock:
                sink = self.sinks.get(name)

            if sink is not None:
                sink.update(volume, delay_ms)
                continue

            sink = Sink(
                self.p,
                device,
                self.rate,
                volume,
                delay_ms,
                self.log
            )

            with self._sinks_lock:
                self.sinks[name] = sink

        if not wanted and self.cap is not None:
            self._stop_capture()

    def restart_sink(self, name, device, volume, delay_ms):
        self.restart_sinks({name: (device, volume, delay_ms)})

    def restart_sinks(self, wanted):
        if not wanted:
            return

        with self._sinks_lock:
            old_sinks = [
                self.sinks.pop(name)
                for name in wanted
                if name in self.sinks
            ]

        for old in old_sinks:
            old.stop()

        if self.cap is None:
            self._open_capture()

        for name, (device, volume, delay_ms) in wanted.items():
            sink = Sink(
                self.p,
                device,
                self.rate,
                volume,
                delay_ms,
                self.log
            )
            with self._sinks_lock:
                self.sinks[name] = sink

    def rescan(self):
        self.stop_all()
        self.p.terminate()
        self.p = pyaudio.PyAudio()

    def stop_all(self):
        self.sync(False, {})

    def close(self):
        self.stop_all()
        self.p.terminate()
