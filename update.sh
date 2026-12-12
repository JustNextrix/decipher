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

if ! as_user "$APP_DIR/venv/bin/python" -m compileall -q bot.py modules userbot/userbot.py userbot/voice.py >/dev/null; then
    echo "New code doesn't compile, rolling back to ${OLD:0:7}"
    as_user git reset -q --hard "$OLD"
    exit 1
fi

# Azi's voice needs ffmpeg to play audio
command -v ffmpeg >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -y -q ffmpeg >/dev/null 2>&1 \
    || echo "couldn't install ffmpeg (Azi's voice needs it)"
dpkg -s libopus0 >/dev/null 2>&1 || DEBIAN_FRONTEND=noninteractive apt-get install -y -q libopus0 >/dev/null 2>&1 \
    || echo "couldn't install libopus0 (Azi's voice needs it)"
as_user "$APP_DIR/venv/bin/pip" install -q -r requirements.txt
systemctl restart decipher

# userbot (only if userbot/install.sh was run on this machine)
if [ -x "$APP_DIR/userbot/venv/bin/pip" ]; then
    as_user "$APP_DIR/userbot/venv/bin/pip" install -q -r userbot/requirements.txt
    # voice extras: optional, a failure here must not block the update
    command -v ffmpeg >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -y -q ffmpeg >/dev/null 2>&1 \
        || echo "couldn't install ffmpeg (voice playback needs it)"
    as_user "$APP_DIR/userbot/venv/bin/pip" install -q -r userbot/requirements-voice.txt \
        || echo "voice packages failed to install, userbot runs text-only"
    systemctl restart decipher-userbot
fi
echo "Updated and restarted."
