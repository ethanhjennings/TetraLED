#!/usr/bin/env bash
# Enable clean standard HTTPS/HTTP ports (443 & 80) for TetraManager on Raspberry Pi / Linux
# without running TetraManager as root, while keeping legacy :8080 bookmarks redirecting cleanly.
set -euo pipefail

echo "[1/3] Allowing non-root services to bind ports >= 80 (persists across reboots & Python upgrades)..."
echo "net.ipv4.ip_unprivileged_port_start=80" | sudo tee /etc/sysctl.d/99-tetraled-ports.conf >/dev/null
sudo sysctl --system >/dev/null

SVC_FILE="$HOME/.config/systemd/user/tetramanager.service"
if [ -f "$SVC_FILE" ]; then
  echo "[2/3] Updating $SVC_FILE to bind --port 80 --https-port 443 --extra-http-redirect-port 8080..."
  python3 - "$SVC_FILE" <<'PY'
import re, sys
path = sys.argv[1]
txt = open(path, "r", encoding="utf-8").read()
new_exec = "ExecStart=/home/pi/TetraLED/tetramanager/.venv/bin/python /home/pi/TetraLED/tetramanager/run.py --host 0.0.0.0 --port 80 --https-port 443 --extra-http-redirect-port 8080"
txt2 = re.sub(r"^ExecStart=.*$", new_exec, txt, flags=re.MULTILINE)
open(path, "w", encoding="utf-8", newline="\n").write(txt2)
PY
  systemctl --user daemon-reload
  echo "[3/3] Restarting tetramanager.service..."
  systemctl --user restart tetramanager.service
  sleep 2
  systemctl --user is-active tetramanager.service
  echo "Done! TetraManager is now serving clean HTTPS on port 443 (with HTTP 80 & 8080 auto-redirect)."
else
  echo "[2/3] No user systemd unit found at $SVC_FILE — run TetraManager with:"
  echo "      python run.py --host 0.0.0.0 --port 80 --https-port 443 --extra-http-redirect-port 8080"
fi
