"""Web dashboard: runs inside the bot (aiohttp), log in with Discord.

Every page is a "section" that needs a Discord permission (e.g. Cases needs Timeout Members).
Admins can also grant whole sections to extra roles on the Access page. Configure with .env:
DASHBOARD_URL=https://dash.example.com, DISCORD_CLIENT_SECRET=..., DASHBOARD_PORT=8080."""
import asyncio
import html
import io
import re
import json
import logging
import os
import platform
import secrets
import shutil
import subprocess
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional
from urllib.parse import urlencode

import aiohttp
import discord
from aiohttp import web
from discord.ext import commands, tasks

from modules._db import bump_stat, db, get_setting, module_enabled, now, save_transcript
from modules._dash_style import ACCENT, CSS, NEUTRAL
from modules._util import embed, fmt_duration

log = logging.getLogger("dashboard")

DASH_URL = os.getenv("DASHBOARD_URL", "").rstrip("/")
CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET", "")
HOST = os.getenv("DASHBOARD_HOST", "127.0.0.1")
PORT = int(os.getenv("DASHBOARD_PORT", "8080"))
API = "https://discord.com/api/v10"
SESSION_DAYS = 7
ALWAYS_ON = {"Utility", "Dashboard"}  # can't be switched off
BRAND = {"avatar": None}  # Azi's own avatar, filled in once the bot is ready

db.executescript(
    """
    CREATE TABLE IF NOT EXISTS dash_sessions (
        token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, name TEXT NOT NULL, avatar TEXT,
        csrf TEXT NOT NULL, expires INTEGER NOT NULL);
    """
)
db.commit()

# key, label, Discord permission needed, short description
SECTIONS = [
    ("general", "General", "manage_guild", "Prefix and which modules are on"),
    ("logging", "Logging", "manage_guild", "Where logs go"),
    ("welcome", "Welcome", "manage_roles", "Welcome message and autorole"),
    ("jail", "Jail", "moderate_members", "Jail role and channel"),
    ("tickets", "Tickets", "moderate_members", "Ticket category, panel and logs"),
    ("agent", "Agent", "manage_guild", "Talking to Azi and letting her manage the server"),
    ("skill", "Skill ranks", "manage_guild", "TKA ranks: Telekinesis from the game, Dimension from trainers"),
    ("levels", "Levels", "manage_guild", "XP for chatting, rank cards, level roles and the Arcane import"),
    ("counting", "Counting", "manage_guild", "A channel where everyone counts up together"),
    ("activity", "Activity check", "manage_guild", "Who's still around: react within 48 hours, live list of who did"),
    ("embeds", "Embeds", "manage_messages", "Post or edit custom embeds as Azi"),
    ("polls", "Polls", "manage_guild", "Polls Azi sends to everyone's DMs, voted with reactions"),
    ("memory", "Memory", "manage_guild", "What Azi remembers about this server and its people"),
    ("voice", "Voice", "manage_guild", "Azi joins calls, says who joined and talks with people"),
    ("cases", "Cases", "moderate_members", "Every moderation action"),
    ("warnings", "Warnings", "moderate_members", "All warnings"),
    ("transcripts", "Transcripts", "moderate_members", "Jail and ticket conversations"),
    ("stats", "Stats", "view_audit_log", "Activity over the last 30 days"),
    ("status", "Bot", "manage_guild", "Uptime, version, machine"),
    ("access", "Access", "administrator", "Which roles can open which section"),
]
SECTION = {s[0]: s for s in SECTIONS}
ACTION_NAMES = {"warn": "Warn", "kick": "Kick", "ban": "Ban", "tempban": "Tempban", "unban": "Unban",
                "softban": "Softban", "mute": "Mute", "unmute": "Unmute", "jail": "Jail", "unjail": "Unjail"}
esc = html.escape
TRANSCRIPT_FILE = re.compile(r"^(jail-\d+|feedback-\d+)\.txt$")
MENTION = re.compile(r"<@!?(\d+)>")


def guild_of(args) -> Optional[int]:
    """Finds which server an event belongs to, whatever its arguments look like."""
    for a in args:
        if isinstance(a, discord.Guild):
            return a.id
        g = getattr(a, "guild", None)
        if isinstance(g, discord.Guild):
            return g.id
        gid = getattr(a, "guild_id", None)
        if isinstance(gid, int):
            return gid
    return None


def save_settings(guild_id: int, updates: dict) -> None:
    """Writes several settings at once; None removes a key so the bot falls back to its default."""
    row = db.execute("SELECT data FROM settings WHERE guild_id=?", (guild_id,)).fetchone()
    data = json.loads(row["data"]) if row else {}
    for k, v in updates.items():
        if v is None:
            data.pop(k, None)
        else:
            data[k] = v
    db.execute("INSERT INTO settings (guild_id, data) VALUES (?, ?) "
               "ON CONFLICT(guild_id) DO UPDATE SET data=excluded.data", (guild_id, json.dumps(data)))
    db.commit()


def perm_label(perm: str) -> str:
    return perm.replace("_", " ").title()


# ======================================================================= HTML


LOCAL_TIME_JS = """<script>
document.querySelectorAll('[data-ts]').forEach(e=>{const d=new Date(+e.dataset.ts*1000);
e.textContent=d.toLocaleString([], {year:'numeric',month:'short',day:'numeric',hour:'2-digit',minute:'2-digit'})});
</script>"""


def when(ts: Optional[int]) -> str:
    if not ts:
        return "-"
    fallback = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return f'<span data-ts="{int(ts)}">{fallback}</span>'


def avatar_tag(cls: str) -> str:
    url = BRAND["avatar"]
    return f'<img class="{cls}" src="{esc(url)}" alt="">' if url else f'<div class="{cls} av"></div>'


def layout(title: str, body: str, user=None, guild: Optional[discord.Guild] = None, sections=(), active="") -> str:
    side = ""
    if guild is not None:
        icon = (f'<img src="{esc(guild.icon.url)}" alt="">' if guild.icon
                else f'<div class="gicon">{esc(guild.name[:1])}</div>')
        links = "".join(
            f'<a class="nav{" on" if key == active else ""}" href="/g/{guild.id}/{key}">{esc(SECTION[key][1])}</a>'
            for key in sections)
        side = (f'<nav class="side"><a class="brand" href="/">{avatar_tag("")}azi</a>'
                f'<div class="state"><span class="live"></span>online</div>'
                f'<div class="guild">{icon}<div><b>{esc(guild.name)}</b><small class="note">{guild.member_count:,} members</small></div></div>'
                f'<a class="nav{" on" if active == "home" else ""}" href="/g/{guild.id}">Overview</a>'
                f'<div class="lbl">Sections</div>{links}'
                f'<div class="foot"><a class="nav" href="/">Servers</a><a class="nav" href="/logout">Log out'
                f'{" " + esc(user["name"]) if user else ""}</a></div></nav>')
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
            f'content="width=device-width,initial-scale=1"><title>{esc(title)} · azi</title>'
            f'<style>{CSS}</style></head><body><div class="wrap">{side}<main>{body}</main></div>{LOCAL_TIME_JS}</body></html>')


