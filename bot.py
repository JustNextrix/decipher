"""Decipher - entry point. Loads every module in ./modules automatically."""
import logging
import os
import pathlib

import discord
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()

BOT_NAME = "Decipher"
TOKEN = os.getenv("DISCORD_TOKEN")
PREFIX = os.getenv("PREFIX", "!")
BASE = pathlib.Path(__file__).resolve().parent

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("decipher")

intents = discord.Intents.default()
intents.message_content = True  # needed for prefix commands like !warn
intents.members = True           # needed to find members by name/mention


async def get_prefix(bot: commands.Bot, message: discord.Message):
    """Each server can set its own prefix in the dashboard."""
    if message.guild is None:
        return PREFIX
    from modules._db import get_setting
    return get_setting(message.guild.id, "prefix") or PREFIX


class Bot(commands.Bot):
    def __init__(self):
        super().__init__(
            command_prefix=get_prefix,
            intents=intents,
            help_command=None,        # we use our own !commands
            case_insensitive=True,
            max_messages=5000,        # remember more messages so deleted/edited ones can be logged
        )

    async def setup_hook(self):
        # Every .py file in modules/ (not starting with _) is a module.
        for file in sorted((BASE / "modules").glob("*.py")):
            if file.name.startswith("_"):
                continue
            ext = f"modules.{file.stem}"
            try:
                await self.load_extension(ext)
                log.info("Loaded module: %s", ext)
            except Exception:
                log.exception("Failed to load module: %s", ext)

    async def on_ready(self):
        log.info("Decipher is online as %s (ID %s) in %d servers", self.user, self.user.id, len(self.guilds))
        await self.change_presence(activity=discord.Game(f"{PREFIX}commands"))


def main():
    if not TOKEN:
        raise SystemExit("DISCORD_TOKEN is missing. Put it in a .env file (see .env.example).")
    Bot().run(TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
