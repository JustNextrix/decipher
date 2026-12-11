"""Decipher in voice calls: hears people (Whisper), thinks (same brain as text), talks (Orpheus / edge-tts).

Commands (in a group DM or DM where the userbot lives):
  !join   join the call that's currently running in this chat (never starts/rings a new one)
  !leave  leave the call

In the call it answers when someone says its name ("decipher"), and keeps answering the same
person for a short while after it spoke, like a normal back-and-forth.

Everything here is optional: if the voice libraries can't load, the text bot works as before.
"""
from __future__ import annotations

import asyncio
import base64
import io
import logging
import os
import re
import tempfile
import threading
import time
import wave

import aiohttp
import discord

log = logging.getLogger("decipher-voice")

try:
    from discord.ext import native_voice as nv
    VOICE_IMPORT_ERROR = None
except Exception as e:  # missing/incompatible package - voice just stays off
    nv = None
    VOICE_IMPORT_ERROR = e

def _patch_voice_handshake() -> None:
    """Work around a race in discord.py-self's voice handshake.

    The library signals state changes by setting and immediately clearing an asyncio.Event. When
    Discord sends VOICE_STATE_UPDATE and VOICE_SERVER_UPDATE in the same instant (it does), the
    second signal can land before the waiter re-subscribes, and the handshake hangs until timeout.
    This version also re-checks the state every 0.1s, so a missed signal can't hang it.
    """
    try:
        from discord import voice_state as vs
    except Exception:
        return
    cls = getattr(vs, "VoiceConnectionState", None)
    if cls is None or getattr(cls, "_decipher_patched", False):
        return

    async def _wait_for_state(self, state, *other_states, timeout=None):
        states = (state, *other_states)
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        waited = 0
        while True:
            if self.state in states:
                if waited >= 10:
                    log.info("voice handshake: reached %s by re-checking (the missed-signal workaround)",
                             getattr(self.state, "name", self.state))
                return
            if deadline is not None and loop.time() >= deadline:
                raise asyncio.TimeoutError()
            try:
                await asyncio.wait_for(self._state_event.wait(), 0.1)
            except asyncio.TimeoutError:
                waited += 1

    cls._wait_for_state = _wait_for_state
    cls._decipher_patched = True


if nv is not None:
    _patch_voice_handshake()

try:
    import audioop  # stdlib up to 3.12
except ImportError:
    try:
        import audioop_lts as audioop  # 3.13+ (installed with discord.py-self)
    except ImportError:
        audioop = None

try:
    import edge_tts
except ImportError:
    edge_tts = None

# each Groq Whisper model has its own free limit: use one, fall over to the next
STT_MODELS = [m for m in os.getenv("STT_MODELS", "whisper-large-v3-turbo,whisper-large-v3").split(",") if m]
ears_cooldown: dict[str, float] = {}
TTS_MODEL = os.getenv("TTS_MODEL", "canopylabs/orpheus-v1-english")
TTS_VOICE = os.getenv("TTS_VOICE", "troy")
EDGE_VOICE_EN = os.getenv("EDGE_VOICE_EN", "en-US-AndrewNeural")
EDGE_VOICE_CS = os.getenv("EDGE_VOICE_CS", "cs-CZ-AntoninNeural")
SILENCE_SECS = float(os.getenv("VOICE_SILENCE_SECS", "0.7"))   # pause that ends a sentence
VOICE_CONTEXT_CHARS = int(os.getenv("VOICE_CONTEXT_CHARS", "2500"))  # less to read = faster answers
FOLLOWUP_SECS = float(os.getenv("VOICE_FOLLOWUP_SECS", "10"))  # window after it finished talking
FOLLOWUP_MAX = int(os.getenv("VOICE_FOLLOWUP_MAX", "2"))        # sentences without its name, then name again
MIN_SPEECH_SECS = 0.5
MAX_SPEECH_SECS = 15

