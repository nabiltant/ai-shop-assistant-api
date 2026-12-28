"""Background jobs. Same functions run under arq (Redis) in production or inline (asyncio) in development.

Every job has the arq signature `async def job(ctx, **kwargs)`.
"""

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta

from app.agent import hermes_budget, onboard
from app.agent import setup as agent_setup
from app.config import get_settings
from app.core import (
    agent,
    convo,
    dialogue,
    followup,
    fx,
    matching,
    offers,
    photo_search,
    product_link,
    ranking,
    smalltalk,
    store_names,
    suggest,
    understand,
    writer,
)
from app.core import context as context_mod
from app.core import intent as intent_mod
from app.core import lang as lang_mod
from app.core import product_lexicon as lex
from app.core.executors.base import TaskSpec
from app.core.orchestrator import execute, run_search
from app.core.provenance import SERVER
from app.core.schedule_time import next_for_row
from app.core.schemas import FollowUp, Intent, Location, clean_images
from app.db import repo
from app.db.postgrest import db, eq, gte, in_, is_, lt
from app.workers import deals, notifier
from app.workers import queue as queue_mod
from app.workers.notifier import notify_and_push

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------- chat
_WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]


async def process_chat_turn(
    ctx, *, conversation_id: str, user_id: str, message: str, assistant_message_id: str
) -> None:
    """One chat message -> one assistant reply. Never starts a research by itself:
    chat -> normal reply · product -> research OFFER (accepted via POST /v1/messages/{id}/research)
    · recurring request -> schedule confirmation (POST /v1/messages/{id}/schedule).
    LLM configured -> one conversational agent call (app/core/agent.py, see `available`); on any error -> rules."""
    try:
        await fx.ensure_fresh()
        profile = await repo.get_profile(user_id)
        currency = profile.get("currency") or "EUR"
        country = profile.get("country")
        await _maybe_onboard(profile, currency)
        ctx = await context_mod.load(conversation_id, current=message, history_limit=24, currency=currency)

        # "Search again" sends the words of an old search: when they come from a photo or a shop page, Hermes must not
        # get them (not now, and not from the history in a later turn)
        said = [message, *(str(h["content"]) for h in ctx.history if h.get("role") == "user")]
        if not ctx.untrusted_words and await _repeats_untrusted_search(user_id, said):
            ctx.untrusted_words = True

        # a pasted shop link: search the product named in it, never the address itself
        linked = product_link.read(message)
        if linked and not linked[0]:
            await writer.set_message(assistant_message_id, status="complete", content=product_link.UNREADABLE,
                                     metadata={"type": "chat", "quick_replies": []})
            return
        if linked:  # an offer for the named product, built without the chat model
            await _write_link_offer(*linked, ctx, country, currency, assistant_message_id)
            return

        # user memory: what the user tells us (name, country, likes) is remembered across conversations
        stored = profile.get("memory") if isinstance(profile.get("memory"), dict) else {}
        facts = smalltalk.extract_facts(message)
        memory = smalltalk.merge_memory(stored, facts)
        if memory != stored:
            await repo.save_memory(user_id, memory)
        known = smalltalk.known_facts(memory, ctx.history)  # + facts from the conversation history

        if lex.is_refresh_request(message) and ctx.search_intent:  # "Refresh results": a forced new research offer
            await _write_refresh_offer(ctx, country, assistant_message_id)
            return

        # a store named in the user's own words ("... in Amazon"): it is read here, because the chat model returns the
        # product phrase only; everything after this sees the message without the store words
        ask = await _read_stores(message, ctx)
        if ask.alone and await _write_store_turn(ask, ctx, country, currency, smalltalk.reply_language(message),
                                                 assistant_message_id):
            return
        stores = _StoreWish.of(ask, ctx, await _providers())
        if ask.text.strip():
            message = ask.text

        # the whole conversation decides what this message is (app/core/convo.py): a typed yes / no to the pending
        # offer, a place with no product ("In Morocco"), a bare "yes" with nothing pending ...
        state = convo.build_state(ctx, country)
        route = convo.classify(message, state)
        reply_lang = smalltalk.reply_language(message)
        translated = None
        # a short answer under an offer that our word lists don't know: "sí", "evet", "好的" ...
        if state.pending_offer and route.role == "other" and not route.location and not ctx.untrusted_words \
                and len(message.split()) <= 3 and not any(c.isdigit() or c in "?？؟" for c in message):
            read = await understand.to_english(message, followup.shop_text(ctx))
            if read and (answer := convo.typed_reply(read[0])):
                route, reply_lang = convo.Route(role=answer), read[1]
                translated = read[1]
        if route.role in ("accept", "decline"):
            await _typed_offer_reply(route.role, state, user_id, assistant_message_id, reply_lang,
                                     _buttons(ctx, currency, reply_lang))
            if translated and route.role == "decline":
                said = await db.select_one("messages", columns="content", filters={"id": eq(assistant_message_id)})
                content = await understand.localize((said or {}).get("content") or "", translated)
                if content:
                    await writer.set_message(assistant_message_id, content=content)
            return
        if route.role == "orphan_accept":
            text = convo.orphan_yes_reply(reply_lang, ctx.history)
            quick = _buttons(ctx, currency, reply_lang)
            await writer.set_message(assistant_message_id, status="complete", content=text,
                                     metadata={"type": "chat", "quick_replies": quick})
            return
        if route.role == "location" and route.location:
            await _write_location_turn(route.location, state, ctx, country, currency, reply_lang,
                                       assistant_message_id)
            return

        if agent.available(ctx):
            try:
                turn = await agent.run_turn(message, ctx, currency=currency, country=country, memory=known)
                if turn.memory:
                    new = smalltalk.merge_memory(memory, turn.memory)
                    if new != memory:
                        await repo.save_memory(user_id, new)
                await _write_agent_turn(turn, ctx, profile, message, assistant_message_id, conversation_id, stores)
                return
            except Exception as e:  # noqa: BLE001 - the rules always answer
                log.warning("LLM agent failed, using rules: %s", e)

        spoken = None  # the language of a message the rules read in translation
        if ctx.has_results and not followup.read_by_rules(message, ctx):
            read = None if ctx.untrusted_words else await understand.to_english(message, followup.shop_text(ctx))
            message, spoken = read if read else (followup.in_english(message), None)
        sig = intent_mod.Signals(message)
        product_ask = bool(sig.shop_verb or sig.priced or sig.brands or sig.models)
        if smalltalk.is_personal(message) and not product_ask:  # "my name is X", "how are you", "and you?"...
            reply = smalltalk.respond(message, ctx.history, memory=known, facts=facts)
            if reply:
                await _write_smalltalk(reply, ctx, currency, assistant_message_id)
                return

        # "I'm Nabil and I want argan oil": the introduction is remembered, the rest is the request
        request = smalltalk.strip_intro(message) if facts.get("name") and product_ask else message
        if route.location and route.rest:  # "iphone 15 case in Morocco": the place is a constraint, not the product
            request = lex.strip_location(request) or request
        # the dialogue manager: vague words ("oil") and broad ones ("laptop") are asked about before any research,
        # and the user's answer to such a question is resolved here (app/core/dialogue.py)
        dlg = dialogue.handle(request, ctx.history, language=smalltalk.reply_language(request), name=known.get("name"),
                              currency=currency, has_results=ctx.has_results, probe=_followup_probe(ctx))
        if dlg.action == "ask":
            await writer.set_message(assistant_message_id, status="complete", content=dlg.content,
                                     metadata=dlg.metadata)
            return
        resolved = dlg if dlg.action == "offer" else None
        if resolved:
            request = resolved.request
        intent = await intent_mod.parse(request, history=ctx.history, currency=currency, country=country,
                                        context=None if (resolved or route.new_product) else ctx, use_llm=False)
        language = resolved.language if resolved else (intent.language or lang_mod.detect(request))
        if resolved:
            intent = _resolved_intent(intent, resolved, request, currency, country, language)

        if intent.kind == "schedule" and intent.schedule:
            await _write_schedule(intent.schedule, profile, assistant_message_id, stores=stores.asked)
            return

        if intent.kind == "answer" and ctx.results:
            if stores.differs(ctx.base_intent):  # "is it cheaper on amazon?": the results are from other stores
                await _write_store_offer(stores.asked, ctx, country, language, assistant_message_id)
                return
            # a question about the previous research: answered from the stored results, no new research
            content, metadata = followup.answer(intent, ctx, currency)
            metadata = _with_store_limit(metadata, ctx)
            content = await understand.localize(content, spoken, followup.shop_text(ctx))
            await writer.set_message(assistant_message_id, status="complete", content=content, metadata=metadata)
            return

        base = ctx.base_intent
        if intent.kind == "chat" and intent_mod.chat_topic(message) is None:
            # not a product ("girls"), unclear ("ketchup"?) or a discovery request ("latest and best products")
            an = lex.analyze(request, language, ctx.history)
            if an.action in ("clarify", "discover"):
                await _write_guidance(an, ctx, profile, language, assistant_message_id)
                return
        if intent.kind in ("chat", "answer"):
            reply = smalltalk.respond(message, ctx.history, memory=known, facts=facts)
            if reply:
                await _write_smalltalk(reply, ctx, currency, assistant_message_id)
                return
            if not base and intent_mod.chat_topic(message) is None:  # unknown text: friendly, never a template loop
                text = smalltalk.fallback(ctx.history, language=smalltalk.reply_language(message),
                                          name=known.get("name"))
                await writer.set_message(assistant_message_id, status="complete", content=text,
                                         metadata=writer.chat_metadata(currency))
                return
            what = intent_mod.pretty(base.query) if base else ""
            await writer.reply_chat(
                assistant_message_id, message, ctx.history, topic=intent_mod.chat_topic(message), currency=currency,
                context_block=ctx.llm_block(),
                fallback=writer.context_fallback(followup.plural(what), ctx.has_results, ctx.history)
                if base else None,
                quick=_buttons(ctx, currency, language),
                language=language, use_llm=False,
            )
            return

        intent.kind = "research"
        intent.language = language
        _attach_location(intent, route.location or resolved_location(resolved), state)
        left_out = await _limit_to_stores(intent, stores, ctx, country, assistant_message_id)
        if left_out is None:
            return
        if intent.followup and intent.followup.type == "refine" and base:
            # refinement of the previous research / offer: same product, changed budget / brands / features
            intent.query = intent.query or base.query
            what = intent_mod.pretty(intent.query)
            content, metadata = writer.research_offer(intent, intent_mod.offer_title(intent.query), what,
                                                      content=followup.refine_text(intent, what),
                                                      history=ctx.history)
            await _supersede_pending(state, assistant_message_id)  # "black" after the offer: the old offer is replaced
        else:
            if await _reuse_research(conversation_id, intent, assistant_message_id):
                return  # this product was already researched in this conversation
            title, what, corrected = _offer_parts(intent, request, language, ctx.history)
            if resolved:
                content, metadata = writer.research_offer(intent, title, what,
                                                          content=dialogue.offer_text(resolved, what))
                metadata["offer"]["clarified"] = resolved.mode
            else:
                content, metadata = writer.research_offer(intent, title, what, history=ctx.history)
                if corrected:
                    content = _corrected_note(title, corrected) + content
                    metadata["offer"]["corrected_from"] = corrected
                content += dialogue.budget_note(intent.query, message, bool(intent.budget_max or intent.budget_min),
                                      currency, language)
        content += left_out
        await writer.set_message(assistant_message_id, status="complete", content=content, metadata=metadata)
    except Exception:
        log.exception("chat turn failed")
        await writer.set_message(assistant_message_id, status="error",
                                 content="Sorry, I couldn't process that. Please try again.")


