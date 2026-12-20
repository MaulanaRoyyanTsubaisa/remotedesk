#!/usr/bin/env python3
"""RemoteDesk host: jalankan di PC rumah (yang mau di-remote).

- Rekam layar (portal Wayland) -> H.264 GPU -> WebSocket
- Rekam suara PC -> Opus -> WebSocket
- Terima mouse/keyboard dari klien -> uinput
- Buka jalur internet lewat Cloudflare Tunnel (tanpa port forwarding, tanpa Tailscale)
"""
import argparse
import asyncio
import hmac
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from aiohttp import web, WSMsgType, ClientSession, ClientTimeout

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import media  # noqa: E402
import portal  # noqa: E402
from input_linux import LinuxInput  # noqa: E402

CONF_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "remotedesk"
CONF_FILE = CONF_DIR / "config.json"

PRESETS = {
    "hemat":  {"height": 720,  "fps": 30, "kbps": 4000},
    "hd":     {"height": 1080, "fps": 60, "kbps": 10000},
    "jernih": {"height": 0,    "fps": 60, "kbps": 20000},  # 0 = resolusi asli
}

T_VIDEO, T_AUDIO = 1, 2
UPLOAD_DIR = Path.home() / "Downloads" / "RemoteDesk"
CHUNK_MAX = 16 << 20


