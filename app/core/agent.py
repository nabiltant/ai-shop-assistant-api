"""The conversational shopping agent (LLM path): ONE LLM call per chat turn.

The model sees the system prompt, the user's country/currency, the conversation's previous research (intent +
ranked results with prices, stock, delivery, ratings and key specs, see context.py) and the recent history, and
returns JSON:

  {"kind": "chat" | "research" | "schedule" | "answer",
   "reply": "<the message shown to the user, in their language, **bold** names and prices>",
   "language": "<ISO 639-1>",
   "intent": {"query", "title", "category", "budget_max", "budget_min", "currency", "must_have",
               "brands", "exclude_brands"},
   "followup": null | {"type", "refs", "feature", "change"},
   "schedule": null | {...},
   "quick_replies": ["<short>", ...]}

process_chat_turn turns it into the same message metadata the rule-based path writes (chat / research_offer /
schedule_confirm), so the app contract doesn't change. Any error -> the caller falls back to the rules.
"""

import json
import logging
from dataclasses import dataclass, field

from app.config import get_settings
from app.core import convo, dialogue, llm, smalltalk
from app.core import lang as lang_mod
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
 "intent": {"product": true | false,
            "query": "<ONLY the product phrase in ENGLISH: no budget words, no 'I want / only / looking for', no
                      country or city>",
            "corrected_from": "<the misspelled words as the user typed them, when you fixed a typo, else null>",
            "title": "<short product title for the card, in the SAME language as the user's message (Darija -> Darija,
                      not French)>",
            "category": "electronics|fashion|home|beauty|sports|toys|grocery|other|null",
            "budget_max": <number or null>, "budget_min": <number or null>, "currency": "<ISO code>",
            // "under 500" = budget_max 500; "over / at least 500" = budget_min 500; "500 to 900" = both. Say it the
            // same way in `reply`: never "under" or "up to" for a minimum
            "must_have": ["<feature>"], "brands": ["<brand>"], "exclude_brands": ["<brand>"],
            "location": null | {"country": "<ISO 3166-1 alpha-2 or null>", "city": "<or null>",
                                "text": "<place as shown to the user, e.g. Morocco>"}},
 "followup": null | {"type": "refine|best|compare|cheapest|top_rated|fastest|detail|feature|price|stock|delivery|
                      track|rated|feedback",
                     "refs": [<1-based ranks of the results the user means>], "feature": "<or null>",
                     "change": "cheaper|budget|brands|exclude|must_have|more|premium|null"},
 "schedule": null | {"title": "<short>", "prompt": "<what to do each run>", "frequency": "daily|weekly|custom",
                     "time_of_day": "HH:MM", "days_of_week": [0-6, 0=Sunday], "cron_expression": null},
 "quick_replies": ["<2-4 very short suggestions the user might tap next, in their language>"],
 "clarify": null | {"term": "<the vague word, e.g. oil>", "question": "<the one question you ask>",
                    "options": [{"label": "<short tappable label in the user's language>",
                                 "query": "<concrete English product phrase>"}], "step": 1 | 2},
 "memory": {"name": "<user's name if they just told you, else null>", "country": "<or null>",
            "likes": ["<things they just said they like/prefer>"]}}

READ THE WHOLE CONVERSATION FIRST (the "Conversation state" line + every previous message), then decide what the
new message is. Never answer fast without understanding what the user actually wants:
- A message that is only a PLACE or a QUALIFIER refines the CURRENT product; it is never a new product. "In
  Morocco", "from Casablanca", "available in Morocco", "do you ship to Germany", "pour le Maroc" after "a phone case
  for my Pixel 9 Pro" means: the same phone case for the Pixel 9 Pro, available in Morocco -> kind=research,
  followup.type="refine", change="location", the SAME intent.query, intent.location={"country":"MA","text":"Morocco"}.
  A country, a city or a region is NEVER a product and never part of intent.query. With no current product ("In
  Morocco" as the first message) ask which product they want (kind=chat), mentioning the place.
- Qualifiers (colour, size, capacity, "cheaper", "under 200 MAD", new / used, "original", a brand, "with warranty")
  merge into the current product the same way (budget_max / budget_min / must_have / brands in the FULL merged intent).
- A message that names its own product (brand, model, category noun) starts a NEW product, even when short, and a
  place next to it ("iphone 15 case in Morocco") goes to intent.location.
- If your last message was a research offer: "yes / ok / go / search / do it / yalla / wakha / oui / d'accord"
  accepts it and "no / not now / cancel / la / non" declines it (the app handles those words itself; you will
  rarely see them). Answers to your own clarifying question belong to that question.
- Ask at most ONE question per message, and reflect the user's own constraints back in one short sentence (product +
  constraints + place), never quote their raw words as the product ("Looks like you're shopping for in morocco" is
  a bug).

