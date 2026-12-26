#!/usr/bin/env python3
"""Tes jalur video Linux (host/media.py) dengan encoder x264 sungguhan: gambar bisa di-decode dan tidak hitam,
bitrate/fps berubah sambil jalan, pengawas (watchdog), dan pindah encoder. Sumber layar diganti videotestsrc;
kalau pipewire + wireplumber terpasang, dites juga lewat pipewiresrc asli.

Butuh: gstreamer (base/good/bad/ugly/libav), python gi. Jalankan: python3 tests/linux_pipeline_test.py
"""
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

try:
    import gi  # noqa: F401
except ImportError:   # python3 bawaan tidak cocok dengan modul gi: cari python lain yang cocok
    for v in ("python3.12", "python3.13", "python3.14", "python3.11"):
        exe = f"/usr/bin/{v}"
        if os.path.exists(exe) and os.path.realpath(exe) != os.path.realpath(sys.executable) and \
                subprocess.run([exe, "-c", "import gi"], capture_output=True).returncode == 0:
            os.execv(exe, [exe, *sys.argv])
    sys.exit("python gi tidak ada")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "host"))
import media  # noqa: E402
from gi.repository import Gst  # noqa: E402

W, H = 1280, 720
real_desc, real_has = media._enc_desc, media._has


def source(fps=60, pattern="smpte", extra=""):
    """Seperti layar dari portal: BGRx dengan framerate variabel (0/1)."""
    return (f"videotestsrc name=src is-live=true pattern={pattern} ! "
            f"video/x-raw,format=BGRx,width={W},height={H},framerate={fps}/1 "
            f"! capssetter caps=video/x-raw,framerate=0/1 {extra}")


class Run:
    def __init__(self, src=None, fps=60, kbps=4000, fd=0, node=0, w=W, h=H, **kw):
        self.frames, self.errors, self.events = [], [], []
        self.v = media.VideoPipeline(fd, node, w, h, fps, kbps, self.frame, self.errors.append, src=src, **kw)
        self.v.on_ready = lambda: self.events.append(("ready", self.v.kind))
        t = time.monotonic()
        self.v.start()
        assert time.monotonic() - t < 0.2, "start() menahan pemanggil"

    def frame(self, data, key):
        self.events.append("frame")
        self.frames.append((time.monotonic(), data, key))

    def wait(self, cond, timeout):
        end = time.monotonic() + timeout
        while time.monotonic() < end and not cond():
            time.sleep(0.02)
        return cond()

    def rate(self, secs):
        """(fps, kbps) selama secs detik ke depan."""
        t = time.monotonic()
        time.sleep(secs)
        got = [f for f in self.frames if f[0] >= t]
        return len(got) / secs, sum(len(f[1]) for f in got) * 8 / 1000 / secs

    def stop(self):
        t = time.monotonic()
        self.v.stop()
        assert time.monotonic() - t < 1.9, "stop() macet"
        self.v._thread.join(3)
        n = len(self.frames)
        time.sleep(0.1)
        assert len(self.frames) == n, "masih ada frame sesudah stop()"


def decode(frames):
    """Decode aliran H.264; hasil: [(lebar, tinggi, luma terkecil, terbesar)] per frame."""
    with tempfile.NamedTemporaryFile(suffix=".h264") as f:
        f.write(b"".join(d for _, d, _ in frames))
        f.flush()
        p = Gst.parse_launch(f"filesrc location={f.name} ! h264parse ! avdec_h264 ! videoconvert "
                             f"! video/x-raw,format=GRAY8 ! appsink name=s sync=false")
        p.set_state(Gst.State.PLAYING)
        out, s = [], p.get_by_name("s")
        while (smp := s.emit("pull-sample")) is not None:
            c, b = smp.get_caps().get_structure(0), smp.get_buffer()
            y = b.extract_dup(0, b.get_size())[::97]
            out.append((c.get_value("width"), c.get_value("height"), min(y), max(y)))
        err = p.get_bus().pop_filtered(Gst.MessageType.ERROR)
        p.set_state(Gst.State.NULL)
        assert err is None, err.parse_error()
    return out


