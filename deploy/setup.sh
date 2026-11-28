#!/usr/bin/env bash
# One-time setup of the web app on a fresh Debian or Ubuntu server, on any cloud
# (Google Cloud free e2-micro, Oracle Cloud free, Hetzner, DigitalOcean, AWS Lightsail...).
# Run from inside the cloned repository:   bash deploy/setup.sh
# Safe to run again: it keeps your .env and data, and only fills in what is missing.
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
APP_USER="publisher"
SERVICE="publisher"
cd "$APP_DIR"
if [ "$APP_DIR" != "/opt/publisher" ]; then
  echo "Please clone the repository into /opt/publisher (see deploy/GOOGLE_CLOUD.md or deploy/ANY_CLOUD.md), then run this again."
  exit 1
fi

say() { printf '\n\033[1;35m==> %s\033[0m\n' "$*"; }
ask() {  # ask VAR "question" [secret]
  local var="$1" q="$2" secret="${3:-}" val=""
  if grep -q "^$var=." .env 2>/dev/null; then return; fi
  if [ -n "$secret" ]; then read -r -s -p "$q: " val; echo; else read -r -p "$q: " val; fi
  set_env "$var" "$val"
}
set_env() {  # set_env VAR value  (replaces or appends)
  local var="$1" val="$2"
  touch .env
  if grep -q "^$var=" .env; then
    python3 - "$var" "$val" <<'PY'
import sys, pathlib
var, val = sys.argv[1], sys.argv[2]
p = pathlib.Path(".env")
p.write_text("".join(f"{var}={val}\n" if l.startswith(var + "=") else l for l in p.read_text().splitlines(True)))
PY
  else
    printf '%s=%s\n' "$var" "$val" >> .env
  fi
}

say "1/7 Memory: adding a 2 GB swap file (the free server has 1 GB RAM; rendering reels needs more)"
if ! swapon --show | grep -q /swapfile; then
  sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile >/dev/null && sudo swapon /swapfile
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

say "2/7 Installing Python, ffmpeg, Arabic fonts and Caddy (HTTPS)"
sudo apt-get update -qq
if ! apt-cache show caddy >/dev/null 2>&1; then  # older Ubuntu: use Caddy's official repository
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq debian-keyring debian-archive-keyring apt-transport-https curl gnupg >/dev/null
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key | sudo gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt | sudo tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
  sudo apt-get update -qq
fi
# fonts-noto-core + libfribidi0: Arabic on-screen text in reels needs a font with Arabic letters and shaping
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-venv python3-pip ffmpeg git caddy sqlite3 \
  fonts-noto-core fonts-dejavu-core libfribidi0 >/dev/null
# Oracle Cloud's Ubuntu images block web traffic in the server's own firewall: open 80 and 443.
if command -v netfilter-persistent >/dev/null && sudo iptables -L INPUT -n | grep -q REJECT; then
  for port in 80 443; do
    sudo iptables -C INPUT -p tcp --dport $port -j ACCEPT 2>/dev/null || sudo iptables -I INPUT 5 -p tcp --dport $port -j ACCEPT
  done
  sudo netfilter-persistent save >/dev/null
fi

