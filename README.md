<p align="center">
  <img src=".github/assets/banner.svg" alt="RemoteDesk" width="100%">
</p>

<p align="center">
  <a href="../../releases/latest"><img alt="Release" src="https://img.shields.io/github/v/release/MaulanaRoyyanTsubaisa/remotedesk?style=for-the-badge&color=6f95ff&label=rilis"></a>
  <img alt="Host" src="https://img.shields.io/badge/host-Windows%20%C2%B7%20Linux-36d6c3?style=for-the-badge&logo=linux&logoColor=white">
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
  <a href="#%EF%B8%8F-mode-penuh-windows">Mode penuh</a> ·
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
- Capture, scaling, dan encode **H.264 di GPU** (AMF · NVENC · QSV · VA-API · fallback x264)
- Tanpa B-frame, buffer 1 frame, frame lama **dibuang**, tidak pernah menumpuk
- Decode di klien **~5 ms** (WebCodecs, hardware)
- Host cuma **~14% satu core CPU** dan ~120 MB RAM

</td>
<td width="50%" valign="top">

### 🪶 Klien portable
- `RemoteDesk-App.exe`: **aplikasi native**, jendela dan decoder video sendiri, **tanpa browser, tanpa install, tanpa admin**
- `RemoteDesk.exe` **80 KB**: versi mini yang memakai Edge/Chrome bawaan Windows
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
- **Kualitas mengikuti jaringan**: di hotspot HP yang lambat, bitrate turun sendiri supaya delay tetap kecil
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
<tr>
<td colspan="2" valign="top">

### 🛡️ Kontrol penuh (host Windows, mode penuh)
- Jalan sebagai **service SYSTEM** sejak PC menyala: bisa login Windows dari jauh setelah restart
- **Layar kunci** tetap terlihat dan PIN/password bisa diketik; tombol **🔒 Kunci** dan **Ctrl+Alt+Del** di klien
- Jendela **UAC** dan aplikasi **Run as administrator** bisa diklik, tanpa batasan
- Windows Update **tidak restart sendiri** selama ada yang login, PC tidak sleep

</td>
</tr>
</table>

## 🚀 Mulai cepat

### 1a · PC rumah dengan Windows 10/11 (host)

1. Unduh **`RemoteDesk-Host-windows.zip`** dari [Releases](../../releases) dan ekstrak.
2. Klik dua kali **`RemoteDesk-Host.exe`** → **Pasang MODE PENUH? → Yes** → izinkan admin sekali → muncul jendela **RemoteDesk Host**: password, alamat, LAN, dan topik, masing-masing dengan tombol **Salin**, plus status tunnel langsung (hijau = tersambung).
3. Selesai. Klik dua kali lagi kapan saja untuk membuka jendela itu.

**Mode penuh** (service SYSTEM, cara kerjanya sama seperti RustDesk/Parsec):
- jalan sejak PC menyala, jadi setelah restart kamu bisa login Windows dari jauh
- layar kunci (Win+L) tetap terlihat dan bisa dibuka dari jauh
- jendela UAC dan aplikasi *Run as administrator* bisa diklik
- tombol **Ctrl+Alt+Del** dan **🔒 Kunci** di klien
- Windows Update tidak restart sendiri selama ada yang login, PC tidak sleep

Tanpa domain sendiri, alamatnya acak (`https://xxxx.trycloudflare.com`) dan berganti tiap host dinyalakan ulang. Klien menemukannya sendiri lewat `topic=`.

