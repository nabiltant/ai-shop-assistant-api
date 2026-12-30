"""Messages to the developer: the Contact screen and "Report this answer" on an assistant message."""

import logging
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, field_validator, model_validator

from app.api.push import optional_user
from app.core.rate_limit import DAY, daily_limit, guest_support_day, limit_support
from app.db.postgrest import DBError, db, eq, gte, is_
from app.deps import CurrentUser

router = APIRouter(prefix="/v1/support", tags=["support"], dependencies=[Depends(limit_support)])
log = logging.getLogger(__name__)

REPORTED_MAX = 8000  # characters of the reported answer that are kept
# saved messages in any 24 hours, counted in the table (a guest address has its own limit: SUPPORT_GUEST_PER_DAY)
USER_PER_DAY = 20
GUESTS_PER_DAY = 200  # all guests together


class SupportMessage(BaseModel):
    kind: Literal["contact", "report"]
    reason: Literal["offensive", "wrong", "harmful", "other"] | None = None
    message: Annotated[str, Field(max_length=2000)] = ""
    email: Annotated[str, Field(max_length=254, pattern=r"^[^@\s\x00]+@[^@\s\x00]+\.[^@\s\x00]+$")] | None = None
    message_id: UUID | None = None

    @field_validator("message", mode="before")
    @classmethod
    def trim(cls, v: object) -> object:
        return v.replace("\x00", "").strip() if isinstance(v, str) else v  # Postgres text refuses NUL

    @field_validator("email", mode="before")
    @classmethod
    def trim_email(cls, v: object) -> object:
        return cls.trim(v) or None  # an empty field is no address

    @model_validator(mode="after")
    def complete(self) -> "SupportMessage":
        if self.kind == "contact" and not self.message:
            raise ValueError("a contact message needs a text")
        if self.kind == "report" and not (self.reason and self.message_id):
            raise ValueError("a report needs a reason and a message_id")
        return self


async def _check_day(owner: str, limit: int) -> None:
    """429 when the owner (a filter on user_id) has `limit` saved messages in the last 24 hours."""
    now = datetime.now(UTC)
    rows = await db.select("support_messages", columns="created_at", order="created_at.desc", limit=limit, filters={
        "user_id": owner, "created_at": gte((now - timedelta(seconds=DAY)).isoformat())})
    if len(rows) >= limit:
        oldest = datetime.fromisoformat(rows[-1]["created_at"])
        raise daily_limit(DAY - (now - oldest).total_seconds())


@router.post("", status_code=status.HTTP_204_NO_CONTENT)
async def send(body: SupportMessage, request: Request, user: CurrentUser | None = Depends(optional_user)) -> None:
    """Saves the message; the developer reads it in Supabase Studio (table support_messages). An answer that this user
    already reported is not saved again."""
    row = {"kind": body.kind, "user_id": user.id if user else None,
           "email": body.email or (user.email if user else None), "body": body.message}
    if body.kind == "report":
        if user is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "sign in to report an answer",
                                headers={"WWW-Authenticate": "Bearer"})
        msg = await db.select_one("messages", columns="id,content", filters={
            "id": eq(body.message_id), "user_id": eq(user.id), "role": eq("assistant")})
        if not msg:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no answer with that id")
        if await db.select_one("support_messages", columns="id", filters={
                "kind": eq("report"), "user_id": eq(user.id), "message_id": eq(msg["id"])}):
            return
        # a copy: the report must survive when the user deletes the chat
        row |= {"reason": body.reason, "message_id": msg["id"],
                "reported_content": (msg.get("content") or "")[:REPORTED_MAX]}
    elif user is None and not body.email:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "an email address is needed so we can reply")
    if user is None:
        with guest_support_day(request):
            await _check_day(is_("null"), GUESTS_PER_DAY)
            await db.insert("support_messages", row, returning=False)
    else:
        await _check_day(eq(user.id), USER_PER_DAY)
        try:
            await db.insert("support_messages", row, returning=False)
        except DBError as e:
            if body.kind == "report" and e.status == 409 and "support_messages_one_report" in e.body:
                return  # the same report, sent twice at the same moment
            raise
    log.info("support message saved: kind=%s", body.kind)
