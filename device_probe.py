"""Print a fresh WASAPI output-device snapshot as JSON."""
import json
import sys

import pyaudiowpatch as pyaudio

p = pyaudio.PyAudio()
try:
    api = p.get_host_api_info_by_type(pyaudio.paWASAPI)
    default_index = int(api.get("defaultOutputDevice", -1))
    devices = []
    for local_index in range(api["deviceCount"]):
        device = p.get_device_info_by_host_api_device_index(api["index"], local_index)
        if (
            device.get("maxOutputChannels", 0) > 0
            and not device.get("isLoopbackDevice")
            and int(device.get("index", -2)) != default_index
        ):
            devices.append({
                "index": int(device["index"]),
                "name": str(device["name"]),
                "maxOutputChannels": int(device.get("maxOutputChannels", 0)),
            })
    json.dump({"default_index": default_index, "devices": devices}, sys.stdout, ensure_ascii=False)
finally:
    p.terminate()
