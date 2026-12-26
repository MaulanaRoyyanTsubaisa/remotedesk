#!/usr/bin/env python3
"""RemoteDesk host: jalankan di PC rumah (yang mau di-remote). Linux dan Windows.

- Rekam layar -> H.264 GPU -> WebSocket   (Linux: portal Wayland + GStreamer, Windows: DXGI + ffmpeg)
- Rekam suara PC -> Opus -> WebSocket
- Terima mouse/keyboard dari klien -> uinput (Linux) / SendInput (Windows)
- Buka jalur internet lewat Cloudflare Tunnel (tanpa port forwarding, tanpa Tailscale)

Semua yang khusus OS ada di plat_linux.py / plat_windows.py; file ini sama untuk keduanya.
"""
import argparse
import asyncio
import hmac
import json
import os
import re
import secrets
import signal
import socket
import sys
import time
from pathlib import Path

from aiohttp import web, WSMsgType, ClientSession, ClientTimeout

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

IS_WIN = sys.platform == "win32"
if IS_WIN:
    import plat_windows as plat  # noqa: E402
else:
    import plat_linux as plat  # noqa: E402

WEB_DIR = HERE / "web"
if not WEB_DIR.is_dir() and hasattr(sys, "_MEIPASS"):
    WEB_DIR = Path(sys._MEIPASS) / "web"

CONF_DIR = plat.config_dir()
CONF_FILE = CONF_DIR / "config.json"

PRESETS = {
    "hemat":  {"height": 720,  "fps": 30, "kbps": 4000},
    "hd":     {"height": 1080, "fps": 60, "kbps": 10000},
    "jernih": {"height": 0,    "fps": 60, "kbps": 20000},  # 0 = resolusi asli
}

T_VIDEO, T_AUDIO = 1, 2

import flow  # noqa: E402


def home():
    return Path(plat.home_dir()) if hasattr(plat, "home_dir") else Path.home()


def upload_dir():
    return home() / "Downloads" / "RemoteDesk"


CHUNK_MAX = 16 << 20


def safe_path(rel):
    """Path di dalam folder home saja."""
    h = home().resolve()
    p = (h / (rel or "").lstrip("/")).resolve()
    if p != h and h not in p.parents:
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
        "tunnel_token": "",       # alternatif tunnel_name: hasil `cloudflared tunnel token <nama>` (praktis di Windows)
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


def list_monitors():
    return plat.list_monitors()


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
        # cocokkan per kata (mis. config dari Linux "Xiaomi Corporation Mi Monitor" di Windows)
        words = [w for w in re.split(r"\W+", pref.lower()) if len(w) >= 3 and w not in ("corporation", "inc")]
        best = max(mons, key=lambda m: sum(w in m["desc"].lower() for w in words))
        if words and any(w in best["desc"].lower() for w in words):
            return best["name"]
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
        self.badenc = 0   # berapa kali klien ini minta ganti encoder
        self.gen = 0        # generasi antrean video; paket generasi lama dibuang
        self.flow = flow.Flow()
        self.vpending = 0   # jumlah frame video yang masih menunggu dikirim


