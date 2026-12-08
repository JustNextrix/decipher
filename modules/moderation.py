"""Moderation module: warns, kicks, bans, mutes, purge, lock, slowmode..."""
import pathlib
import re
import sqlite3
import time
from datetime import timedelta
from typing import Optional

import discord
from discord.ext import commands

DB_PATH = pathlib.Path(__file__).resolve().parent.parent / "data" / "decipher.db"
NO_REASON = "No reason given"
MAX_TIMEOUT = timedelta(days=28)  # Discord's limit

# ---------- helpers ----------
_DUR_RE = re.compile(r"(\d+)\s*(s|m|h|d|w)", re.I)
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def parse_duration(text: str) -> Optional[timedelta]:
    text = text.strip().lower()
    parts = _DUR_RE.findall(text)
    if not parts or _DUR_RE.sub("", text).strip():
        return None
    return timedelta(seconds=sum(int(n) * _UNITS[u] for n, u in parts))


def fmt_duration(td: timedelta) -> str:
    secs, out = int(td.total_seconds()), []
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


def mod_embed(text: str, color: discord.Color) -> discord.Embed:
    return discord.Embed(description=text, color=color)


class Moderation(commands.Cog, name="Moderation"):
    """Commands for keeping the server in order."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(DB_PATH)
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS warnings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                mod_id INTEGER NOT NULL,
                reason TEXT NOT NULL,
                created_at INTEGER NOT NULL)"""
        )
        self.db.commit()

    def cog_unload(self):
        self.db.close()

    async def cog_check(self, ctx: commands.Context) -> bool:
        if ctx.guild is None:
            raise commands.NoPrivateMessage()
        return True

    # Returns an error message if the author/bot may not act on target, else None.
    def hierarchy_error(self, ctx: commands.Context, target: discord.Member) -> Optional[str]:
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

    @staticmethod
    async def try_dm(user: discord.abc.User, text: str) -> bool:
        try:
            await user.send(text)
            return True
        except (discord.Forbidden, discord.HTTPException):
            return False

    @staticmethod
    def audit(ctx: commands.Context, reason: str) -> str:
        return f"{ctx.author} ({ctx.author.id}): {reason}"[:512]

    # ================= WARNINGS =================
    @commands.command(help="Warns a user", usage="<user> [reason]")
    @commands.has_permissions(moderate_members=True)
    async def warn(self, ctx, member: discord.Member, *, reason: str = NO_REASON):
        if err := self.hierarchy_error(ctx, member):
            return await ctx.send(err)
        self.db.execute(
            "INSERT INTO warnings (guild_id, user_id, mod_id, reason, created_at) VALUES (?,?,?,?,?)",
            (ctx.guild.id, member.id, ctx.author.id, reason, int(time.time())),
        )
        self.db.commit()
        count = self.db.execute(
            "SELECT COUNT(*) FROM warnings WHERE guild_id=? AND user_id=?", (ctx.guild.id, member.id)
        ).fetchone()[0]
        dmed = await self.try_dm(member, f"You were warned in **{ctx.guild.name}**: {reason}")
        note = "" if dmed else " (couldn't DM them)"
        await ctx.send(embed=mod_embed(
            f"⚠️ **{member}** has been warned (warning #{count}){note}\n**Reason:** {reason}", discord.Color.gold()))

    @commands.command(aliases=["warns"], help="Shows a user's warnings", usage="[user]")
    @commands.has_permissions(moderate_members=True)
    async def warnings(self, ctx, member: discord.Member = None):
        member = member or ctx.author
        rows = self.db.execute(
            "SELECT id, mod_id, reason, created_at FROM warnings WHERE guild_id=? AND user_id=? ORDER BY id",
            (ctx.guild.id, member.id),
        ).fetchall()
        if not rows:
            return await ctx.send(f"**{member}** has no warnings.")
        embed = discord.Embed(title=f"Warnings for {member} ({len(rows)})", color=discord.Color.gold())
        for wid, mod_id, reason, ts in rows[-25:]:  # embed field limit
            embed.add_field(name=f"ID {wid} • <t:{ts}:d>"[:256],
                            value=f"{reason[:900]}\nby <@{mod_id}>", inline=False)
        if len(rows) > 25:
            embed.set_footer(text="Showing the 25 newest")
        await ctx.send(embed=embed)

    @commands.command(aliases=["unwarn"], help="Deletes one warning by its ID", usage="<warning ID>")
    @commands.has_permissions(moderate_members=True)
    async def delwarn(self, ctx, warning_id: int):
        cur = self.db.execute("DELETE FROM warnings WHERE id=? AND guild_id=?", (warning_id, ctx.guild.id))
        self.db.commit()
        if cur.rowcount:
            await ctx.send(f"✅ Deleted warning `{warning_id}`.")
        else:
            await ctx.send(f"No warning with ID `{warning_id}` in this server.")

    @commands.command(help="Deletes all warnings of a user", usage="<user>")
    @commands.has_permissions(administrator=True)
    async def clearwarns(self, ctx, member: discord.Member):
        cur = self.db.execute("DELETE FROM warnings WHERE guild_id=? AND user_id=?", (ctx.guild.id, member.id))
        self.db.commit()
        await ctx.send(f"✅ Cleared {cur.rowcount} warning(s) for **{member}**.")

    # ================= KICK / BAN =================
    @commands.command(help="Kicks a user from the server", usage="<user> [reason]")
    @commands.has_permissions(kick_members=True)
    @commands.bot_has_permissions(kick_members=True)
    async def kick(self, ctx, member: discord.Member, *, reason: str = NO_REASON):
        if err := self.hierarchy_error(ctx, member):
            return await ctx.send(err)
        await self.try_dm(member, f"You were kicked from **{ctx.guild.name}**: {reason}")
        await member.kick(reason=self.audit(ctx, reason))
        await ctx.send(embed=mod_embed(f"👢 **{member}** was kicked.\n**Reason:** {reason}", discord.Color.orange()))

    @commands.command(help="Bans a user (works with IDs of people not in the server)", usage="<user> [reason]")
    @commands.has_permissions(ban_members=True)
    @commands.bot_has_permissions(ban_members=True)
    async def ban(self, ctx, user: discord.User, *, reason: str = NO_REASON):
        member = ctx.guild.get_member(user.id)
        if member and (err := self.hierarchy_error(ctx, member)):
            return await ctx.send(err)
        if member:
            await self.try_dm(member, f"You were banned from **{ctx.guild.name}**: {reason}")
        await ctx.guild.ban(user, reason=self.audit(ctx, reason), delete_message_seconds=0)
        await ctx.send(embed=mod_embed(f"🔨 **{user}** was banned.\n**Reason:** {reason}", discord.Color.red()))

    @commands.command(help="Unbans a user by ID", usage="<user ID> [reason]")
    @commands.has_permissions(ban_members=True)
    @commands.bot_has_permissions(ban_members=True)
    async def unban(self, ctx, user: discord.User, *, reason: str = NO_REASON):
        try:
            await ctx.guild.unban(user, reason=self.audit(ctx, reason))
        except discord.NotFound:
            return await ctx.send(f"**{user}** isn't banned.")
        await ctx.send(embed=mod_embed(f"✅ **{user}** was unbanned.", discord.Color.green()))

    @commands.command(help="Bans and instantly unbans a user to delete their last 7 days of messages",
                      usage="<user> [reason]")
    @commands.has_permissions(ban_members=True)
    @commands.bot_has_permissions(ban_members=True)
    async def softban(self, ctx, member: discord.Member, *, reason: str = NO_REASON):
        if err := self.hierarchy_error(ctx, member):
            return await ctx.send(err)
        await self.try_dm(member, f"You were kicked from **{ctx.guild.name}** and your recent messages were removed: {reason}")
        await ctx.guild.ban(member, reason=self.audit(ctx, reason), delete_message_seconds=7 * 86400)
        await ctx.guild.unban(member, reason="Softban")
        await ctx.send(embed=mod_embed(f"🧹 **{member}** was softbanned.\n**Reason:** {reason}", discord.Color.orange()))

    # ================= MUTE (timeout) =================
    @commands.command(aliases=["timeout"], help="Mutes a user for a while (max 28d)", usage="<user> <duration> [reason]")
    @commands.has_permissions(moderate_members=True)
    @commands.bot_has_permissions(moderate_members=True)
    async def mute(self, ctx, member: discord.Member, duration: Duration, *, reason: str = NO_REASON):
        if err := self.hierarchy_error(ctx, member):
            return await ctx.send(err)
        if member.guild_permissions.administrator:
            return await ctx.send("Discord doesn't allow muting administrators.")
        duration = min(duration, MAX_TIMEOUT)
        await member.timeout(duration, reason=self.audit(ctx, reason))
        await self.try_dm(member, f"You were muted in **{ctx.guild.name}** for {fmt_duration(duration)}: {reason}")
        await ctx.send(embed=mod_embed(
            f"🔇 **{member}** was muted for **{fmt_duration(duration)}**.\n**Reason:** {reason}", discord.Color.dark_gray()))

    @commands.command(aliases=["untimeout"], help="Unmutes a user", usage="<user>")
    @commands.has_permissions(moderate_members=True)
    @commands.bot_has_permissions(moderate_members=True)
    async def unmute(self, ctx, member: discord.Member):
        if not member.is_timed_out():
            return await ctx.send(f"**{member}** isn't muted.")
        await member.timeout(None, reason=self.audit(ctx, "Unmute"))
        await ctx.send(embed=mod_embed(f"🔊 **{member}** was unmuted.", discord.Color.green()))

    # ================= CHANNEL TOOLS =================
    @commands.command(aliases=["clear", "clean"], help="Deletes messages, optionally only from one user",
                      usage="<amount 1-500> [user]")
    @commands.has_permissions(manage_messages=True)
    @commands.bot_has_permissions(manage_messages=True, read_message_history=True)
    async def purge(self, ctx, amount: int, member: discord.Member = None):
        if not 1 <= amount <= 500:
            return await ctx.send("Amount must be between 1 and 500.")
        check = (lambda m: m.author.id == member.id) if member else (lambda m: True)
        await ctx.message.delete()
        deleted = await ctx.channel.purge(limit=amount, check=check, bulk=True)
        who = f" from **{member}**" if member else ""
        await ctx.send(f"🗑️ Deleted {len(deleted)} message(s){who}.", delete_after=5)

    @commands.command(help="Sets slowmode for this channel (e.g. 10s, 1m, off)", usage="<duration | off>")
    @commands.has_permissions(manage_channels=True)
    @commands.bot_has_permissions(manage_channels=True)
    async def slowmode(self, ctx, value: str):
        if value.lower() in ("off", "0", "none"):
            seconds = 0
        else:
            td = parse_duration(value) or (timedelta(seconds=int(value)) if value.isdigit() else None)
            if td is None:
                return await ctx.send("Use something like `10s`, `1m`, `2h` or `off`.")
            seconds = int(td.total_seconds())
            if seconds > 21600:
                return await ctx.send("Slowmode can be at most 6h.")
        await ctx.channel.edit(slowmode_delay=seconds, reason=self.audit(ctx, "Slowmode"))
        await ctx.send("🐢 Slowmode off." if seconds == 0 else f"🐢 Slowmode set to **{fmt_duration(timedelta(seconds=seconds))}**.")

    @commands.command(help="Locks a channel so members can't talk", usage="[channel] [reason]")
    @commands.has_permissions(manage_channels=True)
    @commands.bot_has_permissions(manage_channels=True)
    async def lock(self, ctx, channel: discord.TextChannel = None, *, reason: str = NO_REASON):
        channel = channel or ctx.channel
        ow = channel.overwrites_for(ctx.guild.default_role)
        ow.send_messages = False
        await channel.set_permissions(ctx.guild.default_role, overwrite=ow, reason=self.audit(ctx, reason))
        await ctx.send(embed=mod_embed(f"🔒 {channel.mention} is locked.\n**Reason:** {reason}", discord.Color.red()))

    @commands.command(help="Unlocks a locked channel", usage="[channel]")
    @commands.has_permissions(manage_channels=True)
    @commands.bot_has_permissions(manage_channels=True)
    async def unlock(self, ctx, channel: discord.TextChannel = None):
        channel = channel or ctx.channel
        ow = channel.overwrites_for(ctx.guild.default_role)
        ow.send_messages = None  # back to default instead of forcing "allow"
        await channel.set_permissions(ctx.guild.default_role, overwrite=ow, reason=self.audit(ctx, "Unlock"))
        await ctx.send(embed=mod_embed(f"🔓 {channel.mention} is unlocked.", discord.Color.green()))

    @commands.command(aliases=["nickname"], help="Changes a user's nickname (leave empty to reset)",
                      usage="<user> [new nickname]")
    @commands.has_permissions(manage_nicknames=True)
    @commands.bot_has_permissions(manage_nicknames=True)
    async def nick(self, ctx, member: discord.Member, *, nickname: str = None):
        if member != ctx.author and (err := self.hierarchy_error(ctx, member)):
            return await ctx.send(err)
        if nickname and len(nickname) > 32:
            return await ctx.send("Nicknames can be at most 32 characters.")
        await member.edit(nick=nickname, reason=self.audit(ctx, "Nickname change"))
        await ctx.send(f"✅ Nickname {'set to **' + nickname + '**' if nickname else 'reset'} for **{member}**.")


async def setup(bot: commands.Bot):
    await bot.add_cog(Moderation(bot))
