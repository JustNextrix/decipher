"""Voice module: Azi joins voice calls, says who joined, and can talk with people like the userbot does.

Speaking: Orpheus "hannah" (sleek's voice) through the same Groq key the userbot uses
(see modules/_ai.py, or VOICE_API_KEY in Azi's own .env); free edge-tts (Aria / Vlasta) as backup.
Listening: discord.py 2.7 doesn't receive voice, so the packets are read here: transport decryption
(aead_xchacha20_poly1305_rtpsize), DAVE end-to-end decryption with the call's own session, Opus decoding,
then Groq Whisper. Azi answers when someone says her name, and for a few seconds after she spoke.
Everything is set on the Voice page of the dashboard and is off until you turn it on there."""
import array
import asyncio
import io
import json
import logging
import os
import re
import shutil
import struct
import tempfile
import threading
import time
import wave
from collections import OrderedDict, defaultdict, deque
from types import SimpleNamespace
from typing import Deque, Dict, List, Optional

import aiohttp
import discord
from discord.ext import commands, tasks

from modules import _ai
from modules._db import get_setting
from modules._util import embed

try:
    import edge_tts
except ImportError:  # optional
    edge_tts = None
try:
    import nacl.secret
except ImportError:
    nacl = None
try:
    import davey
except ImportError:
    davey = None

log = logging.getLogger("voice")

API_KEY = os.getenv("VOICE_API_KEY") or _ai.API_KEY
API_URL = (os.getenv("VOICE_BASE_URL") or _ai.API_URL).rstrip("/")
TTS_MODEL = os.getenv("VOICE_TTS_MODEL", "canopylabs/orpheus-v1-english")
STT_MODELS = [m for m in os.getenv("VOICE_STT_MODELS", "whisper-large-v3-turbo,whisper-large-v3").split(",") if m]
VOICES = ["hannah", "autumn", "diana", "austin", "daniel", "troy"]  # Orpheus voices, hannah = sleek
EDGE_VOICE = os.getenv("VOICE_EDGE_VOICE", "en-US-AriaNeural")       # sleek's backup voice
EDGE_VOICE_CS = os.getenv("VOICE_EDGE_VOICE_CS", "cs-CZ-VlastaNeural")
LEAVE_AFTER = 5          # seconds alone before Azi leaves the call
CACHE_SIZE = 64          # "Kuba joined" is said a lot, no need to pay for it every time
NAME_JUNK = re.compile(r"[^\w\s'.-]", re.UNICODE)
# join-to-create lobbies: if people get moved out of one right away, Azi follows them instead of staying
LOBBY = re.compile(r"lobby|join.?to.?create|create.?(a.?)?(vc|voice|channel|room)|\+\s*(new|create)|vytvo[řr]", re.I)

# listening
SILENCE_SECS = 0.6       # pause that ends a sentence
MIN_SPEECH_SECS = 0.5
MAX_SPEECH_SECS = 15
FOLLOWUP_SECS = 10       # after Azi spoke, people can answer without saying her name...
FOLLOWUP_MAX = 2         # ...for this many sentences (a quick AI check decides if they're really for her)
STOP = re.compile(r"\b(stop|shut up|be quiet|enough|quiet|ticho|dost|přestaň|prestan|drž hubu|zmlkni|nech toho|stačí)\b", re.I)
BYTES_PER_SEC = 48000 * 2 * 2  # decoded Opus: 48 kHz, stereo, 16-bit
WAKE = re.compile(r"\b(azi|azzi|azzy|azie|azy|ozzy|ozzie|ozi|ázi|azí|aziho|azino|azine)\b", re.I)
# how Whisper mishears "Azi" - only counts as her name when it's the first word ("Jose, are you here?")
WAKE_START = re.compile(r"^\W*(hey\s+|hej\s+|ahoj\s+)?(jose|josé|josie|hazy|aussie|ossie|osie|asie|ozie|azzie|a\.?z\.?)\b", re.I)
WHISPER_HINT = "Azi is the name of a Discord bot. Hey Azi, are you here? Ahoj Azi."
CZECH = re.compile(r"[ěščřžýáíéůúťďň]", re.I)
HALLUCINATIONS = re.compile(
    r"^(thank you\.?|thanks for watching!?|you|bye\.?|\.+|titulky vytvořil.*|děkuji\.?|subtitles by.*|"
    r"♪+|\[.*\]|okay\.?|azi\.?|azi is the name of a discord bot.*|hey azi, are you here\??)$", re.I)
