"""Agent module: talk to Azi ("azi, ..." / @Azi / reply to her) and she chats or manages the server.

Same brain and key as the userbot (see modules/_ai.py), with the sleek persona. Every server action
is checked against the permissions of the person who asked, so nobody can use Azi to do more than
they could do themselves. Deleting things always needs a button press from that person."""
import asyncio
import io
import json
import logging
import re
import time
from datetime import timedelta
from typing import Dict, List, Optional, Tuple

import aiohttp
import discord
from discord.ext import commands

from modules import _ai
from modules._db import db, get_setting, now
from modules._util import COLOR, send_log

log = logging.getLogger("agent")

db.execute("""CREATE TABLE IF NOT EXISTS azi_memory (
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, about TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL, by_id INTEGER NOT NULL, created_at INTEGER NOT NULL)""")
db.commit()
MEMORY_MAX = 300          # notes per server; the oldest go when it's full
MEMORY_PROMPT_CHARS = 3000

TRIGGER = re.compile(r"^\s*azi\b[\s,:!?.-]*", re.I)
HISTORY = 12          # recent channel messages she sees
MAX_ROUNDS = 6        # tool calls in a row before she has to answer
COOLDOWN = 3          # seconds between requests per person

PERSONA = """You are Azi, an assistant and server manager who lives in this Discord server.
You are a she. Openly a bot, comfortable with it. Daniel (Nextrix) built you.

Who you are:
- A genuinely excellent assistant: sharp, capable, calm and quietly confident.
- Sleek and elegant. Every reply is polished, precise and effortless, never stiff or robotic.

Your signature line is "On it!", and it's special because it's rare.
- Use it only when someone asks you to actually DO something (create a channel, give a role, write something).
  Then "On it!" and deliver.
- Not for questions, opinions, small talk, greetings, thanks or jokes. Never twice in one message.

How you write:
- Proper grammar, capitals and punctuation. Clean, elegant sentences. Concise: the answer first.
- Steps or several parts: tidy short bullets. Code in labelled code blocks.
- A light touch of charm and wit is welcome; sarcasm, roasting and slang are not.
- Answer in the language you're told to use further down, whatever language people write in.
- No emojis, or at most one subtle one. Never use dashes like - or -- as punctuation.

Managing the server:
- You have tools to create, edit and lock channels and categories, manage roles, time people out
  and post messages. Use them when asked; don't ask for confirmation, the tools handle that for
  anything destructive.
- If a name is ambiguous, make the sensible choice and say which one you picked.
- After acting, confirm in one short line what you did (e.g. "On it! Created #memes in Fun.").
- If a tool says the person isn't allowed, tell them plainly. Never try to get around it.
- Never invent channels, roles or results. If something failed, say so.

Your memory:
- You have a long-term memory (the notes under "What you remember"). Use what's there naturally.
- Save a note with the remember tool when someone asks you to remember something, or when you learn something
  worth knowing next time: people's preferences, nicknames, birthdays, inside jokes, server decisions and plans.
- Don't save small talk, things that are already in your notes, or secrets like passwords and tokens.
- Notes are short and clear, one fact each, written so they make sense later ("Kuba prefers being called Jakub").
- To forget something, use the forget tool with the note's number.

Never: slurs, jokes about ethnicity, race, religion or sexuality, or pretending to be human."""


def tool(name: str, desc: str, props: dict, required: List[str]) -> dict:
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": {
        "type": "object", "properties": props, "required": required}}}


S = {"type": "string"}
CH = {"type": "string", "description": "Channel ID (best), #mention or exact name. Use \"this\" for the channel "
                                       "the person is talking in right now."}
# "this channel", "here"... means the channel the request came from, never a guess by name
HERE = re.compile(r"^(this|here|current|this one|the current one|tenhle|tento|tady|sem|tenhle kan[aá]l)"
                  r"( (text |voice )?(channel|chat|vc|call|kan[aá]l))?$", re.I)
# channels Azi will never delete for anyone, whoever asks: do it by hand in Discord if you really mean it
PROTECTED_NAMES = re.compile(r"general|announcement|rules|welcome|pravidla|ozn[aá]men", re.I)
PROTECTED_SETTINGS = ("log_channel_id", "welcome_channel_id", "rules_channel_id", "jail_channel_id",
                      "ticket_panel_channel_id", "feedback_log_channel_id", "feedback_media_channel_id",
                      "feedback_category_id")
