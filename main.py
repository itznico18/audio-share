"""Fenn Audio Share (v1.0.0): UI and state.

Needs fenn.py next to this file (only for the event loop). Views come from
fenn.py, taskbar surfaces from taskbar.py, audio from audio.py.

Threading rule: every audio call happens on the main thread (the one running
the event loop below). PortAudio/WASAPI needs that.
"""
import json
import os
import subprocess
import sys
import threading
import time

import fenn
import ui
from audio import Engine
from taskbar import Taskbar

SLIDER_W = {"page": 250, "popup": 140}

DATA_DIR = os.environ.get("FENN_DATA_DIR") or os.path.join(os.getcwd(), ".data")
CFG_PATH = os.path.join(DATA_DIR, "config.json")

app = fenn.Plugin()
_out_lock = threading.Lock()
_cache = {}
state = {
    "tile_size": None,
    "error": None,
    "default_output_index": None,
    "device_signature": None,
    "probe_error": None,
}
devs = []
pending_delays = {}
DELAY_EDIT_IDLE = 0.65


# ---- protocol output ---------------------------------------------------------
def emit(msg):
    line = json.dumps(msg, separators=(",", ":"), ensure_ascii=False)
    with _out_lock:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def emit_once(key, payload):
    """Send a surface only when it changed."""
    enc = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    if _cache.get(key) != enc:
        _cache[key] = enc
        emit(payload)


def log(message, level="info"):
    emit({"type": "log", "level": level, "message": str(message)})


# ---- config ------------------------------------------------------------------
def load_cfg():
    try:
        with open(CFG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_cfg():
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = CFG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=1)
        os.replace(tmp, CFG_PATH)
    except OSError as e:
        log(f"could not save config: {e}", "warn")


cfg = {"master": False, "devices": {}, "profiles": {}, "profile": "Custom"}
cfg.update(load_cfg())
eng = Engine(log=lambda level, msg: log(msg, level))
bar = Taskbar(emit_once)


# ---- state -------------------------------------------------------------------
def dcfg(name):
    return cfg["devices"].setdefault(name, {"on": False, "vol": 100, "delay": 0})


def device_signature(devices):
    return tuple(
        (int(d.get("index", -1)), str(d.get("name", "")),
         int(d.get("maxOutputChannels", 0)))
        for d in devices
    )


def refresh_devices():
    global devs
    try:
        default = eng.default_dev()
        scanned = eng.outputs()
        devs = scanned
        state["default_output_index"] = int(default["index"])
        state["device_signature"] = device_signature(scanned)
        state["error"] = None
    except Exception as e:
        devs = []
        state["error"] = f"Device scan failed: {e}"
        log(state["error"], "error")


def probe_output_devices():
    """Ask a fresh Python process for PortAudio's current device snapshot."""
    probe_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "device_probe.py")
    result = subprocess.run(
        [sys.executable, probe_path],
        cwd=os.path.dirname(probe_path),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=8,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        check=True,
    )
    return json.loads(result.stdout)


def auto_refresh_device_list():
    """Probe fresh device state; rebuild the active engine only on changes."""
    try:
        snapshot = probe_output_devices()
        default_index = int(snapshot["default_index"])
        scanned = snapshot["devices"]
    except Exception as e:
        message = str(e)
        if state["probe_error"] != message:
            log(f"Could not rescan output devices: {message}", "warn")
            state["probe_error"] = message
        return

    state["probe_error"] = None
    signature = device_signature(scanned)
    changed = (
        default_index != state["default_output_index"]
        or signature != state["device_signature"]
    )
    if changed:
        # PortAudio caches endpoint indices. Reinitialize only after a real
        # device/default change, then restore the enabled destinations.
        eng.rescan()
        refresh_devices()
        if state["error"]:
            return
        apply()
    draw()

def apply():
    wanted = {}
    for d in devs:
        if eng.is_default_output(d):
            continue
        c = dcfg(d["name"])
        if c["on"]:
            wanted[d["name"]] = (d, c["vol"], c["delay"])
    try:
        eng.sync(cfg["master"], wanted)
        state["error"] = None
    except Exception as e:
        state["error"] = str(e)
        log(f"audio start failed: {e}", "error")
        cfg["master"] = False
        try:
            eng.stop_all()
        except Exception:
            pass


# ---- views -------------------------------------------------------------------
def master_row():
    return ui.row([
        ui.text("Share audio", bold=True),
        ui.spacer(),
        ui.button("sync_all", label="Sync", icon="arrows-clockwise",
                  tooltip="Resync all enabled speakers"),
        ui.toggle("master", cfg["master"]),
    ], align="center")


def error_rows():
    if not state["error"]:
        return []
    return [ui.text(state["error"], size="small", color="red", wrap=True)]


def device_label(name, surface):
    if surface == "popup" and len(name) > 26:
        return name[:25] + "\u2026"
    return name


def device_cards(surface):
    w = SLIDER_W[surface]
    kids = []
    if not devs:
        kids.append(ui.text("No additional output devices found.", color="dim"))
    for i, d in enumerate(devs):
        c = dcfg(d["name"])
        sink = eng.sinks.get(d["name"])
        card = [ui.row([
            ui.text(device_label(d["name"], surface), bold=True, wrap=True,
                    tooltip=d["name"]),
            ui.spacer(),
            ui.toggle(f"tog:{i}", c["on"]),
        ], align="center")]
        if sink is not None and sink.error:
            card.append(ui.text(f"Error: {sink.error}", size="small", color="red", wrap=True))
        if c["on"]:
            card.append(ui.row([
                ui.text("Volume", size="small", color="dim"),
                ui.slider(f"vol:{i}", c["vol"], min=0, max=100, step=1, width=w),
                ui.text(f"{c['vol']}%", size="small", mono=True),
            ], gap=8, align="center"))
            card.append(ui.row([
                ui.text("Delay", size="small", color="dim"),
                ui.text_input(f"dly:{i}", value=str(c["delay"]), hint="ms",
                              width=76, live=True,
                              tooltip="Delay in milliseconds (0 to 10000)"),
                ui.text("ms", size="small", color="dim"),
            ], gap=8, align="center"))
        kids.append(ui.card(card, gap=8))

    return kids


