"""Writes assistant messages, streaming into messages.content (batched ~250 ms -> realtime updates).

White-label rule: no assistant text ever names a store, provider or shop domain. The app shows products as
"from trusted stores"; offer URLs stay in the offers table.
"""

import json
import logging
import re
import time
from collections.abc import AsyncIterator, Callable

from app.config import get_settings
from app.core import llm
from app.core.ranking import Ranked, money
from app.core.schemas import Intent
from app.db.postgrest import db, eq

log = logging.getLogger(__name__)

FLUSH_EVERY_S = 0.25
ASSISTANT_NAME = "AI Shop Assistant"

ANSWER_SYSTEM = f"""You are {ASSISTANT_NAME}, a friendly, concise shopping assistant.
Write the final recommendation for the user's request using ONLY the ranked data provided (never invent prices
or specs). Format: one short intro sentence, then the top picks as short bullet lines
("**Product** - price - why"), then one line of advice (e.g. whether to wait for a deal or track the price).
Never name any store, shop, marketplace, website or domain: say "trusted stores" instead.
Max ~120 words. Use the user's language."""

CHAT_SYSTEM = f"""You are {ASSISTANT_NAME}, a friendly AI shopping assistant inside a mobile app. You help people
choose the best product at the best price: you research products across trusted stores, compare prices, photos,
specs and reviews, track prices and run scheduled checks. Keep replies short (max ~80 words).
Never name or recommend any specific store, shop, marketplace, website or domain: say "trusted stores".
Never invent prices. If the user seems to want a product, ask what exactly they need and their budget.
Use the user's language."""


async def set_message(message_id: str, **values) -> None:
    await db.update("messages", values, {"id": eq(message_id)})


async def _pump(message_id: str, chunks: AsyncIterator[str], prefix: str = "",
                clean: Callable[[str], str] | None = None, final: dict | None = None) -> str:
    text, last = prefix, 0.0
    clean = clean or (lambda t: t)
    await set_message(message_id, status="streaming")
    async for chunk in chunks:
        text += chunk
        if time.monotonic() - last >= FLUSH_EVERY_S:
            await set_message(message_id, content=clean(text))
            last = time.monotonic()
    text = clean(text).strip()
    await set_message(message_id, content=text, status="complete", **(final or {}))
    return text


async def _fake_stream(text: str) -> AsyncIterator[str]:
    for word in text.split(" "):
        yield word + " "


# ------------------------------------------------------------------ white-label
_DOMAIN = re.compile(r"\b(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|de|co\.uk|uk|in|ca|fr|it|es|nl|pl|at|ch|"
                     r"be|se|com\.au|au|net|org|shop|store)\b", re.IGNORECASE)


def scrub_stores(text: str, providers: dict[str, dict] | None = None) -> str:
    """Backstop for LLM output: removes shop domains and "at/from/on <store>" mentions."""
    for p in (providers or {}).values():
        # longest first: "mediamarkt.de" before "MediaMarkt" (else "on a trusted store.de" -> doubled text)
        for name in sorted({p.get("name"), p.get("domain")} - {None, ""}, key=len, reverse=True):
            text = re.sub(rf"\b(at|from|on|via|in)\s+(?:the\s+)?{re.escape(name)}\b", r"\1 a trusted store", text,
                          flags=re.IGNORECASE)
            if "." in name:  # domain-like names ("Amazon.de") are never part of a product title
                text = re.sub(rf"\b{re.escape(name)}\b", "a trusted store", text, flags=re.IGNORECASE)
    return _DOMAIN.sub("a trusted store", text)


# ------------------------------------------------------------------ research answer
def ranked_payload(ranked: list[Ranked], providers: dict[str, dict] | None = None) -> list[dict]:
    out = []
    for r in ranked[:5]:
        o = r.best_offer or {}
        out.append({
            "rank": r.rank, "badge": r.badge, "title": r.product["title"],
            "price": money(float(o["price"]), o.get("currency")) if o.get("price") is not None else None,
            "offers": r.offer_count, "stores": r.store_count,
            "rating": r.product.get("rating"), "reviews": r.product.get("review_count"),
            "why": r.reason,
        })
    return out


def _coverage(ranked: list[Ranked]) -> tuple[int, int]:
    offers = sum(r.offer_count for r in ranked)
    stores = len(set().union(*(r.store_ids for r in ranked))) if ranked else 0
    return offers, stores


def template_answer(query: str, ranked: list[Ranked], providers: dict[str, dict] | None = None) -> str:
    if not ranked:
        return (f"I couldn't find good offers for “{query}” right now. Try different words or a higher budget, "
                "or let me track it for you.")
    labels = {"best_overall": "🏆 Best overall", "best_price": "💸 Lowest price",
              "fastest_delivery": "🚚 Fastest delivery", "top_rated": "⭐ Top rated"}
    offers, stores = _coverage(ranked)
    store_word = "trusted store" if stores == 1 else "trusted stores"
    lines = [f"Here are my top picks for “{query}”, compared across {offers} offers from {stores} {store_word}:"]
    for item in ranked_payload(ranked)[:4]:
        tag = labels.get(item["badge"] or "", f"#{item['rank']}")
        lines.append(f"• {tag}: **{item['title']}**: {item['why']}")
    lines.append("Tap a product to see all offers, photos and specs, or track the price and I'll tell you when it "
                 "drops.")
    return "\n".join(lines)