BYTES_PER_SEC = 48000 * 2 * 2  # 48 kHz, stereo, 16-bit - what the decoder gives us
NAME_RE = re.compile(r"\b(de[sc]+i[fp]h?[eau]r+|d[eé]cipher|deci|dešifr\w*|desifr\w*)\b", re.I)
CZECH_RE = re.compile(r"[ěščřžýáíéůúťďň]", re.I)
# things Whisper "hears" in silence/noise
HALLUCINATIONS = re.compile(
    r"^(thank you\.?|thanks for watching!?|you|bye\.?|\.+|titulky vytvořil.*|děkuji\.?|"
    r"subtitles by.*|♪+|\[.*\]|okay\.?|czech and english\.?|decipher,? nextrix\.?)$", re.I)

ub = None  # the main userbot module, set by setup()
sessions: dict[int, "VoiceSession"] = {}


def _installed(pkg: str) -> bool:
    try:
        import importlib.metadata as md
        md.version(pkg)
        return True
    except Exception:
        return False


class _VoiceEventsOnly(logging.Filter):
    """Let only voice-related gateway events through (the gateway debug log is very chatty)."""
    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if "binary frame" in msg:  # per-frame noise
            return False
        return any(k in msg for k in ("VOICE", "voice", "CALL", "MLS", "DAVE", "dave", "ransition"))


def debug_logging(on: bool) -> None:
    """Detailed logs while joining a call, to see what Discord answers."""
    level = logging.DEBUG if on else logging.INFO
    for name in ("discord.voice_state", "discord.state", "discord.ext.native_voice"):
        logging.getLogger(name).setLevel(level)
    gw = logging.getLogger("discord.gateway")
    if on:
        gw.setLevel(logging.DEBUG)
        gw.addFilter(_gw_filter)
    else:
        gw.setLevel(logging.INFO)
        gw.removeFilter(_gw_filter)


_gw_filter = _VoiceEventsOnly()


def setup(main_module) -> None:
    global ub
    ub = main_module
    try:
        if not discord.opus.is_loaded():
            discord.opus._load_default()
        log.info("opus decoder loaded: %s", discord.opus.is_loaded())
    except Exception:
        log.exception("couldn't load opus")
    try:
        import importlib.metadata as md
        versions = {p: md.version(p) for p in ("discord.py-self", "discord-native-voice", "davey", "edge-tts")
                    if _installed(p)}
    except Exception:
        versions = {}
    log.info("voice libs: %s", versions or "unknown")
    if nv is None:
        log.warning("voice disabled, couldn't load discord-native-voice: %s", VOICE_IMPORT_ERROR)
    elif audioop is None:
        log.warning("voice: audioop missing, audio is sent to Whisper unconverted")


def status() -> str:
    if nv is None:
        return "voice: unavailable (library didn't load)"
    if not sessions:
        return "voice: not in a call"
    return "voice: in " + ", ".join(str(cid) for cid in sessions)


# ---------------------------------------------------------------- commands

async def handle_command(msg: discord.Message) -> bool:
    """Returns True if the message was a voice command."""
    cmd = msg.content.strip().lower()
    if cmd not in ("!join", "!leave"):
        return False
    if nv is None:
        await msg.channel.send("cant do calls, my voice stuff didnt load (check the logs)")
        return True
    cid = msg.channel.id
    if cmd == "!leave":
        s = sessions.get(cid)
        if not s:
            await msg.channel.send("im not even in a call")
        else:
            await s.stop("ok bye")
        return True
    if cid in sessions:
        await msg.channel.send("im already here lol")
        return True
    if sessions:
        await msg.channel.send("im in another call rn")
        return True
    call = getattr(msg.channel, "call", None)
    if call is None:
        await msg.channel.send("theres no call to join, start one first")
        return True
    s = VoiceSession(msg.channel)
    try:
        await s.start()
    except Exception as e:
        log.exception("couldn't join the call")
        await msg.channel.send(f"couldnt join, something broke ({type(e).__name__}: {str(e)[:150]})")
        sessions.pop(cid, None)
    return True


# ---------------------------------------------------------------- the session

