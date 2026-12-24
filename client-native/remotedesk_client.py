#!/usr/bin/env python3
"""RemoteDesk - aplikasi klien native (tanpa browser).

Jendela SDL2 sendiri, video H.264 di-decode ffmpeg (GPU lewat D3D11 kalau bisa, kalau tidak CPU), suara Opus.
Di Windows dibangun jadi satu exe portable: tanpa install, tanpa admin.

Seret file ke jendela = kirim ke PC rumah. Pintasan (selain ini, semua tombol dikirim ke PC rumah):
  Ctrl+Alt+Shift+F  layar penuh          Ctrl+Alt+Shift+Q  ganti kualitas
  Ctrl+Alt+Shift+L  kunci PC rumah       Ctrl+Alt+Shift+A  suara hidup/mati
  Ctrl+Alt+End      Ctrl+Alt+Del di PC rumah
  Ctrl+Alt+Shift+K  tombol Windows/Alt+Tab untuk PC rumah atau PC ini
"""
import argparse
import asyncio
import configparser
import ctypes
import json
import os
import queue
import sys
import threading
import time
import urllib.request
from pathlib import Path

import aiohttp
import av
import sdl2 as S
from sdl2 import sdlttf as T

APP = "RemoteDesk"
AUTHOR = "Maulana Royyan Tsubaisa"
IS_WIN = sys.platform == "win32"
HERE = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
DATA = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".config") / "RemoteDesk"
SAVED = DATA / "client.json"
PRESETS = ["hemat", "hd", "jernih"]


# ---------------- pengaturan & alamat ----------------
def load_ini():
    """RemoteDesk.ini di folder yang sama (format sama dengan klien lama): url=, topic=, ntfy_server="""
    cp = configparser.ConfigParser(interpolation=None)
    try:
        cp.read(HERE / "RemoteDesk.ini", encoding="utf-8-sig")
        return {k: v.strip() for k, v in cp["remotedesk"].items()}
    except Exception:
        return {}


