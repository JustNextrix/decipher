"""Skill module: ranks members by their real TKA skill.

Telekinesis is measured by Daniel's Roblox game, which sends results here: a placement test and ranked 1v1s (Elo).
Dimension is graded by trainers with !grade. Roblox accounts get linked with a code shown in the game (!link CODE).
Everything is set on the Skill page of the dashboard, which also shows the game's API key."""
import asyncio
import hmac
import logging
import secrets
import time
from typing import Optional

import discord
from discord.ext import commands, tasks

from modules._db import db, get_setting, now, set_setting
from modules._util import COLOR, embed

log = logging.getLogger("skill")

db.executescript("""
CREATE TABLE IF NOT EXISTS roblox_links (
    guild_id INTEGER NOT NULL, discord_id INTEGER NOT NULL, roblox_id INTEGER NOT NULL, roblox_name TEXT,
    linked_at INTEGER NOT NULL, PRIMARY KEY (guild_id, discord_id), UNIQUE (guild_id, roblox_id));
CREATE TABLE IF NOT EXISTS roblox_link_codes (
    code TEXT PRIMARY KEY, guild_id INTEGER NOT NULL, roblox_id INTEGER NOT NULL, roblox_name TEXT,
    expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS skill (
    guild_id INTEGER NOT NULL, discord_id INTEGER NOT NULL, tk_rating REAL NOT NULL DEFAULT 1000,
    tk_games INTEGER NOT NULL DEFAULT 0, tk_wins INTEGER NOT NULL DEFAULT 0, tk_losses INTEGER NOT NULL DEFAULT 0,
    tk_placed INTEGER NOT NULL DEFAULT 0, dim_grade INTEGER, dim_by INTEGER, dim_at INTEGER,
    PRIMARY KEY (guild_id, discord_id));
CREATE TABLE IF NOT EXISTS skill_matches (
    match_id TEXT NOT NULL, guild_id INTEGER NOT NULL, winner INTEGER NOT NULL, loser INTEGER NOT NULL,
    delta REAL NOT NULL, at INTEGER NOT NULL, PRIMARY KEY (guild_id, match_id));
CREATE TABLE IF NOT EXISTS skill_placements (
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, discord_id INTEGER NOT NULL,
    score REAL NOT NULL, accuracy REAL, ttk REAL, at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS skill_grades (
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, discord_id INTEGER NOT NULL,
    grade INTEGER NOT NULL, trainer_id INTEGER NOT NULL, note TEXT, at INTEGER NOT NULL);
""")
db.commit()

CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O or 1/I mix-ups
CODE_TTL = 600
START_RATING = 1000.0
PAIR_LIMIT = 5  # the same two people count at most this many matches a day (stops win trading)


def expected(a: float, b: float) -> float:
    return 1 / (1 + 10 ** ((b - a) / 400))


def k_factor(games: int) -> int:
    return 40 if games < 10 else 24  # new players move faster until their rating settles


def placement_rating(score: float) -> float:
    """Placement score 0-100 -> starting rating 600-1500."""
    return 600 + max(0.0, min(100.0, score)) * 9


RANK_BASE = 600  # where the placement range starts


def rank_step(guild_id: int) -> int:
    return int(get_setting(guild_id, "sk_rank_step", 150) or 150)


def rank_start(i: int, step: int) -> int:
    """Rating where rank number i (0 = lowest) begins."""
    return 0 if i == 0 else RANK_BASE + i * step


def row(guild_id: int, discord_id: int):
    r = db.execute("SELECT * FROM skill WHERE guild_id=? AND discord_id=?", (guild_id, discord_id)).fetchone()
    if r is None:
        db.execute("INSERT INTO skill (guild_id, discord_id) VALUES (?,?)", (guild_id, discord_id))
        db.commit()
        r = db.execute("SELECT * FROM skill WHERE guild_id=? AND discord_id=?", (guild_id, discord_id)).fetchone()
    return r


