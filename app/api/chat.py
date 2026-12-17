from fastapi import APIRouter, Depends, HTTPException, status

from app.config import get_settings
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
    """
    s = get_settings()
    profile = await repo.get_profile(user.id)
    if profile.get("plan", "free") == "free":
        if (await repo.usage_today(user.id))["searches"] >= s.free_searches_per_day:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "daily search limit reached")

    if body.conversation_id:
        conv = await db.select_one("conversations", columns="id",
                                   filters={"id": eq(body.conversation_id), "user_id": eq(user.id)})
        if not conv:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "conversation not found")
        conversation_id = conv["id"]
    else:
        title = body.message.strip().splitlines()[0][:60]
        conversation_id = (await db.insert("conversations", {"user_id": user.id, "title": title}))[0]["id"]

    user_msg, assistant_msg = await db.insert("messages", [
        {"conversation_id": conversation_id, "user_id": user.id, "role": "user", "content": body.message,
         "status": "complete"},
        {"conversation_id": conversation_id, "user_id": user.id, "role": "assistant", "content": "",
         "status": "pending"},
    ])
    await enqueue("process_chat_turn", conversation_id=conversation_id, user_id=user.id, message=body.message,
                  assistant_message_id=assistant_msg["id"])
    return ChatResponse(conversation_id=conversation_id, user_message_id=user_msg["id"],
                        assistant_message_id=assistant_msg["id"])
