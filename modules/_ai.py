"""Shared AI settings for Azi: the same Groq key, models and Gemini backup the userbot uses.

Keys come from Azi's own .env first (AI_API_KEY, AI_BASE_URL, AI_MODEL, AI_FALLBACKS, AI_BACKUP_*),
otherwise from userbot/.env (LLM_API_KEY, LLM_BASE_URL, LLM_MODEL, LLM_FALLBACKS, BACKUP_*)."""
import base64
import logging
import os
import pathlib
import re
import time
from typing import Dict, List, Optional

import aiohttp
from dotenv import dotenv_values

log = logging.getLogger("ai")

BASE = pathlib.Path(__file__).resolve().parent.parent
_ub_path = BASE / "userbot" / ".env"
USERBOT_ENV: Dict[str, str] = {k: v for k, v in (dotenv_values(_ub_path) if _ub_path.exists() else {}).items() if v}


def env(own: str, userbot: str, default: str = "") -> str:
    return os.getenv(own) or USERBOT_ENV.get(userbot) or default


CZECH_LETTERS = re.compile(r"[ěščřžýůťďň]", re.I)  # letters English never has (not á/é/í, those show up in names)
CZECH_WORDS = re.compile(r"\b(je|jsi|jsem|co|jak|proč|kde|kdy|ahoj|čau|cau|prosím|prosim|díky|diky|děkuju|dekuju|ano|"
                         r"jo|ne|není|neni|můžeš|muzes|udělej|udelej|kolik|tady|tenhle|tohle|mi|mě|me|se|si|na|"
                         r"já|ja|ty|vy|my|to|ten|ta|a|ale|nebo|už|uz|ještě|jeste|taky|fakt|hele|vole|kámo|kamo)\b", re.I)
ENGLISH_WORDS = re.compile(r"\b(the|you|is|are|what|how|why|can|could|please|hey|hi|and|it|this|that|do|does|"
                           r"i|my|me|we|your|time|make|create|tell|delete|channel)\b", re.I)


def reply_language(guild_id: int, text: str) -> str:
    """English unless the server picked "same as the person" on the dashboard's Agent page."""
    from modules._db import get_setting
    if get_setting(guild_id, "ai_language", "english") == "match":
        return language_of(text)
    return "English"


def language_of(text: str) -> str:
    """'Czech' or 'English' for a short message, so replies don't drift into the other language."""
    cz = len(CZECH_LETTERS.findall(text)) * 2 + len(CZECH_WORDS.findall(text))
    en = len(ENGLISH_WORDS.findall(text))
    return "Czech" if cz > en else "English"


def model_list(value: str) -> List[str]:
    return [m.strip() for m in value.split(",") if m.strip()]


API_KEY = env("AI_API_KEY", "LLM_API_KEY")
API_URL = env("AI_BASE_URL", "LLM_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/")
MODEL = env("AI_MODEL", "LLM_MODEL", "moonshotai/kimi-k2-instruct-0905")
FALLBACKS = model_list(env("AI_FALLBACKS", "LLM_FALLBACKS", "llama-3.3-70b-versatile,openai/gpt-oss-120b"))
MODELS = [MODEL] + [m for m in FALLBACKS if m != MODEL]
# small and fast, for yes/no checks
FAST_MODELS = model_list(env("AI_FAST_MODEL", "_", "llama-3.1-8b-instant")) + MODELS

# backup provider (Gemini's OpenAI-compatible API) for when every Groq model is out of free requests
BACKUP_URL = env("AI_BACKUP_BASE_URL", "BACKUP_BASE_URL").rstrip("/")
BACKUP_KEY = env("AI_BACKUP_API_KEY", "BACKUP_API_KEY")
BACKUP_MODELS = model_list(env("AI_BACKUP_MODELS", "BACKUP_MODELS", env("AI_BACKUP_MODEL", "BACKUP_MODEL")))
EARS_BACKUP_MODEL = env("AI_EARS_BACKUP_MODEL", "EARS_BACKUP_MODEL") or (BACKUP_MODELS[0] if BACKUP_MODELS
                                                                         else "gemini-flash-latest")

