"""Pengatur laju video per klien, supaya delay tetap kecil di jaringan lambat / naik-turun (mis. hotspot HP).

Klien melapor berapa paket video yang sudah sampai ({"t":"ack","n":...}). Dari situ host tahu berapa lama paket
di jalan. Antrean di jalan memanjang = bitrate terlalu besar: turunkan. Antrean sudah kelewat panjang: berhenti
mengirim sampai kosong, lalu lanjut dari keyframe (lebih baik loncat daripada menumpuk delay).
"""
import time
from collections import deque

MIN_KBPS = 500
START_KBPS = 4000     # mulai sedang, naik cepat kalau jaringannya kuat
QUEUE_OK = 0.04       # antrean di jalan (detik) yang dianggap lancar
QUEUE_BAD = 0.09      # lebih dari ini: bitrate diturunkan
STALL = 0.4           # paket tertua tertahan selama ini: berhenti mengirim dulu
TICK = 0.25


class Flow:
    def __init__(self, now=time.monotonic):
        self.now = now
        self.active = False       # klien lama yang tidak mengirim ack: perilaku lama
        self.sent = deque()       # (waktu kirim, byte) yang belum dilaporkan sampai
        self.n_sent = self.n_acked = 0
        self.base = deque()       # (waktu, latensi terkecil per tick) selama 30 detik
        self.lat = None           # latensi terkecil di tick ini
        self.bytes = 0            # byte yang sampai di tick ini
        self.t_tick = self.t_cut = now()
        self.t_first = None      # kapan paket video pertama dikirim
        self.t_pause = 0.0
        self.paused = False
        self.stalled = False
        self.kbps = START_KBPS
        self.step = 1.14          # langkah naik: cepat di awal sambungan, lebih hati-hati setelah pernah macet
        self.ceiling = None       # laju saat terakhir kali macet: di dekat sini naiknya pelan
        self.queue = 0.0

    def on_send(self, size):
        self.n_sent += 1
        self.t_first = self.t_first or self.now()
        if self.active or self.n_sent < 300:
            self.sent.append((self.now(), size))
        else:
            self.sent.clear()

    def on_ack(self, n):
        n = min(int(n), self.n_sent)
        if not self.active:
            self.active = True
            self.n_acked = self.n_sent - len(self.sent)
        now = self.now()
        while self.n_acked < n and self.sent:
            t, size = self.sent.popleft()
            self.n_acked += 1
            self.bytes += size
            if self.n_acked == n:
                self.lat = min(self.lat or 9e9, now - t)

    def base_latency(self):
        return min((v for _, v in self.base), default=self.lat or 0.1)

    def dead(self):
        """Tertahan > 2 detik: kemungkinan sambungan lama yang sudah putus, jangan ikut menentukan bitrate."""
        return self.paused and self.now() - self.t_pause > 2

    def blocked(self):
        """True = jangan kirim frame dulu, jalannya masih penuh."""
        if not self.active:
            return False
        age = self.now() - self.sent[0][0] if self.sent else 0
        if self.paused:
            self.paused = bool(self.sent)       # tunggu jalan benar-benar kosong
        elif age > self.base_latency() + STALL:
            self.paused = self.stalled = True
            self.t_pause = self.now()
        return self.paused

    def tick(self, limit):
        """Panggil tiap TICK detik. Kembali laju yang disarankan (kbps), paling besar `limit`."""
        now = self.now()
        dt, self.t_tick = max(now - self.t_tick, 1e-3), now
        got = self.bytes * 8 / 1000 / dt
        lat, self.lat, self.bytes = self.lat, None, 0
        stalled, self.stalled = self.stalled, False
        if not self.active:
            return limit
        if lat is not None:
            self.base.append((now, lat))
        while len(self.base) > 1 and now - self.base[0][0] > 30:
            self.base.popleft()
        self.queue = max(0.0, lat - self.base_latency()) if lat is not None else self.queue
        if stalled or self.queue > QUEUE_BAD:
            # layar diam: beberapa paket kecil yang telat (sinyal goyang) bukan tanda bitrate kebesaran
            if now - self.t_cut > 0.6 and (stalled or got > self.kbps * 0.2):
                self.t_cut = now
                self.ceiling = max(min(self.kbps, got), self.kbps * 0.5)
                self.kbps = min(self.kbps, self.ceiling) * (0.6 if stalled else 0.8)
        elif lat is not None and self.queue < QUEUE_OK and got > self.kbps * 0.7 and now - self.t_cut > 1.5:
            # hanya naik kalau laju sekarang memang terpakai (layar diam tidak membuktikan apa-apa)
            if self.ceiling is None:
                self.kbps *= self.step
            elif self.kbps < self.ceiling * 0.9:
                self.kbps *= 1.04
            else:
                self.kbps *= 1.01
                self.ceiling = max(self.ceiling, self.kbps)
                if now - self.t_cut > 8:        # sudah lama lancar: mungkin jaringannya membaik
                    self.ceiling, self.step = None, 1.05
        self.kbps = max(MIN_KBPS, min(self.kbps, limit))
        return self.kbps
