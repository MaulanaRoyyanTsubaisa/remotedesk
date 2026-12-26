"""Pipeline GStreamer: tangkap layar -> encode H.264 di GPU, tangkap audio -> Opus.

Semua berat (capture, scaling, encode) jalan di GPU/C; Python hanya meneruskan paket.
"""
import os
import shutil
import subprocess
import threading
import time

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import Gst, GstVideo  # noqa: E402

Gst.init(None)


STALL = 5.0      # detik tanpa frame = pipeline dianggap macet
QUIET = 12.0     # sumber sudah tersambung tapi belum mengirim gambar (layar diam/mati): ditunggu lebih lama
BAD_TTL = 600    # detik: setelah itu encoder yang dicoret boleh dicoba lagi
_bad = {}        # encoder -> waktu dicoret
_no_caps = {}    # encoder -> kapan terakhir formatnya tidak kunjung disepakati


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


def _has(el):
    return Gst.ElementFactory.find(el) is not None


def encoders(force=""):
    """Encoder yang boleh dipakai, urut prioritas: VA-API (AMD/Intel) -> NVENC -> x264 (CPU, cadangan).
    `vah264enc` hanya terdaftar kalau driver VA memang bisa encode H.264."""
    have = [k for k, els in (("va", ("vah264enc", "vapostproc")), ("nv", ("nvh264enc", "cudaconvertscale")),
                             ("x264", ("x264enc",))) if all(map(_has, els))]
    if not have:
        raise RuntimeError("tidak ada encoder H.264 di GStreamer (pasang gst-plugin-va / gst-plugins-ugly)")
    now = time.monotonic()
    ok = [k for k in have if now - _bad.get(k, -BAD_TTL) >= BAD_TTL]
    if not ok:
        log("Semua encoder pernah dicoret, dicoba lagi dari awal")
        _bad.clear()
        ok = have
    return sorted(ok, key=lambda k: k != force)   # pilihan pengguna didahulukan, sisanya cadangan


def _enc_desc(kind, w, h, fps, kbps):
    """Potongan pipeline: skala + ubah warna + encode. Bitrate/buffer diisi lewat _apply_rate."""
    gop = fps * 10
    if kind == "va":
        return (f"vapostproc ! video/x-raw(memory:VAMemory),format=NV12,width={w},height={h} "
                f"! vah264enc name=enc b-frames=0 ref-frames=1 key-int-max={gop} rate-control=cbr "
                f"bitrate={kbps} target-usage=6")
    if kind == "nv":
        return (f"cudaupload ! cudaconvertscale ! video/x-raw(memory:CUDAMemory),format=NV12,width={w},height={h} "
                f"! nvh264enc name=enc preset=p4 tune=ultra-low-latency rc-mode=cbr zerolatency=true "
                f"gop-size={gop} bitrate={kbps}")
    n = min(max(os.cpu_count() or 4, 2), 8)
    return (f"videoconvertscale n-threads={n} ! video/x-raw,format=I420,width={w},height={h} "
            f"! x264enc name=enc tune=zerolatency speed-preset=ultrafast key-int-max={gop} "
            f"bitrate={kbps} vbv-buf-capacity=250 threads={n}")