def _fix_limits(intent: Intent, message: str) -> bool:
    """The price limits the user wrote win over the model's ("over $500" is a minimum). True = something changed."""
    low, high, currency = intent_mod._limits(message)
    before = (intent.budget_min, intent.budget_max)
    if low is not None:
        intent.budget_min = low
        if high is not None or (intent.budget_max is not None and intent.budget_max <= low):
            intent.budget_max = high
    elif high is not None and intent.budget_min is not None and intent.budget_min >= high:
        intent.budget_min, intent.budget_max = None, high  # "under 500" read as a minimum
    if (intent.budget_min, intent.budget_max) == before:
        return False
    intent.currency = currency or intent.currency
    return True


def _buttons(ctx: context_mod.ConversationContext, currency: str, language: str | None = None) -> list[str]:
    """About the product of this conversation; the general examples only when there is none."""
    return suggest.for_product(ctx.base_intent, currency, language, has_results=ctx.has_results)


# ------------------------------------------------------------------ stores the user named (app/core/store_names.py)
async def _providers() -> list[dict]:
    try:
        return await repo.providers()
    except Exception:  # noqa: BLE001 - the well-known names still work
        log.exception("loading the stores failed")
        return []


def _with_store_limit(metadata: dict, ctx: context_mod.ConversationContext) -> dict:
    """A comparison of store-limited results: the app must not show offers of other stores in it either."""
    return {**metadata, **ctx.store_limit} if metadata.get("compare") else metadata


async def _read_stores(message: str, ctx: context_mod.ConversationContext) -> store_names.Ask:
    last = ctx.history[-1] if ctx.history else {}
    # "yes" to "Do you want me to search all stores?"
    if last.get("guidance") in ("store_unavailable", "store_empty") and convo.typed_reply(message) == "accept":
        return store_names.Ask("", clear=True, alone=True)
    return store_names.read(message, await _providers(),
                            bare=ctx.base_intent is not None or bool(last.get("clarify")))


