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

## Userbot (group DM member)

`userbot/` is a separate Decipher that lives in a group DM on an **alt account**
(normal bots can't join group DMs). It only answers when tagged or replied to,
argues back, and keeps its own memory of people and its opinions.

Setup on the same server, after the main install:

```
bash ~/decipher/userbot/install.sh
```

It asks for the alt's token, the AI provider + key, and the group ID(s).
It updates together with the main bot. Personality is in `userbot/persona.md`.

Note: running a user account with a script is against Discord's ToS. Use an alt, never your main.
