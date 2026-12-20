#!/usr/bin/env bash
# Pasang RemoteDesk host di PC rumah (Arch Linux, Wayland/Hyprland).
# Aman dijalankan berulang (untuk update juga).
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)/host"
DEST="$HOME/.local/share/remotedesk"

echo "==> Paket yang dibutuhkan"
sudo pacman -S --needed --noconfirm \
  python python-gobject python-aiohttp python-evdev \
  gstreamer gst-plugins-base gst-plugins-good gst-plugins-bad gst-plugins-ugly \
  gst-plugin-pipewire gst-plugin-va libva-utils \
  pipewire-pulse xdg-desktop-portal cloudflared

echo "==> Salin program host ke $DEST"
mkdir -p "$DEST" "$HOME/.local/bin"
cp -r "$SRC/." "$DEST/"
install -m 755 "$SRC/tools/remotedesk-picker" "$HOME/.local/bin/remotedesk-picker"

echo "==> Izin /dev/uinput (mouse & keyboard virtual)"
if [ ! -f /etc/udev/rules.d/60-remotedesk-uinput.rules ]; then
  echo 'KERNEL=="uinput", SUBSYSTEM=="misc", TAG+="uaccess", OPTIONS+="static_node=uinput"' |
    sudo tee /etc/udev/rules.d/60-remotedesk-uinput.rules >/dev/null
  sudo udevadm control --reload-rules && sudo udevadm trigger --name-match=uinput || true
fi

if [ "${XDG_CURRENT_DESKTOP:-}" = "Hyprland" ] || command -v hyprctl >/dev/null; then
  echo "==> Picker layar otomatis untuk xdg-desktop-portal-hyprland"
  CONF="$HOME/.config/hypr/xdph.conf"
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

[Install]
WantedBy=graphical-session.target
EOF
systemctl --user daemon-reload
systemctl --user enable remotedesk.service
systemctl --user restart remotedesk.service

python3 "$DEST/remotedesk_host.py" --show-config >/dev/null  # pastikan config ada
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
