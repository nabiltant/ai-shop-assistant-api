from fastapi import APIRouter, Depends, HTTPException, status

from app.config import get_settings
from app.core import photo_search
from app.core.schemas import ChatRequest, ChatResponse
from app.db import repo
from app.db.postgrest import db, eq
from app.deps import CurrentUser, current_user
from app.workers.queue import enqueue

router = APIRouter(prefix="/v1", tags=["chat"])


@router.post("/chat", response_model=ChatResponse, status_code=status.HTTP_202_ACCEPTED)
async def chat(body: ChatRequest, user: CurrentUser = Depends(current_user)) -> ChatResponse:
    """Accepts a user message and returns ids immediately (~100 ms).

    The assistant reply, search progress and product cards then arrive through Supabase Realtime on
    `messages` (conversation_id), `searches`, `agent_tasks` and `search_results` (search_id).
    Chatting is never limited: the free daily search limit applies when a research offer is accepted.
    With `image` the assistant offers a research for the product in the photo (app/core/photo_search.py).
    """
    note = body.message if body.message.strip() else ""
    photo = None
    try:
        if body.image:
            if not get_settings().image_search_enabled:
                raise photo_search.PhotoError(503, photo_search.TURNED_OFF)
            photo, mime = photo_search.decode(body.image.data, body.image.mime), body.image.mime
        elif not note:
            raise photo_search.PhotoError(422, photo_search.EMPTY)
    except photo_search.PhotoError as e:
        raise HTTPException(e.status, e.detail) from None
    if body.conversation_id:
        conv = await db.select_one("conversations", columns="id",
                                   filters={"id": eq(body.conversation_id), "user_id": eq(user.id)})
        if not conv:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "conversation not found")
        conversation_id = conv["id"]
    if photo:  # counted only when everything else is fine
        try:
            photo_search.take_slot(user.id)
        except photo_search.PhotoError as e:
            raise HTTPException(e.status, e.detail) from None
    started = False
    try:
        if not body.conversation_id:
            title = note.strip().splitlines()[0][:60] if note else "Photo search"
            conversation_id = (await db.insert("conversations", {"user_id": user.id, "title": title}))[0]["id"]

        # two inserts: the assistant row gets created_at = user created_at + 1 ms, so it always sorts below it
        user_msg, assistant_msg = await repo.insert_pair(
            {"conversation_id": conversation_id, "user_id": user.id, "role": "user", "content": note,
             "status": "complete", **({"metadata": {"image": True}} if photo else {})},
            {"conversation_id": conversation_id, "user_id": user.id, "role": "assistant", "content": "",
             "status": "pending"},
        )
        if photo:  # in this process, never through the queue: Redis writes jobs to disk and arq logs them
            photo_search.start(photo, mime, conversation_id=conversation_id, user_id=user.id, note=note,
                               assistant_message_id=assistant_msg["id"])
            started = True  # it gives the place back itself
        else:
            await enqueue("process_chat_turn", conversation_id=conversation_id, user_id=user.id, message=note,
                          assistant_message_id=assistant_msg["id"])
    finally:
        if photo and not started:
            photo_search.release(user.id)
    return ChatResponse(conversation_id=conversation_id, user_message_id=user_msg["id"],
                        assistant_message_id=assistant_msg["id"])
