"""Activity check module: Azi posts a message people react to, and keeps a live list of who did and who didn't.

Set up and closed on the Activity check page of the dashboard. After the set time (48 h by default) the check
closes on its own and the live list becomes the final list."""
import json
import logging
import re
from datetime import datetime, timezone
from typing import List, Optional, Tuple

import discord
from discord.ext import commands, tasks

from modules._db import db, now
from modules._util import COLOR

try:
    import emoji as emoji_lib
except ImportError:
    emoji_lib = None

log = logging.getLogger("activity")

db.executescript("""
CREATE TABLE IF NOT EXISTS activity_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
    message_id INTEGER, emoji TEXT NOT NULL, text TEXT NOT NULL, role_id INTEGER, list_channel_id INTEGER,
    list_message_ids TEXT NOT NULL DEFAULT '[]', created_by INTEGER NOT NULL, created_at INTEGER NOT NULL,
    closes_at INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'open');
CREATE TABLE IF NOT EXISTS activity_reacts (
    check_id INTEGER NOT NULL, user_id INTEGER NOT NULL, reacted_at INTEGER NOT NULL,
    PRIMARY KEY (check_id, user_id));
""")
db.commit()

CHUNK = 3900          # characters per list embed (Discord allows 4096)
DEFAULT_TEXT = ("**Activity check!**\nReact with {emoji} within {hours} hours so we know you're still active. "
                "Everyone who doesn't react may be removed.")


def parse_emoji(text: str, guild: discord.Guild) -> Tuple[Optional[str], str]:
    """A single emoji: normal, :name: or the server's custom one."""
    text = (text or "").strip() or "✅"
    if re.fullmatch(r"<a?:\w+:\d+>", text):
        return text, ""
    m = re.fullmatch(r":(\w{2,32}):", text)
    if m:
        e = discord.utils.get(guild.emojis, name=m.group(1))
        if e:
            return str(e), ""
        if emoji_lib:
            uni = emoji_lib.emojize(text, language="alias")
            if uni != text:
                return uni, ""
        return None, f"{text} isn't an emoji I know."
    if emoji_lib:
        found = emoji_lib.emoji_list(text)
        if len(found) == 1 and found[0]["match_start"] == 0 and found[0]["match_end"] == len(text):
            return text, ""
        return None, "Pick exactly one emoji."
    return (text, "") if not text[0].isascii() else (None, "Pick exactly one emoji.")


def same_emoji(a: str, b: str) -> bool:
    ida, idb = re.search(r":(\d+)>$", a), re.search(r":(\d+)>$", b)
    if ida or idb:
        return bool(ida and idb and ida.group(1) == idb.group(1))
    return a.replace("\ufe0f", "") == b.replace("\ufe0f", "")


def name_of(m: discord.Member) -> str:
    return discord.utils.escape_markdown(m.display_name)


