"""Expo push: send messages, then check the delivery receipts and forget dead tokens."""

import asyncio
import logging

from app.config import get_settings
from app.core.http import client
from app.db import repo
from app.db.postgrest import db, eq, in_
from app.workers import queue

log = logging.getLogger(__name__)
EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"
EXPO_RECEIPTS_URL = "https://exp.host/--/api/v2/push/getReceipts"
RECEIPT_DELAY_S = 900  # Expo: receipts are ready about 15 minutes after sending


async def _post(url: str, body) -> dict:
    """One Expo call. "Too many requests" and server errors are tried again; {} = nothing usable came back."""
    s = get_settings()
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if s.expo_access_token:
        headers["Authorization"] = f"Bearer {s.expo_access_token}"
    for attempt in range(3):
        try:
            r = await client("expo").post(url, json=body, headers=headers, timeout=15)
            if r.status_code != 429 and r.status_code < 500:
                if r.status_code != 200:
                    log.warning("expo push refused: %s %s", r.status_code, r.text[:300])
                    return {}
                return r.json()
        except Exception as e:  # noqa: BLE001
            log.warning("expo push failed: %s", e)
        await asyncio.sleep(2**attempt)
    return {}


def _dead(result: dict) -> bool:
    return result.get("status") == "error" and (result.get("details") or {}).get("error") == "DeviceNotRegistered"


async def _forget(tokens: list[str]) -> None:
    if tokens:
        await db.delete("push_tokens", {"token": in_(tokens)})


async def send(messages: list[dict]) -> None:
    """Expo messages (`to`, `title`, `body`, `data`), 100 per request."""
    dead: list[str] = []
    sent: dict[str, str] = {}  # ticket id -> token
    for i in range(0, len(messages), 100):
        batch = [{"sound": "default", "channelId": "default", **m} for m in messages[i : i + 100]]
        tickets = (await _post(EXPO_PUSH_URL, batch)).get("data") or []
        for msg, ticket in zip(batch, tickets, strict=False):
            if _dead(ticket):
                dead.append(msg["to"])
            elif ticket.get("status") == "ok" and ticket.get("id"):
                sent[ticket["id"]] = msg["to"]
            elif ticket.get("status") == "error":  # e.g. missing FCM / APNs credentials
                log.warning("expo push error: %s", ticket.get("message"))
    await _forget(dead)
    if sent:
        await queue.enqueue("check_receipts", tickets=sent, _defer_by=RECEIPT_DELAY_S)


async def check_receipts(tickets: dict[str, str]) -> None:
    ids, dead = list(tickets), []
    for i in range(0, len(ids), 1000):
        receipts = (await _post(EXPO_RECEIPTS_URL, {"ids": ids[i : i + 1000]})).get("data") or {}
        for ticket_id, receipt in receipts.items():
            if _dead(receipt):
                dead.append(tickets[ticket_id])
            elif receipt.get("status") == "error":
                log.warning("expo receipt error: %s", receipt.get("message"))
    await _forget(dead)


async def push_notification(notification: dict) -> None:
    tokens = await db.select("push_tokens", columns="token", filters={"user_id": eq(notification["user_id"])})
    if not tokens:
        return
    data = {**(notification.get("data") or {}), "notification_id": notification["id"]}
    await send([{"to": t["token"], "title": notification["title"], "body": notification.get("body") or "",
                 "data": data} for t in tokens])
    await db.update("notifications", {"pushed_at": repo.now_iso()}, {"id": eq(notification["id"])})


async def notify_and_push(user_id: str, type_: str, title: str, body: str, **kw) -> None:
    n = await repo.notify(user_id, type_, title, body, **kw)
    try:
        await push_notification(n)
    except Exception:  # noqa: BLE001 - the in-app notification is saved: a push problem must not fail the job
        log.exception("push failed")