class VideoPipeline:
    """Semua kerja (mulai, awasi, ganti encoder) di thread sendiri: start() tidak pernah menahan asyncio
    (pipewiresrc bisa menunggu sampai 30 detik kalau sumbernya mati)."""

    def __init__(self, fd, node_id, width, height, fps, bitrate_kbps, on_frame, on_error,
                 force="", on_quiet=None, src=None):
        self.on_frame = on_frame
        self.on_error = on_error
        self.on_ready = None        # dipanggil sekali, tepat sebelum frame pertama (encoder sudah pasti)
        self.on_quiet = on_quiet    # dipanggil kalau sumber diam: mis. nyalakan monitor yang mati
        self.size = (width, height)
        self.fps = fps
        self.kbps = bitrate_kbps
        self.kinds = encoders(force)
        self.kind = self.kinds[0]
        self.fd = os.dup(fd) if src is None else None   # pegang sendiri, portal boleh ditutup duluan
        self.src = src or (f"pipewiresrc name=src fd={self.fd} path={node_id} keepalive-time=250")
        self.pipeline = self.enc = self.sink = None
        self._stopped = self._pending = False
        self._players = []
        self._unhook = lambda: None
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, daemon=True)

    # ---- laju: fps & bitrate ----
    def _apply_rate(self, force=False):
        """Pasang bitrate & buffer ke encoder. Properti yang dipakai di sini semuanya boleh diubah saat PLAYING."""
        # dari asyncio jangan menunggu: kalau pipeline sedang dibuat, nilai terbaru dipasang sendiri sesudahnya
        self._pending = True
        if not self._lock.acquire(blocking=force):
            return   # pemegang kunci akan memasang nilai terbaru setelah selesai
        try:
            self._pending = False
            enc, kind = self.enc, self.kind
            if enc is None:
                return
            # Layar dari portal ber-framerate variabel (0/1). vah264enc lalu menganggap 30 fps, jadi pada 60 fps
            # bitrate aslinya 2x lipat; x264enc memakai timestamp sehingga sudah benar.
            base = self._caps_fps or (30 if kind == "va" else self.fps)
            kbps = max(100, round(self.kbps * base / self.fps))
            old = self._enc_kbps
            # Setiap perubahan di vah264enc memulai GOP baru (keyframe): abaikan perubahan kecil
            if not force and (kbps == old or (kind == "va" and abs(kbps - old) < old * 0.1)):
                return
            self._enc_kbps = kbps
            props = [("bitrate", kbps)]
            if kind == "va":      # minimum yang diterima = setengah bitrate, di bawah itu diganti jadi 2x bitrate
                props.insert(0 if kbps > old else 1, ("cpb-size", kbps // 2 + 1))
            elif kind == "nv":
                props.append(("vbv-buffer-size", kbps // 4))
            for k, v in props:    # x264enc: vbv-buf-capacity dalam milidetik, ikut bitrate sendiri
                if enc.find_property(k):
                    enc.set_property(k, v)
        finally:
            self._lock.release()
            if self._pending:
                self._apply_rate()

    def set_bitrate(self, kbps, fps=None):
        """Ubah bitrate & batas fps langsung, tanpa memulai ulang pipeline."""
        self.kbps = max(100, int(kbps))
        self.fps = max(1, int(fps or self.fps))
        self._apply_rate()

    def _pace(self, pad, info, queue):
        """Batasi fps. `videorate max-rate` tidak berbuat apa-apa untuk sumber ber-framerate variabel (portal),
        jadi monitor 144 Hz akan di-encode 144 fps. Frame yang terlalu cepat ditahan sampai waktunya, dan
        diganti yang lebih baru kalau ada: perubahan terakhir di layar tidak pernah hilang."""
        gap = 1 / self.fps
        wait = self._due - gap / 4 - time.monotonic()
        if wait > 0:
            time.sleep(min(wait, 1))
            if queue.get_property("current-level-buffers"):
                return Gst.PadProbeReturn.DROP
        now = time.monotonic()
        try:
            if hasattr(info, "writable_object"):    # gst-python baru melarang mengubah buffer yang dipakai bersama
                with info.writable_object() as buf:
                    buf.pts, buf.dts = int(now * 1e9), Gst.CLOCK_TIME_NONE
            else:
                buf = info.get_buffer()
                buf.pts, buf.dts = int(now * 1e9), Gst.CLOCK_TIME_NONE
        except Exception as ex:   # waktu asli dari sumber masih bisa dipakai; jangan sampai framenya hilang
            if not self._n_in:
                log("Waktu frame tidak bisa diisi sendiri:", type(ex).__name__, ex)
        self._due = max(self._due, now - gap / 4) + gap
        self._t_in = now
        self._t_in0 = self._t_in0 or now
        self._n_in += 1
        return Gst.PadProbeReturn.OK

    # ---- jalan & awasi ----
    def _build(self):
        with self._lock:
            if self._stopped:
                return None
            self._caps_fps = None
            self._n_in = self._n_out = 0
            self._due = self._t_in0 = self._t_in = self._t_out = 0.0
            self._enc_kbps = self.kbps
            p = Gst.parse_launch(
                self.src + " ! queue name=q max-size-buffers=1 max-size-time=0 max-size-bytes=0 leaky=downstream ! "
                + _enc_desc(self.kind, *self.size, self.fps, self.kbps)
                + " ! h264parse config-interval=-1 ! video/x-h264,stream-format=byte-stream,alignment=au "
                  "! appsink name=sink emit-signals=true sync=false max-buffers=4 drop=false")
            if self.fd is not None:
                # Tanpa jam: pipewiresrc 1.6 ke bawah menahan tiap frame supaya telatnya sama dengan frame pertama
                # (frame pertama telat = delay itu menempel terus). Waktu frame diisi sendiri di _pace.
                p.use_clock(None)
            self.pipeline, self.enc, self.sink = p, p.get_by_name("enc"), p.get_by_name("sink")
        self._apply_rate(force=True)
        q, sink = p.get_by_name("q"), p.get_by_name("sink")
        pad = q.get_static_pad("src")
        probe = pad.add_probe(Gst.PadProbeType.BUFFER, self._pace, q)
        sig = sink.connect("new-sample", self._on_sample, p)
        self._unhook = lambda: (pad.remove_probe(probe), sink.disconnect(sig))
        return p

    def _play(self, p, res):
        if not self._stopped:
            res.append(p.set_state(Gst.State.PLAYING))
        if self._stopped or p is not self.pipeline:
            p.set_state(Gst.State.NULL)

    def _teardown(self, p):
        """Matikan pipeline; True kalau tuntas. Driver yang macet tidak boleh ikut membekukan host."""
        t = threading.Thread(target=p.set_state, args=(Gst.State.NULL,), daemon=True)
        t.start()
        t.join(2)
        return not t.is_alive()

    def _run(self):
        try:
            self._loop()
        finally:
            for t in self._players:   # fd baru boleh ditutup kalau tidak ada lagi yang sedang membukanya
                t.join()
            # lepas semua rujukan melingkar: kalau tidak, tiap pergantian video membocorkan beberapa fd
            self._unhook()
            self._unhook = self.pipeline = self.enc = self.sink = None
            self._players.clear()
            if self.fd is not None:
                os.close(self.fd)

    def _loop(self):
        while not self._stopped:
            kind, p, quick = self.kind, None, True
            try:
                p = self._build()
                if p is None:
                    break
                why, blame, quick = self._watch(p)
            except Exception as ex:
                why, blame = str(ex), True
            if self._stopped or why is None:
                break
            with self._lock:
                self.pipeline = self.enc = self.sink = None
            clean = self._teardown(p) if p else True
            self._unhook()
            self._unhook = lambda: None
            log(f"Video {kind}: {why}")
            if blame:
                _bad[kind] = time.monotonic()
                self.kinds = [k for k in self.kinds if k != kind]
                if quick and clean and self.kinds:   # gagal di awal: langsung encoder berikutnya
                    self.kind = self.kinds[0]
                    log(f"Encoder {kind} tidak bisa dipakai, ganti ke {self.kind}")
                    continue
            if not self._stopped:
                self.on_error(f"{kind}: {why}")
            break

    def _no_format(self):
        """Format tak kunjung disepakati: bisa PipeWire yang sedang lambat, bisa encoder yang tidak cocok.
        Sekali = coba lagi dengan encoder yang sama; dua kali dalam semenit = salahkan encodernya."""
        now, last = time.monotonic(), _no_caps.get(self.kind, -1e9)
        _no_caps[self.kind] = now
        return now - last < 60

    def _watch(self, p):
        """Tunggu sampai ada masalah. Hasil: (alasan, salah encoder?, boleh langsung ganti encoder?)."""
        res, bus, t0, asked = [], p.get_bus(), time.monotonic(), False
        self._players.append(threading.Thread(target=self._play, args=(p, res), daemon=True))
        self._players[-1].start()
        while not self._stopped:
            msg = bus.timed_pop_filtered(100 * Gst.MSECOND, Gst.MessageType.ERROR | Gst.MessageType.EOS)
            if self._stopped:
                break
            first = not self._n_out
            if msg and msg.type == Gst.MessageType.EOS:
                return "stream video selesai (EOS)", False, False
            if msg:
                err, dbg = msg.parse_error()
                text = f"{err.message} ({dbg})"
                # format ditolak / aliran dihentikan dari hilir: sumber yang melapor, encoder penyebabnya
                nego = any(k in text for k in ("negotiat", "input formats", "reason error"))
                source = msg.src is not None and msg.src.get_name() == "src"
                blame = (nego or not source) if first else not (nego or source)
                return text, blame, first
            if res and res[0] == Gst.StateChangeReturn.FAILURE and time.monotonic() - t0 > 1:
                return "pipeline tidak mau mulai", first, first   # pesan errornya sudah ditunggu di atas
            now = time.monotonic()
            idle = now - (self._t_out or self._t_in0 or t0)
            if idle < STALL:
                continue
            if self._n_in and self._t_in > self._t_out:
                return f"{STALL:g} detik tanpa frame padahal gambar layar masuk ({self._n_in} masuk, " \
                       f"{self._n_out} keluar)", True, False
            if self._n_in:
                return f"aliran layar berhenti {STALL:g} detik", False, False
            if p.get_by_name("q").get_static_pad("sink").get_current_caps() is None:
                return f"{STALL:g} detik tanpa frame: format gambar layar belum disepakati", \
                    self._no_format(), False
            if not asked:
                asked = True
                log("Sumber layar tersambung tapi belum mengirim gambar (layar diam/mati?)")
                if self.on_quiet:
                    self.on_quiet()
            if idle >= QUIET:
                return f"sumber layar tidak mengirim gambar {QUIET:g} detik", False, False
        return None, False, False

    def _on_sample(self, sink, p):
        sample = sink.emit("pull-sample")
        if sample is None or self._stopped or p is not self.pipeline:
            return Gst.FlowReturn.OK
        buf = sample.get_buffer()
        ok, info = buf.map(Gst.MapFlags.READ)
        if ok:
            data = bytes(info.data)
            buf.unmap(info)
            self._n_out += 1
            self._t_out = time.monotonic()
            if self._n_out == 1:
                self._first_frame()
            self.on_frame(data, not buf.has_flags(Gst.BufferFlags.DELTA_UNIT))
        return Gst.FlowReturn.OK

    def _first_frame(self):
        enc = self.enc
        if enc is None:   # keburu dihentikan
            return
        caps = enc.get_static_pad("sink").get_current_caps()
        ok, n, d = caps.get_structure(0).get_fraction("framerate") if caps else (False, 0, 1)
        self._caps_fps = n / d if ok and n else None
        self._apply_rate()
        if self.on_ready:
            self.on_ready()

    def request_keyframe(self):
        sink = self.sink
        if sink:
            sink.send_event(GstVideo.video_event_new_upstream_force_key_unit(Gst.CLOCK_TIME_NONE, True, 0))

    def mark_bad(self):
        """Klien melapor video encoder ini tidak bisa ditampilkan: jangan dipilih lagi (sampai BAD_TTL)."""
        _bad[self.kind] = time.monotonic()

    def start(self):
        self._thread.start()

    def stop(self):
        with self._lock:
            self._stopped = True
            p, self.enc = self.pipeline, None
        if p:
            self._teardown(p)


def default_monitor_source():
    """Nama sumber 'monitor' dari output audio default (suara yang sedang diputar)."""
    if shutil.which("pactl"):
        try:
            sink = subprocess.run(["pactl", "get-default-sink"], capture_output=True, text=True,
                                  timeout=3).stdout.strip()
            if sink:
                return sink + ".monitor"
        except Exception:
            pass
    return None


class AudioPipeline:
    def __init__(self, bitrate, on_packet, on_error):
        self.on_packet = on_packet
        self.on_error = on_error
        dev = default_monitor_source()
        dev_prop = f'device="{dev}" ' if dev else ""
        desc = (f"pulsesrc {dev_prop}buffer-time=20000 latency-time=5000 do-timestamp=true "
                f"! queue max-size-time=40000000 leaky=downstream "
                f"! audioconvert ! audioresample ! audio/x-raw,rate=48000,channels=2 "
                f"! opusenc bitrate={bitrate} frame-size=10 audio-type=restricted-lowdelay "
                f"! appsink name=sink emit-signals=true sync=false max-buffers=8 drop=true")
        self.pipeline = Gst.parse_launch(desc)
        self.sink = self.pipeline.get_by_name("sink")
        self.sig = self.sink.connect("new-sample", self._on_sample)

    def _on_sample(self, sink):
        buf = sink.emit("pull-sample").get_buffer()
        ok, info = buf.map(Gst.MapFlags.READ)
        if ok:
            self.on_packet(bytes(info.data))
            buf.unmap(info)
        return Gst.FlowReturn.OK

    def start(self):
        self.pipeline.set_state(Gst.State.PLAYING)

    def stop(self):
        self.pipeline.set_state(Gst.State.NULL)
        self.sink.disconnect(self.sig)   # rujukan melingkar: tanpa ini fd-nya bocor
        self.pipeline = self.sink = None
