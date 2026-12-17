"""Minimal OpenAI-compatible chat client (works with OpenAI, OpenRouter, Nous Portal, vLLM, Hermes, ...)."""

import json
import re
from collections.abc import AsyncIterator
from typing import Any

from app.config import get_settings
from app.core.http import client

_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


class LLMError(RuntimeError):
    pass


def _http():
    s = get_settings()
    headers = {"Content-Type": "application/json"}
    if s.llm_api_key:
        headers["Authorization"] = f"Bearer {s.llm_api_key}"
    return client("llm", base_url=s.llm_base_url.rstrip("/"), headers=headers)


async def complete(
    messages: list[dict], *, temperature: float = 0.2, max_tokens: int = 800, timeout: float = 20
) -> str:
    s = get_settings()
    r = await _http().post(
        "/chat/completions",
        json={"model": s.llm_model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens},
        timeout=timeout,
    )
    if r.status_code >= 400:
        raise LLMError(f"LLM {r.status_code}: {r.text[:300]}")
    return r.json()["choices"][0]["message"]["content"] or ""


async def stream(messages: list[dict], *, temperature: float = 0.4, max_tokens: int = 900) -> AsyncIterator[str]:
    s = get_settings()
    body = {"model": s.llm_model, "messages": messages, "temperature": temperature,
            "max_tokens": max_tokens, "stream": True}
    async with _http().stream("POST", "/chat/completions", json=body, timeout=60) as r:
        if r.status_code >= 400:
            raise LLMError(f"LLM {r.status_code}: {(await r.aread())[:300]!r}")
        async for line in r.aiter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                delta = json.loads(data)["choices"][0].get("delta", {}).get("content")
            except (json.JSONDecodeError, KeyError, IndexError):
                continue
            if delta:
                yield delta


def extract_json(text: str) -> Any:
    """Parse JSON from a model reply that may include code fences or prose around it."""
    t = _FENCE.sub("", text.strip())
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    for open_c, close_c in (("{", "}"), ("[", "]")):
        a, b = t.find(open_c), t.rfind(close_c)
        if a != -1 and b > a:
            try:
                return json.loads(t[a : b + 1])
            except json.JSONDecodeError:
                continue
    raise LLMError("model did not return valid JSON")
