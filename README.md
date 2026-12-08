# Decipher

A modular Discord moderation bot (Dyno-style), written in Python with discord.py.

- Every file in `modules/` is a module and loads automatically.
- `!commands` lists all modules and commands, `!commands <command>` shows details.

## Install on a server (Ubuntu/Debian)

```
bash <(curl -sL https://raw.githubusercontent.com/JustNextrix/decipher/main/install.sh)
```

The installer sets up a 24/7 service and checks this repo for updates every 2 minutes.
New code is compile-checked before restarting; broken code is rolled back automatically.

The bot token lives only in `.env` on the server and is never committed.