def tile_view(n):
    """Tiles are tiny (small 44x44, wide 104x36, large 104x104): glanceable, no controls."""
    color = "accent" if n else "dim"
    label = f"{n} on" if n else "Off"
    size = state["tile_size"]
    if size == "small":
        return ui.column([
            ui.icon("headphones", size=18, color=color),
            ui.text(str(n), size="small", color=color),
        ], gap=0, align="center", justify="center")
    if size == "large":
        return ui.column([
            ui.icon("headphones", size=30, color=color),
            ui.text(label, size="title", color=color),
            ui.text("Audio Share", size="small", color="dim"),
        ], gap=2, align="center", justify="center")
    return ui.row([  # wide (default): one line
        ui.icon("headphones", size=18, color=color),
        ui.text(label, size="body", color=color),
    ], gap=8, align="center")


def draw(force=False):
    if force:
        _cache.clear()  # taskbar/theme just changed: resend every surface
    n = len(eng.sinks)
    emit_once("tile", {"type": "tile", "view": tile_view(n)})
    emit_once("active", {"type": "active", "active": n > 0})
    emit_once("page", {
        "type": "page",
        "view": ui.column(
            [master_row()] + error_rows() + device_cards("page"),
            gap=8, scroll=True),
        "actions": [{"id": "refresh", "icon": "arrows-clockwise", "tooltip": "Rescan devices"}],
    })
    names = [d["name"] for d in devs if cfg["devices"].get(d["name"], {}).get("on")]
    bar.render(n, cfg["master"], names,
               [master_row()] + error_rows() + device_cards("popup"))


# ---- events ------------------------------------------------------------------
def dev_name(id_):
    try:
        return devs[int(id_.split(":", 1)[1])]["name"]
    except Exception:
        return None


def commit_delay(name, delay):
    pending_delays.pop(name, None)
    c = dcfg(name)
    changed = c["delay"] != delay
    c["delay"] = delay
    state["error"] = None

    if changed and cfg["master"] and c["on"]:
        device = next((d for d in devs if d["name"] == name), None)
        if device is not None:
            # Reopen this sink with a ring buffer sized for the new offset.
            # The UI toggle remains on; other speakers keep playing.
            eng.restart_sink(name, device, c["vol"], delay)

    apply()
    save_cfg()
    draw()


def flush_pending_delays():
    now = time.monotonic()
    ready = [
        (name, delay)
        for name, (delay, deadline) in list(pending_delays.items())
        if now >= deadline
    ]
    for name, delay in ready:
        commit_delay(name, delay)


@app.on_message("event")
def on_event(msg):
    id_, kind, val = msg.get("id", ""), msg.get("kind"), msg.get("value")
    redraw = False
    if id_ == "sync_all":
        wanted = {}
        if cfg["master"]:
            for d in devs:
                c = dcfg(d["name"])
                if c["on"] and not eng.is_default_output(d):
                    pending_delays.pop(d["name"], None)
                    c["delay"] = 0
                    wanted[d["name"]] = (d, c["vol"], 0)
        if wanted:
            eng.restart_sinks(wanted)
        redraw = True
    elif id_ == "master":
        cfg["master"] = bool(val)
        redraw = True
    elif id_.startswith("tog:"):
        name = dev_name(id_)
        if name:
            dcfg(name)["on"] = bool(val)
            redraw = True
    elif id_.startswith("vol:"):
        name = dev_name(id_)
        if name and isinstance(val, (int, float)):
            dcfg(name)["vol"] = int(val)
            redraw = True  # keep the percentage in sync while dragging
    elif id_.startswith("dly:"):
        name = dev_name(id_)
        if not name:
            return
        try:
            delay = int(str(val).strip())
            if not 0 <= delay <= 10000:
                raise ValueError
        except (TypeError, ValueError):
            pending_delays.pop(name, None)
            if kind in ("submit", "blur", "commit"):
                state["error"] = "Delay must be a whole number from 0 to 10000 ms."
                draw()
            return
        if kind == "change":
            pending_delays[name] = (delay, time.monotonic() + DELAY_EDIT_IDLE)
            return
        if kind in ("submit", "blur", "commit"):
            commit_delay(name, delay)
            return
        return
    elif id_ == "refresh":
        eng.rescan()
        refresh_devices()
        redraw = True
    else:
        return
    apply()
    save_cfg()
    if redraw:
        draw()


@app.on_message("hello")
@app.on_message("taskbar")
@app.on_message("theme")
def on_shell(msg):
    bar.on_message(msg)
    draw(force=True)


@app.on_message("layout")
def on_layout(msg):
    if msg.get("target") == "tile":
        state["tile_size"] = msg.get("size")
        draw()


@app.on_message("page_open")
def on_page_open(_msg):
    draw()


@app.on_message("hotkey")
def on_hotkey(_msg):
    cfg["master"] = not cfg["master"]
    apply()
    save_cfg()
    draw()


@app.on_message("shutdown")
def on_shutdown(_msg):
    save_cfg()  # Fenn kills us 0.4 s later; Windows frees the audio streams itself


refresh_devices()
apply()  # resume if it was on last time
draw()
app.every(2.0, auto_refresh_device_list)
app.every(0.15, flush_pending_delays)
app.run()






