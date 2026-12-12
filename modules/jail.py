"""Jail module: take someone's roles away so they only see #jail, sort the beef out there,
give everything back on unjail. When the last person leaves jail, a full transcript (with all
media) goes to the log channel and #jail is wiped clean."""
import asyncio
import io
import json
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import discord
from discord.ext import commands, tasks

from modules._db import create_case, db, get_setting, now, set_setting
from modules._util import (NO_REASON, Duration, audit, embed, fmt_duration, hierarchy_error, refuse, send_log,
                           try_dm)

PO = discord.PermissionOverwrite
MAX_FILES_PER_MESSAGE = 10


class Jail(commands.Cog, name="Jail"):
    """Separate people into #jail to sort things out."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.locks: Dict[int, asyncio.Lock] = {}

    async def cog_load(self):
        self.expiry_loop.start()

    async def cog_unload(self):
        self.expiry_loop.cancel()

    async def cog_check(self, ctx: commands.Context) -> bool:
        if ctx.guild is None:
            raise commands.NoPrivateMessage()
        return True

    def lock(self, guild_id: int) -> asyncio.Lock:
        return self.locks.setdefault(guild_id, asyncio.Lock())

    # ---------- setup: Jailed role + #jail channel ----------
    def jail_role(self, guild: discord.Guild) -> Optional[discord.Role]:
        rid = get_setting(guild.id, "jail_role_id")
        return guild.get_role(rid) if rid else None

    def jail_channel(self, guild: discord.Guild) -> Optional[discord.TextChannel]:
        cid = get_setting(guild.id, "jail_channel_id")
        ch = guild.get_channel(cid) if cid else None
        return ch if isinstance(ch, discord.TextChannel) else None

    def setup_problem(self, guild: discord.Guild) -> Optional[str]:
        """Jail needs a role and a channel picked in the dashboard (nothing is created automatically)."""
        role, channel = self.jail_role(guild), self.jail_channel(guild)
        if role is None or channel is None:
            return "Jail isn't set up yet: pick the jail role and jail channel in the dashboard (Jail section)."
        if role >= guild.me.top_role:
            return f"The jail role {role.mention} is above my role, so I can't give it out."
        return None

    async def apply_role(self, guild: discord.Guild) -> int:
        """Run after the jail role/channel are picked: hides every channel from the role, opens #jail."""
        role, jail = self.jail_role(guild), self.jail_channel(guild)
        if role is None or jail is None:
            return 0
        changed = 0
        for ch in guild.channels:
            want = PO(view_channel=True, send_messages=True, read_message_history=True, attach_files=True,
                      embed_links=True) if ch.id == jail.id else PO(view_channel=False)
            if ch.overwrites.get(role) == want:
                continue
            try:
                await ch.set_permissions(role, overwrite=want, reason="Azi: jail setup")
                changed += 1
            except discord.HTTPException:
                pass
        return changed

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel):
        """New channels are hidden from jailed people too."""
        role = self.jail_role(channel.guild)
        if role is None or role in channel.overwrites:
            return
        try:
            await channel.set_permissions(role, view_channel=False, reason="Azi: hide from jailed")
        except discord.HTTPException:
            pass

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        """Leaving and rejoining doesn't get you out of jail."""
        row = db.execute("SELECT 1 FROM jailed WHERE guild_id=? AND user_id=?",
                         (member.guild.id, member.id)).fetchone()
        role = self.jail_role(member.guild)
        if row and role:
            try:
                await member.add_roles(role, reason="Azi: rejoined while jailed")
            except discord.HTTPException:
                return
            await send_log(member.guild, embed=embed(f"{member.mention} rejoined while jailed and was put back.",
                                                     title="Jail evasion"))

    # ---------- commands ----------
    @commands.command(help="Puts a user in jail: takes all their roles, so they only see #jail",
                      usage="<user> [duration] [reason]")
    @commands.has_permissions(moderate_members=True)
    @commands.bot_has_permissions(manage_roles=True, manage_channels=True)
    async def jail(self, ctx, member: discord.Member, duration: Optional[Duration] = None, *,
                   reason: str = NO_REASON):
        if err := hierarchy_error(ctx, member):
            return await refuse(ctx, err)
        if db.execute("SELECT 1 FROM jailed WHERE guild_id=? AND user_id=?", (ctx.guild.id, member.id)).fetchone():
            return await refuse(ctx, f"**{member}** is already in jail.")
        if problem := self.setup_problem(ctx.guild):
            return await refuse(ctx, problem)
        role, channel = self.jail_role(ctx.guild), self.jail_channel(ctx.guild)
        # roles managed by Discord/integrations (boosts, bots) can't be removed, so they stay
        kept = [r for r in member.roles if r.managed and not r.is_default()]
        removed = [r for r in member.roles if not r.managed and not r.is_default() and r != role]
        await member.edit(roles=kept + [role], reason=audit(ctx, f"Jailed: {reason}"))
        expires = now() + int(duration.total_seconds()) if duration else None
        db.execute("INSERT INTO jailed (guild_id, user_id, role_ids, reason, jailed_at, expires_at) "
                   "VALUES (?,?,?,?,?,?)",
                   (ctx.guild.id, member.id, json.dumps([r.id for r in removed]), reason, now(), expires))
        db.commit()
        ctx.case = create_case(ctx.guild.id, "jail", member.id, ctx.author.id, reason,
                               int(duration.total_seconds()) if duration else None)
        ctx.done = True
        until = f" Released <t:{expires}:R>." if expires else ""
        await channel.send(f"{member.mention} you're in jail.{until}\nReason: {reason}\n"
                           f"-# Sort it out here. Everything in this channel is saved.")
        await try_dm(member, f"You were jailed in **{ctx.guild.name}**.{until}\nReason: {reason}")
        await ctx.send(embed=embed(f"**{member}** is in {channel.mention}"
                                   f"{' for ' + fmt_duration(duration) if duration else ''}.\n"
                                   f"Reason: {reason}\n-# {len(removed)} role(s) saved for later.",
                                   title=f"Case {ctx.case}"))

    @commands.command(aliases=["release"], help="Lets a user out of jail and gives all their roles back",
                      usage="<user> [reason]")
    @commands.has_permissions(moderate_members=True)
    @commands.bot_has_permissions(manage_roles=True, manage_channels=True)
    async def unjail(self, ctx, user: discord.User, *, reason: str = NO_REASON):
        restored = await self.release(ctx.guild, user.id, audit(ctx, f"Unjailed: {reason}"))
        if restored is None:
            return await refuse(ctx, f"**{user}** isn't in jail.")
        ctx.case = create_case(ctx.guild.id, "unjail", user.id, ctx.author.id, reason)
        ctx.done = True
        await ctx.send(embed=embed(f"**{user}** is out of jail. {restored} role(s) given back.",
                                   title=f"Case {ctx.case}"))
        await self.close_if_empty(ctx.guild)

    @commands.command(help="Shows who is in jail right now")
    @commands.has_permissions(moderate_members=True)
    async def jailed(self, ctx):
        ctx.done = True
        rows = db.execute("SELECT * FROM jailed WHERE guild_id=? ORDER BY jailed_at", (ctx.guild.id,)).fetchall()
        if not rows:
            return await ctx.send(embed=embed("Jail is empty."))
        lines = []
        for r in rows:
            until = f" · out <t:{r['expires_at']}:R>" if r["expires_at"] else ""
            lines.append(f"<@{r['user_id']}> · since <t:{r['jailed_at']}:R>{until}\n{r['reason'][:150]}")
        await ctx.send(embed=embed("\n\n".join(lines)[:4000], title=f"In jail · {len(rows)}"))

    # ---------- release + transcript ----------
    async def release(self, guild: discord.Guild, user_id: int, reason: str) -> Optional[int]:
        """Gives roles back and removes the jail record. Returns how many roles came back, None if not jailed."""
        row = db.execute("SELECT * FROM jailed WHERE guild_id=? AND user_id=?", (guild.id, user_id)).fetchone()
        if row is None:
            return None
        db.execute("DELETE FROM jailed WHERE guild_id=? AND user_id=?", (guild.id, user_id))
        db.commit()
        member = guild.get_member(user_id)
        if member is None:
            return 0
        role = self.jail_role(guild)
        saved = [guild.get_role(rid) for rid in json.loads(row["role_ids"])]
        # skip roles that were deleted meanwhile or that are now above the bot
        saved = [r for r in saved if r is not None and r < guild.me.top_role and not r.managed]
        kept = [r for r in member.roles if r.managed and not r.is_default()]
        new_roles = [r for r in dict.fromkeys(kept + saved) if r != role]
        try:
            await member.edit(roles=new_roles, reason=reason)
        except discord.HTTPException:
            return 0
        await try_dm(member, f"You're out of jail in **{guild.name}**. Your roles are back.")
        return len(saved)

    async def close_if_empty(self, guild: discord.Guild):
        """When nobody is left in jail: save the transcript to the log, then wipe #jail."""
        async with self.lock(guild.id):
            if db.execute("SELECT 1 FROM jailed WHERE guild_id=?", (guild.id,)).fetchone():
                return
            channel = self.jail_channel(guild)
            if channel is None:
                return
            messages = [m async for m in channel.history(limit=None, oldest_first=True)]
            if not messages:
                return
            await self.post_transcript(guild, channel, messages)
            # wipe by recreating the channel: instant, and works for messages older than 14 days
            new = await channel.clone(reason="Azi: jail closed, wiping")
            await new.edit(position=channel.position)
            set_setting(guild.id, "jail_channel_id", new.id)
            await channel.delete(reason="Azi: jail closed, wiping")

    async def post_transcript(self, guild: discord.Guild, channel: discord.TextChannel,
                              messages: List[discord.Message]):
        limit = guild.filesize_limit
        media: List[Tuple[str, bytes]] = []
        lines = [
            f"Jail transcript · {guild.name} · #{channel.name}",
            f"Closed {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC · {len(messages)} messages",
            "-" * 60,
        ]
        people = {}
        for m in messages:
            people[m.author.id] = m.author
            ts = m.created_at.strftime("%Y-%m-%d %H:%M:%S")
            text = m.content or ""
            lines.append(f"[{ts}] {m.author} ({m.author.id}): {text}")
            if m.reference and m.reference.message_id:
                lines.append(f"    (reply to message {m.reference.message_id})")
            for a in m.attachments:
                name = f"{len(media) + 1:03d}_{a.filename}"
                size = f"{a.size / 1_048_576:.1f} MB"
                if a.size > limit:
                    lines.append(f"    [file] {a.filename} ({size}) too big to re-upload: {a.url}")
                    continue
                try:
                    media.append((name, await a.read()))
                    lines.append(f"    [file] {a.filename} ({size}) saved as {name}")
                except discord.HTTPException:
                    lines.append(f"    [file] {a.filename} ({size}) couldn't be downloaded: {a.url}")
            for s in m.stickers:
                lines.append(f"    [sticker] {s.name}")
            for e in m.embeds:
                if e.url:
                    lines.append(f"    [link] {e.url}")
        transcript = "\n".join(lines).encode("utf-8")

        summary = embed(title="Jail transcript")
        summary.add_field(name="People", value=", ".join(f"<@{uid}>" for uid in people)[:1024] or "-",
                          inline=False)
        summary.add_field(name="Messages", value=str(len(messages)))
        summary.add_field(name="Files saved", value=str(len(media)))
        await send_log(guild, embed=summary,
                       files=[discord.File(io.BytesIO(transcript), filename=f"jail-{now()}.txt")])

        # media in batches: max 10 files and max the upload limit per message
        batch, batch_size = [], 0
        for name, data in media:
            if batch and (len(batch) >= MAX_FILES_PER_MESSAGE or batch_size + len(data) > limit):
                await send_log(guild, files=[discord.File(io.BytesIO(d), filename=n) for n, d in batch])
                batch, batch_size = [], 0
            batch.append((name, data))
            batch_size += len(data)
        if batch:
            await send_log(guild, files=[discord.File(io.BytesIO(d), filename=n) for n, d in batch])

    # ---------- timed jail ----------
    @tasks.loop(seconds=30)
    async def expiry_loop(self):
        rows = db.execute("SELECT guild_id, user_id FROM jailed WHERE expires_at IS NOT NULL AND expires_at<=?",
                          (now(),)).fetchall()
        touched = set()
        for r in rows:
            guild = self.bot.get_guild(r["guild_id"])
            if guild is None:
                continue
            restored = await self.release(guild, r["user_id"], "Azi: jail time is up")
            if restored is None:
                continue
            num = create_case(guild.id, "unjail", r["user_id"], self.bot.user.id, "Jail time is up")
            await send_log(guild, embed=embed(f"<@{r['user_id']}> was released, {restored} role(s) given back.",
                                              title=f"Jail time up · case {num}"))
            touched.add(guild)
        for guild in touched:
            await self.close_if_empty(guild)

    @expiry_loop.before_loop
    async def _wait_ready(self):
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot):
    await bot.add_cog(Jail(bot))