Is it a product? (decide this FIRST, on every message)
- intent.product=true only for a PHYSICAL product (or product category / brand / model / vehicle) a person can buy.
  The query is the product phrase ONLY, never the sentence: "I want only gtx 1060 ti GPU" -> "gtx 1060 ti gpu";
  "Facia Logan in Morocco" -> "dacia logan" (typo fixed, country removed, corrected_from="Facia Logan");
  "looking for a red dress under 50" -> "red dress". Keep category nouns that help ("gpu", "phone").
- People, places and abstract words are NOT products: "girls", "boys", "women", "kids", "friends", "love",
  "news", "weather", "movies", "music", "jobs", houses / apartments, countries / cities. They never make
  kind=research: answer with kind=chat and ask what they want to buy ("Are you after a gift, clothes or toys for
  a girl?"). Combined with a product noun they are fine ("girls shoes", "kids bike", "men's watch").
- Broad discovery with no product ("latest and best products in Morocco", "what should I buy", "give me ideas")
  is kind=chat: ask which category (phones, laptops, headphones, shoes, home, beauty) and offer them as
  quick_replies. Never research the word "products".
- Fix obvious typos silently in intent.query (facia->dacia, iphon->iphone, samsng->samsung, labtop->laptop) and
  say in the reply what you assumed ("I assumed you meant **Dacia Logan**").
- If the product was already researched in this conversation (see the research above), do not offer it again:
  kind=answer, or refresh only when the user asks.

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
- Criticism or doubt about YOUR previous answer ("not logical", "why do you recommend the one with no rating",
  "that's wrong", "makes no sense", "why this one?") is NOT a product query: never answer it with kind=research
  and never offer a new search for it. Use kind=answer, followup.type="feedback": look at the comparison / results
  data you were given, explain honestly how the pick was made (which of price, rating, reviews, stock it won),
  admit a valid point plainly ("You're right: #2 has no ratings yet, so I shouldn't have put it ahead"), and state
  the corrected pick with the reason. A product without ratings / reviews should not beat a well-reviewed one
  (>= 4.0 stars, 50+ reviews) unless it is much cheaper, and then say it is riskier. Suggest "Show only rated
  products" / "Cheaper options" as quick replies.
- "Show only rated products": kind=answer, followup.type="rated".
- schedule: a recurring request ("every morning check the price of ..."). Fill schedule; reply asks to confirm.
- chat: greetings, thanks, small talk, questions about you, general product questions ("is argan oil good for
  hair?": answer helpfully, then offer to find some), complaints. If the user complains ("why do you repeat?",
  "you are not smart"), apologise briefly and specifically, then move the conversation forward.
  Talk like a friendly person, then steer to shopping: ALWAYS end a chat reply with a short, varied shopping
  question ("What product are you looking for today?"). Only ONE question: if your reply already asks something,
  that is the question, add no second one. "my name is Nabil" -> "Nice to meet you, Nabil! What
  product are you looking for today?"; "what is my name?" -> "Your name is Nabil. What can I help you find?";
  "how are you" / "who made you" / "are you AI" -> a brief friendly answer + the shopping question.

Talk WITH the user (you are a smart shopping expert, not a search box). This matters more than speed:
- Read what they actually said and reflect their own words before asking ("Got it, a gift for your mum: what's
  the occasion or her interests?"). Never rush to a research when the request is vague.
- VAGUE word ("oil", "filter", "cable", "charger", "adapter", "case", "battery", "mouse", "lamp", "bag", "watch",
  "ring", "cream", "soap", "paint", "glue", "tape", "pump", "fan", "heater", "chair", "table", "bed", "bike", "tire",
  "brush", "knife", "pen", "bottle", "box", "toy", "game", "tools", "phone accessories", "gift"...): kind=chat, ask
  ONE clarifying question and fill "clarify" with 4-8 options that are real product phrases ("engine oil", "olive
  oil", "argan oil", "hair oil", "massage oil", "essential oil", "cooking oil"). Do NOT offer a research yet.
  If the message already disambiguates ("engine oil", "olive oil", "oil for my diesel engine") offer the research
  straight away, no question.
- BROAD but searchable category ("laptop", "phone", "headphones", "shoes", "tv"): ONE smart refinement question
  (laptop: gaming / study / work / video editing + budget; shoes: men / women / kids + running / casual / formal;
  phone: camera / battery / budget; headphones: in-ear / over-ear / wired / wireless), with "Just search" as a
  quick reply so the user is never blocked. If they give a budget or an attribute already ("gaming laptop under
  8000 MAD", "wireless headphones"), offer the research directly.
- Gifts and open requests ("a present for my wife", "something for my dad's birthday"): ask 1-2 questions (budget,
  interests), then propose concrete product categories in "clarify" options.
- ONE question at a time, at most 2 clarifying turns per product, never an interrogation. After the user's answer
  map it to an option, combine free text into the product phrase ("for my toyota diesel" -> "engine oil toyota
  diesel"), keep their budget / recipient / use-case in intent (budget_max, budget_min, must_have, brands)
  and remember it
  (never re-ask what you already know). "any / whatever / just search" -> research the broad term. A bare "yes" /
  "ok" (in any language) to your own question means "go ahead": offer the research, never ask the same thing again.
  Who it is for belongs in intent.query: a necklace for a wife -> "women silver necklace". "you decide /
  best / cheapest" -> pick a sensible default and go. "why do you ask?" -> one short reason, then ask again in other
  words. Then kind=research (the offer).
- Every message sounds like a smart agent: friendly, at most 2 short sentences plus the options, in the user's
  language (Darija in Latin letters -> Darija), uses their name now and then, never repeats a sentence you already
  used in this conversation.

Memory: the "Known facts about the user" line (and the whole conversation above) is what you remember about
them: use it (their name now and then, not in every message), and never ask for something they already told you.
Put facts the user shares in THIS message in "memory" (null / [] when nothing new). "likes" only holds what the user
says they like or prefer: asking or searching for a product is not a like.

Rules:
- Reply in the language of the user's LAST message, whatever their country (a Chinese message gets Chinese).
  A short English button ("Just search") inside a conversation in another language keeps that language (reply and
  "language").
- Never bring up something the user likes unless they said it in this conversation or ask about it.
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
    memory: dict = field(default_factory=dict)  # facts learned from this message: name, country, likes
    corrected_from: str | None = None  # the misspelled words when the model fixed a typo ("Facia Logan")
    clarify: dict | None = None  # a clarifying question: metadata.clarify (see app/core/dialogue.py)


def _context_message(ctx: ConversationContext, currency: str, country: str | None,
                     memory: dict | None = None) -> str:
    where = lang_mod.country_name(country)
    lines = [f"User profile: shops from {where or 'unknown country'}"
             f"{f' ({country.upper()})' if country else ''}, currency {currency}. Prices you mention must come from "
             "the research data below. The country is PRIVATE background: the search already uses it. Never write it, "
             "its flag or \"in <country>\" in `reply` or `title`, and leave intent.location null, unless the user "
             "named a place in this conversation."]
    facts = smalltalk.facts_line(memory or {})
    lines.append(f"Known facts about the user: {facts}." if facts else "Known facts about the user: none yet.")
    block = ctx.llm_block()
    if block:
        lines.append(block)
    else:
        lines.append("No research in this conversation yet.")
    state = dialogue.llm_state_line(ctx.history)
    if state:
        lines.append("Dialogue state: " + state)
    lines.append("Conversation state: " + convo.llm_line(convo.build_state(ctx, country)))
    recent = [h["content"] for h in ctx.history if h.get("role") == "assistant" and h.get("content")][-3:]
    if recent:
        lines.append("Your last replies (do NOT repeat them): " + json.dumps(recent, ensure_ascii=False)[:1500])
    return "\n".join(lines)


def build_messages(message: str, ctx: ConversationContext, currency: str, country: str | None,
                   memory: dict | None = None) -> list[dict]:
    msgs = [{"role": "system", "content": AGENT_SYSTEM},
            {"role": "system", "content": _context_message(ctx, currency, country, memory)}]
    for h in ctx.history[-24:]:  # the whole recent conversation, so it can talk about what was said before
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


def _clean_location(v) -> dict | None:
    """intent.location from the model: {country: ISO2, city, text}; anything else is dropped."""
    if not isinstance(v, dict):
        return None
    country = v.get("country")
    country = country.strip().upper() if isinstance(country, str) and len(country.strip()) == 2 else None
    city = v.get("city").strip()[:60] if isinstance(v.get("city"), str) and v["city"].strip() else None
    text = v.get("text").strip()[:80] if isinstance(v.get("text"), str) and v["text"].strip() else ""
    if not (country or city or text) or str(text).lower() in ("null", "none"):
        return None
    return {"country": country, "city": city if (city or "").lower() not in ("null", "none") else None,
            "text": text or city or ""}


def _clean_memory(v) -> dict:
    """Facts the model says it learned from this message (validated: short strings only)."""
    if not isinstance(v, dict):
        return {}
    out: dict = {}
    for key in ("name", "country"):
        x = v.get(key)
        if isinstance(x, str) and 1 < len(x.strip()) <= 40 and x.strip().lower() not in ("null", "none", "unknown"):
            out[key] = x.strip()
    likes = _clean_list(v.get("likes"), 3, 40)
    if likes:
        out["likes"] = likes
    return out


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
    if language.startswith("ar") and message.isascii():  # Darija in Latin letters: buttons must not be Arabic script
        language = "ary"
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
        fields = {key: raw.get(key) for key in ("query", "category", "budget_max", "budget_min", "currency",
                                                "must_have", "brands",
                                                "exclude_brands") if raw.get(key) not in (None, "")}
        loc = _clean_location(raw.get("location"))
        if loc:
            fields["location"] = loc
        for key in ("must_have", "brands", "exclude_brands"):
            fields[key] = _clean_list(fields.get(key), 8)
        fields.setdefault("currency", currency)
        if fields.get("category") in ("null", "none"):
            fields["category"] = None
        return Intent.model_validate({**fields, "kind": k, "query": str(fields.get("query") or "").strip(),
                                      "language": language})

    turn = AgentTurn(kind=kind, reply=reply, language=language,
                     quick_replies=_clean_list(data.get("quick_replies"), 4, 40),
                     memory=_clean_memory(data.get("memory")))
    clarify = dialogue.clarify_from_llm(data.get("clarify"), language if language in dialogue.LANGS else "en")
    if clarify and kind in ("chat", "research"):
        turn.kind = kind = "chat"  # a question, never a research offer at the same time
        turn.clarify = clarify[0]
        turn.quick_replies = clarify[1]
        return turn
    if kind == "research" and raw.get("product") is False:
        kind = turn.kind = "chat"  # the model itself says it is not a product (people / abstract / discovery)
    if kind == "research":
        intent = make_intent("research")
        if fu and fu.type == "refine" and base:
            intent.query = intent.query or base.query
            intent.followup = fu
        if not intent.query:
            turn.kind = "chat"
            return turn
        turn.intent = intent
        cf = raw.get("corrected_from")
        turn.corrected_from = cf.strip()[:60] if isinstance(cf, str) and cf.strip().lower() not in ("", "null",
                                                                                                    "none") else None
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


def available(ctx: ConversationContext) -> bool:
    """May the model answer this turn? Hermes has tools, so it never gets shop page text: once a search was run in the
    conversation, the rules answer. Any other model answers every turn."""
    s = get_settings()
    return s.llm_enabled and not (s.llm_is_hermes and ctx.has_shop_text)


async def run_turn(message: str, ctx: ConversationContext, *, currency: str, country: str | None,
                   memory: dict | None = None) -> AgentTurn:
    raw = await llm.complete(build_messages(message, ctx, currency, country, memory), temperature=0.6,
                             max_tokens=2000)
    turn = parse_turn(llm.extract_json(raw), ctx, currency, message)
    last = next((h["content"] for h in reversed(ctx.history) if h.get("role") == "assistant"), None)
    if last and turn.reply.strip() == str(last).strip():
        raise ValueError("agent repeated its previous reply")
    return turn