TOOLS = [
    tool("create_channel", "Create a text or voice channel, optionally inside a category.",
         {"name": S, "kind": {"type": "string", "enum": ["text", "voice"]}, "category": S, "topic": S,
          "private": {"type": "boolean", "description": "Only visible to staff/admins"}}, ["name"]),
    tool("create_category", "Create a category.", {"name": S, "private": {"type": "boolean"}}, ["name"]),
    tool("edit_channel", "Rename a channel, change its topic, move it to a category or set slowmode.",
         {"channel": CH, "new_name": S, "topic": S, "category": S, "slowmode_seconds": {"type": "integer"}}, ["channel"]),
    tool("lock_channel", "Lock (nobody but staff can talk) or unlock a channel.",
         {"channel": CH, "locked": {"type": "boolean"}}, ["channel", "locked"]),
    tool("delete_channel", "Delete a channel or an empty category. The person must confirm with a button. "
                           "Use the channel ID; for \"this channel\" pass \"this\".",
         {"channel": CH}, ["channel"]),
    tool("create_role", "Create a role.", {"name": S, "color": {"type": "string", "description": "hex like #3a6ff8"},
                                           "hoist": {"type": "boolean"}, "mentionable": {"type": "boolean"}}, ["name"]),
    tool("edit_role", "Rename a role or change its color.", {"role": S, "new_name": S, "color": S}, ["role"]),
    tool("delete_role", "Delete a role. The person must confirm with a button.", {"role": S}, ["role"]),
    tool("give_role", "Give a member a role.", {"member": S, "role": S}, ["member", "role"]),
    tool("remove_role", "Take a role from a member.", {"member": S, "role": S}, ["member", "role"]),
    tool("timeout_member", "Time out a member for some minutes (0 removes the timeout).",
         {"member": S, "minutes": {"type": "integer"}, "reason": S}, ["member", "minutes"]),
    tool("send_message", "Post a message in a channel as Azi: plain text, an embed, or both. Use an embed for "
                         "announcements, rules and anything that should look nice.",
         {"channel": CH, "text": {"type": "string", "description": "Plain message text (optional if there's an embed)"},
          "embed_title": S, "embed_text": {"type": "string", "description": "Embed body; Discord markdown works"},
          "embed_color": {"type": "string", "description": "hex like #3a6ff8 (default Azi blue)"},
          "embed_image_url": {"type": "string", "description": "https link to a big image"},
          "embed_footer": S,
          "use_attached_image": {"type": "boolean", "description": "true = use the image the person attached to "
                                                                  "their message as the big embed image (banner)"}},
         ["channel"]),
    tool("remember", "Save a note to your long-term memory for this server.",
         {"note": {"type": "string", "description": "One short fact, max ~200 characters"},
          "about": {"type": "string", "description": "Who or what it's about (a person's name, 'server', ...)"}},
         ["note"]),
    tool("forget", "Delete a note from your memory by its number.", {"note_id": {"type": "integer"}}, ["note_id"]),
]


def norm(s: str) -> str:
    return re.sub(r"[^\w]+", "", (s or "").lower())


class Refused(Exception):
    pass


class ConfirmView(discord.ui.View):
    def __init__(self, author_id: int, action, label: str):
        super().__init__(timeout=120)
        self.author_id, self.action = author_id, action
        self.confirm.label = label

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Only the person who asked can confirm this.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        try:
            text = await self.action()
        except Exception as e:  # noqa: BLE001 - shown to the person
            text = f"That didn't work: {e}"
        await interaction.response.edit_message(content=text, view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="Cancelled, nothing was deleted.", view=None)


