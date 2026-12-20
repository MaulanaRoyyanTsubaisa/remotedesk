#!/usr/bin/env python3
"""Uji inti host (remotedesk_host.py) tanpa layar sungguhan: backend palsu menggantikan plat_linux.

    python tests/fake_core_test.py
"""
import asyncio
import os
import sys
import tempfile
import threading
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "host"))
sys.path.insert(0, str(ROOT / "tests"))
TMP = Path(tempfile.mkdtemp())

calls = []
fake = types.ModuleType("plat_linux")
fake.NAME = "fake"
fake.config_dir = lambda: TMP
fake.home_dir = Path.home
fake.cloudflared_exe = lambda: None
fake.list_monitors = lambda: [
    {"name": "DP-1", "label": "Samsung (1920x1080)", "desc": "DP-1 Samsung Odyssey", "brand": "Samsung Odyssey", "w": 1920, "h": 1080},
    {"name": "DP-2", "label": "Xiaomi Mi Monitor (2560x1440)", "desc": "DP-2 Xiaomi Corporation Mi Monitor", "brand": "Xiaomi Corporation Mi Monitor", "w": 2560, "h": 1440},
]
SPS = b"\x00\x00\x00\x01\x67\x64\x00\x28\xac"
PPS = b"\x00\x00\x00\x01\x68\xee\x3c\x80"


class FakeVideo:
    kind = "fake"

    def __init__(self, w, h, fps, on_frame):
        self.fps, self.on_frame, self.stop_ev = fps, on_frame, threading.Event()

    def start(self):
        def run():
            n = 0
            while not self.stop_ev.wait(1 / self.fps):
                key = n % self.fps == 0
                au = (SPS + PPS + b"\x00\x00\x00\x01\x65" if key else b"\x00\x00\x00\x01\x41") + bytes(200)
                self.on_frame(au, key)
                n += 1
        threading.Thread(target=run, daemon=True).start()

    def request_keyframe(self):
        calls.append("kf")

    def stop(self):
        self.stop_ev.set()


class FakeInput:
    def __getattr__(self, name):
        return lambda *a: calls.append((name,) + a)


class FakeScreen:
    def __init__(self, name, conf_dir):
        calls.append(("screen", name))
        self.name, self.size = name, (2560, 1440) if name == "DP-2" else (1920, 1080)

    def make_input(self):
        return FakeInput()

    def video(self, w, h, fps, kbps, on_frame, on_error):
        calls.append(("video", w, h, fps))
        return FakeVideo(w, h, fps, on_frame)

    def close(self):
        pass


class FakeAudio:
    def __init__(self, bitrate, on_packet, on_error):
        self.on_packet, self.stop_ev = on_packet, threading.Event()

    def start(self):
        threading.Thread(target=lambda: [self.on_packet(b"\xfc" + bytes(40))
                                         for _ in iter(lambda: not self.stop_ev.wait(0.01), False)],
                         daemon=True).start()

    def stop(self):
        self.stop_ev.set()


class FakeAwake:
    def set(self, on):
        calls.append(("awake", on))


async def fake_clip_watch(on_text):
    await asyncio.sleep(1.5)
    await on_text("teks dari rumah")
    await asyncio.sleep(3600)


fake.Screen, fake.AudioPipeline, fake.Awake = FakeScreen, FakeAudio, FakeAwake
fake.set_clipboard = lambda t: calls.append(("clip", t)) or True
fake.clipboard_watch = fake_clip_watch
sys.modules["plat_linux"] = fake

import remotedesk_host as rh  # noqa: E402
import smoke_client  # noqa: E402


async def main():
    cfg = rh.load_config()
    cfg.update(port=18765, tunnel=False, monitor="Xiaomi Corporation Mi Monitor")
    args = types.SimpleNamespace(bind="127.0.0.1", no_tunnel=True)
    host = rh.Host(cfg, args)
    task = asyncio.ensure_future(host.main())
    await asyncio.sleep(0.5)
    ok = await smoke_client.run("http://127.0.0.1:18765", cfg["password"], 3, True, "dari kantor")
    bad = await smoke_client.run("http://127.0.0.1:18765", "salah", 1.5, False, "")
    assert ok, "smoke gagal"
    assert not bad, "password salah diterima"
    assert ("screen", "DP-2") in calls, calls[:5]           # pencocokan monitor per kata
    assert ("video", 1920, 1080, 60) in calls              # preset hd dari 2560x1440
    assert ("clip", "dari kantor") in calls
    assert any(c[0] == "move" for c in calls if isinstance(c, tuple))
    assert any(c[:2] == ("key", "ShiftLeft") for c in calls if isinstance(c, tuple))
    assert ("awake", True) in calls
    await asyncio.sleep(0.3)
    assert ("awake", False) in calls
    os.kill(os.getpid(), 2)  # SIGINT -> host berhenti rapi
    await asyncio.wait_for(task, 5)
    print("FAKE CORE TEST OK")


asyncio.run(main())