class Host:
    def __init__(self, cfg, args):
        self.cfg = cfg
        self.args = args
        self.loop = None
        self.clients = set()
        self.screen = None
        self.inp = None
        self.video_gen = 0
        self.kbps = 0         # bitrate encoder sekarang (mengikuti jaringan klien paling lambat)
        self.live_rate = True
        self.fps_now = 0
        self.t_start = self.frames_start = 0
        self.t_rate = 0       # kapan video terakhir dimulai ulang untuk ganti bitrate
        self.video = None
        self.audio = None
        self.preset = cfg["preset"] if cfg["preset"] in PRESETS else "hd"
        self.stream_size = (0, 0)
        self.last_kf_req = 0
        self.stop_timer = None
        self.fail_count = {}
        self.awake = plat.Awake()
        self.retry_delay = 1
        self.tunnel_url = None
        self.tunnel_task = None
        self.stop_ev = asyncio.Event()   # dibuat sejak awal: jendela info bisa minta berhenti kapan saja
        self.cur_monitor = ""
        self.frames = 0
        self.fps_shown = 0
        self.tokens = {}          # token sesi -> kedaluwarsa (untuk kirim/ambil file)
        self.clip_last = None     # teks clipboard terakhir (cegah bolak-balik)
        self.uploads = {}         # id upload -> path .part

    # ---------- capture ----------
    def open_portal(self):
        """Buka (ulang) perekaman monitor yang dipilih di config."""
        if self.screen:
            self.screen.close()
            self.screen = None
        if hasattr(plat, "wait_compositor"):
            plat.wait_compositor()   # sebelum memilih monitor: daftar monitor baru ada setelah compositor siap
        name = resolve_monitor(self.cfg.get("monitor"))
        log(f"Membuka layar (monitor {name or '?'})...")
        self.screen = plat.Screen(name, CONF_DIR)
        self.cur_monitor = self.screen.name or name
        if self.inp:
            self.inp.close()
        self.inp = self.screen.make_input()

    def switch_monitor(self, name):
        mons = {m["name"]: m for m in list_monitors()}
        if name == self.cur_monitor or name not in mons:
            return
        log("Ganti monitor ->", name)
        # simpan merek/model (bukan nama port) supaya tetap benar walau kabel pindah port
        self.cfg["monitor"] = mons[name]["brand"] or name
        save_pref("monitor", self.cfg["monitor"])
        self.stop_video()
        try:
            self.open_portal()
        except Exception as ex:
            log("Gagal ganti monitor:", ex)
        self.try_start()

    def start_video(self):
        if self.video:
            return
        p = PRESETS[self.preset]
        nw, nh = self.screen.size
        th = p["height"] if p["height"] and p["height"] < nh else nh
        tw = even(nw * th / nh)
        th = even(th)
        self.stream_size = (tw, th)
        plat.FORCE_ENCODER = str(self.cfg.get("encoder", "") or "")   # mis. --set encoder=mf
        self.video_gen += 1
        fps, self.kbps = self.rate_plan()
        self.fps_now = fps
        gen = [None]   # frame & error dari video lama yang datang telat diabaikan
        self.video = self.screen.video(tw, th, fps, self.kbps,
                                       lambda d, key: self.loop.call_soon_threadsafe(self.on_frame, d, key, gen[0]),
                                       lambda m: self.loop.call_soon_threadsafe(self.on_video_error, m, gen[0]))
        v = gen[0] = self.video
        self.live_rate = hasattr(v, "set_bitrate")
        self.t_start, self.frames_start = time.monotonic(), self.frames
        if hasattr(v, "on_ready"):   # backend yang memilih encoder di thread (Windows)
            v.on_ready = lambda: self.loop.call_soon_threadsafe(self._video_ready, v)
        try:
            v.start()
        except Exception:
            self.video = None
            raise
        if not hasattr(v, "on_ready"):
            self._video_ready(v)

    def _video_ready(self, v):
        if v is not self.video:
            return
        self.video_gen += 1   # aliran baru (juga saat encoder diganti watchdog): laporan "badenc" lama tidak berlaku
        tw, th = self.stream_size
        log(f"Video mulai: {tw}x{th} {self.kbps}kbps encoder={v.kind}")
        for c in self.clients:
            c.need_key = True
        if hasattr(v, "on_ready"):
            self.send_hello_all()   # encoder baru diketahui sekarang

    def stop_video(self):
        if self.video:
            self.video.stop()
            self.video = None
            log("Video berhenti")

    # ---------- laju mengikuti jaringan ----------
    def rate_plan(self):
        """(fps, kbps) untuk klien yang jaringannya paling lambat."""
        p = PRESETS[self.preset]
        rates = [c.flow.kbps for c in self.clients if c.flow.active and not c.flow.dead()]
        if not rates:
            # belum ada laporan: mulai sedang. Setelah 3 detik tetap tidak ada = klien lama, pakai laju penuh
            live = [c.flow for c in self.clients if not c.flow.dead()]
            old = live and all(f.t_first and time.monotonic() - f.t_first > 3 for f in live)
            return p["fps"], p["kbps"] if old else min(p["kbps"], self.kbps or flow.START_KBPS, flow.START_KBPS)
        kbps = int(min(p["kbps"], *rates))
        # fps ikut turun hanya kalau bisa diubah langsung; di Windows ganti fps = menguji semua encoder lagi
        return (min(p["fps"], 30) if kbps < 2500 and self.live_rate else p["fps"]), kbps

    async def rate_loop(self):
        while True:
            await asyncio.sleep(flow.TICK)
            limit = PRESETS[self.preset]["kbps"]
            for c in self.clients:
                c.flow.tick(limit)
            v = self.video
            if not v or not self.clients:
                continue
            fps, kbps = self.rate_plan()
            ratio, now = kbps / max(self.kbps, 1), time.monotonic()
            if hasattr(v, "set_bitrate"):
                # tiap perubahan di encoder AMD/Intel = satu keyframe: turun segera, naik paling sering tiap detik
                if ratio < 0.89 or (ratio > 1.12 and now - self.t_rate > 1) or (ratio > 1 and kbps == limit) \
                        or fps != self.fps_now:
                    self.kbps, self.t_rate, self.fps_now = kbps, now, fps
                    v.set_bitrate(kbps, fps)
            elif getattr(v, "kind", "?") != "?" and (
                    (ratio < 0.75 and now - self.t_rate > 4) or (ratio > 1.35 and now - self.t_rate > 15)):
                # encoder yang tidak bisa diubah sambil jalan (Windows): mulai ulang, jangan terlalu sering
                log(f"Bitrate mengikuti jaringan: {self.kbps} -> {kbps} kbps")
                self.t_rate = now
                self.restart_video()

    def restart_video(self):
        self.stop_video()
        self.try_start()

    def try_start(self):
        """Mulai video; kalau gagal, selalu ada percobaan ulang (jangan sampai layar mati sampai klien sambung lagi)."""
        try:
            self.start_video()
            self.send_hello_all()
        except Exception as ex:
            log("Gagal memulai video, dicoba lagi:", ex)
            self.loop.call_later(1, self.retry_video)

    def on_video_error(self, msg, v=None):
        if v is not None and v is not self.video:
            return
        log("Error video:", msg)
        self.stop_video()
        note = json.dumps({"t": "note", "v": "Layar PC rumah gagal direkam: " + str(msg)[:300]})
        for c in self.clients:
            asyncio.ensure_future(self._safe_send_str(c, note))
        # sempat jalan normal = masalah sesaat, coba lagi cepat; gagal terus = makin jarang (maks 8 detik)
        fine = time.monotonic() - self.t_start > 10 and self.frames - self.frames_start > 20
        self.retry_delay = 1 if fine else min(self.retry_delay * 2, 8)
        if self.clients:
            # mis. layar terkunci / UAC (Windows) atau portal hilang: coba lagi bertahap
            self.loop.call_later(self.retry_delay, self.retry_video)

    def on_desktop_change(self, name):
        """Windows (mode service): pindah antara desktop biasa dan Winlogon (layar kunci, UAC, Ctrl+Alt+Del)."""
        log("Desktop aktif ->", name)
        if self.inp:
            self.inp.release_all()
        if not self.video and not self.clients:
            return
        self.stop_video()
        try:
            self.start_video()
            self.send_hello_all()
        except Exception as ex:
            log("Capture di desktop baru gagal, dicoba lagi:", ex)
            self.loop.call_later(1, self.retry_video)

    def retry_video(self):
        if self.video or not self.clients:
            return
        try:
            self.open_portal()
            self.start_video()
            self.send_hello_all()
        except Exception as ex:
            log("Gagal memulai ulang capture:", ex)
            self.retry_delay = min(self.retry_delay * 2, 8)
            self.loop.call_later(self.retry_delay, self.retry_video)

    def on_frame(self, data, key, v=None):
        if v is not None and v is not self.video:
            return
        self.frames += 1
        pkt = bytes([T_VIDEO, 1 if key else 0]) + data
        for c in self.clients:
            was = c.flow.paused
            if c.flow.blocked():
                if not was:    # buang yang mengantre di sini; yang di jalan dibiarkan habis dulu
                    c.gen += 1
                    c.vpending = 0
                c.need_key = True
                continue
            if was:
                self.request_keyframe()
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
            if c.want_audio and c.queue.qsize() < 50 and not c.flow.paused:
                c.queue.put_nowait((T_AUDIO, 0, pkt))

    def update_audio(self):
        want = any(c.want_audio for c in self.clients)
        if want and not self.audio:
            self.audio = plat.AudioPipeline(self.cfg["audio_kbps"] * 1000,
                                             lambda d: self.loop.call_soon_threadsafe(self.on_audio, d),
                                             lambda m: log("Error audio:", m))
            self.audio.start()
            log("Audio mulai")
        elif not want and self.audio:
            self.audio.stop()
            self.audio = None
            log("Audio berhenti")

    def set_awake(self, on):
        """Jaga PC tetap menyala (tidak sleep, layar tidak mati) selama ada klien."""
        try:
            self.awake.set(on)
        except Exception as ex:
            log("Cegah sleep gagal:", ex)

    # ---------- web ----------
    def hello(self):
        return json.dumps({"t": "hello", "w": self.stream_size[0], "h": self.stream_size[1],
                           "preset": self.preset, "presets": list(PRESETS),
                           "encoder": self.video.kind if self.video else "-", "gen": self.video_gen,
                           "monitor": self.cur_monitor,
                           "monitors": [{"name": m["name"], "label": m["label"]} for m in list_monitors()],
                           "host": socket.gethostname(), "os": plat.NAME,
                           "caps": plat.caps() if hasattr(plat, "caps") else [],
                           "desk": plat.current_desktop() if hasattr(plat, "current_desktop") else "Default"})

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
                    c.flow.on_send(len(pkt))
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
        if not hmac.compare_digest(str(auth.get("pw", "")).encode(), str(self.cfg["password"]).encode()):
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
        self.clients.add(c)
        try:
            if not self.video:
                self.start_video()
        except Exception as ex:
            log("Gagal start video, buka ulang layar:", ex)
            try:
                self.open_portal()
                self.start_video()
            except Exception as ex2:
                log("Masih gagal, dicoba lagi nanti:", ex2)
                self.loop.call_later(2, self.retry_video)
        send_task = None
        try:
            self.set_awake(True)
            try:
                self.update_audio()
            except Exception as ex:
                log("Suara gagal dimulai:", ex)
            log(f"Klien terhubung: {ip} (total {len(self.clients)})")
            await ws.send_str(self.hello())
            self.request_keyframe()
            send_task = asyncio.ensure_future(self.sender(c))
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    self.handle_msg(c, json.loads(msg.data))
                except Exception as ex:
                    log("Pesan klien error:", ex)
        finally:
            if send_task:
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
        if inp is None and t in ("m", "b", "w", "k", "rel"):
            return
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
        elif t == "sas" and hasattr(plat, "send_sas"):
            log(f"Ctrl+Alt+Del dari {c.ip}")
            plat.send_sas()
        elif t == "lock" and hasattr(plat, "lock_screen"):
            log(f"Kunci layar dari {c.ip}")
            if inp:
                inp.release_all()
            plat.lock_screen()
        elif t == "ack":
            c.flow.on_ack(m.get("n", 0))
        elif t == "badenc":
            # klien menerima video tapi tidak bisa menampilkannya: coret encoder ini, pakai yang lain
            v = self.video
            if hasattr(v, "mark_bad") and v.kind != "?" and m.get("gen") == self.video_gen and c.badenc < 5:
                c.badenc += 1   # dibatasi: klien yang memang tidak bisa decode apa pun jangan mengganggu klien lain
                log(f"Klien {c.ip}: video encoder {v.kind} tidak bisa ditampilkan, ganti encoder")
                v.mark_bad()
                self.restart_video()
        elif t == "dbg":
            if m.get("v"):
                log(f"Klien {c.ip}: {str(m.get('v'))[:300]}")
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
                save_pref("preset", p)
                log("Ganti kualitas ->", p)
                self.restart_video()

    # ---------------- clipboard ----------------
    def set_clipboard(self, text):
        if not text or text == self.clip_last:
            return
        if plat.set_clipboard(text):
            self.clip_last = text   # gagal (clipboard sibuk) -> boleh dicoba lagi
            log(f"Clipboard dari klien ({len(text)} karakter)")

    async def clipboard_watch(self):
        """Kirim isi clipboard PC rumah ke klien setiap kali berubah."""
        async def changed(text):
            if text and text != self.clip_last and self.clients:
                self.clip_last = text
                msg = json.dumps({"t": "clip", "v": text})
                for c in list(self.clients):
                    await self._safe_send_str(c, msg)
        try:
            await plat.clipboard_watch(changed)
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            log("Pantau clipboard mati:", ex)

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
        up = upload_dir()
        up.mkdir(parents=True, exist_ok=True)
        part = self.uploads.get(uid)
        if off == 0 or part is None:
            part = up / f".{uid}.part"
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
            final = unique_name(up, q.get("name", "file"))
            part.rename(final)
            self.uploads.pop(uid, None)
            log(f"File diterima: {final} ({size} byte)")
            return web.json_response({"done": True, "path": str(final.relative_to(home()))})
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
        hm = home().resolve()
        rel = "" if p == hm else p.relative_to(hm).as_posix()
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
        return web.FileResponse(WEB_DIR / "index.html",
                                headers={"Cache-Control": "no-cache"})

    # ---------- Cloudflare tunnel ----------
    async def run_tunnel(self):
        exe = plat.cloudflared_exe()
        if not exe:
            log("cloudflared tidak ada, akses internet dimatikan (hanya LAN)")
            write_tunnel_status("error", msg="cloudflared.exe tidak ditemukan di folder RemoteDesk")
            return
        backoff = 2
        mode, problem = tunnel_mode(self.cfg)
        name = self.cfg.get("tunnel_name")
        token = clean_token(self.cfg.get("tunnel_token"))
        hostname = tunnel_host(self.cfg)
        extra = {"creationflags": 0x08000000} if IS_WIN else {}
        env = None
        if mode == "quick":
            # quick tunnel gagal kalau ada ~/.cloudflared/config.yml (sisa `cloudflared tunnel login/create`):
            # jalankan dengan folder home kosong milik RemoteDesk
            home = CONF_DIR / "cloudflared-home"
            home.mkdir(parents=True, exist_ok=True)
            env = dict(os.environ, HOME=str(home), USERPROFILE=str(home))
        if problem:
            log("Tunnel:", problem)
        local = f"http://127.0.0.1:{self.cfg['port']}"
        beat = asyncio.ensure_future(self._status_heartbeat())
        try:
            await self._tunnel_loop(exe, mode, name, token, hostname, problem, local, env, extra, backoff)
        finally:
            beat.cancel()

    async def _status_heartbeat(self):
        """Perbarui waktu di tunnel.json supaya jendela info tahu host masih hidup."""
        while True:
            await asyncio.sleep(STATUS_BEAT)
            st = read_tunnel_status()
            if st.get("state") in ("ok", "connecting", "error"):
                st.pop("time", None)
                write_tunnel_status(st.pop("state"), **st)

    async def _tunnel_loop(self, exe, mode, name, token, hostname, problem, local, env, extra, backoff):
        while True:
            if mode == "token":
                # token dari `cloudflared tunnel token <nama>` / dashboard Zero Trust
                args = ["tunnel", "--no-autoupdate", "run", "--url", local, "--token", token]
            elif mode == "named":
                args = ["tunnel", "--no-autoupdate", "run", "--url", local, name]
            else:
                args = ["tunnel", "--no-autoupdate", "--url", local]
            write_tunnel_status("connecting", mode=mode, warn=problem)
            proc = await asyncio.create_subprocess_exec(
                exe, *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, env=env, **extra)
            started = time.monotonic()
            try:
                await self._tunnel_lines(proc, mode, hostname, problem)
            except asyncio.CancelledError:
                if proc.returncode is None:
                    proc.kill()
                raise
            await proc.wait()
            log("cloudflared berhenti, mulai ulang...")
            self.tunnel_url = None
            st = read_tunnel_status()
            write_tunnel_status("error", mode=mode, warn=problem,
                                msg=st.get("msg") or f"cloudflared berhenti (kode {proc.returncode})")
            backoff = 2 if time.monotonic() - started > 60 else min(backoff * 2, 60)
            await asyncio.sleep(backoff)

    async def _tunnel_lines(self, proc, mode, hostname, problem):
        url, last_err = None, ""
        async for raw in proc.stderr:
            line = raw.decode(errors="replace").strip()
            if mode == "quick" and not url:
                mt = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
                if mt:
                    url = mt.group(0)
            if "Registered tunnel connection" in line:
                u = url if mode == "quick" else (f"https://{hostname}" if hostname else "")
                write_tunnel_status("ok", mode=mode, url=u, warn=problem)
                if u:
                    self.set_tunnel_url(u)
            elif " ERR " in f" {line} " or "error" in line.lower() or "failed" in line.lower():
                last_err = explain_cloudflared(line)
                log("cloudflared:", line[-200:])
                if self.tunnel_url is None:
                    write_tunnel_status("error" if "ERR" in line else "connecting", mode=mode, msg=last_err,
                                        warn=problem)

    def set_tunnel_url(self, url):
        if url == self.tunnel_url:
            return
        self.tunnel_url = url
        log("Alamat internet:", url)
        try:
            (CONF_DIR / "url.txt").write_text(url + "\n")
        except OSError:
            pass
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

    def request_stop(self):
        self.stop_ev.set()

    def reload_from_disk(self):
        try:
            cfg = json.loads(CONF_FILE.read_text())
        except (OSError, ValueError) as ex:
            log("Config tidak terbaca, reload dibatalkan:", ex)
            return
        log("Config berubah: tunnel disambungkan ulang")
        self.reload_tunnel(cfg)

    def reload_tunnel(self, cfg):
        """Domain/token baru dari jendela info (mode biasa)."""
        for k in ("tunnel", "tunnel_hostname", "tunnel_token", "tunnel_name"):
            self.cfg[k] = cfg.get(k, self.cfg.get(k))
        if self.tunnel_task:
            self.tunnel_task.cancel()
        self.tunnel_url = None
        self.tunnel_task = asyncio.ensure_future(self.run_tunnel()) if self.cfg.get("tunnel") else None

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
        app.router.add_static("/static", WEB_DIR, append_version=False)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, self.args.bind, self.cfg["port"], shutdown_timeout=2,
                           reuse_address=None if IS_WIN else True)
        await site.start()
        lan = lan_ip()
        log("=" * 60)
        log(f"RemoteDesk host siap. LAN: http://{lan}:{self.cfg['port']}")
        log("Password : (lihat dengan --show-config)")
        log(f"Topik    : {self.cfg['ntfy_topic']}  (isi di RemoteDesk.cmd di PC kantor)")
        log(f"Config   : {CONF_FILE}")
        log("=" * 60)
        tasks = [asyncio.ensure_future(self.fps_counter()), asyncio.ensure_future(self.rate_loop()), asyncio.ensure_future(self.clipboard_watch())]
        # reload_tunnel() dari jendela info mungkin sudah membuat tunnel saat server masih menyiapkan diri
        if self.tunnel_task is None and self.cfg.get("tunnel") and not self.args.no_tunnel:
            self.tunnel_task = asyncio.ensure_future(self.run_tunnel())
        stop = self.stop_ev
        for s in (signal.SIGINT, signal.SIGTERM):
            try:
                self.loop.add_signal_handler(s, stop.set)
            except (NotImplementedError, RuntimeError):
                signal.signal(s, lambda *_: self.loop.call_soon_threadsafe(stop.set))
        if IS_WIN:
            plat.watch_stop_event(lambda: self.loop.call_soon_threadsafe(stop.set))
            plat.watch_desktop(lambda n: self.loop.call_soon_threadsafe(self.on_desktop_change, n))
            if not plat.SERVICE_MODE:
                plat.watch_reload_event(lambda: self.loop.call_soon_threadsafe(self.reload_from_disk))
        await stop.wait()
        log("Mematikan...")
        if self.tunnel_task:
            self.tunnel_task.cancel()
            write_tunnel_status("off")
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
        if self.screen:
            self.screen.close()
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


