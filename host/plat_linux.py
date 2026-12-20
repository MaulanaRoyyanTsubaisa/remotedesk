"""Backend Linux (Wayland): portal ScreenCast + PipeWire -> GStreamer, uinput, wl-clipboard.

Antarmuka yang dipakai remotedesk_host.py (sama dengan plat_windows.py):
  config_dir(), list_monitors(), resolve_monitor(pref), Screen(name, conf_dir),
  AudioPipeline(bitrate, on_packet, on_error), Awake(), set_clipboard(text),
  clipboard_watch(on_text), cloudflared_exe(), home_dir()
"""
import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path

import media
import portal
from input_linux import LinuxInput

NAME = "linux"


def log(*a):
    import time
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


def config_dir():
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "remotedesk"


def home_dir():
    return Path.home()


def cloudflared_exe():
    return shutil.which("cloudflared")


def wl_env():
    """Lingkungan untuk wl-copy/wl-paste (host bisa jalan dari systemd tanpa WAYLAND_DISPLAY)."""
    env = dict(os.environ)
    if not env.get("WAYLAND_DISPLAY"):
        rt = Path(env.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
        socks = sorted(p.name for p in rt.glob("wayland-*") if not p.name.endswith(".lock"))
        if socks:
            env["WAYLAND_DISPLAY"] = socks[0]
    return env


def hypr_env():
    """Pastikan hyprctl bisa jalan walau host dijalankan dari systemd."""
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        return
    rt = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "hypr"
    if rt.is_dir():
        dirs = sorted(rt.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
        if dirs:
            os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = dirs[0].name


def _hypr_monitors():
    if not shutil.which("hyprctl"):
        return None
    hypr_env()
    try:
        return json.loads(subprocess.run(["hyprctl", "monitors", "-j"], capture_output=True,
                                         text=True, timeout=3).stdout)
    except Exception as ex:
        log("hyprctl gagal:", ex)
        return None


def screen_geometry(sess, monitor_name):
    """Kembalikan (layout_rect, capture_rect) dalam koordinat global compositor."""
    w, h = sess.size
    mons = _hypr_monitors()
    if mons:
        def logical(m):
            s = m.get("scale", 1) or 1
            tr = m.get("transform", 0) % 2 == 1
            mw, mh = (m["height"], m["width"]) if tr else (m["width"], m["height"])
            return (m["x"], m["y"], round(mw / s), round(mh / s))
        rects = {m["name"]: logical(m) for m in mons}
        lx = min(r[0] for r in rects.values()); ly = min(r[1] for r in rects.values())
        rx = max(r[0] + r[2] for r in rects.values()); ry = max(r[1] + r[3] for r in rects.values())
        layout = (lx, ly, rx - lx, ry - ly)
        cap = None
        if monitor_name and monitor_name in rects:
            cap = rects[monitor_name]
        else:
            same = [r for r in rects.values() if (r[2], r[3]) == (w, h)]
            if len(same) == 1:
                cap = same[0]
        if cap:
            return layout, cap
    x, y = getattr(sess, "position", (0, 0))
    return (x, y, w, h), (x, y, w, h)


def list_monitors():
    """Daftar monitor: [{name, label, desc, brand, w, h}] (Hyprland). Kosong kalau tidak tersedia."""
    mons = _hypr_monitors() or []
    out = []
    for m in mons:
        make = (m.get("make") or "").replace(" Corporation", "").replace(" Inc.", "").strip()
        label = f"{make} {m.get('model') or ''}".strip() or m["name"]
        out.append({"name": m["name"], "label": f"{label} ({m['width']}x{m['height']})",
                    "desc": f"{m['name']} {m.get('make','')} {m.get('model','')} {m.get('description','')}",
                    "brand": f"{m.get('make','')} {m.get('model','')}".strip(),
                    "w": m["width"], "h": m["height"]})
    return out


class Screen:
    """Satu monitor yang sedang direkam (sesi portal) + input untuk monitor itu."""

    def __init__(self, name, conf_dir):
        self.name = name
        # Tanda untuk remotedesk-picker: pilih monitor ini otomatis (tanpa klik), karena
        # host sering dinyalakan ulang saat tidak ada orang di depan PC.
        flag = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "remotedesk-pick"
        flag.write_text(name)
        try:
            # token izin disimpan per monitor, supaya token lama tidak "memaksa" monitor yang salah
            token = Path(conf_dir) / f"restore_token-{name or 'default'}"
            self.sess = portal.ScreenCastSession(str(token)).start()
        finally:
            flag.unlink(missing_ok=True)
        self.size = tuple(self.sess.size)
        self.layout, self.cap = screen_geometry(self.sess, name)
        log(f"Layar {self.size[0]}x{self.size[1]} (node {self.sess.node_id}), area {self.cap}, layout {self.layout}")

    def make_input(self):
        return LinuxInput(self.layout, self.cap)

    def video(self, w, h, fps, kbps, on_frame, on_error):
        return media.VideoPipeline(self.sess.fd, self.sess.node_id, w, h, fps, kbps, on_frame, on_error)

    def close(self):
        self.sess.close()


AudioPipeline = media.AudioPipeline


class Awake:
    """Cegah PC tidur/layar mati selama ada klien."""

    def __init__(self):
        self.proc = None

    def set(self, on):
        if on and not self.proc and shutil.which("systemd-inhibit"):
            self.proc = subprocess.Popen(
                ["systemd-inhibit", "--what=idle:sleep", "--who=RemoteDesk",
                 "--why=Sedang di-remote", "sleep", "infinity"])
            if shutil.which("hyprctl"):
                subprocess.run(["hyprctl", "dispatch", "dpms", "on"], capture_output=True)
        elif not on and self.proc:
            self.proc.terminate()
            self.proc = None


def set_clipboard(text):
    try:
        p = subprocess.Popen(["wl-copy", "--type", "text/plain;charset=utf-8"], stdin=subprocess.PIPE,
                             env=wl_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        p.stdin.write(text.encode()); p.stdin.close()
        return True
    except Exception as ex:
        log("wl-copy gagal:", ex)
        return False


async def clipboard_watch(on_text):
    """Panggil on_text(teks) setiap clipboard PC ini berubah."""
    if not shutil.which("wl-paste"):
        log("wl-paste tidak ada: sinkron clipboard rumah -> kantor mati")
        return
    while True:
        try:
            proc = await asyncio.create_subprocess_exec(
                "wl-paste", "--type", "text", "--watch", "echo", "x",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=wl_env())
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                get = await asyncio.create_subprocess_exec(
                    "wl-paste", "--no-newline", "--type", "text",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=wl_env())
                try:
                    out, _ = await asyncio.wait_for(get.communicate(), 3)
                except asyncio.TimeoutError:
                    get.kill(); continue
                await on_text(out[:1 << 20].decode("utf-8", "replace"))
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            log("Pantau clipboard error:", ex)
        await asyncio.sleep(3)
