"""Answers to the assistant's proposals in the chat: research offers and schedule confirmations."""

from datetime import time

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import ValidationError

from app.api.schedules import insert_schedule
from app.config import get_settings
from app.core import intent as intent_mod
from app.core import writer
from app.core.schemas import (
    Decision,
    Intent,
    ResearchDecisionResponse,
    ScheduleCreate,
    ScheduleDecisionResponse,
)
from app.db import repo
from app.db.postgrest import db, eq
from app.deps import CurrentUser, current_user
from app.workers.queue import enqueue

router = APIRouter(prefix="/v1", tags=["chat"])


async def _pending(message_id: str, user_id: str, kind: str) -> dict:
    """The assistant message `message_id` of this user carrying a `kind` proposal: 404 if not, 409 if answered."""
    msg = await db.select_one("messages", filters={"id": eq(message_id), "user_id": eq(user_id),
                                                   "role": eq("assistant")})
    meta = (msg or {}).get("metadata") or {}
    if not msg or meta.get("type") != kind:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no {kind.replace('_', ' ')} with that id")
    if meta.get("state", "pending") != "pending":
        raise HTTPException(status.HTTP_409_CONFLICT, f"already {meta.get('state')}")
    return msg


def _offer_intent(offer: dict, currency: str) -> Intent:
    data = offer.get("intent") or {k: offer.get(k) for k in ("query", "budget_max", "currency", "category",
                                                             "must_have", "brands") if offer.get(k) is not None}
    data.setdefault("currency", currency)
    intent = Intent.model_validate({**data, "kind": "research"})
    if not intent.query.strip():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "offer has no query")
    return intent


@router.post("/messages/{message_id}/research", response_model=ResearchDecisionResponse,
             status_code=status.HTTP_202_ACCEPTED)
async def research_decision(message_id: str, body: Decision,
                            user: CurrentUser = Depends(current_user)) -> ResearchDecisionResponse:
    """Accept or decline a research offer (`metadata.type == "research_offer"`).

    accept=true: starts the research. A new assistant message (status `streaming`, `metadata.type ==
    "search_answer"`, `search_id` set) is inserted and streams the answer; the search runs like before
    (searches / agent_tasks / search_results via Realtime). accept=false: a short reply is inserted instead.
    """
    msg = await _pending(message_id, user.id, "research_offer")
    meta = msg.get("metadata") or {}
    conversation_id = msg["conversation_id"]

    if not body.accept:
        await writer.set_message(message_id, metadata={**meta, "state": "declined"})
        profile = await repo.get_profile(user.id)
        reply = (await db.insert("messages", {
            "conversation_id": conversation_id, "user_id": user.id, "role": "assistant", "status": "complete",
            "content": writer.DECLINE_TEXT, "metadata": writer.chat_metadata(profile.get("currency") or "EUR"),
        }))[0]
        return ResearchDecisionResponse(conversation_id=conversation_id, assistant_message_id=reply["id"],
                                        search_id=None)

    profile = await repo.get_profile(user.id)
    if profile.get("plan", "free") == "free":
        if (await repo.usage_today(user.id))["searches"] >= get_settings().free_searches_per_day:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "daily search limit reached")

    intent = _offer_intent(meta.get("offer") or {}, profile.get("currency") or "EUR")
    intent.country = profile.get("country")
    search = (await db.insert("searches", {
        "user_id": user.id, "conversation_id": conversation_id, "query": intent.query,
        "normalized_query": intent_mod.cache_key(intent, profile.get("country")),
        "intent": intent.model_dump(mode="json"), "source": "chat",
    }))[0]
    await writer.set_message(message_id, metadata={**meta, "state": "accepted", "search_id": search["id"]})
    answer = (await db.insert("messages", {
        "conversation_id": conversation_id, "user_id": user.id, "role": "assistant", "status": "streaming",
        "content": "Researching…", "search_id": search["id"], "metadata": {"type": "search_answer"},
    }))[0]
    await enqueue("run_research_offer", search_id=search["id"], assistant_message_id=answer["id"])
    return ResearchDecisionResponse(conversation_id=conversation_id, assistant_message_id=answer["id"],
                                    search_id=search["id"])


@router.post("/messages/{message_id}/schedule", response_model=ScheduleDecisionResponse)
async def schedule_decision(message_id: str, body: Decision,
                            user: CurrentUser = Depends(current_user)) -> ScheduleDecisionResponse:
    """Accept (creates the schedule from the proposed draft) or decline a `schedule_confirm` message."""
    msg = await _pending(message_id, user.id, "schedule_confirm")
    meta = msg.get("metadata") or {}

    if not body.accept:
        await writer.set_message(message_id, metadata={**meta, "state": "declined"})
        return ScheduleDecisionResponse(schedule_id=None)

    draft = dict(meta.get("schedule") or {})
    try:
        hh, _, mm = str(draft.get("time_of_day") or "09:00").partition(":")
        create = ScheduleCreate(
            title=(draft.get("title") or draft.get("prompt") or "Shopping check")[:120],
            prompt=draft.get("prompt") or draft.get("title") or "",
            frequency=draft.get("frequency") or "daily",
            time_of_day=time(int(hh) % 24, int(mm or 0) % 60),
            days_of_week=draft.get("days_of_week") or [],
            cron_expression=draft.get("cron_expression"),
            timezone=draft.get("timezone") or "UTC",
        )
    except (ValidationError, ValueError) as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"invalid schedule: {e}") from e
    row = await insert_schedule(user.id, create)
    await writer.set_message(message_id, metadata={**meta, "state": "accepted", "schedule_id": row["id"]})
    return ScheduleDecisionResponse(schedule_id=row["id"])