def load_saved():
    try:
        return json.loads(SAVED.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_saved(d):
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        SAVED.write_text(json.dumps(d, indent=2), encoding="utf-8")
        if not IS_WIN:
            os.chmod(SAVED, 0o600)
    except OSError:
        pass


def resolve_address(addr, ntfy="ntfy.sh"):
    """Alamat (https://... atau 192.168.x.x:8765) dipakai langsung; topik rd-... dicari alamat terbarunya di ntfy."""
    addr = addr.strip().rstrip("/")
    if not addr:
        raise ValueError("Alamat masih kosong.")
    if addr.startswith("rd-") and "." not in addr:
        try:
            with urllib.request.urlopen(f"https://{ntfy}/{addr}/raw?poll=1&since=latest", timeout=10) as r:
                lines = [x.strip() for x in r.read().decode().splitlines() if x.strip()]
        except Exception as ex:
            raise ValueError(f"Alamat PC rumah tidak bisa diambil: {ex}")
        if not lines or not lines[-1].startswith("https://"):
            raise ValueError("Belum ada alamat dari PC rumah. Pastikan PC rumah menyala.")
        return lines[-1].rstrip("/")
    if "://" not in addr:
        local = addr.split(":")[0].replace(".", "").isdigit() or addr.startswith("localhost")
        addr = ("http://" if local else "https://") + addr
    return addr


def ask_login(addr, pw, remember, error=""):
    """Jendela login kecil. Hasil: (alamat, password, ingat) atau None kalau ditutup."""
    import tkinter as tk
    root = tk.Tk()
    root.title(APP)
    root.resizable(False, False)
    out = []
    f = tk.Frame(root, padx=20, pady=16)
    f.pack()
    tk.Label(f, text="Alamat atau topik PC rumah").pack(anchor="w")
    e_addr = tk.Entry(f, width=46)
    e_addr.insert(0, addr)
    e_addr.pack(pady=(2, 10))
    tk.Label(f, text="Password").pack(anchor="w")
    e_pw = tk.Entry(f, width=46, show="•")
    e_pw.insert(0, pw)
    e_pw.pack(pady=(2, 8))
    keep = tk.BooleanVar(value=remember)
    tk.Checkbutton(f, text="Ingat di komputer ini", variable=keep).pack(anchor="w")
    tk.Label(f, text=error, fg="#c0392b", wraplength=330, justify="left").pack(anchor="w", pady=(4, 6))

    def ok(_=None):
        out.append((e_addr.get().strip(), e_pw.get().strip(), keep.get()))
        root.destroy()
    tk.Button(f, text="Sambungkan", command=ok, width=18, default="active").pack()
    tk.Label(f, text=f"Dibuat oleh {AUTHOR}", fg="#777").pack(pady=(10, 0))
    root.bind("<Return>", ok)
    root.bind("<Escape>", lambda _: root.destroy())
    (e_pw if addr else e_addr).focus_set()
    root.update_idletasks()
    root.geometry(f"+{(root.winfo_screenwidth() - root.winfo_width()) // 2}+{(root.winfo_screenheight() - root.winfo_height()) // 3}")
    root.attributes("-topmost", True)
    root.after(300, lambda: root.attributes("-topmost", False))
    root.mainloop()
    return out[0] if out else None


# ---------------- video ----------------
def has_sps(au):
    i = au.find(b"\x00\x00\x01")
    while 0 <= i < len(au) - 3:
        if au[i + 3] & 0x1F == 7:
            return True
        i = au.find(b"\x00\x00\x01", i + 3)
    return False


class VideoDecoder:
    """Decode di thread sendiri. Hanya frame terbaru yang disimpan, jadi gambar tidak pernah menumpuk."""

    def __init__(self, want_key, on_error, force_cpu=False):
        self.q = queue.Queue()
        self.want_key, self.on_error = want_key, on_error
        self.lock = threading.Lock()
        self.frame = None
        self.decoded = 0
        self.wait_key = True
        self.hw_failed = force_cpu or not IS_WIN
        self.kind = "-"
        self.ctx = None
        threading.Thread(target=self._run, daemon=True).start()

    def push(self, data, key):
        if self.q.qsize() > 30 and not key:   # jaringan/CPU tertinggal: loncat ke keyframe berikutnya
            self.reset()
            return
        self.q.put((data, key))

    def reset(self):
        self.q.put(None)

    def take(self):
        with self.lock:
            f, self.frame = self.frame, None
            return f

    def _open(self):
        if not self.hw_failed:
            try:
                from av.codec.hwaccel import HWAccel
                self.ctx = av.CodecContext.create("h264", "r", hwaccel=HWAccel("d3d11va", allow_software_fallback=False))
                self.kind = "GPU"
            except Exception as ex:
                self.on_error(f"decoder GPU tidak tersedia: {ex}")
                self.hw_failed = True
        if self.hw_failed:
            self.ctx = av.CodecContext.create("h264", "r")
            self.ctx.thread_type = "SLICE"   # FRAME menambah jeda beberapa frame
            self.ctx.thread_count = min(os.cpu_count() or 2, 8)
            self.kind = "CPU"
        self.ctx.flags |= 0x80000   # AV_CODEC_FLAG_LOW_DELAY

    def _run(self):
        while True:
            item = self.q.get()
            if item is None:
                while not self.q.empty():
                    self.q.get_nowait()
                self.ctx, self.wait_key = None, True
                self.want_key()
                continue
            data, key = item
            if self.wait_key:
                if not key or not has_sps(data):
                    continue
                self.wait_key = False
            try:
                if self.ctx is None:
                    self._open()
                for fr in self.ctx.decode(av.Packet(data)):
                    if fr.format.name not in ("yuv420p", "yuvj420p", "nv12"):
                        fr = fr.reformat(format="yuv420p")
                    with self.lock:
                        self.frame = fr
                    self.decoded += 1
            except Exception as ex:
                self.on_error(f"decode {self.kind}: {type(ex).__name__}: {ex}")
                if self.kind == "GPU":
                    self.hw_failed = True
                self.ctx, self.wait_key = None, True
                self.want_key()


# ---------------- suara ----------------
class Audio:
    MAX_QUEUE = 48000 * 4 * 150 // 1000   # 150 ms

    def __init__(self):
        self.dev = 0
        self.ctx = None
        self.on = True

    def push(self, data):
        if not self.on:
            return
        try:
            if self.ctx is None:
                self.ctx = av.CodecContext.create("opus", "r")
                self.ctx.sample_rate = 48000
                self.ctx.layout = "stereo"
                self.res = av.AudioResampler(format="s16", layout="stereo", rate=48000)
                want = S.SDL_AudioSpec(48000, S.AUDIO_S16SYS, 2, 480)
                self.dev = S.SDL_OpenAudioDevice(None, 0, want, None, 0)
                S.SDL_PauseAudioDevice(self.dev, 0)
            if not self.dev:
                return
            for fr in self.ctx.decode(av.Packet(data)):
                for o in self.res.resample(fr):
                    pcm = bytes(o.planes[0])[:o.samples * 4]
                    if S.SDL_GetQueuedAudioSize(self.dev) > self.MAX_QUEUE:
                        S.SDL_ClearQueuedAudio(self.dev)
                    S.SDL_QueueAudio(self.dev, pcm, len(pcm))
        except Exception:
            self.ctx = None


# ---------------- jaringan ----------------
def explain(ex):
    if isinstance(ex, aiohttp.ClientConnectorDNSError):
        return "Alamatnya tidak ditemukan. Mungkin baru dibuat atau sudah berganti, dicoba lagi otomatis."
    if isinstance(ex, aiohttp.ClientConnectorCertificateError):
        return f"Sertifikat keamanan ditolak: {ex}"
    if isinstance(ex, (aiohttp.ClientConnectorError, asyncio.TimeoutError)):
        return "PC rumah tidak menjawab. Pastikan PC-nya menyala dan tersambung internet."
    if isinstance(ex, aiohttp.WSServerHandshakeError):
        return f"PC rumah menolak sambungan (kode {ex.status})." + (
            " Tunnel aktif tapi RemoteDesk di PC rumah tidak jalan." if ex.status >= 500 else "")
    return f"{type(ex).__name__}: {ex}"


class Net:
    """WebSocket ke host di thread asyncio sendiri. Kejadian untuk jendela lewat self.events."""

    def __init__(self, url, pw, video, audio, resolve=None):
        self.resolve = resolve   # alamat quick tunnel berganti tiap host restart: cari ulang saat putus
        self.url, self.pw, self.video, self.audio = url, pw, video, audio
        self.events = queue.Queue()
        self.bytes = self.vbytes = 0
        self.ws = self.session = None
        self.n_video = 0         # paket video yang sudah sampai, dilaporkan ke host (lihat host/flow.py)
        self.ack_timer = None
        self.t_ack = 0
        self.tok = ""
        self.closed = False
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self._thread, daemon=True).start()

    def _thread(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._main())

    def send(self, **m):
        ws = self.ws
        if ws is not None and not ws.closed:
            self.loop.call_soon_threadsafe(self._send, ws, json.dumps(m))

    def _ack(self, ws):
        """Lapor paling sering tiap 15 ms; yang terakhir selalu ikut terlapor."""
        if self.ack_timer:
            return
        wait = self.t_ack + 0.015 - self.loop.time()

        def go():
            self.ack_timer, self.t_ack = None, self.loop.time()
            if not ws.closed:
                self._send(ws, f'{{"t":"ack","n":{self.n_video}}}')
        if wait > 0:
            self.ack_timer = self.loop.call_later(wait, go)
        else:
            go()

    def _send(self, ws, s):
        t = self.loop.create_task(ws.send_str(s))
        t.add_done_callback(lambda t: t.cancelled() or t.exception())

    def close(self):
        self.closed = True
        ws = self.ws
        if ws is not None:
            try:
                asyncio.run_coroutine_threadsafe(ws.close(), self.loop).result(2)
            except Exception:
                pass

    def upload(self, path):
        asyncio.run_coroutine_threadsafe(self._upload(Path(path)), self.loop)

    async def _upload(self, path):
        """Kirim file ke folder unduhan PC rumah, per potongan 4 MB."""
        try:
            total, off, uid = path.stat().st_size, 0, os.urandom(8).hex()
            with open(path, "rb") as f:
                while True:
                    part = await self.loop.run_in_executor(None, f.read, 4 << 20)
                    q = {"id": uid, "name": path.name, "off": str(off), "total": str(total)}
                    async with self.session.post(self.url + "/api/upload", params=q, data=part,
                                                 headers={"X-Token": self.tok}) as r:
                        r.raise_for_status()
                        done = (await r.json()).get("done")
                    off += len(part)
                    pct = 100 * off // max(total, 1)
                    self.events.put({"t": "say", "v": f"mengirim {path.name}: {pct}%"})
                    if done:
                        break
                    if not part or off >= total:
                        raise ValueError("ukuran file berubah saat dikirim")
            self.events.put({"t": "say", "v": f"{path.name} terkirim ke PC rumah"})
        except Exception as ex:
            self.events.put({"t": "say", "v": f"⚠️ {path.name} gagal dikirim: {ex or type(ex).__name__}"})

    async def _main(self):
        wait = 1
        async with aiohttp.ClientSession(trust_env=True) as s:
            self.session = s
            while not self.closed:
                try:
                    async with s.ws_connect(self.url.replace("http", "ws", 1) + "/ws", max_msg_size=0,
                                            heartbeat=20, timeout=aiohttp.ClientWSTimeout(ws_close=3)) as ws:
                        self.n_video = 0
                        await ws.send_str(json.dumps({"t": "auth", "pw": self.pw, "audio": self.audio.on}))
                        async for msg in ws:
                            if msg.type == aiohttp.WSMsgType.BINARY:
                                d = msg.data
                                self.bytes += len(d)
                                if d[0] == 1:
                                    self.vbytes += len(d)
                                    self.n_video += 1
                                    self._ack(ws)
                                    self.video.push(d[2:], d[1] == 1)
                                elif d[0] == 2:
                                    self.audio.push(d[2:])
                            elif msg.type == aiohttp.WSMsgType.TEXT:
                                m = json.loads(msg.data)
                                if m.get("t") == "auth":
                                    if not m.get("ok"):
                                        self.events.put({"t": "badpw"})
                                        return
                                    self.ws, self.tok, wait = ws, m.get("tok", ""), 1
                                self.events.put(m)
                    err = "koneksi ditutup"
                except Exception as ex:
                    err = explain(ex)
                self.ws = None
                if self.closed:
                    return
                self.events.put({"t": "down", "v": err})
                await asyncio.sleep(wait)
                wait = min(wait * 2, 8)
                if self.resolve:
                    try:
                        self.url = await self.loop.run_in_executor(None, self.resolve)
                    except Exception:
                        pass


