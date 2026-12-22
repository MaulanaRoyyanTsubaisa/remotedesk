#!/usr/bin/env python3
"""Uji cepat host RemoteDesk yang sedang jalan: login, terima video (+audio), kirim input & clipboard.

    python tests/smoke_client.py http://127.0.0.1:8765 PASSWORD [--seconds 5] [--need-audio]

Keluar dengan kode 0 kalau semuanya beres. Laporan ringkas dicetak sebagai JSON.
"""
import argparse
import asyncio
import json
import sys
import time

import socket

from aiohttp import ClientSession, TCPConnector, WSMsgType
from aiohttp.resolver import ThreadedResolver


class Resolver(ThreadedResolver):
    """DNS runner CI kadang tidak mengenali alamat trycloudflare baru: tanya langsung ke DNS Cloudflare (DoH)."""
    note = None

    async def resolve(self, host, port=0, family=socket.AF_INET):
        try:
            return await super().resolve(host, port, family)
        except OSError as ex:
            async with ClientSession() as s:
                async with s.get("https://1.1.1.1/dns-query", params={"name": host, "type": "A"},
                                 headers={"accept": "application/dns-json"}) as r:
                    d = await r.json(content_type=None)
            ips = [a["data"] for a in d.get("Answer", []) if a["type"] == 1]
            Resolver.note = f"DNS sistem gagal ({ex}); DNS Cloudflare: status={d.get('Status')} {ips}"
            print(Resolver.note, file=sys.stderr)
            if not ips:
                raise
            return [{"hostname": host, "host": ip, "port": port, "family": socket.AF_INET, "proto": 0,
                     "flags": socket.AI_NUMERICHOST} for ip in ips]


def nal_types(au):
    out, i = [], 0
    while True:
        i = au.find(b"\x00\x00\x01", i)
        if i < 0 or i + 3 >= len(au):
            return out
        out.append(au[i + 3] & 0x1F)
        i += 3


async def run(url, pw, seconds, need_audio, clip_text, lock_after=0, sas=False):
    rep = {"auth": False, "hello": None, "frames": 0, "keyframes": 0, "first_key_has_sps": None,
           "first_frame_ms": None, "audio_packets": 0, "pong": False, "bytes": 0}
    ws_url = url.replace("http", "ws", 1).rstrip("/") + "/ws"
    async with ClientSession(connector=TCPConnector(resolver=Resolver())) as s:
        async with s.get(url) as r:
            rep["index_status"] = r.status
        async with s.ws_connect(ws_url, max_msg_size=0) as ws:
            t0 = time.monotonic()
            await ws.send_str(json.dumps({"pw": pw, "audio": True}))
            end = t0 + seconds
            sent_input = False
            locked_at = None
            rep["desks"] = []
            rep["frames_after_lock"] = 0
            while time.monotonic() < end:
                try:
                    msg = await ws.receive(timeout=max(0.1, end - time.monotonic()))
                except asyncio.TimeoutError:
                    break
                if msg.type == WSMsgType.TEXT:
                    m = json.loads(msg.data)
                    if m["t"] == "auth":
                        rep["auth"] = m["ok"]
                        if not m["ok"]:
                            break
                        rep["token"] = bool(m.get("tok"))
                    elif m["t"] == "hello":
                        rep["hello"] = {k: m.get(k) for k in ("w", "h", "encoder", "monitor", "os", "preset", "caps",
                                                              "desk")}
                        rep["desks"].append(f"{m.get('desk')}:{m.get('encoder')}")
                        rep["monitors"] = m.get("monitors")
                    elif m["t"] == "pong":
                        rep["pong"] = True
                        rep["host_fps"] = m.get("fps")
                    elif m["t"] == "clip":
                        rep["clip_from_host"] = m["v"][:50]
                elif msg.type == WSMsgType.BINARY:
                    d = msg.data
                    rep["bytes"] += len(d)
                    if d[0] == 1:
                        rep["frames"] += 1
                        if locked_at and time.monotonic() - locked_at > 1.5:
                            rep["frames_after_lock"] += 1
                        if rep["first_frame_ms"] is None:
                            rep["first_frame_ms"] = round((time.monotonic() - t0) * 1000)
                        if d[1]:
                            rep["keyframes"] += 1
                            if rep["first_key_has_sps"] is None:
                                rep["first_key_has_sps"] = 7 in nal_types(d[2:])
                                rep["first_key_nals"] = nal_types(d[2:])[:8]
                    elif d[0] == 2:
                        rep["audio_packets"] += 1
                else:
                    rep["closed"] = str(msg.type)
                    break
                if rep["frames"] and not sent_input:
                    sent_input = True
                    for x in (0.25, 0.5, 0.75):
                        await ws.send_str(json.dumps({"t": "m", "x": x, "y": 0.5}))
                    await ws.send_str(json.dumps({"t": "w", "dx": 0, "dy": 120}))
                    await ws.send_str(json.dumps({"t": "k", "c": "ShiftLeft", "d": True}))
                    await ws.send_str(json.dumps({"t": "k", "c": "ShiftLeft", "d": False}))
                    await ws.send_str(json.dumps({"t": "ping", "c": 1}))
                    await ws.send_str(json.dumps({"t": "kf"}))
                    if clip_text:
                        await ws.send_str(json.dumps({"t": "clip", "v": clip_text}))
                if lock_after and not locked_at and rep["frames"] and time.monotonic() - t0 > lock_after:
                    locked_at = time.monotonic()
                    await ws.send_str(json.dumps({"t": "lock"}))
                    if sas:
                        await asyncio.sleep(1.5)
                        await ws.send_str(json.dumps({"t": "sas"}))
            rep["fps"] = round(rep["frames"] / seconds, 1)
            rep["kbps"] = round(rep["bytes"] * 8 / 1000 / seconds)
    ok = (rep["auth"] and rep["hello"] and rep["frames"] > 0 and rep["keyframes"] > 0
          and rep["first_key_has_sps"] and rep["pong"] and (rep["audio_packets"] > 0 or not need_audio))
    ok = ok and rep.get("index_status") == 200
    if lock_after:
        # setelah dikunci: harus pindah ke desktop Winlogon dan gambar tetap mengalir
        rep["lock_sent"] = locked_at is not None
        ok = ok and locked_at is not None and rep["frames_after_lock"] > 0 \
            and any(d.startswith("Winlogon:") for d in rep["desks"])
    rep["ok"] = bool(ok)
    print(json.dumps(rep, indent=2))
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("password", nargs="?")
    # password acak bisa diawali "-" (token_urlsafe): --password=... aman dibaca argparse
    ap.add_argument("--password", dest="password_opt")
    ap.add_argument("--seconds", type=float, default=5)
    ap.add_argument("--need-audio", action="store_true")
    ap.add_argument("--clip", default="")
    ap.add_argument("--lock-after", type=float, default=0, help="kirim perintah kunci layar setelah N detik")
    ap.add_argument("--sas", action="store_true", help="kirim juga Ctrl+Alt+Del setelah kunci")
    a = ap.parse_args()
    sys.exit(0 if asyncio.run(run(a.url, a.password_opt or a.password, a.seconds, a.need_audio, a.clip, a.lock_after, a.sas)) else 1)


if __name__ == "__main__":
    main()
