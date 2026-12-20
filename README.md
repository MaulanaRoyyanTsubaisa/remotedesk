<p align="center">
  <img src=".github/assets/banner.svg" alt="RemoteDesk" width="100%">
</p>

<p align="center">
  <a href="../../releases/latest"><img alt="Release" src="https://img.shields.io/github/v/release/MaulanaRoyyanTsubaisa/remotedesk?style=for-the-badge&color=6f95ff&label=rilis"></a>
  <img alt="Host" src="https://img.shields.io/badge/host-Linux%20%C2%B7%20Wayland-36d6c3?style=for-the-badge&logo=linux&logoColor=white">
  <img alt="Klien" src="https://img.shields.io/badge/klien-Windows%20%C2%B7%20HP%20%C2%B7%20browser-6f95ff?style=for-the-badge&logo=windows&logoColor=white">
  <img alt="License" src="https://img.shields.io/github/license/MaulanaRoyyanTsubaisa/remotedesk?style=for-the-badge&color=8a8fa3">
</p>

<p align="center">
  <b>Kontrol PC rumah dari mana saja</b>: PC kantor yang dikunci admin, laptop, atau HP.<br>
  Tanpa Tailscale, tanpa port forwarding, tanpa install di sisi klien.
</p>

<p align="center">
  <a href="#-mulai-cepat">Mulai cepat</a> ·
  <a href="#-fitur">Fitur</a> ·
  <a href="#-cara-kerja">Cara kerja</a> ·
  <a href="#%EF%B8%8F-shortcut">Shortcut</a> ·
  <a href="#-pengaturan-host">Pengaturan</a> ·
  <a href="#-faq">FAQ</a>
</p>

---

## ✨ Fitur

<table>
<tr>
<td width="50%" valign="top">

### ⚡ Cepat & ringan
- Capture, scaling, dan encode **H.264 di GPU** (VA-API · NVENC · fallback x264)
- Tanpa B-frame, buffer 1 frame, frame lama **dibuang**, tidak pernah menumpuk
- Decode di klien **~5 ms** (WebCodecs, hardware)
- Host cuma **~14% satu core CPU** dan ~120 MB RAM

</td>
<td width="50%" valign="top">

### 🪶 Klien portable
- `RemoteDesk.exe` **80 KB**: klik dan jalan, **tanpa install, tanpa admin**
- Memakai Edge/Chrome yang sudah ada di Windows sebagai mesin decode
- Bisa juga dari **HP** atau browser mana pun yang mendukung WebCodecs
- Jendela bebas digeser, diubah ukuran, dan di-**split screen**

</td>
</tr>
<tr>
<td valign="top">

### ⌨️ Input seperti duduk di depan PC
- Mouse, scroll, dan touchpad, plus **semua tombol keyboard**
- Tombol **Windows, Alt+Tab, Alt+F4, Ctrl+W** ikut terkirim, **tanpa harus layar penuh**
- Di HP: mode **Langsung** atau **Touchpad**, toolbar klik kanan/dobel/drag/scroll, Ctrl/Shift/Alt/Win sekali-pakai atau terkunci

</td>
<td valign="top">

### 🔁 Clipboard, file, suara
- **Clipboard dua arah**: copy di satu sisi, paste di sisi lain
- **Kirim file** dengan seret-lepas ke jendela, **ambil file** lewat penjelajah folder rumah
- Suara PC rumah lewat **Opus 10 ms**, latensi rendah
- Ganti **monitor** dan **kualitas** dari klien, tanpa klik apa pun di rumah

</td>
</tr>
<tr>
<td valign="top">

### 🌐 Tembus jaringan mana pun
- **Cloudflare Tunnel** (gratis): tembus CGNAT, tanpa buka port
- Alamat tetap dengan domain sendiri, atau alamat acak yang dititipkan ke ntfy.sh
- Lewat **HTTPS** biasa, jadi lolos jaringan kantor yang ketat

</td>
<td valign="top">

### 🔐 Aman secukupnya
- Login wajib pakai password; salah 8× → IP diblokir 5 menit
- Akses file hanya setelah login dan **hanya di folder home**
- Saat ada yang terhubung, PC rumah tidak tidur dan layar tidak mati

</td>
</tr>
</table>

## 🚀 Mulai cepat

### 1 · PC rumah (host, Arch Linux)

