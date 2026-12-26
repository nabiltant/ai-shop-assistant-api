"""Accepting / declining a research offer: shared by the "Search now" button (POST /v1/messages/{id}/research) and
by a typed "yes" / "yalla" / "no" in the chat (app/workers/jobs.process_chat_turn), so both start a research exactly
the same way and an offer can never be started twice."""

from collections.abc import Awaitable, Callable

from app.config import get_settings
from app.core import intent as intent_mod
from app.core import store_names, suggest, writer
from app.core.schemas import Intent
from app.db import repo
from app.db.postgrest import db, eq


class OfferError(Exception):
    """`status` is the HTTP status the endpoint answers with."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


def offer_intent(offer: dict, currency: str) -> Intent:
    data = dict(offer.get("intent") or {k: offer.get(k) for k in ("query", "budget_max", "budget_min", "currency",
                                                                  "category", "must_have", "brands")
                                        if offer.get(k) is not None})
    data.setdefault("currency", currency)
    intent = Intent.model_validate({**data, "kind": "research"})
    if not intent.query.strip():
        raise OfferError(422, "offer has no query")
    return intent


def _offered(meta: dict, currency: str) -> Intent | None:
    try:
        return offer_intent(meta.get("offer") or {}, currency)
    except (OfferError, ValueError):
        return None


async def pending_offer_message(message_id: str, user_id: str) -> dict | None:
    """The assistant message `message_id` of this user while it is still an unanswered research offer, else None."""
    msg = await db.select_one("messages", filters={"id": eq(message_id), "user_id": eq(user_id),
                                                   "role": eq("assistant")})
    meta = (msg or {}).get("metadata") or {}
    if not msg or meta.get("type") != "research_offer" or meta.get("state", "pending") != "pending":
        return None
    return msg


async def decline(msg: dict, user_id: str, *, reply_message_id: str | None = None) -> str:
    """Marks the offer declined and writes the short reply (into `reply_message_id` when given, else a new message)."""
    meta = msg.get("metadata") or {}
    await writer.set_message(msg["id"], metadata={**meta, "state": "declined"})
    profile = await repo.get_profile(user_id)
    currency = profile.get("currency") or "EUR"
    metadata = {"type": "chat", "quick_replies": suggest.for_product(_offered(meta, currency), currency)}
    if reply_message_id:
        await writer.set_message(reply_message_id, status="complete", content=writer.DECLINE_TEXT, metadata=metadata)
        return reply_message_id
    reply = (await db.insert("messages", {
        "conversation_id": msg["conversation_id"], "user_id": user_id, "role": "assistant", "status": "complete",
        "content": writer.DECLINE_TEXT, "metadata": metadata}))[0]
    return reply["id"]


async def accept(msg: dict, user_id: str, enqueue: Callable[..., Awaitable[None]], *,
                 answer_message_id: str | None = None) -> tuple[str, str]:
    """Starts the research of the offer: (assistant message id of the streaming answer, search id).

    The search row + the "Researching…" answer message are created, the offer is marked accepted and the job is
    queued. `answer_message_id`: reuse the placeholder of the current chat turn as the answer message."""
    meta = msg.get("metadata") or {}
    conversation_id = msg["conversation_id"]
    profile = await repo.get_profile(user_id)
    if profile.get("plan", "free") == "free":
        if (await repo.usage_today(user_id))["searches"] >= get_settings().free_searches_per_day:
            raise OfferError(429, "daily search limit reached")

    intent = offer_intent(meta.get("offer") or {}, profile.get("currency") or "EUR")
    intent.country = profile.get("country")
    limit = store_names.limit(intent, await repo.providers(), profile) if intent.stores else {}
    search = (await db.insert("searches", {
        "user_id": user_id, "conversation_id": conversation_id, "query": intent.query,
        "normalized_query": intent_mod.cache_key(intent, profile.get("country")),
        "intent": intent.model_dump(mode="json") | limit, "source": "chat",
    }))[0]
    await writer.set_message(msg["id"], metadata={**meta, "state": "accepted", "search_id": search["id"]})
    if answer_message_id:
        await writer.set_message(answer_message_id, status="streaming", content="Researching…",
                                 search_id=search["id"], metadata={"type": "search_answer", **limit})
        answer_id = answer_message_id
    else:
        answer_id = (await db.insert("messages", {
            "conversation_id": conversation_id, "user_id": user_id, "role": "assistant", "status": "streaming",
            "content": "Researching…", "search_id": search["id"], "metadata": {"type": "search_answer", **limit},
        }))[0]["id"]
    await enqueue("run_research_offer", search_id=search["id"], assistant_message_id=answer_id)
    return answer_id, search["id"]


async def supersede(message_id: str, replaced_by: str | None = None) -> None:
    """A newer offer replaces this unanswered one ("black" after "phone case"): it can no longer be accepted."""
    msg = await db.select_one("messages", columns="id,metadata", filters={"id": eq(message_id)})
    meta = (msg or {}).get("metadata") or {}
    if msg and meta.get("type") == "research_offer" and meta.get("state", "pending") == "pending":
        new = {**meta, "state": "superseded"}
        if replaced_by:
            new["superseded_by"] = replaced_by
        await writer.set_message(message_id, metadata=new)