class _StoreWish:
    """The stores of this turn. `asked`: named in this message ([] = "all stores"), None = nothing said.
    `carried`: named while the assistant was still asking about the product ("a phone on amazon" -> "Which one?")."""

    def __init__(self, asked: list[str] | None = None, carried: list[str] | None = None):
        self.asked, self.carried = asked, carried or []

    @classmethod
    def of(cls, ask: store_names.Ask, ctx: context_mod.ConversationContext, providers: list[dict]) -> "_StoreWish":
        if ask.clear or ask.stores:
            return cls(ask.stores)
        turns = 0
        for h in reversed(ctx.history):
            if h.get("role") == "assistant":
                if h.get("type") not in (None, "chat") or h.get("guidance") == "store_unavailable":
                    break  # an offer or an answer ended that request
            elif h.get("role") == "user":
                said = store_names.read(str(h.get("content") or ""), providers)
                turns += 1
                if said.clear or said.stores or turns >= 3:
                    return cls(None, said.stores)
        return cls()

    def differs(self, base: Intent | None) -> bool:
        before = {s.lower() for s in base.stores} if base else set()
        return bool(self.asked) and {s.lower() for s in self.asked} != before


async def _limit_to_stores(intent: Intent, wish: _StoreWish, ctx: context_mod.ConversationContext,
                           country: str | None, assistant_message_id: str) -> str | None:
    """Puts the stores of this request into the intent. Returns a sentence about stores we can not search ("" = none),
    or None when there is no other one: then the message that says so is already written."""
    if ctx.untrusted_words:  # any words here can come from the photo, through our earlier answers
        intent.shop_text = True
    base = ctx.base_intent
    same = bool(base and ((intent.followup and intent.followup.type == "refine")
                          or lex.same_product(intent.query, base.query)))
    if wish.asked is not None:
        intent.stores = list(wish.asked)
    else:  # "cheaper" after a search on Amazon stays on Amazon; a new product is free again
        intent.stores = wish.carried or (list(base.stores) if same else [])
    if not intent.stores:
        return ""
    place = intent.location.country if intent.location and intent.location.country else country
    ids, missing = store_names.resolve(intent.stores, await _providers(), place, typed=True)
    if ids:
        intent.stores = [s for s in intent.stores if s not in missing]
        return " " + convo.store_text(convo.STORE_LEFT_OUT, intent.language, missing) if missing else ""
    what = intent_mod.pretty(intent.query)
    await writer.set_message(
        assistant_message_id, status="complete",
        content=convo.store_text(convo.STORE_UNAVAILABLE, intent.language, intent.stores, what),
        metadata={"type": "chat", **convo.store_empty_metadata(intent.language, intent.stores, intent.query),
                  "guidance": "store_unavailable", "stores": intent.stores, "draft": intent.model_dump(mode="json")})
    await _supersede_pending(convo.build_state(ctx, country), assistant_message_id)
    return None


async def _write_store_offer(stores: list[str], ctx: context_mod.ConversationContext, country: str | None,
                             language: str, assistant_message_id: str) -> None:
    """The current product again, now only at `stores` ([] = at all stores)."""
    intent = ctx.base_intent.model_copy(deep=True)
    intent.kind, intent.country = "research", country
    if language != "en":  # a short text like "ebay?" looks English: then the language of the request stays
        intent.language = "fr" if language == "ary" else language
    else:
        language = intent.language or "en"
    intent.followup = FollowUp(type="refine", change="stores")
    left_out = await _limit_to_stores(intent, _StoreWish(stores), ctx, country, assistant_message_id)
    if left_out is None:
        return
    what = intent_mod.pretty(intent.query)
    text = None if intent.stores else convo.store_text(convo.ALL_STORES_OFFER, language, [], what)
    content, metadata = writer.research_offer(intent, intent_mod.offer_title(intent.query), what, content=text,
                                              history=ctx.history)
    await writer.set_message(assistant_message_id, status="complete", content=content + left_out, metadata=metadata)
    await _supersede_pending(convo.build_state(ctx, country), assistant_message_id)


async def _write_store_turn(ask: store_names.Ask, ctx: context_mod.ConversationContext, country: str | None,
                            currency: str, language: str, assistant_message_id: str) -> bool:
    """A message that is only about the store ("only on Amazon", "search all stores"): never a product. False = it says
    nothing we can use (all stores, and no product yet)."""
    last = ctx.history[-1] if ctx.history and ctx.history[-1].get("role") == "assistant" else {}
    asking = isinstance(last.get("clarify"), dict) or last.get("guidance") == "need_product"
    if not asking and ctx.base_intent is not None and ctx.base_intent.query.strip():
        await _write_store_offer(ask.stores, ctx, country, language, assistant_message_id)
        return True
    if not ask.stores:
        return False
    if isinstance(last.get("clarify"), dict):  # our question about the product is still open: ask it again
        c = last["clarify"]
        quick = [o["label"] for o in c.get("options") or []] + [(c.get("skip") or {}).get("label")]
        await writer.set_message(
            assistant_message_id, status="complete",
            content=convo.store_text(convo.STORE_NOTED, language, ask.stores)
            + str(c.get("question") or last.get("content") or ""),
            metadata={"type": "chat", "guidance": "clarify", "clarify": c,
                      "quick_replies": [q for q in quick if q][:10]})
        return True
    meta = {"type": "chat", "guidance": "need_product",
            "quick_replies": list(convo.NEED_PRODUCT_QUICK.get(language) or convo.NEED_PRODUCT_QUICK["en"])}
    if isinstance(last.get("location"), dict):
        meta["location"] = last["location"]
    await writer.set_message(assistant_message_id, status="complete", metadata=meta,
                             content=convo.store_text(convo.STORE_NEED_PRODUCT, language, ask.stores))
    return True


# ------------------------------------------------------------------ photo search
async def _repeats_untrusted_search(user_id: str, texts: list[str]) -> bool:
    """Does a text repeat the words of a search of this user that came from a photo or a shop page? A phrase of 3+ words
    also counts inside a longer text ("Find black leather backpack")."""
    def norm(text: object) -> str:
        return " ".join(re.findall(r"\w+", str(text or "").casefold()))

    try:
        rows = await db.select("searches", columns="query", order="created_at.desc", limit=1000,
                               filters={"user_id": eq(user_id), "intent->>shop_text": eq(True)})
    except Exception as e:  # noqa: BLE001 - not known: then the rules answer
        log.warning("reading the photo searches failed: %s", type(e).__name__)
        return True
    mine = [norm(t) for t in texts]
    return any(q and any(q == t or (len(q.split()) >= 3 and f" {q} " in f" {t} ") for t in mine)
               for q in {norm(r.get("query")) for r in rows})