# ---------------- keyboard: scancode SDL -> KeyboardEvent.code (yang dipahami host) ----------------
def _keymap():
    m = {getattr(S, f"SDL_SCANCODE_{c}"): f"Key{c}" for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"}
    m.update({getattr(S, f"SDL_SCANCODE_{c}"): f"Digit{c}" for c in "0123456789"})
    m.update({getattr(S, f"SDL_SCANCODE_F{i}"): f"F{i}" for i in range(1, 25)})
    m.update({getattr(S, f"SDL_SCANCODE_KP_{c}"): f"Numpad{c}" for c in "0123456789"})
    names = {
        "ESCAPE": "Escape", "MINUS": "Minus", "EQUALS": "Equal", "BACKSPACE": "Backspace", "TAB": "Tab",
        "LEFTBRACKET": "BracketLeft", "RIGHTBRACKET": "BracketRight", "RETURN": "Enter", "LCTRL": "ControlLeft",
        "SEMICOLON": "Semicolon", "APOSTROPHE": "Quote", "GRAVE": "Backquote", "LSHIFT": "ShiftLeft",
        "BACKSLASH": "Backslash", "NONUSHASH": "Backslash", "COMMA": "Comma", "PERIOD": "Period", "SLASH": "Slash",
        "RSHIFT": "ShiftRight", "LALT": "AltLeft", "SPACE": "Space", "CAPSLOCK": "CapsLock",
        "SCROLLLOCK": "ScrollLock", "NONUSBACKSLASH": "IntlBackslash", "RCTRL": "ControlRight",
        "PRINTSCREEN": "PrintScreen", "RALT": "AltRight", "NUMLOCKCLEAR": "NumLock", "HOME": "Home",
        "UP": "ArrowUp", "PAGEUP": "PageUp", "LEFT": "ArrowLeft", "RIGHT": "ArrowRight", "END": "End",
        "DOWN": "ArrowDown", "PAGEDOWN": "PageDown", "INSERT": "Insert", "DELETE": "Delete", "LGUI": "MetaLeft",
        "RGUI": "MetaRight", "APPLICATION": "ContextMenu", "PAUSE": "Pause", "KP_MULTIPLY": "NumpadMultiply",
        "KP_MINUS": "NumpadSubtract", "KP_PLUS": "NumpadAdd", "KP_PERIOD": "NumpadDecimal", "KP_ENTER": "NumpadEnter",
        "KP_DIVIDE": "NumpadDivide", "MUTE": "AudioVolumeMute", "VOLUMEDOWN": "AudioVolumeDown",
        "VOLUMEUP": "AudioVolumeUp", "AUDIONEXT": "MediaTrackNext", "AUDIOPREV": "MediaTrackPrevious",
        "AUDIOSTOP": "MediaStop", "AUDIOPLAY": "MediaPlayPause",
    }
    m.update({getattr(S, f"SDL_SCANCODE_{k}"): v for k, v in names.items()})
    return m


BUTTONS = {S.SDL_BUTTON_LEFT: 0, S.SDL_BUTTON_MIDDLE: 1, S.SDL_BUTTON_RIGHT: 2, S.SDL_BUTTON_X1: 3, S.SDL_BUTTON_X2: 4}


# ---------------- menu jendela (Windows) ----------------
MENU = [
    ("Tampilan", [("full", "Layar penuh\tCtrl+Alt+Shift+F")]),
    ("Kualitas", [("q:hemat", "Hemat 720p · 30 fps"), ("q:hd", "HD 1080p · 60 fps"),
                  ("q:jernih", "Jernih (ukuran asli) · 60 fps")]),
    ("PC rumah", [("lock", "Kunci layar\tCtrl+Alt+Shift+L"), ("sas", "Kirim Ctrl+Alt+Del\tCtrl+Alt+End"),
                  ("audio", "Suara\tCtrl+Alt+Shift+A"),
                  ("grab", "Tombol Windows && Alt+Tab ke PC rumah\tCtrl+Alt+Shift+K")]),
    ("Bantuan", [("about", "Tentang RemoteDesk")]),
]


class WinMsg(ctypes.Structure):
    """SDL_SysWMmsg versi Windows 64-bit (definisi di pysdl2 salah ukuran untuk wParam)."""
    _fields_ = [("ver", ctypes.c_uint8 * 3), ("subsystem", ctypes.c_int), ("hwnd", ctypes.c_void_p),
                ("msg", ctypes.c_uint), ("wParam", ctypes.c_size_t), ("lParam", ctypes.c_ssize_t)]


class MenuBar:
    def __init__(self, win):
        from sdl2 import syswm
        info = syswm.SDL_SysWMinfo()
        S.SDL_GetVersion(info.version)
        if not syswm.SDL_GetWindowWMInfo(win, info):
            raise RuntimeError("menu: " + S.SDL_GetError().decode())
        self.u = u = ctypes.WinDLL("user32", use_last_error=True)
        P, U, Z, W = ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_wchar_p
        u.CreateMenu.restype = u.CreatePopupMenu.restype = P
        u.AppendMenuW.argtypes = [P, U, Z, W]
        u.SetMenu.argtypes = [P, P]
        u.CheckMenuItem.argtypes = [P, U, U]
        self.hwnd = info.info.win.window
        self.bar = u.CreateMenu()
        self.ids = {}
        for name, items in MENU:
            sub = u.CreatePopupMenu()
            for act, text in items:
                self.ids[len(self.ids) + 1] = act
                u.AppendMenuW(sub, 0, len(self.ids), text)
            u.AppendMenuW(self.bar, 0x10, sub, name)   # MF_POPUP
        self.show(True)
        S.SDL_EventState(S.SDL_SYSWMEVENT, S.SDL_ENABLE)

    def show(self, on):
        self.u.SetMenu(self.hwnd, self.bar if on else None)

    def check(self, state):
        for i, act in self.ids.items():
            self.u.CheckMenuItem(self.bar, i, 8 if state.get(act) else 0)

    def action(self, e):
        m = ctypes.cast(e.syswm.msg, ctypes.POINTER(WinMsg)).contents
        if m.msg == 0x0111 and m.wParam >> 16 == 0:   # WM_COMMAND dari menu
            return self.ids.get(m.wParam & 0xFFFF)
        return None


# ---------------- jendela ----------------
class Window:
    def __init__(self, url, pw, args, resolve=None, on_auth=None):
        self.on_auth = on_auth
        self.args = args
        self.notes = []
        self.video = VideoDecoder(lambda: self.net.send(t="kf"), self.report, args.cpu)
        self.audio = Audio()
        self.audio.on = not args.no_audio
        self.keymap = _keymap()
        self.held = set()
        self.grab = True
        self.focus = False
        self.hello = {}
        self.rtt = 0
        self.clip = None
        self.status = "menyambungkan..."
        self.status_until = 0
        self.stat = self.last_down = ""
        self.shown = None
        self.pic_at = 0
        self.tex = None
        self.tex_key = None
        self.fps_log = []
        self.luma = None
        self.blind = 0
        self.pending_move = None
        self.last_move = 0
        self.got = 0

        S.SDL_SetHint(S.SDL_HINT_GRAB_KEYBOARD, b"1")
        S.SDL_SetHint(S.SDL_HINT_MOUSE_FOCUS_CLICKTHROUGH, b"1")
        S.SDL_SetHint(S.SDL_HINT_RENDER_SCALE_QUALITY, b"1")
        S.SDL_SetHint(S.SDL_HINT_WINDOWS_DPI_AWARENESS, b"permonitorv2")
        S.SDL_SetHint(S.SDL_HINT_VIDEO_ALLOW_SCREENSAVER, b"1")
        S.SDL_SetHint(b"SDL_WINDOWS_NO_CLOSE_ON_ALT_F4", b"1")   # Alt+F4 untuk PC rumah
        if S.SDL_Init(S.SDL_INIT_VIDEO) != 0:
            raise RuntimeError("SDL: " + S.SDL_GetError().decode())
        S.SDL_InitSubSystem(S.SDL_INIT_AUDIO)   # tanpa kartu suara: tetap jalan
        # muat di layar kecil (mis. laptop 1366x768) termasuk judul jendela, menu, dan taskbar
        area = S.SDL_Rect()
        w, h = 1280, 720
        if S.SDL_GetDisplayUsableBounds(0, area) == 0 and area.w > 0:
            k = min(1.0, (area.w - 40) / w, (area.h - 90) / h)
            w, h = int(w * k), int(h * k)
        self.win = S.SDL_CreateWindow(APP.encode(), S.SDL_WINDOWPOS_CENTERED, S.SDL_WINDOWPOS_CENTERED, w, h,
                                      S.SDL_WINDOW_RESIZABLE | S.SDL_WINDOW_ALLOW_HIGHDPI)
        if not self.win:
            raise RuntimeError("Jendela gagal dibuat: " + S.SDL_GetError().decode())
        self.ren = (S.SDL_CreateRenderer(self.win, -1, S.SDL_RENDERER_ACCELERATED)
                    or S.SDL_CreateRenderer(self.win, -1, S.SDL_RENDERER_SOFTWARE))
        if not self.ren:
            raise RuntimeError("Renderer gagal dibuat: " + S.SDL_GetError().decode())
        S.SDL_StopTextInput()
        self.menu = None
        if IS_WIN:
            try:
                self.menu = MenuBar(self.win)
            except Exception as ex:
                self.report(f"menu gagal: {ex}")
        self.font = self.open_font()
        self.net = Net(url, pw, self.video, self.audio, resolve)

    def report(self, v):
        """Catatan masalah: masuk ke host.log di PC rumah supaya gampang ditelusuri."""
        if v not in self.notes:
            self.notes.append(v)
            net = getattr(self, "net", None)
            if net:
                net.send(t="dbg", v="aplikasi: " + v)

    def say(self, text, secs=4):
        self.status, self.status_until = text, time.monotonic() + secs
        self.title()

    def title(self, fps=None, mbps=0):
        if fps is not None:
            self.stat = f"{fps} fps · {mbps:.1f} Mb/s · {self.rtt:.0f} ms · {self.hello.get('encoder', '-')} → {self.video.kind}"
        parts = [self.hello.get("host") or APP]
        if self.status and (time.monotonic() < self.status_until or not self.net_up()):
            parts.append(self.status)
        elif getattr(self, "stat", ""):
            parts.append(self.stat)
        S.SDL_SetWindowTitle(self.win, " — ".join(parts).encode())

    def net_up(self):
        return self.net.ws is not None

    # ---- gambar ----
    def rect(self):
        w, h = ctypes.c_int(), ctypes.c_int()
        S.SDL_GetRendererOutputSize(self.ren, w, h)
        vw, vh = self.tex_key[1:] if self.tex_key else (16, 9)
        k = min(w.value / vw, h.value / vh)
        rw, rh = max(int(vw * k), 1), max(int(vh * k), 1)
        return (w.value - rw) // 2, (h.value - rh) // 2, rw, rh

    def upload(self, fr):
        nv = fr.format.name == "nv12"
        key = (nv, fr.width, fr.height)
        if key != self.tex_key:
            if self.tex:
                S.SDL_DestroyTexture(self.tex)
            self.tex = S.SDL_CreateTexture(self.ren, S.SDL_PIXELFORMAT_NV12 if nv else S.SDL_PIXELFORMAT_IYUV,
                                           S.SDL_TEXTUREACCESS_STREAMING, fr.width, fr.height)
            self.tex_key = key
        p = [bytes(x) for x in fr.planes]
        ptr = [ctypes.cast(ctypes.c_char_p(x), ctypes.POINTER(ctypes.c_ubyte)) for x in p]
        if nv:
            rc = S.SDL_UpdateNVTexture(self.tex, None, ptr[0], fr.planes[0].line_size, ptr[1], fr.planes[1].line_size)
        else:
            rc = S.SDL_UpdateYUVTexture(self.tex, None, ptr[0], fr.planes[0].line_size, ptr[1], fr.planes[1].line_size,
                                        ptr[2], fr.planes[2].line_size)
        if rc != 0:
            self.report("gambar gagal ditampilkan: " + S.SDL_GetError().decode())

    def draw(self):
        S.SDL_SetRenderDrawColor(self.ren, 0, 0, 0, 255)
        S.SDL_RenderClear(self.ren)
        if self.tex:
            S.SDL_RenderCopy(self.ren, self.tex, None, S.SDL_Rect(*self.rect()))
        self.shown = self.message()
        if self.shown:
            self.draw_text(self.shown)
        S.SDL_RenderPresent(self.ren)

    @staticmethod
    def open_font():
        """Huruf bawaan sistem; tanpa huruf, status tetap ada di judul jendela."""
        win = os.environ.get("WINDIR", r"C:\Windows")
        if T.TTF_Init() == 0:
            for f in (win + r"\Fonts\segoeui.ttf", win + r"\Fonts\arial.ttf",
                      "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
                if os.path.exists(f):
                    font = T.TTF_OpenFont(f.encode(), 22)
                    if font:
                        return font
        return None

    def message(self):
        """Tulisan di tengah layar selama belum ada gambar, supaya layar gelap selalu ada penjelasannya."""
        if not self.net_up():
            return "Menyambungkan ke PC rumah..." + (f"\n{self.last_down}" if self.last_down else "")
        if time.monotonic() - self.pic_at < 3:
            return None
        if self.got > 20000:
            return f"Video masuk ({self.got * 8 / 1e6:.1f} Mb/s) tapi belum bisa ditampilkan.\nMencoba cara lain..."
        if self.pic_at:
            return None   # layar diam: gambar terakhir tetap benar
        return "Tersambung. Menunggu gambar dari PC rumah..."

    def draw_text(self, text):
        if not self.font:
            return
        surf = T.TTF_RenderUTF8_Blended_Wrapped(self.font, text.encode(), S.SDL_Color(235, 235, 235, 255), 900)
        if not surf:
            return
        tex = S.SDL_CreateTextureFromSurface(self.ren, surf)
        w, h = surf.contents.w, surf.contents.h
        S.SDL_FreeSurface(surf)
        ow, oh = ctypes.c_int(), ctypes.c_int()
        S.SDL_GetRendererOutputSize(self.ren, ow, oh)
        x, y = (ow.value - w) // 2, (oh.value - h) // 2
        S.SDL_SetRenderDrawColor(self.ren, 20, 20, 24, 255)
        S.SDL_RenderFillRect(self.ren, S.SDL_Rect(x - 20, y - 14, w + 40, h + 28))
        S.SDL_RenderCopy(self.ren, tex, None, S.SDL_Rect(x, y, w, h))
        S.SDL_DestroyTexture(tex)

    def brightness(self):
        """Rata-rata terang gambar yang benar-benar ada di jendela (dibaca balik dari renderer)."""
        S.SDL_RenderClear(self.ren)
        S.SDL_RenderCopy(self.ren, self.tex, None, S.SDL_Rect(*self.rect()))
        x, y, w, h = self.rect()
        buf = (ctypes.c_ubyte * (w * h * 4))()
        if S.SDL_RenderReadPixels(self.ren, S.SDL_Rect(x, y, w, h), S.SDL_PIXELFORMAT_ARGB8888, buf, w * 4) != 0:
            return None, None
        raw = bytes(buf)
        sample = [raw[i] + raw[i + 1] + raw[i + 2] for i in range(0, len(raw) - 4, 4 * 97)]
        return round(sum(sample) / len(sample) / 3), (raw, w, h)

    # ---- input ----
    def norm(self, x, y):
        ww, wh, pw, ph = (ctypes.c_int() for _ in range(4))
        S.SDL_GetWindowSize(self.win, ww, wh)
        S.SDL_GetRendererOutputSize(self.ren, pw, ph)
        rx, ry, rw, rh = self.rect()
        nx = (x * pw.value / max(ww.value, 1) - rx) / rw
        ny = (y * ph.value / max(wh.value, 1) - ry) / rh
        return round(min(max(nx, 0), 1), 5), round(min(max(ny, 0), 1), 5)

    def flush_move(self):
        if self.pending_move and time.monotonic() - self.last_move >= 0.004:
            x, y = self.norm(*self.pending_move)
            self.net.send(t="m", x=x, y=y)
            self.pending_move, self.last_move = None, time.monotonic()

    def release(self):
        for c in list(self.held):
            self.net.send(t="k", c=c, d=0)
        self.held.clear()
        self.net.send(t="rel")

    def set_grab(self):
        S.SDL_SetWindowKeyboardGrab(self.win, S.SDL_TRUE if self.grab and self.focus else S.SDL_FALSE)

    def shortcut(self, sc, mod):
        ctrl_alt = mod & S.KMOD_CTRL and mod & S.KMOD_ALT
        if ctrl_alt and sc == S.SDL_SCANCODE_END:
            self.release()
            self.act("sas")
            return True
        if not (ctrl_alt and mod & S.KMOD_SHIFT):
            return False
        act = {S.SDL_SCANCODE_F: "full", S.SDL_SCANCODE_L: "lock", S.SDL_SCANCODE_A: "audio",
               S.SDL_SCANCODE_K: "grab", S.SDL_SCANCODE_Q: "next"}.get(sc)
        if act:
            self.release()
            self.act(act)
        return bool(act)

    def act(self, a):
        if a == "full":
            full = bool(S.SDL_GetWindowFlags(self.win) & S.SDL_WINDOW_FULLSCREEN)
            if self.menu and not full:
                self.menu.show(False)
            S.SDL_SetWindowFullscreen(self.win, 0 if full else S.SDL_WINDOW_FULLSCREEN_DESKTOP)
            if self.menu and full:
                self.menu.show(True)
            if not full:
                self.say("Ctrl+Alt+Shift+F untuk keluar dari layar penuh")
        elif a in ("lock", "sas"):
            self.net.send(t=a)
        elif a == "audio":
            self.audio.on = not self.audio.on
            self.net.send(t="audio", on=self.audio.on)
            self.say("suara " + ("hidup" if self.audio.on else "mati"))
        elif a == "about":
            S.SDL_SetWindowKeyboardGrab(self.win, S.SDL_FALSE)
            S.SDL_ShowSimpleMessageBox(S.SDL_MESSAGEBOX_INFORMATION, b"Tentang RemoteDesk",
                                       f"RemoteDesk\nDibuat oleh {AUTHOR}\n\nLisensi MIT".encode(), self.win)
            self.set_grab()
        elif a == "grab":
            self.grab = not self.grab
            self.set_grab()
            self.say("tombol Windows & Alt+Tab untuk " + ("PC rumah" if self.grab else "PC ini"))
        elif a == "next" or a.startswith("q:"):
            cur = self.hello.get("preset")
            p = a[2:] if a != "next" else PRESETS[(PRESETS.index(cur) + 1) % 3] if cur in PRESETS else "hemat"
            self.net.send(t="preset", v=p)
            self.say("kualitas: " + p)
        self.sync_menu()

    def sync_menu(self):
        if self.menu:
            self.menu.check({"audio": self.audio.on, "grab": self.grab, "q:" + str(self.hello.get("preset")): True})

    def send_clipboard(self):
        if S.SDL_HasClipboardText():
            p = S.SDL_GetClipboardText()
            text = p.decode("utf-8", "replace") if isinstance(p, bytes) else ""
            text = text.replace("\r\n", "\n")
            if text and text != self.clip:
                if len(json.dumps(text)) > 1_000_000:   # batas pesan host 1 MB: lebih dari itu sambungan diputus
                    self.say("⚠️ teks terlalu besar untuk clipboard, kirim sebagai file")
                elif self.clip is not None:   # isi clipboard sebelum aplikasi dibuka tidak dikirim diam-diam
                    self.net.send(t="clip", v=text)
                self.clip = text
        if self.clip is None:
            self.clip = ""

    def on_event(self, e):
        t = e.type
        if t == S.SDL_QUIT:
            return False
        if t == S.SDL_WINDOWEVENT:
            w = e.window.event
            if w == S.SDL_WINDOWEVENT_FOCUS_GAINED:
                self.focus = True
                self.set_grab()
                self.send_clipboard()
            elif w == S.SDL_WINDOWEVENT_FOCUS_LOST:
                self.focus = False
                self.set_grab()
                self.release()
            self.dirty = True
        elif t == S.SDL_MOUSEMOTION:
            self.pending_move = (e.motion.x, e.motion.y)
        elif t in (S.SDL_MOUSEBUTTONDOWN, S.SDL_MOUSEBUTTONUP):
            b = BUTTONS.get(e.button.button)
            if b is not None:
                self.pending_move = None
                x, y = self.norm(e.button.x, e.button.y)
                down = t == S.SDL_MOUSEBUTTONDOWN
                S.SDL_CaptureMouse(S.SDL_TRUE if down else S.SDL_FALSE)
                self.net.send(t="b", b=b, d=int(down), x=x, y=y)
        elif t == S.SDL_MOUSEWHEEL:
            self.net.send(t="w", dx=round(e.wheel.preciseX * 120), dy=round(-e.wheel.preciseY * 120))
        elif t in (S.SDL_KEYDOWN, S.SDL_KEYUP):
            sc, down = e.key.keysym.scancode, t == S.SDL_KEYDOWN
            if down and not e.key.repeat and self.shortcut(sc, e.key.keysym.mod):
                return True
            c = self.keymap.get(sc)
            if c and (down or c in self.held):
                (self.held.add if down else self.held.discard)(c)
                self.net.send(t="k", c=c, d=int(down))
        elif t == S.SDL_DROPFILE:
            self.net.upload(ctypes.cast(e.drop.file, ctypes.c_char_p).value.decode())
        elif t == S.SDL_SYSWMEVENT and self.menu:
            a = self.menu.action(e)
            if a:
                self.act(a)
        elif t == S.SDL_CLIPBOARDUPDATE and self.focus:
            self.send_clipboard()
        return True

    def on_net(self, m):
        t = m.get("t")
        if t == "auth":
            self.status = ""
            self.dirty = True
            if self.on_auth:   # alamat & password terbukti benar: simpan sekarang
                self.on_auth()
            self.video.reset()
            for v in self.notes:
                self.net.send(t="dbg", v="aplikasi: " + v)
        elif t == "badpw":
            return "Password salah."
        elif t == "down":
            self.held.clear()
            self.status = "koneksi terputus, menyambung ulang..."
            self.last_down = m["v"]
            self.dirty = True
            self.title()
        elif t == "hello":
            old, self.hello = self.hello, m
            self.sync_menu()
            if old.get("gen") != m.get("gen"):
                self.blind = 0
            if (old.get("w"), old.get("h"), old.get("encoder")) != (m.get("w"), m.get("h"), m.get("encoder")):
                self.video.reset()
            if m.get("desk", "Default") != "Default" and m.get("desk") != old.get("desk"):
                self.say("🔒 layar kunci / UAC: ketik PIN atau klik seperti biasa")
        elif t == "clip":
            self.clip = str(m.get("v", ""))
            S.SDL_SetClipboardText(self.clip.encode())
        elif t == "say":
            self.say(m["v"])
        elif t == "note":
            self.notes.append("host: " + str(m.get("v")))
            self.say("⚠️ " + str(m.get("v")), 8)
        elif t == "pong":
            self.rtt = time.monotonic() * 1000 - float(m.get("c") or 0)
        return None

    def tick(self, dt):
        dec, self.video.decoded = self.video.decoded, 0
        got, self.net.bytes = self.net.bytes, 0
        vgot, self.net.vbytes = self.net.vbytes, 0
        self.got = vgot / dt
        if self.message() != self.shown:
            self.dirty = True
        fps = round(dec / dt)
        self.fps_log.append(fps)
        self.net.send(t="ping", c=time.monotonic() * 1000)
        self.title(fps, got * 8 / dt / 1e6)
        # data video masuk tapi tidak ada gambar: catat alasannya & minta host ganti encoder
        enc = self.hello.get("encoder", "")
        self.blind = self.blind + 1 if self.net_up() and vgot and not dec else 0
        if self.blind == 2 and self.video.kind == "GPU":   # driver GPU bisa diam tanpa error: coba CPU dulu
            self.report("decoder GPU tidak mengeluarkan gambar, pindah ke CPU")
            self.video.hw_failed = True
            self.video.reset()
        if self.blind == 5:   # sekali per aliran: hello dengan gen baru mengulang hitungan
            self.report(f"encoder {enc}: data masuk tapi 0 frame tampil")
            self.net.send(t="badenc", enc=enc, gen=self.hello.get("gen"))

    def run(self):
        """Hasil: None = ditutup pengguna, teks = kembali ke login dengan pesan itu."""
        ev = S.SDL_Event()
        t0 = last = time.monotonic()
        self.dirty = True
        try:
            while True:
                has = S.SDL_WaitEventTimeout(ev, 2)
                while has:
                    if not self.on_event(ev):
                        return None
                    has = S.SDL_PollEvent(ev)
                self.flush_move()
                while not self.net.events.empty():
                    err = self.on_net(self.net.events.get())
                    if err:
                        return err
                fr = self.video.take()
                if fr is not None:
                    self.pic_at = time.monotonic()
                    self.upload(fr)
                if fr is not None or self.dirty:
                    self.draw()
                    self.dirty = False
                now = time.monotonic()
                if now - last >= 1:
                    self.tick(now - last)
                    last = now
                if self.args.selftest and now - t0 >= self.args.selftest:
                    return None
        finally:
            self.release()

    def selftest_report(self):
        lum, px = self.brightness() if self.tex else (None, None)
        if px and self.args.shot:
            raw, w, h = px
            surf = S.SDL_CreateRGBSurfaceWithFormatFrom(raw, w, h, 32, w * 4, S.SDL_PIXELFORMAT_ARGB8888)
            S.SDL_SaveBMP(surf, str(self.args.shot).encode())
        ok = bool(lum and lum > 3 and any(f > 0 for f in self.fps_log))
        return {"ok": ok, "fps": self.fps_log, "brightness": lum, "decoder": self.video.kind,
                "encoder": self.hello.get("encoder"), "size": self.tex_key and list(self.tex_key[1:]),
                "rtt_ms": round(self.rtt), "notes": self.notes, "last_error": self.last_down}

    def destroy(self):
        self.net.close()
        if self.audio.dev:
            S.SDL_CloseAudioDevice(self.audio.dev)
        if self.font:
            T.TTF_CloseFont(self.font)
        S.SDL_DestroyRenderer(self.ren)
        S.SDL_DestroyWindow(self.win)
        T.TTF_Quit()
        S.SDL_Quit()


def fatal(msg):
    if IS_WIN:
        ctypes.windll.user32.MessageBoxW(None, msg, APP, 0x10)
    else:
        print(msg, file=sys.stderr)


def main():
    ap = argparse.ArgumentParser(description="RemoteDesk - aplikasi klien")
    ap.add_argument("--url", help="alamat host atau topik rd-...")
    ap.add_argument("--password")
    ap.add_argument("--cpu", action="store_true", help="decode video dengan CPU saja")
    ap.add_argument("--no-audio", action="store_true")
    ap.add_argument("--selftest", type=float, default=0, help=argparse.SUPPRESS)   # tes CI: jalan N detik lalu lapor
    ap.add_argument("--report", help=argparse.SUPPRESS)
    ap.add_argument("--shot", help=argparse.SUPPRESS)
    args = ap.parse_args()
    ini, saved = load_ini(), load_saved()
    ntfy = ini.get("ntfy_server") or "ntfy.sh"
    addr = args.url or ini.get("url") or ini.get("topic") or saved.get("addr", "")
    pw = args.password or (saved.get("password", "") if saved.get("addr") == addr else "")
    remember, error, ask = saved.get("remember", True), "", not (addr and pw)

    if args.selftest:
        w = Window(resolve_address(addr, ntfy), pw, args)
        err = w.run()
        rep = w.selftest_report()
        if err:
            rep.update(ok=False, last_error=err)
        Path(args.report or "report.json").write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")
        w.destroy()
        sys.exit(0 if rep["ok"] else 1)

    while True:
        if ask:
            r = ask_login(addr, pw, remember, error)
            if r is None:
                return
            addr, pw, remember = r
        try:
            url = resolve_address(addr, ntfy)
        except ValueError as ex:
            error, ask = str(ex), True
            continue
        is_topic = addr.startswith("rd-") and "." not in addr
        w = Window(url, pw, args, (lambda a=addr: resolve_address(a, ntfy)) if is_topic else None,
                   lambda: save_saved({"addr": addr, "password": pw if remember else "", "remember": remember}))
        error = w.run()
        w.destroy()
        if error is None:
            return
        ask = True


if __name__ == "__main__":
    try:
        main()
    except Exception as ex:
        import traceback
        if "--selftest" in sys.argv:
            traceback.print_exc()
            sys.exit(2)
        fatal("RemoteDesk berhenti karena error:\n\n" + "".join(traceback.format_exception(ex))[-1500:])
        sys.exit(1)
