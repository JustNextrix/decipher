"""Polls module: Azi DMs a poll to everyone (or one role) and people vote by reacting in their DMs.

Everything is created and closed on the Polls page of the dashboard; results are live there.
DMs go out slowly (one every ~1.5 s) so Discord doesn't flag Azi as a spam bot, and every poll DM
has a 🔕 reaction to stop getting polls."""
import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

import discord
from discord.ext import commands, tasks

from modules._db import db, now
from modules._util import COLOR, embed

try:
    import emoji as emoji_lib  # knows every emoji, :shortcodes: and keycaps like 1️⃣
except ImportError:
    emoji_lib = None

log = logging.getLogger("polls")

db.executescript("""
CREATE TABLE IF NOT EXISTS polls (
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, question TEXT NOT NULL,
    options TEXT NOT NULL, multi INTEGER NOT NULL DEFAULT 0, role_id INTEGER, results_channel_id INTEGER,
    created_by INTEGER NOT NULL, as_staff INTEGER NOT NULL DEFAULT 1, created_at INTEGER NOT NULL, closes_at INTEGER,
    status TEXT NOT NULL DEFAULT 'sending', sent INTEGER NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL DEFAULT 0, test INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS poll_dms (
    poll_id INTEGER NOT NULL, user_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
    PRIMARY KEY (poll_id, user_id));
CREATE INDEX IF NOT EXISTS poll_dms_msg ON poll_dms (message_id);
CREATE TABLE IF NOT EXISTS poll_votes (
    poll_id INTEGER NOT NULL, user_id INTEGER NOT NULL, emoji TEXT NOT NULL,
    PRIMARY KEY (poll_id, user_id, emoji));
CREATE TABLE IF NOT EXISTS poll_optout (guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
    PRIMARY KEY (guild_id, user_id));
""")
try:  # added later: the live results message
    db.execute("ALTER TABLE polls ADD COLUMN live_message_id INTEGER")
except Exception:
    pass
db.commit()

DM_GAP = 1.5          # seconds between DMs
OPT_OUT = "🔕"
CUSTOM = re.compile(r"<a?:\w+:\d+>")
NAMED = re.compile(r"^:(\w{2,32}):")


def norm(emoji: str) -> str:
    """A heart with or without the invisible emoji selector is the same reaction; custom emoji compare by ID."""
    m = re.search(r":(\d+)>$", emoji)
    return m.group(1) if m else emoji.replace("\ufe0f", "").strip()


def parse_options(text: str, guild: discord.Guild) -> Tuple[List[dict], Optional[str]]:
    """'🍕 Pizza' per line -> [{'emoji': '🍕', 'label': 'Pizza'}], or an error message."""
    options, seen = [], set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        m = CUSTOM.match(line)
        if m:
            emoji, label = m.group(0), line[m.end():].strip()
        elif NAMED.match(line):
            name = NAMED.match(line).group(1)
            e = discord.utils.get(guild.emojis, name=name)
            if e is not None:  # the server's custom emoji
                emoji = str(e)
            else:  # a normal emoji written like in Discord, :tada: :thumbsup:
                emoji = emoji_lib.emojize(f":{name}:", language="alias") if emoji_lib else f":{name}:"
                if emoji == f":{name}:":
                    return [], f":{name}: isn't an emoji I know, and there's no custom emoji with that name here."
            label = line[NAMED.match(line).end():].strip()
        elif emoji_lib is not None:
            found = emoji_lib.emoji_list(line)
            if not found or found[0]["match_start"] != 0:
                return [], f"Line \"{line[:40]}\" has to start with an emoji."
            emoji, label = found[0]["emoji"], line[found[0]["match_end"]:].strip()
        else:
            emoji, _, label = line.partition(" ")
            if not emoji or emoji[0].isascii():
                return [], f"Line \"{line[:40]}\" has to start with an emoji."
        if norm(emoji) in seen or norm(emoji) == norm(OPT_OUT):
            return [], f"{emoji} is used twice (or it's {OPT_OUT}, which is the opt-out)."
        seen.add(norm(emoji))
        options.append({"emoji": emoji, "label": label[:80]})
    if not 2 <= len(options) <= 10:
        return [], "A poll needs 2 to 10 choices, one per line."
    return options, None