async def stream_answer(message_id: str, query: str, ranked: list[Ranked], providers: dict[str, dict]) -> str:
    s = get_settings()
    if s.llm_enabled and ranked:
        try:
            offers, stores = _coverage(ranked)
            msgs = [
                {"role": "system", "content": ANSWER_SYSTEM},
                {"role": "user", "content": f"Request: {query}\nCompared {offers} offers from {stores} trusted "
                                            f"stores.\nRanked data (JSON):\n"
                                            f"{json.dumps(ranked_payload(ranked), ensure_ascii=False)}"},
            ]
            return await _pump(message_id, llm.stream(msgs), clean=lambda t: scrub_stores(t, providers))
        except Exception as e:  # noqa: BLE001
            log.warning("LLM answer failed, using template: %s", e)
    return await _pump(message_id, _fake_stream(template_answer(query, ranked)))


# ------------------------------------------------------------------ chat replies
def quick_replies(currency: str = "EUR") -> list[str]:
    return ["Find wireless headphones", f"Best laptop under {money(800, currency)}",
            "Compare running shoes", "What can you do?"]


CHAT_TEMPLATES = {
    "greeting": f"Hi! I'm your {ASSISTANT_NAME}. What product are you looking for today?",
    "thanks": "You're welcome! Is there anything else you'd like me to find or compare?",
    "how_are_you": "I'm doing great, thanks for asking! I'm ready to help you shop smarter. "
                   "What are you looking for today?",
    "about": f"I'm your {ASSISTANT_NAME}. Tell me what you want to buy and I'll run a deep research across "
             "trusted stores: I compare prices, photos, specs and reviews, rank the best options for you, track "
             "prices and can even run scheduled price checks.",
    "help": "Just tell me what you need, for example “wireless headphones under {budget}” or “a good laptop for "
            "students”. I'll offer to research it across trusted stores and show you the best picks. You can also "
            "ask me to check a price every morning.",
    "bye": "Bye! Come back anytime you need help finding something.",
    "fallback": "I'm here to help you shop. What product are you looking for? Tell me what it is and your budget, "
                "and I'll compare the best options for you.",
}


def chat_template(topic: str | None, currency: str = "EUR") -> str:
    text = CHAT_TEMPLATES.get(topic or "fallback", CHAT_TEMPLATES["fallback"])
    return text.replace("{budget}", money(200, currency))


def chat_metadata(currency: str = "EUR") -> dict:
    return {"type": "chat", "quick_replies": quick_replies(currency)}


# quick replies under a finished research answer; every one of them is understood as a follow-up
SEARCH_QUICK_REPLIES = ["Which is best?", "Compare top 2", "Cheaper options", "Track price"]


def context_fallback(what: str, has_results: bool) -> str:
    """Fallback reply when the conversation is about a product but the message wasn't understood."""
    if has_results:
        return (f"I can compare the **{what}** I found, tell you which one I'd pick, look for cheaper options or "
                "track a price. Or tell me about something else you're shopping for.")
    return (f"Want me to research **{what}**, or change the budget or brand first? You can also ask me about "
            "something else.")


async def reply_chat(message_id: str, message: str, history: list[dict], *, topic: str | None = None,
                     currency: str = "EUR", context_block: str = "", fallback: str | None = None,
                     quick: list[str] | None = None) -> str:
    """Normal assistant reply (no research). LLM when configured, friendly templates otherwise.
    `context_block` (previous research + results) is given to the LLM; `fallback` replaces the generic
    fallback template when the conversation already has a product."""
    s = get_settings()
    meta = {"metadata": {"type": "chat", "quick_replies": quick} if quick else chat_metadata(currency)}
    if s.llm_enabled:
        try:
            system = CHAT_SYSTEM
            if context_block:
                system += ("\nThe conversation already has this research (answer questions about it from this data "
                           "only, use **bold** for product names and prices):\n" + context_block)
            msgs = [{"role": "system", "content": system}] + [
                {"role": h["role"], "content": h["content"]}
                for h in history[-10:]
                if h["role"] in ("user", "assistant") and h.get("content")
            ]
            if not msgs[1:] or msgs[-1]["role"] != "user":
                msgs.append({"role": "user", "content": message})
            return await _pump(message_id, llm.stream(msgs), clean=scrub_stores, final=meta)
        except Exception as e:  # noqa: BLE001
            log.warning("LLM chat failed, using template: %s", e)
    text = fallback if (fallback and not topic) else chat_template(topic, currency)
    await set_message(message_id, content=text, status="complete", **meta)
    return text


# ------------------------------------------------------------------ research offer
def research_offer(intent: Intent, title: str, what: str | None = None,
                   content: str | None = None) -> tuple[str, dict]:
    """The message that proposes a research instead of starting one. Returns (content, metadata).
    `title` is the short card title ("Wireless headphones"), `what` the in-sentence form ("wireless headphones").
    `content` overrides the sentence (follow-up refinements: "Want me to look for cheaper ...?")."""
    what = what or title
    budget = f" under {money(intent.budget_max, intent.currency)}" if intent.budget_max else ""
    content = content or (f"Looks like you're shopping for **{what}**{budget}. Want me to run a deep research across "
                          "trusted stores and compare prices, photos, specs and reviews?")
    offer = {
        "query": intent.query, "title": title, "budget_max": intent.budget_max, "currency": intent.currency,
        "category": intent.category, "must_have": intent.must_have, "brands": intent.brands,
        "exclude_brands": intent.exclude_brands, "intent": intent.model_dump(mode="json"),
    }
    if intent.followup and intent.followup.type == "refine":
        offer["refines"] = intent.followup.change  # follow-up of the previous research (cheaper, brands, ...)
    return content, {"type": "research_offer", "state": "pending", "offer": offer}


DECLINE_TEXT = "No problem! Tell me if you want to compare something else."
