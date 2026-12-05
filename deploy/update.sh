#!/usr/bin/env bash
# Get the newest version from GitHub and restart.   bash deploy/update.sh
set -euo pipefail
cd "$(dirname "$0")/.."
git pull --ff-only
.venv/bin/pip install -q -r requirements.txt
sudo systemctl restart publisher
sleep 3
curl -fs http://127.0.0.1:8000/healthz >/dev/null && echo "Updated and running ✓" \
  || { echo "Not running. Details:  sudo journalctl -u publisher -n 50"; exit 1; }
