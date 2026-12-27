"""Phones that receive push notifications. Signing in is optional: a guest phone has no user."""

from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, status
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field, field_validator

from app.core.rate_limit import limit_public
from app.db import repo
from app.db.postgrest import db
from app.deps import CurrentUser, _bearer, current_user

router = APIRouter(prefix="/v1/push", tags=["push"], dependencies=[Depends(limit_public)])


async def optional_user(creds: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> CurrentUser | None:
    return await current_user(creds) if creds else None  # a bad token is still an error


class Device(BaseModel):
    token: Annotated[str, Field(pattern=r"^Expo(nent)?PushToken\[[^\[\]\s]{1,200}\]$")]
    platform: Literal["ios", "android"]
    country: Annotated[str, Field(pattern=r"^[A-Za-z]{2}$")] | None = None
    timezone: Annotated[str, Field(max_length=64)] = "UTC"
    deals: bool = False

    @field_validator("timezone")
    @classmethod
    def known_timezone(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except Exception:  # noqa: BLE001
            return "UTC"
        return v


@router.post("/register", status_code=status.HTTP_204_NO_CONTENT)
async def register(device: Device, user: CurrentUser | None = Depends(optional_user)) -> None:
    """Saves this phone for the current account, or for nobody (guest, signed out)."""
    await db.insert("push_tokens", {
        "token": device.token, "platform": device.platform, "user_id": user.id if user else None,
        "country": device.country.upper() if device.country else None, "timezone": device.timezone,
        "deals": device.deals, "last_seen_at": repo.now_iso(),
    }, upsert=True, on_conflict="token", returning=False)
