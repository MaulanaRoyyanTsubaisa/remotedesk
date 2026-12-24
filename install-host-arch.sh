#!/usr/bin/env bash
# Pasang RemoteDesk host di PC rumah (Arch Linux, Wayland/Hyprland).
# Aman dijalankan berulang (untuk update juga).
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)/host"
DEST="$HOME/.local/share/remotedesk"

# Dari jauh (tanpa terminal) tidak ada yang bisa mengetik password sudo: kerjakan yang tidak butuh sudo saja
can_sudo() { [ -t 0 ] || sudo -n true 2>/dev/null; }

echo "==> Paket yang dibutuhkan"
# mesa membawa driver VA-API AMD (dulu paket terpisah libva-mesa-driver): tanpa itu encode jatuh ke CPU
PKGS=(python python-gobject python-aiohttp python-evdev
  gstreamer gst-plugins-base gst-plugins-good gst-plugins-bad gst-plugins-ugly
  gst-plugin-pipewire gst-plugin-va libva-mesa-driver libva-utils
  pipewire wireplumber pipewire-pulse libpulse xdg-desktop-portal wl-clipboard cloudflared)
if [ "${XDG_CURRENT_DESKTOP:-}" = "Hyprland" ] || command -v hyprctl >/dev/null; then
  PKGS+=(xdg-desktop-portal-hyprland)
fi
# -T: hanya yang belum ada (paket pengganti seperti mesa-git / *-hyprland-git ikut dihitung)
mapfile -t MISSING < <(pacman -T "${PKGS[@]}" || true)
if [ ${#MISSING[@]} -gt 0 ] && ! can_sudo; then
  if ! /usr/bin/python3 -c 'import gi, aiohttp, evdev; gi.require_version("Gst", "1.0"); from gi.repository import Gst
Gst.init(None); assert all(map(Gst.ElementFactory.find, ("pipewiresrc", "h264parse", "x264enc")))' 2>/dev/null; then
    echo "Paket wajib belum lengkap (${MISSING[*]}) dan tidak ada terminal untuk password sudo."
    echo "Tidak ada yang diubah. Jalankan skrip ini langsung dari terminal."
    exit 1
  fi
  echo "    DILEWATI, butuh password sudo: ${MISSING[*]}"
elif [ ${#MISSING[@]} -gt 0 ]; then
  if ! sudo pacman -S --needed --noconfirm "${MISSING[@]}"; then
    echo "Gagal memasang: ${MISSING[*]}"
    echo "Biasanya daftar paket sudah usang. Jalankan 'sudo pacman -Syu', lalu ulangi skrip ini."
    exit 1
  fi
fi

if [ ! -w /dev/uinput ] && [ ! -f /etc/udev/rules.d/60-remotedesk-uinput.rules ] && ! can_sudo; then
  echo "Izin mouse & keyboard (/dev/uinput) belum ada, dan tidak ada terminal untuk password sudo."
  echo "Tidak ada yang diubah. Jalankan skrip ini langsung dari terminal."
  exit 1
fi

echo "==> Salin program host ke $DEST"
if [ -f "$DEST/remotedesk_host.py" ]; then   # versi sebelumnya, untuk kembali kalau yang baru bermasalah
  rm -rf "$DEST.lama" && cp -r "$DEST/." "$DEST.lama"
fi
mkdir -p "$DEST" "$HOME/.local/bin"
cp -r "$SRC/." "$DEST/"
install -m 755 "$SRC/tools/remotedesk-picker" "$HOME/.local/bin/remotedesk-picker"

echo "==> Izin /dev/uinput (mouse & keyboard virtual)"
if [ ! -f /etc/udev/rules.d/60-remotedesk-uinput.rules ] && ! can_sudo; then
  echo "    sudah ada (tanpa aturan udev, dilewati)"
elif [ ! -f /etc/udev/rules.d/60-remotedesk-uinput.rules ]; then
  echo 'KERNEL=="uinput", SUBSYSTEM=="misc", TAG+="uaccess", OPTIONS+="static_node=uinput"' |
    sudo tee /etc/udev/rules.d/60-remotedesk-uinput.rules >/dev/null
  sudo modprobe uinput || true   # modul belum dimuat = belum ada perangkat yang bisa diberi izin
  sudo udevadm control --reload-rules && sudo udevadm trigger --name-match=uinput || true
fi

if [ "${XDG_CURRENT_DESKTOP:-}" = "Hyprland" ] || command -v hyprctl >/dev/null; then
  echo "==> Picker layar otomatis untuk xdg-desktop-portal-hyprland"
  CONF="$HOME/.config/hypr/xdph.conf"
  mkdir -p "$HOME/.config/hypr"
  if [ -f "$CONF" ] && ! grep -q remotedesk-picker "$CONF"; then
    cp "$CONF" "$CONF.bak-remotedesk"
  fi
  if ! grep -q remotedesk-picker "$CONF" 2>/dev/null; then
    cat > "$CONF" <<EOF
screencopy {
    allow_token_by_default = true
    custom_picker_binary = $HOME/.local/bin/remotedesk-picker
}
EOF
    systemctl --user restart xdg-desktop-portal-hyprland 2>/dev/null || true
  fi
fi

echo "==> Service otomatis jalan saat login"
mkdir -p "$HOME/.config/systemd/user"
cat > "$HOME/.config/systemd/user/remotedesk.service" <<EOF
[Unit]
Description=RemoteDesk host (remote desktop PC rumah)
After=graphical-session.target xdg-desktop-portal.service pipewire-pulse.service
PartOf=graphical-session.target

[Service]
ExecStart=/usr/bin/python3 -u $DEST/remotedesk_host.py
Restart=always
RestartSec=3

# default.target juga: Hyprland tanpa uwsm belum tentu menyalakan graphical-session.target
# (host sendiri menunggu sampai compositor siap)
[Install]
WantedBy=graphical-session.target default.target
EOF
# config dibuat SEBELUM service jalan: kalau dua-duanya membuat, password yang dicetak bisa bukan yang dipakai
/usr/bin/python3 "$DEST/remotedesk_host.py" --show-config >/dev/null
systemctl --user daemon-reload
systemctl --user reenable remotedesk.service
systemctl --user restart remotedesk.service

VA="$(vainfo --display drm 2>/dev/null || true)"
if grep -q 'H264.*EncSlice' <<<"$VA"; then
  echo "    Encode H.264 di GPU (VA-API): ada"
else
  echo "    PERINGATAN: GPU tidak menawarkan encode H.264 lewat VA-API, host akan memakai CPU (x264)."
  echo "    Cek: vainfo --display drm | grep H264"
fi
echo
echo "Selesai. Isi file RemoteDesk.ini di PC kantor dengan:"
python3 - <<'EOF'
import json, os
c = json.load(open(os.path.expanduser("~/.config/remotedesk/config.json")))
print("  topic=" + c["ntfy_topic"])
print("Password login: " + c["password"])
EOF
echo
echo "Log: journalctl --user -u remotedesk -f"