**Pakai domain tetap** (tanpa cmd):
1. [dash.cloudflare.com](https://dash.cloudflare.com) → **Zero Trust → Networks → Tunnels → Create a tunnel → Cloudflared**, beri nama `remotedesk`.
2. Salin perintah install yang berisi `eyJ...` (jangan dijalankan).
3. **Public Hostname**: `remote.domainkamu.com` → Service **HTTP** → `localhost:8765`.
4. Di jendela RemoteDesk Host, bagian **Pakai domain sendiri**: isi domain, tempel perintah tadi di Token (token diambil otomatis), lalu **Simpan & sambungkan**.

<details>
<summary>Lewat cmd</summary>

```bat
cloudflared.exe tunnel login
cloudflared.exe tunnel create remotedesk                          :: sekali saja
cloudflared.exe tunnel route dns remotedesk remote.domainkamu.com
cloudflared.exe tunnel token remotedesk
:: semua --set dalam SATU perintah; mode penuh langsung memakai config baru
RemoteDesk-Host.exe --set tunnel_token=eyJh... --set tunnel_hostname=remote.domainkamu.com
```
</details>

> **Halaman error Cloudflare?** **1033** = tunnel untuk alamat itu tidak jalan: domain dibuka padahal token belum diisi, atau alamat trycloudflare lama. **502** = Public Hostname belum diarahkan ke `HTTP localhost:8765`. Status dan penyebabnya tampil di jendela RemoteDesk Host.

<details>
<summary><b>Detail host Windows</b></summary>

| | |
|---|---|
| Capture | Desktop Duplication (`ddagrab`), frame tetap di GPU; cadangan GDI untuk VM/tanpa GPU |
| Encode | AMD AMF · NVIDIA NVENC · Intel QSV · Media Foundation · x264 (dipilih otomatis, dicoba berurutan) |
| Suara | WASAPI loopback → Opus 10 ms |
| Input | `SendInput` dengan scancode (Win, Alt+Tab, media key ikut) |
| Mode penuh | service `RemoteDeskHost` (SYSTEM) → worker SYSTEM di session layar, ikut pindah desktop Default ⇄ Winlogon; Ctrl+Alt+Del lewat `SendSAS` |
| Lainnya | clipboard Win32, cegah sleep selama terhubung |
| Perintah | `--show-config` · `--list-monitors` · `--set kunci=nilai` · `--install-service` · `--uninstall-service` · `--console` |
| Config & log | mode penuh: `C:\ProgramData\RemoteDesk` · mode biasa: `%APPDATA%\RemoteDesk` |

Kalau memilih **No** (mode biasa, tanpa admin): host jalan setelah login, layar kunci/UAC/aplikasi admin
tidak bisa di-remote.
</details>

### 1b · PC rumah dengan Arch Linux (host)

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
>
> Di PC sendiri, *"Unknown publisher"* di jendela izin admin bisa diganti nama pembuat dengan `Pasang-Penerbit.ps1` (ada di dalam zip): sertifikat dibuat dan dipercaya hanya di PC itu.
> Kalau exe diblokir kebijakan kantor, pakai `RemoteDesk-cadangan.cmd`: fungsinya sama, hanya tanpa penangkap tombol Windows/Alt+Tab.

### 3 · HP / tablet

Buka alamat host di Chrome, lalu login. Selesai. Toolbar sentuh muncul otomatis di bawah layar.

## 🛡️ Mode penuh (Windows)

Cara kerjanya sama seperti RustDesk/Parsec: satu service SYSTEM yang selalu jalan, lalu worker di layar yang sedang aktif.

```mermaid
flowchart LR
  SCM["Windows<br/>Service Control"] --> SV["Service RemoteDeskHost<br/>SYSTEM · session 0<br/>+ cloudflared"]
  SV -- "token SYSTEM<br/>di session layar" --> WK["Worker<br/>RemoteDesk-Host.exe --worker"]
  WK --> DF["Desktop Default<br/>(aplikasi, UAC)"]
  WK --> WL["Desktop Winlogon<br/>(layar kunci, Ctrl+Alt+Del)"]
  SV -. "SendSAS · LockWorkStation" .-> WL
```

- **Service** `RemoteDeskHost` (otomatis, restart sendiri kalau mati) memantau session layar dan menyalakan ulang worker saat user login/logout/ganti user.
- **Worker** jalan sebagai SYSTEM di session layar, mengikuti desktop input (Default ⇄ Winlogon ⇄ UAC) setiap 200 ms: video dan input ikut pindah sendiri.
- **Ctrl+Alt+Del** dikirim lewat `SendSAS`, **kunci layar** lewat `LockWorkStation` di session user.
- Saat dipasang, installer juga mengatur: `SoftwareSASGeneration=1`, Windows Update tidak auto-restart saat ada yang login (jam aktif 06–23), sleep/hibernate saat dicolok listrik dimatikan, firewall untuk port host (hanya jaringan Private).
- `RemoteDesk-Host.exe --uninstall-service` mengembalikan semuanya ke nilai sebelum dipasang dan memindahkan config kembali ke `%APPDATA%`.

| Lokasi | Isi |
|---|---|
| `C:\Program Files\RemoteDesk` | exe, ffmpeg, cloudflared |
| `C:\ProgramData\RemoteDesk` | `config.json`, `service.log` (service), `host.log` (worker) |

## 🧭 Cara kerja

```mermaid
flowchart LR
  subgraph R["🏠 PC rumah · Windows / Linux"]
    direction TB
    S["Layar<br/>DXGI · portal Wayland"] --> E["GPU encode<br/>H.264"]
    A["Suara<br/>WASAPI · PipeWire"] --> O["Opus 10 ms"]
    U["SendInput · uinput<br/>mouse + keyboard"]
    C["Clipboard"]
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
| Capture | Windows: Desktop Duplication (`ddagrab`) · Linux: xdg-desktop-portal ScreenCast + PipeWire |
| Video | Windows: ffmpeg → AMF / NVENC / QSV / Media Foundation · Linux: GStreamer → `vah264enc` / `nvh264enc` / `x264enc`; CBR, tanpa B-frame |
| Audio | Windows: WASAPI loopback · Linux: `pulsesrc` monitor; → Opus 10 ms |
| Transport | WebSocket biner di atas HTTPS, `TCP_NODELAY`, buang frame lama saat jaringan tersendat |
| Input | Windows: `SendInput` scancode · Linux: `/dev/uinput` (pointer absolut + keyboard); dari kode `KeyboardEvent.code` |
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
| <kbd>End</kbd> | Kirim **Ctrl+Alt+Del** ke PC rumah (host Windows mode penuh) |
| <kbd>L</kbd> | **Kunci** layar PC rumah (host Windows) |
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

Linux: `~/.config/remotedesk/config.json` · Windows mode penuh: `C:\ProgramData\RemoteDesk\config.json` ·
Windows mode biasa: `%APPDATA%\RemoteDesk\config.json`
(ubah langsung dengan `--set kunci=nilai`; di mode penuh service langsung memuat ulang config).

| Kunci | Default | Arti |
|---|---|---|
| `password` | acak | Password login |
| `port` | `8765` | Port lokal |
| `preset` | `hd` | `hemat` 720p30 · `hd` 1080p60 · `jernih` resolusi asli 60 fps (pilihan terakhir diingat) |
| `monitor` | kosong | Monitor yang di-stream: merek/model (`Xiaomi`) atau port (`DP-2`). Kosong berarti monitor terbesar |
| `tunnel` | `true` | Buka Cloudflare Tunnel |
| `tunnel_name` | kosong | Nama named tunnel untuk alamat tetap |
| `tunnel_hostname` | kosong | Domain tetap, misalnya `remote.domainkamu.com` |
| `tunnel_token` | kosong | Pengganti `tunnel_name` tanpa file kredensial (`cloudflared tunnel token <nama>`), praktis untuk host Windows |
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
restart dengan `systemctl --user restart remotedesk` (Windows: pakai `tunnel_token`, lihat [Mulai cepat](#1a--pc-rumah-dengan-windows-1011-host)), dan isi `url=https://remote.domainkamu.com` di `RemoteDesk.ini`.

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
├── host/
│   ├── remotedesk_host.py    # inti (sama untuk semua OS): server, tunnel, clipboard, file
│   ├── flow.py               # laju video mengikuti jaringan tiap klien (laporan paket yang sampai)
│   ├── plat_windows.py       # Windows: DXGI/ffmpeg, WASAPI, SendInput, clipboard, desktop aktif
│   ├── win_service.py        # Windows mode penuh: service SYSTEM, worker per session, installer
│   ├── info_window.py        # Windows: jendela info (password, alamat, tombol Salin, status tunnel)
│   ├── plat_linux.py         # Linux: portal + GStreamer, uinput, wl-clipboard
│   ├── media.py · portal.py · input_linux.py   # bagian Linux
│   ├── windows/BACA-SAYA.txt # panduan di dalam zip host Windows
│   ├── tools/remotedesk-picker
│   └── web/index.html        # klien (decoder, toolbar, pengaturan)
├── tests/                    # uji inti (backend palsu) + smoke test host sungguhan
├── .github/workflows/        # build & uji host Windows (mode biasa + mode penuh) di runner Windows
├── client-native/
│   └── remotedesk_client.py  # aplikasi klien native (SDL2 + ffmpeg), jadi RemoteDesk-App.exe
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

Ya. Selama ada klien terhubung, host mencegah PC tidur. Di Windows mode penuh PC boleh terkunci bahkan belum login (setelah restart): layar kunci terlihat dan PIN/password bisa diketik dari jauh. Di mode biasa Windows jangan dikunci. Di Linux layar boleh terkunci (password lock screen bisa diketik dari jarak jauh).
</details>

<details>
<summary><b>Ctrl+Alt+Del dan Win+L tidak terkirim?</b></summary>

Dua kombinasi itu selalu dipegang Windows PC kantor sendiri. Pakai tombol **Ctrl+Alt+Del** / **🔒** di toolbar, atau Ctrl+Alt+Shift+End / Ctrl+Alt+Shift+L (host Windows mode penuh).
</details>

<details>
<summary><b>Berapa latensinya?</b></summary>

Lewat internet sekitar 30–60 ms, tergantung jarak ke server Cloudflare terdekat. Di satu jaringan (isi `url=http://IP:8765`) jauh lebih kecil.
</details>

## 🗺 Rencana

- [ ] Jalur P2P/UDP (WebRTC) untuk latensi lebih rendah
- [x] Host Windows (DXGI + encode GPU AMD/NVIDIA/Intel)
- [x] Mode penuh Windows: layar kunci, UAC, aplikasi admin, Ctrl+Alt+Del, anti auto-restart
- [ ] Clipboard gambar
- [ ] Multi-monitor sekaligus dalam satu jendela

## 📄 Lisensi

[MIT](LICENSE) © Maulana Royyan Tsubaisa
