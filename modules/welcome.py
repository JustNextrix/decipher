"""Welcome module: greets new members, points them to the rules and gives them the autoroles.
Everything (channel, texts, banner image, autoroles) is set in the dashboard."""
import pathlib
import re
import shutil
from typing import Optional

import discord
from discord.ext import commands

from modules._db import db, get_setting, set_setting
from modules._util import COLOR

IMAGE_DIR = pathlib.Path(__file__).resolve().parent.parent / "data" / "welcome"
# values that used to be hardcoded for the first server; moved into its settings once
OLD_WELCOME_CHANNEL = 1495031768351506554
OLD_AUTOROLE = 1494306065343320165
OLD_IMAGE = pathlib.Path(__file__).resolve().parent.parent / "data" / "welcome.png"
DEFAULT_TITLE = "A new member joined!"
DEFAULT_TEXT = ("Welcome to the server, {user}! Glad to have you here.\n\n"
                "You are our **{count}** member! Make sure to check out {rules} before you start chatting.")


def image_path(guild_id: int) -> Optional[pathlib.Path]:
    p = IMAGE_DIR / f"{guild_id}.img"
    return p if p.exists() and p.stat().st_size > 0 else None


def welcome_channel(guild: discord.Guild) -> Optional[discord.TextChannel]:
    ch = guild.get_channel(get_setting(guild.id, "welcome_channel_id") or 0)
    return ch if isinstance(ch, discord.TextChannel) else None


def rules_channel(guild: discord.Guild):
    ch = guild.get_channel(get_setting(guild.id, "rules_channel_id") or 0)
    return ch if isinstance(ch, discord.TextChannel) else guild.rules_channel


EMOJI_NAME = re.compile(r"(?<![<\w]):([A-Za-z0-9_]{2,32}):(?!\d)")


def fill(template: str, member: discord.Member) -> str:
    rules = rules_channel(member.guild)
    values = {"user": member.mention, "name": member.display_name, "server": member.guild.name,
              "count": str(member.guild.member_count), "rules": rules.mention if rules else "#rules"}
    for key, value in values.items():
        template = template.replace("{" + key + "}", value)
    # :blue_bow: -> the server's own custom emoji with that name (bots can't type them by name like people can)
    return EMOJI_NAME.sub(lambda m: str(discord.utils.get(member.guild.emojis, name=m.group(1)) or m.group(0)), template)


def colour_of(value) -> discord.Colour:
    try:
        return discord.Colour(int(str(value).lstrip("#"), 16)) if value else COLOR
    except ValueError:
        return COLOR


def welcome_message(member: discord.Member):
    """Content, embed and optional banner file for a welcome."""
    g = member.guild
    footer = get_setting(g.id, "welcome_footer", True)
    e = discord.Embed(
        title=fill(get_setting(g.id, "welcome_title") or DEFAULT_TITLE, member)[:256],
        description=fill(get_setting(g.id, "welcome_text") or DEFAULT_TEXT, member)[:4000],
        color=colour_of(get_setting(g.id, "welcome_color")),
        timestamp=discord.utils.utcnow() if footer else None,
    )
    if get_setting(g.id, "welcome_thumbnail", True):
        e.set_thumbnail(url=member.display_avatar.url)
    if footer:
        e.set_footer(text=f"User ID: {member.id}")
    content = fill(get_setting(g.id, "welcome_content") or "{user}", member)[:2000]
    file = None
    path = image_path(g.id)
    if path:
        file = discord.File(path, filename="welcome.png")
        e.set_image(url="attachment://welcome.png")
    return content, e, file


class Welcome(commands.Cog, name="Welcome"):
    """Greets new members, gives them their roles and sends them to the rules."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_ready(self):
        for guild in self.bot.guilds:
            self.migrate(guild)

    def migrate(self, guild: discord.Guild):
        """One-time move of the old hardcoded welcome setup into the server's dashboard settings."""
        if get_setting(guild.id, "welcome_migrated") or guild.get_channel(OLD_WELCOME_CHANNEL) is None:
            return
        if get_setting(guild.id, "welcome_channel_id") is None:
            set_setting(guild.id, "welcome_channel_id", OLD_WELCOME_CHANNEL)
        if get_setting(guild.id, "autorole_ids") is None and guild.get_role(OLD_AUTOROLE):
            set_setting(guild.id, "autorole_ids", [OLD_AUTOROLE])
        if OLD_IMAGE.exists() and image_path(guild.id) is None:
            IMAGE_DIR.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(OLD_IMAGE, IMAGE_DIR / f"{guild.id}.img")
        set_setting(guild.id, "welcome_migrated", True)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if member.bot:
            return
        self.migrate(member.guild)
        await self.give_autoroles(member)
        if not get_setting(member.guild.id, "welcome_enabled", True):
            return
        channel = welcome_channel(member.guild)
        if channel is None or not channel.permissions_for(member.guild.me).send_messages:
            return
        content, e, file = welcome_message(member)
        kwargs = {"file": file} if file else {}
        try:
            await channel.send(content=content, embed=e, **kwargs,
                               allowed_mentions=discord.AllowedMentions(users=[member], everyone=False, roles=False))
        except discord.HTTPException:
            pass

    async def give_autoroles(self, member: discord.Member):
        guild = member.guild
        # someone who left while jailed and came back stays jailed, no roles for them
        if db.execute("SELECT 1 FROM jailed WHERE guild_id=? AND user_id=?", (guild.id, member.id)).fetchone():
            return
        ids = get_setting(guild.id, "autorole_ids", [])
        roles = [r for r in (guild.get_role(i) for i in ids) if r and r < guild.me.top_role and not r.managed]
        if roles:
            try:
                await member.add_roles(*roles, reason="Azi: autorole")
            except discord.HTTPException:
                pass

    @commands.command(help="Shows the welcome message as if you just joined")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    async def weltest(self, ctx: commands.Context):
        self.migrate(ctx.guild)
        content, e, file = welcome_message(ctx.author)
        where = welcome_channel(ctx.guild)
        note = (f"-# preview · real ones go to {where.mention}" if where
                else "-# preview · no welcome channel set yet (dashboard → Welcome)")
        kwargs = {"file": file} if file else {}
        await ctx.send(content=note, embed=e, **kwargs, allowed_mentions=discord.AllowedMentions.none())


async def setup(bot: commands.Bot):
    await bot.add_cog(Welcome(bot))
