"""Voice module: Azi joins voice calls with people and says out loud who joined.

Talks with the sleek persona's voice: Orpheus "hannah" through the same Groq key the userbot uses
(see modules/_ai.py, or VOICE_API_KEY in Azi's own .env), and falls back to free edge-tts (Aria) if that fails.
Everything is set on the Voice page of the dashboard and is off until you turn it on there."""
import asyncio
import logging
import os
import re
import tempfile
import time
from collections import OrderedDict
from typing import Dict, Optional

import aiohttp
import discord
from discord.ext import commands

from modules import _ai
from modules._db import get_setting
from modules._util import embed

try:
    import edge_tts
except ImportError:  # optional
    edge_tts = None

log = logging.getLogger("voice")

API_KEY = os.getenv("VOICE_API_KEY") or _ai.API_KEY
API_URL = (os.getenv("VOICE_BASE_URL") or _ai.API_URL).rstrip("/")
TTS_MODEL = os.getenv("VOICE_TTS_MODEL", "canopylabs/orpheus-v1-english")
VOICES = ["hannah", "autumn", "diana", "austin", "daniel", "troy"]  # Orpheus voices, hannah = sleek
EDGE_VOICE = os.getenv("VOICE_EDGE_VOICE", "en-US-AriaNeural")       # sleek's backup voice
LEAVE_AFTER = 5          # seconds alone before Azi leaves the call
CACHE_SIZE = 64          # "Kuba joined" is said a lot, no need to pay for it every time
NAME_JUNK = re.compile(r"[^\w\s'.-]", re.UNICODE)


def spoken_name(member: discord.Member) -> str:
    """Display names are full of symbols and emoji; keep what a voice can actually say."""
    name = NAME_JUNK.sub(" ", member.display_name).replace("_", " ")
    name = re.sub(r"\s+", " ", name).strip(" .-'")
    if not name:
        name = NAME_JUNK.sub(" ", member.name).replace("_", " ").strip() or "someone"
    return name[:40]


def humans(channel) -> int:
    return sum(1 for m in channel.members if not m.bot)


