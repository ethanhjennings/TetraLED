#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo "==> Installing system dependencies (python3-venv, ffmpeg/ffprobe, vlc/libvlc, mpv, tkinter for HDMI display)..."
sudo apt-get update
sudo apt-get install -y python3 python3-venv python3-pip python3-tk ffmpeg vlc mpv
command -v ffmpeg >/dev/null
command -v ffprobe >/dev/null

echo "==> Creating Python virtual environment..."
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

# Clean up any legacy system-level service if present
for legacy in lightautomation.service tetramanager.service; do
  if systemctl list-unit-files | grep -q "^${legacy}"; then
    sudo systemctl disable --now "${legacy}" || true
    sudo rm -f "/etc/systemd/system/${legacy}"
  fi
done
sudo systemctl daemon-reload || true

# Install persistent systemd --user service so TetraManager auto-starts after power cuts
# with full access to desktop PipeWire audio + XWayland/HDMI video display.
USER_UNIT_DIR="$HOME/.config/systemd/user"
mkdir -p "$USER_UNIT_DIR"
SERVICE_FILE="$USER_UNIT_DIR/tetramanager.service"
UID_NUM="$(id -u)"

echo "==> Creating systemd user service at $SERVICE_FILE..."
cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=TetraManager — TetraLED Synced DDP Show Player
After=network-online.target pipewire-pulse.service
Wants=pipewire-pulse.service

[Service]
Type=simple
WorkingDirectory=$SCRIPT_DIR
Environment=DISPLAY=:0
Environment=XAUTHORITY=$HOME/.Xauthority
Environment=XDG_RUNTIME_DIR=/run/user/$UID_NUM
Environment=DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$UID_NUM/bus
ExecStart=$SCRIPT_DIR/.venv/bin/python $SCRIPT_DIR/run.py --host 0.0.0.0 --port 8080
Restart=always
RestartSec=3
StandardOutput=append:$SCRIPT_DIR/server.log
StandardError=append:$SCRIPT_DIR/server.log

[Install]
WantedBy=default.target
EOF

# Enable linger so the user service starts on boot even without interactive login
loginctl enable-linger "$USER" || sudo loginctl enable-linger "$USER" || true

export XDG_RUNTIME_DIR="/run/user/$UID_NUM"
systemctl --user stop tetramanager.service 2>/dev/null || true
systemctl --user daemon-reload
systemctl --user enable tetramanager.service
systemctl --user restart tetramanager.service

echo ""
echo "Done! TetraManager is running on https://$(hostname -I | awk '{print $1}'):8443 (HTTP :8080 redirects to HTTPS)"
echo "View logs with: journalctl --user -u tetramanager -f"