```bash
git clone https://github.com/MaulanaRoyyanTsubaisa/remotedesk.git
cd remotedesk
./install-host-arch.sh
```

Script ini memasang dependensi, menyalin host ke `~/.local/share/remotedesk`, memasang service
`remotedesk` yang otomatis jalan setiap login, lalu menampilkan **password** dan **topik**.

```bash
python3 ~/.local/share/remotedesk/remotedesk_host.py --show-config   # lihat password & topik
journalctl --user -u remotedesk -f                                   # log
```

### 2 · PC kantor / laptop (klien Windows)

1. Unduh **`RemoteDesk-klien-windows.zip`** dari [Releases](../../releases/latest), lalu ekstrak ke folder mana saja (Documents, Desktop, flashdisk).
2. Buka `RemoteDesk.ini`, isi `url=` dengan alamat host kamu (atau `topic=` kalau tidak memakai domain sendiri).
3. Klik dua kali **`RemoteDesk.exe`**, masukkan password, lalu centang *Ingat di perangkat ini*.

> [!TIP]
> Kalau muncul SmartScreen *"Windows protected your PC"*, klik **More info → Run anyway** (tidak butuh admin).
> Kalau exe diblokir kebijakan kantor, pakai `RemoteDesk-cadangan.cmd`: fungsinya sama, hanya tanpa penangkap tombol Windows/Alt+Tab.

### 3 · HP / tablet

Buka alamat host di Chrome, lalu login. Selesai. Toolbar sentuh muncul otomatis di bawah layar.

## 🧭 Cara kerja

```mermaid
flowchart LR
  subgraph R["🏠 PC rumah · Linux"]
    direction TB
    S["Layar<br/>xdg-desktop-portal"] --> E["GPU encode<br/>H.264"]
    A["Suara<br/>PipeWire"] --> O["Opus 10 ms"]
    U["uinput<br/>mouse + keyboard"]
    C["Clipboard<br/>wl-clipboard"]
    E & O --> H["Host · aiohttp<br/>WebSocket"]
    H --> U
    H <--> C
  end
  H <== "HTTPS / WSS" ==> T["☁️ Cloudflare Tunnel"]
  T <== "HTTPS / WSS" ==> K
  subgraph W["🏢 Klien · Windows / HP"]
    K["RemoteDesk.exe<br/>jendela app Edge"] --> D["WebCodecs<br/>decode GPU"]
    K --> X["Hook keyboard<br/>Win · Alt+Tab"]
  end
```

| Lapisan | Teknologi |
|---|---|
| Capture | xdg-desktop-portal ScreenCast + PipeWire (token disimpan, monitor dipilih otomatis tanpa klik) |
| Video | GStreamer → `vah264enc` / `nvh264enc` / `x264enc`, CBR, tanpa B-frame |
| Audio | `pulsesrc` monitor → `opusenc` 10 ms |
| Transport | WebSocket biner di atas HTTPS, `TCP_NODELAY`, buang frame lama saat jaringan tersendat |
| Input | `/dev/uinput` (pointer absolut + keyboard), dari kode `KeyboardEvent.code` |
| Klien | C (WinHTTP + low-level keyboard hook) → Edge `--app`, decode WebCodecs |
| Jaringan | Cloudflare named tunnel (alamat tetap) atau quick tunnel + ntfy.sh |

## ⌨️ Shortcut

Semua shortcut lokal memakai **`Ctrl` + `Alt` + `Shift`** + huruf, dan tidak dikirim ke PC rumah.
Arahkan mouse ke tombol toolbar untuk melihat shortcut-nya.

| Tombol | Fungsi |
|:---:|---|
| <kbd>S</kbd> | Buka/tutup pengaturan |
| <kbd>F</kbd> | Layar penuh ⇄ jendela |
| <kbd>K</kbd> | Tombol sistem (Win, Alt+Tab) ke 🏠 rumah / 🏢 kantor. Matikan untuk Win+←/→ split screen di kantor |
| <kbd>B</kbd> | Tampilkan/sembunyikan toolbar |
| <kbd>M</kbd> | Suara nyala/mati |
| <kbd>V</kbd> | Ketik isi clipboard (untuk aplikasi yang menolak paste) |
| <kbd>O</kbd> | Ambil file dari PC rumah |
| <kbd>Q</kbd> | Putuskan |

<details>
<summary><b>📱 Gestur di HP</b></summary>