async def process_photo_turn(image: bytes, mime: str, *, conversation_id: str, user_id: str, note: str,
                             assistant_message_id: str) -> None:
    """A photo -> a research offer for the product it shows. Runs in the API process (app/core/photo_search.py), not in
    the queue. Built by rules: what was read from a photo never goes to a chat model."""
    try:
        phrase = await photo_search.describe(image, mime, note)
        del image
        if phrase and lex.extract_product(phrase).verdict in ("no", "empty"):  # "girls", "Morocco"
            phrase = None
        if not phrase:
            await writer.set_message(assistant_message_id, status="complete", content=photo_search.NO_PRODUCT,
                                     metadata={"type": "chat", "guidance": "no_product", "quick_replies": []})
            return
        await fx.ensure_fresh()
        profile = await repo.get_profile(user_id)
        currency, country = profile.get("currency") or "EUR", profile.get("country")
        ctx = await context_mod.load(conversation_id, current=note or None, history_limit=24, currency=currency)
        state = convo.build_state(ctx, country)
        sig = intent_mod.Signals(phrase)
        intent = Intent(kind="research", query=phrase, category=sig.category, brands=sig.brands, currency=currency,
                        country=country, language=lang_mod.detect(note), shop_text=True)
        # the note is the user's own text: a store, a place, a budget, a colour ...
        ask = store_names.read(note, await _providers(), bare=True)
        rest = ask.text
        place = lex.extract_location(rest) if rest else None
        if place:
            intent.location = Location.model_validate(place)
            rest = lex.strip_location(rest)
        change = followup.detect(rest, context_mod.ConversationContext(offer_intent=intent)) if rest else None
        if change and change.kind == "research":
            intent = change
            intent.followup = None
        intent_mod.set_mode(intent)
        left_out = await _limit_to_stores(intent, _StoreWish.of(ask, ctx, await _providers()), ctx, country,
                                          assistant_message_id)
        if left_out is None:
            return
        content, metadata = writer.research_offer(intent, intent_mod.offer_title(phrase), intent_mod.pretty(phrase),
                                                  history=ctx.history)
        await writer.set_message(assistant_message_id, status="complete", content=content + left_out, metadata=metadata)
        await _supersede_pending(state, assistant_message_id)
    except asyncio.CancelledError:  # the API is stopping
        await writer.set_message(assistant_message_id, status="error", content=photo_search.FAILED)
        raise
    except photo_search.DescribeError as e:
        log.warning("photo search: %s", e)
        await writer.set_message(assistant_message_id, status="error", content=photo_search.FAILED)
    except Exception as e:  # noqa: BLE001 - no traceback: it could show the call with the photo
        log.error("photo turn failed: %s", type(e).__name__)
        await writer.set_message(assistant_message_id, status="error", content=photo_search.FAILED)


async def _write_link_offer(name: str, words: str, ctx, country, currency: str, assistant_message_id: str) -> None:
    """`name` comes from a link (not trusted as an instruction: `shop_text`), `words` are the user's own."""
    sig = intent_mod.Signals(name)
    intent = Intent(kind="research", query=name, category=sig.category, brands=sig.brands, currency=currency,
                    country=country, language=lang_mod.detect(words or name), shop_text=True)
    intent_mod.set_mode(intent)
    ask = store_names.read(words, await _providers(), bare=True)
    left_out = await _limit_to_stores(intent, _StoreWish.of(ask, ctx, await _providers()), ctx, country,
                                      assistant_message_id)
    if left_out is None:
        return
    content, metadata = writer.research_offer(intent, intent_mod.offer_title(name), intent_mod.pretty(name),
                                              history=ctx.history)
    await writer.set_message(assistant_message_id, status="complete", content=content + left_out, metadata=metadata)
    await _supersede_pending(convo.build_state(ctx, country), assistant_message_id)


def resolved_location(turn: "dialogue.Turn | None") -> dict | None:
    return turn.location if turn is not None and turn.location else None


def _attach_location(intent: Intent, loc: dict | None, state: convo.ConversationState) -> None:
    """The place of this request: named in the message, collected in a clarification, or given earlier when the
    assistant had asked for the product ("In Morocco" ... "phone case")."""
    place = loc or (state.carry_location if intent.location is None else None)
    if place and not intent.location:
        try:
            intent.location = Location.model_validate(place)
        except ValueError:
            pass


async def _supersede_pending(state: convo.ConversationState, new_message_id: str) -> None:
    if state.pending_offer and state.pending_offer.get("message_id"):
        try:
            await offers.supersede(state.pending_offer["message_id"], new_message_id)
        except Exception:  # noqa: BLE001 - cosmetic: the old offer just stays pending
            log.exception("superseding the previous offer failed")


async def _typed_offer_reply(role: str, state: convo.ConversationState, user_id: str, assistant_message_id: str,
                             language: str, quick: list[str]) -> None:
    """The user typed "yes" / "yalla" / "search now" (or "no" / "not now") under a pending research offer: same effect
    as tapping the button (app/core/offers.py), and the offer can never be started twice."""
    lang = language if language in convo.LANGS else "en"
    try:
        msg = await offers.pending_offer_message(state.pending_offer["message_id"], user_id) \
            if state.pending_offer else None
        if msg is None:  # answered meanwhile (button, other device): never start it twice
            await writer.set_message(assistant_message_id, status="complete", content=convo.NOT_PENDING[lang][0],
                                     metadata={"type": "chat", "quick_replies": quick})
            return
        if role == "accept":
            await offers.accept(msg, user_id, queue_mod.enqueue, answer_message_id=assistant_message_id)
        else:
            await offers.decline(msg, user_id, reply_message_id=assistant_message_id)
    except offers.OfferError as e:
        text = (convo.LIMIT_TEXT[lang][0] if e.status == 429
                else "Sorry, I couldn't start that search. Please try again.")
        await writer.set_message(assistant_message_id, status="complete", content=text,
                                 metadata={"type": "chat", "quick_replies": []})


async def _write_location_turn(loc_data: dict, state: convo.ConversationState, ctx: context_mod.ConversationContext,
                               country: str | None, currency: str, language: str, assistant_message_id: str) -> None:
    """A message that is only a place ("In Morocco"): a constraint of the current product, never a product.
      * a clarifying question is waiting -> remember the place and ask it again;
      * a current product -> a refined research offer (same product + the place, `offer.refines == "location"`);
      * no product yet -> ask which product, keep the place for the next message."""
    lang = language if language in convo.LANGS else "en"
    loc = Location.model_validate(loc_data)
    pending_clarify = ctx.history[-1].get("clarify") if ctx.history and ctx.history[-1].get("role") == "assistant" \
        else None
    if isinstance(pending_clarify, dict) and pending_clarify.get("term"):
        c = {**pending_clarify, "collected": {**(pending_clarify.get("collected") or {}), "location": loc_data}}
        quick = [o["label"] for o in c.get("options") or []] + [(c.get("skip") or {}).get("label")]
        text = convo.CLARIFY_NOTE[lang][0].format(place=convo.place_name(loc_data, lang)) + str(
            c.get("question") or ctx.history[-1].get("content") or "")
        await writer.set_message(assistant_message_id, status="complete", content=text,
                                 metadata={"type": "chat", "guidance": "clarify", "clarify": c,
                                           "quick_replies": [q for q in quick if q][:10]})
        return
    base = ctx.base_intent
    if base is not None and base.query.strip():
        intent = base.model_copy(deep=True)
        intent.kind, intent.country, intent.language, intent.location = "research", country, language, loc
        intent.followup = FollowUp(type="refine", change="location")
        what = intent_mod.pretty(intent.query)
        content, metadata = writer.research_offer(
            intent, intent_mod.offer_title(intent.query), what,
            content=convo.location_offer_text(what, loc, lang, ctx.history))
        await writer.set_message(assistant_message_id, status="complete", content=content, metadata=metadata)
        await _supersede_pending(state, assistant_message_id)
        return
    text, quick = convo.need_product_reply(loc_data, lang, ctx.history)
    await writer.set_message(assistant_message_id, status="complete", content=text,
                             metadata={"type": "chat", "guidance": "need_product", "location": loc_data,
                                       "quick_replies": quick})


