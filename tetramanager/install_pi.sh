#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo "==> Installing system dependencies (python3-venv, mpv for audio & HDMI video)..."
sudo apt-get update
sudo apt-get install -y python3 python3-venv python3-pip mpv

echo "==> Creating Python virtual environment..."
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

# Clean up any legacy lightautomation service if present
if systemctl list-unit-files | grep -q "^lightautomation.service"; then
  sudo systemctl disable --now lightautomation.service || true
  sudo rm -f /etc/systemd/system/lightautomation.service
fi

SERVICE_FILE="/etc/systemd/system/tetramanager.service"
echo "==> Creating systemd service at $SERVICE_FILE..."
sudo tee "$SERVICE_FILE" >/dev/null <<EOF
[Unit]
Description=TetraManager — TetraLED Synced DDP Show Player
After=network-online.target sound.target
Wants=network-online.target

[Service]
Type=simple
User=$USER
WorkingDirectory=$SCRIPT_DIR
ExecStart=$SCRIPT_DIR/.venv/bin/python $SCRIPT_DIR/run.py --host 0.0.0.0 --port 8080
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

pkill -f "[r]un.py --host" 2>/dev/null || true
sudo systemctl daemon-reload
sudo systemctl enable tetramanager.service
sudo systemctl restart tetramanager.service

echo ""
echo "Done! TetraManager is running on http://$(hostname -I | awk '{print $1}'):8080"
echo "View logs with: journalctl -u tetramanager -f"
