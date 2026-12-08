"""Shared helpers for moderation modules: durations, checks, DMs, log channel."""
import asyncio
import re
from datetime import timedelta
from typing import Dict, List, Optional

import discord
from discord.ext import commands

from modules._db import get_setting, set_setting

NO_REASON = "No reason given"
# One colour for everything: near-black (pure 0x000000 counts as "no colour" in Discord)
COLOR = discord.Colour(0x0D0D0F)

# ---------- durations ----------
_DUR_RE = re.compile(r"(\d+)\s*(s|m|h|d|w)", re.I)
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def parse_duration(text: str) -> Optional[timedelta]:
    text = text.strip().lower()
    parts = _DUR_RE.findall(text)
    if not parts or _DUR_RE.sub("", text).strip():
        return None
    return timedelta(seconds=sum(int(n) * _UNITS[u] for n, u in parts))


def fmt_duration(td) -> str:
    secs = int(td.total_seconds() if isinstance(td, timedelta) else td)
    out = []
    for name, size in (("w", 604800), ("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        if secs >= size:
            out.append(f"{secs // size}{name}")
            secs %= size
    return " ".join(out) or "0s"


class Duration(commands.Converter):
    async def convert(self, ctx, argument):
        td = parse_duration(argument)
        if td is None or td.total_seconds() <= 0:
            raise commands.BadArgument(f"`{argument}` isn't a valid duration (examples: 10m, 2h, 1d, 1h30m).")
        return td


# ---------- checks / small helpers ----------
def hierarchy_error(ctx: commands.Context, target: discord.Member) -> Optional[str]:
    """Error text if the author/bot may not act on target, else None."""
    if target == ctx.author:
        return "You can't do that to yourself."
    if target == ctx.guild.me:
        return "Nice try."
    if target == ctx.guild.owner:
        return "You can't moderate the server owner."
    if ctx.author != ctx.guild.owner and target.top_role >= ctx.author.top_role:
        return "That user's top role is equal to or higher than yours."
    if target.top_role >= ctx.guild.me.top_role:
        return "That user's top role is higher than mine, so I can't touch them."
    return None


async def try_dm(user: discord.abc.User, text: str) -> bool:
    try:
        await user.send(text)
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False


async def refuse(ctx: commands.Context, text: str):
    """Reply with why a mod command didn't do anything (the log shows it as refused)."""
    ctx.note = text
    await ctx.send(text)


def audit(ctx: commands.Context, reason: str) -> str:
    return f"{ctx.author} ({ctx.author.id}): {reason}"[:512]


def embed(text: str = None, title: str = None) -> discord.Embed:
    return discord.Embed(title=title, description=text, color=COLOR)


def staff_roles(guild: discord.Guild) -> List[discord.Role]:
    """Roles that count as moderators (can time out members), excluding bot roles."""
    return [r for r in guild.roles if r.permissions.moderate_members and not r.managed and not r.is_default()]


# ---------- log channel ----------
_log_locks: Dict[int, asyncio.Lock] = {}


async def get_log_channel(guild: discord.Guild) -> Optional[discord.TextChannel]:
    """The log channel from settings; creates a private #mod-logs if it's missing."""
    cid = get_setting(guild.id, "log_channel_id")
    ch = guild.get_channel(cid) if cid else None
    if isinstance(ch, discord.TextChannel):
        return ch
    async with _log_locks.setdefault(guild.id, asyncio.Lock()):
        cid = get_setting(guild.id, "log_channel_id")
        ch = guild.get_channel(cid) if cid else None
        if isinstance(ch, discord.TextChannel):
            return ch
        if not guild.me.guild_permissions.manage_channels:
            return None
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True,
                                                  attach_files=True, read_message_history=True),
        }
        for role in staff_roles(guild):
            overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=False,
                                                           read_message_history=True)
        ch = await guild.create_text_channel("mod-logs", overwrites=overwrites, reason="Decipher: log channel")
        set_setting(guild.id, "log_channel_id", ch.id)
        return ch


async def send_log(guild: discord.Guild, content: Optional[str] = None, embed: Optional[discord.Embed] = None,
                   files: Optional[List[discord.File]] = None) -> None:
    ch = await get_log_channel(guild)
    if ch is None:
        return
    try:
        await ch.send(content=content, embed=embed, files=files or [])
    except discord.HTTPException:
        pass