say "3/7 Python packages"
[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt

say "4/7 Your settings (.env). Press Enter to skip optional ones."
touch .env
IP="$(curl -fs -H 'Metadata-Flavor: Google' \
  http://metadata.google.internal/computeMetadata/v1/instance/network-interfaces/0/access-configs/0/external-ip \
  || curl -fs https://api.ipify.org)"
DOMAIN="${DOMAIN:-${IP//./-}.sslip.io}"   # free name that points to this server's IP, so HTTPS works
set_env PUBLIC_BASE_URL "https://$DOMAIN"
grep -q '^APP_SECRET=.' .env || set_env APP_SECRET "$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
ask APP_PASSWORD "Choose a password for the app (you'll type it on your phone)" secret
ask ANTHROPIC_API_KEY "Anthropic API key (sk-ant-...)" secret
ask IG_USER_ID "Instagram user ID (1784...)"
ask IG_ACCESS_TOKEN "Instagram access token" secret
ask GEMINI_API_KEY "Gemini API key (optional)" secret
ask OPENAI_API_KEY "OpenAI API key, to let ChatGPT write instead of Claude (optional)" secret
ask FB_PAGE_ID "Facebook Page ID for DMs (optional)"
ask DRIVE_FOLDER_ID "Approved Google Drive folder ID (optional)"
grep -q '^DRY_RUN=' .env || set_env DRY_RUN "$(grep -q '^IG_ACCESS_TOKEN=.' .env && echo false || echo true)"
grep -q '^AUTO_APPROVE=' .env || set_env AUTO_APPROVE true
grep -q '^AUTO_PLAN=' .env || set_env AUTO_PLAN true
grep -q '^POST_TIMEZONE=' .env || set_env POST_TIMEZONE Africa/Cairo
grep -q '^POST_DAYS=' .env || set_env POST_DAYS sat,mon,wed
grep -q '^POST_TIMES=' .env || set_env POST_TIMES 19:30
grep -q '^DATA_DIR=' .env || set_env DATA_DIR ./data
if [ -f service-account.json ] && ! grep -q '^GOOGLE_SERVICE_ACCOUNT_FILE=' .env; then
  set_env GOOGLE_SERVICE_ACCOUNT_FILE ./service-account.json
fi

say "5/7 Bringing over posts saved by the GitHub version (optional)"
if [ ! -f data/app.db ] && git ls-remote --exit-code --heads origin publisher-state >/dev/null 2>&1; then
  read -r -s -p "Found saved GitHub data. Paste your STATE_KEY to import it (Enter to skip): " STATE_KEY; echo
  if [ -n "$STATE_KEY" ]; then
    tmp="$(mktemp -d)"
    git fetch -q --depth=1 origin publisher-state
    git archive FETCH_HEAD | tar -x -C "$tmp"
    cat "$tmp"/state.enc.part-* | STATE_KEY="$STATE_KEY" \
      openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass env:STATE_KEY | tar -xz -C .
    rm -rf "$tmp"
    echo "Imported. IMPORTANT: now turn OFF the GitHub workflow (Actions -> Instagram publisher -> ... -> Disable workflow), or posts go out twice."
  fi
fi
mkdir -p data

say "6/7 Running the app as a service (starts on boot, restarts if it crashes)"
id "$APP_USER" >/dev/null 2>&1 || sudo useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin "$APP_USER"
sudo chown -R "$APP_USER:$APP_USER" "$APP_DIR/data"
# You keep editing .env; the app may only read it.
sudo chgrp "$APP_USER" .env && chmod 640 .env
if [ -f service-account.json ]; then sudo chgrp "$APP_USER" service-account.json && chmod 640 service-account.json; fi
sudo tee /etc/systemd/system/$SERVICE.service >/dev/null <<UNIT
[Unit]
Description=Instagram auto-publisher web app
After=network-online.target
Wants=network-online.target

[Service]
User=$APP_USER
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/.venv/bin/uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000 --proxy-headers --forwarded-allow-ips 127.0.0.1
Restart=always
RestartSec=5
# The scheduler lives in this one process: never run more than one worker.

[Install]
WantedBy=multi-user.target
UNIT

# Nightly database backup, keeps 14 days.
sudo tee /etc/cron.daily/publisher-backup >/dev/null <<CRON
#!/bin/sh
mkdir -p $APP_DIR/data/backups
sqlite3 $APP_DIR/data/app.db ".backup '$APP_DIR/data/backups/app-\$(date +%F).db'"
find $APP_DIR/data/backups -name 'app-*.db' -mtime +14 -delete
chown -R $APP_USER:$APP_USER $APP_DIR/data/backups
CRON
sudo chmod +x /etc/cron.daily/publisher-backup

say "7/7 HTTPS with Caddy for https://$DOMAIN"
sudo tee /etc/caddy/Caddyfile >/dev/null <<CADDY
$DOMAIN {
    encode gzip
    request_body {
        max_size 600MB
    }
    reverse_proxy 127.0.0.1:8000
}
CADDY
sudo systemctl daemon-reload
sudo systemctl enable --now $SERVICE >/dev/null
sudo systemctl restart $SERVICE caddy

sleep 3
if curl -fs http://127.0.0.1:8000/healthz >/dev/null; then
  say "Done! Open https://$DOMAIN on your phone (the first visit can take a minute while the certificate is issued)."
  echo "Tip: in Chrome, menu -> 'Add to Home screen' to use it like an app."
else
  echo "The app did not start. See what went wrong with:  sudo journalctl -u $SERVICE -n 50"
  exit 1
fi