| Mode | Gerakan | Hasil |
|---|---|---|
| Langsung | ketuk · tahan · geser 1 jari · geser 2 jari | klik · klik kanan · drag · scroll |
| Touchpad | geser · ketuk · ketuk 2 jari · tahan lalu geser | gerak kursor · klik · klik kanan · drag |

Tombol toolbar (**Kanan, Tengah, 2×, Drag, Scroll, Ctrl, Shift, Alt, Win**): ketuk 1× berarti berlaku untuk satu sentuhan, ketuk 2× berarti terkunci 🔒, ketuk lagi berarti mati.

</details>

## 🛠 Pengaturan host

`~/.config/remotedesk/config.json`

| Kunci | Default | Arti |
|---|---|---|
| `password` | acak | Password login |
| `port` | `8765` | Port lokal |
| `preset` | `hd` | `hemat` 720p30 · `hd` 1080p60 · `jernih` resolusi asli 60 fps (pilihan terakhir diingat) |
| `monitor` | kosong | Monitor yang di-stream: merek/model (`Xiaomi`) atau port (`DP-2`). Kosong berarti monitor terbesar |
| `tunnel` | `true` | Buka Cloudflare Tunnel |
| `tunnel_name` | kosong | Nama named tunnel untuk alamat tetap |
| `tunnel_hostname` | kosong | Domain tetap, misalnya `remote.domainkamu.com` |
| `ntfy_topic` | acak | Topik tempat alamat quick tunnel dititipkan |
| `audio_kbps` | `128` | Bitrate suara |

<details>
<summary><b>🌐 Pakai domain sendiri (alamat tetap)</b></summary>

```bash
cloudflared tunnel login
cloudflared tunnel create remotedesk
cloudflared tunnel route dns remotedesk remote.domainkamu.com
```

Lalu isi `"tunnel_name": "remotedesk"` dan `"tunnel_hostname": "remote.domainkamu.com"` di config,
restart dengan `systemctl --user restart remotedesk`, dan isi `url=https://remote.domainkamu.com` di `RemoteDesk.ini`.

</details>

<details>
<summary><b>🔨 Build ulang exe klien</b></summary>

```bash
cd client-windows/src
zig cc -target x86_64-windows-gnu -Os -s -municode -Wl,--subsystem,windows \
  -o ../dist/RemoteDesk.exe launcher.c app.rc -lwinhttp
```

</details>

## 📁 Struktur

```
remotedesk/
├── host/                     # host Linux (Python + GStreamer)
│   ├── remotedesk_host.py    # server, tunnel, clipboard, file
│   ├── media.py              # pipeline video & audio
│   ├── portal.py             # xdg-desktop-portal ScreenCast
│   ├── input_linux.py        # uinput mouse & keyboard
│   ├── tools/remotedesk-picker
│   └── web/index.html        # klien (decoder, toolbar, pengaturan)
├── client-windows/
│   ├── src/                  # launcher C + ikon
│   └── dist/                 # RemoteDesk.ini + cadangan .cmd
└── install-host-arch.sh
```

## ❓ FAQ

<details>
<summary><b>Kenapa tidak pakai Tailscale / Parsec / RustDesk / Moonlight?</b></summary>

Di PC kantor tidak bisa install apa pun dan tidak punya admin. RemoteDesk cukup exe portable 80 KB yang lewat HTTPS biasa,
jadi jalan di jaringan kantor yang ketat sekalipun.
</details>

<details>
<summary><b>PC rumah harus menyala terus?</b></summary>

Ya, dan harus sudah login. Layar boleh terkunci: password lock screen bisa diketik dari jarak jauh. Selama ada klien terhubung, host mencegah PC tidur.
</details>

<details>
<summary><b>Ctrl+Alt+Del dan Win+L tidak terkirim?</b></summary>

Dua kombinasi itu selalu dipegang Windows sendiri dan tidak bisa dicegat aplikasi biasa.
</details>

<details>
<summary><b>Berapa latensinya?</b></summary>

Lewat internet sekitar 30–60 ms, tergantung jarak ke server Cloudflare terdekat. Di satu jaringan (isi `url=http://IP:8765`) jauh lebih kecil.
</details>

## 🗺 Rencana

- [ ] Jalur P2P/UDP (WebRTC) untuk latensi lebih rendah
- [ ] Host Windows
- [ ] Clipboard gambar

## 📄 Lisensi

[MIT](LICENSE) © Maulana Royyan Tsubaisa
