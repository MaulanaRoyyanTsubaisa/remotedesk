#!/usr/bin/env python3
"""Uji pengatur laju (host/flow.py) dengan jam & jaringan simulasi, tanpa menunggu waktu nyata.

    python tests/flow_test.py
"""
import random
import sys
from collections import deque
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
import flow  # noqa: E402


def simulate(net, secs, limit=10000, fps=60, jitter=0.0, use=lambda t: 1.0, rtt=0.06):
    """net(t) -> kbps jaringan. Kembali [(t kirim, delay, kbps encoder)] untuk frame yang sampai."""
    rnd = random.Random(1)
    clock = [0.0]
    f = flow.Flow(lambda: clock[0])
    link, acks, out = deque(), deque(), []
    free = arrived = 0.0
    need_key, kbps = True, flow.START_KBPS
    for i in range(int(secs * 1000)):
        t = clock[0] = i / 1000
        while acks and acks[0][0] <= t:
            f.on_ack(acks.popleft()[1])
        if i % int(flow.TICK * 1000) == 1:
            kbps = f.tick(limit)
        if i % (1000 // fps) == 0:
            if f.blocked():
                need_key = True
            else:
                size = int(kbps * 125 / fps * (4 if need_key else use(t)))
                need_key = False
                f.on_send(size)
                link.append((t, size, kbps))
        while link:
            t0, size, k = link[0]
            start = max(free, t0)
            if start > t or not net(t):   # 0 = sinyal putus
                break
            start = t if not net(start) else start
            free = start + size / (net(start) * 125)
            link.popleft()
            arrived = max(arrived, free + rtt / 2 + rnd.random() ** 3 * jitter)
            out.append((t0, arrived - t0, k))
            acks.append((arrived + rtt / 2, len(out)))
    return out


def stats(out, a, b):
    d = sorted(x[1] for x in out if a <= x[0] < b)
    k = [x[2] for x in out if a <= x[0] < b]
    return d[len(d) // 2] * 1000, d[int(len(d) * .95)] * 1000, sum(k) / len(k), len(d) / (b - a)


def check(name, out, a, b, med, p95, kbps):
    m, p, k, fps = stats(out, a, b)
    ok = m <= med and p <= p95 and k >= kbps
    print(f"{'OK   ' if ok else 'GAGAL'} {name:34} delay {m:4.0f} ms (95%: {p:4.0f})  {k:6.0f} kbps  {fps:3.0f} fps")
    return ok


def main():
    r = []
    r.append(check("hotspot 4 Mbps", simulate(lambda t: 4000, 40), 5, 40, 100, 250, 2400))
    r.append(check("hotspot 2 Mbps", simulate(lambda t: 2000, 40), 8, 40, 120, 300, 1100))
    r.append(check("hotspot 4 Mbps, sinyal goyang", simulate(lambda t: 4000, 40, jitter=.08), 5, 40, 130, 300, 1800))
    r.append(check("wifi kencang", simulate(lambda t: 80000, 20), 8, 20, 50, 60, 9500))
    drop = simulate(lambda t: 8000 if t < 15 else 1500, 40)
    r.append(check("8 lalu jatuh ke 1.5 Mbps", drop, 20, 40, 150, 400, 700))
    up = simulate(lambda t: 1500 if t < 15 else 8000, 60)
    r.append(check("1.5 lalu pulih ke 8 Mbps", up, 45, 60, 100, 250, 4000))
    cut = simulate(lambda t: 0 if 15 <= t < 17 else 6000, 40)
    r.append(check("putus 2 detik lalu pulih", cut, 20, 40, 100, 250, 1500))
    idle = simulate(lambda t: 4000, 60, use=lambda t: .02 if t < 40 else 1)
    r.append(check("layar diam lalu video", idle, 43, 60, 120, 300, 2000))
    old = flow.Flow(lambda: 0.0)   # klien lama tanpa ack
    for _ in range(1000):
        old.on_send(1000)
    r.append(not old.blocked() and old.tick(10000) == 10000 and len(old.sent) == 0)
    print("OK    klien lama tanpa laporan" if r[-1] else "GAGAL klien lama")
    print("FLOW TEST", "OK" if all(r) else "GAGAL")
    sys.exit(0 if all(r) else 1)


if __name__ == "__main__":
    main()