def bar_chart(days: List[str], series: List[tuple], height: int = 170, w: int = 760) -> str:
    """Grouped bar chart as inline SVG. series = [(label, color, [values])]."""
    n, k = len(days), max(1, len(series))
    top = max([1] + [v for _, _, vals in series for v in vals])
    pad = 30
    slot = (w - pad) / max(1, n)
    bw = max(2.0, slot * 0.75 / k)
    bars = []
    for si, (_, color, vals) in enumerate(series):
        for i, v in enumerate(vals):
            h = (v / top) * (height - 24)
            x = pad + i * slot + si * bw + slot * 0.125
            bars.append(f'<rect x="{x:.1f}" y="{height - h:.1f}" width="{bw:.1f}" height="{h:.1f}" rx="2" '
                        f'fill="{color}"><title>{esc(days[i])}: {v}</title></rect>')
    grid = "".join(f'<line x1="{pad}" x2="{w}" y1="{y:.0f}" y2="{y:.0f}" stroke="rgba(220,228,255,.06)"/>'
                   f'<text x="0" y="{y + 4:.0f}" fill="#767c89" font-size="10" font-family="ui-monospace,monospace">{val}</text>'
                   for y, val in ((height, 0), (height - (height - 24) / 2, round(top / 2)), (24, top)))
    labels = "".join(f'<text x="{pad + i * slot + slot / 2:.1f}" y="{height + 14}" fill="#767c89" font-size="10" font-family="ui-monospace,monospace" '
                     f'text-anchor="middle">{esc(days[i][5:])}</text>' for i in range(0, n, max(1, n // (8 if w > 500 else 4))))
    legend = "".join(f'<span><i style="background:{c}"></i>{esc(lbl)}</span>' for lbl, c, _ in series)
    return (f'<div class="legend">{legend}</div><svg viewBox="0 0 {w} {height + 20}" width="100%" '
            f'role="img">{grid}{"".join(bars)}{labels}</svg>')


# ======================================================================= cog

class Dashboard(commands.Cog, name="Dashboard"):
    """The web dashboard and server-wide module switches."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.started = time.time()
        self.runner: Optional[web.AppRunner] = None
        self.message_counts: Dict[int, int] = defaultdict(int)
        self.embed_drafts: Dict[tuple, dict] = {}  # (guild, user) -> last embed form, so nothing is lost

    async def cog_load(self):
        self.bot.add_check(self.module_check)
        self.flush_counts.start()
        app = web.Application(client_max_size=10 * 1024 * 1024)
        app.add_routes([
            web.get("/", self.home), web.get("/login", self.login), web.get("/callback", self.callback),
            web.get("/logout", self.logout), web.get("/g/{gid}", self.overview),
            web.get("/g/{gid}/cases", self.cases), web.post("/g/{gid}/cases/{num}/reason", self.case_reason),
            web.post("/g/{gid}/cases/{num}/delete", self.case_delete),
            web.get("/g/{gid}/warnings", self.warnings), web.post("/g/{gid}/warnings/{wid}/delete", self.warning_delete),
            web.get("/g/{gid}/transcripts", self.transcripts), web.get("/g/{gid}/transcripts/{tid}", self.transcript),
            web.get("/g/{gid}/stats", self.stats), web.get("/g/{gid}/status", self.status),
            web.post("/g/{gid}/status/restart", self.restart),
            web.post("/api/roblox/{action}", self.roblox_api),
            web.get("/g/{gid}/{section}", self.settings_page), web.post("/g/{gid}/{section}", self.settings_save),
        ])
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        try:
            await web.TCPSite(self.runner, HOST, PORT).start()
            log.info("Dashboard on http://%s:%s (public: %s)", HOST, PORT, DASH_URL or "not configured")
        except OSError:
            log.exception("Dashboard couldn't start on port %s", PORT)

    async def cog_unload(self):
        self.bot.remove_check(self.module_check)
        self.flush_counts.cancel()
        if self.runner:
            await self.runner.cleanup()

    # ---------- module switches + message counter ----------
    async def module_check(self, ctx: commands.Context) -> bool:
        cog = ctx.command.cog_name if ctx.command else None
        if ctx.guild and cog and cog not in ALWAYS_ON and not module_enabled(ctx.guild.id, cog):
            await ctx.send(embed=embed(f"The {cog} module is turned off on this server."))
            err = commands.CheckFailure("module off")
            err.handled = True
            raise err
        return True

    @commands.Cog.listener()
    async def on_ready(self):
        BRAND["avatar"] = self.bot.user.display_avatar.replace(size=256).url
        self.gate_listeners()

    def gate_listeners(self):
        """Switched-off modules also stop reacting to events (joins, deleted messages, ...)."""
        for cog_name, cog in list(self.bot.cogs.items()):
            if cog_name in ALWAYS_ON or getattr(cog, "_dash_gated", False):
                continue
            for event, func in cog.get_listeners():
                self.bot.remove_listener(func, event)

                async def gated(*args, _func=func, _cog=cog_name, **kwargs):
                    gid = guild_of(args)
                    if gid is not None and not module_enabled(gid, _cog):
                        return
                    return await _func(*args, **kwargs)

                self.bot.add_listener(gated, event)
            cog._dash_gated = True

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        bump_stat(member.guild.id, "joins")

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        bump_stat(member.guild.id, "leaves")

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild is None:
            return
        if not message.author.bot:
            self.message_counts[message.guild.id] += 1
        elif message.author.id == self.bot.user.id:
            await self.capture_transcript(message)

    async def capture_transcript(self, message: discord.Message):
        """Jail transcripts the bot posts in the logs also get saved for the dashboard (tickets save their own)."""
        for a in message.attachments:
            m = TRANSCRIPT_FILE.match(a.filename)
            if not m:
                continue
            try:
                body = (await a.read()).decode("utf-8", "replace")
            except discord.HTTPException:
                return
            kind = "jail" if a.filename.startswith("jail") else "feedback"
            names = []
            for e in message.embeds:
                for f in e.fields:
                    if f.name in ("People", "Member"):
                        for uid in MENTION.findall(f.value or ""):
                            u = self.bot.get_user(int(uid))
                            names.append(str(u) if u else uid)
            label = "Jail" if kind == "jail" else (message.embeds[0].title.capitalize() if message.embeds and
                                                   message.embeds[0].title else "Feedback")
            title = f"{label} · {', '.join(names)}" if names else label
            save_transcript(message.guild.id, kind, title[:200], body, message.jump_url)
            return

    @tasks.loop(seconds=60)
    async def flush_counts(self):
        counts, self.message_counts = self.message_counts, defaultdict(int)
        for gid, n in counts.items():
            bump_stat(gid, "messages", n)

    # ---------- auth helpers ----------
    def session(self, request: web.Request):
        token = request.cookies.get("dsid")
        if not token:
            return None
        row = db.execute("SELECT * FROM dash_sessions WHERE token=? AND expires>?", (token, now())).fetchone()
        return row

    def can(self, member: Optional[discord.Member], section: str) -> bool:
        if member is None:
            return False
        if member.guild.owner_id == member.id or member.guild_permissions.administrator:
            return True
        if section == "access":
            return False
        if getattr(member.guild_permissions, SECTION[section][2], False):
            return True
        granted = set(get_setting(member.guild.id, "dash_roles", {}).get(section, []))
        return any(r.id in granted for r in member.roles)

    def allowed_sections(self, member) -> List[str]:
        return [key for key, *_ in SECTIONS if self.can(member, key)]

    def context(self, request: web.Request, section: Optional[str]):
        """Session + guild + member, or raises a redirect/403 page."""
        sess = self.session(request)
        if sess is None:
            raise web.HTTPFound("/login")
        try:
            guild = self.bot.get_guild(int(request.match_info["gid"]))
        except ValueError:
            guild = None
        member = guild.get_member(sess["user_id"]) if guild else None
        if guild is None or member is None:
            raise web.HTTPFound("/")
        if section and not self.can(member, section):
            perm = perm_label(SECTION[section][2])
            raise web.HTTPForbidden(text=layout("No access", f'<div class="card err"><h1>No access</h1><p class="sub">'
                                                f'This section needs the <b>{esc(perm)}</b> permission, or a role an '
                                                f'admin gave access to.</p><a class="btn ghost" href="/g/{guild.id}">'
                                                f'Back</a></div>', sess, guild, self.allowed_sections(member)),
                                    content_type="text/html")
        return sess, guild, member

    async def form(self, request: web.Request, sess):
        data = await request.post()
        if not secrets.compare_digest(str(data.get("csrf", "")), sess["csrf"]):
            raise web.HTTPForbidden(text="Bad form token, reload the page and try again.")
        return data

    def page(self, title, body, sess, guild, member, active):
        return web.Response(text=layout(title, body, sess, guild, self.allowed_sections(member), active),
                            content_type="text/html")

    @staticmethod
    def csrf_input(sess) -> str:
        return f'<input type="hidden" name="csrf" value="{esc(sess["csrf"])}">'

    # ---------- login ----------
    async def home(self, request: web.Request):
        sess = self.session(request)
        if sess is None:
            setup_note = "" if (DASH_URL and CLIENT_SECRET) else (
                '<p class="note">Login isn\'t configured yet: run the dashboard setup script on the server.</p>')
            return web.Response(content_type="text/html", text=layout("Log in", (
                f'<div class="center"><div class="hero">{avatar_tag("portrait")}<div><h1>azi</h1>'
                f'<p>Keeps watch over your server. Cases, tickets, jail, settings and stats in one place</p>'
                f'<a class="btn" href="/login">Log in with Discord</a>{setup_note}</div></div></div>')))
        rows = []
        for g in sorted(self.bot.guilds, key=lambda g: g.name.lower()):
            m = g.get_member(sess["user_id"])
            secs = self.allowed_sections(m)
            if not secs:
                continue
            icon = (f'<img src="{esc(g.icon.url)}" alt="">' if g.icon
                    else f'<div class="gicon">{esc(g.name[:1])}</div>')
            rows.append(f'<a href="/g/{g.id}">{icon}<b>{esc(g.name)}</b><small>{g.member_count:,} members · '
                        f'{len(secs)} section{"" if len(secs) == 1 else "s"} for you</small></a>')
        body = (f'<h1>Servers</h1><p class="sub">Signed in as {esc(sess["name"])}</p>'
                f'{"<div class=list>" + "".join(rows) + "</div>" if rows else "<p class=note>No servers where you have dashboard access</p>"}'
                f'<p style="margin-top:32px"><a class="btn ghost" href="/logout">Log out</a></p>')
        return web.Response(text=layout("Servers", body), content_type="text/html")

    async def login(self, request: web.Request):
        if not (DASH_URL and CLIENT_SECRET):
            return web.Response(text="Dashboard login isn't configured yet.", status=503)
        state = secrets.token_urlsafe(16)
        params = urlencode({"client_id": self.bot.application_id, "redirect_uri": f"{DASH_URL}/callback",
                            "response_type": "code", "scope": "identify", "state": state})
        resp = web.HTTPFound(f"https://discord.com/oauth2/authorize?{params}")
        resp.set_cookie("dstate", state, max_age=600, httponly=True, secure=DASH_URL.startswith("https"),
                        samesite="Lax")
        raise resp

    async def callback(self, request: web.Request):
        code, state = request.query.get("code"), request.query.get("state")
        if not code or not state or state != request.cookies.get("dstate"):
            raise web.HTTPFound("/")
        async with aiohttp.ClientSession() as http:
            async with http.post(f"{API}/oauth2/token", data={
                "client_id": str(self.bot.application_id), "client_secret": CLIENT_SECRET,
                "grant_type": "authorization_code", "code": code, "redirect_uri": f"{DASH_URL}/callback",
            }) as r:
                if r.status != 200:
                    log.warning("OAuth token exchange failed: %s %s", r.status, await r.text())
                    return web.Response(text="Discord login failed. Check the client secret and redirect URL.",
                                        status=400)
                token = (await r.json())["access_token"]
            async with http.get(f"{API}/users/@me", headers={"Authorization": f"Bearer {token}"}) as r:
                me = await r.json()
        sid = secrets.token_urlsafe(32)
        avatar = (f"https://cdn.discordapp.com/avatars/{me['id']}/{me['avatar']}.png" if me.get("avatar") else None)
        db.execute("INSERT INTO dash_sessions (token, user_id, name, avatar, csrf, expires) VALUES (?,?,?,?,?,?)",
                   (sid, int(me["id"]), me.get("global_name") or me["username"], avatar,
                    secrets.token_urlsafe(16), now() + SESSION_DAYS * 86400))
        db.execute("DELETE FROM dash_sessions WHERE expires<?", (now(),))
        db.commit()
        resp = web.HTTPFound("/")
        resp.set_cookie("dsid", sid, max_age=SESSION_DAYS * 86400, httponly=True,
                        secure=DASH_URL.startswith("https"), samesite="Lax")
        resp.del_cookie("dstate")
        raise resp

    async def logout(self, request: web.Request):
        token = request.cookies.get("dsid")
        if token:
            db.execute("DELETE FROM dash_sessions WHERE token=?", (token,))
            db.commit()
        resp = web.HTTPFound("/")
        resp.del_cookie("dsid")
        raise resp

    # ---------- overview ----------
    async def overview(self, request: web.Request):
        sess, guild, member = self.context(request, None)
        secs = self.allowed_sections(member)
        if not secs:
            raise web.HTTPFound("/")
        gid = guild.id
        cases = db.execute("SELECT COUNT(*) FROM cases WHERE guild_id=?", (gid,)).fetchone()[0]
        jailed = db.execute("SELECT COUNT(*) FROM jailed WHERE guild_id=?", (gid,)).fetchone()[0]
        try:
            fb = db.execute("SELECT COUNT(*) FROM tickets WHERE guild_id=? AND status='open'", (gid,)).fetchone()[0]
        except Exception:
            fb = 0
        open_tickets, live = fb, '<span class="live"></span>'
        stats = (f'<div class="stats">'
                 f'<div class="stat"><div class="num">{guild.member_count:,}</div><small>Members</small></div>'
                 f'<div class="stat"><div class="num">{cases:,}</div><small>Cases</small></div>'
                 f'<div class="stat"><div class="num">{live if jailed else ""}{jailed}</div><small>In jail</small></div>'
                 f'<div class="stat"><div class="num">{live if open_tickets else ""}{open_tickets}</div><small>Open tickets</small></div></div>')
        rows = "".join(f'<a href="/g/{gid}/{key}"><b>{esc(label)}</b><small>{esc(desc)}</small></a>'
                       for key, label, _, desc in SECTIONS if key in secs)
        body = f'<h1>{esc(guild.name)}</h1><p class="sub">Overview</p>{stats}<h2>Sections</h2><div class="list">{rows}</div>'
        return self.page("Overview", body, sess, guild, member, "home")

    # ---------- settings ----------
    def channel_options(self, guild, selected, kind="text", none_label="(default)"):
        chans = guild.categories if kind == "category" else guild.text_channels
        opts = [f'<option value="">{esc(none_label)}</option>']
        for c in chans:
            label = c.name if kind == "category" else f"#{c.name}"
            sel = " selected" if selected and int(selected) == c.id else ""
            opts.append(f'<option value="{c.id}"{sel}>{esc(label)}</option>')
        return "".join(opts)

    def role_options(self, guild, selected_ids, none_label=None):
        selected_ids = {int(i) for i in (selected_ids or [])}
        opts = [f'<option value="">{esc(none_label)}</option>'] if none_label else []
        for r in reversed(guild.roles):
            if r.is_default() or r.managed:
                continue
            sel = " selected" if r.id in selected_ids else ""
            opts.append(f'<option value="{r.id}"{sel}>{esc(r.name)}</option>')
        return "".join(opts)

    def toggleable_modules(self) -> List[str]:
        return sorted(name for name in self.bot.cogs if name not in ALWAYS_ON)

    def settings_form(self, section: str, guild: discord.Guild, sess) -> str:
        g = lambda key, default=None: get_setting(guild.id, key, default)  # noqa: E731
        if section == "general":
            disabled = set(g("disabled_modules", []))
            mods = "".join(f'<label class="check"><input type="checkbox" name="mod" value="{esc(m)}"'
                           f'{"" if m in disabled else " checked"}> {esc(m)}</label>' for m in self.toggleable_modules())
            return (f'<label>Prefix <small>· 1 to 5 characters</small></label>'
                    f'<input type="text" name="prefix" maxlength="5" value="{esc(g("prefix") or os.getenv("PREFIX", "!"))}">'
                    f'<label>Modules <small>· unticked modules stop working on this server</small></label>{mods}')
        if section == "logging":
            return (f'<label>Log channel <small>· mod actions, server changes, deleted messages</small></label>'
                    f'<select name="log_channel_id">{self.channel_options(guild, g("log_channel_id"), none_label="(not set)")}</select>')
        if section == "welcome":
            from modules.welcome import DEFAULT_TEXT, DEFAULT_TITLE, image_path
            on = " checked" if g("welcome_enabled", True) else ""
            has_image = image_path(guild.id) is not None
            image_note = ('<span class="note">A banner is uploaded.</span> <label class="check" style="display:inline-flex">'
                          '<input type="checkbox" name="remove_image" value="1"> Remove it</label>') if has_image else \
                '<span class="note">No banner yet.</span>'
            return (f'<label class="check"><input type="checkbox" name="welcome_enabled" value="1"{on}> Send welcome messages</label>'
                    f'<div class="row"><div><label>Welcome channel</label><select name="welcome_channel_id">'
                    f'{self.channel_options(guild, g("welcome_channel_id"), none_label="(not set)")}</select></div>'
                    f'<div><label>Rules channel</label><select name="rules_channel_id">'
                    f'{self.channel_options(guild, g("rules_channel_id"), none_label="(server rules channel)")}</select></div></div>'
                    f'<label>Message above the box <small>\u00b7 e.g. **WELCOME {{user}}** \u00b7 {{user}} pings them</small></label>'
                    f'<input type="text" name="welcome_content" maxlength="500" value="{esc(g("welcome_content") or "{user}")}">'
                    f'<label>Title</label><input type="text" name="welcome_title" maxlength="256" '
                    f'value="{esc(g("welcome_title") or DEFAULT_TITLE)}">'
                    f'<label>Message <small>· {{user}} {{name}} {{server}} {{count}} {{rules}} · Discord '
                    f'formatting works: **bold**, __underline__, # big heading, emojis</small></label>'
                    f'<textarea name="welcome_text" rows="4" maxlength="2000">{esc(g("welcome_text") or DEFAULT_TEXT)}</textarea>'
                    f'<div class="row"><div style="flex:0 0 160px"><label>Stripe color</label><input type="color" '
                    f'name="welcome_color" value="{esc(g("welcome_color") or "#3a6ff8")}" style="width:100%;height:36px;'
                    f'background:none;border:1px solid var(--line2);border-radius:8px"></div><div>'
                    f'<label class="check"><input type="checkbox" name="welcome_thumbnail" value="1"'
                    f'{" checked" if g("welcome_thumbnail", True) else ""}> Their avatar in the corner</label>'
                    f'<label class="check"><input type="checkbox" name="welcome_footer" value="1"'
                    f'{" checked" if g("welcome_footer", True) else ""}> User ID and time at the bottom</label></div></div>'
                    f'<label>Banner image <small>· PNG, JPG, GIF or WebP, up to 8 MB</small></label>'
                    f'<input type="file" name="welcome_image" accept="image/png,image/jpeg,image/gif,image/webp"> {image_note}'
                    f'<label>Autoroles <small>· given to everyone who joins · ctrl/cmd-click for several</small></label>'
                    f'<select name="autorole_ids" multiple>{self.role_options(guild, g("autorole_ids", []))}</select>')
        if section == "jail":
            return (f'<div class="row"><div><label>Jail role</label><select name="jail_role_id">'
                    f'{self.role_options(guild, [g("jail_role_id")] if g("jail_role_id") else [], none_label="(not set)")}'
                    f'</select></div><div><label>Jail channel</label><select name="jail_channel_id">'
                    f'{self.channel_options(guild, g("jail_channel_id"), none_label="(not set)")}</select></div></div>'
                    f'<p class="note">When you save, Azi hides every channel from the jail role and opens the '
                    f'jail channel for it. The role has to be below Azi\'s own role.</p>')
        if section == "tickets":
            return (f'<label>Ticket category <small>· a private staff channel opens here for every ticket</small></label>'
                    f'<select name="feedback_category_id">{self.channel_options(guild, g("feedback_category_id"), "category", "(not set)")}</select>'
                    f'<label>Panel channel <small>· where the Open ticket button lives</small></label>'
                    f'<select name="ticket_panel_channel_id">{self.channel_options(guild, g("ticket_panel_channel_id"), none_label="(not set)")}</select>'
                    f'<div class="row"><div><label>Transcript log</label><select name="feedback_log_channel_id">'
                    f'{self.channel_options(guild, g("feedback_log_channel_id"), none_label="(not set)")}</select></div>'
                    f'<div><label>Media log</label><select name="feedback_media_channel_id">'
                    f'{self.channel_options(guild, g("feedback_media_channel_id"), none_label="(not set)")}</select></div></div>'
                    f'<label class="check"><input type="checkbox" name="post_panel" value="1"> Post or refresh the panel when saving</label>')
        if section == "agent":
            from modules import _ai
            on = " checked" if g("agent_enabled", False) else ""
            chans = set(g("agent_channel_ids", []) or [])
            opts = "".join(f'<option value="{c.id}"{" selected" if c.id in chans else ""}>#{esc(c.name)}</option>'
                           for c in guild.text_channels)
            key = ('<p class="note"><span class="live"></span>Connected to the AI key from the userbot.</p>' if _ai.API_KEY else
                   '<p class="note">No AI key on the server yet. Put AI_API_KEY in Azi\'s .env, or set up the userbot.</p>')
            return (f'{key}<label class="check"><input type="checkbox" name="agent_enabled" value="1"{on}> '
                    f'Answer when someone writes "azi, ...", mentions her or replies to her</label>'
                    f'<label>Language <small>\u00b7 in chat and in calls</small></label><select name="ai_language">'
                    f'<option value="english"{"" if g("ai_language", "english") == "match" else " selected"}>English only</option>'
                    f'<option value="match"{" selected" if g("ai_language", "english") == "match" else ""}>'
                    f'Same as the person (English or Czech)</option></select>'
                    f'<label>Only in these channels <small>· none selected means everywhere</small></label>'
                    f'<select name="agent_channel_ids" multiple>{opts}</select>'
                    f'<p class="note">She can create, edit and lock channels, manage roles, time people out and post '
                    f'messages, but only what the person asking is allowed to do. Deleting always needs their button '
                    f'press. Everything she does goes to the log channel.</p>')
        if section == "polls":
            return self.polls_form(guild)
        if section == "embeds":
            return self.embeds_form(guild, sess)
        if section == "activity":
            return self.activity_form(guild)
        if section == "levels":
            return self.levels_form(guild)
        if section == "skill":
            return self.skill_form(guild)
        if section == "counting":
            return self.counting_form(guild)
        if section == "memory":
            rows = db.execute("SELECT * FROM azi_memory WHERE guild_id=? ORDER BY id DESC", (guild.id,)).fetchall() \
                if db.execute("SELECT name FROM sqlite_master WHERE name='azi_memory'").fetchone() else []
            trs = "".join(
                f'<tr><td class="mono">#{r["id"]}</td><td>{esc(r["about"]) or "<span class=note>-</span>"}</td>'
                f'<td>{esc(r["note"])}</td><td>{self.user_label(r["by_id"])}<br>{when(r["created_at"])}</td>'
                f'<td><label class="check" style="margin:0"><input type="checkbox" name="forget" value="{r["id"]}"> '
                f'Forget</label></td></tr>' for r in rows)
            return (f'<p class="note">Azi saves notes when someone asks her to remember something or when she learns '
                    f'something worth keeping. She reads them before every answer, in chat and in calls.</p>'
                    f'<div class="row"><div><label>Add a note</label><input type="text" name="note" maxlength="300" '
                    f'placeholder="Kuba prefers being called Jakub"></div><div style="flex:0 0 200px"><label>About</label>'
                    f'<input type="text" name="about" maxlength="60" placeholder="Kuba"></div></div>'
                    f'<div style="overflow:auto;margin-top:16px"><table><tr><th>Note</th><th>About</th><th>What</th>'
                    f'<th>Saved by</th><th></th></tr>{trs or "<tr><td colspan=5 class=note>Nothing yet</td></tr>"}'
                    f'</table></div>')
        if section == "voice":
            from modules.voice import VOICES
            on = " checked" if g("voice_enabled", False) else ""
            joins = " checked" if g("voice_announce_joins", True) else ""
            leaves = " checked" if g("voice_announce_leaves", False) else ""
            talk = " checked" if g("voice_assistant", False) else ""
            chans = set(g("voice_channel_ids", []) or [])
            opts = "".join(f'<option value="{c.id}"{" selected" if c.id in chans else ""}>{esc(c.name)}</option>'
                           for c in guild.voice_channels)
            current = g("voice_voice", "hannah")
            voices = "".join(f'<option value="{v}"{" selected" if v == current else ""}>{v.title()}'
                             f'{" (sleek)" if v == "hannah" else ""}</option>' for v in VOICES)
            return (f'<label class="check"><input type="checkbox" name="voice_enabled" value="1"{on}> '
                    f'Join voice channels when people are in them</label>'
                    f'<label class="check"><input type="checkbox" name="voice_announce_joins" value="1"{joins}> Say who joined</label>'
                    f'<label class="check"><input type="checkbox" name="voice_announce_leaves" value="1"{leaves}> Say who left</label>'
                    f'<label class="check"><input type="checkbox" name="voice_assistant" value="1"{talk}> Talk with people: '
                    f'listen for "Azi" in the call and answer, like the userbot</label>'
                    f'<label>Voice channels <small>· none selected means all of them</small></label>'
                    f'<select name="voice_channel_ids" multiple>{opts}</select>'
                    f'<label>Voice</label><select name="voice_voice">{voices}</select>'
                    f'<p class="note">Azi needs Connect and Speak in those channels. She leaves 5 seconds after '
                    f'the last person does. When she listens, speech goes to Whisper on Groq to be understood; '
                    f'nothing is recorded or saved, and she says so in the call chat. Type !voicecheck if '
                    f'something doesn\'t work.</p>')
        if section == "access":
            grants = g("dash_roles", {})
            rows = []
            for key, label, perm, desc in SECTIONS:
                if key == "access":
                    continue
                rows.append(f'<label>{esc(label)} <small>· always open to people with {esc(perm_label(perm))}</small></label>'
                            f'<select name="grant_{key}" multiple>{self.role_options(guild, grants.get(key, []))}</select>')
            return ('<p class="note">Give extra roles access to single sections. Admins always see everything.</p>'
                    + "".join(rows))
        return ""

    async def roblox_api(self, request: web.Request) -> web.Response:
        """Called by the Roblox game's server (HttpService), never by players."""
        sk = self.bot.get_cog("Skill")
        if sk is None:
            return web.json_response({"error": "the Skill module is turned off"}, status=503)
        try:
            data = await request.json()
            if not isinstance(data, dict):
                raise ValueError
        except Exception:
            return web.json_response({"error": "send JSON"}, status=400)
        from modules.skill import ApiError
        try:
            gid = int(data.get("guild_id", 0))
            if gid and not module_enabled(gid, "Skill"):
                return web.json_response({"error": "the Skill module is turned off"}, status=503)
            out = await sk.api(request.match_info["action"], data, request.headers.get("X-Azi-Key", ""))
            return web.json_response(out)
        except ApiError as e:
            return web.json_response({"error": e.message}, status=e.status)
        except (TypeError, ValueError):
            return web.json_response({"error": "bad request"}, status=400)

    def skill_form(self, guild: discord.Guild) -> str:
        sk = self.bot.get_cog("Skill")
        if sk is None:
            return '<p class="note">The Skill module is turned off (General page).</p>'
        g = lambda key, default=None: get_setting(guild.id, key, default)  # noqa: E731
        key = sk.api_key(guild.id)
        from modules.skill import rank_start, rank_step
        step = rank_step(guild.id)
        chosen = [int(x) for x in (g("sk_rank_roles", []) or [])][:12]
        slots = chosen + [None] * max(2, 8 - len(chosen))  # always room for 8 ranks

        def rank_label(i):
            if i == 0:
                return f"Rank 1, the lowest <small>\u00b7 below {rank_start(1, step)}</small>"
            return f"Rank {i + 1} <small>\u00b7 from {rank_start(i, step)}</small>"

        tier_rows = "".join(
            f'<label>{rank_label(i)}</label><select name="rank_role">'
            f'{self.role_options(guild, [r] if r else [], none_label="(no role)")}</select>'
            for i, r in enumerate(slots))
        rows = db.execute("SELECT s.discord_id, s.tk_rating, s.tk_games, s.tk_placed, s.tk_wins, s.tk_losses, s.dim_grade, "
                          "l.roblox_name FROM skill s LEFT JOIN roblox_links l ON l.guild_id=s.guild_id AND "
                          "l.discord_id=s.discord_id WHERE s.guild_id=? ORDER BY (s.tk_games>0 OR s.tk_placed=1) DESC, "
                          "s.tk_rating DESC LIMIT 50", (guild.id,)).fetchall()
        board = "".join(
            f'<tr><td>{self.user_label(r["discord_id"])}</td><td class="mono">{esc(r["roblox_name"] or "not linked")}</td>'
            f'<td class="mono">{round(r["tk_rating"]) if (r["tk_games"] or r["tk_placed"]) else "-"}</td>'
            f'<td class="mono">{r["tk_wins"]}W {r["tk_losses"]}L</td>'
            f'<td class="mono">{str(r["dim_grade"]) + "/10" if r["dim_grade"] is not None else "-"}</td></tr>'
            for r in rows)
        endpoint = (DASH_URL or "https://your-dashboard") + "/api/roblox"
        return (f'<h2>The game</h2>'
                f'<p class="note">Put these in the game\'s server script (ServerScriptService), never in a LocalScript. '
                f'Players can\'t see server scripts, so nobody can fake results.</p>'
                f'<label>Endpoint</label><input type="text" value="{esc(endpoint)}" readonly>'
                f'<label>Server ID</label><input type="text" value="{guild.id}" readonly>'
                f'<label>API key</label><input type="text" value="{esc(key)}" readonly class="mono">'
                f'<label class="check"><input type="checkbox" name="new_key" value="1"> Make a new key '
                f'<small class="note">(the old one stops working, so update the game too)</small></label>'
                f'<h2>Trainers</h2>'
                f'<label>Trainer roles <small>\u00b7 can grade Dimension with !grade</small></label>'
                f'<select name="sk_trainer_roles" multiple>{self.role_options(guild, g("sk_trainer_roles", []))}</select>'
                f'<h2>Rank roles</h2>'
                f'<p class="note">Pick your ranks from the lowest to the highest. Azi spaces them evenly, every rank is '
                f'the same number of points wide. The placement test puts people between 600 and 1500, then ranked 1v1s '
                f'move them up and down. Each person holds only their current rank.</p>'
                f'<label>Points per rank <small>\u00b7 150 fits 6 ranks over the placement range</small></label>'
                f'<input type="text" name="sk_rank_step" value="{step}">'
                f'{tier_rows}'
                f'<label>Unranked role <small>\u00b7 linked but no placement yet, swapped for their rank after it</small></label>'
                f'<select name="sk_unranked_role">{self.role_options(guild, [g("sk_unranked_role")] if g("sk_unranked_role") else [], none_label="(none)")}</select>'
                f'<label>Live ranks channel</label><select name="sk_live_channel">'
                f'{self.channel_options(guild, g("sk_live_channel"), none_label="(off)")}</select>'
                f'<h2>Members</h2><div class="card" style="overflow:auto;background:var(--bg)"><table><tr><th>Member</th>'
                f'<th>Roblox</th><th>Telekinesis</th><th>Ranked</th><th>Dimension</th></tr>'
                f'{board or "<tr><td colspan=5 class=note>Nobody is linked yet</td></tr>"}</table></div>')

    def skill_save(self, guild: discord.Guild, data) -> str:
        sk = self.bot.get_cog("Skill")
        if sk is None:
            return "The Skill module is turned off."
        ranks = []
        for r in data.getall("rank_role", []):
            if str(r).isdigit() and guild.get_role(int(r)) and int(r) not in ranks:
                ranks.append(int(r))
        try:
            step = max(25, min(1000, int(str(data.get("sk_rank_step", "150")).strip())))
        except ValueError:
            step = 150
        ch = str(data.get("sk_live_channel", ""))
        live = int(ch) if ch.isdigit() and isinstance(guild.get_channel(int(ch)), discord.TextChannel) else None
        if live != get_setting(guild.id, "sk_live_channel"):
            save_settings(guild.id, {"sk_live_message": None})
        save_settings(guild.id, {
            "sk_trainer_roles": [int(v) for v in data.getall("sk_trainer_roles", []) if v.isdigit() and guild.get_role(int(v))],
            "sk_rank_roles": ranks, "sk_rank_step": step, "sk_tiers": None, "sk_live_channel": live,
            "sk_unranked_role": int(ur) if (ur := str(data.get("sk_unranked_role", ""))).isdigit() and guild.get_role(int(ur)) else None})
        sk.dirty.add(guild.id)
        for r in db.execute("SELECT discord_id FROM skill WHERE guild_id=?", (guild.id,)).fetchall():
            asyncio.create_task(sk.sync_tier(guild.id, r["discord_id"]))
        if data.get("new_key") == "1":
            sk.api_key(guild.id, regenerate=True)
            return "Saved. There's a new API key: put it in the game."
        return "Saved."

    def levels_form(self, guild: discord.Guild) -> str:
        lv = self.bot.get_cog("Leveling")
        if lv is None:
            return '<p class="note">The Leveling module is turned off (General page).</p>'
        from modules.leveling import level_of, short
        c = lv.conf(guild.id)
        on = " checked" if c["enabled"] else ""
        ann = c["channel"]
        ann_opts = (f'<option value=""{"" if ann else " selected"}>(the channel they leveled up in)</option>'
                    f'<option value="off"{" selected" if ann == "off" else ""}>(don\'t announce)</option>'
                    + "".join(f'<option value="{ch.id}"{" selected" if ann == ch.id else ""}>#{esc(ch.name)}</option>'
                              for ch in guild.text_channels))
        no_ch = "".join(f'<option value="{ch.id}"{" selected" if ch.id in c["no_xp_channels"] else ""}>'
                        f'{"#" if isinstance(ch, discord.TextChannel) else "[category] "}{esc(ch.name)}</option>'
                        for ch in [*guild.categories, *guild.text_channels])
        rewards = sorted(c["rewards"].items())[:15] + [(None, None)] * 5
        reward_rows = "".join(
            f'<div class="row" style="margin-bottom:8px"><div style="flex:0 0 120px"><input type="text" name="reward_level" '
            f'placeholder="level" value="{lvl if lvl is not None else ""}"></div><div><select name="reward_role">'
            f'{self.role_options(guild, [role] if role else [], none_label="(no role)")}</select></div></div>'
            for lvl, role in rewards)
        board = "".join(
            f'<tr><td class="mono">#{i}</td><td>{self.user_label(r["user_id"])}</td><td>{level_of(r["xp"])[0]}</td>'
            f'<td class="mono">{short(r["xp"])}</td><td class="mono">{r["messages"]}</td></tr>'
            for i, r in enumerate(lv.top(guild.id, 25), start=1))
        return (f'<label class="check"><input type="checkbox" name="lvl_enabled" value="1"{on}> Give XP for chatting</label>'
                f'<div class="row"><div><label>XP per message <small>\u00b7 random between</small></label>'
                f'<div class="row"><input type="text" name="lvl_min" value="{c["min"]}"><input type="text" name="lvl_max" value="{c["max"]}"></div></div>'
                f'<div><label>Cooldown <small>\u00b7 seconds between messages that count</small></label>'
                f'<input type="text" name="lvl_cooldown" value="{c["cooldown"]}"></div></div>'
                f'<p class="note">15 to 25 XP with a 60 second cooldown is the same as Arcane and MEE6.</p>'
                f'<label>Level-up message</label><select name="lvl_channel_id">{ann_opts}</select>'
                f'<input type="text" name="lvl_message" maxlength="500" value="{esc(c["message"])}" style="margin-top:8px">'
                f'<p class="note">{{user}} pings them, {{name}} is their name, {{level}} is the new level.</p>'
                f'<label>No XP in <small>\u00b7 channels or whole categories</small></label>'
                f'<select name="lvl_no_xp_channels" multiple>{no_ch}</select>'
                f'<label>No XP for these roles</label>'
                f'<select name="lvl_no_xp_roles" multiple>{self.role_options(guild, c["no_xp_roles"])}</select>'
                f'<label>Level roles</label>{reward_rows}'
                f'<label class="check"><input type="checkbox" name="lvl_stack" value="1"{" checked" if c["stack"] else ""}> '
                f'Keep the lower level roles too <small class="note">(untick: only the highest one)</small></label>'
                f'<h2>Import levels</h2>'
                f'<p class="note">From Arcane: open your server\'s Arcane leaderboard in Chrome on a computer, press F12, '
                f'open the Network tab, reload the page, type <span class="mono">leaderboard</span> in the filter box, click '
                f'the request that shows up, open Response, select everything and copy it here. Scroll the leaderboard to '
                f'the bottom first so it loads everyone, and paste each response if there are several.</p>'
                f'<p class="note">Or one member per line: <span class="mono">user ID or name, level</span> '
                f'(or <span class="mono">, 12345 xp</span>).</p>'
                f'<textarea name="import" rows="6" placeholder="[{{&quot;id&quot;: &quot;123...&quot;, &quot;level&quot;: 25}}]'
                f'&#10;Nextrix, 25&#10;578263492629626922, 41000 xp"></textarea>'
                f'<label class="check"><input type="checkbox" name="import_overwrite" value="1"> Replace XP people already '
                f'have in Azi <small class="note">(otherwise the higher one wins)</small></label>'
                f'<h2>Leaderboard</h2><div class="card" style="overflow:auto;background:var(--bg)"><table><tr><th>Rank</th>'
                f'<th>Member</th><th>Level</th><th>XP</th><th>Messages</th></tr>'
                f'{board or "<tr><td colspan=5 class=note>Nobody has XP yet</td></tr>"}</table></div>')

    async def levels_save(self, guild: discord.Guild, data) -> str:
        lv = self.bot.get_cog("Leveling")
        if lv is None:
            return "The Leveling module is turned off."
        from modules.leveling import parse_import

        def num(key, default, lo, hi):
            try:
                return max(lo, min(hi, int(str(data.get(key, default)).strip())))
            except ValueError:
                return default

        ann = str(data.get("lvl_channel_id", ""))
        rewards = {}
        for lvl, role in zip(data.getall("reward_level", []), data.getall("reward_role", [])):
            if str(lvl).strip().isdigit() and str(role).isdigit() and guild.get_role(int(role)):
                rewards[str(int(lvl))] = int(role)
        no_ch = [int(v) for v in data.getall("lvl_no_xp_channels", []) if v.isdigit() and guild.get_channel(int(v))]
        save_settings(guild.id, {
            "lvl_enabled": data.get("lvl_enabled") == "1",
            "lvl_min": num("lvl_min", 15, 0, 1000), "lvl_max": num("lvl_max", 25, 0, 1000),
            "lvl_cooldown": num("lvl_cooldown", 60, 0, 3600),
            "lvl_channel_id": "off" if ann == "off" else (int(ann) if ann.isdigit() and guild.get_channel(int(ann)) else None),
            "lvl_message": str(data.get("lvl_message", "")).strip()[:500] or None,
            "lvl_no_xp_channels": no_ch,
            "lvl_no_xp_roles": [int(v) for v in data.getall("lvl_no_xp_roles", []) if v.isdigit() and guild.get_role(int(v))],
            "lvl_rewards": rewards, "lvl_stack": data.get("lvl_stack") == "1"})
        flash = "Saved."
        text = str(data.get("import", "")).strip()
        if text:
            found, problems = parse_import(text, guild)
            if found:
                lv.import_xp(guild.id, found, overwrite=data.get("import_overwrite") == "1")
                asyncio.create_task(lv.sync_all_roles(guild))
                flash = f"Saved. Imported {len(found)} member(s)" + (", giving out level roles in the background." if rewards else ".")
            if problems:
                flash += " " + " ".join(problems[:5]) + (f" (and {len(problems) - 5} more)" if len(problems) > 5 else "")
        elif rewards:
            asyncio.create_task(lv.sync_all_roles(guild))
        return flash

    def counting_form(self, guild: discord.Guild) -> str:
        if self.bot.get_cog("Counting") is None:
            return '<p class="note">The Counting module is turned off (General page).</p>'
        from modules.counting import state
        g = lambda key, default=None: get_setting(guild.id, key, default)  # noqa: E731
        s = state(guild.id)
        chk = lambda key, default: " checked" if g(key, default) else ""  # noqa: E731
        return (f'<label>Counting channel</label><select name="count_channel_id">'
                f'{self.channel_options(guild, g("count_channel_id"), none_label="(off)")}</select>'
                f'<label class="check"><input type="checkbox" name="count_no_twice" value="1"{chk("count_no_twice", True)}> '
                f'Nobody can count twice in a row</label>'
                f'<label class="check"><input type="checkbox" name="count_reset" value="1"{chk("count_reset", True)}> '
                f'A wrong number starts it again from 1</label>'
                f'<label class="check"><input type="checkbox" name="count_delete_other" value="1"{chk("count_delete_other", False)}> '
                f'Delete messages that aren\'t numbers</label>'
                f'<div class="row"><div><label>Current number <small>\u00b7 change it to fix the count</small></label>'
                f'<input type="text" name="count_current" value="{s["current"]}"></div>'
                f'<div><label>Record</label><input type="text" value="{s["record"]}" disabled></div>'
                f'<div><label>Times it went wrong</label><input type="text" value="{s["fails"]}" disabled></div></div>')

    def counting_save(self, guild: discord.Guild, data) -> str:
        if self.bot.get_cog("Counting") is None:
            return "The Counting module is turned off."
        from modules.counting import state
        ch = str(data.get("count_channel_id", ""))
        save_settings(guild.id, {
            "count_channel_id": int(ch) if ch.isdigit() and isinstance(guild.get_channel(int(ch)), discord.TextChannel) else None,
            "count_no_twice": data.get("count_no_twice") == "1", "count_reset": data.get("count_reset") == "1",
            "count_delete_other": data.get("count_delete_other") == "1"})
        cur = str(data.get("count_current", "")).strip()
        if cur.isdigit() and int(cur) != state(guild.id)["current"]:
            db.execute("UPDATE counting SET current=?, last_user=NULL, last_message=NULL WHERE guild_id=?", (int(cur), guild.id))
            db.commit()
            return f"Saved. The next number is {int(cur) + 1}."
        return "Saved."

    def activity_form(self, guild: discord.Guild) -> str:
        act = self.bot.get_cog("Activity")
        if act is None:
            return '<p class="note">The Activity module is turned off (General page).</p>'
        from modules.activity import DEFAULT_TEXT
        g = lambda key, default=None: get_setting(guild.id, key, default)  # noqa: E731
        pings = ('<option value="">(no ping)</option><option value="everyone">@everyone</option>'
                 + self.role_options(guild, []))
        rows = []
        for c in db.execute("SELECT * FROM activity_checks WHERE guild_id=? ORDER BY id DESC LIMIT 10",
                            (guild.id,)).fetchall():
            reacted, missing = act.split(c)
            total = len(reacted) + len(missing)
            pct = round(len(reacted) / total * 100) if total else 0
            ch = guild.get_channel(c["channel_id"])
            role = guild.get_role(c["role_id"]) if c["role_id"] else None
            state = '<span class="live"></span>open' if c["status"] == "open" else "closed"
            close = (f'<label class="check" style="margin-top:8px"><input type="checkbox" name="close" value="{c["id"]}"> '
                     f'Close it now</label>') if c["status"] == "open" else ""
            missing_names = ", ".join(esc(m.display_name) for m in missing[:60]) + (" ..." if len(missing) > 60 else "")
            rows.append(f'<div class="card" style="background:var(--bg)"><b>#{c["id"]} in #{esc(ch.name if ch else "deleted")}</b>'
                        f'<p class="note" style="margin:4px 0 12px">{state} \u00b7 checks {esc("@" + role.name if role else "everyone")} '
                        f'\u00b7 {"closed" if c["status"] != "open" else "closes"} {when(c["closes_at"])}</p>'
                        f'<div style="display:flex;gap:12px;align-items:center"><div style="flex:1;height:8px;background:var(--s2);'
                        f'border-radius:4px"><div style="width:{pct}%;height:8px;background:var(--accent);border-radius:4px"></div></div>'
                        f'<span class="mono">{len(reacted)}/{total} \u00b7 {pct}%</span></div>'
                        f'<p class="note" style="margin:12px 0 0">Not reacted: {missing_names or "nobody"}</p>{close}</div>')
        return (f'<p class="note">Azi posts the message, people react, and a live list shows everyone who did and '
                f'didn\'t, updated every 15 seconds. It closes by itself after the time you set.</p>'
                f'<div class="row"><div><label>Post in</label><select name="channel_id">'
                f'{self.channel_options(guild, g("activity_channel_id"), none_label="(pick a channel)")}</select></div>'
                f'<div><label>Live list in</label><select name="list_channel_id">'
                f'{self.channel_options(guild, g("activity_list_channel_id"), none_label="(no live list)")}</select></div></div>'
                f'<label>Message <small>\u00b7 {{emoji}} and {{hours}} get filled in \u00b7 Discord formatting and :custom_emoji: work</small></label>'
                f'<textarea name="text" rows="4" maxlength="3000">{esc(g("activity_text") or DEFAULT_TEXT)}</textarea>'
                f'<div class="row"><div style="flex:0 0 140px"><label>React with</label><input type="text" name="emoji" '
                f'value="{esc(g("activity_emoji") or "✅")}"></div>'
                f'<div style="flex:0 0 140px"><label>Open for (hours)</label><input type="text" name="hours" value="48"></div>'
                f'<div><label>Who has to react</label><select name="role_id">{self.role_options(guild, [], none_label="(everyone)")}</select></div>'
                f'<div><label>Ping</label><select name="ping">{pings}</select></div></div>'
                f'<label class="check"><input type="checkbox" name="confirm" value="1"> Start the activity check now</label>'
                f'<h2>Activity checks</h2>{"".join(rows) or "<p class=note>None yet</p>"}')

    async def activity_save(self, guild: discord.Guild, member: discord.Member, sess, data) -> str:
        act = self.bot.get_cog("Activity")
        if act is None:
            return "The Activity module is turned off."
        from modules import _embeds
        from modules.activity import parse_emoji
        closed = [int(v) for v in data.getall("close", []) if v.isdigit()]
        for cid in closed:
            if db.execute("SELECT 1 FROM activity_checks WHERE id=? AND guild_id=?", (cid, guild.id)).fetchone():
                await act.close(cid)
        if data.get("confirm") != "1":
            return f"Closed {len(closed)} check(s)." if closed else "Nothing started: tick \"Start the activity check now\"."
        ch_id, list_id = str(data.get("channel_id", "")), str(data.get("list_channel_id", ""))
        channel = guild.get_channel(int(ch_id)) if ch_id.isdigit() else None
        list_channel = guild.get_channel(int(list_id)) if list_id.isdigit() else None
        if not isinstance(channel, discord.TextChannel):
            return "Not started: pick the channel to post in."
        emoji, error = parse_emoji(str(data.get("emoji", "")), guild)
        if error:
            return f"Not started: {error}"
        try:
            hours = max(0.1, min(24 * 14, float(str(data.get("hours", "48")).replace(",", ".") or 48)))
        except ValueError:
            hours = 48.0
        role_id = int(data["role_id"]) if str(data.get("role_id", "")).isdigit() and guild.get_role(int(data["role_id"])) else None
        ping_value = str(data.get("ping", ""))
        if ping_value == "everyone" and not member.guild_permissions.mention_everyone:
            return "Not started: you can't ping @everyone yourself."
        ping = "@everyone" if ping_value == "everyone" else (
            guild.get_role(int(ping_value)).mention if ping_value.isdigit() and guild.get_role(int(ping_value)) else "")
        text = _embeds.emojis(str(data.get("text", "")).strip(), guild)[:3000] or None
        from modules.activity import DEFAULT_TEXT
        save_settings(guild.id, {"activity_channel_id": channel.id,
                                 "activity_list_channel_id": list_channel.id if isinstance(list_channel, discord.TextChannel) else None,
                                 "activity_text": text if text != DEFAULT_TEXT else None, "activity_emoji": emoji})
        try:
            cid = await act.start(guild, sess["user_id"], channel, text or DEFAULT_TEXT, emoji, hours, role_id,
                                  list_channel.id if isinstance(list_channel, discord.TextChannel) else None, ping)
        except discord.Forbidden:
            return f"Discord didn't let Azi post in #{channel.name}."
        except discord.HTTPException as ex:
            return f"Discord refused it: {ex.text or ex}"
        where = f" The live list is in #{list_channel.name}." if isinstance(list_channel, discord.TextChannel) else ""
        return f"Activity check #{cid} started in #{channel.name}, closes in {hours:g} hours.{where}"

    EMBED_FIELDS = ("channel_id", "edit_link", "content", "author", "title", "url", "description", "color",
                    "image_url", "thumbnail_url", "footer")

    def embeds_form(self, guild: discord.Guild, sess) -> str:
        d = self.embed_drafts.get((guild.id, sess["user_id"]), {})
        v = lambda k, default="": esc(str(d.get(k, default)))  # noqa: E731
        chk = lambda k: " checked" if d.get(k) else ""  # noqa: E731
        return (f'<p class="note">Build an embed and Azi posts it. To change one she already posted, paste its message '
                f'link (right-click the message, Copy Message Link) and save again. :custom_emoji: names work everywhere.</p>'
                f'<div class="row"><div><label>Post in</label><select name="channel_id">'
                f'{self.channel_options(guild, d.get("channel_id") or None, none_label="(pick a channel)")}</select></div>'
                f'<div><label>Or edit this message <small>\u00b7 message link</small></label>'
                f'<input type="text" name="edit_link" value="{v("edit_link")}" placeholder="https://discord.com/channels/..."></div></div>'
                f'<label>Message above the embed <small>\u00b7 optional, can ping roles</small></label>'
                f'<input type="text" name="content" maxlength="2000" value="{v("content")}">'
                f'<div class="row"><div><label>Author line <small>\u00b7 small text on top</small></label>'
                f'<input type="text" name="author" maxlength="256" value="{v("author")}"></div>'
                f'<div style="flex:0 0 auto"><label>&nbsp;</label><label class="check"><input type="checkbox" '
                f'name="author_icon" value="1"{chk("author_icon")}> Server icon next to it</label></div></div>'
                f'<div class="row"><div><label>Title</label><input type="text" name="title" maxlength="256" value="{v("title")}"></div>'
                f'<div><label>Title link <small>\u00b7 optional</small></label><input type="text" name="url" value="{v("url")}" '
                f'placeholder="https://..."></div></div>'
                f'<label>Text <small>\u00b7 **bold**, __underline__, # heading, - lists, emojis</small></label>'
                f'<textarea name="description" rows="8" maxlength="4096">{v("description")}</textarea>'
                f'<div class="row"><div style="flex:0 0 160px"><label>Color</label><input type="color" name="color" '
                f'value="{v("color", "#3a6ff8")}" style="width:100%;height:36px;background:none;border:1px solid var(--line2);'
                f'border-radius:8px"></div>'
                f'<div><label>Big image <small>\u00b7 upload, or a link below</small></label>'
                f'<input type="file" name="image_file" accept="image/png,image/jpeg,image/gif,image/webp"></div></div>'
                f'<div class="row"><div><label>Big image link</label><input type="text" name="image_url" value="{v("image_url")}" '
                f'placeholder="https://..."></div><div><label>Small image link <small>\u00b7 top right</small></label>'
                f'<input type="text" name="thumbnail_url" value="{v("thumbnail_url")}" placeholder="https://..."></div></div>'
                f'<div class="row"><div><label>Footer</label><input type="text" name="footer" maxlength="2048" value="{v("footer")}"></div>'
                f'<div style="flex:0 0 auto"><label>&nbsp;</label><label class="check"><input type="checkbox" name="timestamp" '
                f'value="1"{chk("timestamp")}> Show the time</label></div></div>')

    async def embeds_save(self, guild: discord.Guild, member: discord.Member, sess, data) -> str:
        from modules import _embeds
        draft = {k: str(data.get(k, "")) for k in self.EMBED_FIELDS}
        draft["author_icon"], draft["timestamp"] = data.get("author_icon") == "1", data.get("timestamp") == "1"
        self.embed_drafts[(guild.id, sess["user_id"])] = draft
        upload = data.get("image_file")
        blob = upload.file.read(8 * 1024 * 1024 + 1) if upload is not None and getattr(upload, "file", None) else b""
        if blob and (len(blob) > 8 * 1024 * 1024 or blob[:4] not in (b"\x89PNG", b"\xff\xd8\xff\xe0", b"\xff\xd8\xff\xe1",
                                                                     b"\xff\xd8\xff\xdb", b"GIF8", b"RIFF")):
            return "Not sent: the image has to be a PNG, JPG, GIF or WebP under 8 MB."
        e, error = _embeds.build(guild, draft["title"], draft["description"], draft["color"], draft["author"],
                                 draft["author_icon"], draft["footer"], draft["timestamp"], draft["image_url"],
                                 draft["thumbnail_url"], draft["url"], has_upload=bool(blob))
        if e is None:
            return f"Not sent. {error}"
        content = _embeds.emojis(draft["content"].strip(), guild)[:2000] or None
        files = [discord.File(io.BytesIO(blob), filename="image.png")] if blob else []
        mentions = discord.AllowedMentions(everyone=member.guild_permissions.mention_everyone, roles=True, users=True)
        try:
            if draft["edit_link"].strip():
                ch_id, msg_id, error = _embeds.parse_link(draft["edit_link"], guild)
                channel = guild.get_channel(ch_id) if ch_id else None
                if error or not isinstance(channel, discord.TextChannel):
                    return f"Not saved. {error or 'That channel is gone.'}"
                if not channel.permissions_for(member).manage_messages:
                    return f"Not saved: you can't manage messages in #{channel.name}."
                msg = await channel.fetch_message(msg_id)
                if msg.author.id != self.bot.user.id:
                    return "Not saved: Azi can only edit her own messages."
                kwargs = {"content": content, "embed": e, "allowed_mentions": mentions}
                if files:
                    kwargs["attachments"] = files
                await msg.edit(**kwargs)
                return f"Edited the message in #{channel.name}."
            channel = guild.get_channel(int(draft["channel_id"])) if draft["channel_id"].isdigit() else None
            if not isinstance(channel, discord.TextChannel):
                return "Not sent: pick a channel (or paste a message link to edit)."
            if not channel.permissions_for(member).send_messages:
                return f"Not sent: you can't post in #{channel.name} yourself."
            msg = await channel.send(content=content, embed=e, files=files, allowed_mentions=mentions)
        except discord.NotFound:
            return "Not saved: that message doesn't exist anymore."
        except discord.Forbidden:
            return "Discord didn't let Azi do that. She probably can't see or post in that channel."
        except discord.HTTPException as ex:
            return f"Discord refused it: {ex.text or ex}"
        log.info("%s posted an embed in #%s", sess["name"], channel.name)
        return f"Posted in #{channel.name}. To change it later, paste this into the edit box: {msg.jump_url}"

    def polls_form(self, guild: discord.Guild) -> str:
        polls_cog = self.bot.get_cog("Polls")
        if polls_cog is None:
            return '<p class="note">The Polls module is turned off (General page).</p>'
        import json as _json
        from modules.polls import results, voters
        roles = self.role_options(guild, [], none_label="(everyone)")
        rows = []
        for p in db.execute("SELECT * FROM polls WHERE guild_id=? ORDER BY id DESC LIMIT 20", (guild.id,)).fetchall():
            counts, total = results(p["id"]), voters(p["id"])
            bars = ""
            for o in _json.loads(p["options"]):
                c = counts.get(o["emoji"], 0)
                pct = round(c / total * 100) if total else 0
                bars += (f'<div style="display:flex;gap:12px;align-items:center;margin:4px 0">'
                         f'<span style="min-width:180px">{esc(o["emoji"]) if not o["emoji"].startswith("<") else ":" + esc(o["emoji"].split(":")[1]) + ":"} '
                         f'{esc(o["label"])}</span><div style="flex:1;height:8px;background:var(--s2);border-radius:4px">'
                         f'<div style="width:{pct}%;height:8px;background:var(--accent);border-radius:4px"></div></div>'
                         f'<span class="mono" style="min-width:72px;text-align:right">{c} \u00b7 {pct}%</span></div>')
            tag = '<span class="pill">test</span> ' if p["test"] else ""
            state = {"sending": f'<span class="live"></span>sending {p["sent"] + p["failed"]}/{p["total"]}',
                     "open": '<span class="live"></span>open', "closed": "closed"}.get(p["status"], p["status"])
            close = (f'<label class="check" style="margin-top:8px"><input type="checkbox" name="close" value="{p["id"]}"> '
                     f'Close this poll now</label>') if p["status"] != "closed" else ""
            closes = (" \u00b7 closes " + when(p["closes_at"])) if p["closes_at"] and p["status"] != "closed" else ""
            sender = "the Staff Team" if p["as_staff"] else esc(str(self.bot.get_user(p["created_by"]) or "someone"))
            rows.append(f'<div class="card" style="background:var(--bg)"><b>{tag}#{p["id"]} {esc(p["question"])}</b>'
                        f'<p class="note" style="margin:4px 0 12px">{state} \u00b7 sent as {sender} \u00b7 '
                        f'{total} voted \u00b7 {p["sent"]} got it, {p["failed"]} have DMs closed{closes}</p>'
                        f'{bars}{close}</div>')
        return (f'<p class="note">Azi DMs the poll to everyone (or one role), one person every 1.5 seconds so Discord '
                f'doesn\'t flag her as spam. People vote by reacting; every DM also has a \U0001F515 to stop getting polls.</p>'
                f'<label>Question</label><input type="text" name="question" maxlength="250" placeholder="What should the next event be?">'
                f'<label>Choices <small>\u00b7 one per line, emoji first \u00b7 normal emoji, :tada: style names and your '
                f'server\'s :custom_emoji: all work</small></label>'
                f'<textarea name="options" rows="5" placeholder="\U0001F3AE Game night\n\U0001F3AC Movie night\n:blue_bow: Art contest"></textarea>'
                f'<div class="row"><div><label>Send to</label><select name="role_id">{roles}</select></div>'
                f'<div><label>Live results in <small>\u00b7 a message that counts votes as they come in</small></label>'
                f'<select name="results_channel_id">'
                f'{self.channel_options(guild, None, none_label="(nowhere)")}</select></div>'
                f'<div style="flex:0 0 160px"><label>Open for (hours)</label><input type="text" name="hours" value="24" '
                f'placeholder="0 = until you close it"></div></div>'
                f'<label>Send as</label>'
                f'<label class="check"><input type="radio" name="as_staff" value="1" checked> The Staff Team '
                f'<small class="note">(server name and icon)</small></label>'
                f'<label class="check"><input type="radio" name="as_staff" value="0"> Me <small class="note">(your name '
                f'and avatar)</small></label>'
                f'<label class="check"><input type="checkbox" name="multi" value="1"> People can pick more than one</label>'
                f'<label class="check"><input type="checkbox" name="test" value="1"> Test: send it only to me '
                f'<small class="note">(no results posted, nobody else gets it)</small></label>'
                f'<label class="check"><input type="checkbox" name="confirm" value="1"> Yes, send this poll to their DMs now '
                f'<small class="note">(not needed for a test)</small></label>'
                f'<h2>Polls</h2>{"".join(rows) or "<p class=note>No polls yet</p>"}')

    async def polls_save(self, guild: discord.Guild, sess, data) -> str:
        polls_cog = self.bot.get_cog("Polls")
        if polls_cog is None:
            return "The Polls module is turned off."
        from modules.polls import parse_options
        closed = [int(v) for v in data.getall("close", []) if v.isdigit()]
        for pid in closed:
            if db.execute("SELECT 1 FROM polls WHERE id=? AND guild_id=?", (pid, guild.id)).fetchone():
                await polls_cog.close(pid)
        question = " ".join(str(data.get("question", "")).split())[:250]
        if not question:
            return f"Closed {len(closed)} poll(s)." if closed else "Nothing to send: the question is empty."
        options, error = parse_options(str(data.get("options", "")), guild)
        if error:
            return f"Not sent. {error}"
        test = data.get("test") == "1"
        if data.get("confirm") != "1" and not test:
            return "Not sent: tick \"Yes, send this poll to their DMs now\" to confirm."
        role_id = int(data["role_id"]) if str(data.get("role_id", "")).isdigit() and guild.get_role(int(data["role_id"])) else None
        ch = data.get("results_channel_id", "")
        results_id = int(ch) if ch.isdigit() and isinstance(guild.get_channel(int(ch)), discord.TextChannel) else None
        try:
            hours = max(0.0, min(24 * 30, float(str(data.get("hours", "24")).replace(",", ".") or 0)))
        except ValueError:
            hours = 24.0
        pid = polls_cog.create(guild, sess["user_id"], question, options, data.get("multi") == "1", role_id,
                               results_id, hours, as_staff=data.get("as_staff", "1") != "0", test=test)
        if test:
            return f"Test poll #{pid} sent to your DMs. Vote on it to check it works, then close it below."
        role = guild.get_role(role_id) if role_id else None
        count = sum(1 for m in (role.members if role else guild.members) if not m.bot)
        minutes = max(1, round(count * 1.5 / 60))
        return f"Poll #{pid} is being sent to {count} people. That takes about {minutes} minute(s); results show up below."

    async def settings_page(self, request: web.Request, flash: str = ""):
        section = request.match_info["section"]
        if section not in SECTION or section in ("cases", "warnings", "transcripts", "stats", "status"):
            raise web.HTTPNotFound()
        sess, guild, member = self.context(request, section)
        _, label, _, desc = SECTION[section]
        note = f'<div class="card flash"><span class="live"></span>{esc(flash.rstrip("."))}</div>' if flash else ""
        body = (f'<h1>{esc(label)}</h1><p class="sub">{esc(desc)}</p>{note}<form method="post" class="card" enctype="multipart/form-data">'
                f'{self.csrf_input(sess)}{self.settings_form(section, guild, sess)}'
                f'<div style="margin-top:24px"><button>Save</button></div></form>')
        return self.page(label, body, sess, guild, member, section)

    async def settings_save(self, request: web.Request):
        section = request.match_info["section"]
        if section not in SECTION:
            raise web.HTTPNotFound()
        sess, guild, member = self.context(request, section)
        data = await self.form(request, sess)

        def channel(name, kind="text"):
            v = data.get(name, "")
            if not v.isdigit():
                return None
            ch = guild.get_channel(int(v))
            ok = isinstance(ch, discord.CategoryChannel) if kind == "category" else isinstance(ch, discord.TextChannel)
            return ch.id if ok else None

        def roles(name):
            return [int(v) for v in data.getall(name, []) if v.isdigit() and guild.get_role(int(v))]

        flash = "Saved."
        if section == "general":
            prefix = data.get("prefix", "").strip()
            if not (1 <= len(prefix) <= 5) or " " in prefix:
                prefix = os.getenv("PREFIX", "!")
            on = set(data.getall("mod", []))
            save_settings(guild.id, {"prefix": prefix,
                                     "disabled_modules": [m for m in self.toggleable_modules() if m not in on]})
        elif section == "logging":
            save_settings(guild.id, {"log_channel_id": channel("log_channel_id")})
        elif section == "welcome":
            from modules.welcome import IMAGE_DIR
            save_settings(guild.id, {"welcome_enabled": data.get("welcome_enabled") == "1",
                                     "welcome_channel_id": channel("welcome_channel_id"),
                                     "rules_channel_id": channel("rules_channel_id"),
                                     "welcome_title": str(data.get("welcome_title", "")).strip()[:256] or None,
                                     "welcome_text": str(data.get("welcome_text", "")).strip()[:2000] or None,
                                     "welcome_content": str(data.get("welcome_content", "")).strip()[:500] or None,
                                     "welcome_color": data.get("welcome_color") if re.fullmatch(
                                         r"#[0-9a-fA-F]{6}", str(data.get("welcome_color", ""))) else None,
                                     "welcome_thumbnail": data.get("welcome_thumbnail") == "1",
                                     "welcome_footer": data.get("welcome_footer") == "1",
                                     "autorole_ids": roles("autorole_ids")})
            path = IMAGE_DIR / f"{guild.id}.img"
            upload = data.get("welcome_image")
            if data.get("remove_image") == "1":
                path.unlink(missing_ok=True)
            elif upload is not None and getattr(upload, "file", None) is not None:
                blob = upload.file.read(8 * 1024 * 1024 + 1)
                if blob and len(blob) <= 8 * 1024 * 1024 and blob[:4] in (b"\x89PNG", b"\xff\xd8\xff\xe0",
                                                                         b"\xff\xd8\xff\xe1", b"\xff\xd8\xff\xdb",
                                                                         b"GIF8", b"RIFF"):
                    IMAGE_DIR.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(blob)
                elif blob:
                    flash = "Saved, but the banner wasn't a PNG/JPG/GIF/WebP under 8 MB, so it was skipped."
        elif section == "jail":
            r = roles("jail_role_id")
            save_settings(guild.id, {"jail_role_id": r[0] if r else None, "jail_channel_id": channel("jail_channel_id")})
            jail = self.bot.get_cog("Jail")
            if jail and r and channel("jail_channel_id"):
                asyncio.create_task(jail.apply_role(guild))
                flash = "Saved. Setting up channel permissions for the jail role in the background."
        elif section == "tickets":
            save_settings(guild.id, {"feedback_category_id": channel("feedback_category_id", "category"),
                                     "ticket_panel_channel_id": channel("ticket_panel_channel_id"),
                                     "feedback_media_channel_id": channel("feedback_media_channel_id"),
                                     "feedback_log_channel_id": channel("feedback_log_channel_id")})
            tickets = self.bot.get_cog("Tickets")
            if data.get("post_panel") == "1" and tickets:
                flash = "Saved. " + await tickets.post_panel(guild)
        elif section == "agent":
            ids = [int(v) for v in data.getall("agent_channel_ids", []) if v.isdigit()]
            save_settings(guild.id, {"agent_enabled": data.get("agent_enabled") == "1",
                                     "ai_language": "match" if data.get("ai_language") == "match" else "english",
                                     "agent_channel_ids": [i for i in ids if isinstance(guild.get_channel(i), discord.TextChannel)]})
        elif section == "polls":
            flash = await self.polls_save(guild, sess, data)
        elif section == "embeds":
            flash = await self.embeds_save(guild, member, sess, data)
        elif section == "activity":
            flash = await self.activity_save(guild, member, sess, data)
        elif section == "levels":
            flash = await self.levels_save(guild, data)
        elif section == "skill":
            flash = self.skill_save(guild, data)
        elif section == "counting":
            flash = self.counting_save(guild, data)
        elif section == "memory":
            forget = [int(v) for v in data.getall("forget", []) if v.isdigit()]
            if forget:
                db.execute(f"DELETE FROM azi_memory WHERE guild_id=? AND id IN ({','.join('?' * len(forget))})",
                           [guild.id, *forget])
            note = " ".join(str(data.get("note", "")).split())[:300]
            if note:
                db.execute("INSERT INTO azi_memory (guild_id, about, note, by_id, created_at) VALUES (?,?,?,?,?)",
                           (guild.id, str(data.get("about", "")).strip()[:60], note, sess["user_id"], now()))
            db.commit()
            flash = f"Saved. Forgot {len(forget)} note(s)." if forget else "Saved."
        elif section == "voice":
            from modules.voice import VOICES
            ids = [int(v) for v in data.getall("voice_channel_ids", []) if v.isdigit()]
            voice = data.get("voice_voice", "hannah")
            enabled = data.get("voice_enabled") == "1"
            save_settings(guild.id, {"voice_enabled": enabled,
                                     "voice_announce_joins": data.get("voice_announce_joins") == "1",
                                     "voice_announce_leaves": data.get("voice_announce_leaves") == "1",
                                     "voice_assistant": data.get("voice_assistant") == "1",
                                     "voice_channel_ids": [i for i in ids if isinstance(guild.get_channel(i), discord.VoiceChannel)],
                                     "voice_voice": voice if voice in VOICES else "hannah"})
            voice_cog = self.bot.get_cog("Voice")
            if voice_cog and guild.voice_client:
                if not enabled:
                    asyncio.create_task(voice_cog.disconnect(guild))
                elif data.get("voice_assistant") == "1":
                    voice_cog.start_session(guild)
                else:
                    voice_cog.stop_session(guild)
        elif section == "access":
            save_settings(guild.id, {"dash_roles": {key: roles(f"grant_{key}") for key, *_ in SECTIONS
                                                    if key != "access"}})
        log.info("%s changed %s settings in %s", sess["name"], section, guild.name)
        return await self.settings_page(request, flash=flash)

    # ---------- cases ----------
    def user_label(self, uid: int) -> str:
        u = self.bot.get_user(uid)
        return f'{esc(str(u)) if u else "unknown"} <span class="note mono">{uid}</span>'

    async def cases(self, request: web.Request):
        sess, guild, member = self.context(request, "cases")
        q, action = request.query.get("q", "").strip(), request.query.get("action", "")
        page = max(1, int(request.query.get("page", "1") or 1)) if request.query.get("page", "1").isdigit() else 1
        where, args = ["guild_id=?"], [guild.id]
        if q.isdigit():
            where.append("(user_id=? OR mod_id=? OR num=?)")
            args += [int(q), int(q), int(q)]
        elif q:
            ids = [m.id for m in guild.members if q.lower() in str(m).lower() or q.lower() in m.display_name.lower()]
            where.append(f"(reason LIKE ? OR user_id IN ({','.join('?' * len(ids)) or 'NULL'}))")
            args += [f"%{q}%"] + ids
        if action in ACTION_NAMES:
            where.append("action=?")
            args.append(action)
        rows = db.execute(f"SELECT * FROM cases WHERE {' AND '.join(where)} ORDER BY num DESC LIMIT 51 OFFSET ?",
                          args + [(page - 1) * 50]).fetchall()
        is_admin = member.guild_permissions.administrator
        trs = []
        for r in rows[:50]:
            dur = fmt_duration(r["duration"]) if r["duration"] else ""
            delete = (f'<form method="post" action="/g/{guild.id}/cases/{r["num"]}/delete" style="display:inline" '
                      f'onsubmit="return confirm(\'Delete case {r["num"]}?\')">{self.csrf_input(sess)}'
                      f'<button class="danger small">Delete</button></form>') if is_admin else ""
            trs.append(
                f'<tr><td class="mono">#{r["num"]}</td><td><span class="pill">{esc(ACTION_NAMES.get(r["action"], r["action"]))}</span>'
                f'<br><small class="note">{esc(dur)}</small></td><td>{self.user_label(r["user_id"])}</td>'
                f'<td>{self.user_label(r["mod_id"])}</td><td style="min-width:240px">'
                f'<form method="post" action="/g/{guild.id}/cases/{r["num"]}/reason" class="row" style="gap:6px">'
                f'{self.csrf_input(sess)}<input type="text" name="reason" value="{esc(r["reason"])}">'
                f'<button class="ghost small" style="flex:0">Save</button></form></td>'
                f'<td>{when(r["created_at"])}<br>{delete}</td></tr>')
        opts = '<option value="">all actions</option>' + "".join(
            f'<option value="{k}"{" selected" if k == action else ""}>{v}</option>' for k, v in ACTION_NAMES.items())
        nav = ""
        base = f"/g/{guild.id}/cases?" + urlencode({"q": q, "action": action})
        if page > 1:
            nav += f'<a class="btn ghost" href="{esc(base)}&page={page - 1}">Newer</a> '
        if len(rows) > 50:
            nav += f'<a class="btn ghost" href="{esc(base)}&page={page + 1}">Older</a>'
        body = (f'<h1>Cases</h1><p class="sub">Every moderation action. Search by name, ID, case number or reason</p>'
                f'<form class="card row" method="get"><input type="text" name="q" placeholder="Search" value="{esc(q)}">'
                f'<select name="action">{opts}</select><button style="flex:0">Search</button></form>'
                f'<div class="card" style="overflow:auto"><table><tr><th>Case</th><th>Action</th><th>User</th><th>Moderator</th>'
                f'<th>Reason</th><th>When</th></tr>{"".join(trs) or "<tr><td colspan=6 class=note>No cases yet</td></tr>"}'
                f'</table></div>{nav}')
        return self.page("Cases", body, sess, guild, member, "cases")

    async def case_reason(self, request: web.Request):
        sess, guild, member = self.context(request, "cases")
        data = await self.form(request, sess)
        reason = str(data.get("reason", "")).strip()[:1000] or "No reason given"
        db.execute("UPDATE cases SET reason=? WHERE guild_id=? AND num=?",
                   (reason, guild.id, int(request.match_info["num"])))
        db.commit()
        raise web.HTTPFound(request.headers.get("Referer") or f"/g/{guild.id}/cases")

    async def case_delete(self, request: web.Request):
        sess, guild, member = self.context(request, "cases")
        await self.form(request, sess)
        if not member.guild_permissions.administrator:
            raise web.HTTPForbidden(text="Only admins can delete cases.")
        db.execute("DELETE FROM cases WHERE guild_id=? AND num=?", (guild.id, int(request.match_info["num"])))
        db.commit()
        raise web.HTTPFound(f"/g/{guild.id}/cases")

    # ---------- warnings ----------
    async def warnings(self, request: web.Request):
        sess, guild, member = self.context(request, "warnings")
        q = request.query.get("q", "").strip()
        if q.isdigit():
            rows = db.execute("SELECT * FROM warnings WHERE guild_id=? AND user_id=? ORDER BY id DESC LIMIT 200",
                              (guild.id, int(q))).fetchall()
        else:
            rows = db.execute("SELECT * FROM warnings WHERE guild_id=? ORDER BY id DESC LIMIT 200", (guild.id,)).fetchall()
            if q:
                rows = [r for r in rows if q.lower() in r["reason"].lower()
                        or q.lower() in str(self.bot.get_user(r["user_id"]) or "").lower()]
        trs = "".join(
            f'<tr><td class="mono">{r["id"]}</td><td>{self.user_label(r["user_id"])}</td><td>{esc(r["reason"])}</td>'
            f'<td>{self.user_label(r["mod_id"])}</td><td>{when(r["created_at"])}</td><td>'
            f'<form method="post" action="/g/{guild.id}/warnings/{r["id"]}/delete" onsubmit="return confirm(\'Delete?\')">'
            f'{self.csrf_input(sess)}<button class="danger small">Delete</button></form></td></tr>' for r in rows)
        body = (f'<h1>Warnings</h1><p class="sub">Newest first</p><form class="card row" method="get">'
                f'<input type="text" name="q" placeholder="User ID, name or reason" value="{esc(q)}">'
                f'<button style="flex:0">Search</button></form><div class="card" style="overflow:auto"><table>'
                f'<tr><th>ID</th><th>User</th><th>Reason</th><th>By</th><th>When</th><th></th></tr>'
                f'{trs or "<tr><td colspan=6 class=note>No warnings</td></tr>"}</table></div>')
        return self.page("Warnings", body, sess, guild, member, "warnings")

    async def warning_delete(self, request: web.Request):
        sess, guild, member = self.context(request, "warnings")
        await self.form(request, sess)
        db.execute("DELETE FROM warnings WHERE guild_id=? AND id=?", (guild.id, int(request.match_info["wid"])))
        db.commit()
        raise web.HTTPFound(f"/g/{guild.id}/warnings")

    # ---------- transcripts ----------
    async def transcripts(self, request: web.Request):
        sess, guild, member = self.context(request, "transcripts")
        kind = request.query.get("kind", "")
        if kind in ("jail", "ticket", "feedback"):
            rows = db.execute("SELECT id, kind, title, created_at FROM transcripts WHERE guild_id=? AND kind=? "
                              "ORDER BY id DESC LIMIT 200", (guild.id, kind)).fetchall()
        else:
            rows = db.execute("SELECT id, kind, title, created_at FROM transcripts WHERE guild_id=? "
                              "ORDER BY id DESC LIMIT 200", (guild.id,)).fetchall()
        tabs = "".join(f'<a class="{"on" if kind == k else ""}" href="?kind={k}">{label}</a>'
                        for k, label in (("", "All"), ("jail", "Jail"), ("ticket", "Tickets"), ("feedback", "Old feedback")))
        trs = "".join(f'<tr><td><span class="pill">{esc(r["kind"])}</span></td><td><a href="/g/{guild.id}/transcripts/'
                      f'{r["id"]}">{esc(r["title"])}</a></td><td>{when(r["created_at"])}</td></tr>' for r in rows)
        body = (f'<h1>Transcripts</h1><p class="sub">Closed jail and ticket conversations. Media is in the log '
                f'channels, linked from each transcript</p><div class="tabs">{tabs}</div><div class="card"><table><tr><th>Type</th>'
                f'<th>Title</th><th>Closed</th></tr>{trs or "<tr><td colspan=3 class=note>Nothing yet</td></tr>"}</table></div>')
        return self.page("Transcripts", body, sess, guild, member, "transcripts")

    async def transcript(self, request: web.Request):
        sess, guild, member = self.context(request, "transcripts")
        r = db.execute("SELECT * FROM transcripts WHERE guild_id=? AND id=?",
                       (guild.id, int(request.match_info["tid"]))).fetchone()
        if r is None:
            raise web.HTTPNotFound()
        link = (f'<a class="btn ghost" href="{esc(r["log_url"])}" target="_blank" rel="noopener">Open in Discord '
                f'(with media)</a>') if r["log_url"] else ""
        body = (f'<p><a class="note" href="/g/{guild.id}/transcripts">← Transcripts</a></p><h1>{esc(r["title"])}</h1>'
                f'<p class="sub">{when(r["created_at"])}</p><p>{link}</p><div class="card"><pre class="tx">'
                f'{esc(r["body"])}</pre></div>')
        return self.page("Transcript", body, sess, guild, member, "transcripts")

    # ---------- stats ----------
    async def stats(self, request: web.Request):
        sess, guild, member = self.context(request, "stats")
        today = datetime.now(timezone.utc).date()
        days = [(today - timedelta(days=i)).isoformat() for i in range(29, -1, -1)]
        start = int(datetime.combine(today - timedelta(days=29), datetime.min.time(), timezone.utc).timestamp())
        daily = {r["day"]: r for r in db.execute("SELECT * FROM daily_stats WHERE guild_id=? AND day>=?",
                                                 (guild.id, days[0]))}
        col = lambda name: [daily[d][name] if d in daily else 0 for d in days]  # noqa: E731

        def per_day(sql, args):
            counts = defaultdict(int)
            for (ts,) in db.execute(sql, args):
                counts[datetime.fromtimestamp(ts, timezone.utc).date().isoformat()] += 1
            return [counts[d] for d in days]

        mod = per_day("SELECT created_at FROM cases WHERE guild_id=? AND created_at>=?", (guild.id, start))
        try:
            fb = per_day("SELECT opened_at FROM tickets WHERE guild_id=? AND opened_at>=?", (guild.id, start))
        except Exception:
            fb = [0] * len(days)
        actions = db.execute("SELECT action, COUNT(*) c FROM cases WHERE guild_id=? AND created_at>=? GROUP BY action "
                             "ORDER BY c DESC", (guild.id, start)).fetchall()
        top_mods = db.execute("SELECT mod_id, COUNT(*) c FROM cases WHERE guild_id=? AND created_at>=? GROUP BY mod_id "
                              "ORDER BY c DESC LIMIT 5", (guild.id, start)).fetchall()
        joins, leaves, msgs = col("joins"), col("leaves"), col("messages")
        totals = (f'<div class="stats">'
                  f'<div class="stat"><div class="num">{sum(joins):,}</div><small>Joins</small></div>'
                  f'<div class="stat"><div class="num">{sum(leaves):,}</div><small>Leaves</small></div>'
                  f'<div class="stat"><div class="num">{sum(msgs):,}</div><small>Messages</small></div>'
                  f'<div class="stat"><div class="num">{sum(mod):,}</div><small>Mod actions</small></div></div>')
        breakdown = "".join(f'<tr><td>{esc(ACTION_NAMES.get(a["action"], a["action"]))}</td><td style="text-align:right">{a["c"]}</td></tr>'
                            for a in actions) or "<tr><td class=note>None yet</td></tr>"
        mods = "".join(f'<tr><td>{self.user_label(m["mod_id"])}</td><td style="text-align:right">{m["c"]}</td></tr>'
                       for m in top_mods) or "<tr><td class=note>None yet</td></tr>"
        body = (f'<h1>Stats</h1><p class="sub">Last 30 days, UTC. Joins, leaves and messages count from '
                f'when the dashboard was installed</p>{totals}'
                f'<div class="card chart-main"><b>Messages</b>{bar_chart(days, [("messages", ACCENT, msgs)], 200)}</div>'
                f'<div class="row" style="align-items:stretch"><div class="card"><b>Members</b>'
                f'{bar_chart(days, [("joins", ACCENT, joins), ("leaves", NEUTRAL, leaves)], 160, 400)}</div>'
                f'<div class="card"><b>Moderation and tickets</b>'
                f'{bar_chart(days, [("mod actions", ACCENT, mod), ("tickets opened", NEUTRAL, fb)], 160, 400)}</div></div>'
                f'<div class="row" style="align-items:stretch"><div class="card"><b>Actions</b><table>{breakdown}</table></div>'
                f'<div class="card"><b>Most active moderators</b><table>{mods}</table></div></div>')
        return self.page("Stats", body, sess, guild, member, "stats")

    # ---------- bot status ----------
    async def status(self, request: web.Request):
        sess, guild, member = self.context(request, "status")
        try:
            version = subprocess.run(["git", "log", "-1", "--format=%h · %s · %cr"], capture_output=True,
                                     text=True, timeout=5).stdout.strip() or "unknown"
        except Exception:
            version = "unknown"
        from modules.core import _meminfo, _read
        mem = _meminfo()
        total, avail = mem.get("MemTotal", 0), mem.get("MemAvailable", 0)
        osr = dict(l.split("=", 1) for l in _read("/etc/os-release").splitlines() if "=" in l)
        disk = shutil.disk_usage("/")
        rss = next((int(l.split()[1]) * 1024 for l in _read("/proc/self/status").splitlines()
                    if l.startswith("VmRSS")), 0)
        rows = [
            ("Status", '<span class="live"></span>online'), ("Version", esc(version)),
            ("Bot uptime", fmt_duration(int(time.time() - self.started))),
            ("Latency", f"{round(self.bot.latency * 1000)} ms"), ("Servers", str(len(self.bot.guilds))),
            ("OS", esc(osr.get("PRETTY_NAME", platform.system()).strip('"'))),
            ("Host", esc(_read("/sys/class/dmi/id/product_name").strip() or "unknown")),
            ("Memory", f"{(total - avail) / 1048576:.0f} / {total / 1048576:.0f} MiB" if total else "-"),
            ("Bot RAM", f"{rss / 1048576:.0f} MiB"),
            ("Disk", f"{disk.used / 1e9:.1f} / {disk.total / 1e9:.1f} GB"),
            ("Python", f"{platform.python_version()} · discord.py {discord.__version__}"),
        ]
        table = "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in rows)
        restart = ""
        if member.guild_permissions.administrator:
            restart = (f'<form method="post" action="/g/{guild.id}/status/restart" class="card" '
                       f'onsubmit="return confirm(\'Restart the bot? It is back in about 10 seconds.\')">'
                       f'{self.csrf_input(sess)}<b>Restart</b><p class="note">Takes the bot offline for ~10 seconds.</p>'
                       f'<button class="danger">Restart bot</button></form>')
        body = (f'<h1>Bot</h1><p class="sub">Updates from GitHub install themselves every 2 minutes</p>'
                f'<div class="card"><table>{table}</table></div>{restart}')
        return self.page("Bot", body, sess, guild, member, "status")

    async def restart(self, request: web.Request):
        sess, guild, member = self.context(request, "status")
        await self.form(request, sess)
        if not member.guild_permissions.administrator:
            raise web.HTTPForbidden(text="Only admins can restart the bot.")
        log.warning("Restart requested from the dashboard by %s", sess["name"])

        async def later():
            await asyncio.sleep(1)
            await self.bot.close()  # systemd starts it again

        asyncio.create_task(later())
        body = ('<div class="card"><h1>Restarting…</h1><p class="sub">Give it about 10 seconds.</p>'
                f'<a class="btn ghost" href="/g/{guild.id}/status">Back</a></div>')
        return self.page("Restarting", body, sess, guild, member, "status")


async def setup(bot: commands.Bot):
    await bot.add_cog(Dashboard(bot))
