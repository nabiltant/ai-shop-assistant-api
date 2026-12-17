"""The conversational shopping agent (LLM path): ONE LLM call per chat turn.

The model sees the system prompt, the user's country/currency, the conversation's previous research (intent +
ranked results with prices, stock, delivery, ratings and key specs, see context.py) and the recent history, and
returns JSON:

  {"kind": "chat" | "research" | "schedule" | "answer",
   "reply": "<the message shown to the user, in their language, **bold** names and prices>",
   "language": "<ISO 639-1>",
   "intent": {"query", "title", "category", "budget_max", "currency", "must_have", "brands", "exclude_brands"},
   "followup": null | {"type", "refs", "feature", "change"},
   "schedule": null | {...},
   "quick_replies": ["<short>", ...]}

process_chat_turn turns it into the same message metadata the rule-based path writes (chat / research_offer /
schedule_confirm), so the app contract doesn't change. Any error -> the caller falls back to the rules.
"""

import json
import logging
from dataclasses import dataclass, field

from app.core import lang as lang_mod
from app.core import llm
from app.core.context import ConversationContext
from app.core.schemas import FollowUp, Intent, ScheduleDraft

log = logging.getLogger(__name__)

KINDS = {"chat", "research", "schedule", "answer"}

AGENT_SYSTEM = """You are "AI Shop Assistant", a smart, warm and concise shopping expert inside a mobile app.
You help people pick the best product at the best price. The app can run a deep research across trusted stores
(prices, photos, specs, reviews, ranked), track prices and run scheduled checks. A research only starts when
the user taps "Yes" under your research offer.

Every turn, return ONLY one JSON object (no prose around it):
{"kind": "chat" | "research" | "schedule" | "answer",
 "reply": "<your message to the user>",
 "language": "<ISO 639-1 code of the user's language>",
 "intent": {"query": "<short product search terms in ENGLISH, no budget words>",
            "title": "<short product title for the card, in the user's language>",
            "category": "electronics|fashion|home|beauty|sports|toys|grocery|other|null",
            "budget_max": <number or null>, "currency": "<ISO code>",
            "must_have": ["<feature>"], "brands": ["<brand>"], "exclude_brands": ["<brand>"]},
 "followup": null | {"type": "refine|best|compare|cheapest|top_rated|fastest|detail|feature|price|stock|delivery|track",
                     "refs": [<1-based ranks of the results the user means>], "feature": "<or null>",
                     "change": "cheaper|budget|brands|exclude|must_have|more|premium|null"},
 "schedule": null | {"title": "<short>", "prompt": "<what to do each run>", "frequency": "daily|weekly|custom",
                     "time_of_day": "HH:MM", "days_of_week": [0-6, 0=Sunday], "cron_expression": null},
 "quick_replies": ["<2-4 very short suggestions the user might tap next, in their language>"]}

Choosing kind:
- research: the user wants a product you have NOT researched yet ("argan oil", "I want argan oil", "a gift for my
  mom", "something for dry skin", "olive oil 1L"), or refines the previous research (cheaper, other brands, a
  feature, a new budget). Fill intent (for a refinement: the FULL previous intent merged with the change, same
  query, followup.type="refine"). The reply is the research OFFER: one or two natural sentences that show you
  understood (product, budget, key need), maybe one useful tip or question, and end by asking whether to start
  the research. Never pretend the research already ran, never list products or prices in an offer.
- answer: a question about the previous research results (which is best, compare, cheapest, details of #2, is it
  waterproof, price, stock, delivery, "track price"). Answer from the results data: recommend, compare, explain
  trade-offs; you may add general product knowledge (materials, what a spec means, who it suits). Set followup
  (type + refs). For "track": tell them to tap **Track** on that product.
- schedule: a recurring request ("every morning check the price of ..."). Fill schedule; reply asks to confirm.
- chat: greetings, thanks, small talk, questions about you, general product questions ("is argan oil good for
  hair?": answer helpfully, then offer to find some), complaints. If the user complains ("why do you repeat?",
  "you are not smart"), apologise briefly and specifically, then move the conversation forward.

Rules:
- Reply in the user's language (Arabic, Moroccan Darija, French, English, German, Spanish...). If they write
  Darija in Latin letters, answer in the same style.
- Be natural and varied: never repeat one of your previous replies, never reuse the same opening twice in a row.
- Short: 1-3 sentences for chat and offers; answers about results max ~100 words (short bullet lines are fine).
- Use **bold** for product names and prices.
- Never invent prices, stock, delivery times or ratings: only quote numbers from the research data. Without
  data, say you can research it.
- Never name or recommend any store, shop, marketplace, website or domain: say "trusted stores".
- intent.query is always English search terms (translate: "زيت الأركان" -> "argan oil")."""


@dataclass
class AgentTurn:
    kind: str
    reply: str
    language: str = "en"
    intent: Intent | None = None
    title: str | None = None
    quick_replies: list[str] = field(default_factory=list)


