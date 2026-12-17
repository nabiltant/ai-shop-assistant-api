"""Turn a user message into an Intent. LLM when configured, rule-based fallback otherwise."""

import logging
import re

from app.config import get_settings
from app.core import llm
from app.core.schemas import Intent, ScheduleDraft

log = logging.getLogger(__name__)

_BUDGET = re.compile(
    r"(?:under|below|less than|max(?:imum)?|up to|<|budget(?: of)?|for)\s*"
    r"(?P<cur1>[€$£])?\s*(?P<num>\d[\d.,]*)\s*(?P<k>k\b)?\s*(?P<cur2>€|\$|£|eur(?:os?)?|usd|dollars?|gbp)?",
    re.IGNORECASE,
)
_GREETING = re.compile(r"^\s*(hi|hello|hey|salut|salam|thanks?|thank you|ok|okay|good (morning|evening))\b[\s!.]*$",
                       re.IGNORECASE)
_SCHEDULE = re.compile(
    r"\b(every\s+(day|morning|evening|night|week|monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
    r"|daily|weekly|each\s+(day|week)|remind me)\b",
    re.IGNORECASE,
)
_DAYS = {"sunday": 0, "monday": 1, "tuesday": 2, "wednesday": 3, "thursday": 4, "friday": 5, "saturday": 6}
_TIME = re.compile(r"\b(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm|h)?\b", re.IGNORECASE)
_FILLER = re.compile(
    r"\b(please|can you|could you|find|show|me|i want|i need|looking for|search(?: for)?|the|a|an|best|good|"
    r"cheap(?:est)?|top|buy|recommend(?:ation)?s?|some|for me)\b",
    re.IGNORECASE,
)
_CURRENCY = {"€": "EUR", "eur": "EUR", "euro": "EUR", "euros": "EUR", "$": "USD", "usd": "USD", "dollar": "USD",
             "dollars": "USD", "£": "GBP", "gbp": "GBP"}

SYSTEM_PROMPT = """You classify shopping-assistant messages and extract a search intent.
Return ONLY a JSON object:
{"kind": "search" | "chat" | "schedule",
 "query": "<short product search terms, English, no budget words>",
 "category": "<electronics|fashion|home|beauty|sports|toys|grocery|other or null>",
 "budget_max": <number or null>, "currency": "<ISO code>",
 "must_have": ["<feature>", ...], "brands": ["<brand>", ...],
 "schedule": null | {"title": "<short>", "prompt": "<what to do each run>",
                     "frequency": "daily"|"weekly"|"custom", "time_of_day": "HH:MM",
                     "days_of_week": [0-6, 0=Sunday], "cron_expression": null}}
kind=schedule when the user asks for something recurring (every day/week, remind me...).
kind=chat for greetings, thanks, or questions that need no product research."""


def normalize_query(query: str) -> str:
    q = _FILLER.sub(" ", query.lower())
    q = re.sub(r"[^\w\s-]", " ", q)
    return re.sub(r"\s+", " ", q).strip()


def cache_key(intent: Intent, country: str | None) -> str:
    budget = int(intent.budget_max) if intent.budget_max else ""
    return f"{normalize_query(intent.query)}|max={budget}|{(country or '').upper()}"


def rule_based(message: str, default_currency: str = "EUR") -> Intent:
    text = message.strip()
    if _GREETING.match(text):
        return Intent(kind="chat", query=text, currency=default_currency)

    budget, currency = None, default_currency
    m = _BUDGET.search(text)
    if m:
        from app.core.schemas import parse_price

        budget = parse_price(m.group("num"))
        if budget is not None and m.group("k"):
            budget *= 1000
        cur = (m.group("cur1") or m.group("cur2") or "").lower()
        currency = _CURRENCY.get(cur, default_currency)

    query = _BUDGET.sub(" ", text) if m else text

    schedule = None
    kind = "search"
    if _SCHEDULE.search(text):
        kind = "schedule"
        days = [d for name, d in _DAYS.items() if name in text.lower()]
        freq = "weekly" if days or re.search(r"\bweek", text, re.I) else "daily"
        if freq == "weekly" and not days:
            days = [1]
        hh, mm = 9, 0
        tm = re.search(r"\bat\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm|h)?\b", text, re.I)
        if tm:
            hh, mm = int(tm.group(1)) % 24, int(tm.group(2) or 0)
            if (tm.group(3) or "").lower() == "pm" and hh < 12:
                hh += 12
        query = _SCHEDULE.sub(" ", query)
        query = re.sub(r"\b(on|at|and|tell me|if|whether|check)\b", " ", query, flags=re.I)
        schedule = ScheduleDraft(
            title=(normalize_query(query) or "Shopping check")[:60].capitalize(),
            prompt=text,
            frequency=freq,
            time_of_day=f"{hh:02d}:{mm:02d}",
            days_of_week=days if freq == "weekly" else [],
        )

    query = normalize_query(query) or text
    return Intent(kind=kind, query=query, budget_max=budget, currency=currency, schedule=schedule)


async def parse(message: str, *, history: list[dict] | None = None, currency: str = "EUR",
                country: str | None = None) -> Intent:
    s = get_settings()
    if s.llm_enabled:
        try:
            msgs = [{"role": "system", "content": SYSTEM_PROMPT}]
            for h in (history or [])[-6:]:
                msgs.append({"role": h["role"], "content": h["content"][:500]})
            msgs.append({"role": "user", "content": message})
            data = llm.extract_json(await llm.complete(msgs, temperature=0, max_tokens=400, timeout=10))
            data.setdefault("currency", currency)
            intent = Intent.model_validate(data)
            intent.country = country
            if not intent.query.strip():
                intent.query = normalize_query(message) or message
            return intent
        except Exception as e:  # noqa: BLE001 - always fall back, never fail the chat
            log.warning("LLM intent parsing failed, using rules: %s", e)
    intent = rule_based(message, currency)
    intent.country = country
    return intent
