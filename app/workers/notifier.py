"""Expo push sender: notifications rows -> https://exp.host push API."""

import logging

from app.config import get_settings
from app.core.http import client
from app.db import repo
from app.db.postgrest import db, eq, in_

log = logging.getLogger(__name__)
EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"


async def push_notification(notification: dict) -> None:
    tokens = await db.select("push_tokens", columns="id,token", filters={"user_id": eq(notification["user_id"])})
    if not tokens:
        return
    s = get_settings()
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if s.expo_access_token:
        headers["Authorization"] = f"Bearer {s.expo_access_token}"
    messages = [{
        "to": t["token"], "title": notification["title"], "body": notification.get("body") or "",
        "sound": "default", "data": {**(notification.get("data") or {}), "notification_id": notification["id"]},
    } for t in tokens]

    dead: list[str] = []
    for i in range(0, len(messages), 100):
        batch = messages[i : i + 100]
        try:
            r = await client("expo").post(EXPO_PUSH_URL, json=batch, headers=headers, timeout=15)
            tickets = r.json().get("data", [])
        except Exception as e:  # noqa: BLE001
            log.warning("expo push failed: %s", e)
            continue
        for msg, ticket in zip(batch, tickets, strict=False):
            if ticket.get("status") == "error" and (ticket.get("details") or {}).get("error") == "DeviceNotRegistered":
                dead.append(msg["to"])
    if dead:
        await db.delete("push_tokens", {"token": in_(dead)})
    await db.update("notifications", {"pushed_at": repo.now_iso()}, {"id": eq(notification["id"])})


async def notify_and_push(user_id: str, type_: str, title: str, body: str, **kw) -> None:
    n = await repo.notify(user_id, type_, title, body, **kw)
    await push_notification(n)
