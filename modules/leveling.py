"""Leveling module: XP for chatting, rank cards, leaderboard, level roles, and an import from Arcane/MEE6.

Uses the same XP curve as Arcane and MEE6 (5*L^2 + 50*L + 100 XP to go from level L to L+1), so imported
levels stay exactly the same. Everything is set on the Levels page of the dashboard."""
import asyncio
import io
import json
import logging
import random
import re
import time
from typing import Dict, List, Optional, Tuple

import aiohttp
import discord
from discord.ext import commands

from modules._db import db, get_setting, now
from modules._util import COLOR, embed

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:  # rank cards fall back to an embed
    Image = None

log = logging.getLogger("leveling")

db.executescript("""
CREATE TABLE IF NOT EXISTS levels (
    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, xp INTEGER NOT NULL DEFAULT 0,
    messages INTEGER NOT NULL DEFAULT 0, last_xp INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, user_id));
CREATE INDEX IF NOT EXISTS levels_rank ON levels (guild_id, xp DESC);
""")
db.commit()

ACCENT = (58, 111, 248)
FONT_PATHS = ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
              "/usr/share/fonts/opentype/inter/Inter-SemiBold.otf"]


# ---------- the XP curve (same as Arcane and MEE6) ----------
def xp_for_next(level: int) -> int:
    return 5 * level * level + 50 * level + 100


def total_xp_for(level: int) -> int:
    return sum(xp_for_next(lv) for lv in range(level))


def level_of(xp: int) -> Tuple[int, int, int]:
    """Total XP -> (level, XP into this level, XP needed for the next level)."""
    level = 0
    while xp >= xp_for_next(level):
        xp -= xp_for_next(level)
        level += 1
    return level, xp, xp_for_next(level)


def font(size: int):
    for path in FONT_PATHS:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def short(n: int) -> str:
    return f"{n / 1000:.1f}k".replace(".0k", "k") if n >= 1000 else str(n)


