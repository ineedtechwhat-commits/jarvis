#!/usr/bin/env bash
# Optional: run JARVIS as a systemd user service so it's always up on this machine.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
UNIT="$HOME/.config/systemd/user/jarvis.service"

mkdir -p "$(dirname "$UNIT")"
cat > "$UNIT" <<EOF
[Unit]
Description=JARVIS AI operator
After=graphical-session.target

[Service]
WorkingDirectory=$DIR
ExecStart=$DIR/run.sh
Restart=on-failure
RestartSec=3
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now jarvis.service
echo "[jarvis] service installed and started"
echo "         status: systemctl --user status jarvis"
echo "         logs:   journalctl --user -u jarvis -f"
echo "         http://127.0.0.1:${JARVIS_PORT:-8000}"