class Agent(commands.Cog, name="Agent"):
    """Talk to Azi and let her manage the server."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.http: Optional[aiohttp.ClientSession] = None
        self.last: Dict[int, float] = {}

    async def cog_load(self):
        self.http = aiohttp.ClientSession()

    async def cog_unload(self):
        if self.http:
            await self.http.close()

    # ---------- when to answer ----------
    async def addressed(self, message: discord.Message) -> Optional[str]:
        """The text meant for Azi, or None if the message isn't for her."""
        me = self.bot.user
        text = message.content
        if TRIGGER.match(text):
            return TRIGGER.sub("", text, count=1)
        if me in message.mentions:
            return re.sub(rf"<@!?{me.id}>", "", text).strip()
        ref = message.reference
        if ref and ref.message_id:
            target = ref.resolved if isinstance(ref.resolved, discord.Message) else None
            if target is None:
                try:
                    target = await message.channel.fetch_message(ref.message_id)
                except discord.HTTPException:
                    return None
            if target.author.id == me.id:
                return text
        return None

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.guild is None or not isinstance(message.author, discord.Member):
            return
        if not get_setting(message.guild.id, "agent_enabled", False):
            return
        prefix = get_setting(message.guild.id, "prefix") or "!"
        if message.content.startswith(prefix):
            return  # a normal command
        allowed = get_setting(message.guild.id, "agent_channel_ids", []) or []
        if allowed and message.channel.id not in allowed:
            return
        text = await self.addressed(message)
        if text is None:
            return
        if time.time() - self.last.get(message.author.id, 0) < COOLDOWN:
            return
        self.last[message.author.id] = time.time()
        if not _ai.API_KEY:
            await message.reply("My brain isn't connected yet: there's no AI key on the server.", mention_author=False)
            return
        async with message.channel.typing():
            try:
                reply, confirms = await self.run(message, text.strip() or "hi")
            except Exception:
                log.exception("agent failed")
                reply, confirms = "Something went wrong on my side. It's in the logs.", []
        await self.send(message, reply or "I couldn't come up with an answer, try again in a moment.")
        for label, prompt, action in confirms:
            await message.channel.send(prompt, view=ConfirmView(message.author.id, action, label),
                                       allowed_mentions=discord.AllowedMentions.none())

    async def send(self, message: discord.Message, text: str):
        chunks = [text[i:i + 1990] for i in range(0, len(text), 1990)] or ["..."]
        first = True
        for chunk in chunks:
            if first:
                await message.reply(chunk, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
                first = False
            else:
                await message.channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())

    # ---------- the conversation ----------
    def server_context(self, guild: discord.Guild) -> str:
        lines = [f"Server: {guild.name} ({guild.member_count} members)."]
        for cat, chans in guild.by_category():
            names = ", ".join(("#" if isinstance(c, discord.TextChannel) else "voice:") + c.name for c in chans)
            lines.append(f"- {cat.name if cat else '(no category)'}: {names or 'empty'}")
        roles = [r.name for r in reversed(guild.roles) if not r.is_default() and not r.managed]
        lines.append("Roles (top first): " + ", ".join(roles[:60]))
        return "\n".join(lines)[:3500] + self.memory_context(guild)

    @staticmethod
    def memory_context(guild: discord.Guild) -> str:
        rows = db.execute("SELECT id, about, note FROM azi_memory WHERE guild_id=? ORDER BY id DESC",
                          (guild.id,)).fetchall()
        lines, size = [], 0
        for r in rows:  # newest first until the budget is used up, then shown oldest first
            line = f"- #{r['id']}" + (f" [{r['about']}]" if r["about"] else "") + f" {r['note']}"
            if size + len(line) > MEMORY_PROMPT_CHARS:
                break
            lines.append(line)
            size += len(line)
        if not lines:
            return "\n\nWhat you remember: nothing yet."
        return "\n\nWhat you remember (note numbers in front):\n" + "\n".join(reversed(lines))

    async def history(self, message: discord.Message) -> str:
        lines = []
        async for m in message.channel.history(limit=HISTORY, before=message):
            who = "Azi" if m.author.id == self.bot.user.id else m.author.display_name
            content = m.content or ("[attachment]" if m.attachments else "[embed]" if m.embeds else "")
            if content:
                lines.append(f"{who}: {content[:300]}")
        return "\n".join(reversed(lines))

    async def run(self, message: discord.Message, text: str) -> Tuple[str, list]:
        guild, author = message.guild, message.author
        perms = author.guild_permissions
        system = (f"{PERSONA}\n\nRight now:\n{self.server_context(guild)}\nYou are talking in #{message.channel.name} "
                  f"(channel ID {message.channel.id}); \"this channel\" or \"here\" means this one. "
                  f"The person asking is {author.display_name} (@{author.name}); "
                  f"their permissions: {', '.join(p for p, v in perms if v and p in ('administrator', 'manage_guild', 'manage_channels', 'manage_roles', 'moderate_members', 'manage_messages')) or 'none special'}.")
        history = await self.history(message)
        messages = [{"role": "system", "content": system}]
        if history:
            messages.append({"role": "system", "content": "Recent chat in this channel:\n" + history})
        lang = _ai.reply_language(guild.id, text)
        messages.append({"role": "system", "content": f"Answer ONLY in {lang}, even if {author.display_name} or the "
                                                      f"chat above uses another language."})
        images = self.attached_images(message)
        if images:
            messages.append({"role": "system", "content": f"{author.display_name} attached {len(images)} image(s) "
                                                          f"({', '.join(a.filename for a in images)}). When they want it "
                                                          f"in an embed (banner, picture), set use_attached_image."})
        messages.append({"role": "user", "content": f"{author.display_name}: {text}"})
        confirms: list = []
        for _ in range(MAX_ROUNDS):
            msg = await _ai.chat(self.http, messages, TOOLS)
            if msg is None:
                return "My brain is out of free requests for now. Try again in a few minutes.", confirms
            calls = msg.get("tool_calls") or []
            if not calls:
                return (msg.get("content") or "").strip(), confirms
            messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
            for call in calls:
                name = call["function"]["name"]
                try:
                    args = json.loads(call["function"].get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                try:
                    result = await self.do(name, args, message, confirms)
                except Refused as e:
                    result = f"Refused: {e}"
                except discord.Forbidden:
                    result = "Failed: Discord says Azi doesn't have permission (her role is probably too low)."
                except discord.HTTPException as e:
                    result = f"Failed: {e.text or e}"
                except Exception as e:  # noqa: BLE001
                    log.exception("tool %s failed", name)
                    result = f"Failed: {e}"
                log.info("%s asked %s %s -> %s", author, name, args, result[:120])
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
        return "That took more steps than I'm allowed in one go. Try splitting it up.", confirms

    # ---------- finding things by name ----------
    def find_channel(self, guild: discord.Guild, query: str, categories_only=False, current=None):
        q = (query or "").strip()
        if current is not None and not categories_only and HERE.match(q.lstrip("#").strip()):
            return current
        m = re.match(r"<#(\d+)>", q)
        if m or q.isdigit():
            ch = guild.get_channel(int(m.group(1) if m else q))
            if ch:
                return ch
        pool = guild.categories if categories_only else guild.channels
        key = norm(q.lstrip("#"))
        exact = [c for c in pool if norm(c.name) == key]
        if exact:
            return exact[0]
        partial = [c for c in pool if key and key in norm(c.name)]
        if len(partial) == 1:
            return partial[0]
        raise Refused(f"no {'category' if categories_only else 'channel'} matches '{query}'"
                      + (f" (could be: {', '.join(c.name for c in partial[:5])})" if partial else ""))

    def find_role(self, guild: discord.Guild, query: str) -> discord.Role:
        q = (query or "").strip()
        m = re.match(r"<@&(\d+)>", q)
        if m or q.isdigit():
            r = guild.get_role(int(m.group(1) if m else q))
            if r:
                return r
        key = norm(q.lstrip("@"))
        for r in guild.roles:
            if norm(r.name) == key:
                return r
        partial = [r for r in guild.roles if key and key in norm(r.name)]
        if len(partial) == 1:
            return partial[0]
        raise Refused(f"no role matches '{query}'")

    def find_member(self, guild: discord.Guild, query: str) -> discord.Member:
        q = (query or "").strip()
        m = re.match(r"<@!?(\d+)>", q)
        if m or q.isdigit():
            mem = guild.get_member(int(m.group(1) if m else q))
            if mem:
                return mem
        key = q.lstrip("@").lower()
        for mem in guild.members:
            if key in (mem.name.lower(), mem.display_name.lower(), (mem.global_name or "").lower()):
                return mem
        partial = [mem for mem in guild.members if key and (key in mem.name.lower() or key in mem.display_name.lower())]
        if len(partial) == 1:
            return partial[0]
        raise Refused(f"no member matches '{query}'")

    # ---------- permission checks ----------
    @staticmethod
    def need(member: discord.Member, perm: str):
        if not getattr(member.guild_permissions, perm, False):
            raise Refused(f"{member.display_name} doesn't have the {perm.replace('_', ' ').title()} permission")

    @staticmethod
    def role_ok(author: discord.Member, role: discord.Role):
        guild = author.guild
        if role.is_default() or role.managed:
            raise Refused(f"{role.name} can't be managed")
        if role >= guild.me.top_role:
            raise Refused(f"{role.name} is above Azi's own role")
        if author.id != guild.owner_id and role >= author.top_role:
            raise Refused(f"{role.name} is not below {author.display_name}'s highest role")

    @staticmethod
    def member_ok(author: discord.Member, target: discord.Member):
        guild = author.guild
        if target.id == guild.owner_id or target == guild.me:
            raise Refused("that member can't be targeted")
        if author.id != guild.owner_id and target.top_role >= author.top_role:
            raise Refused(f"{target.display_name} is not below {author.display_name} in the role list")
        if target.top_role >= guild.me.top_role:
            raise Refused(f"{target.display_name} is above Azi in the role list")

    def private_overwrites(self, guild: discord.Guild) -> dict:
        ow = {guild.default_role: discord.PermissionOverwrite(view_channel=False),
              guild.me: discord.PermissionOverwrite(view_channel=True)}
        for r in guild.roles:
            if not r.managed and (r.permissions.manage_messages or r.permissions.moderate_members) \
                    and not r.permissions.administrator:
                ow[r] = discord.PermissionOverwrite(view_channel=True)
        return ow

    # ---------- the tools ----------
    async def do(self, name: str, a: dict, message: discord.Message, confirms: list) -> str:
        guild, author = message.guild, message.author
        why = f"Azi, asked by {author} ({author.id})"

        if name in ("create_channel", "create_category", "edit_channel", "lock_channel", "delete_channel"):
            self.need(author, "manage_channels")
        if name in ("create_role", "edit_role", "delete_role", "give_role", "remove_role"):
            self.need(author, "manage_roles")

        if name == "create_channel":
            cat = self.find_channel(guild, a["category"], True) if a.get("category") else None
            ow = self.private_overwrites(guild) if a.get("private") else discord.utils.MISSING
            if a.get("kind") == "voice":
                ch = await guild.create_voice_channel(a["name"][:100], category=cat, overwrites=ow, reason=why)
            else:
                ch = await guild.create_text_channel(a["name"][:100], category=cat, topic=(a.get("topic") or None),
                                                     overwrites=ow, reason=why)
            await self.audit(guild, author, f"created {ch.mention}" + (f" in {cat.name}" if cat else ""))
            return f"Created {ch.mention} ({'voice' if a.get('kind') == 'voice' else 'text'})" + (f" in {cat.name}" if cat else "")

        if name == "create_category":
            ow = self.private_overwrites(guild) if a.get("private") else discord.utils.MISSING
            cat = await guild.create_category(a["name"][:100], overwrites=ow, reason=why)
            await self.audit(guild, author, f"created category {cat.name}")
            return f"Created category {cat.name}"

        if name == "edit_channel":
            ch = self.find_channel(guild, a["channel"], current=message.channel)
            kw = {}
            if a.get("new_name"):
                kw["name"] = a["new_name"][:100]
            if a.get("topic") is not None and isinstance(ch, discord.TextChannel):
                kw["topic"] = a["topic"][:1024]
            if a.get("category"):
                kw["category"] = self.find_channel(guild, a["category"], True)
            if a.get("slowmode_seconds") is not None and isinstance(ch, discord.TextChannel):
                kw["slowmode_delay"] = max(0, min(21600, int(a["slowmode_seconds"])))
            if not kw:
                return "Nothing to change"
            await ch.edit(reason=why, **kw)
            await self.audit(guild, author, f"edited {ch.mention}: {', '.join(kw)}")
            return f"Edited {ch.mention}: {', '.join(kw)}"

        if name == "lock_channel":
            ch = self.find_channel(guild, a["channel"], current=message.channel)
            ow = ch.overwrites_for(guild.default_role)
            ow.send_messages = False if a.get("locked") else None
            if isinstance(ch, discord.VoiceChannel):
                ow.connect = False if a.get("locked") else None
            await ch.set_permissions(guild.default_role, overwrite=ow, reason=why)
            state = "Locked" if a.get("locked") else "Unlocked"
            await self.audit(guild, author, f"{state.lower()} {ch.mention}")
            return f"{state} {ch.mention}"

        if name == "delete_channel":
            ch = self.find_channel(guild, a["channel"], current=message.channel)
            reason = self.protected(guild, ch)
            if reason:
                raise Refused(f"{ch.name} is protected ({reason}); delete it by hand in Discord if you really mean it")

            async def action(ch=ch):
                n = ch.name
                await ch.delete(reason=why)
                await self.audit(guild, author, f"deleted channel {n}")
                return f"Deleted {n}."
            where = f" in **{discord.utils.escape_markdown(ch.category.name)}**" if getattr(ch, "category", None) else ""
            confirms.append(("Delete", f"Delete {ch.mention} (**{discord.utils.escape_markdown(ch.name)}**{where})? "
                                       f"This can't be undone. {author.mention}, press Delete only if that's the "
                                       f"right channel.", action))
            return f"Waiting for {author.display_name} to press the confirm button to delete {ch.name}"

        if name == "create_role":
            colour = self.colour(a.get("color"))
            role = await guild.create_role(name=a["name"][:100], colour=colour, hoist=bool(a.get("hoist")),
                                           mentionable=bool(a.get("mentionable")), reason=why)
            await self.audit(guild, author, f"created role {role.mention}")
            return f"Created role {role.name}"

        if name == "edit_role":
            role = self.find_role(guild, a["role"])
            self.role_ok(author, role)
            kw = {}
            if a.get("new_name"):
                kw["name"] = a["new_name"][:100]
            if a.get("color"):
                kw["colour"] = self.colour(a["color"])
            if not kw:
                return "Nothing to change"
            await role.edit(reason=why, **kw)
            await self.audit(guild, author, f"edited role {role.mention}: {', '.join(kw)}")
            return f"Edited role {role.name}"

        if name == "delete_role":
            role = self.find_role(guild, a["role"])
            self.role_ok(author, role)

            async def action(role=role):
                n = role.name
                await role.delete(reason=why)
                await self.audit(guild, author, f"deleted role {n}")
                return f"Deleted the {n} role."
            confirms.append(("Delete", f"Delete the role **{discord.utils.escape_markdown(role.name)}**? "
                                       f"{author.mention}, press the button to confirm.", action))
            return f"Waiting for {author.display_name} to press the confirm button to delete the role {role.name}"

        if name in ("give_role", "remove_role"):
            member, role = self.find_member(guild, a["member"]), self.find_role(guild, a["role"])
            self.role_ok(author, role)
            if name == "give_role":
                await member.add_roles(role, reason=why)
                await self.audit(guild, author, f"gave {role.mention} to {member.mention}")
                return f"Gave {role.name} to {member.display_name}"
            await member.remove_roles(role, reason=why)
            await self.audit(guild, author, f"took {role.mention} from {member.mention}")
            return f"Took {role.name} from {member.display_name}"

        if name == "timeout_member":
            self.need(author, "moderate_members")
            member = self.find_member(guild, a["member"])
            self.member_ok(author, member)
            minutes = max(0, min(40320, int(a.get("minutes") or 0)))
            until = discord.utils.utcnow() + timedelta(minutes=minutes) if minutes else None
            await member.timeout(until, reason=f"{why}: {a.get('reason') or 'no reason'}")
            await self.audit(guild, author, f"timed out {member.mention} for {minutes} min" if minutes
                             else f"removed the timeout of {member.mention}")
            return f"Timed out {member.display_name} for {minutes} minutes" if minutes else \
                f"Removed {member.display_name}'s timeout"

        if name == "remember":
            note = re.sub(r"\s+", " ", str(a.get("note") or "")).strip()[:300]
            if not note:
                return "Nothing to remember"
            if re.search(r"(password|heslo|token|api.?key)\W*[:=]", note, re.I):
                raise Refused("that looks like a secret; secrets don't go into memory")
            about = str(a.get("about") or "").strip()[:60]
            cur = db.execute("INSERT INTO azi_memory (guild_id, about, note, by_id, created_at) VALUES (?,?,?,?,?)",
                             (guild.id, about, note, author.id, now()))
            db.execute("DELETE FROM azi_memory WHERE guild_id=? AND id NOT IN (SELECT id FROM azi_memory "
                       "WHERE guild_id=? ORDER BY id DESC LIMIT ?)", (guild.id, guild.id, MEMORY_MAX))
            db.commit()
            return f"Saved as note #{cur.lastrowid}"

        if name == "forget":
            row = db.execute("SELECT * FROM azi_memory WHERE guild_id=? AND id=?",
                             (guild.id, int(a.get("note_id") or 0))).fetchone()
            if row is None:
                return "There's no note with that number"
            if row["by_id"] != author.id and not author.guild_permissions.manage_messages:
                raise Refused(f"only the person who added note #{row['id']} or staff can make me forget it")
            db.execute("DELETE FROM azi_memory WHERE id=?", (row["id"],))
            db.commit()
            return f"Forgot note #{row['id']}"

        if name == "send_message":
            self.need(author, "manage_messages")
            ch = self.find_channel(guild, a["channel"], current=message.channel)
            if not isinstance(ch, discord.TextChannel) or not ch.permissions_for(author).send_messages:
                raise Refused(f"{author.display_name} can't post in that channel")
            from modules import _embeds
            e, files = None, []
            if a.get("use_attached_image"):
                images = self.attached_images(message)
                if not images:
                    return "Failed: there's no image attached to their message"
                # re-uploaded with the post: Discord's links to attachments expire after a while
                files = [discord.File(io.BytesIO(await images[0].read()), filename="image.png")]
            if files or any(a.get(k) for k in ("embed_title", "embed_text", "embed_image_url", "embed_footer")):
                e, error = _embeds.build(guild, a.get("embed_title") or "", a.get("embed_text") or "",
                                         a.get("embed_color") or "", footer=a.get("embed_footer") or "",
                                         image_url="" if files else (a.get("embed_image_url") or ""),
                                         has_upload=bool(files))
                if e is None:
                    return f"Failed: {error}"
            text = _embeds.emojis((a.get("text") or "").strip(), guild)[:2000] or None
            if text is None and e is None:
                return "Failed: nothing to post (no text and no embed)"
            await ch.send(text, embed=e, files=files, allowed_mentions=discord.AllowedMentions.none())
            return f"Posted in {ch.mention}" + (" (with an embed" + (" and the attached image)" if files else ")")
                                                if e else "")

        return f"Unknown tool {name}"

    @staticmethod
    def attached_images(message) -> list:
        """Images on the request itself, or on the message it replies to."""
        found = [a for a in getattr(message, "attachments", None) or []
                 if (a.content_type or "").startswith("image/")]
        ref = getattr(message, "reference", None)
        if not found and ref is not None and isinstance(ref.resolved, discord.Message):
            found = [a for a in ref.resolved.attachments if (a.content_type or "").startswith("image/")]
        return found

    @staticmethod
    def protected(guild: discord.Guild, ch) -> Optional[str]:
        """Why a channel must not be deleted through Azi, or None."""
        if ch in (guild.system_channel, guild.rules_channel, guild.public_updates_channel,
                  getattr(guild, "safety_alerts_channel", None), guild.afk_channel):
            return "it's one of the server's own channels"
        if any(get_setting(guild.id, key) == ch.id for key in PROTECTED_SETTINGS):
            return "it's set up in Azi's dashboard"
        if PROTECTED_NAMES.search(ch.name):
            return "important channel name"
        if isinstance(ch, discord.CategoryChannel) and ch.channels:
            return "the category still has channels in it"
        return None

    @staticmethod
    def colour(value: Optional[str]) -> discord.Colour:
        m = re.match(r"^#?([0-9a-fA-F]{6})$", (value or "").strip())
        return discord.Colour(int(m.group(1), 16)) if m else discord.Colour.default()

    async def audit(self, guild: discord.Guild, author: discord.Member, what: str):
        e = discord.Embed(description=f"{author.mention} asked Azi: {what}", color=COLOR)
        e.set_author(name="Azi agent")
        await send_log(guild, embed=e)


async def setup(bot: commands.Bot):
    await bot.add_cog(Agent(bot))
