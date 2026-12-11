#!/usr/bin/env bash
# One-time setup of the Decipher userbot on the SAME machine as the Decipher bot.
# Run on the VM:   bash ~/decipher/userbot/install.sh
# Safe to run again (e.g. to change the token or the AI): it asks before overwriting .env.
set -euo pipefail

APP_DIR="$HOME/decipher"
UB_DIR="$APP_DIR/userbot"
APP_USER="$(whoami)"
[ -f "$UB_DIR/userbot.py" ] || { echo "Can't find $UB_DIR - run the main Decipher install.sh first."; exit 1; }

echo "==> Creating the userbot's own virtual environment"
# separate venv: discord.py-self and discord.py would overwrite each other
python3 -m venv "$UB_DIR/venv"
"$UB_DIR/venv/bin/pip" install -q --upgrade pip
"$UB_DIR/venv/bin/pip" install -q -r "$UB_DIR/requirements.txt"

write_env=1
if [ -f "$UB_DIR/.env" ]; then
    read -rp "userbot/.env already exists. Overwrite it? [y/N] " ans </dev/tty
    [[ "$ans" =~ ^[Yy]$ ]] || write_env=0
fi
if [ "$write_env" = 1 ]; then
    echo "==> Settings (input for secrets is hidden)"
    USER_TOKEN=""
    while [ -z "$USER_TOKEN" ]; do
        read -rsp "ALT account token (hidden; if paste fails try Ctrl+Shift+V or right-click): " USER_TOKEN </dev/tty; echo
        USER_TOKEN="$(echo "$USER_TOKEN" | tr -d ' \"')"
        [ -n "$USER_TOKEN" ] && echo "  got it (${#USER_TOKEN} characters)" || echo "  empty, the paste didn't go through - try again"
    done
    echo "AI provider:  1) Groq (FREE, default, get a key at console.groq.com)  2) Anthropic Claude (paid)  3) OpenRouter  4) other"
    read -rp "Pick 1-4 [1]: " p </dev/tty
    case "${p:-1}" in
        2) BASE="https://api.anthropic.com/v1"; MODEL="claude-sonnet-5-5"; FALLBACKS="claude-haiku-5-5" ;;
        3) BASE="https://openrouter.ai/api/v1"; MODEL="moonshotai/kimi-k2:free"; FALLBACKS="" ;;
        4) read -rp "Base URL (OpenAI-compatible, ends with /v1): " BASE </dev/tty
           read -rp "Model name: " MODEL </dev/tty; FALLBACKS="" ;;
        *) BASE="https://api.groq.com/openai/v1"; MODEL="moonshotai/kimi-k2-instruct-0905"
           FALLBACKS="llama-3.3-70b-versatile,openai/gpt-oss-120b,meta-llama/llama-4-maverick-17b-128e-instruct" ;;
    esac
    read -rp "Model [$MODEL]: " m </dev/tty; MODEL="${m:-$MODEL}"
    KEY=""
    while [ -z "$KEY" ]; do
        read -rsp "API key (hidden): " KEY </dev/tty; echo
        KEY="$(echo "$KEY" | tr -d ' "')"
        [ -n "$KEY" ] && echo "  got it (${#KEY} characters)" || echo "  empty - try again"
    done
    read -rp "Group DM channel IDs, comma-separated (empty = all group DMs): " GROUP_LIST </dev/tty
    cat > "$UB_DIR/.env" <<ENV
USER_TOKEN=$USER_TOKEN
LLM_BASE_URL=$BASE
LLM_API_KEY=$KEY
LLM_MODEL=$MODEL
LLM_FALLBACKS=$FALLBACKS
LLM_TEMPERATURE=0.9
GROUP_IDS=$GROUP_LIST
TIMEZONE=Europe/Prague
ENV
    chmod 600 "$UB_DIR/.env"
fi

echo "==> Creating the decipher-userbot service"
sudo tee /etc/systemd/system/decipher-userbot.service >/dev/null <<UNIT
[Unit]
Description=Decipher userbot (group DM member)
After=network-online.target
Wants=network-online.target

[Service]
User=$APP_USER
WorkingDirectory=$UB_DIR
ExecStart=$UB_DIR/venv/bin/python userbot.py
Restart=always
RestartSec=15

[Install]
WantedBy=multi-user.target
UNIT

sudo systemctl daemon-reload
sudo systemctl enable decipher-userbot >/dev/null 2>&1
sudo systemctl restart decipher-userbot
sleep 6
sudo systemctl --no-pager status decipher-userbot | head -n 8
echo
echo "Done! The userbot runs 24/7 and updates together with Decipher."
echo "Logs: journalctl -u decipher-userbot -f"
echo "Personality: edit userbot/persona.md on GitHub, it reloads by itself."
