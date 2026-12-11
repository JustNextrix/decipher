#!/usr/bin/env bash
# Run by decipher-update.timer (as root). Pulls new code from GitHub,
# checks it compiles, and restarts the bot. Rolls back if the new code is broken.
set -uo pipefail
: "${APP_USER:?}" "${APP_DIR:?}"
as_user() { runuser -u "$APP_USER" -- "$@"; }
cd "$APP_DIR" || exit 1

as_user git fetch -q origin main || { echo "fetch failed"; exit 0; }
OLD=$(as_user git rev-parse HEAD)
NEW=$(as_user git rev-parse origin/main)
[ "$OLD" = "$NEW" ] && exit 0

echo "Updating ${OLD:0:7} -> ${NEW:0:7}"
as_user git reset -q --hard "$NEW"

if ! as_user "$APP_DIR/venv/bin/python" -m compileall -q bot.py modules userbot/userbot.py >/dev/null; then
    echo "New code doesn't compile, rolling back to ${OLD:0:7}"
    as_user git reset -q --hard "$OLD"
    exit 1
fi

as_user "$APP_DIR/venv/bin/pip" install -q -r requirements.txt
systemctl restart decipher

# userbot (only if userbot/install.sh was run on this machine)
if [ -x "$APP_DIR/userbot/venv/bin/pip" ]; then
    as_user "$APP_DIR/userbot/venv/bin/pip" install -q -r userbot/requirements.txt
    systemctl restart decipher-userbot
fi
echo "Updated and restarted."