def check_picture(frames, w=W, h=H):
    pics = decode(frames)
    assert len(pics) == len(frames), f"{len(frames)} frame dikirim, {len(pics)} bisa di-decode"
    assert all(p[:2] == (w, h) for p in pics), pics[0]
    assert all(p[3] - p[2] > 100 for p in pics), "ada frame hitam/polos"
    return len(pics)


def reset(stall=5.0, quiet=12.0):
    media._bad.clear()
    media._enc_desc, media._has = real_desc, real_has
    media.STALL, media.QUIET = stall, quiet


def fake_va(desc):
    """Anggap mesin ini punya VA-API, dengan rantai encoder `desc`."""
    media._has = lambda el: el in ("vah264enc", "vapostproc") or (not el.startswith("nv") and real_has(el))
    media._enc_desc = lambda kind, *a: (desc or real_desc("va", *a)) if kind == "va" else real_desc(kind, *a)


def test_picture():
    r = Run(source(), force="x264")
    assert r.wait(lambda: len(r.frames) >= 60, 5), r.errors
    r.stop()
    assert r.events[0] == ("ready", "x264") and r.events[1] == "frame", r.events[:2]
    assert r.frames[0][2], "frame pertama harus keyframe"
    return f"{check_picture(r.frames)} frame {W}x{H} ter-decode, tidak hitam"


def test_live_rate():
    r = Run(source(pattern="snow"), kbps=8000, force="x264")
    r.wait(lambda: r.frames, 5)
    time.sleep(1)
    fps1, kb1 = r.rate(2)
    r.v.set_bitrate(1500, 60)
    time.sleep(0.7)
    fps2, kb2 = r.rate(2)
    r.v.set_bitrate(1500, 30)
    time.sleep(0.3)
    fps3, _ = r.rate(1.5)
    n = len(r.frames)
    r.v.request_keyframe()
    assert r.wait(lambda: any(f[2] for f in r.frames[n:]), 1), "request_keyframe tidak berpengaruh"
    r.stop()
    msg = f"{kb1:.0f} kbps@{fps1:.0f} -> {kb2:.0f} kbps@{fps2:.0f} -> {fps3:.0f} fps"
    assert not r.errors, r.errors
    assert 6000 < kb1 < 10000 and 1000 < kb2 < 2000 and fps1 > 50 and fps2 > 50 and 25 < fps3 < 35, msg
    assert sum(f[2] for f in r.frames[:n]) == 1, "ganti bitrate tidak boleh memulai ulang aliran"
    check_picture(r.frames)
    return msg


def test_fps_cap():
    r = Run(source(fps=144), fps=60, force="x264")
    r.wait(lambda: r.frames, 5)
    fps, _ = r.rate(1.5)
    r.stop()
    assert 54 < fps < 66, fps
    return f"sumber 144 fps dibatasi jadi {fps:.0f}"


def test_slow_source_ok():
    """Layar diam: hanya frame keepalive 4 fps. Pengawas tidak boleh salah menuduh."""
    reset(stall=1.0, quiet=2.0)
    r = Run(source(fps=4))
    time.sleep(3.5)
    r.stop()
    assert not r.errors and not media._bad and len(r.frames) >= 10, (r.errors, len(r.frames))
    return f"{len(r.frames)} frame, tanpa alarm"


def test_quiet_source():
    """Tersambung tapi tidak ada gambar (monitor mati): minta dinyalakan, encoder tidak dicoret."""
    reset(stall=0.6, quiet=1.5)
    asked = []
    r = Run(source(extra="! identity drop-probability=1"), on_quiet=lambda: asked.append(1))
    assert r.wait(lambda: r.errors, 4), "pengawas diam saja"
    r.stop()
    assert asked == [1] and not media._bad and len(r.errors) == 1, (asked, media._bad, r.errors)
    return r.errors[0]