def save_config(cfg):
    CONF_FILE.write_text(json.dumps(cfg, indent=2))


def save_pref(key, value):
    """Simpan satu preferensi tanpa menimpa isi config lain: baca ulang dari disk dulu, supaya
    password/tunnel yang baru diganti lewat --set tidak tertimpa nilai lama di memori."""
    try:
        cfg = json.loads(CONF_FILE.read_text())
    except (OSError, ValueError):
        return
    cfg[key] = value
    save_config(cfg)


TEXT_KEYS = {"password", "monitor", "encoder", "tunnel_name", "tunnel_hostname", "tunnel_token", "ntfy_topic"}


def normalize_tunnel(cfg):
    if cfg.get("tunnel_token"):
        cfg["tunnel_token"] = clean_token(cfg["tunnel_token"])
    if cfg.get("tunnel_hostname"):
        cfg["tunnel_hostname"] = tunnel_host(cfg)


def parse_value(v, key=""):
    if key in TEXT_KEYS:
        return v   # password "001234" tetap teks
    if v.lower() in ("true", "false"):
        return v.lower() == "true"
    return int(v) if re.fullmatch(r"-?\d+", v) else v


def setup_logging(console, name="host.log"):
    """Exe Windows tanpa jendela konsol: tulis log ke file di folder config."""
    if console and sys.stdout is not None:
        return
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    logf = CONF_DIR / name
    if logf.exists() and logf.stat().st_size > 2 << 20:
        logf.replace(logf.with_suffix(".old.log"))
    f = open(logf, "a", buffering=1, encoding="utf-8", errors="replace")
    sys.stdout = sys.stderr = f