class VoiceSession:
    def __init__(self, channel) -> None:
        self.channel = channel
        self.cid = channel.id
        self.vc = None
        self.lock = threading.Lock()            # packets arrive on the receive thread
        self.buffers: dict[int, bytearray] = {}
        self.last_packet: dict[int, float] = {}
        self.task: asyncio.Task | None = None
        self.talk_lock = asyncio.Lock()
        self.last_spoke_to: dict[int, float] = {}  # user -> when Decipher finished answering them
        self.followups_left: dict[int, int] = {}
        self.ears_warned = 0.0
        self.alone_since: float | None = None
        self.decoders: dict[int, object] = {}   # ssrc -> opus decoder
        self.stats = {"ok": 0, "bad": 0, "first_bad": None}
        self.stats_logged = time.monotonic()

    async def start(self) -> None:
        sessions[self.cid] = self
        call = getattr(self.channel, "call", None)
        log.info("joining call in %s (call object: %r, people in call: %s)", self.cid, call,
                 list(getattr(call, "voice_states", {}) or {}))
        debug_logging(True)
        # leftovers from a previous attempt make the library refuse with "Already connected"
        for old in list(getattr(ub.client, "voice_clients", []) or []):
            try:
                log.info("disconnecting leftover voice connection first")
                await old.disconnect(force=True)
            except Exception:
                pass
        kwargs = {"cls": nv.VoiceClient, "timeout": 45}
        if isinstance(self.channel, (discord.GroupChannel, discord.DMChannel)):
            kwargs["ring"] = False  # joining must NEVER ring everyone's phones
        try:
            self.vc = await self.channel.connect(**kwargs)
        except Exception:
            log.exception("connect failed")
            debug_logging(False)
            raise
        # detailed logs stay on while in the call: the encryption key exchange keeps happening
        # raw Opus in, we decode per speaker ourselves: a bad packet gets skipped instead of
        # crashing the library's receive loop (which made it deaf)
        self.vc.listen(nv.BasicSink(self._on_packet, media_types=["audio"]))
        self.task = asyncio.create_task(self._loop())
        log.info("joined the call in %s", self.cid)
        await self.channel.send("ok im in. say my name if u want me")

    async def stop(self, goodbye: str | None = None) -> None:
        sessions.pop(self.cid, None)
        debug_logging(False)
        if self.task:
            self.task.cancel()
        try:
            if self.vc:
                try:
                    self.vc.stop_listening()
                except Exception:
                    pass
                await self.vc.disconnect(force=True)
        except Exception:
            log.exception("error while leaving")
        log.info("left the call in %s", self.cid)
        if goodbye:
            await self.channel.send(goodbye)

    # runs on the voice receive thread: keep it tiny, never raise
    def _on_packet(self, packet) -> None:
        try:
            uid = packet.user_id
            if uid is None or uid == ub.client.user.id or not packet.payload:
                return
            if packet.payload == b"\xf8\xff\xfe":  # opus silence frame (sent unencrypted), not speech
                self.stats["silence"] = self.stats.get("silence", 0) + 1
                return
            if packet.codec == "pcm":
                pcm = packet.payload
            else:
                dec = self.decoders.get(packet.ssrc)
                if dec is None:
                    dec = self.decoders[packet.ssrc] = discord.opus.Decoder()
                try:
                    pcm = dec.decode(packet.payload)
                except Exception:
                    self.stats["bad"] += 1
                    if self.stats["first_bad"] is None:
                        p = packet.payload
                        self.stats["first_bad"] = f"codec={packet.codec} len={len(p)} start={p[:8].hex()}"
                    return
            self.stats["ok"] += 1
            with self.lock:
                buf = self.buffers.setdefault(uid, bytearray())
                if len(buf) < BYTES_PER_SEC * MAX_SPEECH_SECS:
                    buf.extend(pcm)
                self.last_packet[uid] = time.monotonic()
        except Exception:
            self.stats["bad"] += 1

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(0.25)
            now = time.monotonic()
            done = []
            with self.lock:
                for uid, last in list(self.last_packet.items()):
                    buf = self.buffers.get(uid)
                    full = buf is not None and len(buf) >= BYTES_PER_SEC * MAX_SPEECH_SECS
                    if now - last >= SILENCE_SECS or full:
                        pcm = bytes(self.buffers.pop(uid, b""))
                        self.last_packet.pop(uid, None)
                        if len(pcm) >= BYTES_PER_SEC * MIN_SPEECH_SECS:
                            done.append((uid, pcm))
                        elif pcm:
                            log.info("ignored %.2fs blip from %s (too short)", len(pcm) / BYTES_PER_SEC, uid)
            for uid, pcm in done:
                log.info("got %.1fs of speech from %s, sending to whisper", len(pcm) / BYTES_PER_SEC, uid)
                asyncio.create_task(self._handle_speech(uid, pcm))
            await self._check_alone()
            if now - self.stats_logged > 15:
                log.info("voice packets last 15s: %d speech decoded, %d silence frames, %d failed%s | %s",
                         self.stats["ok"], self.stats.get("silence", 0), self.stats["bad"],
                         f" (first failure: {self.stats['first_bad']})" if self.stats["first_bad"] else "",
                         self._encryption_status())
                self.stats = {"ok": 0, "bad": 0, "first_bad": None}
                self.stats_logged = now

    def _encryption_status(self) -> str:
        try:
            conn = self.vc._connection
            sess = conn.dave_session
            if sess is None:
                return f"DAVE: protocol v{conn.dave_protocol_version}, no session"
            people = [uid for uid in getattr(self.channel.call, "voice_states", {}) if uid != ub.client.user.id]
            passthrough = {uid: bool(sess.can_passthrough(uid)) for uid in people}
            return (f"DAVE: protocol v{conn.dave_protocol_version}, status={getattr(sess, 'status', '?')}, "
                    f"ready={getattr(sess, 'ready', '?')}, can_encrypt={getattr(conn, 'can_encrypt', '?')}, "
                    f"pending transitions={dict(conn.dave_pending_transitions)}, passthrough={passthrough}")
        except Exception as e:
            return f"DAVE status unknown ({type(e).__name__}: {e})"

    async def _check_alone(self) -> None:
        call = getattr(self.channel, "call", None)
        others = []
        if call is not None:
            try:
                others = [uid for uid in call.voice_states if uid != ub.client.user.id]
            except Exception:
                others = [1]  # can't tell - assume not alone
        if call is None or not others:
            self.alone_since = self.alone_since or time.monotonic()
            if time.monotonic() - self.alone_since > 60:
                await self.stop()
        else:
            self.alone_since = None

    # ------------------------------------------------------------ hear -> think -> talk

    async def _handle_speech(self, uid: int, pcm: bytes) -> None:
        self.t_start = time.monotonic()
        text = await self._transcribe(pcm)
        self.t_heard = time.monotonic()
        if not text:
            return
        user = ub.client.get_user(uid) or await ub.client.fetch_user(uid)
        log.info("heard %s: %s", user, text)
        ub.see_person(self.cid, user, False)
        ub.history[self.cid].append((uid, ub.label(user) + " (in the call)", text))

        named = bool(NAME_RE.search(text))
        followup = (not named and self.followups_left.get(uid, 0) > 0
                    and time.time() - self.last_spoke_to.get(uid, 0) < FOLLOWUP_SECS)
        if not (named or followup):
            log.info("not for me (no 'decipher' in it), staying quiet")
            return
        if named:
            self.followups_left[uid] = FOLLOWUP_MAX
        else:
            self.followups_left[uid] -= 1
        async with self.talk_lock:  # one answer at a time
            await self._answer(user, text, followup)

    async def _answer(self, user, text: str, followup: bool = False) -> None:
        system = ub.build_system(self.cid, user) + (
            "\nYOU'RE IN A VOICE CALL right now. Lines marked (in the call) were spoken out loud.\n"
            f"{user.display_name} just said that to you in the call. Your reply will be SPOKEN by a voice:\n"
            "- 1-2 short sentences max, like talking, not texting\n"
            "- full sass: say it with attitude, the way you'd say it with an eyebrow raised\n"
            "- no emojis, no markdown, no pings, no 'lol'/'xd' style text (say 'haha' if anything)\n"
            "- write numbers and abbreviations as you'd say them\n"
            "- if it was obviously not meant for you, reply with just: ...\n"
        ) + ("They did NOT say your name this time, they might be talking to someone else in the call. "
             "Only answer if it's clearly still directed at you, otherwise reply with just: ...\n" if followup else "")
        t_think = time.monotonic()
        try:
            raw = await ub.ask_llm(ub.http, system,
                                   ub.build_messages(self.cid, ub.client.user.id, VOICE_CONTEXT_CHARS),
                                   ub.heat_temperature(self.cid), max_tokens=250)
        except Exception:
            log.exception("voice: couldn't think")
            return
        self.t_thought = time.monotonic()
        self.think_secs = self.t_thought - t_think
        reply = ub.apply_memory_tags(self.cid, raw, user.id)
        reply = ub.humanize(reply)
        reply = re.sub(r"<@!?\d+>", "", reply)
        reply = re.sub(r"[^\w\s,.!?'\-áčďéěíňóřšťúůýž]", "", reply, flags=re.I)  # no emoji etc
        reply = " ".join(reply.split())
        if not reply or reply.strip(". ") == "":
            if followup:
                log.info("follow-up wasn't for me, staying quiet")
                self.followups_left[user.id] = 0
            return
        ub.history[self.cid].append((ub.client.user.id, "Decipher", reply))
        log.info("saying: %s", reply)
        await self._speak(reply)
        self.last_spoke_to[user.id] = time.time()  # follow-up window starts when it stops talking

    async def _speak(self, text: str) -> None:
        t_tts = time.monotonic()
        path = await self._tts(text[:400])
        if not path or not self.vc:
            return
        t_voice = time.monotonic()
        done = asyncio.Event()
        loop = asyncio.get_running_loop()
        try:
            while self.vc.is_playing():
                await asyncio.sleep(0.1)
            self.vc.play(nv.FFmpegPCMAudio(path), after=lambda e: loop.call_soon_threadsafe(done.set))
            start = getattr(self, "t_start", t_tts)
            log.info("answer timing: %.1fs silence wait + %.1fs hearing + %.1fs thinking + %.1fs voice = "
                     "%.1fs until it starts talking",
                     SILENCE_SECS, getattr(self, "t_heard", start) - start, getattr(self, "think_secs", 0.0),
                     t_voice - t_tts, SILENCE_SECS + time.monotonic() - start)
            await asyncio.wait_for(done.wait(), timeout=60)
        except Exception:
            log.exception("voice: couldn't play audio")
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    # ------------------------------------------------------------ APIs

    async def _transcribe(self, pcm: bytes) -> str:
        # 48 kHz stereo -> 16 kHz mono: 6x smaller upload, plenty for speech
        rate, channels = 48000, 2
        if audioop is not None:
            pcm = audioop.tomono(pcm, 2, 0.5, 0.5)
            pcm, _ = audioop.ratecv(pcm, 2, 1, 48000, 16000, None)
            rate, channels = 16000, 1
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(channels)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(pcm)
        wav = buf.getvalue()

        # ears chain: each Groq Whisper model has its own free limit, then Gemini as backup ears
        text = None
        for model in STT_MODELS:
            if ears_cooldown.get(model, 0) > time.time():
                continue
            text = await self._whisper(wav, model)
            if text is not None:
                break
        if text is None and ub.BACKUP_BASE_URL and ub.BACKUP_API_KEY \
                and ears_cooldown.get("gemini", 0) <= time.time():
            text = await self._gemini_ears(wav)
        if text is None:
            if time.time() - self.ears_warned > 600:
                self.ears_warned = time.time()
                await self.channel.send("cant hear yall rn, my ears ran out of free minutes")
            return ""
        text = text.strip()
        if not text or HALLUCINATIONS.match(text):
            log.info("heard nothing useful: %r", text)
            return ""
        return text

    async def _whisper(self, wav: bytes, model: str) -> str | None:
        """Text, "" for silence, or None if this model can't be used right now."""
        form = aiohttp.FormData()
        form.add_field("file", wav, filename="speech.wav", content_type="audio/wav")
        form.add_field("model", model)
        form.add_field("response_format", "json")
        try:
            async with ub.http.post(f"{ub.LLM_BASE_URL}/audio/transcriptions", data=form,
                                    headers={"Authorization": f"Bearer {ub.LLM_API_KEY}"},
                                    timeout=aiohttp.ClientTimeout(total=30)) as r:
                data = await r.json(content_type=None)
                if r.status == 429:
                    wait = ub.rate_limit_wait(r.headers, data)
                    ears_cooldown[model] = time.time() + wait
                    log.warning("%s rate-limited, resets in ~%.0fs, trying the next ears", model, wait)
                    return None
                if r.status != 200:
                    log.error("%s error %s: %s", model, r.status, data)
                    ears_cooldown[model] = time.time() + 300
                    return None
        except Exception:
            log.exception("%s request failed", model)
            return None
        return data.get("text") or ""

    async def _gemini_ears(self, wav: bytes) -> str | None:
        model = os.getenv("EARS_BACKUP_MODEL", "") or ub.BACKUP_MODEL or "gemini-flash-latest"
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "Transcribe this audio exactly as spoken (it may be Czech or English). "
                                         "Reply with only the transcript. If there's no speech, reply with nothing."},
                {"type": "input_audio", "input_audio": {"data": base64.b64encode(wav).decode(), "format": "wav"}},
            ]}],
            "temperature": 0,
            "reasoning_effort": "none",
        }
        try:
            async with ub.http.post(f"{ub.BACKUP_BASE_URL}/chat/completions", json=payload,
                                    headers={"Authorization": f"Bearer {ub.BACKUP_API_KEY}"},
                                    timeout=aiohttp.ClientTimeout(total=30)) as r:
                data = await r.json(content_type=None)
                if r.status == 400 and "reasoning" in str(data).lower():
                    payload.pop("reasoning_effort")
                    async with ub.http.post(f"{ub.BACKUP_BASE_URL}/chat/completions", json=payload,
                                            headers={"Authorization": f"Bearer {ub.BACKUP_API_KEY}"},
                                            timeout=aiohttp.ClientTimeout(total=30)) as r2:
                        r, data = r2, await r2.json(content_type=None)
                if r.status == 429:
                    wait = ub.rate_limit_wait(r.headers, data)
                    ears_cooldown["gemini"] = time.time() + wait
                    log.warning("gemini ears rate-limited too, resets in ~%.0fs", wait)
                    return None
                if r.status != 200:
                    log.error("gemini ears error %s: %s", r.status, str(data)[:300])
                    ears_cooldown["gemini"] = time.time() + 300
                    return None
        except Exception:
            log.exception("gemini ears request failed")
            return None
        log.info("transcribed with gemini (backup ears)")
        return data["choices"][0]["message"]["content"] or ""

    async def _tts(self, text: str) -> str | None:
        czech = bool(CZECH_RE.search(text))
        if not czech:
            path = await self._tts_groq(text)
            if path:
                return path
        return await self._tts_edge(text, EDGE_VOICE_CS if czech else EDGE_VOICE_EN)

    async def _tts_groq(self, text: str) -> str | None:
        payload = {"model": TTS_MODEL, "input": text, "voice": TTS_VOICE, "response_format": "wav"}
        try:
            async with ub.http.post(f"{ub.LLM_BASE_URL}/audio/speech", json=payload,
                                    headers={"Authorization": f"Bearer {ub.LLM_API_KEY}"},
                                    timeout=aiohttp.ClientTimeout(total=30)) as r:
                if r.status != 200:
                    log.warning("orpheus tts failed (%s): %s", r.status, (await r.text())[:300])
                    return None
                audio = await r.read()
        except Exception:
            log.exception("orpheus tts request failed")
            return None
        fd, path = tempfile.mkstemp(suffix=".wav")
        with os.fdopen(fd, "wb") as f:
            f.write(audio)
        return path

    async def _tts_edge(self, text: str, voice: str) -> str | None:
        if edge_tts is None:
            log.error("no tts available (edge-tts not installed)")
            return None
        fd, path = tempfile.mkstemp(suffix=".mp3")
        os.close(fd)
        try:
            await edge_tts.Communicate(text, voice).save(path)
            return path
        except Exception:
            log.exception("edge tts failed")
            return None