async def _maybe_onboard(profile: dict, currency: str) -> None:
    """The user's country has no store discovery yet: queue it (background, once, never blocks the chat)."""
    try:
        from app.core.regions import shopping_region

        await onboard.request_onboarding(shopping_region(profile.get("country"), currency), profile.get("id"))
    except Exception:  # noqa: BLE001
        log.exception("country onboarding request failed")


_REUSE_QUICK = ["Refresh results", "Cheaper options", "Compare top 2", "Which is best?"]


def _offer_parts(intent, request: str, language: str, history: list[dict]) -> tuple[str, str, str | None]:
    """(card title, in-sentence name, corrected_from) of a rule-based offer. The title is the clean product phrase
    ("GTX 1060 Ti", "Dacia Logan"), never the user's sentence."""
    title = intent_mod.offer_title(intent.query)
    what = intent_mod.pretty(intent.query)
    corrected = None
    try:
        ex = lex.extract_product(request, history, language)
        if ex.verdict in ("yes", "uncertain") and ex.phrase and lex.same_product(ex.phrase, intent.query):
            corrected = ex.corrected_from
            if ex.title:
                title = ex.title
                if ex.kind in ("vehicle", "model", "brand"):
                    what = ex.title
    except Exception:  # noqa: BLE001 - cosmetic only
        log.exception("offer title extraction failed")
    return title, what, corrected


def _followup_probe(ctx: context_mod.ConversationContext):
    """probe(text) for the dialogue manager: is `text` a question about the previous research (never an answer to a
    clarifying question)?"""
    def probe(text: str) -> bool:
        if not ctx.has_results:
            return False
        try:
            hit = followup.detect(text, ctx)
        except Exception:  # noqa: BLE001
            return False
        return hit is not None and hit.kind == "answer"
    return probe


def _resolved_intent(intent: Intent, turn: dialogue.Turn, request: str, currency: str, country: str | None,
                     language: str) -> Intent:
    """The research intent of a clarified request: the refined phrase + what the dialogue collected (budget,
    currency, must-haves)."""
    if intent.kind != "research" or not intent.query.strip():
        intent = Intent(kind="research", query=request, currency=currency, language=language)
    intent.kind, intent.country, intent.language = "research", country, language
    if turn.currency:
        intent.currency = turn.currency
    if turn.budget_max and not intent.budget_max:
        intent.budget_max = turn.budget_max
    if turn.budget_min and not intent.budget_min:
        intent.budget_min = turn.budget_min
    intent.must_have = list(dict.fromkeys([*intent.must_have, *turn.must_have]))
    return intent


def _corrected_note(title: str, typed: str) -> str:
    return f"I assumed you meant **{title}** (you wrote “{typed}”). "