def discord_of(guild_id: int, roblox_id: int) -> Optional[int]:
    r = db.execute("SELECT discord_id FROM roblox_links WHERE guild_id=? AND roblox_id=?", (guild_id, roblox_id)).fetchone()
    return r["discord_id"] if r else None


def link_of(guild_id: int, discord_id: int):
    return db.execute("SELECT * FROM roblox_links WHERE guild_id=? AND discord_id=?", (guild_id, discord_id)).fetchone()


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


class Skill(commands.Cog, name="Skill"):
    """TKA skill ranks: Telekinesis from the game, Dimension from trainers."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.dirty: set = set()  # guilds whose live list needs a refresh
        self.last_live: dict = {}

    async def cog_load(self):
        self.live_loop.start()

    async def cog_unload(self):
        self.live_loop.cancel()

    # ---------- settings ----------
    @staticmethod
    def tiers(guild_id: int) -> list:
        """[(min rating, role id)] from highest to lowest. Ranks are evenly spaced: the lowest covers everything
        below RANK_BASE + step, then every rank is `step` points wide."""
        roles = [int(r) for r in (get_setting(guild_id, "sk_rank_roles", []) or [])]
        step = rank_step(guild_id)
        return sorted(((rank_start(i, step), rid) for i, rid in enumerate(roles)), reverse=True)

    @staticmethod
    def api_key(guild_id: int, regenerate: bool = False) -> str:
        key = get_setting(guild_id, "sk_api_key")
        if not key or regenerate:
            key = "azi_" + secrets.token_urlsafe(32)
            set_setting(guild_id, "sk_api_key", key)
        return key

    def is_trainer(self, member: discord.Member) -> bool:
        roles = set(get_setting(member.guild.id, "sk_trainer_roles", []) or [])
        return member.guild_permissions.manage_guild or any(r.id in roles for r in member.roles)

    def tier_of(self, guild_id: int, rating: float, games: int, placed: int) -> Optional[discord.Role]:
        if not games and not placed:
            return None
        guild = self.bot.get_guild(guild_id)
        for minimum, role_id in self.tiers(guild_id):
            if rating >= minimum:
                return guild.get_role(role_id) if guild else None
        return None

    async def sync_tier(self, guild_id: int, discord_id: int):
        guild = self.bot.get_guild(guild_id)
        member = guild.get_member(discord_id) if guild else None
        tiers = self.tiers(guild_id)
        unranked = guild.get_role(int(get_setting(guild_id, "sk_unranked_role") or 0)) if guild else None
        if member is None or (not tiers and unranked is None):
            return
        r = row(guild_id, discord_id)
        if r["tk_games"] or r["tk_placed"]:
            target = self.tier_of(guild_id, r["tk_rating"], r["tk_games"], r["tk_placed"])
        else:  # linked but no placement yet
            target = unranked
        managed = [guild.get_role(rid) for _, rid in tiers] + [unranked]
        take = [x for x in managed if x and x in member.roles and x != target and x < guild.me.top_role]
        try:
            if take:
                await member.remove_roles(*take, reason="Azi: skill tier changed")
            if target and target not in member.roles and target < guild.me.top_role:
                await member.add_roles(target, reason="Azi: skill tier")
        except discord.HTTPException:
            pass

    # ---------- the game API (called by the dashboard's web server) ----------
    async def api(self, action: str, data: dict, key: str) -> dict:
        try:
            gid = int(data.get("guild_id"))
        except (TypeError, ValueError):
            raise ApiError(400, "guild_id missing")
        stored = get_setting(gid, "sk_api_key")
        if not stored or not key or not hmac.compare_digest(stored, key):
            raise ApiError(401, "wrong API key")
        handler = {"code": self.api_code, "profile": self.api_profile, "placement": self.api_placement,
                   "match": self.api_match}.get(action)
        if handler is None:
            raise ApiError(404, "unknown action")
        return await handler(gid, data)

    @staticmethod
    def roblox_id(data: dict, field: str = "roblox_id") -> int:
        try:
            v = int(data.get(field))
            if v <= 0:
                raise ValueError
            return v
        except (TypeError, ValueError):
            raise ApiError(400, f"{field} missing")

    async def api_code(self, gid: int, data: dict) -> dict:
        rid = self.roblox_id(data)
        name = str(data.get("roblox_name", ""))[:40]
        db.execute("DELETE FROM roblox_link_codes WHERE expires<? OR (guild_id=? AND roblox_id=?)", (now(), gid, rid))
        code = "".join(secrets.choice(CODE_CHARS) for _ in range(6))
        db.execute("INSERT INTO roblox_link_codes (code, guild_id, roblox_id, roblox_name, expires) VALUES (?,?,?,?,?)",
                   (code, gid, rid, name, now() + CODE_TTL))
        db.commit()
        return {"code": code, "expires_in": CODE_TTL}

    async def api_profile(self, gid: int, data: dict) -> dict:
        did = discord_of(gid, self.roblox_id(data))
        if did is None:
            return {"linked": False}
        r = row(gid, did)
        guild = self.bot.get_guild(gid)
        member = guild.get_member(did) if guild else None
        tier = self.tier_of(gid, r["tk_rating"], r["tk_games"], r["tk_placed"])
        return {"linked": True, "discord_name": member.display_name if member else str(did),
                "rating": round(r["tk_rating"]), "games": r["tk_games"], "wins": r["tk_wins"], "losses": r["tk_losses"],
                "placed": bool(r["tk_placed"]), "tier": tier.name if tier else None, "dimension_grade": r["dim_grade"]}

    async def api_placement(self, gid: int, data: dict) -> dict:
        did = discord_of(gid, self.roblox_id(data))
        if did is None:
            raise ApiError(403, "player isn't linked")
        try:
            score = float(data.get("score"))
        except (TypeError, ValueError):
            raise ApiError(400, "score missing")
        if not 0 <= score <= 100:
            raise ApiError(400, "score must be 0-100")
        acc = data.get("accuracy")
        ttk = data.get("ttk")
        db.execute("INSERT INTO skill_placements (guild_id, discord_id, score, accuracy, ttk, at) VALUES (?,?,?,?,?,?)",
                   (gid, did, score, float(acc) if isinstance(acc, (int, float)) else None,
                    float(ttk) if isinstance(ttk, (int, float)) else None, now()))
        r = row(gid, did)
        counted = False
        if r["tk_games"] == 0:  # placement sets the rating until their first ranked match
            last = [x["score"] for x in db.execute(
                "SELECT score FROM skill_placements WHERE guild_id=? AND discord_id=? ORDER BY id DESC LIMIT 3",
                (gid, did)).fetchall()]
            rating = placement_rating(sum(last) / len(last))  # average of the last 3 runs, not one lucky one
            db.execute("UPDATE skill SET tk_rating=?, tk_placed=1 WHERE guild_id=? AND discord_id=?", (rating, gid, did))
            counted = True
        db.commit()
        if counted:
            self.dirty.add(gid)
            asyncio.create_task(self.sync_tier(gid, did))
        r = row(gid, did)
        return {"rating": round(r["tk_rating"]), "counted": counted}

    async def api_match(self, gid: int, data: dict) -> dict:
        match_id = str(data.get("match_id", ""))[:64]
        if not match_id:
            raise ApiError(400, "match_id missing")
        w_rid, l_rid = self.roblox_id(data, "winner_id"), self.roblox_id(data, "loser_id")
        if w_rid == l_rid:
            raise ApiError(400, "winner and loser are the same player")
        w, l = discord_of(gid, w_rid), discord_of(gid, l_rid)
        if w is None or l is None:
            raise ApiError(403, "both players must be linked")
        if db.execute("SELECT 1 FROM skill_matches WHERE guild_id=? AND match_id=?", (gid, match_id)).fetchone():
            raise ApiError(409, "match already counted")
        pair = db.execute("SELECT COUNT(*) FROM skill_matches WHERE guild_id=? AND at>? AND "
                          "((winner=? AND loser=?) OR (winner=? AND loser=?))",
                          (gid, now() - 86400, w, l, l, w)).fetchone()[0]
        if pair >= PAIR_LIMIT:
            raise ApiError(429, f"these two already played {PAIR_LIMIT} ranked matches today")
        rw, rl = row(gid, w), row(gid, l)
        e = expected(rw["tk_rating"], rl["tk_rating"])
        gain = k_factor(rw["tk_games"]) * (1 - e)
        loss = k_factor(rl["tk_games"]) * (1 - e)
        db.execute("UPDATE skill SET tk_rating=tk_rating+?, tk_games=tk_games+1, tk_wins=tk_wins+1 "
                   "WHERE guild_id=? AND discord_id=?", (gain, gid, w))
        db.execute("UPDATE skill SET tk_rating=MAX(100, tk_rating-?), tk_games=tk_games+1, tk_losses=tk_losses+1 "
                   "WHERE guild_id=? AND discord_id=?", (loss, gid, l))
        db.execute("INSERT INTO skill_matches (match_id, guild_id, winner, loser, delta, at) VALUES (?,?,?,?,?,?)",
                   (match_id, gid, w, l, gain, now()))
        db.commit()
        self.dirty.add(gid)
        for did in (w, l):
            asyncio.create_task(self.sync_tier(gid, did))
        nw, nl = row(gid, w), row(gid, l)
        return {"winner": {"rating": round(nw["tk_rating"]), "change": round(gain)},
                "loser": {"rating": round(nl["tk_rating"]), "change": -round(loss)}}

    # ---------- commands ----------
    @commands.command(name="link", help="Links your Roblox account with the code from the game", usage="<code>")
    @commands.guild_only()
    async def link_cmd(self, ctx: commands.Context, code: str = None):
        if not code:
            return await ctx.send(embed=embed("Join the game, open the link menu, and type the code it shows: "
                                              f"`{ctx.clean_prefix}link CODE`"))
        code = code.strip().upper()
        db.execute("DELETE FROM roblox_link_codes WHERE expires<?", (now(),))
        c = db.execute("SELECT * FROM roblox_link_codes WHERE code=? AND guild_id=?", (code, ctx.guild.id)).fetchone()
        try:
            await ctx.message.delete()  # the code is single-use anyway, but keep the channel tidy
        except discord.HTTPException:
            pass
        if c is None:
            return await ctx.send(embed=embed("That code is wrong or expired. Get a new one in the game."))
        taken = discord_of(ctx.guild.id, c["roblox_id"])
        if taken and taken != ctx.author.id:
            return await ctx.send(embed=embed(f"That Roblox account is already linked to <@{taken}>. "
                                              "They need to `!unlink` first."),
                                  allowed_mentions=discord.AllowedMentions.none())
        db.execute("DELETE FROM roblox_link_codes WHERE code=?", (code,))
        db.execute("INSERT INTO roblox_links (guild_id, discord_id, roblox_id, roblox_name, linked_at) VALUES (?,?,?,?,?) "
                   "ON CONFLICT(guild_id, discord_id) DO UPDATE SET roblox_id=excluded.roblox_id, "
                   "roblox_name=excluded.roblox_name, linked_at=excluded.linked_at",
                   (ctx.guild.id, ctx.author.id, c["roblox_id"], c["roblox_name"], now()))
        db.commit()
        row(ctx.guild.id, ctx.author.id)
        asyncio.create_task(self.sync_tier(ctx.guild.id, ctx.author.id))
        await ctx.send(embed=embed(f"{ctx.author.mention} is linked to Roblox **{discord.utils.escape_markdown(c['roblox_name'] or str(c['roblox_id']))}**."),
                       allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="unlink", help="Unlinks your Roblox account")
    @commands.guild_only()
    async def unlink_cmd(self, ctx: commands.Context):
        db.execute("DELETE FROM roblox_links WHERE guild_id=? AND discord_id=?", (ctx.guild.id, ctx.author.id))
        db.commit()
        await ctx.send(embed=embed("Your Roblox account is unlinked. Your ranks stay."))

    @commands.command(name="skill", aliases=["sk", "elo"], help="Shows someone's TKA skill", usage="[member]")
    @commands.guild_only()
    async def skill_cmd(self, ctx: commands.Context, member: discord.Member = None):
        member = member or ctx.author
        await ctx.send(embed=self.profile_embed(ctx.guild, member))

    def profile_embed(self, guild: discord.Guild, member: discord.Member) -> discord.Embed:
        r = row(guild.id, member.id)
        link = link_of(guild.id, member.id)
        e = discord.Embed(title=member.display_name, color=COLOR)
        e.set_thumbnail(url=member.display_avatar.url)
        if r["tk_games"] or r["tk_placed"]:
            rank = db.execute("SELECT COUNT(*) FROM skill WHERE guild_id=? AND (tk_games>0 OR tk_placed=1) AND tk_rating>?",
                              (guild.id, r["tk_rating"])).fetchone()[0] + 1
            tier = self.tier_of(guild.id, r["tk_rating"], r["tk_games"], r["tk_placed"])
            tk = (f"**{round(r['tk_rating'])}** rating, #{rank}" + (f" · {tier.mention}" if tier else "")
                  + f"\n{r['tk_wins']} wins, {r['tk_losses']} losses"
                  + ("" if r["tk_games"] else " · placement only"))
        else:
            tk = "Not ranked yet. Do the placement test in the game."
        e.add_field(name="Telekinesis", value=tk, inline=False)
        if r["dim_grade"] is not None:
            dim = f"**{r['dim_grade']}/10** from <@{r['dim_by']}> <t:{r['dim_at']}:R>"
        else:
            dim = "Not graded yet. A trainer tests it in TKA."
        e.add_field(name="Dimension", value=dim, inline=False)
        e.set_footer(text=f"Roblox: {link['roblox_name']}" if link else "Roblox not linked · !link")
        return e

    @commands.command(name="skilltop", aliases=["sktop", "elotop"], help="Top players by Telekinesis or Dimension",
                      usage="[tk|dim]")
    @commands.guild_only()
    async def skilltop(self, ctx: commands.Context, power: str = "tk"):
        await ctx.send(embed=self.board_embed(ctx.guild, "dim" if power.lower().startswith("d") else "tk"))

    def board_embed(self, guild: discord.Guild, power: str = "tk", limit: int = 15, live: bool = False) -> discord.Embed:
        if power == "dim":
            rows = db.execute("SELECT discord_id, dim_grade FROM skill WHERE guild_id=? AND dim_grade IS NOT NULL "
                              "ORDER BY dim_grade DESC, dim_at ASC LIMIT ?", (guild.id, limit)).fetchall()
            lines = [f"`#{i:>2}` <@{r['discord_id']}> · {r['dim_grade']}/10" for i, r in enumerate(rows, 1)]
            title = "Dimension ranks"
        else:
            rows = db.execute("SELECT discord_id, tk_rating, tk_wins, tk_losses, dim_grade FROM skill WHERE guild_id=? "
                              "AND (tk_games>0 OR tk_placed=1) ORDER BY tk_rating DESC LIMIT ?", (guild.id, limit)).fetchall()
            lines = [f"`#{i:>2}` <@{r['discord_id']}> · **{round(r['tk_rating'])}** · {r['tk_wins']}W {r['tk_losses']}L"
                     + (f" · dim {r['dim_grade']}/10" if live and r["dim_grade"] is not None else "")
                     for i, r in enumerate(rows, 1)]
            title = "Telekinesis ranks"
        e = discord.Embed(title=title + (", live" if live else ""), description="\n".join(lines) or "Nobody is ranked yet.",
                          color=COLOR)
        if live:
            e.set_footer(text="Updates live")
            e.timestamp = discord.utils.utcnow()
        return e

    @commands.command(name="grade", help="Grades someone's Dimension 1-10 (trainers)", usage="<member> <1-10> [note]")
    @commands.guild_only()
    async def grade(self, ctx: commands.Context, member: discord.Member, grade: int, *, note: str = None):
        if not self.is_trainer(ctx.author):
            return await ctx.send(embed=embed("Only trainers can grade. The trainer role is set on the dashboard."))
        if member.bot or member.id == ctx.author.id:
            return await ctx.send(embed=embed("You can't grade yourself or a bot."))
        if not 1 <= grade <= 10:
            return await ctx.send(embed=embed("Grades go from 1 to 10."))
        row(ctx.guild.id, member.id)
        t = now()
        db.execute("INSERT INTO skill_grades (guild_id, discord_id, grade, trainer_id, note, at) VALUES (?,?,?,?,?,?)",
                   (ctx.guild.id, member.id, grade, ctx.author.id, (note or "")[:300] or None, t))
        db.execute("UPDATE skill SET dim_grade=?, dim_by=?, dim_at=? WHERE guild_id=? AND discord_id=?",
                   (grade, ctx.author.id, t, ctx.guild.id, member.id))
        db.commit()
        self.dirty.add(ctx.guild.id)
        await ctx.send(embed=embed(f"{member.mention} got **{grade}/10** in Dimension" + (f": {note}" if note else ".")),
                       allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="grades", help="Shows someone's Dimension grade history", usage="[member]")
    @commands.guild_only()
    async def grades(self, ctx: commands.Context, member: discord.Member = None):
        member = member or ctx.author
        rows = db.execute("SELECT * FROM skill_grades WHERE guild_id=? AND discord_id=? ORDER BY id DESC LIMIT 10",
                          (ctx.guild.id, member.id)).fetchall()
        lines = [f"**{r['grade']}/10** by <@{r['trainer_id']}> <t:{r['at']}:R>" + (f" · {r['note']}" if r["note"] else "")
                 for r in rows]
        await ctx.send(embed=embed("\n".join(lines) or "No grades yet.", title=f"{member.display_name}, Dimension"),
                       allowed_mentions=discord.AllowedMentions.none())

    # ---------- the live list ----------
    @tasks.loop(seconds=15)
    async def live_loop(self):
        for gid in list(self.dirty):
            self.dirty.discard(gid)
            try:
                await self.update_live(gid)
            except Exception:
                log.exception("Skill live list failed in %s", gid)

    @live_loop.before_loop
    async def before_live(self):
        await self.bot.wait_until_ready()

    async def update_live(self, gid: int):
        guild = self.bot.get_guild(gid)
        ch = guild.get_channel(get_setting(gid, "sk_live_channel") or 0) if guild else None
        if not isinstance(ch, discord.TextChannel):
            return
        embeds = [self.board_embed(guild, "tk", 25, live=True), self.board_embed(guild, "dim", 25, live=True)]
        msg_id = get_setting(gid, "sk_live_message")
        if msg_id:
            try:
                msg = await ch.fetch_message(int(msg_id))
                await msg.edit(embeds=embeds, allowed_mentions=discord.AllowedMentions.none())
                return
            except discord.HTTPException:
                pass
        msg = await ch.send(embeds=embeds, allowed_mentions=discord.AllowedMentions.none())
        set_setting(gid, "sk_live_message", msg.id)


async def setup(bot: commands.Bot):
    await bot.add_cog(Skill(bot))
