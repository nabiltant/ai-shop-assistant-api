"""Client for the Hermes API server (OpenAI-compatible /v1/chat/completions).

Always streams: the public endpoint sits behind Cloudflare, which cuts plain requests after 100 s, while
setup jobs (clone, install, learn a store) take minutes. Hermes sends SSE keepalives every 10 s, so a
streamed request stays open as long as the agent works.

Replies must put their final JSON between JSON_START / JSON_END markers, so tool-progress text the agent
may stream before it can never break parsing.
"""

import asyncio
import json
from collections.abc import Callable
from typing import Any

import httpx

from app.config import get_settings
from app.core import llm
from app.core.http import client

JSON_START = "<<<JSON"
JSON_END = "JSON>>>"
REPLY_RULE = (f"When you are done, end your reply with the result JSON wrapped exactly like this:\n"
              f"{JSON_START}\n{{...}}\n{JSON_END}")


class HermesError(RuntimeError):
    pass


class HermesAuthError(HermesError):
    pass


class HermesBusy(HermesError):
    pass


def _http(url: str | None = None) -> httpx.AsyncClient:
    base = (url or get_settings().hermes_url).rstrip("/")
    return client(f"hermes:{base}" if url else "hermes", base_url=base)


def _headers(extra: dict | None = None, key: str | None = None) -> dict:
    h = {"Authorization": f"Bearer {key or get_settings().hermes_api_key}", "Content-Type": "application/json"}
    return h | (extra or {})


async def health() -> dict:
    r = await _http().get("/health", timeout=15)
    r.raise_for_status()
    return r.json()


async def models() -> list[str]:
    r = await _http().get("/v1/models", headers=_headers(), timeout=15)
    if r.status_code == 401:
        raise HermesAuthError("Hermes rejected HERMES_API_KEY (must equal API_SERVER_KEY on the Hermes server)")
    r.raise_for_status()
    return [m.get("id") for m in r.json().get("data", [])]


async def chat(
    messages: list[dict],
    *,
    timeout: float,
    session_key: str | None = None,
    idempotency_key: str | None = None,
    on_text: Callable[[str], None] | None = None,
    endpoint: tuple[str, str, str] | None = None,
) -> tuple[str, int]:
    """Stream one completion. Returns (full text, total tokens). `endpoint`: (url, key, model) of another Hermes."""
    s = get_settings()
    url, key, model = endpoint or (s.hermes_url, s.hermes_api_key, s.hermes_model)
    extra = {}
    if session_key:
        extra["X-Hermes-Session-Key"] = session_key[:256]
    if idempotency_key:
        extra["Idempotency-Key"] = idempotency_key[:255]
    body = {"model": model, "messages": messages, "stream": True,
            "stream_options": {"include_usage": True}}
    parts: list[str] = []
    tokens = 0
    # read timeout = max silence between chunks (keepalives arrive every ~10 s)
    req_timeout = httpx.Timeout(connect=15, read=120, write=30, pool=30)
    try:
        async with asyncio.timeout(timeout):
            async with (_http(url) if endpoint else _http()).stream(
                    "POST", "/v1/chat/completions", json=body, headers=_headers(extra, key),
                    timeout=req_timeout) as r:
                if r.status_code == 401:
                    raise HermesAuthError("Hermes rejected HERMES_API_KEY")
                if r.status_code == 429:
                    raise HermesBusy("Hermes is at max_concurrent_runs")
                if r.status_code >= 400:
                    raise HermesError(f"Hermes {r.status_code}: {(await r.aread())[:300]!r}")
                async for line in r.aiter_lines():
                    if not line.startswith("data:"):
                        continue  # blank lines and ": keepalive" comments
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    if chunk.get("usage"):
                        tokens = int(chunk["usage"].get("total_tokens") or tokens)
                    for choice in chunk.get("choices") or []:
                        text = (choice.get("delta") or {}).get("content")
                        if text:
                            parts.append(text)
                            if on_text:
                                on_text(text)
    except TimeoutError as e:
        raise HermesError(f"Hermes did not finish within {int(timeout)} s") from e
    except httpx.HTTPError as e:
        raise HermesError(f"connection to Hermes failed: {type(e).__name__}: {e}") from e
    return "".join(parts), tokens


def parse_json(text: str) -> Any:
    """Take the JSON between the last JSON_START/JSON_END markers; fall back to the last JSON object."""
    end = text.rfind(JSON_END)
    start = text.rfind(JSON_START, 0, end if end != -1 else None)
    if start != -1 and end > start:
        return llm.extract_json(text[start + len(JSON_START) : end])
    return llm.extract_json(text)
