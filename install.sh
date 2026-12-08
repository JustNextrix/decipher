#!/usr/bin/env bash
# Decipher one-time installer (Ubuntu/Debian). Run with:
#   bash <(curl -sL https://raw.githubusercontent.com/JustNextrix/decipher/main/install.sh)
# Sets up: swap, Python, the bot, a 24/7 service, and auto-updates from GitHub every 2 minutes.
# Safe to run again: it skips anything that's already done.
set -euo pipefail

REPO="https://github.com/JustNextrix/decipher.git"
APP_USER="$(whoami)"
APP_DIR="$HOME/decipher"
# no interactive "restart services?" dialogs, and don't restart sshd under us
export DEBIAN_FRONTEND=noninteractive
export NEEDRESTART_MODE=l
export NEEDRESTART_SUSPEND=1

echo "==> Adding 2 GB swap (if missing)"
if ! swapon --show | grep -q /swapfile; then
    [ -f /swapfile ] || sudo fallocate -l 2G /swapfile
    sudo chmod 600 /swapfile
    sudo mkswap /swapfile >/dev/null 2>&1 || true
    sudo swapon /swapfile
    grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

echo "==> Installing Python and git (takes 1-2 min, looks frozen, it's fine)"
sudo -E apt-get -o DPkg::Lock::Timeout=600 update -y -qq
sudo -E apt-get -o DPkg::Lock::Timeout=600 install -y -qq -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold \
    python3 python3-venv python3-pip git >/dev/null

echo "==> Getting the bot from GitHub"
if [ -d "$APP_DIR/.git" ]; then
    git -C "$APP_DIR" fetch -q origin main
    git -C "$APP_DIR" reset -q --hard origin/main
else
    rm -rf "$APP_DIR"
    git clone -q "$REPO" "$APP_DIR"
fi

echo "==> Creating virtual environment (about 1 min)"
python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install -q --upgrade pip
"$APP_DIR/venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"

if [ ! -f "$APP_DIR/.env" ]; then
    echo "==> Bot token setup"
    read -rsp "Paste your Discord bot token (hidden): " TOKEN </dev/tty; echo
    printf 'DISCORD_TOKEN=%s\nPREFIX=!\n' "$TOKEN" > "$APP_DIR/.env"
    chmod 600 "$APP_DIR/.env"
fi

echo "==> Creating services"
sudo tee /etc/systemd/system/decipher.service >/dev/null <<UNIT
[Unit]
Description=Decipher Discord bot
After=network-online.target
Wants=network-online.target

[Service]
User=$APP_USER
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/venv/bin/python bot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT

sudo tee /etc/systemd/system/decipher-update.service >/dev/null <<UNIT
[Unit]
Description=Pull Decipher updates from GitHub

[Service]
Type=oneshot
Environment=APP_USER=$APP_USER
Environment=APP_DIR=$APP_DIR
ExecStart=/bin/bash $APP_DIR/update.sh
UNIT

sudo tee /etc/systemd/system/decipher-update.timer >/dev/null <<UNIT
[Unit]
Description=Check GitHub for Decipher updates every 2 minutes

[Timer]
OnBootSec=1min
OnUnitActiveSec=2min

[Install]
WantedBy=timers.target
UNIT

sudo systemctl daemon-reload
sudo systemctl enable --now decipher-update.timer >/dev/null 2>&1
sudo systemctl enable decipher >/dev/null 2>&1
sudo systemctl restart decipher
sleep 5
sudo systemctl --no-pager status decipher | head -n 8
echo
echo "Done! Decipher runs 24/7 and updates itself from GitHub."
echo "Logs: journalctl -u decipher -f    Update logs: journalctl -u decipher-update"
