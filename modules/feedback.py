"""Feedback module (modmail-style).

!feedsend DMs every member an invitation. Whoever answers in DMs gets a private channel in the
feedback category. A staff member claims it; only the claimer (and people they authorize) can talk
there. Messages are relayed both ways as embeds and get a 📨 once delivered. Every file goes to a
media log, and closing posts a full transcript to the feedback log."""
import asyncio
import io
import json
from datetime import datetime, timezone
from typing import Dict, List, Optional, Set

import discord
from discord.ext import commands

from modules._db import db, get_setting, now, set_setting
from modules._util import COLOR, embed, staff_roles

DEFAULT_CATEGORY_ID = 1495542941710684270
DELIVERED = "📨"
CLAIM_ID = "decipher:feedback:claim"
PO = discord.PermissionOverwrite

db.executescript(
    """
    CREATE TABLE IF NOT EXISTS feedback_invites (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, invited_at INTEGER NOT NULL,
        PRIMARY KEY (guild_id, user_id));
    CREATE TABLE IF NOT EXISTS feedback_sessions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, channel_id INTEGER,
        header_id INTEGER, claimed_by INTEGER, authorized TEXT NOT NULL DEFAULT '[]',
        opened_at INTEGER NOT NULL, closed_at INTEGER, closed_by INTEGER, status TEXT NOT NULL DEFAULT 'open');
    CREATE TABLE IF NOT EXISTS feedback_log (
        session_id INTEGER NOT NULL, ts INTEGER NOT NULL, author_id INTEGER NOT NULL,
        author_name TEXT NOT NULL, side TEXT NOT NULL, content TEXT NOT NULL, files TEXT NOT NULL DEFAULT '');
    """
)
db.commit()


def is_staff(member: discord.Member) -> bool:
    p = member.guild_permissions
    return p.administrator or p.moderate_members


def invite_embed(guild: discord.Guild) -> discord.Embed:
    e = embed(
        f"**{guild.name}** would like to hear what you think about the server.\n\n"
        "If you want to share something, just **reply to this message here in DMs**. "
        "That opens a private conversation with the staff.\n\n"
        "This is completely voluntary. If you'd rather not, simply ignore this message.",
        title="feedback",
    )
    if guild.icon:
        e.set_thumbnail(url=guild.icon.url)
    e.set_footer(text=guild.name)
    return e