def _ago(ts: str | None) -> str:
    when = repo._parse_ts(ts)
    if not when:
        return "earlier"
    minutes = int((datetime.now(UTC) - when).total_seconds() // 60)
    if minutes < 1:
        return "a moment ago"
    if minutes < 60:
        return "a few minutes ago" if minutes < 10 else f"{minutes} minutes ago"
    hours = minutes // 60
    return f"{hours} hour{'s' if hours > 1 else ''} ago"


async def _already_researched(conversation_id: str, intent) -> dict | None:
    """A completed search of this conversation (last 24 h, at least one result) for the same product with the same
    budget / brands / must-haves, or None."""
    since = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
    rows = await db.select("searches", columns="id,query,intent,status,created_at,completed_at",
                           filters={"conversation_id": eq(conversation_id), "status": eq("completed"),
                                    "created_at": gte(since)}, order="created_at.desc", limit=10)

    def norm(vals) -> set[str]:
        return {str(v).lower() for v in vals or []}

    for row in rows:
        old = row.get("intent") or {}
        if not lex.same_product(row.get("query") or old.get("query") or "", intent.query):
            continue
        if (old.get("budget_max") or None, old.get("budget_min") or None) != (
                intent.budget_max or None, intent.budget_min or None):
            continue
        if norm(old.get("must_have")) != norm(intent.must_have) or \
                norm(old.get("exclude_brands")) != norm(intent.exclude_brands) or \
                norm(old.get("stores")) != norm(intent.stores):
            continue
        if intent.brands and old.get("brands") and norm(old.get("brands")) != norm(intent.brands):
            continue
        found = await db.select("search_results", columns="id,product_id",
                                filters={"search_id": eq(row["id"])}, limit=10)
        if found:
            products = await db.select("products", columns="id,images",
                                       filters={"id": in_([r["product_id"] for r in found])})
            if len([p for p in products if clean_images(p.get("images"))]) == len({r["product_id"] for r in found}):
                return row  # the app shows all of these cards: one without a photo means a new search
    return None


async def _reuse_research(conversation_id: str | None, intent, assistant_message_id: str) -> bool:
    """Same product already researched in this conversation: reply with those results (message.search_id) instead of
    offering a new research. True when the message was written."""
    if not conversation_id:
        return False
    try:
        old = await _already_researched(conversation_id, intent)
        if not old:
            return False
        title = lex.extract_product(old.get("query") or intent.query).title or intent_mod.offer_title(intent.query)
        await writer.set_message(
            assistant_message_id, status="complete", search_id=old["id"],
            content=(f"You already looked at **{title}** {_ago(old.get('completed_at') or old.get('created_at'))}: "
                     "here are those results again. Want me to refresh them?"),
            metadata={"type": "search_answer", "reused": True, "quick_replies": list(_REUSE_QUICK),
                      **store_names.saved_limit(old.get("intent"))})
        return True
    except Exception:  # noqa: BLE001 - never block the chat on the dedupe
        log.exception("research reuse check failed")
        return False


async def _write_refresh_offer(ctx: context_mod.ConversationContext, country: str | None,
                               assistant_message_id: str) -> None:
    """"Refresh results": a new research offer for the last searched product that bypasses the dedupe."""
    intent = ctx.search_intent.model_copy(deep=True)
    intent.kind, intent.country = "research", country
    ex = lex.extract_product(intent.query)
    title = ex.title if ex.verdict == "yes" and ex.title else intent_mod.offer_title(intent.query)
    content = f"Sure, I'll look again for **{title}** with fresh prices. Shall I start the research?"
    content, metadata = writer.research_offer(intent, title, title, content=content)
    metadata["offer"]["force"] = True
    await writer.set_message(assistant_message_id, status="complete", content=content, metadata=metadata)


async def _write_guidance(an: lex.Analysis, ctx: context_mod.ConversationContext, profile: dict, language: str,
                          assistant_message_id: str) -> None:
    """Clarification for a non-product ("girls") / unclear word, or category suggestions for a discovery request."""
    if an.action == "discover":
        text, quick = lex.discovery_replies(language, None, ctx.history)
        reason = "discovery"
    else:
        text, quick = lex.clarify_reply(an.extraction, language, ctx.history)
        reason = "not_a_product" if an.extraction.verdict == "no" else "unclear"
    await writer.set_message(assistant_message_id, status="complete", content=text,
                             metadata={"type": "chat", "quick_replies": quick, "guidance": reason})


async def _write_smalltalk(reply: smalltalk.Reply, ctx: context_mod.ConversationContext, currency: str,
                           assistant_message_id: str) -> None:
    quick = _buttons(ctx, currency)
    await writer.set_message(assistant_message_id, status="complete", content=reply.text,
                             metadata={"type": "chat", "quick_replies": quick})


async def _write_schedule(d, profile: dict, assistant_message_id: str, content: str | None = None,
                          stores: list[str] | None = None) -> None:
    providers = await _providers() if stores else []
    if stores and not store_names.resolve(stores, providers)[0]:  # it could never find anything
        language = lang_mod.detect(d.prompt)
        draft = Intent(query=d.title, stores=stores, language=language, currency=profile.get("currency") or "EUR")
        await writer.set_message(
            assistant_message_id, status="complete",
            content=convo.store_text(convo.STORE_UNAVAILABLE, language, stores, d.title),
            metadata={"type": "chat", **convo.store_empty_metadata(language, stores, d.title),
                      "guidance": "store_unavailable", "stores": stores, "draft": draft.model_dump(mode="json")})
        return
    if stores and not store_names.read(d.prompt, providers).stores:
        d.prompt = f"{d.prompt} (only on {' and '.join(stores)})"  # run_schedule reads the store from the prompt
        content = None  # the model's text may say something else
    when = "every day" if d.frequency == "daily" else "every " + ", ".join(_WEEKDAYS[i] for i in d.days_of_week)
    await writer.set_message(
        assistant_message_id, status="complete",
        content=content or f"Want me to do this {when} at {d.time_of_day}?\n“{d.prompt}”",
        metadata={"type": "schedule_confirm", "state": "pending",
                  "schedule": d.model_dump() | {"timezone": profile.get("timezone") or "UTC"}},
    )


async def _write_agent_turn(turn: agent.AgentTurn, ctx: context_mod.ConversationContext, profile: dict,
                            message: str, assistant_message_id: str, conversation_id: str | None = None,
                            stores: "_StoreWish | None" = None) -> None:
    """Same message shapes as the rule-based path; the text is the agent's own reply."""
    currency = profile.get("currency") or "EUR"
    reply = writer.scrub_stores(turn.reply)
    intent = turn.intent
    stores = stores or _StoreWish()
    if not convo.named_a_place(message, ctx):  # the profile country drives the search, it is never said by itself
        reply = convo.without_place(reply, profile.get("country"))
        if turn.title:
            turn.title = convo.without_place(turn.title, profile.get("country"))
        if intent:
            intent.location = None
    if turn.kind == "schedule" and intent and intent.schedule:
        await _write_schedule(intent.schedule, profile, assistant_message_id, content=reply, stores=stores.asked)
        return
    if turn.clarify:  # the model asks a clarifying question (same message shape as the rule-based dialogue)
        await writer.set_message(assistant_message_id, status="complete", content=reply,
                                 metadata={"type": "chat", "guidance": "clarify", "clarify": turn.clarify,
                                           "quick_replies": turn.quick_replies})
        return
    if turn.kind == "research" and intent:
        intent.country = profile.get("country")
        state = convo.build_state(ctx, intent.country)
        msg_loc = lex.extract_location(message)
        # safety nets on the model's output (same rules as the rule-based path): a place is never the product, and
        # an empty product phrase never falls back to the user's sentence
        only_place = lex.is_location_only(intent.query) or (lex.is_location_only(message) and msg_loc) or None
        if only_place or lex.extract_product(intent.query).verdict == "empty":
            if only_place or msg_loc:
                await _write_location_turn(only_place or msg_loc, state, ctx, intent.country, currency,
                                           turn.language if turn.language in convo.LANGS else "en",
                                           assistant_message_id)
            else:
                await _write_guidance(lex.Analysis("discover", lex.Extraction(verdict="discovery")), ctx, profile,
                                      intent.language or "en", assistant_message_id)
            return
        _attach_location(intent, msg_loc, state)
        if not (intent.followup and intent.followup.type == "refine"):  # safety net: a bare vague word is asked
            vague = dialogue.vague_query(intent.query, ctx.history)
            if vague.action == "ask":
                await writer.set_message(assistant_message_id, status="complete", content=vague.content,
                                         metadata=vague.metadata)
                return
        ex = lex.extract_product(intent.query)  # safety net after the model: people / abstract words, wrappers
        if ex.verdict == "no":
            an = lex.Analysis("clarify", ex)
            await _write_guidance(an, ctx, profile, intent.language or "en", assistant_message_id)
            return
        if ex.verdict == "yes" and ex.phrase:
            intent.query = ex.phrase
        left_out = await _limit_to_stores(intent, stores, ctx, intent.country, assistant_message_id)
        if left_out is None:
            return
        wrong_limits = _fix_limits(intent, message)
        if not (intent.followup and intent.followup.type == "refine") and conversation_id and \
                await _reuse_research(conversation_id, intent, assistant_message_id):  # compares the stores too
            return
        if wrong_limits:
            reply = None  # the model's text can say it the wrong way round
        title = turn.title or (ex.title if ex.verdict == "yes" and ex.title else intent_mod.offer_title(intent.query))
        reply, metadata = writer.research_offer(intent, title, intent_mod.pretty(intent.query), content=reply)
        reply += left_out
        if turn.corrected_from:
            metadata["offer"]["corrected_from"] = turn.corrected_from
        await writer.set_message(assistant_message_id, status="complete", content=reply, metadata=metadata)
        if intent.followup and intent.followup.type == "refine":
            await _supersede_pending(state, assistant_message_id)
        return
    turn.quick_replies = suggest.keep(turn.quick_replies, ctx.base_intent)
    if turn.kind == "answer" and intent and ctx.results:
        if stores.differs(ctx.base_intent):
            await _write_store_offer(stores.asked, ctx, profile.get("country"), turn.language, assistant_message_id)
            return
        _, metadata = followup.answer(intent, ctx, currency)  # keeps e.g. the track action of the rule path
        if metadata.get("type") != "chat":  # the agent answered itself (the rules would have offered research)
            metadata = {"type": "chat", "quick_replies": _buttons(ctx, currency, turn.language)}
        if turn.quick_replies:
            metadata = {**metadata, "quick_replies": turn.quick_replies}
        metadata = _with_store_limit(metadata, ctx)
        await writer.set_message(assistant_message_id, status="complete", content=reply, metadata=metadata)
        return
    quick = turn.quick_replies or _buttons(ctx, currency, turn.language)
    await writer.set_message(assistant_message_id, status="complete", content=reply,
                             metadata={"type": "chat", "quick_replies": quick})


async def run_research_offer(ctx, *, search_id: str, assistant_message_id: str) -> None:
    """The user accepted a research offer: the search row and the answer message already exist."""
    await run_search(search_id, assistant_message_id)


async def run_search_job(ctx, *, search_id: str, assistant_message_id: str | None = None) -> None:
    await run_search(search_id, assistant_message_id)


# --------------------------------------------------------------------------- schedules
async def _conversation_for_schedule(schedule: dict) -> str:
    title = f"⏰ {schedule['title']}"[:120]
    conv = await db.select_one("conversations", columns="id",
                               filters={"user_id": eq(schedule["user_id"]), "title": eq(title)})
    if conv:
        return conv["id"]
    return (await db.insert("conversations", {"user_id": schedule["user_id"], "title": title}))[0]["id"]


async def run_schedule(ctx, *, schedule_id: str, manual: bool = False) -> None:
    schedule = await db.select_one("schedules", filters={"id": eq(schedule_id)})
    if not schedule:
        return
    run = (await db.insert("schedule_runs", {"schedule_id": schedule_id, "user_id": schedule["user_id"],
                                             "status": "running", "started_at": repo.now_iso()}))[0]
    try:
        profile = await repo.get_profile(schedule["user_id"])
        conv_id = await _conversation_for_schedule(schedule)
        # the saved text can hold a shop title or anything else: it never goes to Hermes, which has tools
        use_llm = not get_settings().llm_is_hermes
        prompt = schedule["prompt"]
        ask = store_names.Ask(prompt)
        if not schedule.get("product_id"):  # else the prompt holds a shop's title
            ask = store_names.read(prompt, await _providers())
        intent = await intent_mod.parse(ask.text or prompt, currency=profile.get("currency") or "EUR",
                                        country=profile.get("country"), use_llm=use_llm)
        intent.kind = "research"
        intent.stores = ask.stores
        if schedule.get("product_id") and not intent.query:
            p = await db.select_one("products", columns="title", filters={"id": eq(schedule["product_id"])})
            intent.query = p["title"] if p else schedule["title"]
        # made from a product: the search words are its shop title, so no store may be asked through Hermes. The same
        # for the words of a photo
        stored = intent.model_dump(mode="json") | ({"shop_text": True} if (
            schedule.get("product_id")
            or await _repeats_untrusted_search(schedule["user_id"], [prompt, intent.query])) else {})
        limit = store_names.limit(intent, await _providers(), profile)
        stored |= limit

        _, msg = await repo.insert_pair(  # assistant row strictly after the system row (created_at + 1 ms)
            {"conversation_id": conv_id, "user_id": schedule["user_id"], "role": "system",
             "content": f"Scheduled run: {schedule['prompt']}"},
            {"conversation_id": conv_id, "user_id": schedule["user_id"], "role": "assistant", "status": "pending",
             "content": "", **({"metadata": {"type": "search_answer", **limit}} if limit else {})},
        )
        search = (await db.insert("searches", {
            "user_id": schedule["user_id"], "conversation_id": conv_id, "query": intent.query,
            "normalized_query": intent_mod.cache_key(intent, profile.get("country")),
            "intent": stored, "source": "schedule",
        }))[0]
        await db.update("messages", {"search_id": search["id"]}, {"id": eq(msg["id"])})
        await db.update("schedule_runs", {"search_id": search["id"]}, {"id": eq(run["id"])})
        await run_search(search["id"], msg["id"])

        final = await db.select_one("messages", columns="content", filters={"id": eq(msg["id"])})
        summary = (final or {}).get("content", "")[:2000]
        top = await db.select("search_results", columns="product_id,rank,badge,reason",
                              filters={"search_id": eq(search["id"])}, order="rank.asc", limit=5)
        await db.update("schedule_runs", {"status": "completed", "summary": summary, "result": {"top": top},
                                          "finished_at": repo.now_iso()}, {"id": eq(run["id"])})
        await repo.bump_usage(schedule["user_id"], schedule_runs=1)
        await notify_and_push(
            schedule["user_id"], "schedule_result", schedule["title"],
            (top[0]["reason"] if top else "Your scheduled check finished.")[:200],
            data={"route": "/assistant", "conversation_id": conv_id, "schedule_id": schedule_id},
        )
    except Exception as e:
        log.exception("schedule %s failed", schedule_id)
        await db.update("schedule_runs", {"status": "failed", "summary": str(e)[:500],
                                          "finished_at": repo.now_iso()}, {"id": eq(run["id"])})
    finally:
        if not manual:
            fresh = await db.select_one("schedules", filters={"id": eq(schedule_id)})
            if fresh and fresh["is_active"]:
                await db.update("schedules", {"next_run_at": next_for_row(fresh).isoformat()},
                                {"id": eq(schedule_id)})


async def scheduler_tick(ctx) -> int:
    """Every minute: give new schedules a next_run_at, then claim and run due ones."""
    new = await db.select("schedules", filters={"is_active": eq(True), "next_run_at": is_("null"),
                                                "last_run_at": is_("null")}, limit=200)
    # runs that died mid-way (worker restart) never got a next_run_at back
    stuck_before = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    stuck = await db.select("schedules", filters={"is_active": eq(True), "next_run_at": is_("null"),
                                                  "last_run_at": lt(stuck_before)}, limit=200)
    for s in [*new, *stuck]:
        await db.update("schedules", {"next_run_at": next_for_row(s).isoformat()}, {"id": eq(s["id"])})

    due = await db.rpc("claim_due_schedules", {"p_limit": 20}) or []
    await asyncio.gather(*(run_schedule(ctx, schedule_id=s["id"]) for s in due), return_exceptions=True)
    return len(due)


# --------------------------------------------------------------------------- tracking
async def refresh_product(ctx, *, product_id: str, ttl_s: int = 3600) -> None:
    """Re-price every offer of a product (no agent_tasks rows: it isn't tied to a user search)."""
    provs = await repo.providers_by_id()
    offers = await db.select("offers", filters={"product_id": eq(product_id)})
    specs = []
    for o in offers:
        p = provs.get(o["provider_id"])
        if p:
            specs.append(TaskSpec(task_type="price", provider=p, url=o["url"], product_id=product_id,
                                  offer_id=o["id"], currency=o.get("currency") or "EUR",
                                  session_key=f"refresh:{product_id}:{p['id']}",
                                  context={"ttl_s": ttl_s, "last_price": o.get("price")}))

    async def one(spec: TaskSpec) -> None:
        data = await execute(spec)
        if data:
            await matching.apply_enrichment("price", data, product_id=product_id, offer_id=spec.offer_id,
                                            writer=spec.context.get("read_by", SERVER))

    await asyncio.gather(*(one(sp) for sp in specs), return_exceptions=True)


async def tracker_tick(ctx) -> int:
    """Every 15 min: refresh prices of tracked products and send alerts."""
    await fx.ensure_fresh()
    tracked = await db.select("tracked_products", filters={"is_active": eq(True)}, limit=1000)
    if not tracked:
        return 0
    product_ids = list({t["product_id"] for t in tracked})
    stale_before = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    stale = await db.select("offers", columns="product_id",
                            filters={"product_id": in_(product_ids), "last_checked_at": lt(stale_before)})
    sem = asyncio.Semaphore(10)

    async def refresh(pid: str) -> None:
        async with sem:
            await refresh_product(ctx, product_id=pid)

    await asyncio.gather(*(refresh(pid) for pid in {o["product_id"] for o in stale}), return_exceptions=True)

    products, offers = await repo.products_with_offers(product_ids)
    by_id = {p["id"]: p for p in products}
    sent = 0
    for t in tracked:
        p = by_id.get(t["product_id"])
        if not p:
            continue
        sent += await _evaluate_alert(t, p, offers.get(p["id"], []))
    return sent


async def _evaluate_alert(t: dict, product: dict, offers: list[dict]) -> int:
    """tracked_products.target_price / last_seen_price / lowest_seen_price are all in tracked_products.currency
    (the user's currency, EUR when unset): the best offer's landed price is converted into it first."""
    tcur = (t.get("currency") or "EUR").upper()
    best = ranking.best_offer(offers)
    in_stock_now = any(o.get("in_stock") is not False and o.get("price") is not None for o in offers)
    landed = None
    if best:  # landed price in the offer's own currency, then converted to the tracking currency
        landed = fx.convert(float(best["price"]) + float(best.get("shipping_cost") or 0), best.get("currency"), tcur)
    price = round(landed, 2) if landed is not None else None
    last = float(t["last_seen_price"]) if t.get("last_seen_price") is not None else None
    target = float(t["target_price"]) if t.get("target_price") is not None else None
    recently = (t.get("last_notified_at") and datetime.now(UTC) - datetime.fromisoformat(t["last_notified_at"])
                < timedelta(hours=12))

    kind = None
    if price is not None and target is not None and price <= target and (last is None or last > target):
        kind = "target_reached"
    elif price is not None and last is not None and t["notify_any_drop"] and price < last * 0.97 and not recently:
        kind = "price_drop"
    elif (t["notify_back_in_stock"] and in_stock_now and last is None and t.get("last_checked_at")
          and not recently):
        kind = "back_in_stock"

    update = {"last_checked_at": repo.now_iso()}
    if price is not None:
        update["last_seen_price"] = price
        low = t.get("lowest_seen_price")
        update["lowest_seen_price"] = min(price, float(low)) if low is not None else price
    elif last is not None and not in_stock_now:
        update["last_seen_price"] = None  # out of stock -> enables a back_in_stock alert later

    if kind and best:
        titles = {"target_reached": "🎯 Target price reached", "price_drop": "📉 Price drop",
                  "back_in_stock": "✅ Back in stock"}
        # white-label (no store names), in the user's currency
        body = f"{product['title'][:80]} is now {ranking.money(price, tcur)}"
        if kind == "price_drop" and last:
            body += f" (-{round(100 * (1 - price / last))}%)"
        await notify_and_push(t["user_id"], kind, titles[kind], body, product_id=product["id"],
                              data={"route": "/product", "id": product["id"]})
        update["last_notified_at"] = repo.now_iso()

    await db.update("tracked_products", update, {"id": eq(t["id"])})
    return 1 if kind else 0


# --------------------------------------------------------------------------- agent setup (Hermes + api-anything)
async def agent_setup_job(ctx, *, only: list[str] | None = None, reinstall: bool = False) -> dict:
    """Full setup: install api-anything via Hermes (once), then learn + test every store."""
    if reinstall or not await agent_setup.latest_install():
        await agent_setup.install()
    return await agent_setup.run_providers(only, emit=log.info)


async def learn_provider(ctx, *, provider_id: str) -> str:
    inst = await agent_setup.latest_install()
    provider = await db.select_one("providers", filters={"id": eq(provider_id)})
    if not inst or not provider:
        return "skipped"
    return await agent_setup.setup_provider(provider, inst, emit=log.info)


async def repair_tick(ctx) -> int:
    """Weekly: re-learn stores whose operations broke (site changed). Blocked stores wait for a proxy."""
    if not await agent_setup.latest_install():
        return 0
    broken = await db.select("provider_operations", columns="provider_id", filters={"status": eq("broken")})
    ids = sorted({b["provider_id"] for b in broken})
    done = 0
    with hermes_budget.run("repair"):  # same global token budget as country onboarding
        for pid in ids:
            try:
                await hermes_budget.check("learn")
            except hermes_budget.BudgetExhausted as e:
                log.warning("repair stopped: %s", e)
                break
            await learn_provider(ctx, provider_id=pid)
            done += 1
    return done


async def onboard_country(ctx, *, country: str, ignore_budget: bool = False) -> dict:
    """First search from a country: discover + probe + set up its local and global stores (low priority)."""
    return await onboard.onboard_country(country, ignore_budget=ignore_budget)


async def setup_local_store(ctx, *, provider_id: str, country: str) -> str:
    """One-time Hermes / api-anything setup of a local store (asked by the first search that uses it)."""
    return await onboard.setup_local_store(provider_id, country)


async def markets_tick(ctx) -> dict:
    """Every 15 min: re-check markets whose next_check_at passed and resume unfinished country onboardings.
    Broken operations are only re-learned by the weekly repair_tick."""
    return await onboard.markets_tick()


# --------------------------------------------------------------------------- push
async def deals_tick(ctx) -> int:
    """Every hour: the daily deal for the phones whose noon it is."""
    await fx.ensure_fresh()
    return await deals.send_daily_deals()


async def check_receipts(ctx, *, tickets: dict[str, str]) -> None:
    await notifier.check_receipts(tickets)


JOBS = {
    "deals_tick": deals_tick,
    "check_receipts": check_receipts,
    "process_chat_turn": process_chat_turn,
    "run_search_job": run_search_job,
    "run_research_offer": run_research_offer,
    "run_schedule": run_schedule,
    "scheduler_tick": scheduler_tick,
    "refresh_product": refresh_product,
    "tracker_tick": tracker_tick,
    "agent_setup": agent_setup_job,
    "learn_provider": learn_provider,
    "repair_tick": repair_tick,
    "onboard_country": onboard_country,
    "setup_local_store": setup_local_store,
    "markets_tick": markets_tick,
}