def tunnel_host(cfg):
    """tunnel_hostname tanpa https:// dan / di belakang (orang sering menempel URL lengkap)."""
    h = str(cfg.get("tunnel_hostname") or "").strip()
    h = re.sub(r"^[a-z]+://", "", h, flags=re.I)
    return h.split("/")[0].strip()


def clean_token(t):
    """Token Cloudflare (eyJ...). Dashboard sering memberi perintah utuh
    (`cloudflared service install eyJ...`): ambil token-nya saja."""
    t = str(t or "").strip()
    m = re.search(r"eyJ[A-Za-z0-9_\-+/=]{20,}", t)
    return m.group(0) if m else t


def token_ok(t):
    import base64
    try:
        d = json.loads(base64.b64decode(t + "=" * (-len(t) % 4)))
        return bool(d.get("t") and d.get("s"))
    except Exception:
        return False


def tunnel_mode(cfg):
    """('token'|'named'|'quick', peringatan atau '')."""
    token, name, host = cfg.get("tunnel_token"), cfg.get("tunnel_name"), tunnel_host(cfg)
    if token:
        if not token_ok(token):
            return "token", "tunnel_token tidak valid (salin ulang token dari Cloudflare)"
        if not host:
            return "token", "tunnel_hostname kosong: isi domainnya supaya alamatnya tampil"
        return "token", ""
    if name and host:
        return "named", ("tunnel_name butuh file kredensial di folder pengguna; di mode penuh pakai "
                         "tunnel_token" if IS_WIN else "")
    if host:
        return "quick", (f"Domain {host} belum aktif: tunnel_token belum diisi. "
                         "Sementara dipakai alamat trycloudflare acak.")
    return "quick", ""