def test_stall_midstream():
    reset(stall=1.0)
    r = Run(source(extra="! identity name=cut"))
    assert r.wait(lambda: len(r.frames) > 20, 5)
    r.v.pipeline.get_by_name("cut").set_property("drop-probability", 1.0)
    assert r.wait(lambda: r.errors, 4), "pengawas diam saja"
    r.stop()
    assert not media._bad, media._bad
    return r.errors[0]


def test_stall_encoder():
    """Encoder menerima gambar tapi tidak mengeluarkan apa-apa: dicoret, percobaan berikutnya memakai yang lain."""
    reset(stall=1.0)
    fake_va("videoconvert ! x264enc name=enc tune=zerolatency ! identity drop-probability=1")
    r = Run(source())
    assert r.v.kind == "va" and r.wait(lambda: r.errors, 4), "pengawas diam saja"
    r.stop()
    assert "va" in media._bad and not r.frames
    r2 = Run(source())
    assert r2.v.kind == "x264" and r2.wait(lambda: len(r2.frames) > 10, 4), r2.errors
    r2.stop()
    return r.errors[0]


def test_fallback():
    """VA ada di daftar tapi gagal: pipeline tidak bisa dibuat, lalu encoder error saat jalan."""
    out = []
    for name, desc in (("gagal dibuat", None if not real_has("vah264enc") else "tidakada name=enc"),
                       ("rusak saat jalan", "videoconvert ! identity error-after=2 ! x264enc name=enc")):
        reset()
        fake_va(desc)
        t = time.monotonic()
        r = Run(source())
        assert r.wait(lambda: len(r.frames) > 10, 4), (name, r.errors)
        r.stop()
        assert r.v.kind == "x264" and not r.errors and "va" in media._bad, (name, r.v.kind, r.errors)
        check_picture(r.frames)
        out.append(f"{name}: x264 dalam {r.frames[0][0] - t:.2f} s")
    return ", ".join(out)


def test_choice():
    reset()
    media._has = lambda el: True
    assert media.encoders() == ["va", "nv", "x264"] and media.encoders("x264")[0] == "x264"
    assert media.encoders("amf") == ["va", "nv", "x264"], "pilihan milik Windows diabaikan"
    r = []
    for _ in range(3):
        v = media.VideoPipeline(0, 0, W, H, 60, 4000, None, None, src="x")
        r.append(v.kind)
        v.mark_bad()
    assert r == ["va", "nv", "x264"] and media.encoders() == ["va", "nv", "x264"], r
    media._bad["va"] = time.monotonic() - media.BAD_TTL - 1
    media._bad["nv"] = time.monotonic()
    assert media.encoders() == ["va", "x264"]
    return "va -> nv -> x264 -> ulang"


def test_va_rate():
    """Angka yang diberikan ke vah264enc (perangkat VA tidak ada di sini, jadi hanya hitungannya)."""
    reset()
    media._has = lambda el: True
    v = media.VideoPipeline(0, 0, W, H, 60, 8000, None, None, src="x")
    sets = []
    v.enc = type("Enc", (), {"set_property": lambda s, k, x: sets.append((k, x)),
                             "find_property": lambda s, k: True})()
    v._caps_fps, v._enc_kbps = None, 8000
    v._apply_rate(force=True)
    v.set_bitrate(7900, 60)     # kecil: diabaikan supaya tidak memicu keyframe
    v.set_bitrate(4000, 30)     # fps separuh, bitrate separuh: jatah per frame sama
    v.set_bitrate(8000, 30)
    assert sets == [("bitrate", 4000), ("cpb-size", 2001), ("cpb-size", 4001), ("bitrate", 8000)], sets
    return "bitrate dihitung dari 30 fps, cpb-size >= setengahnya"