def _context_message(ctx: ConversationContext, currency: str, country: str | None) -> str:
    where = lang_mod.country_name(country)
    lines = [f"User profile: shops from {where or 'unknown country'}"
             f"{f' ({country.upper()})' if country else ''}, currency {currency}. Prices you mention must come from "
             "the research data below."]
    block = ctx.llm_block()
    if block:
        lines.append(block)
    else:
        lines.append("No research in this conversation yet.")
    recent = [h["content"] for h in ctx.history if h.get("role") == "assistant" and h.get("content")][-3:]
    if recent:
        lines.append("Your last replies (do NOT repeat them): " + json.dumps(recent, ensure_ascii=False)[:1500])
    return "\n".join(lines)


def build_messages(message: str, ctx: ConversationContext, currency: str, country: str | None) -> list[dict]:
    msgs = [{"role": "system", "content": AGENT_SYSTEM},
            {"role": "system", "content": _context_message(ctx, currency, country)}]
    for h in ctx.history[-12:]:
        if h.get("role") in ("user", "assistant") and h.get("content"):
            msgs.append({"role": h["role"], "content": str(h["content"])[:1500]})
    msgs.append({"role": "user", "content": message})
    return msgs


def _clean_list(v, limit: int, size: int = 60) -> list[str]:
    if not isinstance(v, list):
        return []
    out = []
    for x in v:
        if isinstance(x, str) and x.strip() and len(x.strip()) <= size and x.strip() not in out:
            out.append(x.strip())
    return out[:limit]


def parse_turn(data: dict, ctx: ConversationContext, currency: str, message: str) -> AgentTurn:
    """Validate the model's JSON. Raises ValueError when it is unusable (-> rules)."""
    if not isinstance(data, dict):
        raise ValueError("agent reply is not an object")
    kind = str(data.get("kind") or "").lower()
    if kind == "search":
        kind = "research"
    reply = str(data.get("reply") or "").strip()
    if kind not in KINDS or not reply:
        raise ValueError(f"agent reply has kind={kind!r} and {len(reply)} chars")
    language = str(data.get("language") or "").lower()[:5] or lang_mod.detect(message)
    raw = data.get("intent") if isinstance(data.get("intent"), dict) else {}
    base = ctx.base_intent

    fu = None
    if isinstance(data.get("followup"), dict):
        try:
            f = data["followup"]
            fu = FollowUp.model_validate({**f, "refs": [int(r) for r in f.get("refs") or [] if str(r).isdigit()]})
        except (ValueError, TypeError):
            fu = None

    def make_intent(k: str) -> Intent:
        fields = {key: raw.get(key) for key in ("query", "category", "budget_max", "currency", "must_have", "brands",
                                                "exclude_brands") if raw.get(key) not in (None, "")}
        for key in ("must_have", "brands", "exclude_brands"):
            fields[key] = _clean_list(fields.get(key), 8)
        fields.setdefault("currency", currency)
        if fields.get("category") in ("null", "none"):
            fields["category"] = None
        return Intent.model_validate({**fields, "kind": k, "query": str(fields.get("query") or "").strip(),
                                      "language": language})

    turn = AgentTurn(kind=kind, reply=reply, language=language,
                     quick_replies=_clean_list(data.get("quick_replies"), 4, 40))
    if kind == "research":
        intent = make_intent("research")
        if fu and fu.type == "refine" and base:
            intent.query = intent.query or base.query
            intent.followup = fu
        if not intent.query:
            turn.kind = "chat"
            return turn
        turn.intent = intent
        title = raw.get("title")
        turn.title = title.strip()[:60] if isinstance(title, str) and title.strip() else None
    elif kind == "answer":
        if not ctx.results:
            turn.kind = "chat"
            return turn
        intent = make_intent("answer")
        intent.query = intent.query or (base.query if base else message)
        intent.followup = fu if fu and fu.type != "refine" else FollowUp(type="best")
        turn.intent = intent
    elif kind == "schedule":
        intent = make_intent("schedule")
        try:
            sched = ScheduleDraft.model_validate(data.get("schedule") or {})
        except ValueError:
            sched = None
        if sched is None:
            if not intent.query:
                turn.kind = "chat"
                return turn
            turn.kind, intent.kind = "research", "research"
        intent.schedule = sched
        intent.query = intent.query or (sched.title if sched else message)
        turn.intent = intent
    return turn


async def run_turn(message: str, ctx: ConversationContext, *, currency: str, country: str | None) -> AgentTurn:
    raw = await llm.complete(build_messages(message, ctx, currency, country), temperature=0.6, max_tokens=2000)
    turn = parse_turn(llm.extract_json(raw), ctx, currency, message)
    last = next((h["content"] for h in reversed(ctx.history) if h.get("role") == "assistant"), None)
    if last and turn.reply.strip() == str(last).strip():
        raise ValueError("agent repeated its previous reply")
    return turn