VOICE_RULES = """You are in a Discord voice call right now and everything you say is spoken out loud.
- Answer in one to three short spoken sentences. No markdown, no lists, no code, no links, no emojis.
- People's words come from speech recognition and can be slightly wrong; guess what they meant.
- You can still use your server tools when someone asks you to do something.
- Say "On it!" only when you actually do something."""


def spoken_name(member: discord.Member) -> str:
    """Display names are full of symbols and emoji; keep what a voice can actually say."""
    name = NAME_JUNK.sub(" ", member.display_name).replace("_", " ")
    name = re.sub(r"\s+", " ", name).strip(" .-'")
    if not name:
        name = NAME_JUNK.sub(" ", member.name).replace("_", " ").strip() or "someone"
    return name[:40]


def humans(channel) -> int:
    return sum(1 for m in channel.members if not m.bot)


def to_wav16k(pcm: bytes) -> bytes:
    """48 kHz stereo -> 16 kHz mono WAV: a third of the upload, and all Whisper needs."""
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - len(pcm) % 4])
    left, right = samples[0::2], samples[1::2]
    mono = array.array("h", ((a + b) >> 1 for a, b in zip(left[0::3], right[0::3])))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(mono.tobytes())
    return buf.getvalue()


def rtp_decrypt(secret_key: bytes, packet: bytes) -> bytes:
    """Transport decryption for aead_xchacha20_poly1305_rtpsize, returns the (still DAVE-encrypted) Opus frame."""
    cc = packet[0] & 0x0F
    has_ext = packet[0] & 0x10
    head = 12 + 4 * cc + (4 if has_ext else 0)   # the extension preamble is authenticated, not encrypted
    nonce = bytes(packet[-4:]) + b"\x00" * 20
    plain = nacl.secret.Aead(secret_key).decrypt(bytes(packet[head:-4]), bytes(packet[:head]), nonce)
    if has_ext:
        words = struct.unpack_from(">H", packet, head - 2)[0]
        plain = plain[words * 4:]
    return plain


class AziVoiceClient(discord.VoiceClient):
    """A VoiceClient that can also hear: maps SSRCs to users and decodes their audio."""

    def __init__(self, client, channel):
        super().__init__(client, channel)
        self.ssrc_user: Dict[int, int] = {}
        self.decoders: Dict[int, "discord.opus.Decoder"] = {}
        self.on_audio = None       # callable(user_id, pcm) run on the socket thread
        self.listening = False
        self.recv_errors = 0

    def create_connection_state(self):
        from discord.voice_state import VoiceConnectionState
        return VoiceConnectionState(self, hook=self._ws_hook)

    async def _ws_hook(self, ws, msg: dict):
        op, d = msg.get("op"), msg.get("d") or {}
        if op == 5 and "ssrc" in d and "user_id" in d:  # SPEAKING tells us whose packets are whose
            self.ssrc_user[int(d["ssrc"])] = int(d["user_id"])
        elif op == 13 and "user_id" in d:  # CLIENT_DISCONNECT
            uid = int(d["user_id"])
            for ssrc in [s for s, u in self.ssrc_user.items() if u == uid]:
                self.ssrc_user.pop(ssrc, None)
                self.decoders.pop(ssrc, None)

    def start_listening(self, on_audio):
        if self.listening or nacl is None:
            return
        self.on_audio = on_audio
        self._connection.add_socket_listener(self._on_packet)
        self.listening = True

    def stop_listening(self):
        if self.listening:
            self._connection.remove_socket_listener(self._on_packet)
            self.listening = False

    def _on_packet(self, packet: bytes):
        """Runs on discord.py's socket thread for every UDP packet. Must never raise."""
        try:
            if len(packet) < 16 or (packet[1] & 0x7F) != 0x78:  # only Opus RTP, skip RTCP/keepalives
                return
            ssrc = struct.unpack_from(">I", packet, 8)[0]
            uid = self.ssrc_user.get(ssrc)
            if uid is None or self.on_audio is None:
                return
            opus = rtp_decrypt(bytes(self._connection.secret_key), packet)
            dave = self._connection.dave_session
            if dave is not None and davey is not None and self._connection.dave_protocol_version:
                try:
                    opus = dave.decrypt(uid, davey.MediaType.audio, opus)
                except Exception:
                    if not dave.can_passthrough(uid):
                        return  # not decryptable yet (key exchange still running)
            if opus == b"\xf8\xff\xfe":  # silence frame
                return
            dec = self.decoders.get(ssrc)
            if dec is None:
                dec = self.decoders[ssrc] = discord.opus.Decoder()
            self.on_audio(uid, dec.decode(opus, fec=False))
        except Exception:
            self.recv_errors += 1
            if self.recv_errors in (1, 100, 1000):
                log.exception("voice receive failed (%d so far)", self.recv_errors)