class ClaimView(discord.ui.View):
    """Persistent Claim button on the top message of every feedback channel."""

    def __init__(self, cog: "Feedback"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Claim", style=discord.ButtonStyle.secondary, custom_id=CLAIM_ID)
    async def claim(self, interaction: discord.Interaction, button: discord.ui.Button):
        session = self.cog.session_by_channel(interaction.channel_id)
        if session is None:
            return await interaction.response.send_message("This feedback is closed.", ephemeral=True)
        if not isinstance(interaction.user, discord.Member) or not is_staff(interaction.user):
            return await interaction.response.send_message("Only staff can claim feedback.", ephemeral=True)
        if session["claimed_by"]:
            return await interaction.response.send_message(
                f"Already claimed by <@{session['claimed_by']}>.", ephemeral=True)
        await interaction.response.defer()
        await self.cog.do_claim(session, interaction.user)


class Feedback(commands.Cog, name="Feedback"):
    """Private feedback conversations between members and staff, through DMs."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.open_channels: Set[int] = set()
        self.sending: Set[int] = set()   # guilds currently running !feedsend
        self.locks: Dict[int, asyncio.Lock] = {}

    async def cog_load(self):
        self.bot.add_view(ClaimView(self))
        for r in db.execute("SELECT channel_id FROM feedback_sessions WHERE status='open'"):
            if r["channel_id"]:
                self.open_channels.add(r["channel_id"])

    # ---------- lookups ----------
    def session_by_channel(self, channel_id: int):
        return db.execute("SELECT * FROM feedback_sessions WHERE channel_id=? AND status='open'",
                          (channel_id,)).fetchone()

    def session_by_user(self, user_id: int):
        return db.execute("SELECT * FROM feedback_sessions WHERE user_id=? AND status='open' ORDER BY id DESC",
                          (user_id,)).fetchone()

    def reload(self, session_id: int):
        return db.execute("SELECT * FROM feedback_sessions WHERE id=?", (session_id,)).fetchone()

    def can_write(self, session, member: discord.Member) -> bool:
        return member.id == session["claimed_by"] or member.id in json.loads(session["authorized"])

    # ---------- channels ----------
    def category(self, guild: discord.Guild) -> Optional[discord.CategoryChannel]:
        cat = guild.get_channel(get_setting(guild.id, "feedback_category_id", DEFAULT_CATEGORY_ID))
        return cat if isinstance(cat, discord.CategoryChannel) else None

    def private_overwrites(self, guild: discord.Guild) -> dict:
        cat = self.category(guild)
        ow = dict(cat.overwrites) if cat else {}
        ow[guild.default_role] = PO(view_channel=False)
        ow[guild.me] = PO(view_channel=True, send_messages=True, read_message_history=True, embed_links=True,
                          attach_files=True, manage_messages=True, add_reactions=True, manage_channels=True)
        for r in staff_roles(guild):
            ow.setdefault(r, PO(view_channel=True, send_messages=True, read_message_history=True))
        return ow

    async def log_channel(self, guild: discord.Guild, key: str, name: str) -> Optional[discord.TextChannel]:
        ch = guild.get_channel(get_setting(guild.id, key) or 0)
        if isinstance(ch, discord.TextChannel):
            return ch
        async with self.locks.setdefault(guild.id, asyncio.Lock()):
            ch = guild.get_channel(get_setting(guild.id, key) or 0)
            if isinstance(ch, discord.TextChannel):
                return ch
            ow = self.private_overwrites(guild)
            for target in list(ow):  # logs are read-only for staff
                if target != guild.me and target != guild.default_role:
                    ow[target] = PO(view_channel=True, send_messages=False, read_message_history=True)
            ch = await guild.create_text_channel(name, category=self.category(guild), overwrites=ow,
                                                 reason="Decipher: feedback logs")
            set_setting(guild.id, key, ch.id)
            return ch

    # ---------- sending the invitation ----------
    async def send_invite(self, guild: discord.Guild, user: discord.abc.User) -> bool:
        db.execute("INSERT OR REPLACE INTO feedback_invites (guild_id, user_id, invited_at) VALUES (?,?,?)",
                   (guild.id, user.id, now()))
        db.commit()
        try:
            await user.send(embed=invite_embed(guild))
            return True
        except (discord.Forbidden, discord.HTTPException):
            return False

    @commands.command(help="Asks every member for feedback in DMs (voluntary)")
    @commands.guild_only()
    @commands.has_permissions(administrator=True)
    async def feedsend(self, ctx: commands.Context):
        if ctx.guild.id in self.sending:
            return await ctx.send(embed=embed("A feedback send is already running."))
        # skip people who were asked in the last 7 days or already have a feedback open
        recent = {r["user_id"] for r in db.execute(
            "SELECT user_id FROM feedback_invites WHERE guild_id=? AND invited_at>?", (ctx.guild.id, now() - 7 * 86400))}
        recent |= {r["user_id"] for r in db.execute(
            "SELECT user_id FROM feedback_sessions WHERE guild_id=? AND status='open'", (ctx.guild.id,))}
        members = [m for m in ctx.guild.members if not m.bot and m.id not in recent]
        skipped = sum(1 for m in ctx.guild.members if not m.bot and m.id in recent)
        if not members:
            return await ctx.send(embed=embed(f"Everyone was already asked in the last 7 days ({skipped} people).",
                                              title="feedsend"))
        view = ConfirmView(ctx.author)
        extra = f"\n-# skipping {skipped} already asked in the last 7 days" if skipped else ""
        msg = await ctx.send(embed=embed(f"This DMs **{len(members)}** members asking for feedback. "
                                         f"It takes about {max(1, len(members) * 3 // 2 // 60)} min. Go?{extra}",
                                         title="feedsend"), view=view)
        await view.wait()
        if not view.ok:
            await self.status(ctx, msg, "Cancelled.")
            return
        ctx.done = True
        self.sending.add(ctx.guild.id)
        sent = failed = 0
        try:
            for i, m in enumerate(members, 1):
                if await self.send_invite(ctx.guild, m):
                    sent += 1
                else:
                    failed += 1
                if i % 20 == 0:
                    msg = await self.status(ctx, msg, f"Sending... {i}/{len(members)}")
                await asyncio.sleep(1.5)  # gentle pace so Discord doesn't flag it as spam
        finally:
            self.sending.discard(ctx.guild.id)
        await self.status(ctx, msg, f"Done. Sent to **{sent}**, couldn't DM **{failed}** (DMs closed)."
                                    + (f"\n-# skipped {skipped} already asked" if skipped else ""))

    async def status(self, ctx: commands.Context, msg: Optional[discord.Message], text: str):
        """Updates the progress message; if it was deleted, posts a new one instead of crashing."""
        e = embed(text, title="feedsend")
        if msg is not None:
            try:
                await msg.edit(embed=e, view=None)
                return msg
            except discord.HTTPException:
                pass
        try:
            return await ctx.send(embed=e)
        except discord.HTTPException:
            try:
                await ctx.author.send(embed=e)
            except discord.HTTPException:
                pass
            return None

    @commands.command(help="Sends the feedback invitation to one user, to test it", usage="<user>")
    @commands.guild_only()
    @commands.has_permissions(moderate_members=True)
    async def feedtest(self, ctx: commands.Context, user: discord.Member):
        ok = await self.send_invite(ctx.guild, user)
        ctx.done = ok
        await ctx.send(embed=embed(f"Invitation sent to **{user}**." if ok else
                                   f"Couldn't DM **{user}**, their DMs are closed."))

    @commands.command(help="Opens a feedback conversation with a user right away", usage="<user>")
    @commands.guild_only()
    @commands.has_permissions(moderate_members=True)
    async def forcefeedback(self, ctx: commands.Context, user: discord.Member):
        if user.bot:
            return await ctx.send(embed=embed("Bots don't give feedback."))
        if self.session_by_user(user.id):
            return await ctx.send(embed=embed(f"**{user}** already has an open feedback."))
        session = await self.open_session(ctx.guild, user, opened_by=ctx.author)
        if session is None:
            return await ctx.send(embed=embed("Couldn't create the feedback channel."))
        await self.do_claim(session, ctx.author)
        try:
            await user.send(embed=embed(f"**{ctx.author.display_name}** from **{ctx.guild.name}** opened a "
                                        "feedback conversation with you. Just write here. "
                                        "Type `!feedclose` to end it.", title="feedback"))
        except discord.HTTPException:
            pass
        ctx.done = True
        await ctx.send(embed=embed(f"Opened <#{session['channel_id']}> with **{user}**."))

    # ---------- sessions ----------
    async def open_session(self, guild: discord.Guild, user: discord.abc.User, opened_by=None):
        member = guild.get_member(user.id)
        name = f"feedback-{user.name}"[:90]
        try:
            channel = await guild.create_text_channel(name, category=self.category(guild),
                                                      overwrites=self.private_overwrites(guild),
                                                      topic=f"Feedback from {user} ({user.id})",
                                                      reason="Decipher: feedback opened")
        except discord.HTTPException:
            return None
        cur = db.execute("INSERT INTO feedback_sessions (guild_id, user_id, channel_id, opened_at) VALUES (?,?,?,?)",
                         (guild.id, user.id, channel.id, now()))
        db.execute("DELETE FROM feedback_invites WHERE guild_id=? AND user_id=?", (guild.id, user.id))
        db.commit()
        session_id = cur.lastrowid
        self.open_channels.add(channel.id)

        head = embed(title=f"feedback · {user}")
        head.set_thumbnail(url=user.display_avatar.url)
        head.add_field(name="From", value=f"{user.mention} ({user.id})", inline=False)
        head.add_field(name="Account created", value=f"<t:{int(user.created_at.timestamp())}:R>")
        if member and member.joined_at:
            head.add_field(name="Joined", value=f"<t:{int(member.joined_at.timestamp())}:R>")
        head.add_field(name="Status", value="unclaimed", inline=False)
        if opened_by:
            head.set_footer(text=f"Opened by {opened_by}")
        msg = await channel.send(embed=head, view=ClaimView(self))
        db.execute("UPDATE feedback_sessions SET header_id=? WHERE id=?", (msg.id, session_id))
        db.commit()
        self.log_line(session_id, opened_by or user, "system", "feedback opened")
        return self.reload(session_id)

    async def do_claim(self, session, staff: discord.Member):
        db.execute("UPDATE feedback_sessions SET claimed_by=? WHERE id=?", (staff.id, session["id"]))
        db.commit()
        guild = self.bot.get_guild(session["guild_id"])
        channel = guild.get_channel(session["channel_id"]) if guild else None
        if channel is None:
            return
        try:
            header = await channel.fetch_message(session["header_id"])
            e = header.embeds[0]
            for i, f in enumerate(e.fields):
                if f.name == "Status":
                    e.set_field_at(i, name="Status", value=f"claimed by {staff.mention}", inline=False)
            await header.edit(embed=e, view=None)
        except (discord.HTTPException, IndexError):
            pass
        await channel.send(embed=embed(f"Claimed by {staff.mention}. Only they, and people they `!feedauth`, "
                                       "can write here."))
        self.log_line(session["id"], staff, "system", "claimed")
        user = self.bot.get_user(session["user_id"])
        if user:
            try:
                await user.send(embed=embed(f"**{staff.display_name}** is now handling your feedback.",
                                            title="feedback"))
            except discord.HTTPException:
                pass

    def log_line(self, session_id: int, author, side: str, content: str, files: List[str] = ()):
        db.execute("INSERT INTO feedback_log (session_id, ts, author_id, author_name, side, content, files) "
                   "VALUES (?,?,?,?,?,?,?)",
                   (session_id, now(), author.id, str(author), side, content, ", ".join(files)))
        db.commit()

    async def read_files(self, message: discord.Message, limit: int):
        """Downloads attachments. Returns (list of (name, bytes), list of links that were too big)."""
        files, too_big = [], []
        for a in message.attachments:
            if a.size > limit:
                too_big.append(f"{a.filename}: {a.url}")
                continue
            try:
                files.append((a.filename, await a.read()))
            except discord.HTTPException:
                too_big.append(f"{a.filename}: {a.url}")
        return files, too_big

    @staticmethod
    def as_files(files):
        return [discord.File(io.BytesIO(data), filename=name) for name, data in files]

    async def log_media(self, guild: discord.Guild, session, author, files):
        if not files:
            return
        ch = await self.log_channel(guild, "feedback_media_channel_id", "feedback-media")
        if ch is None:
            return
        for i in range(0, len(files), 10):
            try:
                await ch.send(content=f"-# feedback #{session['id']} · {author} ({author.id})",
                              files=self.as_files(files[i:i + 10]))
            except discord.HTTPException:
                pass

    # ---------- relaying ----------
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot:
            return
        prefix = await self.bot.get_prefix(message)
        prefixes = prefix if isinstance(prefix, list) else [prefix]
        if any(message.content.startswith(p) for p in prefixes):
            return  # commands are handled by the command system
        if message.guild is None:
            await self.from_user(message)
        elif message.channel.id in self.open_channels:
            await self.from_staff(message)

    async def from_user(self, message: discord.Message):
        user = message.author
        session = self.session_by_user(user.id)
        if session is None:
            invite = db.execute("SELECT guild_id FROM feedback_invites WHERE user_id=? ORDER BY invited_at DESC",
                                (user.id,)).fetchone()
            guild = self.bot.get_guild(invite["guild_id"]) if invite else None
            if guild is None:
                return  # nobody asked them, so DMs aren't feedback
            session = await self.open_session(guild, user)
            if session is None:
                return
            await user.send(embed=embed("Your feedback is open. Everything you write here goes to the staff.\n"
                                        "Type `!feedclose` whenever you want to end it.", title="feedback"))
        guild = self.bot.get_guild(session["guild_id"])
        channel = guild.get_channel(session["channel_id"]) if guild else None
        if channel is None:
            return
        files, too_big = await self.read_files(message, guild.filesize_limit)
        e = discord.Embed(description=message.content or None, color=COLOR, timestamp=message.created_at)
        e.set_author(name=f"{user.display_name} · member", icon_url=user.display_avatar.url)
        if too_big:
            e.add_field(name="Too big to forward", value="\n".join(too_big)[:1024], inline=False)
        try:
            await channel.send(embed=e, files=self.as_files(files))
            await message.add_reaction(DELIVERED)
        except discord.HTTPException:
            return
        self.log_line(session["id"], user, "member", message.content, [n for n, _ in files] + too_big)
        await self.log_media(guild, session, user, files)

    async def from_staff(self, message: discord.Message):
        session = self.session_by_channel(message.channel.id)
        if session is None:
            return
        author = message.author
        if not self.can_write(session, author):
            try:
                await message.delete()
            except discord.HTTPException:
                pass
            text = ("Claim this feedback first." if not session["claimed_by"] else
                    f"Only <@{session['claimed_by']}> and people they authorize can write here.")
            await message.channel.send(embed=embed(f"{author.mention} {text}"), delete_after=6)
            return
        user = self.bot.get_user(session["user_id"])
        if user is None:
            return await message.channel.send(embed=embed("I can't find this member anymore."))
        files, too_big = await self.read_files(message, 10 * 1024 * 1024)  # DM upload limit
        e = discord.Embed(description=message.content or None, color=COLOR, timestamp=message.created_at)
        e.set_author(name=f"{author.display_name} · staff", icon_url=author.display_avatar.url)
        if too_big:
            e.add_field(name="Too big to forward", value="\n".join(too_big)[:1024], inline=False)
        try:
            await user.send(embed=e, files=self.as_files(files))
            await message.add_reaction(DELIVERED)
        except discord.HTTPException:
            await message.channel.send(embed=embed("Couldn't deliver that, their DMs are closed."), delete_after=10)
            return
        self.log_line(session["id"], author, "staff", message.content, [n for n, _ in files] + too_big)
        await self.log_media(message.guild, session, author, files)

    # ---------- staff tools ----------
    @commands.command(aliases=["claim"], help="Claims the feedback in this channel")
    @commands.guild_only()
    @commands.has_permissions(moderate_members=True)
    async def feedclaim(self, ctx: commands.Context):
        session = self.session_by_channel(ctx.channel.id)
        if session is None:
            return await ctx.send(embed=embed("This isn't an open feedback channel."))
        if session["claimed_by"]:
            return await ctx.send(embed=embed(f"Already claimed by <@{session['claimed_by']}>."))
        ctx.done = True
        await self.do_claim(session, ctx.author)

    @commands.command(help="Lets another staff member write in your claimed feedback", usage="<member>")
    @commands.guild_only()
    @commands.has_permissions(moderate_members=True)
    async def feedauth(self, ctx: commands.Context, member: discord.Member):
        session = self.session_by_channel(ctx.channel.id)
        if session is None:
            return await ctx.send(embed=embed("This isn't an open feedback channel."))
        if ctx.author.id != session["claimed_by"] and not ctx.author.guild_permissions.administrator:
            return await ctx.send(embed=embed("Only the person who claimed this can authorize others."))
        allowed = set(json.loads(session["authorized"])) | {member.id}
        db.execute("UPDATE feedback_sessions SET authorized=? WHERE id=?", (json.dumps(list(allowed)), session["id"]))
        db.commit()
        ctx.done = True
        await ctx.send(embed=embed(f"{member.mention} can write here now."))

    @commands.command(help="Takes back someone's permission to write in this feedback", usage="<member>")
    @commands.guild_only()
    @commands.has_permissions(moderate_members=True)
    async def feedunauth(self, ctx: commands.Context, member: discord.Member):
        session = self.session_by_channel(ctx.channel.id)
        if session is None:
            return await ctx.send(embed=embed("This isn't an open feedback channel."))
        if ctx.author.id != session["claimed_by"] and not ctx.author.guild_permissions.administrator:
            return await ctx.send(embed=embed("Only the person who claimed this can change that."))
        allowed = set(json.loads(session["authorized"])) - {member.id}
        db.execute("UPDATE feedback_sessions SET authorized=? WHERE id=?", (json.dumps(list(allowed)), session["id"]))
        db.commit()
        ctx.done = True
        await ctx.send(embed=embed(f"{member.mention} can't write here anymore."))

    # ---------- closing ----------
    @commands.command(help="Closes a feedback (works in DMs for the member, or in the channel for staff)")
    async def feedclose(self, ctx: commands.Context):
        if ctx.guild is None:
            session = self.session_by_user(ctx.author.id)
            if session is None:
                return await ctx.send(embed=embed("You don't have an open feedback."))
        else:
            session = self.session_by_channel(ctx.channel.id)
            if session is None:
                return await ctx.send(embed=embed("This isn't an open feedback channel."))
            if not (is_staff(ctx.author) or self.can_write(session, ctx.author)):
                return await ctx.send(embed=embed("Only staff can close this."))
        ctx.done = True
        await self.close(session, ctx.author)

    async def close(self, session, closer: discord.abc.User):
        db.execute("UPDATE feedback_sessions SET status='closed', closed_at=?, closed_by=? WHERE id=?",
                   (now(), closer.id, session["id"]))
        db.commit()
        self.open_channels.discard(session["channel_id"])
        self.log_line(session["id"], closer, "system", "closed")
        guild = self.bot.get_guild(session["guild_id"])
        user = self.bot.get_user(session["user_id"])
        if user:
            try:
                closer_name = getattr(closer, "display_name", str(closer))
                await user.send(embed=embed(f"Your feedback was closed by **{closer_name}**. "
                                            "Thanks for taking the time.", title="feedback"))
            except discord.HTTPException:
                pass
        if guild is None:
            return
        await self.post_transcript(guild, session, closer)
        channel = guild.get_channel(session["channel_id"])
        if channel:
            await channel.send(embed=embed("Closed. This channel disappears in 5 seconds."))
            await asyncio.sleep(5)
            try:
                await channel.delete(reason="Decipher: feedback closed")
            except discord.HTTPException:
                pass

    async def post_transcript(self, guild: discord.Guild, session, closer):
        rows = db.execute("SELECT * FROM feedback_log WHERE session_id=? ORDER BY rowid", (session["id"],)).fetchall()
        user = self.bot.get_user(session["user_id"])
        lines = [
            f"Feedback #{session['id']} · {guild.name}",
            f"Member: {user or session['user_id']} ({session['user_id']})",
            f"Closed {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC by {closer}",
            "-" * 60,
        ]
        for r in rows:
            ts = datetime.fromtimestamp(r["ts"], timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            lines.append(f"[{ts}] [{r['side']}] {r['author_name']}: {r['content']}")
            if r["files"]:
                lines.append(f"    files: {r['files']}")
        summary = embed(title=f"feedback #{session['id']}")
        summary.add_field(name="Member", value=f"<@{session['user_id']}>")
        summary.add_field(name="Claimed by", value=f"<@{session['claimed_by']}>" if session["claimed_by"] else "nobody")
        summary.add_field(name="Closed by", value=closer.mention)
        summary.add_field(name="Opened", value=f"<t:{session['opened_at']}:f>")
        summary.add_field(name="Messages", value=str(sum(1 for r in rows if r["side"] in ("member", "staff"))))
        ch = await self.log_channel(guild, "feedback_log_channel_id", "feedback-logs")
        if ch:
            data = "\n".join(lines).encode("utf-8")
            await ch.send(embed=summary, file=discord.File(io.BytesIO(data), filename=f"feedback-{session['id']}.txt"))


class ConfirmView(discord.ui.View):
    def __init__(self, author: discord.abc.User):
        super().__init__(timeout=60)
        self.author = author
        self.ok = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.author.id

    @discord.ui.button(label="Send", style=discord.ButtonStyle.secondary)
    async def yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.ok = True
        await interaction.response.defer()
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def no(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        self.stop()


async def setup(bot: commands.Bot):
    await bot.add_cog(Feedback(bot))
