"""Server logs: every change in the server goes to the log channel, including deleted messages.

Attachments are cached on disk for 48h so deleted media can still be logged (Discord deletes the
original file together with the message)."""
import io
import pathlib
import time
from datetime import timedelta
from typing import List, Optional

import discord
from discord.ext import commands, tasks

from modules._db import get_setting
from modules._util import COLOR, fmt_duration, send_log

CACHE = pathlib.Path(__file__).resolve().parent.parent / "data" / "media_cache"
CACHE_HOURS = 48
CACHE_MAX_BYTES = 1_000_000_000      # 1 GB on disk at most
CACHE_FILE_MAX = 10 * 1024 * 1024    # same as Discord's upload limit


def ts(dt) -> str:
    return f"<t:{int(dt.timestamp())}:R>" if dt else "unknown"


def who(user) -> str:
    return f"{user.mention} `{user}` ({user.id})" if user else "unknown"


def clip(text: Optional[str], n: int = 1000) -> str:
    text = text or "*(no text)*"
    return text if len(text) <= n else text[: n - 3] + "..."


class ServerLogs(commands.Cog, name="Server Logs"):
    """Logs every change in the server."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        CACHE.mkdir(parents=True, exist_ok=True)

    async def cog_load(self):
        self.prune_cache.start()

    async def cog_unload(self):
        self.prune_cache.cancel()

    # ---------- helpers ----------
    def ignored(self, guild: Optional[discord.Guild], channel_id: Optional[int] = None) -> bool:
        if guild is None:
            return True
        return channel_id is not None and channel_id in {get_setting(guild.id, "log_channel_id"),
                                                         get_setting(guild.id, "feedback_media_channel_id"),
                                                         get_setting(guild.id, "feedback_log_channel_id")}

    async def log(self, guild: discord.Guild, title: str, description: str = None, fields=(),
                  thumb: str = None, files: List[discord.File] = None, footer: str = None):
        e = discord.Embed(title=title, description=description, color=COLOR, timestamp=discord.utils.utcnow())
        for name, value, inline in fields:
            e.add_field(name=name, value=clip(str(value), 1024), inline=inline)
        if thumb:
            e.set_thumbnail(url=thumb)
        if footer:
            e.set_footer(text=footer)
        await send_log(guild, embed=e, files=files)

    async def executor(self, guild: discord.Guild, action: discord.AuditLogAction, target_id: int = None,
                       within: int = 20) -> Optional[discord.AuditLogEntry]:
        """Best guess at who did something, from the audit log."""
        if not guild.me.guild_permissions.view_audit_log:
            return None
        try:
            async for entry in guild.audit_logs(limit=6, action=action):
                if (discord.utils.utcnow() - entry.created_at).total_seconds() > within:
                    break
                if target_id is None or getattr(entry.target, "id", None) == target_id:
                    return entry
        except discord.HTTPException:
            pass
        return None

    def by(self, entry: Optional[discord.AuditLogEntry]):
        if entry is None:
            return []
        rows = [("By", who(entry.user), True)]
        if entry.reason:
            rows.append(("Reason", entry.reason, False))
        return rows

    # ---------- media cache ----------
    @commands.Cog.listener("on_message")
    async def cache_media(self, message: discord.Message):
        if message.guild is None or message.author.bot or not message.attachments:
            return
        for i, a in enumerate(message.attachments):
            if a.size > CACHE_FILE_MAX:
                continue
            try:
                await a.save(CACHE / f"{message.id}_{i}_{a.filename}")
            except (discord.HTTPException, OSError):
                pass

    def cached_files(self, message_id: int) -> List[discord.File]:
        return [discord.File(p, filename=p.name.split("_", 2)[-1])
                for p in sorted(CACHE.glob(f"{message_id}_*"))][:10]

    @tasks.loop(hours=1)
    async def prune_cache(self):
        cutoff = time.time() - CACHE_HOURS * 3600
        files = sorted(CACHE.glob("*"), key=lambda p: p.stat().st_mtime)
        total = sum(p.stat().st_size for p in files)
        for p in files:
            if p.stat().st_mtime < cutoff or total > CACHE_MAX_BYTES:
                total -= p.stat().st_size
                p.unlink(missing_ok=True)

    # ---------- messages ----------
    @commands.Cog.listener()
    async def on_message_delete(self, message: discord.Message):
        if self.ignored(message.guild, message.channel.id) or message.author.bot:
            return
        entry = await self.executor(message.guild, discord.AuditLogAction.message_delete, message.author.id, 30)
        fields = [("Author", who(message.author), True), ("Channel", message.channel.mention, True),
                  ("Sent", ts(message.created_at), True), ("Content", clip(message.content), False)]
        if message.attachments:
            fields.append(("Attachments", "\n".join(a.filename for a in message.attachments), False))
        if message.stickers:
            fields.append(("Stickers", ", ".join(s.name for s in message.stickers), False))
        if entry:
            fields.append(("Deleted by", who(entry.user), True))
        await self.log(message.guild, "message deleted", fields=fields, thumb=message.author.display_avatar.url,
                       files=self.cached_files(message.id), footer=f"Message ID {message.id}")

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent):
        if payload.cached_message is not None or payload.guild_id is None:
            return  # cached ones are handled above
        guild = self.bot.get_guild(payload.guild_id)
        if self.ignored(guild, payload.channel_id):
            return
        await self.log(guild, "message deleted",
                       "An older message was deleted. It's from before the bot started, so the content isn't known.",
                       fields=[("Channel", f"<#{payload.channel_id}>", True)],
                       files=self.cached_files(payload.message_id), footer=f"Message ID {payload.message_id}")

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent):
        guild = self.bot.get_guild(payload.guild_id) if payload.guild_id else None
        if self.ignored(guild, payload.channel_id):
            return
        lines = []
        for m in sorted(payload.cached_messages, key=lambda m: m.created_at):
            files = f" [files: {', '.join(a.filename for a in m.attachments)}]" if m.attachments else ""
            lines.append(f"[{m.created_at:%Y-%m-%d %H:%M:%S}] {m.author} ({m.author.id}): {m.content}{files}")
        unknown = len(payload.message_ids) - len(payload.cached_messages)
        if unknown:
            lines.append(f"... and {unknown} older message(s) the bot hadn't seen")
        data = "\n".join(lines).encode("utf-8")
        await self.log(guild, "messages bulk deleted",
                       fields=[("Channel", f"<#{payload.channel_id}>", True),
                               ("Count", len(payload.message_ids), True)],
                       files=[discord.File(io.BytesIO(data), filename="deleted-messages.txt")])

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message):
        if self.ignored(after.guild, after.channel.id) or after.author.bot or before.content == after.content:
            return
        await self.log(after.guild, "message edited",
                       f"[Jump to message]({after.jump_url})",
                       fields=[("Author", who(after.author), True), ("Channel", after.channel.mention, True),
                               ("Before", clip(before.content), False), ("After", clip(after.content), False)],
                       thumb=after.author.display_avatar.url, footer=f"Message ID {after.id}")

    # ---------- members ----------
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        age = discord.utils.utcnow() - member.created_at
        fields = [("Member", who(member), False), ("Account created", ts(member.created_at), True),
                  ("Member count", member.guild.member_count, True)]
        if age < timedelta(days=7):
            fields.append(("Heads-up", f"New account, only {fmt_duration(age)} old", False))
        await self.log(member.guild, "member joined", fields=fields, thumb=member.display_avatar.url)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        kick = await self.executor(member.guild, discord.AuditLogAction.kick, member.id)
        roles = [r.mention for r in member.roles if not r.is_default()]
        fields = [("Member", who(member), False), ("Joined", ts(member.joined_at), True),
                  ("Roles", " ".join(roles) or "none", False)]
        await self.log(member.guild, "member kicked" if kick else "member left",
                       fields=fields + self.by(kick), thumb=member.display_avatar.url)

    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: discord.User):
        entry = await self.executor(guild, discord.AuditLogAction.ban, user.id)
        await self.log(guild, "member banned", fields=[("User", who(user), False)] + self.by(entry),
                       thumb=user.display_avatar.url)

    @commands.Cog.listener()
    async def on_member_unban(self, guild: discord.Guild, user: discord.User):
        entry = await self.executor(guild, discord.AuditLogAction.unban, user.id)
        await self.log(guild, "member unbanned", fields=[("User", who(user), False)] + self.by(entry),
                       thumb=user.display_avatar.url)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        guild = after.guild
        if before.nick != after.nick:
            entry = await self.executor(guild, discord.AuditLogAction.member_update, after.id)
            await self.log(guild, "nickname changed",
                           fields=[("Member", who(after), False), ("Before", before.nick or "*(none)*", True),
                                   ("After", after.nick or "*(none)*", True)] + self.by(entry))
        added = [r for r in after.roles if r not in before.roles]
        removed = [r for r in before.roles if r not in after.roles]
        if added or removed:
            entry = await self.executor(guild, discord.AuditLogAction.member_role_update, after.id)
            fields = [("Member", who(after), False)]
            if added:
                fields.append(("Added", " ".join(r.mention for r in added), False))
            if removed:
                fields.append(("Removed", " ".join(r.mention for r in removed), False))
            await self.log(guild, "roles changed", fields=fields + self.by(entry))
        if before.timed_out_until != after.timed_out_until:
            entry = await self.executor(guild, discord.AuditLogAction.member_update, after.id)
            until = after.timed_out_until
            text = f"until {ts(until)}" if until and until > discord.utils.utcnow() else "removed"
            await self.log(guild, "timeout " + ("set" if text != "removed" else "removed"),
                           fields=[("Member", who(after), False), ("Timeout", text, True)] + self.by(entry))
        if before.premium_since != after.premium_since:
            await self.log(guild, "boosted the server" if after.premium_since else "stopped boosting",
                           fields=[("Member", who(after), False)])

    @commands.Cog.listener()
    async def on_user_update(self, before: discord.User, after: discord.User):
        if before.name == after.name and before.global_name == after.global_name and before.avatar == after.avatar:
            return
        for guild in self.bot.guilds:
            if guild.get_member(after.id) is None:
                continue
            fields = [("User", who(after), False)]
            if before.name != after.name:
                fields.append(("Username", f"{before.name} → {after.name}", False))
            if before.global_name != after.global_name:
                fields.append(("Display name", f"{before.global_name} → {after.global_name}", False))
            if before.avatar != after.avatar:
                fields.append(("Avatar", "changed", True))
            await self.log(guild, "profile changed", fields=fields, thumb=after.display_avatar.url)

    # ---------- channels ----------
    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel):
        entry = await self.executor(channel.guild, discord.AuditLogAction.channel_create, channel.id)
        await self.log(channel.guild, "channel created",
                       fields=[("Channel", f"{channel.mention} `{channel.name}`", True),
                               ("Type", str(channel.type), True),
                               ("Category", channel.category.name if channel.category else "none", True)]
                       + self.by(entry))

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel):
        if self.ignored(channel.guild, channel.id):
            return
        entry = await self.executor(channel.guild, discord.AuditLogAction.channel_delete, channel.id)
        await self.log(channel.guild, "channel deleted",
                       fields=[("Channel", f"`#{channel.name}` ({channel.id})", True),
                               ("Type", str(channel.type), True)] + self.by(entry))

    @commands.Cog.listener()
    async def on_guild_channel_update(self, before: discord.abc.GuildChannel, after: discord.abc.GuildChannel):
        changes = []
        for attr, label in (("name", "Name"), ("topic", "Topic"), ("slowmode_delay", "Slowmode"),
                            ("nsfw", "NSFW"), ("category", "Category"), ("user_limit", "User limit"),
                            ("bitrate", "Bitrate")):
            b, a = getattr(before, attr, None), getattr(after, attr, None)
            if b != a:
                changes.append((label, f"{b} → {a}", False))
        if before.overwrites != after.overwrites:
            changes.append(("Permissions", "channel permissions were changed", False))
        if not changes:
            return
        entry = await self.executor(after.guild, discord.AuditLogAction.channel_update, after.id)
        if entry is None and before.overwrites != after.overwrites:
            for action in (discord.AuditLogAction.overwrite_update, discord.AuditLogAction.overwrite_create,
                           discord.AuditLogAction.overwrite_delete):
                entry = await self.executor(after.guild, action, after.id)
                if entry:
                    break
        await self.log(after.guild, "channel updated",
                       fields=[("Channel", after.mention, False)] + changes + self.by(entry))

    # ---------- roles ----------
    @commands.Cog.listener()
    async def on_guild_role_create(self, role: discord.Role):
        entry = await self.executor(role.guild, discord.AuditLogAction.role_create, role.id)
        await self.log(role.guild, "role created", fields=[("Role", f"{role.mention} `{role.name}`", False)]
                       + self.by(entry))

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role):
        entry = await self.executor(role.guild, discord.AuditLogAction.role_delete, role.id)
        await self.log(role.guild, "role deleted", fields=[("Role", f"`{role.name}` ({role.id})", False)]
                       + self.by(entry))

    @commands.Cog.listener()
    async def on_guild_role_update(self, before: discord.Role, after: discord.Role):
        changes = []
        if before.name != after.name:
            changes.append(("Name", f"{before.name} → {after.name}", False))
        if before.colour != after.colour:
            changes.append(("Color", f"{before.colour} → {after.colour}", True))
        if before.hoist != after.hoist:
            changes.append(("Shown separately", f"{before.hoist} → {after.hoist}", True))
        if before.mentionable != after.mentionable:
            changes.append(("Mentionable", f"{before.mentionable} → {after.mentionable}", True))
        if before.permissions != after.permissions:
            b, a = dict(before.permissions), dict(after.permissions)
            granted = [k for k in a if a[k] and not b.get(k)]
            revoked = [k for k in a if b.get(k) and not a[k]]
            if granted:
                changes.append(("Permissions granted", ", ".join(granted), False))
            if revoked:
                changes.append(("Permissions removed", ", ".join(revoked), False))
        if not changes:
            return  # position shuffles fire this a lot, not worth logging
        entry = await self.executor(after.guild, discord.AuditLogAction.role_update, after.id)
        await self.log(after.guild, "role updated", fields=[("Role", after.mention, False)] + changes + self.by(entry))

    # ---------- server ----------
    @commands.Cog.listener()
    async def on_guild_update(self, before: discord.Guild, after: discord.Guild):
        changes = []
        for attr, label in (("name", "Name"), ("icon", "Icon"), ("banner", "Banner"), ("owner_id", "Owner"),
                            ("verification_level", "Verification level"),
                            ("explicit_content_filter", "Content filter"), ("afk_channel", "AFK channel"),
                            ("system_channel", "System channel"), ("rules_channel", "Rules channel"),
                            ("vanity_url_code", "Vanity URL"), ("description", "Description")):
            b, a = getattr(before, attr, None), getattr(after, attr, None)
            if b != a:
                changes.append((label, "changed" if attr in ("icon", "banner") else f"{b} → {a}", False))
        if not changes:
            return
        entry = await self.executor(after, discord.AuditLogAction.guild_update)
        await self.log(after, "server updated", fields=changes + self.by(entry))

    @commands.Cog.listener()
    async def on_guild_emojis_update(self, guild: discord.Guild, before, after):
        added = [e for e in after if e not in before]
        removed = [e for e in before if e not in after]
        fields = []
        if added:
            fields.append(("Added", " ".join(str(e) for e in added), False))
        if removed:
            fields.append(("Removed", ", ".join(f"`{e.name}`" for e in removed), False))
        if fields:
            await self.log(guild, "emojis changed", fields=fields)

    @commands.Cog.listener()
    async def on_guild_stickers_update(self, guild: discord.Guild, before, after):
        added = [s.name for s in after if s not in before]
        removed = [s.name for s in before if s not in after]
        if added or removed:
            await self.log(guild, "stickers changed",
                           fields=[("Added", ", ".join(added) or "-", True), ("Removed", ", ".join(removed) or "-", True)])

    @commands.Cog.listener()
    async def on_invite_create(self, invite: discord.Invite):
        if invite.guild is None or not isinstance(invite.guild, discord.Guild):
            return
        uses = invite.max_uses or "unlimited"
        expires = fmt_duration(invite.max_age) if invite.max_age else "never"
        await self.log(invite.guild, "invite created",
                       fields=[("Code", invite.code, True), ("By", who(invite.inviter), True),
                               ("Channel", invite.channel.mention if invite.channel else "-", True),
                               ("Max uses", uses, True), ("Expires", expires, True)])

    @commands.Cog.listener()
    async def on_invite_delete(self, invite: discord.Invite):
        if invite.guild is None or not isinstance(invite.guild, discord.Guild):
            return
        await self.log(invite.guild, "invite deleted", fields=[("Code", invite.code, True)])

    @commands.Cog.listener()
    async def on_webhooks_update(self, channel: discord.abc.GuildChannel):
        await self.log(channel.guild, "webhooks changed", fields=[("Channel", channel.mention, True)])

    # ---------- threads ----------
    @commands.Cog.listener()
    async def on_thread_create(self, thread: discord.Thread):
        await self.log(thread.guild, "thread created",
                       fields=[("Thread", f"{thread.mention} `{thread.name}`", False),
                               ("Parent", thread.parent.mention if thread.parent else "-", True),
                               ("By", f"<@{thread.owner_id}>", True)])

    @commands.Cog.listener()
    async def on_thread_delete(self, thread: discord.Thread):
        await self.log(thread.guild, "thread deleted",
                       fields=[("Thread", f"`{thread.name}` ({thread.id})", False),
                               ("Parent", thread.parent.mention if thread.parent else "-", True)])

    # ---------- voice ----------
    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState,
                                    after: discord.VoiceState):
        guild = member.guild
        if before.channel != after.channel:
            if before.channel is None:
                title, text = "joined voice", after.channel.mention
            elif after.channel is None:
                title, text = "left voice", before.channel.mention
            else:
                title, text = "switched voice", f"{before.channel.mention} → {after.channel.mention}"
            await self.log(guild, title, fields=[("Member", who(member), False), ("Channel", text, False)])
        if before.mute != after.mute or before.deaf != after.deaf:
            what = []
            if before.mute != after.mute:
                what.append("server muted" if after.mute else "server unmuted")
            if before.deaf != after.deaf:
                what.append("server deafened" if after.deaf else "server undeafened")
            entry = await self.executor(guild, discord.AuditLogAction.member_update, member.id)
            await self.log(guild, ", ".join(what), fields=[("Member", who(member), False)] + self.by(entry))


async def setup(bot: commands.Bot):
    await bot.add_cog(ServerLogs(bot))
