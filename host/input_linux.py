"""Injeksi mouse & keyboard di Linux lewat /dev/uinput (jalan di Wayland maupun X11).

Mouse pakai perangkat absolut (seperti tablet VM) supaya posisi kursor persis sama
dengan posisi di klien, tanpa akselerasi.
"""
import evdev
from evdev import UInput, AbsInfo, ecodes as e

ABS_MAX = 65535

# KeyboardEvent.code (browser) -> keycode Linux
_CODE_MAP = {
    "Escape": e.KEY_ESC, "Backquote": e.KEY_GRAVE, "Minus": e.KEY_MINUS, "Equal": e.KEY_EQUAL,
    "Backspace": e.KEY_BACKSPACE, "Tab": e.KEY_TAB, "BracketLeft": e.KEY_LEFTBRACE,
    "BracketRight": e.KEY_RIGHTBRACE, "Backslash": e.KEY_BACKSLASH, "CapsLock": e.KEY_CAPSLOCK,
    "Semicolon": e.KEY_SEMICOLON, "Quote": e.KEY_APOSTROPHE, "Enter": e.KEY_ENTER,
    "ShiftLeft": e.KEY_LEFTSHIFT, "ShiftRight": e.KEY_RIGHTSHIFT, "Comma": e.KEY_COMMA,
    "Period": e.KEY_DOT, "Slash": e.KEY_SLASH, "ControlLeft": e.KEY_LEFTCTRL,
    "ControlRight": e.KEY_RIGHTCTRL, "MetaLeft": e.KEY_LEFTMETA, "MetaRight": e.KEY_RIGHTMETA,
    "AltLeft": e.KEY_LEFTALT, "AltRight": e.KEY_RIGHTALT, "Space": e.KEY_SPACE,
    "ContextMenu": e.KEY_COMPOSE, "PrintScreen": e.KEY_SYSRQ, "ScrollLock": e.KEY_SCROLLLOCK,
    "Pause": e.KEY_PAUSE, "Insert": e.KEY_INSERT, "Home": e.KEY_HOME, "PageUp": e.KEY_PAGEUP,
    "Delete": e.KEY_DELETE, "End": e.KEY_END, "PageDown": e.KEY_PAGEDOWN,
    "ArrowUp": e.KEY_UP, "ArrowDown": e.KEY_DOWN, "ArrowLeft": e.KEY_LEFT, "ArrowRight": e.KEY_RIGHT,
    "NumLock": e.KEY_NUMLOCK, "NumpadDivide": e.KEY_KPSLASH, "NumpadMultiply": e.KEY_KPASTERISK,
    "NumpadSubtract": e.KEY_KPMINUS, "NumpadAdd": e.KEY_KPPLUS, "NumpadEnter": e.KEY_KPENTER,
    "NumpadDecimal": e.KEY_KPDOT, "IntlBackslash": e.KEY_102ND,
    "AudioVolumeMute": e.KEY_MUTE, "AudioVolumeDown": e.KEY_VOLUMEDOWN,
    "AudioVolumeUp": e.KEY_VOLUMEUP, "MediaPlayPause": e.KEY_PLAYPAUSE,
    "MediaTrackNext": e.KEY_NEXTSONG, "MediaTrackPrevious": e.KEY_PREVIOUSSONG,
}
for _c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
    _CODE_MAP["Key" + _c] = getattr(e, "KEY_" + _c)
for _d in range(10):
    _CODE_MAP[f"Digit{_d}"] = getattr(e, f"KEY_{_d}")
    _CODE_MAP[f"Numpad{_d}"] = getattr(e, f"KEY_KP{_d}")
for _f in range(1, 13):
    _CODE_MAP[f"F{_f}"] = getattr(e, f"KEY_F{_f}")

_BUTTONS = {0: e.BTN_LEFT, 1: e.BTN_MIDDLE, 2: e.BTN_RIGHT, 3: e.BTN_SIDE, 4: e.BTN_EXTRA}


class LinuxInput:
    def __init__(self, layout_rect, capture_rect):
        """layout_rect: (x, y, w, h) bounding box semua monitor (koordinat global).
        capture_rect: (x, y, w, h) monitor yang sedang di-stream."""
        self.layout = layout_rect
        self.capture = capture_rect
        self.mouse = UInput({
            e.EV_KEY: list(_BUTTONS.values()),
            e.EV_ABS: [(e.ABS_X, AbsInfo(0, 0, ABS_MAX, 0, 0, 0)),
                       (e.ABS_Y, AbsInfo(0, 0, ABS_MAX, 0, 0, 0))],
            e.EV_REL: [e.REL_WHEEL, e.REL_HWHEEL, e.REL_WHEEL_HI_RES, e.REL_HWHEEL_HI_RES],
        }, name="remotedesk-pointer", input_props=[])
        self.kbd = UInput({e.EV_KEY: sorted(set(_CODE_MAP.values()))}, name="remotedesk-keyboard")
        self.down_keys = set()
        self.down_btns = set()

    def move(self, nx, ny):
        nx = min(max(nx, 0.0), 1.0)
        ny = min(max(ny, 0.0), 1.0)
        cx, cy, cw, ch = self.capture
        lx, ly, lw, lh = self.layout
        gx = cx + nx * (cw - 1)
        gy = cy + ny * (ch - 1)
        ax = int((gx - lx) / max(lw - 1, 1) * ABS_MAX)
        ay = int((gy - ly) / max(lh - 1, 1) * ABS_MAX)
        self.mouse.write(e.EV_ABS, e.ABS_X, ax)
        self.mouse.write(e.EV_ABS, e.ABS_Y, ay)
        self.mouse.syn()

    def button(self, b, down):
        code = _BUTTONS.get(b)
        if code is None:
            return
        (self.down_btns.add if down else self.down_btns.discard)(code)
        self.mouse.write(e.EV_KEY, code, 1 if down else 0)
        self.mouse.syn()

    def wheel(self, dx, dy):
        # dy/dx dalam "klik" (120 = 1 notch), positif = ke bawah/kanan seperti browser
        if dy:
            self.mouse.write(e.EV_REL, e.REL_WHEEL_HI_RES, int(-dy))
            if abs(dy) >= 120:
                self.mouse.write(e.EV_REL, e.REL_WHEEL, int(-dy / 120))
        if dx:
            self.mouse.write(e.EV_REL, e.REL_HWHEEL_HI_RES, int(dx))
            if abs(dx) >= 120:
                self.mouse.write(e.EV_REL, e.REL_HWHEEL, int(dx / 120))
        self.mouse.syn()

    def key(self, code, down):
        k = _CODE_MAP.get(code)
        if k is None:
            return
        (self.down_keys.add if down else self.down_keys.discard)(k)
        self.kbd.write(e.EV_KEY, k, 1 if down else 0)
        self.kbd.syn()

    def release_all(self):
        """Lepas semua tombol yang masih ditekan (mis. saat klien putus)."""
        if getattr(self, "closed", False):
            return
        for k in list(self.down_keys):
            self.kbd.write(e.EV_KEY, k, 0)
        self.kbd.syn()
        for b in list(self.down_btns):
            self.mouse.write(e.EV_KEY, b, 0)
        self.mouse.syn()
        self.down_keys.clear()
        self.down_btns.clear()

    def close(self):
        if getattr(self, "closed", False):
            return
        self.release_all()
        self.closed = True
        self.mouse.close()
        self.kbd.close()