def test_pipewire():
    """pipewiresrc asli: daemon pribadi + sumber video; fd yang sama dipakai berulang, lalu sumbernya mati."""
    if not all(map(shutil.which, ("pipewire", "wireplumber", "pw-dump", "gst-launch-1.0", "dbus-daemon"))) \
            or not (real_has("pipewiresrc") and real_has("pipewiresink")):
        return "DILEWATI (pipewire/wireplumber tidak terpasang)"
    if not os.path.isdir("/run/systemd/seats"):
        return "DILEWATI (wireplumber butuh /run/systemd/seats)"
    reset(stall=1.5)
    d = tempfile.mkdtemp(prefix="rd-pw-")
    env = dict(os.environ, XDG_RUNTIME_DIR=d, XDG_CONFIG_HOME=d, XDG_STATE_HOME=d,
               DBUS_SESSION_BUS_ADDRESS=f"unix:path={d}/bus")
    procs = []

    def spawn(*cmd):
        procs.append(subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        return procs[-1]

    def until(fn, what):
        for _ in range(80):
            if (x := fn()) is not None:
                return x
            time.sleep(0.1)
        raise AssertionError(what)

    def node():
        try:
            for o in json.loads(subprocess.check_output(["pw-dump"], env=env, stderr=subprocess.DEVNULL)):
                if (o.get("info") or {}).get("props", {}).get("node.name") == "rdtest":
                    return o["id"]
        except (subprocess.CalledProcessError, ValueError):
            pass

    try:
        spawn("dbus-daemon", "--session", f"--address=unix:path={d}/bus", "--nofork", "--nopidfile")
        spawn("pipewire")
        until(lambda: os.path.exists(f"{d}/pipewire-0") or None, "pipewire tidak jalan")
        spawn("wireplumber")
        time.sleep(1)
        cam = spawn("gst-launch-1.0", "videotestsrc", "is-live=true", "!",
                    "video/x-raw,format=BGRx,width=640,height=480,framerate=30/1", "!", "pipewiresink", "mode=provide",
                    "stream-properties=props,node.name=rdtest,media.class=Video/Source")
        nid = until(node, "sumber pipewire tidak muncul")
        s = socket.socket(socket.AF_UNIX)
        s.connect(f"{d}/pipewire-0")
        fds = []
        for i in range(3):
            fds.append(len(os.listdir("/proc/self/fd")))
            r = Run(fd=s.fileno(), node=nid, w=640, h=480, fps=30)
            assert r.wait(lambda: len(r.frames) > 30, 5), (i, r.errors)
            if i < 2:
                r.stop()
                time.sleep(0.2)
        assert fds[2] <= fds[1], f"fd bocor tiap ganti video: {fds}"
        cam.send_signal(signal.SIGSTOP)   # layar diam: frame keepalive harus tetap jalan
        time.sleep(0.5)
        fps, _ = r.rate(2)
        assert 2 <= fps <= 6 and not r.errors, (fps, r.errors)
        cam.kill()
        assert r.wait(lambda: r.errors, 5), "sumber mati tidak dilaporkan"
        r.stop()
        assert not media._bad, media._bad
        check_picture(r.frames, 640, 480)
        return f"jalan 3x di fd yang sama, keepalive {fps:.1f} fps, sumber mati -> {r.errors[0][:60]}"
    finally:
        for p in reversed(procs):
            p.kill()
            p.wait()
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    t0, bad = time.monotonic(), 0
    for name, fn in [(k, f) for k, f in list(globals().items()) if k.startswith("test_")]:
        if len(sys.argv) > 1 and name not in sys.argv[1:]:
            continue
        reset()
        t = time.monotonic()
        try:
            res = fn()
            if "DILEWATI" in res and os.environ.get("CI"):
                raise RuntimeError(res)   # di CI semua harus benar-benar jalan
            print(f"OK    {name}: {res}  [{time.monotonic() - t:.1f} s]", flush=True)
        except Exception as ex:
            bad += 1
            print(f"GAGAL {name}: {type(ex).__name__}: {ex}", flush=True)
    print(f"{'ADA YANG GAGAL' if bad else 'SEMUA LULUS'} ({time.monotonic() - t0:.0f} s)")
    os._exit(bool(bad))