ERR_HINTS = (
    ("not valid", "Token tunnel tidak valid: salin ulang dari Cloudflare"),
    ("Unauthorized", "Token tunnel ditolak Cloudflare (tunnel dihapus atau token salah)"),
    ("failed to request quick Tunnel", "Gagal minta alamat trycloudflare (internet PC rumah / Cloudflare sibuk)"),
    ("Cannot determine default origin certificate", "tunnel_name butuh cert.pem; pakai tunnel_token saja"),
    ("credentials file", "File kredensial tunnel tidak ketemu; pakai tunnel_token saja"),
    ("dial tcp", "Tidak bisa menghubungi Cloudflare (internet / firewall PC rumah)"),
    ("lookup", "DNS gagal: PC rumah tidak bisa menghubungi Cloudflare"),
)


def explain_cloudflared(line):
    for key, txt in ERR_HINTS:
        if key.lower() in line.lower():
            return txt
    return line[-160:]


def write_tunnel_status(state, **kw):
    """Status tunnel untuk jendela info (dibaca proses lain, mis. klik dua kali saat mode penuh)."""
    d = {"state": state, "time": time.time(), **{k: v for k, v in kw.items() if v}}
    try:
        tmp = CONF_DIR / "tunnel.json.tmp"
        tmp.write_text(json.dumps(d))
        os.replace(tmp, CONF_DIR / "tunnel.json")
    except OSError:
        pass


