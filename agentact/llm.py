"""OpenAI calls with JSON output. Every call is wrapped: failures raise LLMError."""
from __future__ import annotations

import json
from functools import lru_cache

from openai import OpenAI

from .config import get_settings


class LLMError(RuntimeError):
    pass


@lru_cache
def _client() -> OpenAI:
    key = get_settings().openai_key
    if not key:
        raise LLMError("OPENAI_API_KEY is empty")
    return OpenAI(api_key=key, timeout=45, max_retries=1)


def transcribe(audio: bytes, filename: str, prompt: str | None = None) -> str:
    """Speech to text for the web mic and live calls (any browser records; the server transcribes).
    prompt: words to expect and the previous chunk's end, so terms and sentences carry over."""
    try:
        resp = _client().audio.transcriptions.create(
            model="gpt-4o-mini-transcribe", file=(filename, audio), language="en",
            **({"prompt": prompt[:800]} if prompt else {}))
        return (getattr(resp, "text", "") or "").strip()
    except LLMError:
        raise
    except Exception as exc:  # network, quota, unsupported audio
        raise LLMError(f"{type(exc).__name__}: {exc}") from exc


def chat_json(system: str, user: str) -> dict:
    try:
        resp = _client().chat.completions.create(
            model=get_settings().model,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            response_format={"type": "json_object"},
        )
        return json.loads(resp.choices[0].message.content or "{}")
    except LLMError:
        raise
    except Exception as exc:  # network, quota, bad JSON
        raise LLMError(f"{type(exc).__name__}: {exc}") from exc