def wl_env():
    """Lingkungan untuk wl-copy/wl-paste (host bisa jalan dari systemd tanpa WAYLAND_DISPLAY)."""
    env = dict(os.environ)
    if not env.get("WAYLAND_DISPLAY"):
        rt = Path(env.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
        socks = sorted(p.name for p in rt.glob("wayland-*") if not p.name.endswith(".lock"))
        if socks:
            env["WAYLAND_DISPLAY"] = socks[0]
    return env


def safe_path(rel):
    """Path di dalam folder home saja."""
    home = Path.home().resolve()
    p = (home / (rel or "").lstrip("/")).resolve()
    if p != home and home not in p.parents:
        raise web.HTTPForbidden(text="di luar folder home")
    return p


def unique_name(folder, name):
    name = Path(name).name.replace("\x00", "") or "file"
    cand = folder / name
    stem, suf, i = cand.stem, cand.suffix, 1
    while cand.exists():
        cand = folder / f"{stem} ({i}){suf}"
        i += 1
    return cand


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


def load_config():
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    cfg = {}
    if CONF_FILE.exists():
        cfg = json.loads(CONF_FILE.read_text())
    changed = False
    defaults = {
        "password": secrets.token_urlsafe(9),
        "port": 8765,
        "preset": "hd",
        "monitor": "",            # nama port (DP-2) atau merek/model (Xiaomi); kosong = monitor terbesar
        "tunnel": True,           # Cloudflare Tunnel (akses dari internet)
        "tunnel_name": "",        # named tunnel (alamat tetap); kosong = quick tunnel acak
        "tunnel_hostname": "",    # mis. remote.punyalia.my.id
        "ntfy_topic": "rd-" + secrets.token_hex(12),  # tempat "menitipkan" alamat tunnel terbaru
        "audio_kbps": 128,
    }
    for k, v in defaults.items():
        if k not in cfg:
            cfg[k] = v
            changed = True
    if changed:
        CONF_FILE.write_text(json.dumps(cfg, indent=2))
        os.chmod(CONF_FILE, 0o600)
    return cfg


def hypr_env():
    """Pastikan hyprctl bisa jalan walau host dijalankan dari systemd."""
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        return
    rt = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "hypr"
    if rt.is_dir():
        dirs = sorted(rt.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
        if dirs:
            os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = dirs[0].name


def screen_geometry(sess, monitor_name):
    """Kembalikan (layout_rect, capture_rect) dalam koordinat global compositor."""
    w, h = sess.size
    if shutil.which("hyprctl"):
        hypr_env()
        try:
            mons = json.loads(subprocess.run(["hyprctl", "monitors", "-j"], capture_output=True,
                                             text=True, timeout=3).stdout)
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
        except Exception as ex:
            log("hyprctl gagal:", ex)
    x, y = getattr(sess, "position", (0, 0))
    return (x, y, w, h), (x, y, w, h)


def list_monitors():
    """Daftar monitor: [{name, label, w, h}] (Hyprland). Kosong kalau tidak tersedia."""
    if not shutil.which("hyprctl"):
        return []
    hypr_env()
    try:
        mons = json.loads(subprocess.run(["hyprctl", "monitors", "-j"], capture_output=True,
                                         text=True, timeout=3).stdout)
    except Exception:
        return []
    out = []
    for m in mons:
        make = (m.get("make") or "").replace(" Corporation", "").replace(" Inc.", "").strip()
        label = f"{make} {m.get('model') or ''}".strip() or m["name"]
        out.append({"name": m["name"], "label": f"{label} ({m['width']}x{m['height']})",
                    "desc": f"{m['name']} {m.get('make','')} {m.get('model','')} {m.get('description','')}",
                    "brand": f"{m.get('make','')} {m.get('model','')}".strip(),
                    "w": m["width"], "h": m["height"]})
    return out


def resolve_monitor(pref):
    """Cari monitor dari config: cocokkan nama port (DP-2) ATAU merek/model (mis. 'Xiaomi').
    Kalau tidak ketemu, pakai monitor terbesar."""
    mons = list_monitors()
    if not mons:
        return ""
    if pref:
        for m in mons:
            if m["name"] == pref:
                return m["name"]
        for m in mons:
            if pref.lower() in m["desc"].lower():
                return m["name"]
        log(f"Monitor '{pref}' tidak ditemukan, pakai monitor terbesar")
    return max(mons, key=lambda m: m["w"] * m["h"])["name"]


def even(n):
    return max(2, int(n) // 2 * 2)


class Client:
    def __init__(self, ws, ip):
        self.ws = ws
        self.ip = ip
        self.queue = asyncio.Queue()
        self.need_key = True
        self.want_audio = False
        self.gen = 0        # generasi antrean video; paket generasi lama dibuang
        self.vpending = 0   # jumlah frame video yang masih menunggu dikirim


class Host:
    def __init__(self, cfg, args):
        self.cfg = cfg
        self.args = args
        self.loop = None
        self.clients = set()
        self.sess = None
        self.inp = None
        self.video = None
        self.audio = None
        self.preset = cfg["preset"] if cfg["preset"] in PRESETS else "hd"
        self.stream_size = (0, 0)
        self.last_kf_req = 0
        self.stop_timer = None
        self.fail_count = {}
        self.inhibit_proc = None
        self.tunnel_url = None
        self.cur_monitor = ""
        self.frames = 0
        self.fps_shown = 0
        self.tokens = {}          # token sesi -> kedaluwarsa (untuk kirim/ambil file)
        self.clip_last = None     # teks clipboard terakhir (cegah bolak-balik)
        self.uploads = {}         # id upload -> path .part

    # ---------- capture ----------
    def open_portal(self):
        if self.sess:
            self.sess.close()
            self.sess = None
        name = resolve_monitor(self.cfg.get("monitor"))
        self.cur_monitor = name
        log(f"Meminta izin rekam layar ke portal (monitor {name or '?'})...")
        # Tanda untuk remotedesk-picker: pilih monitor ini otomatis (tanpa klik), karena
        # host sering dinyalakan ulang saat tidak ada orang di depan PC.
        flag = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "remotedesk-pick"
        flag.write_text(name)
        try:
            # token izin disimpan per monitor, supaya token lama tidak "memaksa" monitor yang salah
            token = CONF_DIR / f"restore_token-{name or 'default'}"
            self.sess = portal.ScreenCastSession(str(token)).start()
        finally:
            flag.unlink(missing_ok=True)
        layout, cap = screen_geometry(self.sess, name)
        log(f"Layar {self.sess.size[0]}x{self.sess.size[1]} (node {self.sess.node_id}), area {cap}, layout {layout}")
        if self.inp:
            self.inp.close()
        self.inp = LinuxInput(layout, cap)

    def switch_monitor(self, name):
        mons = {m["name"]: m for m in list_monitors()}
        if name == self.cur_monitor or name not in mons:
            return
        log("Ganti monitor ->", name)
        # simpan merek/model (bukan nama port) supaya tetap benar walau kabel pindah port
        self.cfg["monitor"] = mons[name]["brand"] or name
        CONF_FILE.write_text(json.dumps(self.cfg, indent=2))
        self.stop_video()
        try:
            self.open_portal()
        except Exception as ex:
            log("Gagal ganti monitor:", ex)
        self.start_video()
        self.send_hello_all()

    def start_video(self):
        if self.video:
            return
        p = PRESETS[self.preset]
        nw, nh = self.sess.size
        th = p["height"] if p["height"] and p["height"] < nh else nh
        tw = even(nw * th / nh)
        th = even(th)
        self.stream_size = (tw, th)
        self.video = media.VideoPipeline(self.sess.fd, self.sess.node_id, tw, th, p["fps"], p["kbps"],
                                         self._frame_from_thread, self._video_error_from_thread)
        self.video.start()
        log(f"Video mulai: {tw}x{th} @{p['fps']}fps {p['kbps']}kbps encoder={self.video.kind}")
        for c in self.clients:
            c.need_key = True

    def stop_video(self):
        if self.video:
            self.video.stop()
            self.video = None
            log("Video berhenti")

    def restart_video(self):
        self.stop_video()
        self.start_video()
        self.send_hello_all()

    def _frame_from_thread(self, data, key):
        self.loop.call_soon_threadsafe(self.on_frame, data, key)

    def _video_error_from_thread(self, msg):
        self.loop.call_soon_threadsafe(self.on_video_error, msg)

    def on_video_error(self, msg):
        log("Error video:", msg)
        self.stop_video()
        if not self.clients:
            return
        try:
            self.open_portal()
            self.start_video()
            self.send_hello_all()
        except Exception as ex:
            log("Gagal memulai ulang capture:", ex)

    def on_frame(self, data, key):
        self.frames += 1
        pkt = bytes([T_VIDEO, 1 if key else 0]) + data
        for c in self.clients:
            if c.vpending > 3:
                # Koneksi klien tertinggal: buang frame yang mengantre, lanjut dari keyframe berikutnya
                # (lebih baik loncat daripada menumpuk delay)
                c.gen += 1
                c.vpending = 0
                c.need_key = True
                self.request_keyframe()
            if c.need_key and not key:
                continue
            c.need_key = False
            c.vpending += 1
            c.queue.put_nowait((T_VIDEO, c.gen, pkt))

    def request_keyframe(self):
        """Minta encoder membuat keyframe. Dibatasi maks ~3x/detik; permintaan yang
        datang terlalu cepat ditunda, bukan dibuang (supaya klien tidak macet menunggu)."""
        if not self.video:
            return
        now = time.monotonic()
        wait = 0.3 - (now - self.last_kf_req)
        if wait <= 0:
            self.last_kf_req = now
            self.video.request_keyframe()
        elif not getattr(self, "_kf_pending", False):
            self._kf_pending = True

            def later():
                self._kf_pending = False
                self.request_keyframe()
            self.loop.call_later(wait, later)

    def on_audio(self, data):
        pkt = bytes([T_AUDIO, 0]) + data
        for c in self.clients:
            if c.want_audio and c.queue.qsize() < 50:
                c.queue.put_nowait((T_AUDIO, 0, pkt))

    def update_audio(self):
        want = any(c.want_audio for c in self.clients)
        if want and not self.audio:
            self.audio = media.AudioPipeline(self.cfg["audio_kbps"] * 1000,
                                             lambda d: self.loop.call_soon_threadsafe(self.on_audio, d),
                                             lambda m: log("Error audio:", m))
            self.audio.start()
            log("Audio mulai")
        elif not want and self.audio:
            self.audio.stop()
            self.audio = None
            log("Audio berhenti")

    # ---------- keep PC awake while someone is connected ----------
    def set_awake(self, on):
        if on and not self.inhibit_proc and shutil.which("systemd-inhibit"):
            self.inhibit_proc = subprocess.Popen(
                ["systemd-inhibit", "--what=idle:sleep", "--who=RemoteDesk",
                 "--why=Sedang di-remote", "sleep", "infinity"])
            if shutil.which("hyprctl"):
                subprocess.run(["hyprctl", "dispatch", "dpms", "on"], capture_output=True)
        elif not on and self.inhibit_proc:
            self.inhibit_proc.terminate()
            self.inhibit_proc = None

    # ---------- web ----------
    def hello(self):
        return json.dumps({"t": "hello", "w": self.stream_size[0], "h": self.stream_size[1],
                           "preset": self.preset, "presets": list(PRESETS),
                           "encoder": self.video.kind if self.video else "-",
                           "monitor": self.cur_monitor,
                           "monitors": [{"name": m["name"], "label": m["label"]} for m in list_monitors()],
                           "host": socket.gethostname()})

    def send_hello_all(self):
        for c in self.clients:
            asyncio.ensure_future(self._safe_send_str(c, self.hello()))

    async def _safe_send_str(self, c, s):
        try:
            await c.ws.send_str(s)
        except Exception:
            pass

    async def sender(self, c):
        try:
            while True:
                kind, gen, pkt = await c.queue.get()
                if kind == T_VIDEO:
                    if gen != c.gen:
                        continue
                    c.vpending -= 1
                await c.ws.send_bytes(pkt)
        except asyncio.CancelledError:
            pass
        except Exception as ex:
            log(f"Pengiriman ke {c.ip} berhenti: {ex!r}")
            await c.ws.close()

    async def ws_handler(self, request):
        ip = request.headers.get("CF-Connecting-IP") or request.remote or "?"
        fails, until = self.fail_count.get(ip, (0, 0))
        if time.time() < until:
            raise web.HTTPTooManyRequests(text="Terlalu banyak salah password, coba lagi nanti")
        ws = web.WebSocketResponse(heartbeat=10, max_msg_size=1 << 20, compress=False)
        await ws.prepare(request)
        try:
            first = await ws.receive(timeout=15)
            auth = json.loads(first.data) if first.type == WSMsgType.TEXT else {}
        except Exception:
            auth = {}
        if not hmac.compare_digest(str(auth.get("pw", "")).encode(), self.cfg["password"].encode()):
            fails += 1
            self.fail_count[ip] = (fails, time.time() + 300 if fails >= 8 else 0)
            await asyncio.sleep(1)
            await ws.send_str(json.dumps({"t": "auth", "ok": False}))
            await ws.close()
            log(f"Password salah dari {ip}")
            return ws
        self.fail_count.pop(ip, None)
        now = time.time()
        self.tokens = {k: v for k, v in self.tokens.items() if v > now}
        tok = secrets.token_urlsafe(24)
        self.tokens[tok] = now + 12 * 3600
        await ws.send_str(json.dumps({"t": "auth", "ok": True, "tok": tok}))

        # Klien ini mungkin lewat TCP: matikan Nagle supaya paket input/frame langsung terkirim
        sock = request.transport.get_extra_info("socket") if request.transport else None
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass

        c = Client(ws, ip)
        c.want_audio = bool(auth.get("audio", True))
        if self.stop_timer:
            self.stop_timer.cancel()
            self.stop_timer = None
        try:
            if not self.video:
                self.start_video()
        except Exception as ex:
            log("Gagal start video, buka ulang portal:", ex)
            self.open_portal()
            self.start_video()
        self.clients.add(c)
        self.set_awake(True)
        self.update_audio()
        log(f"Klien terhubung: {ip} (total {len(self.clients)})")
        await ws.send_str(self.hello())
        self.request_keyframe()
        send_task = asyncio.ensure_future(self.sender(c))
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    self.handle_msg(c, json.loads(msg.data))
                except Exception as ex:
                    log("Pesan klien error:", ex)
        finally:
            send_task.cancel()
            self.clients.discard(c)
            if self.inp:
                self.inp.release_all()
            self.update_audio()
            log(f"Klien putus: {ip} (sisa {len(self.clients)})")
            if not self.clients:
                self.set_awake(False)
                self.stop_timer = self.loop.call_later(10, self.stop_video)
        return ws

    def handle_msg(self, c, m):
        t = m.get("t")
        inp = self.inp
        if t == "m":
            inp.move(float(m["x"]), float(m["y"]))
        elif t == "b":
            if "x" in m:
                inp.move(float(m["x"]), float(m["y"]))
            inp.button(int(m["b"]), bool(m["d"]))
        elif t == "w":
            inp.wheel(float(m.get("dx", 0)), float(m.get("dy", 0)))
        elif t == "k":
            inp.key(str(m["c"]), bool(m["d"]))
        elif t == "rel":
            inp.release_all()
        elif t == "dbg":
            log(f"dbg {c.ip}: need_key={c.need_key} vpend={c.vpending} q={c.queue.qsize()} audio={c.want_audio} video={bool(self.video)}")
        elif t == "ping":
            asyncio.ensure_future(self._safe_send_str(c, json.dumps({"t": "pong", "c": m.get("c"),
                                                                     "fps": self.fps_shown})))
        elif t == "kf":
            c.gen += 1
            c.vpending = 0
            c.need_key = True
            self.request_keyframe()
        elif t == "audio":
            c.want_audio = bool(m.get("on"))
            self.update_audio()
        elif t == "clip":
            self.set_clipboard(str(m.get("v", ""))[:1 << 20])
        elif t == "monitor":
            self.switch_monitor(str(m.get("v", "")))
        elif t == "preset":
            p = m.get("v")
            if p in PRESETS and p != self.preset:
                self.preset = p
                self.cfg["preset"] = p   # diingat untuk sambungan berikutnya
                CONF_FILE.write_text(json.dumps(self.cfg, indent=2))
                log("Ganti kualitas ->", p)
                self.restart_video()

    # ---------------- clipboard ----------------
    def set_clipboard(self, text):
        if not text or text == self.clip_last:
            return
        self.clip_last = text
        try:
            p = subprocess.Popen(["wl-copy", "--type", "text/plain;charset=utf-8"], stdin=subprocess.PIPE,
                                 env=wl_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            p.stdin.write(text.encode()); p.stdin.close()
            log(f"Clipboard dari klien ({len(text)} karakter)")
        except Exception as ex:
            log("wl-copy gagal:", ex)

    async def clipboard_watch(self):
        """Kirim isi clipboard PC rumah ke klien setiap kali berubah."""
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
                    if not self.clients:
                        continue
                    get = await asyncio.create_subprocess_exec(
                        "wl-paste", "--no-newline", "--type", "text",
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=wl_env())
                    try:
                        out, _ = await asyncio.wait_for(get.communicate(), 3)
                    except asyncio.TimeoutError:
                        get.kill(); continue
                    text = out[:1 << 20].decode("utf-8", "replace")
                    if text and text != self.clip_last:
                        self.clip_last = text
                        msg = json.dumps({"t": "clip", "v": text})
                        for c in list(self.clients):
                            await self._safe_send_str(c, msg)
            except asyncio.CancelledError:
                raise
            except Exception as ex:
                log("Pantau clipboard error:", ex)
            await asyncio.sleep(3)

    # ---------------- file ----------------
    def check_token(self, request):
        tok = request.headers.get("X-Token") or request.query.get("tok", "")
        exp = self.tokens.get(tok)
        if not tok or not exp or exp < time.time():
            raise web.HTTPUnauthorized(text="sesi tidak valid, sambungkan ulang")

    async def api_upload(self, request):
        """Terima file dari klien per potongan: ?id=&name=&off=&total="""
        self.check_token(request)
        q = request.query
        uid = re.sub(r"[^A-Za-z0-9_-]", "", q.get("id", ""))[:40]
        off, total = int(q.get("off", 0)), int(q.get("total", 0))
        if not uid:
            raise web.HTTPBadRequest(text="id kosong")
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        part = self.uploads.get(uid)
        if off == 0 or part is None:
            part = UPLOAD_DIR / f".{uid}.part"
            part.write_bytes(b"")
            self.uploads[uid] = part
        if part.stat().st_size != off:
            raise web.HTTPConflict(text=str(part.stat().st_size))
        got = 0
        with open(part, "ab") as f:
            async for chunk in request.content.iter_chunked(1 << 16):
                got += len(chunk)
                if got > CHUNK_MAX:
                    raise web.HTTPRequestEntityTooLarge(max_size=CHUNK_MAX, actual_size=got)
                f.write(chunk)
        size = off + got
        if size >= total:
            final = unique_name(UPLOAD_DIR, q.get("name", "file"))
            part.rename(final)
            self.uploads.pop(uid, None)
            log(f"File diterima: {final} ({size} byte)")
            return web.json_response({"done": True, "path": str(final.relative_to(Path.home()))})
        return web.json_response({"done": False, "size": size})

    async def api_ls(self, request):
        self.check_token(request)
        p = safe_path(request.query.get("path", ""))
        if not p.is_dir():
            raise web.HTTPNotFound(text="folder tidak ada")
        hidden = request.query.get("hidden") == "1"
        items = []
        for e in p.iterdir():
            if not hidden and e.name.startswith("."):
                continue
            try:
                st = e.stat()
            except OSError:
                continue
            items.append({"n": e.name, "d": e.is_dir(), "s": st.st_size, "m": int(st.st_mtime)})
        items.sort(key=lambda i: (not i["d"], i["n"].lower()))
        home = Path.home().resolve()
        rel = "" if p == home else str(p.relative_to(home))
        return web.json_response({"path": rel, "items": items[:5000]})

    async def api_dl(self, request):
        self.check_token(request)
        p = safe_path(request.query.get("path", ""))
        if not p.is_file():
            raise web.HTTPNotFound(text="file tidak ada")
        log(f"File diambil klien: {p}")
        return web.FileResponse(p, headers={
            "Content-Disposition": "attachment; filename*=UTF-8''" + __import__("urllib.parse").parse.quote(p.name),
            "Cache-Control": "no-store"})

    async def index(self, request):
        return web.FileResponse(HERE / "web" / "index.html",
                                headers={"Cache-Control": "no-cache"})

    # ---------- Cloudflare tunnel ----------
    async def run_tunnel(self):
        exe = shutil.which("cloudflared")
        if not exe:
            log("cloudflared tidak ada, akses internet dimatikan (hanya LAN)")
            return
        backoff = 2
        name = self.cfg.get("tunnel_name")
        hostname = self.cfg.get("tunnel_hostname")
        named = bool(name and hostname)
        while True:
            if named:
                # alamat tetap: https://<hostname>
                args = ["tunnel", "--no-autoupdate", "run", "--url",
                        f"http://127.0.0.1:{self.cfg['port']}", name]
            else:
                args = ["tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{self.cfg['port']}"]
            proc = await asyncio.create_subprocess_exec(
                exe, *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
            started = time.monotonic()
            announced = False
            async for raw in proc.stderr:
                line = raw.decode(errors="replace")
                if named:
                    if not announced and "Registered tunnel connection" in line:
                        announced = True
                        self.set_tunnel_url(f"https://{hostname}")
                    elif "ERR" in line:
                        log("cloudflared:", line.strip()[-200:])
                    continue
                mt = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
                if mt:
                    self.set_tunnel_url(mt.group(0))
            await proc.wait()
            log("cloudflared berhenti, mulai ulang...")
            backoff = 2 if time.monotonic() - started > 60 else min(backoff * 2, 60)
            await asyncio.sleep(backoff)

    def set_tunnel_url(self, url):
        if url == self.tunnel_url:
            return
        self.tunnel_url = url
        log("Alamat internet:", url)
        (CONF_DIR / "url.txt").write_text(url + "\n")
        asyncio.ensure_future(self.publish_url())

    async def publish_url(self):
        topic = self.cfg.get("ntfy_topic")
        if not topic:
            return
        for _ in range(5):
            try:
                async with ClientSession(timeout=ClientTimeout(total=10)) as s:
                    async with s.post(f"https://ntfy.sh/{topic}", data=self.tunnel_url.encode(),
                                      headers={"Title": "RemoteDesk", "Cache": "yes"}) as r:
                        if r.status < 300:
                            log("Alamat dititipkan ke ntfy (klien Windows bisa menemukannya otomatis)")
                            return
            except Exception as ex:
                log("Gagal kirim ke ntfy:", ex)
            await asyncio.sleep(5)

    async def fps_counter(self):
        while True:
            f0 = self.frames
            await asyncio.sleep(1)
            self.fps_shown = self.frames - f0

    async def main(self):
        self.loop = asyncio.get_running_loop()
        self.open_portal()
        app = web.Application(client_max_size=CHUNK_MAX + (1 << 20))
        app.router.add_get("/", self.index)
        app.router.add_post("/api/upload", self.api_upload)
        app.router.add_get("/api/ls", self.api_ls)
        app.router.add_get("/api/dl", self.api_dl)
        app.router.add_get("/ws", self.ws_handler)
        app.router.add_static("/static", HERE / "web", append_version=False)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, self.args.bind, self.cfg["port"], shutdown_timeout=2, reuse_address=True)
        await site.start()
        lan = lan_ip()
        log("=" * 60)
        log(f"RemoteDesk host siap. LAN: http://{lan}:{self.cfg['port']}")
        log(f"Password : {self.cfg['password']}")
        log(f"Topik    : {self.cfg['ntfy_topic']}  (isi di RemoteDesk.cmd di PC kantor)")
        log(f"Config   : {CONF_FILE}")
        log("=" * 60)
        tasks = [asyncio.ensure_future(self.fps_counter()), asyncio.ensure_future(self.clipboard_watch())]
        if self.cfg.get("tunnel") and not self.args.no_tunnel:
            tasks.append(asyncio.ensure_future(self.run_tunnel()))
        stop = asyncio.Event()
        for s in (signal.SIGINT, signal.SIGTERM):
            self.loop.add_signal_handler(s, stop.set)
        await stop.wait()
        log("Mematikan...")
        for t in tasks:
            t.cancel()
        for c in list(self.clients):
            try:
                await asyncio.wait_for(c.ws.close(), 1)
            except Exception:
                pass
        self.stop_video()
        if self.audio:
            self.audio.stop()
        self.set_awake(False)
        if self.inp:
            self.inp.close()
        if self.sess:
            self.sess.close()
        await runner.cleanup()


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def main():
    ap = argparse.ArgumentParser(description="RemoteDesk host")
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--no-tunnel", action="store_true", help="hanya LAN, tanpa Cloudflare Tunnel")
    ap.add_argument("--show-config", action="store_true", help="tampilkan password & topik lalu keluar")
    args = ap.parse_args()
    cfg = load_config()
    if args.show_config:
        print(json.dumps(cfg, indent=2))
        return
    asyncio.run(Host(cfg, args).main())


if __name__ == "__main__":
    main()
