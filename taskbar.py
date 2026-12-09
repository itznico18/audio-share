"""Taskbar surfaces for Fenn Audio Share: pill (bar), hover preview, click popup.

Needs [taskbar] in plugin.toml. Works with any fenn.py version because it
tracks the taskbar state itself and sends raw protocol messages through the
`send(key, payload)` function main.py gives it (that function skips repeats).
"""
import fenn


class Taskbar:
    def __init__(self, send):
        self.send = send
        self.enabled = False  # set from Fenn's "hello" / "taskbar" messages

    def on_message(self, msg):
        """Feed it Fenn's `hello` and `taskbar` messages."""
        t = msg.get("type")
        if t == "hello":
            self.enabled = bool(msg.get("taskbar", False))
        elif t == "taskbar":
            self.enabled = bool(msg.get("on"))

    # ---- pure builders (easy to unit-test) ---------------------------------
    @staticmethod
    def bar_payload(n):
        seg = {"text": str(n) if n else "off", "icon": "headphones", "dim": not n}
        if n:
            seg["color"] = "accent"
        return {"type": "bar", "segments": [seg],
                "tooltip": f"Audio Share: {n} extra device(s)"}

    @staticmethod
    def preview_payload(sharing, names):
        if sharing and names:
            lines = [fenn.text(x, size="small", color="dim", wrap=True) for x in names]
        else:
            lines = [fenn.text("Off", size="small", color="dim")]
        return {"type": "preview", "view": fenn.column(
            [fenn.text("Audio Share", bold=True)] + lines, gap=2)}

    @staticmethod
    def popup_payload(body):
        return {"type": "popup", "title": "Audio Share",
                "view": fenn.column(list(body), gap=8, scroll=True)}

    # ---- render --------------------------------------------------------------
    def render(self, n, sharing, names, popup_body):
        """Send all three surfaces (only changed ones actually go out).
        Fenn needs preview and popup sent up front, so we always send both."""
        if not self.enabled:
            return
        self.send("bar", self.bar_payload(n))
        self.send("preview", self.preview_payload(sharing, names))
        self.send("popup", self.popup_payload(popup_body))