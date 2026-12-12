"""Shared AI settings for Azi: the same Groq key and models the userbot uses.

Keys come from Azi's own .env first (AI_API_KEY, AI_BASE_URL, AI_MODEL, AI_FALLBACKS),
otherwise from userbot/.env (LLM_API_KEY, LLM_BASE_URL, LLM_MODEL, LLM_FALLBACKS)."""
import logging
import os
import pathlib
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


API_KEY = env("AI_API_KEY", "LLM_API_KEY")
API_URL = env("AI_BASE_URL", "LLM_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/")
MODEL = env("AI_MODEL", "LLM_MODEL", "moonshotai/kimi-k2-instruct-0905")
FALLBACKS = [m for m in env("AI_FALLBACKS", "LLM_FALLBACKS",
                            "llama-3.3-70b-versatile,openai/gpt-oss-120b").replace(" ", "").split(",") if m]
MODELS = [MODEL] + [m for m in FALLBACKS if m != MODEL]
_cooldown: Dict[str, float] = {}  # model -> time it can be used again (free daily limits)


async def chat(http: aiohttp.ClientSession, messages: List[dict], tools: Optional[List[dict]] = None,
               temperature: float = 0.6) -> Optional[dict]:
    """One chat completion, trying the backup models when one is rate-limited. Returns the message dict."""
    if not API_KEY:
        return None
    for model in MODELS:
        if _cooldown.get(model, 0) > time.time():
            continue
        payload = {"model": model, "messages": messages, "temperature": temperature, "max_tokens": 900}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        try:
            async with http.post(f"{API_URL}/chat/completions", json=payload,
                                 headers={"Authorization": f"Bearer {API_KEY}"},
                                 timeout=aiohttp.ClientTimeout(total=60)) as r:
                data = await r.json(content_type=None)
                if r.status == 429:
                    _cooldown[model] = time.time() + 300
                    log.warning("%s is rate-limited, trying the next model", model)
                    continue
                if r.status != 200:
                    log.warning("%s failed (%s): %s", model, r.status, str(data)[:300])
                    _cooldown[model] = time.time() + 60
                    continue
                return data["choices"][0]["message"]
        except Exception:
            log.exception("AI request to %s failed", model)
            _cooldown[model] = time.time() + 60
    return None
