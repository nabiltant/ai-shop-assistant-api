"""Minimal client for any OpenAI-compatible Chat Completions API.

Works with OpenAI, Anthropic's OpenAI-compatible endpoint (https://api.anthropic.com/v1/), OpenRouter, Nous Portal,
vLLM, Ollama, ... Only `POST {LLM_BASE_URL}/chat/completions` is used, with `Authorization: Bearer <LLM_API_KEY>`.

Portability rules (so one code path works everywhere):
  - no `response_format`: Anthropic's layer only accepts strict json_schema there; JSON is asked for in the prompt
    and parsed tolerantly by `extract_json`.
  - `temperature` is left out for Claude models / api.anthropic.com (Claude 4.7+ rejects temperature < 1 there);
    override with LLM_OMIT_TEMPERATURE=true|false.
  - LLM_EXTRA_BODY / LLM_EXTRA_HEADERS (JSON) are merged into every request for provider-specific knobs.
"""

import json
import re
from collections.abc import AsyncIterator
from typing import Any

from app.config import get_settings
from app.core.http import client

_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


class LLMError(RuntimeError):
    pass


def _base_url() -> str:
    return get_settings().llm_base_url.strip().rstrip("/")


def _http():
    s = get_settings()
    headers = {"Content-Type": "application/json"}
    if s.llm_api_key:
        headers["Authorization"] = f"Bearer {s.llm_api_key}"
    headers.update({str(k): str(v) for k, v in (s.llm_extra_headers or {}).items()})
    return client(f"llm:{_base_url()}", base_url=_base_url(), headers=headers)


def omit_temperature() -> bool:
    s = get_settings()
    if s.llm_omit_temperature is not None:
        return s.llm_omit_temperature
    return "anthropic.com" in s.llm_base_url.lower() or s.llm_model.lower().startswith(("claude", "anthropic/claude"))


def body(messages: list[dict], *, temperature: float | None, max_tokens: int, stream: bool = False) -> dict:
    s = get_settings()
    out: dict[str, Any] = {"model": s.llm_model, "messages": messages, "max_tokens": max_tokens}
    if temperature is not None and not omit_temperature():
        out["temperature"] = temperature
    if stream:
        out["stream"] = True
    out.update(s.llm_extra_body or {})
    return out


async def complete(
    messages: list[dict], *, temperature: float | None = 0.2, max_tokens: int = 800, timeout: float | None = None
) -> str:
    s = get_settings()
    r = await _http().post("/chat/completions", json=body(messages, temperature=temperature, max_tokens=max_tokens),
                           timeout=timeout or s.llm_timeout_s)
    if r.status_code >= 400:
        raise LLMError(f"LLM {r.status_code}: {r.text[:300]}")
    try:
        content = r.json()["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise LLMError(f"unexpected LLM response: {r.text[:300]}") from e
    if isinstance(content, list):  # some providers return content parts
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return content or ""


async def stream(messages: list[dict], *, temperature: float | None = 0.4, max_tokens: int = 900) -> AsyncIterator[str]:
    s = get_settings()
    payload = body(messages, temperature=temperature, max_tokens=max_tokens, stream=True)
    async with _http().stream("POST", "/chat/completions", json=payload, timeout=max(60.0, s.llm_timeout_s)) as r:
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
            except (json.JSONDecodeError, KeyError, IndexError, TypeError, AttributeError):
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