class Activity(commands.Cog, name="Activity"):
    """Activity checks: react to show you're still around."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.dirty: set = set()

    async def cog_load(self):
        self.ticker.start()

    async def cog_unload(self):
        self.ticker.cancel()

    # ---------- people ----------
    def checked_members(self, check) -> List[discord.Member]:
        guild = self.bot.get_guild(check["guild_id"])
        if guild is None:
            return []
        role = guild.get_role(check["role_id"]) if check["role_id"] else None
        people = role.members if role else guild.members
        return sorted((m for m in people if not m.bot), key=lambda m: m.display_name.lower())

    def split(self, check) -> Tuple[List[discord.Member], List[discord.Member]]:
        reacted = {r["user_id"] for r in db.execute("SELECT user_id FROM activity_reacts WHERE check_id=?",
                                                    (check["id"],))}
        people = self.checked_members(check)
        return [m for m in people if m.id in reacted], [m for m in people if m.id not in reacted]

    # ---------- starting ----------
    async def start(self, guild: discord.Guild, author_id: int, channel: discord.TextChannel, text: str, emoji: str,
                    hours: float, role_id: Optional[int], list_channel_id: Optional[int], ping: str = "") -> int:
        closes = now() + int(hours * 3600)
        body = text.replace("{emoji}", emoji).replace("{hours}", f"{hours:g}")
        e = discord.Embed(description=body[:4096], color=COLOR)
        e.set_author(name=f"{guild.name} activity check", icon_url=guild.icon.url if guild.icon else None)
        e.add_field(name="Closes", value=discord.utils.format_dt(datetime.fromtimestamp(closes, timezone.utc), "R"))
        mentions = discord.AllowedMentions(everyone=True, roles=True)
        msg = await channel.send(content=ping or None, embed=e, allowed_mentions=mentions)
        try:
            await msg.add_reaction(emoji)
        except discord.HTTPException:
            pass
        cur = db.execute(
            "INSERT INTO activity_checks (guild_id, channel_id, message_id, emoji, text, role_id, list_channel_id, "
            "created_by, created_at, closes_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (guild.id, channel.id, msg.id, emoji, body, role_id, list_channel_id, author_id, now(), closes))
        db.commit()
        check_id = cur.lastrowid
        await self.update_list(check_id)
        return check_id

    # ---------- reactions ----------
    def check_for(self, payload: discord.RawReactionActionEvent):
        if payload.guild_id is None or payload.user_id == self.bot.user.id:
            return None
        row = db.execute("SELECT * FROM activity_checks WHERE message_id=? AND status='open'",
                         (payload.message_id,)).fetchone()
        if row is None or not same_emoji(str(payload.emoji), row["emoji"]):
            return None
        return row

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        row = self.check_for(payload)
        if row is not None:
            db.execute("INSERT OR IGNORE INTO activity_reacts (check_id, user_id, reacted_at) VALUES (?,?,?)",
                       (row["id"], payload.user_id, now()))
            db.commit()
            self.dirty.add(row["id"])

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent):
        row = self.check_for(payload)
        if row is not None:
            db.execute("DELETE FROM activity_reacts WHERE check_id=? AND user_id=?", (row["id"], payload.user_id))
            db.commit()
            self.dirty.add(row["id"])

    # ---------- the live list ----------
    def list_embeds(self, check) -> List[discord.Embed]:
        reacted, missing = self.split(check)
        closed = check["status"] == "closed"
        total = len(reacted) + len(missing)
        head = (f"**{len(reacted)} of {total}** reacted with {check['emoji']}"
                + (" (final)" if closed else "") + "\n")
        sections = [(f"{check['emoji']} Reacted ({len(reacted)})", [name_of(m) for m in reacted]),
                    (f"Didn't react yet ({len(missing)})" if not closed else f"Didn't react ({len(missing)})",
                     [name_of(m) for m in missing])]
        chunks, current = [], [head]

        def add(piece: str):
            if sum(map(len, current)) + len(piece) > CHUNK:  # too long for one embed: continue in the next
                chunks.append("".join(current).rstrip(", "))
                current.clear()
            current.append(piece)

        for title, names in sections:
            add(f"\n**{title}**\n")
            if not names:
                add("nobody")
            for i, name in enumerate(names):
                add(name + (", " if i < len(names) - 1 else ""))
            add("\n")
        chunks.append("".join(current))
        embeds = []
        for i, chunk in enumerate(chunks):
            e = discord.Embed(description=chunk.strip(), color=COLOR)
            if i == 0:
                e.title = ("Activity check results" if closed else "Activity check, live") + f" #{check['id']}"
            if i == len(chunks) - 1:
                when = datetime.fromtimestamp(check["closes_at"], timezone.utc)
                e.set_footer(text="Closed" if closed else "Updates live · closes")
                e.timestamp = when
            embeds.append(e)
        return embeds

    async def update_list(self, check_id: int):
        check = db.execute("SELECT * FROM activity_checks WHERE id=?", (check_id,)).fetchone()
        guild = self.bot.get_guild(check["guild_id"]) if check else None
        channel = guild.get_channel(check["list_channel_id"] or 0) if guild else None
        if not isinstance(channel, discord.TextChannel):
            return
        embeds = self.list_embeds(check)
        ids = json.loads(check["list_message_ids"])
        new_ids = []
        for i, e in enumerate(embeds):  # one message per chunk: edit the ones we have, send more if needed
            try:
                if i < len(ids):
                    await channel.get_partial_message(ids[i]).edit(embed=e)
                    new_ids.append(ids[i])
                    continue
            except discord.NotFound:
                pass
            except discord.HTTPException:
                new_ids.append(ids[i])  # hiccup: keep it, the next round tries again
                continue
            try:
                new_ids.append((await channel.send(embed=e)).id)
            except discord.HTTPException:
                break
        for old in ids[len(embeds):]:  # the list got shorter
            try:
                await channel.get_partial_message(old).delete()
            except discord.HTTPException:
                pass
        db.execute("UPDATE activity_checks SET list_message_ids=? WHERE id=?", (json.dumps(new_ids), check_id))
        db.commit()

    # ---------- closing ----------
    async def close(self, check_id: int):
        check = db.execute("SELECT * FROM activity_checks WHERE id=?", (check_id,)).fetchone()
        if check is None or check["status"] == "closed":
            return
        db.execute("UPDATE activity_checks SET status='closed', closes_at=MIN(closes_at, ?) WHERE id=?",
                   (now(), check_id))
        db.commit()
        self.dirty.discard(check_id)
        await self.update_list(check_id)
        guild = self.bot.get_guild(check["guild_id"])
        channel = guild.get_channel(check["channel_id"]) if guild else None
        if isinstance(channel, discord.TextChannel) and check["message_id"]:
            try:
                msg = await channel.fetch_message(check["message_id"])
                e = msg.embeds[0] if msg.embeds else discord.Embed(color=COLOR)
                e.clear_fields()
                e.add_field(name="Closed", value="This activity check is over. Thanks to everyone who reacted.")
                await msg.edit(embed=e)
            except discord.HTTPException:
                pass
        log.info("activity check #%d closed", check_id)

    @tasks.loop(seconds=15)
    async def ticker(self):
        """Closes checks whose time is up and refreshes the live lists (at most every 15 s each)."""
        for row in db.execute("SELECT id FROM activity_checks WHERE status='open' AND closes_at<=?", (now(),)).fetchall():
            await self.close(row["id"])
        dirty, self.dirty = self.dirty, set()
        for check_id in dirty:
            await self.update_list(check_id)

    @ticker.before_loop
    async def before_ticker(self):
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        self.mark_guild(member.guild.id)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        self.mark_guild(member.guild.id)

    def mark_guild(self, guild_id: int):
        for row in db.execute("SELECT id FROM activity_checks WHERE guild_id=? AND status='open'", (guild_id,)):
            self.dirty.add(row["id"])


async def setup(bot: commands.Bot):
    await bot.add_cog(Activity(bot))