STATUS_BEAT, STATUS_STALE = 15, 50   # detik


def status_alive(st):
    """Status dari host yang mati mendadak tidak diperbarui lagi: anggap tidak aktif."""
    if st.get("state") in ("ok", "connecting", "error") and time.time() - st.get("time", 0) > STATUS_STALE:
        return {"state": "off", "msg": "Host tidak jalan / tidak merespons"}
    return st


def read_tunnel_status():
    try:
        return json.loads((CONF_DIR / "tunnel.json").read_text())
    except (OSError, ValueError):
        return {}


def address(cfg):
    """Alamat internet yang benar-benar aktif sekarang (atau keterangan kenapa belum ada)."""
    if not cfg.get("tunnel"):
        return "(tunnel dimatikan, hanya LAN)"
    st = status_alive(read_tunnel_status())
    if st.get("state") == "ok" and st.get("url"):
        return st["url"]
    if st.get("state") == "error":
        return "(belum tersambung, lihat status)"
    return "(sedang menghubungkan...)"


def info_text(cfg):
    return (f"Password : {cfg['password']}\nAlamat   : {address(cfg)}\n"
            f"LAN      : http://{lan_ip()}:{cfg['port']}\n\nConfig & log: {CONF_DIR}")


def use_conf_dir(d):
    global CONF_DIR, CONF_FILE
    CONF_DIR, CONF_FILE = d, d / "config.json"


class InfoSource:
    """Data untuk jendela info (info_window.py). host=None: proses ini hanya penampil
    (mode penuh, atau host mode biasa yang sudah jalan di proses lain)."""

    def __init__(self, service=False, host=None, can_stop=False):
        self.service, self.host = service, host
        if can_stop:
            self.stop = self._stop

    def cfg(self):
        try:
            return json.loads(CONF_FILE.read_text())
        except (OSError, ValueError):
            return dict(self.host.cfg) if self.host else {}

    def title(self):
        if self.service:
            import win_service
            st = win_service.service_state()
            return "RemoteDesk Host — mode penuh: " + {4: "AKTIF", 1: "MATI", 2: "sedang mulai",
                                                      3: "sedang berhenti"}.get(st, "?")
        return "RemoteDesk Host — mode biasa: aktif"

    def info(self):
        cfg = self.cfg()
        st = status_alive(read_tunnel_status())
        state, msg = st.get("state", "connecting"), st.get("msg", "")
        if not cfg.get("tunnel", True):
            state, msg = "off", "Tunnel dimatikan di config (hanya LAN)"
        elif self.service:
            import win_service
            if win_service.service_state() != 4:
                state, msg = "off", "Service tidak jalan"
        if st.get("warn") and state != "off":
            msg = (msg + "  |  " if msg else "") + st["warn"]
        elif not st and cfg.get("tunnel", True):
            msg = tunnel_mode(cfg)[1]
        return {
            "password": str(cfg.get("password", "")),
            "url": address(cfg) if state != "off" else "(tidak aktif)",
            "tunnel_state": state, "tunnel_msg": msg,
            "lan": f"http://{lan_ip()}:{cfg.get('port', 8765)}",
            "topic": str(cfg.get("ntfy_topic", "")),
            "hostname": tunnel_host(cfg), "token": str(cfg.get("tunnel_token") or ""),
        }

    def save_domain(self, host, token):
        token = clean_token(token)
        host = tunnel_host({"tunnel_hostname": host})
        if token and not token_ok(token):
            return "Token tidak valid. Salin ulang dari Cloudflare (yang diawali eyJ...)."
        if bool(host) != bool(token):
            return "Isi dua-duanya (domain dan token), atau kosongkan dua-duanya untuk alamat trycloudflare."
        cfg = self.cfg()
        cfg.update(tunnel=True, tunnel_hostname=host, tunnel_token=token)
        save_config(cfg)
        write_tunnel_status("connecting", mode="token" if token else "quick")
        if self.service:
            import win_service
            win_service.signal_event(plat.EV_RELOAD)
        elif self.host and self.host.loop:
            self.host.loop.call_soon_threadsafe(self.host.reload_tunnel, cfg)
        elif getattr(self, "stop", None):
            # host mode biasa jalan di proses lain: minta dia membaca ulang config
            if not plat.signal_reload_other():
                return "Tersimpan. Host tidak sedang jalan: buka RemoteDesk-Host.exe untuk menyalakannya."
        else:
            return "Tersimpan. Nyalakan RemoteDesk-Host.exe supaya dipakai."
        return ("Tersimpan ✓ Menyambungkan ulang... lihat status di atas." if token else
                "Tersimpan ✓ Kembali ke alamat trycloudflare acak.")

    def _stop(self):
        if self.host and self.host.loop:
            self.host.loop.call_soon_threadsafe(self.host.request_stop)
        else:
            plat.signal_stop_other()


def show_info(src, wait=True):
    """Jendela info dengan tombol Salin; kalau tkinter tidak ada, kotak pesan biasa."""
    def run():
        try:
            import info_window
            info_window.show(src)
        except Exception as ex:
            log("Jendela info gagal:", ex)
            i = src.info()
            plat.message_box(f"{src.title()}\n\nPassword : {i['password']}\nAlamat   : {i['url']}\n"
                             f"LAN      : {i['lan']}\n\n(Ctrl+C di kotak ini menyalin semua teks)")
    if wait:
        run()
    else:
        import threading
        threading.Thread(target=run, daemon=True).start()