def rank_card(name: str, avatar: Optional[bytes], level: int, rank: int, into: int, need: int, total: int) -> bytes:
    """A 934x282 card in Azi's style: dark, quiet, one blue accent."""
    w, h = 934, 282
    img = Image.new("RGB", (w, h), (11, 12, 15))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, w - 1, h - 1), radius=24, fill=(17, 19, 23), outline=(32, 36, 44), width=2)
    # avatar
    size = 180
    if avatar:
        try:
            av = Image.open(io.BytesIO(avatar)).convert("RGB").resize((size, size))
            mask = Image.new("L", (size, size), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
            img.paste(av, (48, 51), mask)
        except Exception:
            avatar = None
    if not avatar:
        d.ellipse((48, 51, 48 + size, 51 + size), fill=(23, 26, 31))
    d.ellipse((44, 47, 52 + size, 55 + size), outline=ACCENT, width=4)
    x = 268
    # name
    name = name if len(name) <= 22 else name[:21] + "…"
    d.text((x, 62), name, font=font(40), fill=(231, 233, 238))
    # rank and level, right-aligned
    right = w - 48
    lv_text, rk_text = str(level), f"#{rank}"
    f_big, f_small = font(44), font(20)
    lv_w = d.textlength(lv_text, font=f_big)
    d.text((right - lv_w, 52), lv_text, font=f_big, fill=ACCENT)
    lbl_w = d.textlength("LEVEL", font=f_small)
    d.text((right - lv_w - lbl_w - 10, 72), "LEVEL", font=f_small, fill=(118, 124, 137))
    rk_x = right - lv_w - lbl_w - 40 - d.textlength(rk_text, font=f_big)
    d.text((rk_x, 52), rk_text, font=f_big, fill=(231, 233, 238))
    d.text((rk_x - d.textlength("RANK", font=f_small) - 10, 72), "RANK", font=f_small, fill=(118, 124, 137))
    # progress
    bar_y, bar_h = 178, 28
    d.rounded_rectangle((x, bar_y, right, bar_y + bar_h), radius=14, fill=(23, 26, 31))
    frac = max(0.0, min(1.0, into / need if need else 0))
    if frac > 0:
        d.rounded_rectangle((x, bar_y, x + max(bar_h, int((right - x) * frac)), bar_y + bar_h), radius=14, fill=ACCENT)
    xp_text = f"{short(into)} / {short(need)} XP"
    d.text((right - d.textlength(xp_text, font=font(22)), 140), xp_text, font=font(22), fill=(162, 167, 179))
    d.text((x, 140), f"{short(total)} XP total", font=font(22), fill=(118, 124, 137))
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


# ---------- import ----------
ID_KEYS = ("id", "user_id", "userid", "userId", "uid", "member_id", "memberId", "discord_id")
XP_KEYS = ("xp", "exp", "total_xp", "totalXp", "totalXP", "experience", "points", "current_xp", "message_xp")
LEVEL_KEYS = ("level", "lvl", "lv")


def _rows_from_json(data) -> List[dict]:
    """Finds the list of members anywhere in a leaderboard JSON, whatever the bot called the fields."""
    found = []

    def walk(node):
        if isinstance(node, list):
            if node and all(isinstance(x, dict) for x in node):
                rows = [_row(x) for x in node]
                rows = [r for r in rows if r]
                if len(rows) >= max(1, len(node) // 2):
                    found.extend(rows)
                    return
            for x in node:
                walk(x)
        elif isinstance(node, dict):
            for v in node.values():
                walk(v)

    def _row(obj: dict) -> Optional[dict]:
        flat = dict(obj)
        for k in ("user", "member", "author"):
            if isinstance(obj.get(k), dict):
                flat = {**obj[k], **flat}
        uid = next((flat[k] for k in ID_KEYS if str(flat.get(k, "")).isdigit() and len(str(flat[k])) >= 15), None)
        if uid is None:
            return None
        xp = next((flat[k] for k in XP_KEYS if isinstance(flat.get(k), (int, float))), None)
        lvl = next((flat[k] for k in LEVEL_KEYS if isinstance(flat.get(k), (int, float))), None)
        if xp is None and lvl is None:
            return None
        return {"user_id": int(uid), "xp": int(xp) if xp is not None else None, "level": int(lvl) if lvl is not None else None}

    walk(data)
    return found


def to_total(level: Optional[int], xp: Optional[int]) -> int:
    """Bots give total XP, XP inside the current level, or only a level; this works out the total."""
    if level is None:
        return max(0, xp or 0)
    if xp is None:
        return total_xp_for(level)
    if level_of(xp)[0] == level:  # it's the total
        return xp
    if xp < xp_for_next(level):  # it's the progress inside the level
        return total_xp_for(level) + xp
    return total_xp_for(level)


def parse_import(text: str, guild: discord.Guild) -> Tuple[Dict[int, int], List[str]]:
    """Pasted leaderboard JSON, or lines like 'user, level' / 'user, xp 12345' -> {user_id: total xp}, problems."""
    result, problems = {}, []
    text = (text or "").strip()
    if not text:
        return result, ["Nothing to import."]
    if text[0] in "[{":
        try:
            rows = _rows_from_json(json.loads(text))
        except json.JSONDecodeError:
            return result, ["That looks like JSON but it's cut off or broken. Copy the whole response."]
        for r in rows:
            result[r["user_id"]] = to_total(r["level"], r["xp"])
        if not rows:
            problems.append("I couldn't find any members with an ID and XP or level in that JSON.")
        return result, problems
    members_by_name = {}
    for m in guild.members:
        for n in {m.name.lower(), m.display_name.lower(), (m.global_name or "").lower()} - {""}:
            members_by_name.setdefault(n, m)
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in re.split(r"[,;\t]", line) if p.strip()]
        if len(parts) < 2:
            problems.append(f"Skipped \"{line[:40]}\": needs a member and a level.")
            continue
        who, value = parts[0], " ".join(parts[1:]).lower()
        m = re.match(r"<@!?(\d+)>", who)
        uid = int(m.group(1)) if m else int(who) if who.isdigit() else None
        if uid is None:
            member = members_by_name.get(who.lstrip("@").lower())
            uid = member.id if member else None
        if uid is None:
            problems.append(f"Skipped \"{who[:30]}\": no member with that name.")
            continue
        num = re.search(r"\d[\d,]*", value)
        if not num:
            problems.append(f"Skipped \"{line[:40]}\": no number.")
            continue
        n = int(num.group(0).replace(",", ""))
        result[uid] = n if "xp" in value else total_xp_for(n)
    return result, problems


class Leveling(commands.Cog, name="Leveling"):
    """XP for chatting, rank cards and level roles."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.http: Optional[aiohttp.ClientSession] = None

    async def cog_load(self):
        self.http = aiohttp.ClientSession()

    async def cog_unload(self):
        if self.http:
            await self.http.close()

    # ---------- settings ----------
    @staticmethod
    def conf(guild_id: int) -> dict:
        g = lambda k, d=None: get_setting(guild_id, k, d)  # noqa: E731
        return {"enabled": g("lvl_enabled", False), "min": int(g("lvl_min", 15)), "max": int(g("lvl_max", 25)),
                "cooldown": int(g("lvl_cooldown", 60)), "channel": g("lvl_channel_id"),
                "message": g("lvl_message") or "{user} reached **level {level}**!",
                "no_xp_channels": set(g("lvl_no_xp_channels", []) or []), "no_xp_roles": set(g("lvl_no_xp_roles", []) or []),
                "rewards": {int(k): v for k, v in (g("lvl_rewards", {}) or {}).items()},
                "stack": g("lvl_stack", True)}

    # ---------- XP ----------
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.guild is None or not isinstance(message.author, discord.Member):
            return
        c = self.conf(message.guild.id)
        if not c["enabled"] or message.channel.id in c["no_xp_channels"] or \
                getattr(message.channel, "category_id", None) in c["no_xp_channels"]:
            return
        if any(r.id in c["no_xp_roles"] for r in message.author.roles):
            return
        gid, uid, t = message.guild.id, message.author.id, now()
        row = db.execute("SELECT xp, last_xp FROM levels WHERE guild_id=? AND user_id=?", (gid, uid)).fetchone()
        old_xp, last = (row["xp"], row["last_xp"]) if row else (0, 0)
        if t - last < c["cooldown"]:
            db.execute("UPDATE levels SET messages=messages+1 WHERE guild_id=? AND user_id=?", (gid, uid))
            db.commit()
            return
        gain = random.randint(min(c["min"], c["max"]), max(c["min"], c["max"]))
        db.execute("INSERT INTO levels (guild_id, user_id, xp, messages, last_xp) VALUES (?,?,?,1,?) "
                   "ON CONFLICT(guild_id, user_id) DO UPDATE SET xp=xp+?, messages=messages+1, last_xp=?",
                   (gid, uid, gain, t, gain, t))
        db.commit()
        before, after = level_of(old_xp)[0], level_of(old_xp + gain)[0]
        if after > before:
            await self.level_up(message, after, c)

    async def level_up(self, message: discord.Message, level: int, c: dict):
        member = message.author
        await self.sync_roles(member, level, c)
        text = c["message"].replace("{user}", member.mention).replace("{name}", member.display_name) \
            .replace("{level}", str(level))
        channel = message.guild.get_channel(c["channel"]) if c["channel"] else message.channel
        if channel is None or c["channel"] == "off":
            return
        file = None
        if Image is not None:  # the same card as !xp, under the message
            try:
                xp, rank = self.stats(message.guild.id, member.id)
                lv, into, need = level_of(xp)
                av = await self.avatar_bytes(member)
                png = await asyncio.to_thread(rank_card, member.display_name, av, lv, rank, into, need, xp)
                file = discord.File(io.BytesIO(png), filename="level.png")
            except Exception:
                log.exception("Level-up card failed")
        try:
            if file:
                await channel.send(text, file=file, allowed_mentions=discord.AllowedMentions(users=[member]))
            else:
                await channel.send(text, allowed_mentions=discord.AllowedMentions(users=[member]))
        except discord.HTTPException:
            pass

    async def sync_roles(self, member: discord.Member, level: int, c: Optional[dict] = None):
        """Gives every reward role up to their level (or only the highest one if stacking is off)."""
        c = c or self.conf(member.guild.id)
        earned = sorted(lv for lv in c["rewards"] if lv <= level)
        if not earned:
            return
        keep = earned if c["stack"] else earned[-1:]
        give = [member.guild.get_role(int(c["rewards"][lv])) for lv in keep]
        take = [] if c["stack"] else [member.guild.get_role(int(c["rewards"][lv])) for lv in earned[:-1]]
        give = [r for r in give if r and r not in member.roles and r < member.guild.me.top_role]
        take = [r for r in take if r and r in member.roles and r < member.guild.me.top_role]
        try:
            if give:
                await member.add_roles(*give, reason=f"Azi: level {level}")
            if take:
                await member.remove_roles(*take, reason=f"Azi: level {level}")
        except discord.HTTPException:
            pass

    # ---------- reading ----------
    @staticmethod
    def stats(guild_id: int, user_id: int) -> Tuple[int, int]:
        """(total xp, rank) for a member."""
        row = db.execute("SELECT xp FROM levels WHERE guild_id=? AND user_id=?", (guild_id, user_id)).fetchone()
        xp = row["xp"] if row else 0
        rank = db.execute("SELECT COUNT(*) FROM levels WHERE guild_id=? AND xp>?", (guild_id, xp)).fetchone()[0] + 1
        return xp, rank

    @staticmethod
    def top(guild_id: int, limit: int = 10, offset: int = 0):
        return db.execute("SELECT user_id, xp, messages FROM levels WHERE guild_id=? AND xp>0 ORDER BY xp DESC "
                          "LIMIT ? OFFSET ?", (guild_id, limit, offset)).fetchall()

    async def avatar_bytes(self, member: discord.abc.User) -> Optional[bytes]:
        try:
            async with self.http.get(member.display_avatar.replace(size=256, format="png").url,
                                     timeout=aiohttp.ClientTimeout(total=10)) as r:
                return await r.read() if r.status == 200 else None
        except Exception:
            return None

    @commands.command(aliases=["level", "lvl", "xp"], help="Shows your (or someone's) rank card", usage="[member]")
    @commands.guild_only()
    async def rank(self, ctx: commands.Context, member: discord.Member = None):
        member = member or ctx.author
        if member.bot:
            return await ctx.send(embed=embed("Bots don't have levels."))
        xp, rank = self.stats(ctx.guild.id, member.id)
        level, into, need = level_of(xp)
        if Image is None:
            return await ctx.send(embed=embed(f"Level **{level}** · rank **#{rank}** · {into}/{need} XP",
                                              title=member.display_name))
        av = await self.avatar_bytes(member)
        png = await asyncio.to_thread(rank_card, member.display_name, av, level, rank, into, need, xp)
        await ctx.send(file=discord.File(io.BytesIO(png), filename="rank.png"))

    @commands.command(name="top", aliases=["leaderboard", "lb", "levels"], help="Shows the top 10 by level",
                      usage="[page]")
    @commands.guild_only()
    async def top_cmd(self, ctx: commands.Context, page: int = 1):
        page = max(1, page)
        rows = self.top(ctx.guild.id, 10, (page - 1) * 10)
        if not rows:
            return await ctx.send(embed=embed("Nobody has XP yet." if page == 1 else "That page is empty."))
        lines = []
        for i, r in enumerate(rows, start=(page - 1) * 10 + 1):
            m = ctx.guild.get_member(r["user_id"])
            name = discord.utils.escape_markdown(m.display_name) if m else f"<@{r['user_id']}>"
            lines.append(f"`#{i:>2}` **{name}** · level {level_of(r['xp'])[0]} · {short(r['xp'])} XP")
        e = discord.Embed(title=f"{ctx.guild.name} leaderboard", description="\n".join(lines), color=COLOR)
        e.set_footer(text=f"Page {page} · {ctx.clean_prefix}top {page + 1} for more")
        await ctx.send(embed=e)

    @commands.command(name="setlevel", help="Sets someone's level (admins)", usage="<member> <level>")
    @commands.guild_only()
    @commands.has_permissions(administrator=True)
    async def setlevel(self, ctx: commands.Context, member: discord.Member, level: int):
        level = max(0, min(500, level))
        self.import_xp(ctx.guild.id, {member.id: total_xp_for(level)}, overwrite=True)
        await self.sync_roles(member, level)
        await ctx.send(embed=embed(f"{member.mention} is now level **{level}**."))

    # ---------- import ----------
    @staticmethod
    def import_xp(guild_id: int, xp_by_user: Dict[int, int], overwrite: bool) -> int:
        for uid, xp in xp_by_user.items():
            if overwrite:
                db.execute("INSERT INTO levels (guild_id, user_id, xp) VALUES (?,?,?) "
                           "ON CONFLICT(guild_id, user_id) DO UPDATE SET xp=excluded.xp", (guild_id, uid, max(0, xp)))
            else:  # keep whichever is higher
                db.execute("INSERT INTO levels (guild_id, user_id, xp) VALUES (?,?,?) "
                           "ON CONFLICT(guild_id, user_id) DO UPDATE SET xp=MAX(xp, excluded.xp)",
                           (guild_id, uid, max(0, xp)))
        db.commit()
        return len(xp_by_user)

    async def sync_all_roles(self, guild: discord.Guild):
        c = self.conf(guild.id)
        if not c["rewards"]:
            return
        for r in db.execute("SELECT user_id, xp FROM levels WHERE guild_id=?", (guild.id,)).fetchall():
            m = guild.get_member(r["user_id"])
            if m:
                await self.sync_roles(m, level_of(r["xp"])[0], c)
                await asyncio.sleep(0.5)


async def setup(bot: commands.Bot):
    await bot.add_cog(Leveling(bot))