LAST_MODEL = "-"  # which model gave the last answer (for timing logs)
_cooldown: Dict[str, float] = {}  # "url|model" -> time it can be used again (free daily limits)


def has_backup() -> bool:
    return bool(BACKUP_URL and BACKUP_KEY and BACKUP_MODELS)


def no_thinking(model: str, payload: dict) -> None:
    """Hidden "thinking" makes replies slow and eats the free token budget; chat and voice don't need it."""
    if "gpt-oss" in model:
        payload["reasoning_effort"] = "low"
    elif "gemini" in model or "qwen" in model:
        payload["reasoning_effort"] = "none"


async def _post(http: aiohttp.ClientSession, url: str, key: str, payload: dict):
    async with http.post(f"{url}/chat/completions", json=payload, headers={"Authorization": f"Bearer {key}"},
                         timeout=aiohttp.ClientTimeout(total=60)) as r:
        return r.status, await r.json(content_type=None)


async def chat(http: aiohttp.ClientSession, messages: List[dict], tools: Optional[List[dict]] = None,
               temperature: float = 0.6, max_tokens: int = 900, models: Optional[List[str]] = None) -> Optional[dict]:
    """One chat completion. Tries the Groq models in order, then the Gemini backup. Returns the message dict."""
    chain = [(API_URL, API_KEY, m) for m in (models or MODELS)] if API_KEY else []
    if has_backup():
        chain += [(BACKUP_URL, BACKUP_KEY, m) for m in BACKUP_MODELS]
    for url, key, model in chain:
        slot = f"{url}|{model}"
        if _cooldown.get(slot, 0) > time.time():
            continue
        payload = {"model": model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        no_thinking(model, payload)
        try:
            status, data = await _post(http, url, key, payload)
            if status == 400 and "reasoning" in str(data).lower() and "reasoning_effort" in payload:
                payload.pop("reasoning_effort")  # this model doesn't take it, try without
                status, data = await _post(http, url, key, payload)
            if status == 429:
                _cooldown[slot] = time.time() + 300
                log.warning("%s is rate-limited, trying the next model", model)
                continue
            if status != 200:
                log.warning("%s failed (%s): %s", model, status, str(data)[:300])
                _cooldown[slot] = time.time() + 60
                continue
            if url == BACKUP_URL:
                log.info("answered by the backup model %s", model)
            global LAST_MODEL
            LAST_MODEL = model.split("/")[-1]
            return data["choices"][0]["message"]
        except Exception:
            log.exception("AI request to %s failed", model)
            _cooldown[slot] = time.time() + 60
    return None


async def gemini_ears(http: aiohttp.ClientSession, wav: bytes) -> Optional[str]:
    """Backup speech-to-text through Gemini, for when every Whisper model is out of free requests."""
    if not (BACKUP_URL and BACKUP_KEY):
        return None
    slot = f"{BACKUP_URL}|ears"
    if _cooldown.get(slot, 0) > time.time():
        return None
    payload = {
        "model": EARS_BACKUP_MODEL,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "Transcribe this audio exactly as spoken (it may be Czech or English). The name "
                                     "Azi may appear. Reply with only the transcript. If there's no speech, reply "
                                     "with nothing."},
            {"type": "input_audio", "input_audio": {"data": base64.b64encode(wav).decode(), "format": "wav"}},
        ]}],
        "temperature": 0,
        "reasoning_effort": "none",
    }
    try:
        status, data = await _post(http, BACKUP_URL, BACKUP_KEY, payload)
        if status == 400 and "reasoning" in str(data).lower():  # older models don't know reasoning_effort
            payload.pop("reasoning_effort")
            status, data = await _post(http, BACKUP_URL, BACKUP_KEY, payload)
        if status != 200:
            log.warning("Gemini ears failed (%s): %s", status, str(data)[:200])
            _cooldown[slot] = time.time() + (120 if status == 429 else 300)
            return None
        log.info("transcribed with the Gemini backup")
        return (data["choices"][0]["message"].get("content") or "").strip()
    except Exception:
        log.exception("Gemini ears request failed")
        _cooldown[slot] = time.time() + 120
        return None
