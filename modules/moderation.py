"""Moderation module: warns, kicks, bans, tempbans, mutes, cases, history and channel tools."""
import time
from datetime import timedelta

import discord
from discord.ext import commands, tasks

from modules._db import create_case, db, now
from modules._util import (NO_REASON, Duration, audit, embed, fmt_duration, hierarchy_error, parse_duration,
                           refuse, send_log, try_dm)

MAX_TIMEOUT = timedelta(days=28)  # Discord's limit
ACTION_NAMES = {
    "warn": "Warn", "kick": "Kick", "ban": "Ban", "tempban": "Tempban", "unban": "Unban",
    "softban": "Softban", "mute": "Mute", "unmute": "Unmute", "jail": "Jail", "unjail": "Unjail",
}


class Moderation(commands.Cog, name="Moderation"):
    """Commands for keeping the server in order."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self):
        self.tempban_loop.start()

    async def cog_unload(self):
        self.tempban_loop.cancel()

    async def cog_check(self, ctx: commands.Context) -> bool:
        if ctx.guild is None:
            raise commands.NoPrivateMessage()
        return True

    def _new_case(self, ctx, action: str, user_id: int, reason: str, duration=None) -> int:
        secs = int(duration.total_seconds()) if isinstance(duration, timedelta) else duration
        ctx.case = create_case(ctx.guild.id, action, user_id, ctx.author.id, reason, secs)
        ctx.done = True
        return ctx.case

    # ================= WARNINGS =================
    @commands.command(help="Warns a user", usage="<user> [reason]")
    @commands.has_permissions(moderate_members=True)
    async def warn(self, ctx, member: discord.Member, *, reason: str = NO_REASON):
        if err := hierarchy_error(ctx, member):
            return await refuse(ctx, err)
        db.execute("INSERT INTO warnings (guild_id, user_id, mod_id, reason, created_at) VALUES (?,?,?,?,?)",
                   (ctx.guild.id, member.id, ctx.author.id, reason, now()))
        db.commit()
        count = db.execute("SELECT COUNT(*) FROM warnings WHERE guild_id=? AND user_id=?",
                           (ctx.guild.id, member.id)).fetchone()[0]
        num = self._new_case(ctx, "warn", member.id, reason)
        dmed = await try_dm(member, f"You were warned in **{ctx.guild.name}**.\nReason: {reason}")
        note = "" if dmed else "\n-# Couldn't DM them."
        await ctx.send(embed=embed(f"**{member}** has been warned. That's warning {count}.\n"
                                   f"Reason: {reason}{note}", title=f"Case {num}"))

    @commands.command(aliases=["warns"], help="Shows a user's warnings", usage="[user]")
    @commands.has_permissions(moderate_members=True)
    async def warnings(self, ctx, member: discord.Member = None):
        member = member or ctx.author
        ctx.done = True
        rows = db.execute("SELECT id, mod_id, reason, created_at FROM warnings WHERE guild_id=? AND user_id=? "
                          "ORDER BY id", (ctx.guild.id, member.id)).fetchall()
        if not rows:
            return await ctx.send(embed=embed(f"**{member}** has no warnings."))
        e = embed(title=f"Warnings · {member} · {len(rows)}")
        for r in rows[-25:]:
            e.add_field(name=f"ID {r['id']} · <t:{r['created_at']}:d>"[:256],
                        value=f"{r['reason'][:900]}\n-# by <@{r['mod_id']}>", inline=False)
        await ctx.send(embed=e)

    @commands.command(aliases=["unwarn"], help="Deletes one warning by its ID", usage="<warning ID>")
    @commands.has_permissions(moderate_members=True)
    async def delwarn(self, ctx, warning_id: int):
        cur = db.execute("DELETE FROM warnings WHERE id=? AND guild_id=?", (warning_id, ctx.guild.id))
        db.commit()
        if not cur.rowcount:
            return await refuse(ctx, f"No warning with ID `{warning_id}` in this server.")
        ctx.done = True
        await ctx.send(embed=embed(f"Deleted warning `{warning_id}`."))

    @commands.command(help="Deletes all warnings of a user", usage="<user>")
    @commands.has_permissions(administrator=True)
    async def clearwarns(self, ctx, member: discord.Member):
        cur = db.execute("DELETE FROM warnings WHERE guild_id=? AND user_id=?", (ctx.guild.id, member.id))
        db.commit()
        ctx.done = True
        await ctx.send(embed=embed(f"Cleared {cur.rowcount} warning(s) for **{member}**."))

    # ================= CASES / HISTORY =================
    @commands.command(aliases=["modlogs"], help="Shows everything a user was punished for", usage="<user>")
    @commands.has_permissions(moderate_members=True)
    async def history(self, ctx, user: discord.User):
        ctx.done = True
        rows = db.execute("SELECT * FROM cases WHERE guild_id=? AND user_id=? ORDER BY num DESC",
                          (ctx.guild.id, user.id)).fetchall()
        if not rows:
            return await ctx.send(embed=embed(f"**{user}** has a clean record."))
        lines = []
        for r in rows[:20]:
            dur = f" · {fmt_duration(r['duration'])}" if r["duration"] else ""
            lines.append(f"`#{r['num']}` **{ACTION_NAMES.get(r['action'], r['action'])}**{dur} · "
                         f"<t:{r['created_at']}:R> · <@{r['mod_id']}>\n{r['reason'][:150]}")
        e = embed("\n\n".join(lines)[:4000], title=f"History · {user}")
        e.set_footer(text=f"{len(rows)} case(s)" + (" · showing newest 20" if len(rows) > 20 else ""))
        await ctx.send(embed=e)

    @commands.command(help="Shows one case", usage="<case number>")
    @commands.has_permissions(moderate_members=True)
    async def case(self, ctx, number: int):
        r = db.execute("SELECT * FROM cases WHERE guild_id=? AND num=?", (ctx.guild.id, number)).fetchone()
        if r is None:
            return await refuse(ctx, f"There's no case {number}.")
        ctx.done = True
        e = embed(title=f"Case {r['num']} · {ACTION_NAMES.get(r['action'], r['action'])}")
        e.add_field(name="User", value=f"<@{r['user_id']}> ({r['user_id']})")
        e.add_field(name="Moderator", value=f"<@{r['mod_id']}>")
        e.add_field(name="When", value=f"<t:{r['created_at']}:f>")
        if r["duration"]:
            e.add_field(name="Duration", value=fmt_duration(r["duration"]))
        e.add_field(name="Reason", value=r["reason"][:1024], inline=False)
        await ctx.send(embed=e)

    @commands.command(help="Changes the reason of a case", usage="<case number> <new reason>")
    @commands.has_permissions(moderate_members=True)
    async def reason(self, ctx, number: int, *, new_reason: str):
        cur = db.execute("UPDATE cases SET reason=? WHERE guild_id=? AND num=?", (new_reason, ctx.guild.id, number))
        db.commit()
        if not cur.rowcount:
            return await refuse(ctx, f"There's no case {number}.")
        ctx.case, ctx.done = number, True
        await ctx.send(embed=embed(f"Updated the reason of case {number}."))

    # ================= KICK / BAN =================
    @commands.command(help="Kicks a user from the server", usage="<user> [reason]")
    @commands.has_permissions(kick_members=True)
    @commands.bot_has_permissions(kick_members=True)
    async def kick(self, ctx, member: discord.Member, *, reason: str = NO_REASON):
        if err := hierarchy_error(ctx, member):
            return await refuse(ctx, err)
        await try_dm(member, f"You were kicked from **{ctx.guild.name}**.\nReason: {reason}")
        await member.kick(reason=audit(ctx, reason))
        num = self._new_case(ctx, "kick", member.id, reason)
        await ctx.send(embed=embed(f"**{member}** was kicked.\nReason: {reason}", title=f"Case {num}"))

    async def _ban(self, ctx, user: discord.User, reason: str, duration: timedelta = None):
        member = ctx.guild.get_member(user.id)
        if member and (err := hierarchy_error(ctx, member)):
            return await refuse(ctx, err)
        if member:
            how_long = f" for {fmt_duration(duration)}" if duration else ""
            await try_dm(member, f"You were banned from **{ctx.guild.name}**{how_long}.\nReason: {reason}")
        await ctx.guild.ban(user, reason=audit(ctx, reason), delete_message_seconds=0)
        if duration:
            db.execute("INSERT OR REPLACE INTO tempbans (guild_id, user_id, expires_at) VALUES (?,?,?)",
                       (ctx.guild.id, user.id, now() + int(duration.total_seconds())))
        else:
            db.execute("DELETE FROM tempbans WHERE guild_id=? AND user_id=?", (ctx.guild.id, user.id))
        db.commit()
        num = self._new_case(ctx, "tempban" if duration else "ban", user.id, reason, duration)
        until = f"\nUnbanned <t:{now() + int(duration.total_seconds())}:R>." if duration else ""
        await ctx.send(embed=embed(f"**{user}** was banned.\nReason: {reason}{until}", title=f"Case {num}"))

    @commands.command(help="Bans a user (also works with IDs of people not in the server)", usage="<user> [reason]")
    @commands.has_permissions(ban_members=True)
    @commands.bot_has_permissions(ban_members=True)
    async def ban(self, ctx, user: discord.User, *, reason: str = NO_REASON):
        await self._ban(ctx, user, reason)

    @commands.command(help="Bans a user for a while, then unbans them automatically",
                      usage="<user> <duration> [reason]")
    @commands.has_permissions(ban_members=True)
    @commands.bot_has_permissions(ban_members=True)
    async def tempban(self, ctx, user: discord.User, duration: Duration, *, reason: str = NO_REASON):
        await self._ban(ctx, user, reason, duration)

    @commands.command(help="Unbans a user by ID", usage="<user ID> [reason]")
    @commands.has_permissions(ban_members=True)
    @commands.bot_has_permissions(ban_members=True)
    async def unban(self, ctx, user: discord.User, *, reason: str = NO_REASON):
        try:
            await ctx.guild.unban(user, reason=audit(ctx, reason))
        except discord.NotFound:
            return await refuse(ctx, f"**{user}** isn't banned.")
        db.execute("DELETE FROM tempbans WHERE guild_id=? AND user_id=?", (ctx.guild.id, user.id))
        db.commit()
        num = self._new_case(ctx, "unban", user.id, reason)
        await ctx.send(embed=embed(f"**{user}** was unbanned.", title=f"Case {num}"))

    @commands.command(help="Bans and instantly unbans a user, deleting their last 7 days of messages",
                      usage="<user> [reason]")
    @commands.has_permissions(ban_members=True)
    @commands.bot_has_permissions(ban_members=True)
    async def softban(self, ctx, member: discord.Member, *, reason: str = NO_REASON):
        if err := hierarchy_error(ctx, member):
            return await refuse(ctx, err)
        await try_dm(member, f"You were kicked from **{ctx.guild.name}** and your recent messages were removed.\n"
                             f"Reason: {reason}")
        await ctx.guild.ban(member, reason=audit(ctx, reason), delete_message_seconds=7 * 86400)
        await ctx.guild.unban(member, reason="Softban")
        num = self._new_case(ctx, "softban", member.id, reason)
        await ctx.send(embed=embed(f"**{member}** was softbanned.\nReason: {reason}", title=f"Case {num}"))

    @tasks.loop(seconds=30)
    async def tempban_loop(self):
        rows = db.execute("SELECT guild_id, user_id FROM tempbans WHERE expires_at<=?", (now(),)).fetchall()
        for r in rows:
            db.execute("DELETE FROM tempbans WHERE guild_id=? AND user_id=?", (r["guild_id"], r["user_id"]))
            db.commit()
            guild = self.bot.get_guild(r["guild_id"])
            if guild is None:
                continue
            try:
                await guild.unban(discord.Object(id=r["user_id"]), reason="Tempban expired")
            except discord.HTTPException:
                continue
            num = create_case(guild.id, "unban", r["user_id"], self.bot.user.id, "Tempban expired")
            await send_log(guild, embed=embed(f"<@{r['user_id']}> ({r['user_id']}) was unbanned automatically.",
                                              title=f"Tempban expired · case {num}"))

    @tempban_loop.before_loop
    async def _wait_ready(self):
        await self.bot.wait_until_ready()

    # ================= MUTE (timeout) =================
    @commands.command(aliases=["timeout"], help="Mutes a user for a while (max 28d)",
                      usage="<user> <duration> [reason]")
    @commands.has_permissions(moderate_members=True)
    @commands.bot_has_permissions(moderate_members=True)
    async def mute(self, ctx, member: discord.Member, duration: Duration, *, reason: str = NO_REASON):
        if err := hierarchy_error(ctx, member):
            return await refuse(ctx, err)
        if member.guild_permissions.administrator:
            return await refuse(ctx, "Discord doesn't allow muting administrators.")
        duration = min(duration, MAX_TIMEOUT)
        await member.timeout(duration, reason=audit(ctx, reason))
        await try_dm(member, f"You were muted in **{ctx.guild.name}** for {fmt_duration(duration)}.\nReason: {reason}")
        num = self._new_case(ctx, "mute", member.id, reason, duration)
        await ctx.send(embed=embed(f"**{member}** was muted for {fmt_duration(duration)}.\nReason: {reason}",
                                   title=f"Case {num}"))

    @commands.command(aliases=["untimeout"], help="Unmutes a user", usage="<user> [reason]")
    @commands.has_permissions(moderate_members=True)
    @commands.bot_has_permissions(moderate_members=True)
    async def unmute(self, ctx, member: discord.Member, *, reason: str = NO_REASON):
        if not member.is_timed_out():
            return await refuse(ctx, f"**{member}** isn't muted.")
        await member.timeout(None, reason=audit(ctx, reason))
        num = self._new_case(ctx, "unmute", member.id, reason)
        await ctx.send(embed=embed(f"**{member}** was unmuted.", title=f"Case {num}"))

    # ================= CHANNEL TOOLS =================
    @commands.command(aliases=["clear", "clean"], help="Deletes messages, optionally only from one user",
                      usage="<amount 1-500> [user]")
    @commands.has_permissions(manage_messages=True)
    @commands.bot_has_permissions(manage_messages=True, read_message_history=True)
    async def purge(self, ctx, amount: int, member: discord.Member = None):
        if not 1 <= amount <= 500:
            return await refuse(ctx, "Amount must be between 1 and 500.")
        check = (lambda m: m.author.id == member.id) if member else (lambda m: True)
        await ctx.message.delete()
        deleted = await ctx.channel.purge(limit=amount, check=check, bulk=True)
        ctx.done = True
        who = f" from **{member}**" if member else ""
        await ctx.send(embed=embed(f"Deleted {len(deleted)} message(s){who}."), delete_after=5)

    @commands.command(help="Sets slowmode for this channel (e.g. 10s, 1m, off)", usage="<duration | off>")
    @commands.has_permissions(manage_channels=True)
    @commands.bot_has_permissions(manage_channels=True)
    async def slowmode(self, ctx, value: str):
        if value.lower() in ("off", "0", "none"):
            seconds = 0
        else:
            td = parse_duration(value) or (timedelta(seconds=int(value)) if value.isdigit() else None)
            if td is None:
                return await refuse(ctx, "Use something like `10s`, `1m`, `2h` or `off`.")
            seconds = int(td.total_seconds())
            if seconds > 21600:
                return await refuse(ctx, "Slowmode can be at most 6h.")
        await ctx.channel.edit(slowmode_delay=seconds, reason=audit(ctx, "Slowmode"))
        ctx.done = True
        await ctx.send(embed=embed("Slowmode is off." if seconds == 0 else
                                   f"Slowmode set to {fmt_duration(seconds)}."))

    @commands.command(help="Locks a channel so members can't talk", usage="[channel] [reason]")
    @commands.has_permissions(manage_channels=True)
    @commands.bot_has_permissions(manage_channels=True)
    async def lock(self, ctx, channel: discord.TextChannel = None, *, reason: str = NO_REASON):
        channel = channel or ctx.channel
        ow = channel.overwrites_for(ctx.guild.default_role)
        ow.send_messages = False
        await channel.set_permissions(ctx.guild.default_role, overwrite=ow, reason=audit(ctx, reason))
        ctx.done = True
        await ctx.send(embed=embed(f"{channel.mention} is locked.\nReason: {reason}"))

    @commands.command(help="Unlocks a locked channel", usage="[channel]")
    @commands.has_permissions(manage_channels=True)
    @commands.bot_has_permissions(manage_channels=True)
    async def unlock(self, ctx, channel: discord.TextChannel = None):
        channel = channel or ctx.channel
        ow = channel.overwrites_for(ctx.guild.default_role)
        ow.send_messages = None  # back to default instead of forcing "allow"
        await channel.set_permissions(ctx.guild.default_role, overwrite=ow, reason=audit(ctx, "Unlock"))
        ctx.done = True
        await ctx.send(embed=embed(f"{channel.mention} is unlocked."))

    @commands.command(aliases=["nickname"], help="Changes a user's nickname (leave empty to reset)",
                      usage="<user> [new nickname]")
    @commands.has_permissions(manage_nicknames=True)
    @commands.bot_has_permissions(manage_nicknames=True)
    async def nick(self, ctx, member: discord.Member, *, nickname: str = None):
        if member != ctx.author and (err := hierarchy_error(ctx, member)):
            return await refuse(ctx, err)
        if nickname and len(nickname) > 32:
            return await refuse(ctx, "Nicknames can be at most 32 characters.")
        await member.edit(nick=nickname, reason=audit(ctx, "Nickname change"))
        ctx.done = True
        await ctx.send(embed=embed(f"Nickname {'set to **' + nickname + '**' if nickname else 'reset'} "
                                   f"for **{member}**."))


async def setup(bot: commands.Bot):
    await bot.add_cog(Moderation(bot))