def win_welcome(host, first_run, quiet):
    """Exe Windows tanpa konsol: tanya autostart, lalu tampilkan jendela info."""
    if quiet:
        return
    import threading

    def run():
        if first_run or not plat.autostart_enabled():
            r = plat.message_box("RemoteDesk Host aktif (mode biasa).\n\n"
                                 "Jalankan otomatis setiap kali login ke Windows?", flags=0x24)
            plat.set_autostart(r == 6)
        show_info(InfoSource(host=host, can_stop=True))
    threading.Thread(target=run, daemon=True).start()


FULL_MODE_TEXT = (
    "Pasang MODE PENUH? (disarankan)\n\n"
    "Seperti RustDesk / Parsec, RemoteDesk jalan sebagai service Windows:\n"
    "  • tetap bisa di-remote saat layar terkunci (Win+L) dan buka kuncinya dari jauh\n"
    "  • jalan sejak PC menyala, jadi kalau PC restart kamu tetap bisa login dari jauh\n"
    "  • jendela UAC & aplikasi \"Run as administrator\" bisa diklik\n"
    "  • tombol Ctrl+Alt+Del dan Kunci layar di klien\n"
    "  • Windows Update tidak restart sendiri saat kamu login, PC tidak sleep\n\n"
    "Windows akan minta izin admin SEKALI.\n\n"
    "Yes = pasang mode penuh      No = jalan biasa saja")


class TunnelRunner:
    """cloudflared di dalam service (thread + event loop sendiri)."""

    def __init__(self):
        import threading
        self.loop = self.task = self.thread = None
        self.lock = threading.Lock()
        self.stopped = False

    def start(self):
        import threading

        def run():
            self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)
            cfg = load_config()
            if not cfg.get("tunnel"):
                log("Tunnel dimatikan di config (hanya LAN)")
                return
            h = Host(cfg, argparse.Namespace(bind="127.0.0.1", no_tunnel=False))
            h.loop = self.loop
            with self.lock:
                if self.stopped:   # stop() datang saat config dimuat
                    return
                self.task = self.loop.create_task(h.run_tunnel())
            try:
                self.loop.run_until_complete(self.task)
            except BaseException:
                pass
        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def stop(self):
        with self.lock:
            self.stopped = True
            if self.loop and self.task and not self.loop.is_closed():
                try:
                    self.loop.call_soon_threadsafe(self.task.cancel)
                except RuntimeError:
                    pass
        if self.thread:
            self.thread.join(5)
        write_tunnel_status("off")


def win_user():
    dom, user = os.environ.get("USERDOMAIN", ""), os.environ.get("USERNAME", "")
    return f"{dom}\\{user}" if dom and user else user


def build_stamp():
    """Tanggal exe dibuat: cara cepat memastikan di log bahwa versi terbaru yang jalan."""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(sys.executable)))
    except Exception:
        return "?"


def win_service_data_dir():
    import win_service
    return win_service.DATA_DIR


def win_install(args):
    """--install-service / --uninstall-service (proses admin)."""
    import win_service
    conf = args.from_conf or str(plat.user_config_dir() / "config.json")
    if not win_service.is_admin():
        extra = ["--from-conf", conf, "--for-user", args.for_user or win_user()] + (["--quiet"] if args.quiet else [])
        code = win_service.run_elevated(["--install-service" if args.install_service else "--uninstall-service"]
                                        + extra)
        if code is None and not args.quiet:
            plat.message_box("Izin admin ditolak, tidak ada yang diubah.", flags=0x30)
        return 1 if code is None else code
    try:
        if args.uninstall_service:
            win_service.uninstall(conf)
            msg = ("Mode penuh dicopot. Pengaturan Windows dikembalikan.\n\n"
                   "RemoteDesk-Host.exe masih bisa dipakai dalam mode biasa (klik dua kali).")
            print(msg)
            if not args.quiet:
                plat.message_box(msg)
            return 0
        port = 8765
        try:
            port = int(json.loads(Path(conf).read_text()).get("port", 8765))
        except Exception:
            pass
        steps = win_service.install(conf, args.for_user or win_user(), port)
        cfg = {}
        for _ in range(20):  # service membuat config kalau belum ada
            f = win_service.DATA_DIR / "config.json"
            if f.exists():
                try:
                    cfg = json.loads(f.read_text())
                    break
                except ValueError:
                    pass
            time.sleep(0.5)
        msg = "Mode penuh terpasang ✔\n\n" + "\n".join("• " + x for x in steps)
        if cfg:
            msg += (f"\n\nConfig & log: {win_service.DATA_DIR}\nPassword & alamat (dengan tombol Salin) muncul"
                    " setelah ini, dan setiap kali RemoteDesk-Host.exe dibuka.")
        print(msg)
        if not args.quiet:
            plat.message_box(msg)
        return 0
    except Exception as ex:
        print("GAGAL:", ex)
        if not args.quiet:
            plat.message_box(f"Gagal memasang mode penuh:\n{ex}", flags=0x10)
        return 1


