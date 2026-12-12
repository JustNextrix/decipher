"""Tickets module.

A panel with an "Open ticket" button sits in the ticket channel. Pressing it asks what it's about,
then the conversation runs through DMs with the bot, while staff get a private channel in the
ticket category. Staff claim it (normally or anonymously); only the claimer and people they
authorize can answer. Messages are relayed as embeds and get a 📨 once delivered. Files go to the
media log, and closing posts a transcript to the ticket log. Channels are picked in the dashboard."""
import asyncio
import io
import json
from datetime import datetime, timezone
from typing import Dict, List, Optional, Set

import discord
from discord.ext import commands

from modules._db import db, get_setting, now, save_transcript, set_setting
from modules._util import COLOR, embed, staff_roles

DELIVERED = "📨"
OPEN_ID, CLAIM_ID, ACLAIM_ID = "azi:ticket:open", "azi:ticket:claim", "azi:ticket:aclaim"
PO = discord.PermissionOverwrite
# setting keys (shared with the old feedback module, so existing channels carry over)
K_CATEGORY, K_LOG, K_MEDIA = "feedback_category_id", "feedback_log_channel_id", "feedback_media_channel_id"
K_PANEL_CH, K_PANEL_MSG = "ticket_panel_channel_id", "ticket_panel_message_id"

db.executescript(
    """
    CREATE TABLE IF NOT EXISTS tickets (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, channel_id INTEGER, header_id INTEGER,
        claimed_by INTEGER, anonymous INTEGER NOT NULL DEFAULT 0, authorized TEXT NOT NULL DEFAULT '[]',
        topic TEXT NOT NULL DEFAULT '', opened_at INTEGER NOT NULL, closed_at INTEGER, closed_by INTEGER,
        status TEXT NOT NULL DEFAULT 'open');
    CREATE TABLE IF NOT EXISTS ticket_log (
        ticket_id INTEGER NOT NULL, ts INTEGER NOT NULL, author_id INTEGER NOT NULL,
        author_name TEXT NOT NULL, side TEXT NOT NULL, content TEXT NOT NULL, files TEXT NOT NULL DEFAULT '');
    """
)
db.commit()


def is_staff(member) -> bool:
    if not isinstance(member, discord.Member):
        return False
    p = member.guild_permissions
    return p.administrator or p.moderate_members


def panel_embed(guild: discord.Guild) -> discord.Embed:
    e = embed("Need help, want to report something or talk to the staff?\n\n"
              "Press **Open ticket**. The conversation happens privately in your DMs with the bot, "
              "so make sure your DMs are open for this server.", title="tickets")
    if guild.icon:
        e.set_thumbnail(url=guild.icon.url)
    return e


# ---------------------------------------------------------------- views

