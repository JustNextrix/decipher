"""Welcome module: greets new members, points them to the rules and gives them the autorole."""
import asyncio
import logging
import pathlib
from typing import Optional

import aiohttp
import discord
from discord.ext import commands

from modules._db import db, get_setting

log = logging.getLogger("welcome")

DEFAULT_AUTOROLES = [1494306065343320165]
DEFAULT_CHANNEL_ID = 1495031768351506554
GREEN = discord.Colour(0x3BA55C)

ROOT = pathlib.Path(__file__).resolve().parent.parent
REPO_IMAGE = ROOT / "assets" / "welcome.png"      # permanent copy in the repo (preferred)
CACHED_IMAGE = ROOT / "data" / "welcome.png"      # downloaded copy, survives restarts
# the banner lives as an attachment in #others-important; the bot finds that message itself and
# downloads the file through Discord (pasted CDN links expire, this doesn't)
IMAGE_CHANNEL_ID = 1495527690436870238
IMAGE_ATTACHMENT_ID = 1495536199719194786
IMAGE_FILENAME = "Cipher_2.png"
# last resort if the message can't be found (expires 2026-12-09)
IMAGE_URL = ("https://media.discordapp.net/attachments/1495527690436870238/1495536199719194786/Cipher_2.png"
             "?ex=6b191edf&is=6b17cd5f&hm=019272fb23ce8fd5c7960aab38f1982cc828b82e8789866695f56585025fa7f9"
             "&format=png&width=2048&height=796")


def welcome_channel(guild: discord.Guild) -> Optional[discord.TextChannel]:
    ch = guild.get_channel(get_setting(guild.id, "welcome_channel_id", DEFAULT_CHANNEL_ID))
    return ch if isinstance(ch, discord.TextChannel) else guild.system_channel


def rules_channel(guild: discord.Guild):
    ch = guild.get_channel(get_setting(guild.id, "rules_channel_id") or 0)
    if isinstance(ch, discord.TextChannel):
        return ch
    return guild.rules_channel or discord.utils.find(lambda c: "rules" in c.name, guild.text_channels)


def image_path() -> Optional[pathlib.Path]:
    for p in (REPO_IMAGE, CACHED_IMAGE):
        if p.exists() and p.stat().st_size > 0:
            return p
    return None


def welcome_message(member: discord.Member):
    """Content, embed and image file for a welcome, same layout as the old Decipher."""
    guild = member.guild
    rules = rules_channel(guild)
    rules_text = rules.mention if rules else "#rules"
    e = discord.Embed(
        title="A new member joined!",
        description=(f"Welcome to the server, {member.mention}! Glad to have you here.\n\n"
                     f"You are our **{guild.member_count}** member! Make sure to check out {rules_text} "
                     f"before you start chatting."),
        color=GREEN,
        timestamp=discord.utils.utcnow(),
    )
    e.set_thumbnail(url=member.display_avatar.url)
    e.set_footer(text=f"User ID: {member.id}")
    file = None
    path = image_path()
    if path:
        file = discord.File(path, filename="welcome.png")
        e.set_image(url="attachment://welcome.png")
    return member.mention, e, file


class Welcome(commands.Cog, name="Welcome"):
    """Greets new members, gives them their role and sends them to the rules."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self):
        if image_path() is None:
            asyncio.create_task(self.fetch_image())

    async def fetch_image(self):
        """Gets the banner from the original message in #others-important."""
        await self.bot.wait_until_ready()
        channel = self.bot.get_channel(IMAGE_CHANNEL_ID)
        if channel is not None:
            try:
                async for msg in channel.history(limit=1000):
                    for a in msg.attachments:
                        if a.id == IMAGE_ATTACHMENT_ID or a.filename == IMAGE_FILENAME:
                            CACHED_IMAGE.parent.mkdir(parents=True, exist_ok=True)
                            await a.save(CACHED_IMAGE)
                            log.info("Welcome image saved from #%s", channel.name)
                            return
            except discord.HTTPException:
                log.exception("Couldn't read the welcome image channel")
        log.warning("Welcome image message not found, trying the old link")
        await self.download_image()

    async def download_image(self):
        try:
            async with aiohttp.ClientSession() as s:
                async with s.get(IMAGE_URL, timeout=aiohttp.ClientTimeout(total=30)) as r:
                    if r.status == 200:
                        CACHED_IMAGE.parent.mkdir(parents=True, exist_ok=True)
                        CACHED_IMAGE.write_bytes(await r.read())
                        log.info("Welcome image saved")
                    else:
                        log.warning("Welcome image download failed: HTTP %s", r.status)
        except Exception:
            log.exception("Welcome image download failed")

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if member.bot:
            return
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
        ids = get_setting(guild.id, "autorole_ids", DEFAULT_AUTOROLES)
        roles = [r for r in (guild.get_role(i) for i in ids) if r and r < guild.me.top_role and not r.managed]
        if roles:
            try:
                await member.add_roles(*roles, reason="Decipher: autorole")
            except discord.HTTPException:
                pass

    @commands.command(help="Shows the welcome message as if you just joined")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    async def weltest(self, ctx: commands.Context):
        content, e, file = welcome_message(ctx.author)
        where = welcome_channel(ctx.guild)
        note = f"-# preview · real ones go to {where.mention}" if where else "-# preview · no welcome channel found"
        if file is None:
            note += " · welcome image missing, fetching it now"
            asyncio.create_task(self.fetch_image())
        kwargs = {"file": file} if file else {}
        await ctx.send(content=note, embed=e, **kwargs, allowed_mentions=discord.AllowedMentions.none())


async def setup(bot: commands.Bot):
    await bot.add_cog(Welcome(bot))
