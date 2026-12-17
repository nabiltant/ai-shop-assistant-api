"""Writes assistant messages, streaming into messages.content (batched ~250 ms -> realtime updates)."""

import json
import logging
import time
from collections.abc import AsyncIterator

from app.config import get_settings
from app.core import llm
from app.core.ranking import Ranked, money
from app.db.postgrest import db, eq

log = logging.getLogger(__name__)

FLUSH_EVERY_S = 0.25

ANSWER_SYSTEM = """You are Oria, a friendly, concise shopping assistant.
Write the final recommendation for the user's request using ONLY the ranked data provided (never invent prices,
stores or specs). Format: one short intro sentence, then the top picks as short bullet lines
("**Product** - price at store - why"), then one line of advice (e.g. whether to wait for a deal or track the price).
Max ~120 words. Use the user's language."""

CHAT_SYSTEM = """You are Oria, a friendly AI shopping assistant inside a mobile app. You help people choose the best
product at the best price, track prices and set up scheduled checks. Keep replies short (max ~80 words).
If the user seems to want a product, invite them to say what they need and their budget."""


async def set_message(message_id: str, **values) -> None:
    await db.update("messages", values, {"id": eq(message_id)})


async def _pump(message_id: str, chunks: AsyncIterator[str], prefix: str = "") -> str:
    text, last = prefix, 0.0
    await set_message(message_id, status="streaming")
    async for chunk in chunks:
        text += chunk
        if time.monotonic() - last >= FLUSH_EVERY_S:
            await set_message(message_id, content=text)
            last = time.monotonic()
    await set_message(message_id, content=text, status="complete")
    return text


async def _fake_stream(text: str) -> AsyncIterator[str]:
    for word in text.split(" "):
        yield word + " "


def ranked_payload(ranked: list[Ranked], providers: dict[str, dict]) -> list[dict]:
    out = []
    for r in ranked[:5]:
        o = r.best_offer or {}
        out.append({
            "rank": r.rank, "badge": r.badge, "title": r.product["title"],
            "price": money(float(o["price"]), o.get("currency")) if o.get("price") is not None else None,
            "store": providers.get(o.get("provider_id"), {}).get("name"),
            "rating": r.product.get("rating"), "reviews": r.product.get("review_count"),
            "why": r.reason,
        })
    return out


def template_answer(query: str, ranked: list[Ranked], providers: dict[str, dict]) -> str:
    if not ranked:
        return (f"I couldn't find good offers for “{query}” right now. Try different words or a higher budget, "
                "or let me track it for you.")
    labels = {"best_overall": "🏆 Best overall", "best_price": "💸 Best price",
              "fastest_delivery": "🚚 Fastest delivery", "top_rated": "⭐ Top rated"}
    lines = [f"Here are my top picks for “{query}”:"]
    for item in ranked_payload(ranked, providers)[:4]:
        tag = labels.get(item["badge"] or "", f"#{item['rank']}")
        lines.append(f"• {tag}: **{item['title']}**: {item['why']}")
    lines.append("Tap a product to compare stores, or track the price and I'll tell you when it drops.")
    return "\n".join(lines)


async def stream_answer(message_id: str, query: str, ranked: list[Ranked], providers: dict[str, dict]) -> str:
    s = get_settings()
    if s.llm_enabled and ranked:
        try:
            msgs = [
                {"role": "system", "content": ANSWER_SYSTEM},
                {"role": "user", "content": f"Request: {query}\nRanked data (JSON):\n"
                                            f"{json.dumps(ranked_payload(ranked, providers), ensure_ascii=False)}"},
            ]
            return await _pump(message_id, llm.stream(msgs))
        except Exception as e:  # noqa: BLE001
            log.warning("LLM answer failed, using template: %s", e)
    return await _pump(message_id, _fake_stream(template_answer(query, ranked, providers)))


async def stream_chat(message_id: str, history: list[dict]) -> str:
    s = get_settings()
    if s.llm_enabled:
        try:
            msgs = [{"role": "system", "content": CHAT_SYSTEM}] + [
                {"role": h["role"], "content": h["content"]}
                for h in history[-10:]
                if h["role"] in ("user", "assistant")
            ]
            return await _pump(message_id, llm.stream(msgs))
        except Exception as e:  # noqa: BLE001
            log.warning("LLM chat failed, using template: %s", e)
    text = ("Hi! I'm Oria 👋 Tell me what you're looking for and your budget, e.g. "
            "“noise-cancelling headphones under €300”, and I'll compare stores for you.")
    return await _pump(message_id, _fake_stream(text))