class PanelView(discord.ui.View):
    def __init__(self, cog: "Tickets"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Open ticket", style=discord.ButtonStyle.secondary, custom_id=OPEN_ID)
    async def open(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = interaction.guild
        if guild is None:
            return
        if self.cog.category(guild) is None:
            return await interaction.response.send_message(
                "Tickets aren't set up yet. Ask an admin to pick the ticket category in the dashboard.", ephemeral=True)
        existing = self.cog.ticket_by_user(interaction.user.id)
        if existing:
            return await interaction.response.send_message(
                "You already have an open ticket. Keep talking in your DMs with the bot, or type `!close` there.",
                ephemeral=True)
        await interaction.response.send_modal(TopicModal(self.cog))


class TopicModal(discord.ui.Modal, title="Open a ticket"):
    topic = discord.ui.TextInput(label="What's it about?", style=discord.TextStyle.paragraph, max_length=1000,
                                 placeholder="Describe your problem or question")

    def __init__(self, cog: "Tickets"):
        super().__init__()
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        user, guild = interaction.user, interaction.guild
        try:
            dm = await user.send(embed=embed(
                f"Your ticket in **{guild.name}** is open. Everything you write here goes to the staff, "
                f"files too.\n\n**Topic:** {self.topic.value}\n\nType `!close` whenever you want to end it.",
                title="ticket"))
        except discord.HTTPException:
            return await interaction.followup.send(
                "I can't DM you. Turn on **Direct Messages** for this server (server name → Privacy Settings) "
                "and press the button again.", ephemeral=True)
        ticket = await self.cog.open_ticket(guild, user, self.topic.value)
        if ticket is None:
            try:
                await dm.edit(embed=embed("Something went wrong opening your ticket. Please try again later.",
                                          title="ticket"))
            except discord.HTTPException:
                pass
            return await interaction.followup.send("Couldn't open the ticket, tell an admin.", ephemeral=True)
        await interaction.followup.send("Ticket opened. Continue in your DMs with the bot.", ephemeral=True)


class ClaimView(discord.ui.View):
    """Persistent claim buttons on the top message of every ticket channel."""

    def __init__(self, cog: "Tickets"):
        super().__init__(timeout=None)
        self.cog = cog

    async def _claim(self, interaction: discord.Interaction, anonymous: bool):
        ticket = self.cog.ticket_by_channel(interaction.channel_id)
        if ticket is None:
            return await interaction.response.send_message("This ticket is closed.", ephemeral=True)
        if not is_staff(interaction.user):
            return await interaction.response.send_message("Only staff can claim tickets.", ephemeral=True)
        if ticket["claimed_by"]:
            return await interaction.response.send_message(f"Already claimed by <@{ticket['claimed_by']}>.",
                                                           ephemeral=True)
        await interaction.response.defer()
        await self.cog.do_claim(ticket, interaction.user, anonymous)

    @discord.ui.button(label="Claim", style=discord.ButtonStyle.secondary, custom_id=CLAIM_ID)
    async def claim(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._claim(interaction, False)

    @discord.ui.button(label="Claim anonymously", style=discord.ButtonStyle.secondary, custom_id=ACLAIM_ID)
    async def aclaim(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._claim(interaction, True)


# ---------------------------------------------------------------- cog

class Tickets(commands.Cog, name="Tickets"):
    """Private tickets between members and staff, through DMs (with anonymous claiming)."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.open_channels: Set[int] = set()
        self.locks: Dict[int, asyncio.Lock] = {}

    async def cog_load(self):
        self.bot.add_view(PanelView(self))
        self.bot.add_view(ClaimView(self))
        for r in db.execute("SELECT channel_id FROM tickets WHERE status='open'"):
            if r["channel_id"]:
                self.open_channels.add(r["channel_id"])

    # ---------- lookups ----------
    def ticket_by_channel(self, channel_id: int):
        return db.execute("SELECT * FROM tickets WHERE channel_id=? AND status='open'", (channel_id,)).fetchone()

    def ticket_by_user(self, user_id: int):
        return db.execute("SELECT * FROM tickets WHERE user_id=? AND status='open' ORDER BY id DESC",
                          (user_id,)).fetchone()

    def reload(self, ticket_id: int):
        return db.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()

    def can_write(self, ticket, member) -> bool:
        return member.id == ticket["claimed_by"] or member.id in json.loads(ticket["authorized"])

    def category(self, guild: discord.Guild) -> Optional[discord.CategoryChannel]:
        cat = guild.get_channel(get_setting(guild.id, K_CATEGORY) or 0)
        return cat if isinstance(cat, discord.CategoryChannel) else None

    def text_setting(self, guild: discord.Guild, key: str) -> Optional[discord.TextChannel]:
        ch = guild.get_channel(get_setting(guild.id, key) or 0)
        return ch if isinstance(ch, discord.TextChannel) else None

    # ---------- panel ----------
    async def post_panel(self, guild: discord.Guild) -> str:
        """Posts (or refreshes) the Open ticket panel in the panel channel. Returns a status line."""
        channel = self.text_setting(guild, K_PANEL_CH)
        if channel is None:
            return "Pick the panel channel first."
        old_id = get_setting(guild.id, K_PANEL_MSG)
        if old_id:
            try:
                old = await channel.fetch_message(old_id)
                await old.edit(embed=panel_embed(guild), view=PanelView(self))
                return f"Panel refreshed in #{channel.name}."
            except discord.HTTPException:
                pass
        try:
            msg = await channel.send(embed=panel_embed(guild), view=PanelView(self))
        except discord.HTTPException:
            return f"I can't post in #{channel.name}. Check my permissions there."
        set_setting(guild.id, K_PANEL_MSG, msg.id)
        return f"Panel posted in #{channel.name}."

    @commands.command(help="Posts or refreshes the Open ticket panel in the panel channel")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def ticketpanel(self, ctx: commands.Context):
        ctx.done = True
        await ctx.send(embed=embed(await self.post_panel(ctx.guild)))

    # ---------- opening ----------
    async def open_ticket(self, guild: discord.Guild, user: discord.abc.User, topic: str, opened_by=None):
        category = self.category(guild)
        if category is None:
            return None
        member = guild.get_member(user.id)
        ow = dict(category.overwrites)
        ow[guild.default_role] = PO(view_channel=False)
        ow[guild.me] = PO(view_channel=True, send_messages=True, read_message_history=True, embed_links=True,
                          attach_files=True, manage_messages=True, add_reactions=True, manage_channels=True)
        for r in staff_roles(guild):
            ow.setdefault(r, PO(view_channel=True, send_messages=True, read_message_history=True))
        cur = db.execute("INSERT INTO tickets (guild_id, user_id, topic, opened_at) VALUES (?,?,?,?)",
                         (guild.id, user.id, topic, now()))
        db.commit()
        tid = cur.lastrowid
        try:
            channel = await guild.create_text_channel(f"ticket-{tid}-{user.name}"[:90], category=category,
                                                      overwrites=ow, topic=f"Ticket #{tid} from {user} ({user.id})",
                                                      reason="Azi: ticket opened")
        except discord.HTTPException:
            db.execute("DELETE FROM tickets WHERE id=?", (tid,))
            db.commit()
            return None
        self.open_channels.add(channel.id)
        head = embed(title=f"ticket #{tid} · {user}")
        head.set_thumbnail(url=user.display_avatar.url)
        head.add_field(name="From", value=f"{user.mention} ({user.id})", inline=False)
        head.add_field(name="Topic", value=topic[:1024] or "-", inline=False)
        head.add_field(name="Account created", value=f"<t:{int(user.created_at.timestamp())}:R>")
        if member and member.joined_at:
            head.add_field(name="Joined", value=f"<t:{int(member.joined_at.timestamp())}:R>")
        head.add_field(name="Status", value="unclaimed", inline=False)
        if opened_by:
            head.set_footer(text=f"Opened by {opened_by}")
        msg = await channel.send(embed=head, view=ClaimView(self))
        db.execute("UPDATE tickets SET channel_id=?, header_id=? WHERE id=?", (channel.id, msg.id, tid))
        db.commit()
        self.log_line(tid, opened_by or user, "system", f"ticket opened · topic: {topic}")
        return self.reload(tid)

    @commands.command(help="Opens a ticket with a member right away", usage="<member> [topic]")
    @commands.guild_only()
    @commands.has_permissions(moderate_members=True)
    async def forceticket(self, ctx: commands.Context, user: discord.Member, *, topic: str = "Opened by staff"):
        if user.bot:
            return await ctx.send(embed=embed("Bots don't get tickets."))
        if self.ticket_by_user(user.id):
            return await ctx.send(embed=embed(f"**{user}** already has an open ticket."))
        ticket = await self.open_ticket(ctx.guild, user, topic, opened_by=ctx.author)
        if ticket is None:
            return await ctx.send(embed=embed("Couldn't open it. Is the ticket category set in the dashboard?"))
        try:
            await user.send(embed=embed(f"The staff of **{ctx.guild.name}** opened a ticket with you.\n\n"
                                        f"**Topic:** {topic}\n\nJust write here. Type `!close` to end it.",
                                        title="ticket"))
        except discord.HTTPException:
            await ctx.send(embed=embed(f"Heads-up: I can't DM **{user}**, their DMs are closed."))
        ctx.done = True
        await ctx.send(embed=embed(f"Opened <#{ticket['channel_id']}> with **{user}**. Claim it to start talking."))

    # ---------- claiming ----------
    async def do_claim(self, ticket, staff: discord.Member, anonymous: bool):
        db.execute("UPDATE tickets SET claimed_by=?, anonymous=? WHERE id=?",
                   (staff.id, int(anonymous), ticket["id"]))
        db.commit()
        guild = self.bot.get_guild(ticket["guild_id"])
        channel = guild.get_channel(ticket["channel_id"]) if guild else None
        if channel is None:
            return
        how = "anonymously " if anonymous else ""
        try:
            header = await channel.fetch_message(ticket["header_id"])
            e = header.embeds[0]
            for i, f in enumerate(e.fields):
                if f.name == "Status":
                    e.set_field_at(i, name="Status", value=f"claimed {how}by {staff.mention}", inline=False)
            await header.edit(embed=e, view=None)
        except (discord.HTTPException, IndexError):
            pass
        note = " The member only sees \"Staff\"." if anonymous else ""
        await channel.send(embed=embed(f"Claimed {how}by {staff.mention}. Only they, and people they "
                                       f"`!ticketauth`, can write here.{note}"))
        self.log_line(ticket["id"], staff, "system", f"claimed {how}".strip())
        user = self.bot.get_user(ticket["user_id"])
        if user:
            who = "A staff member" if anonymous else f"**{staff.display_name}**"
            try:
                await user.send(embed=embed(f"{who} is now handling your ticket.", title="ticket"))
            except discord.HTTPException:
                pass

    async def claim_cmd(self, ctx: commands.Context, anonymous: bool):
        ticket = self.ticket_by_channel(ctx.channel.id)
        if ticket is None:
            return await ctx.send(embed=embed("This isn't an open ticket channel."))
        if ticket["claimed_by"]:
            return await ctx.send(embed=embed(f"Already claimed by <@{ticket['claimed_by']}>."))
        ctx.done = True
        try:
            await ctx.message.delete()
        except discord.HTTPException:
            pass
        await self.do_claim(ticket, ctx.author, anonymous)

    @commands.command(aliases=["ticketclaim"], help="Claims the ticket in this channel")
    @commands.guild_only()
    @commands.has_permissions(moderate_members=True)
    async def claim(self, ctx: commands.Context):
        await self.claim_cmd(ctx, False)

    @commands.command(aliases=["anonclaim"], help="Claims the ticket anonymously (the member sees \"Staff\")")
    @commands.guild_only()
    @commands.has_permissions(moderate_members=True)
    async def aclaim(self, ctx: commands.Context):
        await self.claim_cmd(ctx, True)

    @commands.command(help="Lets another staff member write in your claimed ticket", usage="<member>")
    @commands.guild_only()
    @commands.has_permissions(moderate_members=True)
    async def ticketauth(self, ctx: commands.Context, member: discord.Member):
        await self.set_auth(ctx, member, True)

    @commands.command(help="Takes back someone's permission to write in this ticket", usage="<member>")
    @commands.guild_only()
    @commands.has_permissions(moderate_members=True)
    async def ticketunauth(self, ctx: commands.Context, member: discord.Member):
        await self.set_auth(ctx, member, False)

    async def set_auth(self, ctx, member: discord.Member, allow: bool):
        ticket = self.ticket_by_channel(ctx.channel.id)
        if ticket is None:
            return await ctx.send(embed=embed("This isn't an open ticket channel."))
        if ctx.author.id != ticket["claimed_by"] and not ctx.author.guild_permissions.administrator:
            return await ctx.send(embed=embed("Only the person who claimed this can change who writes here."))
        allowed = set(json.loads(ticket["authorized"]))
        allowed = allowed | {member.id} if allow else allowed - {member.id}
        db.execute("UPDATE tickets SET authorized=? WHERE id=?", (json.dumps(list(allowed)), ticket["id"]))
        db.commit()
        ctx.done = True
        await ctx.send(embed=embed(f"{member.mention} {'can' if allow else 'can no longer'} write here."))

    # ---------- relaying ----------
    def log_line(self, ticket_id: int, author, side: str, content: str, files: List[str] = ()):
        db.execute("INSERT INTO ticket_log (ticket_id, ts, author_id, author_name, side, content, files) "
                   "VALUES (?,?,?,?,?,?,?)", (ticket_id, now(), author.id, str(author), side, content, ", ".join(files)))
        db.commit()

    async def read_files(self, message: discord.Message, limit: int):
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

    async def log_media(self, guild: discord.Guild, ticket, author, files):
        ch = self.text_setting(guild, K_MEDIA)
        if not files or ch is None:
            return
        for i in range(0, len(files), 10):
            try:
                await ch.send(content=f"-# ticket #{ticket['id']} · {author} ({author.id})",
                              files=self.as_files(files[i:i + 10]))
            except discord.HTTPException:
                pass

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot:
            return
        prefix = await self.bot.get_prefix(message)
        prefixes = prefix if isinstance(prefix, list) else [prefix]
        if any(message.content.startswith(p) for p in prefixes):
            return
        if message.guild is None:
            await self.from_user(message)
        elif message.channel.id in self.open_channels:
            await self.from_staff(message)

    async def from_user(self, message: discord.Message):
        user = message.author
        ticket = self.ticket_by_user(user.id)
        if ticket is None:
            return
        guild = self.bot.get_guild(ticket["guild_id"])
        channel = guild.get_channel(ticket["channel_id"]) if guild else None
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
        self.log_line(ticket["id"], user, "member", message.content, [n for n, _ in files] + too_big)
        await self.log_media(guild, ticket, user, files)

    async def from_staff(self, message: discord.Message):
        ticket = self.ticket_by_channel(message.channel.id)
        if ticket is None:
            return
        author = message.author
        if not self.can_write(ticket, author):
            try:
                await message.delete()
            except discord.HTTPException:
                pass
            text = ("Claim this ticket first." if not ticket["claimed_by"] else
                    f"Only <@{ticket['claimed_by']}> and people they authorize can write here.")
            await message.channel.send(embed=embed(f"{author.mention} {text}"), delete_after=6)
            return
        user = self.bot.get_user(ticket["user_id"])
        if user is None:
            return await message.channel.send(embed=embed("I can't find this member anymore."))
        files, too_big = await self.read_files(message, 10 * 1024 * 1024)
        e = discord.Embed(description=message.content or None, color=COLOR, timestamp=message.created_at)
        if ticket["anonymous"]:
            icon = message.guild.icon.url if message.guild.icon else self.bot.user.display_avatar.url
            e.set_author(name="Staff", icon_url=icon)
        else:
            e.set_author(name=f"{author.display_name} · staff", icon_url=author.display_avatar.url)
        if too_big:
            e.add_field(name="Too big to forward", value="\n".join(too_big)[:1024], inline=False)
        try:
            await user.send(embed=e, files=self.as_files(files))
            await message.add_reaction(DELIVERED)
        except discord.HTTPException:
            await message.channel.send(embed=embed("Couldn't deliver that, their DMs are closed."), delete_after=10)
            return
        side = "staff (anonymous)" if ticket["anonymous"] else "staff"
        self.log_line(ticket["id"], author, side, message.content, [n for n, _ in files] + too_big)
        await self.log_media(message.guild, ticket, author, files)

    # ---------- closing ----------
    @commands.command(aliases=["ticketclose"], help="Closes a ticket (members: in DMs, staff: in the ticket channel)",
                      usage="[reason]")
    async def close(self, ctx: commands.Context, *, reason: str = None):
        if ctx.guild is None:
            ticket = self.ticket_by_user(ctx.author.id)
            if ticket is None:
                return await ctx.send(embed=embed("You don't have an open ticket."))
        else:
            ticket = self.ticket_by_channel(ctx.channel.id)
            if ticket is None:
                return await ctx.send(embed=embed("This isn't an open ticket channel."))
            if not (is_staff(ctx.author) or self.can_write(ticket, ctx.author)):
                return await ctx.send(embed=embed("Only staff can close this."))
        ctx.done = True
        await self.close_ticket(ticket, ctx.author, reason)

    async def close_ticket(self, ticket, closer, reason: Optional[str]):
        db.execute("UPDATE tickets SET status='closed', closed_at=?, closed_by=? WHERE id=?",
                   (now(), closer.id, ticket["id"]))
        db.commit()
        self.open_channels.discard(ticket["channel_id"])
        self.log_line(ticket["id"], closer, "system", "closed" + (f" · reason: {reason}" if reason else ""))
        guild = self.bot.get_guild(ticket["guild_id"])
        user = self.bot.get_user(ticket["user_id"])
        if user:
            if closer.id == user.id:
                by = "you"
            elif ticket["anonymous"] and closer.id == ticket["claimed_by"]:
                by = "the staff"
            else:
                by = f"**{getattr(closer, 'display_name', str(closer))}**"
            try:
                await user.send(embed=embed(f"Your ticket was closed by {by}."
                                            + (f"\n**Reason:** {reason}" if reason else "")
                                            + "\n\nThanks for reaching out.", title="ticket"))
            except discord.HTTPException:
                pass
        if guild is None:
            return
        await self.post_transcript(guild, ticket, closer, reason)
        channel = guild.get_channel(ticket["channel_id"])
        if channel:
            await channel.send(embed=embed("Closed. This channel disappears in 5 seconds."))
            await asyncio.sleep(5)
            try:
                await channel.delete(reason="Azi: ticket closed")
            except discord.HTTPException:
                pass

    async def post_transcript(self, guild: discord.Guild, ticket, closer, reason: Optional[str]):
        ticket = self.reload(ticket["id"])
        rows = db.execute("SELECT * FROM ticket_log WHERE ticket_id=? ORDER BY rowid", (ticket["id"],)).fetchall()
        user = self.bot.get_user(ticket["user_id"])
        lines = [
            f"Ticket #{ticket['id']} · {guild.name}",
            f"Member: {user or ticket['user_id']} ({ticket['user_id']})",
            f"Topic: {ticket['topic']}",
            f"Closed {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC by {closer}" + (f" · reason: {reason}" if reason else ""),
            "-" * 60,
        ]
        for r in rows:
            ts = datetime.fromtimestamp(r["ts"], timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            lines.append(f"[{ts}] [{r['side']}] {r['author_name']}: {r['content']}")
            if r["files"]:
                lines.append(f"    files: {r['files']}")
        text = "\n".join(lines)
        summary = embed(title=f"ticket #{ticket['id']}")
        summary.add_field(name="Member", value=f"<@{ticket['user_id']}>")
        claimed = f"<@{ticket['claimed_by']}>" + (" (anonymous)" if ticket["anonymous"] else "") if ticket["claimed_by"] else "nobody"
        summary.add_field(name="Claimed by", value=claimed)
        summary.add_field(name="Closed by", value=closer.mention)
        summary.add_field(name="Topic", value=ticket["topic"][:1024] or "-", inline=False)
        summary.add_field(name="Messages", value=str(sum(1 for r in rows if r["side"] != "system")))
        posted = None
        ch = self.text_setting(guild, K_LOG)
        if ch:
            try:
                posted = await ch.send(embed=summary, file=discord.File(io.BytesIO(text.encode("utf-8")),
                                                                        filename=f"ticket-{ticket['id']}.txt"))
            except discord.HTTPException:
                posted = None
        name = str(user) if user else str(ticket["user_id"])
        save_transcript(guild.id, "ticket", f"Ticket #{ticket['id']} · {name}"[:200], text,
                        posted.jump_url if posted else None)


async def setup(bot: commands.Bot):
    await bot.add_cog(Tickets(bot))