def main():
    ap = argparse.ArgumentParser(description="RemoteDesk host")
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--no-tunnel", action="store_true", help="hanya LAN, tanpa Cloudflare Tunnel")
    ap.add_argument("--show-config", action="store_true", help="tampilkan password & topik lalu keluar")
    ap.add_argument("--set", action="append", default=[], metavar="KUNCI=NILAI",
                    help="ubah config lalu keluar, mis. --set tunnel_token=eyJ... --set tunnel_hostname=remote.x.id")
    ap.add_argument("--console", action="store_true", help="(Windows) log ke konsol, bukan ke file")
    ap.add_argument("--quiet", action="store_true", help="(Windows) tanpa kotak pesan, untuk autostart")
    ap.add_argument("--autostart", choices=["on", "off"], help="(Windows) jalan otomatis saat login")
    ap.add_argument("--stop", action="store_true", help="(Windows) matikan host yang sedang jalan")
    ap.add_argument("--list-monitors", action="store_true", help="tampilkan daftar monitor lalu keluar")
    ap.add_argument("--install-service", action="store_true",
                    help="(Windows) pasang mode penuh: layar kunci, UAC, admin, jalan sejak boot")
    ap.add_argument("--uninstall-service", action="store_true", help="(Windows) copot mode penuh")
    ap.add_argument("--service", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--from-conf", help=argparse.SUPPRESS)
    ap.add_argument("--for-user", help=argparse.SUPPRESS)
    ap.add_argument("--info-dump", action="store_true", help=argparse.SUPPRESS)      # tes CI
    ap.add_argument("--info-selftest", action="store_true", help=argparse.SUPPRESS)  # tes CI: jendela bisa dibuka
    ap.add_argument("--reload-host", action="store_true", help=argparse.SUPPRESS)    # tes CI: reload dari jendela
    if IS_WIN:
        plat.attach_parent_console()
    args = ap.parse_args()

    if IS_WIN and args.service:
        setup_logging(False, "service.log")
        import win_service
        win_service.run_service(TunnelRunner)
        return
    if IS_WIN and args.worker:
        plat.SERVICE_MODE = True
        setup_logging(False)
        plat.own_job_and_parent_watch()
        args.no_tunnel = True  # tunnel dipegang service, tetap hidup walau worker diganti
        log("Worker mode penuh: pengguna", os.environ.get("REMOTEDESK_USER") or "(belum login)",
            "home", plat.home_dir(), "| build", build_stamp())
        asyncio.run(Host(load_config(), args).main())
        return
    if IS_WIN and (args.install_service or args.uninstall_service):
        code = win_install(args)
        # dipanggil langsung (bukan proses admin anak, yang membawa --from-conf): langsung tampilkan password & alamat
        # (kode keluar proses admin tidak dipakai sebagai syarat: yang penting service-nya terpasang)
        if args.install_service and not args.quiet and not args.from_conf and plat.service_installed():
            try:
                use_conf_dir(win_service_data_dir())
                show_info(InfoSource(service=True))
            except Exception as ex:
                import traceback
                plat.message_box("Jendela info gagal dibuka:\n" + "".join(traceback.format_exception(ex))[-1500:]
                                 + "\n\nKlik dua kali RemoteDesk-Host.exe untuk melihat password & alamat.",
                                 flags=0x30)
        sys.exit(code)

    first_run = not CONF_FILE.exists()
    try:
        cfg = load_config()
    except PermissionError:
        if IS_WIN and not args.quiet:
            plat.message_box(f"Tidak bisa membaca {CONF_FILE}.\nJalankan sebagai administrator.", flags=0x10)
        raise
    if args.set:
        for kv in args.set:
            k, _, v = kv.partition("=")
            cfg[k.strip()] = parse_value(v.strip(), k.strip())
        normalize_tunnel(cfg)
        save_config(cfg)
        print(f"Config disimpan: {CONF_FILE}")
        if IS_WIN and plat.service_installed():
            import win_service
            win_service.signal_event(plat.EV_RELOAD)  # service memakai config baru
        elif IS_WIN:
            plat.signal_reload_other()   # host mode biasa yang sedang jalan memakai config baru
        return
    if args.show_config:
        print(json.dumps(cfg, indent=2))
        return
    if IS_WIN and args.reload_host:
        print("reload", plat.signal_reload_other())
        return
    if args.info_dump or args.info_selftest:
        src = InfoSource(service=IS_WIN and plat.service_installed())
        if args.info_selftest:
            import info_window
            w = info_window.InfoWindow(src)
            w.root.after(2500, w.root.destroy)
            w.run()
        i = src.info()
        print(json.dumps({**i, "title": src.title(), "password": bool(i["password"]), "token": bool(i["token"])}))
        return
    if args.list_monitors:
        print(json.dumps(list_monitors(), indent=2))
        return
    if IS_WIN:
        if args.autostart:
            plat.set_autostart(args.autostart == "on")
            print("Autostart", args.autostart)
            return
        if plat.service_installed():
            # mode penuh sudah jalan sebagai service: klik dua kali = lihat password & alamat
            print(info_text(cfg))
            if not args.quiet and not args.stop:
                show_info(InfoSource(service=True))
            return
        if args.stop:
            plat.signal_stop_other()
            return
        if not plat.single_instance():
            if args.quiet or args.console:
                return
            plat.release_instance()   # jangan menahan mutex: host baru (restart dari jendela ini) harus bisa jalan
            show_info(InfoSource(can_stop=True))   # host sudah jalan: tampilkan info + tombol Matikan
            return
        if not (args.quiet or args.console) and (first_run or not plat.autostart_enabled()):
            if plat.message_box(FULL_MODE_TEXT, flags=0x24) == 6:
                plat.release_instance()
                args.install_service = True
                code = win_install(args)
                if code == 0:
                    if plat.service_installed():
                        use_conf_dir(win_service_data_dir())   # config sekarang di ProgramData
                        show_info(InfoSource(service=True))
                    return
                plat.single_instance()
        setup_logging(args.console)
        host = Host(cfg, args)
        win_welcome(host, first_run, args.quiet or args.console)
        asyncio.run(host.main())
        return
    asyncio.run(Host(cfg, args).main())


if __name__ == "__main__":
    main()