class Voice(commands.Cog, name="Voice"):
    """Azi joins calls and says who joined."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.queues: Dict[int, asyncio.Queue] = {}
        self.players: Dict[int, asyncio.Task] = {}
        self.leave_tasks: Dict[int, asyncio.Task] = {}
        self.cache: "OrderedDict[tuple, str]" = OrderedDict()
        self.groq_cooldown = 0.0
        self.http: Optional[aiohttp.ClientSession] = None

    async def cog_load(self):
        self.http = aiohttp.ClientSession()

    async def cog_unload(self):
        for t in list(self.players.values()) + list(self.leave_tasks.values()):
            t.cancel()
        for vc in list(self.bot.voice_clients):
            try:
                await vc.disconnect(force=True)
            except Exception:
                pass
        if self.http:
            await self.http.close()
        for path in self.cache.values():
            try:
                os.unlink(path)
            except OSError:
                pass

    # ---------- settings ----------
    @staticmethod
    def enabled(guild: discord.Guild) -> bool:
        return bool(get_setting(guild.id, "voice_enabled", False))

    @staticmethod
    def watched(channel) -> bool:
        ids = get_setting(channel.guild.id, "voice_channel_ids", []) or []
        return not ids or channel.id in ids

    # ---------- text to speech ----------
    async def tts(self, text: str, voice: str) -> Optional[str]:
        key = (text.lower(), voice)
        if key in self.cache and os.path.exists(self.cache[key]):
            self.cache.move_to_end(key)
            return self.cache[key]
        path = None
        if API_KEY and time.time() > self.groq_cooldown:
            path = await self.tts_groq(text, voice)
        if path is None:
            path = await self.tts_edge(text)
        if path:
            self.cache[key] = path
            while len(self.cache) > CACHE_SIZE:
                _, old = self.cache.popitem(last=False)
                try:
                    os.unlink(old)
                except OSError:
                    pass
        return path

    async def tts_groq(self, text: str, voice: str) -> Optional[str]:
        payload = {"model": TTS_MODEL, "input": text, "voice": voice, "response_format": "wav"}
        try:
            async with self.http.post(f"{API_URL}/audio/speech", json=payload,
                                      headers={"Authorization": f"Bearer {API_KEY}"},
                                      timeout=aiohttp.ClientTimeout(total=20)) as r:
                if r.status != 200:
                    log.warning("orpheus tts failed (%s): %s", r.status, (await r.text())[:200])
                    # rate limit or quota: use the free voice for a while
                    self.groq_cooldown = time.time() + (120 if r.status == 429 else 600)
                    return None
                audio = await r.read()
        except Exception:
            log.exception("orpheus tts request failed")
            self.groq_cooldown = time.time() + 120
            return None
        fd, path = tempfile.mkstemp(prefix="azi-", suffix=".wav")
        with os.fdopen(fd, "wb") as f:
            f.write(audio)
        return path

    async def tts_edge(self, text: str) -> Optional[str]:
        if edge_tts is None:
            log.error("no voice available: no Groq key works and edge-tts isn't installed")
            return None
        fd, path = tempfile.mkstemp(prefix="azi-", suffix=".mp3")
        os.close(fd)
        try:
            await edge_tts.Communicate(text, EDGE_VOICE).save(path)
            return path
        except Exception:
            log.exception("edge tts failed")
            os.unlink(path)
            return None

    # ---------- speaking ----------
    def speak(self, guild: discord.Guild, text: str):
        q = self.queues.setdefault(guild.id, asyncio.Queue())
        if q.qsize() < 5:  # a raid of joins shouldn't turn into a minute of names
            q.put_nowait(text)
        task = self.players.get(guild.id)
        if task is None or task.done():
            self.players[guild.id] = asyncio.create_task(self.player(guild))

    async def player(self, guild: discord.Guild):
        q = self.queues[guild.id]
        while not q.empty():
            text = q.get_nowait()
            vc = guild.voice_client
            if vc is None or not vc.is_connected():
                return
            voice = get_setting(guild.id, "voice_voice", "hannah")
            path = await self.tts(text, voice if voice in VOICES else "hannah")
            if path is None:
                continue
            done = asyncio.Event()
            try:
                vc.play(discord.FFmpegPCMAudio(path),
                        after=lambda _e: self.bot.loop.call_soon_threadsafe(done.set))
            except Exception:
                log.exception("couldn't play in %s", guild.name)
                return
            try:
                await asyncio.wait_for(done.wait(), timeout=30)
            except asyncio.TimeoutError:
                vc.stop()

    # ---------- following people ----------
    async def connect_to(self, channel: discord.VoiceChannel) -> Optional[discord.VoiceClient]:
        vc = channel.guild.voice_client
        perms = channel.permissions_for(channel.guild.me)
        if not (perms.connect and perms.speak):
            return None
        try:
            if vc and vc.is_connected():
                if vc.channel != channel:
                    await vc.move_to(channel)
                return vc
            return await channel.connect(self_deaf=True, timeout=20)
        except Exception:
            log.exception("couldn't join %s in %s", channel, channel.guild.name)
            return None

    def schedule_leave_check(self, guild: discord.Guild):
        old = self.leave_tasks.get(guild.id)
        if old and not old.done():
            old.cancel()
        self.leave_tasks[guild.id] = asyncio.create_task(self.leave_if_alone(guild))

    async def leave_if_alone(self, guild: discord.Guild):
        await asyncio.sleep(LEAVE_AFTER)
        vc = guild.voice_client
        if vc is None or not vc.is_connected() or humans(vc.channel):
            return
        # someone else still in a call Azi watches? go there instead of leaving
        busy = [c for c in guild.voice_channels if c != vc.channel and humans(c) and self.watched(c)]
        if busy and self.enabled(guild):
            target = max(busy, key=humans)
            await self.connect_to(target)
            return
        await vc.disconnect(force=False)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState,
                                    after: discord.VoiceState):
        guild = member.guild
        if member.bot or before.channel == after.channel:
            return
        vc = guild.voice_client
        if not self.enabled(guild):
            if vc and vc.is_connected():
                await vc.disconnect(force=False)
            return

        joined, left = after.channel, before.channel
        if joined is not None and self.watched(joined):
            here = vc is not None and vc.is_connected() and vc.channel == joined
            if not here and (vc is None or not vc.is_connected() or humans(vc.channel) == 0):
                vc = await self.connect_to(joined)
                here = vc is not None
                if here:
                    await asyncio.sleep(1)  # let the connection settle before talking
            if here and get_setting(guild.id, "voice_announce_joins", True):
                self.speak(guild, f"{spoken_name(member)} joined")

        if left is not None and vc is not None and vc.is_connected() and vc.channel == left:
            if humans(left) == 0:
                self.schedule_leave_check(guild)
            elif get_setting(guild.id, "voice_announce_leaves", False):
                self.speak(guild, f"{spoken_name(member)} left")

    # ---------- commands ----------
    @commands.command(name="join", help="Makes Azi join your voice channel")
    @commands.guild_only()
    async def join_cmd(self, ctx: commands.Context):
        if not self.enabled(ctx.guild):
            return await ctx.send(embed=embed("Voice is off on this server. Turn it on in the dashboard."))
        channel = ctx.author.voice.channel if ctx.author.voice else None
        if channel is None:
            return await ctx.send(embed=embed("Join a voice channel first."))
        if await self.connect_to(channel) is None:
            return await ctx.send(embed=embed("I can't join or talk in that channel."))
        await ctx.send(embed=embed(f"Joined {channel.mention}."))

    @commands.command(name="leave", aliases=["dc"], help="Makes Azi leave the voice channel")
    @commands.guild_only()
    async def leave_cmd(self, ctx: commands.Context):
        vc = ctx.guild.voice_client
        if vc is None:
            return await ctx.send(embed=embed("I'm not in a call."))
        await vc.disconnect(force=False)
        await ctx.send(embed=embed("Left the call."))

    @commands.command(name="say", help="Azi says something out loud in the call", usage="<text>")
    @commands.guild_only()
    @commands.has_permissions(move_members=True)
    async def say_cmd(self, ctx: commands.Context, *, text: str):
        vc = ctx.guild.voice_client
        if vc is None or not vc.is_connected():
            return await ctx.send(embed=embed(f"I'm not in a call. Use `{ctx.clean_prefix}join` first."))
        self.speak(ctx.guild, text[:300])
        await ctx.message.add_reaction("\N{SPEAKER WITH THREE SOUND WAVES}")


async def setup(bot: commands.Bot):
    await bot.add_cog(Voice(bot))