class CallSession:
    """Listening state for one call: per-person audio buffers and the conversation so far."""

    def __init__(self, cog: "Voice", vc: AziVoiceClient):
        self.cog, self.vc, self.guild = cog, vc, vc.guild
        self.lock = threading.Lock()
        self.buffers: Dict[int, bytearray] = defaultdict(bytearray)
        self.last_packet: Dict[int, float] = {}
        self.talking_to = 0  # who Azi answered last: only they get follow-ups without her name
        self.transcript: Deque[str] = deque(maxlen=16)
        self.spoke_at = 0.0
        self.followups = 0
        self.busy = False
        self.task = asyncio.create_task(self.watch())

    def feed(self, uid: int, pcm: bytes):  # socket thread
        with self.lock:
            self.buffers[uid] += pcm
            self.last_packet[uid] = time.monotonic()

    async def watch(self):
        """Cuts each person's audio into sentences at pauses and hands them to Whisper."""
        while True:
            await asyncio.sleep(0.15)
            now, done = time.monotonic(), []
            with self.lock:
                for uid, buf in list(self.buffers.items()):
                    quiet = now - self.last_packet.get(uid, now) > SILENCE_SECS
                    if buf and (quiet or len(buf) > BYTES_PER_SEC * MAX_SPEECH_SECS):
                        done.append((uid, bytes(buf)))
                        buf.clear()
            for uid, pcm in done:
                if len(pcm) >= BYTES_PER_SEC * MIN_SPEECH_SECS:
                    asyncio.create_task(self.heard(uid, pcm))

    async def heard(self, uid: int, pcm: bytes):
        t0 = time.monotonic()
        text = await self.cog.transcribe(pcm)
        t1 = time.monotonic()
        if not text:
            return
        member = self.guild.get_member(uid)
        name = member.display_name if member else "someone"
        self.transcript.append(f"{name}: {text}")
        log.info("heard %s: %s", name, text)
        named = bool(WAKE.search(text))
        if STOP.search(text) and named:  # "Azi, stop" - a plain "stop" is usually meant for someone else
            self.cog.hush(self.guild)
            self.spoke_at = 0.0  # no follow-ups after "stop"
            log.info("told to stop by %s", name)
            return
        followup = (uid == self.talking_to and time.monotonic() - self.spoke_at < FOLLOWUP_SECS
                    and self.followups < FOLLOWUP_MAX)
        maybe = bool(WAKE_START.search(text)) or followup
        if member is None or self.busy or not (named or maybe):
            return
        if not named and not await self.cog.meant_for_azi(self, text):
            log.info("not for Azi: %s", text)
            return
        self.followups = 0 if named else self.followups + 1
        self.talking_to = uid
        self.busy = True
        try:
            t2 = time.monotonic()
            reply = await self.cog.answer(self, member, text)
            t3 = time.monotonic()
            if reply:
                self.transcript.append(f"Azi: {reply}")
                self.cog.voice_secs = 0.0
                await self.cog.speak_now(self.guild, reply)
                self.spoke_at = time.monotonic()
                timing = (f"{SILENCE_SECS:.1f}s pause + {t1 - t0:.1f}s hearing ({self.cog.ears_used}) + "
                          f"{t2 - t1:.1f}s is-it-for-me + {t3 - t2:.1f}s thinking ({_ai.LAST_MODEL}) + "
                          f"{self.cog.voice_secs:.1f}s voice ({self.cog.voice_used}) = "
                          f"{SILENCE_SECS + t3 - t0 + self.cog.voice_secs:.1f}s")
                self.cog.last_timing = timing
                log.info("answer timing: %s", timing)
        finally:
            self.busy = False

    def close(self):
        self.task.cancel()