def results(poll_id: int) -> Dict[str, int]:
    return {r["emoji"]: r["c"] for r in db.execute(
        "SELECT emoji, COUNT(*) c FROM poll_votes WHERE poll_id=? GROUP BY emoji", (poll_id,))}


def voters(poll_id: int) -> int:
    return db.execute("SELECT COUNT(DISTINCT user_id) FROM poll_votes WHERE poll_id=?", (poll_id,)).fetchone()[0]


class Polls(commands.Cog, name="Polls"):
    """Polls sent to everyone's DMs, voted on with reactions."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.senders: Dict[int, asyncio.Task] = {}
        self.dirty: set = set()  # polls whose live results message needs an update

    async def cog_load(self):
        self.closer.start()
        self.live_updater.start()

    async def cog_unload(self):
        self.closer.cancel()
        self.live_updater.cancel()
        for t in self.senders.values():
            t.cancel()

    @commands.Cog.listener()
    async def on_ready(self):
        # polls that were still sending when the bot restarted carry on where they stopped
        for row in db.execute("SELECT id FROM polls WHERE status='sending'").fetchall():
            self.start_sending(row["id"])

    # ---------- creating and sending ----------
    def create(self, guild: discord.Guild, author_id: int, question: str, options: List[dict], multi: bool,
               role_id: Optional[int], results_channel_id: Optional[int], hours: float, as_staff: bool = True,
               test: bool = False) -> int:
        cur = db.execute(
            "INSERT INTO polls (guild_id, question, options, multi, role_id, results_channel_id, created_by, "
            "as_staff, test, created_at, closes_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (guild.id, question, json.dumps(options), int(multi), role_id, None if test else results_channel_id,
             author_id, int(as_staff), int(test), now(),
             now() + int(hours * 3600) if hours > 0 else None))
        db.commit()
        self.start_sending(cur.lastrowid)
        return cur.lastrowid

    def start_sending(self, poll_id: int):
        task = self.senders.get(poll_id)
        if task is None or task.done():
            self.senders[poll_id] = asyncio.create_task(self.send_all(poll_id))

    def poll_embed(self, poll, guild: discord.Guild, vote: Optional[List[str]] = None) -> discord.Embed:
        options = json.loads(poll["options"])
        lines = "\n".join(f"{o['emoji']}  {discord.utils.escape_markdown(o['label'])}" for o in options)
        how = "React with every choice you like." if poll["multi"] else "React with your choice. Changing it is fine."
        title = ("[TEST] " if poll["test"] else "") + poll["question"]
        e = discord.Embed(title=title[:256], description=f"{lines}\n\n-# {how}", color=COLOR)
        author = guild.get_member(poll["created_by"]) if not poll["as_staff"] else None
        if author is not None:  # sent as the person who made it
            e.set_author(name=f"Poll from {author.display_name} · {guild.name}", icon_url=author.display_avatar.url)
        else:
            e.set_author(name=f"Poll from the {guild.name} Staff Team", icon_url=guild.icon.url if guild.icon else None)
        parts = [f"Your vote: {' '.join(vote)}"] if vote else []
        parts.append(f"React {OPT_OUT} to stop polls from this server")
        if poll["closes_at"]:
            parts.append("closes")  # Discord shows the closing time right after the footer
            e.timestamp = datetime.fromtimestamp(poll["closes_at"], timezone.utc)
        e.set_footer(text="  ·  ".join(parts))
        return e

    async def send_all(self, poll_id: int):
        await self.bot.wait_until_ready()
        poll = db.execute("SELECT * FROM polls WHERE id=?", (poll_id,)).fetchone()
        guild = self.bot.get_guild(poll["guild_id"]) if poll else None
        if guild is None:
            return
        role = guild.get_role(poll["role_id"]) if poll["role_id"] else None
        opted_out = {r["user_id"] for r in db.execute("SELECT user_id FROM poll_optout WHERE guild_id=?", (guild.id,))}
        already = {r["user_id"] for r in db.execute("SELECT user_id FROM poll_dms WHERE poll_id=?", (poll_id,))}
        if poll["test"]:  # test poll: only the person who made it
            me = guild.get_member(poll["created_by"])
            people = [me] if me else []
        else:
            people = [m for m in (role.members if role else guild.members)
                      if not m.bot and m.id not in opted_out]
        db.execute("UPDATE polls SET total=? WHERE id=?", (len(people), poll_id))
        db.commit()
        options = json.loads(poll["options"])
        await self.post_live(poll_id)
        log.info("sending poll #%d to %d people in %s", poll_id, len(people), guild.name)
        for member in people:
            if member.id in already:
                continue
            status = db.execute("SELECT status FROM polls WHERE id=?", (poll_id,)).fetchone()
            if status is None or status["status"] != "sending":
                return  # closed or deleted while sending
            try:
                msg = await member.send(embed=self.poll_embed(poll, guild))
                for o in options:
                    await msg.add_reaction(o["emoji"])
                await msg.add_reaction(OPT_OUT)
                db.execute("INSERT OR REPLACE INTO poll_dms (poll_id, user_id, message_id) VALUES (?,?,?)",
                           (poll_id, member.id, msg.id))
                db.execute("UPDATE polls SET sent=sent+1 WHERE id=?", (poll_id,))
            except discord.HTTPException:
                db.execute("UPDATE polls SET failed=failed+1 WHERE id=?", (poll_id,))  # DMs closed
            db.commit()
            self.dirty.add(poll_id)
            await asyncio.sleep(DM_GAP)
        db.execute("UPDATE polls SET status='open' WHERE id=? AND status='sending'", (poll_id,))
        db.commit()
        self.dirty.add(poll_id)
        log.info("poll #%d sent", poll_id)

    # ---------- voting ----------
    def dm_poll(self, payload: discord.RawReactionActionEvent):
        if payload.guild_id is not None or payload.user_id == self.bot.user.id:
            return None, None
        row = db.execute("SELECT p.* FROM poll_dms d JOIN polls p ON p.id=d.poll_id WHERE d.message_id=? "
                         "AND d.user_id=?", (payload.message_id, payload.user_id)).fetchone()
        if row is None:
            return None, None
        emoji = str(payload.emoji)
        match = next((o["emoji"] for o in json.loads(row["options"]) if norm(o["emoji"]) == norm(emoji)), None)
        return row, (OPT_OUT if norm(emoji) == norm(OPT_OUT) else match)

    async def refresh_dm(self, poll, user_id: int, message_id: int):
        guild = self.bot.get_guild(poll["guild_id"])
        user = self.bot.get_user(user_id)
        if guild is None or user is None:
            return
        vote = [r["emoji"] for r in db.execute("SELECT emoji FROM poll_votes WHERE poll_id=? AND user_id=?",
                                               (poll["id"], user_id))]
        try:
            channel = user.dm_channel or await user.create_dm()
            await channel.get_partial_message(message_id).edit(embed=self.poll_embed(poll, guild, vote))
        except discord.HTTPException:
            pass

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        poll, emoji = self.dm_poll(payload)
        if poll is None or emoji is None:
            return
        if emoji == OPT_OUT:
            db.execute("INSERT OR IGNORE INTO poll_optout (guild_id, user_id) VALUES (?,?)",
                       (poll["guild_id"], payload.user_id))
            db.commit()
            user = self.bot.get_user(payload.user_id)
            if user:
                try:
                    await user.send(embed=embed("Got it, no more polls from that server. "
                                                "Remove the 🔕 reaction if you change your mind."))
                except discord.HTTPException:
                    pass
            return
        if poll["status"] not in ("open", "sending"):
            return
        if not poll["multi"]:
            db.execute("DELETE FROM poll_votes WHERE poll_id=? AND user_id=?", (poll["id"], payload.user_id))
        db.execute("INSERT OR IGNORE INTO poll_votes (poll_id, user_id, emoji) VALUES (?,?,?)",
                   (poll["id"], payload.user_id, emoji))
        db.commit()
        self.dirty.add(poll["id"])
        await self.refresh_dm(poll, payload.user_id, payload.message_id)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent):
        poll, emoji = self.dm_poll(payload)
        if poll is None or emoji is None:
            return
        if emoji == OPT_OUT:
            db.execute("DELETE FROM poll_optout WHERE guild_id=? AND user_id=?", (poll["guild_id"], payload.user_id))
            db.commit()
            return
        if poll["status"] not in ("open", "sending"):
            return
        db.execute("DELETE FROM poll_votes WHERE poll_id=? AND user_id=? AND emoji=?",
                   (poll["id"], payload.user_id, emoji))
        db.commit()
        self.dirty.add(poll["id"])
        await self.refresh_dm(poll, payload.user_id, payload.message_id)

    # ---------- closing ----------
    async def close(self, poll_id: int):
        poll = db.execute("SELECT * FROM polls WHERE id=?", (poll_id,)).fetchone()
        if poll is None or poll["status"] == "closed":
            return
        db.execute("UPDATE polls SET status='closed', closes_at=? WHERE id=?", (now(), poll_id))
        db.commit()
        self.dirty.discard(poll_id)
        poll = db.execute("SELECT * FROM polls WHERE id=?", (poll_id,)).fetchone()
        if not await self.update_live(poll):  # no live message (or it was deleted): post the results fresh
            channel = self.results_channel(poll)
            if channel is not None:
                try:
                    await channel.send(embed=self.results_embed(poll))
                except discord.HTTPException:
                    pass

    # ---------- live results message ----------
    def results_channel(self, poll) -> Optional[discord.TextChannel]:
        guild = self.bot.get_guild(poll["guild_id"])
        ch = guild.get_channel(poll["results_channel_id"] or 0) if guild else None
        return ch if isinstance(ch, discord.TextChannel) else None

    async def post_live(self, poll_id: int):
        poll = db.execute("SELECT * FROM polls WHERE id=?", (poll_id,)).fetchone()
        channel = self.results_channel(poll) if poll else None
        if channel is None or poll["live_message_id"]:
            return
        try:
            msg = await channel.send(embed=self.results_embed(poll))
        except discord.HTTPException:
            return
        db.execute("UPDATE polls SET live_message_id=? WHERE id=?", (msg.id, poll_id))
        db.commit()

    async def update_live(self, poll) -> bool:
        channel = self.results_channel(poll)
        if channel is None or not poll["live_message_id"]:
            return False
        try:
            await channel.get_partial_message(poll["live_message_id"]).edit(embed=self.results_embed(poll))
            return True
        except discord.NotFound:
            db.execute("UPDATE polls SET live_message_id=NULL WHERE id=?", (poll["id"],))
            db.commit()
            return False
        except discord.HTTPException:
            return True  # rate limit or hiccup: the next round tries again

    @tasks.loop(seconds=5)
    async def live_updater(self):
        """Votes come in fast; the live message is edited at most every 5 seconds per poll."""
        dirty, self.dirty = self.dirty, set()
        for poll_id in dirty:
            poll = db.execute("SELECT * FROM polls WHERE id=?", (poll_id,)).fetchone()
            if poll is not None and poll["status"] != "closed":
                await self.update_live(poll)

    @live_updater.before_loop
    async def before_live(self):
        await self.bot.wait_until_ready()

    def results_embed(self, poll) -> discord.Embed:
        counts, total = results(poll["id"]), voters(poll["id"])
        lines = []
        for o in json.loads(poll["options"]):
            c = counts.get(o["emoji"], 0)
            pct = round(c / total * 100) if total else 0
            bar = "█" * round(pct / 10) + "░" * (10 - round(pct / 10))
            lines.append(f"{o['emoji']} **{discord.utils.escape_markdown(o['label'])}**\n`{bar}` {c} · {pct}%")
        closed = poll["status"] == "closed"
        e = discord.Embed(title=f"{'Results' if closed else 'Live results'}: {poll['question']}"[:256],
                          description="\n".join(lines), color=COLOR)
        if closed:
            e.set_footer(text=f"Final \u00b7 {total} of {poll['sent']} people voted")
        else:
            sending = f" (still sending, {poll['sent'] + poll['failed']}/{poll['total']})" if poll["status"] == "sending" else ""
            e.set_footer(text=f"{total} of {poll['sent']} people voted so far{sending} \u00b7 updates live")
            if poll["closes_at"]:
                e.add_field(name="Closes", value=discord.utils.format_dt(
                    datetime.fromtimestamp(poll["closes_at"], timezone.utc), "R"))
        return e

    @tasks.loop(minutes=1)
    async def closer(self):
        for row in db.execute("SELECT id FROM polls WHERE status!='closed' AND closes_at IS NOT NULL AND closes_at<=?",
                              (now(),)).fetchall():
            await self.close(row["id"])

    @closer.before_loop
    async def before_closer(self):
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot):
    await bot.add_cog(Polls(bot))