class Voice(commands.Cog, name="Voice"):
    """Azi joins calls, says who joined and talks with people."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.queues: Dict[int, asyncio.Queue] = {}
        self.players: Dict[int, asyncio.Task] = {}
        self.leave_tasks: Dict[int, asyncio.Task] = {}
        self.sessions: Dict[int, CallSession] = {}
        self.cache: "OrderedDict[tuple, str]" = OrderedDict()
        self.groq_cooldown = 0.0
        self.stt_cooldown: Dict[str, float] = {}
        self.last_problem = ""
        self.last_timing = ""
        self.ears_used = self.voice_used = "-"
        self.voice_secs = 0.0
        self.locks: Dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.http: Optional[aiohttp.ClientSession] = None

    async def cog_load(self):
        self.http = aiohttp.ClientSession()
        self.follow_loop.start()

    async def cog_unload(self):
        self.follow_loop.cancel()
        for t in list(self.players.values()) + list(self.leave_tasks.values()):
            t.cancel()
        for s in self.sessions.values():
            s.close()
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

    def problem(self, text: str):
        self.last_problem = f"{time.strftime('%H:%M')} {text}"
        log.warning(text)

    # ---------- settings ----------
    @staticmethod
    def enabled(guild: discord.Guild) -> bool:
        return bool(get_setting(guild.id, "voice_enabled", False))

    @staticmethod
    def assistant_on(guild: discord.Guild) -> bool:
        return bool(get_setting(guild.id, "voice_assistant", False))

    @staticmethod
    def watched(channel) -> bool:
        """Channels Azi goes to: the ones picked in the dashboard, or every channel except the AFK one."""
        if channel is None or not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
            return False
        ids = get_setting(channel.guild.id, "voice_channel_ids", []) or []
        if ids:
            return channel.id in ids
        return channel != channel.guild.afk_channel

    @staticmethod
    def maybe_lobby(channel) -> bool:
        return bool(LOBBY.search(channel.name)) and channel.id not in (
            get_setting(channel.guild.id, "voice_channel_ids", []) or [])

    async def wait_encrypted(self, vc, timeout: float = 10) -> bool:
        """Calls are end-to-end encrypted (DAVE): audio sent before the key exchange is done gets dropped
        by everyone's app, so wait for it."""
        conn = getattr(vc, "_connection", None)
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if conn is None or getattr(conn, "can_encrypt", True) or not getattr(conn, "dave_protocol_version", 0):
                return True
            await asyncio.sleep(0.2)
        self.problem("the call's encryption (DAVE) wasn't ready after 10s, so people may not hear Azi")
        return False

    def best_channel(self, guild: discord.Guild):
        busy = [c for c in guild.voice_channels if humans(c) and self.watched(c)]
        return max(busy, key=humans) if busy else None

    # ---------- text to speech ----------
    async def tts(self, text: str, voice: str) -> Optional[str]:
        czech = _ai.language_of(text) == "Czech"  # one Czech name in an English sentence stays English
        key = (text.lower(), voice)
        if key in self.cache and os.path.exists(self.cache[key]):
            self.cache.move_to_end(key)
            self.voice_used = "cached"
            return self.cache[key]
        path = None
        if API_KEY and not czech and time.time() > self.groq_cooldown:
            path = await self.tts_groq(text, voice)
            self.voice_used = "Orpheus"
        if path is None:
            path = await self.tts_edge(text, EDGE_VOICE_CS if czech else EDGE_VOICE)
            self.voice_used = "edge-tts"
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
        payload = {"model": TTS_MODEL, "input": text[:1000], "voice": voice, "response_format": "wav"}
        try:
            async with self.http.post(f"{API_URL}/audio/speech", json=payload,
                                      headers={"Authorization": f"Bearer {API_KEY}"},
                                      timeout=aiohttp.ClientTimeout(total=20)) as r:
                if r.status != 200:
                    body = await r.text()
                    self.problem(f"Orpheus voice failed ({r.status}): {body[:150]}")
                    # terms not accepted won't fix itself in minutes: don't waste time on it every answer
                    self.groq_cooldown = time.time() + (120 if r.status == 429 else 3600 if "terms" in body else 600)
                    return None
                audio = await r.read()
        except Exception as e:
            self.problem(f"Orpheus voice request failed: {e}")
            self.groq_cooldown = time.time() + 120
            return None
        fd, path = tempfile.mkstemp(prefix="azi-", suffix=".wav")
        with os.fdopen(fd, "wb") as f:
            f.write(audio)
        return path

    async def tts_edge(self, text: str, voice: str) -> Optional[str]:
        if edge_tts is None:
            self.problem("no voice available: Orpheus failed and edge-tts isn't installed")
            return None
        fd, path = tempfile.mkstemp(prefix="azi-", suffix=".mp3")
        os.close(fd)
        try:
            await edge_tts.Communicate(text, voice).save(path)
            return path
        except Exception as e:
            self.problem(f"edge-tts failed: {e}")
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

    def hush(self, guild: discord.Guild):
        """Stops what Azi is saying and forgets what she was about to say."""
        q = self.queues.get(guild.id)
        while q is not None and not q.empty():
            q.get_nowait()
        vc = guild.voice_client
        if vc is not None and vc.is_playing():
            vc.stop()

    async def meant_for_azi(self, session: "CallSession", text: str) -> bool:
        """A quick, cheap AI check: is this sentence actually said to Azi?"""
        lines = "\n".join(list(session.transcript)[-8:])
        messages = [
            {"role": "system", "content": "You read a transcript of a Discord voice call. Azi is an AI assistant in the "
                                          "call; the transcript comes from speech recognition, so her name may be "
                                          "misheard (Jose, Ozzy, Hazy...). Answer only yes or no: is the LAST line "
                                          "spoken to Azi and does it expect her to answer?"},
            {"role": "user", "content": lines},
        ]
        msg = await _ai.chat(self.http, messages, temperature=0, max_tokens=3, models=_ai.FAST_MODELS)
        return bool(msg and (msg.get("content") or "").strip().lower().startswith("y"))

    async def speak_now(self, guild: discord.Guild, text: str):
        """Says something and waits until it's done (answers in a conversation)."""
        self.speak(guild, text)
        task = self.players.get(guild.id)
        if task:
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=60)
            except asyncio.TimeoutError:
                pass

    async def player(self, guild: discord.Guild):
        q = self.queues[guild.id]
        while not q.empty():
            text = q.get_nowait()
            vc = guild.voice_client
            if vc is None or not vc.is_connected():
                return
            if shutil.which("ffmpeg") is None:
                self.problem("ffmpeg isn't installed on the server, so Azi can't play audio")
                return
            voice = get_setting(guild.id, "voice_voice", "hannah")
            started = time.monotonic()
            path = await self.tts(text, voice if voice in VOICES else "hannah")
            self.voice_secs = time.monotonic() - started
            if path is None:
                continue
            await self.wait_encrypted(vc)
            if not vc.is_connected():
                return
            done = asyncio.Event()
            try:
                vc.play(discord.FFmpegPCMAudio(path),
                        after=lambda _e: self.bot.loop.call_soon_threadsafe(done.set))
            except Exception as e:
                self.problem(f"couldn't play audio: {type(e).__name__}: {e}")
                return
            try:
                await asyncio.wait_for(done.wait(), timeout=60)
            except asyncio.TimeoutError:
                vc.stop()

    # ---------- listening ----------
    async def transcribe(self, pcm: bytes) -> str:
        wav = to_wav16k(pcm)
        for model in (STT_MODELS if API_KEY else []):
            if self.stt_cooldown.get(model, 0) > time.time():
                continue
            form = aiohttp.FormData()
            form.add_field("file", wav, filename="speech.wav", content_type="audio/wav")
            form.add_field("model", model)
            form.add_field("response_format", "json")
            form.add_field("temperature", "0")
            form.add_field("prompt", WHISPER_HINT)  # so Whisper spells her name right
            try:
                async with self.http.post(f"{API_URL}/audio/transcriptions", data=form,
                                          headers={"Authorization": f"Bearer {API_KEY}"},
                                          timeout=aiohttp.ClientTimeout(total=30)) as r:
                    if r.status == 429:
                        self.stt_cooldown[model] = time.time() + 60
                        continue
                    if r.status != 200:
                        self.problem(f"Whisper {model} failed ({r.status}): {(await r.text())[:150]}")
                        self.stt_cooldown[model] = time.time() + 120
                        continue
                    text = ((await r.json(content_type=None)).get("text") or "").strip()
                    self.ears_used = model
            except Exception as e:
                self.problem(f"Whisper request failed: {e}")
                continue
            return "" if HALLUCINATIONS.match(text) else text
        text = await _ai.gemini_ears(self.http, wav)  # every Whisper model is out of free requests
        self.ears_used = "Gemini"
        if text is None:
            self.problem("speech recognition is out of free requests (Whisper and the Gemini backup)")
            return ""
        return "" if HALLUCINATIONS.match(text) else text

    async def answer(self, session: CallSession, member: discord.Member, text: str) -> str:
        agent = self.bot.get_cog("Agent")
        if agent is None:
            return "My brain module is turned off on this server."
        from modules.agent import PERSONA, TOOLS, Refused
        guild = member.guild
        system = (f"{PERSONA}\n\n{VOICE_RULES}\n\nRight now:\n{agent.server_context(guild)}\n"
                  f"The call is in the voice channel {session.vc.channel.name} (channel ID {session.vc.channel.id}); "
                  f"\"this channel\" or \"here\" means this voice channel. "
                  f"People in it: {', '.join(m.display_name for m in session.vc.channel.members if not m.bot)}.")
        messages = [{"role": "system", "content": system}]
        earlier = list(session.transcript)[:-1]
        if earlier:
            messages.append({"role": "system", "content": "What was said in the call so far:\n" + "\n".join(earlier)})
        lang = _ai.language_of(text)
        messages.append({"role": "system", "content": f"{member.display_name} just spoke {lang}. Answer ONLY in "
                                                      f"{lang}, even if earlier lines of the call were in another "
                                                      f"language."})
        messages.append({"role": "user", "content": f"{member.display_name}: {text}"})
        fake = SimpleNamespace(guild=guild, author=member, channel=session.vc.channel)
        confirms: list = []
        for _ in range(4):
            msg = await _ai.chat(self.http, messages, TOOLS, temperature=0.7, max_tokens=200)
            if msg is None:
                return "Sorry, my brain is out of free requests for a few minutes."
            calls = msg.get("tool_calls") or []
            if not calls:
                break
            messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
            for call in calls:
                try:
                    args = json.loads(call["function"].get("arguments") or "{}")
                    result = await agent.do(call["function"]["name"], args, fake, confirms)
                except Refused as e:
                    result = f"Refused: {e}"
                except discord.HTTPException as e:
                    result = f"Failed: {e.text or e}"
                except Exception as e:  # noqa: BLE001
                    result = f"Failed: {e}"
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
        else:
            msg = {"content": "That's more than I can do in one go."}
        for label, prompt, action in confirms:
            from modules.agent import ConfirmView
            try:
                await session.vc.channel.send(prompt, view=ConfirmView(member.id, action, label),
                                              allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass
        reply = re.sub(r"[*_`#>]", "", (msg.get("content") or "").strip())
        return reply[:600]

    def start_session(self, guild: discord.Guild):
        vc = guild.voice_client
        if not isinstance(vc, AziVoiceClient) or not vc.is_connected() or guild.id in self.sessions:
            return
        if not self.assistant_on(guild) or not (API_KEY or _ai.has_backup()) or nacl is None:
            return
        session = CallSession(self, vc)
        self.sessions[guild.id] = session
        vc.start_listening(session.feed)
        asyncio.create_task(self.announce_listening(vc.channel))

    def stop_session(self, guild: discord.Guild):
        session = self.sessions.pop(guild.id, None)
        if session:
            session.close()
            session.vc.stop_listening()

    async def announce_listening(self, channel):
        try:
            await channel.send(embed=embed("I'm in this call and listening for my name. Say \"Azi\" and talk to me. "
                                           "Nothing is recorded or saved."))
        except discord.HTTPException:
            pass

    # ---------- following people ----------
    async def connect_to(self, channel: discord.VoiceChannel) -> Optional[discord.VoiceClient]:
        vc = channel.guild.voice_client
        perms = channel.permissions_for(channel.guild.me)
        if not (perms.connect and perms.speak):
            self.problem(f"no Connect/Speak permission in {channel.name}")
            return None
        try:
            if vc and vc.is_connected():
                if vc.channel != channel:
                    self.stop_session(channel.guild)
                    await vc.move_to(channel)
                    self.start_session(channel.guild)
                return vc
            vc = await channel.connect(cls=AziVoiceClient, self_deaf=False, timeout=20)
            self.start_session(channel.guild)
            return vc
        except Exception as e:
            self.problem(f"couldn't join {channel.name}: {type(e).__name__}: {e}")
            log.exception("join failed")
            return None

    async def disconnect(self, guild: discord.Guild):
        self.stop_session(guild)
        if guild.voice_client:
            await guild.voice_client.disconnect(force=False)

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
        target = self.best_channel(guild)
        if target and self.enabled(guild):
            async with self.locks[guild.id]:
                await self.connect_to(target)
            return
        await self.disconnect(guild)

    @tasks.loop(seconds=8)
    async def follow_loop(self):
        """Safety net: if Azi ends up alone (people got moved, a join was missed), she goes where people are."""
        for vc in list(self.bot.voice_clients):
            guild = vc.guild
            if not vc.is_connected() or self.locks[guild.id].locked() or humans(vc.channel):
                continue
            if not self.enabled(guild):
                await self.disconnect(guild)
                continue
            target = self.best_channel(guild)
            if target:
                async with self.locks[guild.id]:
                    await self.connect_to(target)
            elif not (self.leave_tasks.get(guild.id) and not self.leave_tasks[guild.id].done()):
                self.schedule_leave_check(guild)

    @follow_loop.before_loop
    async def before_follow(self):
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState,
                                    after: discord.VoiceState):
        guild = member.guild
        if member.id == self.bot.user.id and after.channel is None:
            self.stop_session(guild)  # kicked or disconnected
            return
        if member.bot or before.channel == after.channel:
            return
        vc = guild.voice_client
        if not self.enabled(guild):
            if vc and vc.is_connected():
                await self.disconnect(guild)
            return

        joined, left = after.channel, before.channel
        if joined is not None and self.watched(joined) and self.maybe_lobby(joined):
            await asyncio.sleep(3)  # a join-to-create bot would move them out by now
            if not member.voice or member.voice.channel != joined:
                joined = None  # they were moved; the move itself is a new event that brings Azi along
        if joined is not None and self.watched(joined):
            async with self.locks[guild.id]:  # one join/move at a time, events arrive faster than connecting
                vc = guild.voice_client
                if vc is None or not vc.is_connected() or humans(vc.channel) == 0 or vc.channel == joined:
                    if vc is None or not vc.is_connected() or vc.channel != joined:
                        vc = await self.connect_to(joined)
                        if vc is not None:
                            await asyncio.sleep(1)  # let the connection settle before talking
                    # they may have been moved meanwhile (join-to-create): follow them
                    now_in = member.voice.channel if member.voice else None
                    if vc is not None and now_in is not None and now_in != vc.channel and self.watched(now_in) \
                            and humans(vc.channel) == 0:
                        vc = await self.connect_to(now_in)
            vc = guild.voice_client
            if vc is not None and vc.is_connected() and member.voice and member.voice.channel == vc.channel \
                    and get_setting(guild.id, "voice_announce_joins", True):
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
            return await ctx.send(embed=embed(f"I couldn't join: {self.last_problem or 'unknown reason'}"))
        await ctx.send(embed=embed(f"Joined {channel.mention}."))

    @commands.command(name="leave", aliases=["dc"], help="Makes Azi leave the voice channel")
    @commands.guild_only()
    async def leave_cmd(self, ctx: commands.Context):
        if ctx.guild.voice_client is None:
            return await ctx.send(embed=embed("I'm not in a call."))
        await self.disconnect(ctx.guild)
        await ctx.send(embed=embed("Left the call."))

    @commands.command(name="say", help="Azi says something out loud in the call you're in with her", usage="<text>")
    @commands.guild_only()
    async def say_cmd(self, ctx: commands.Context, *, text: str):
        vc = ctx.guild.voice_client
        if vc is None or not vc.is_connected():
            return await ctx.send(embed=embed(f"I'm not in a call. Use `{ctx.clean_prefix}join` first."))
        in_call = ctx.author.voice is not None and ctx.author.voice.channel == vc.channel
        if not (in_call or ctx.author.guild_permissions.move_members or await self.bot.is_owner(ctx.author)):
            return await ctx.send(embed=embed("Join my call first, then I'll say it."))
        self.speak(ctx.guild, text[:300])
        await ctx.message.add_reaction("\N{SPEAKER WITH THREE SOUND WAVES}")

    @commands.command(name="voicecheck", aliases=["vc"], help="Shows why Azi's voice might not work")
    @commands.guild_only()
    async def voicecheck(self, ctx: commands.Context):
        vc = ctx.guild.voice_client
        session = self.sessions.get(ctx.guild.id)
        ok, bad = "yes", "**NO**"
        rows = [
            ("Voice on in dashboard", ok if self.enabled(ctx.guild) else bad),
            ("Talking with people on", ok if self.assistant_on(ctx.guild) else "no"),
            ("In a call", vc.channel.mention if vc and vc.is_connected() else "no"),
            ("Call encryption ready", (ok if getattr(vc._connection, "can_encrypt", False) else bad)
             if vc and vc.is_connected() else "-"),
            ("Listening", ok if session else "no"),
            ("ffmpeg installed", ok if shutil.which("ffmpeg") else bad),
            ("Opus library", ok if discord.opus.is_loaded() or discord.opus._load_default() else bad),
            ("PyNaCl / davey", f"{ok if nacl else bad} / {ok if davey else bad}"),
            ("AI key", ok if API_KEY else bad),
            ("Gemini backup", ok if _ai.has_backup() else "no"),
            ("edge-tts backup", ok if edge_tts else "no"),
        ]
        if isinstance(vc, AziVoiceClient) and session:
            rows.append(("People heard", str(len(vc.ssrc_user))))
            rows.append(("Receive errors", str(vc.recv_errors)))
        text = "\n".join(f"{k}: {v}" for k, v in rows)
        if self.last_timing:
            text += f"\n\nLast answer: {self.last_timing}"
        if self.last_problem:
            text += f"\n\nLast problem: {self.last_problem}"
        await ctx.send(embed=embed(text, title="voice check"))


async def setup(bot: commands.Bot):
    await bot.add_cog(Voice(bot))
