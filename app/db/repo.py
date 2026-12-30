"""Small data-access helpers shared by API routes and workers."""

import logging
import time
import uuid
from datetime import UTC, date, datetime, timedelta

from app.config import get_settings
from app.core.http import client
from app.db.postgrest import DBError, db, eq, in_

log = logging.getLogger(__name__)
_providers_cache: tuple[float, list[dict]] | None = None


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _parse_ts(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def created_after(ts: str | None, ms: int = 1) -> str:
    """ISO timestamp (microseconds) strictly after `ts` (a row's created_at): the assistant row of a turn must sort
    after the user / system row it answers, even when both would get the same now() in Postgres."""
    base = _parse_ts(ts) or datetime.now(UTC)
    return (base + timedelta(milliseconds=ms)).isoformat(timespec="microseconds")


async def insert_pair(first: dict, second: dict) -> tuple[dict, dict]:
    """Insert two messages of one turn (user/system row, then the assistant row) with a strictly later
    created_at for the second one, so a sort by created_at never puts the reply above the message."""
    a = (await db.insert("messages", [first]))[0]
    b = (await db.insert("messages", [{**second, "created_at": created_after(a.get("created_at"))}]))[0]
    return a, b


async def get_profile(user_id: str) -> dict:
    p = await db.select_one("profiles", filters={"id": eq(user_id)})
    return p or {"id": user_id, "currency": "EUR", "country": None, "timezone": "UTC", "plan": "free"}


async def account_created(user_id: str) -> datetime | None:
    """When the login account was made, from Supabase Auth itself: users may write their own `profiles` row, so its
    created_at proves nothing. None = unknown. Never raises."""
    s = get_settings()
    try:
        r = await client("gotrue").get(
            f"{s.supabase_url.rstrip('/')}/auth/v1/admin/users/{uuid.UUID(user_id)}", timeout=10,
            headers={"apikey": s.supabase_service_role_key, "Authorization": f"Bearer {s.supabase_service_role_key}"})
        return _parse_ts(r.json().get("created_at")) if r.status_code == 200 else None
    except Exception as e:  # noqa: BLE001
        log.info("account age unknown: %s", type(e).__name__)
        return None


async def delete_account(user_id: str) -> bool:
    """Removes the login account in Supabase Auth. True = it is gone (also when it was already gone)."""
    s = get_settings()
    try:
        r = await client("gotrue").delete(
            f"{s.supabase_url.rstrip('/')}/auth/v1/admin/users/{uuid.UUID(user_id)}", timeout=15,
            headers={"apikey": s.supabase_service_role_key, "Authorization": f"Bearer {s.supabase_service_role_key}"})
    except Exception as e:  # noqa: BLE001
        log.warning("account deletion failed: %s", type(e).__name__)
        return False
    if r.status_code not in (200, 204, 404):
        log.warning("account deletion refused: %s", r.status_code)
        return False
    return True


async def providers(enabled_only: bool = True) -> list[dict]:
    global _providers_cache
    if _providers_cache and time.monotonic() - _providers_cache[0] < 60:
        return _providers_cache[1]
    filters = {"is_enabled": eq(True)} if enabled_only else {}
    rows = await db.select("providers", filters=filters, order="priority.asc")
    _providers_cache = (time.monotonic(), rows)
    return rows


def forget_providers() -> None:
    """A row was added: the next `providers()` reads the table again."""
    global _providers_cache
    _providers_cache = None


async def providers_by_id() -> dict[str, dict]:
    return {p["id"]: p for p in await providers()}


async def history(conversation_id: str, limit: int = 12) -> list[dict]:
    rows = await db.select("messages", columns="role,content,created_at",
                           filters={"conversation_id": eq(conversation_id), "status": eq("complete")},
                           order="created_at.desc", limit=limit)
    return list(reversed(rows))


async def usage_today(user_id: str) -> dict:
    row = await db.select_one("user_daily_usage", filters={"user_id": eq(user_id), "day": eq(date.today())})
    return row or {"searches": 0, "schedule_runs": 0, "tokens_used": 0}


async def bump_usage(user_id: str, *, searches: int = 0, tokens: int = 0) -> None:
    cur = await usage_today(user_id)
    await db.insert("user_daily_usage", {
        "user_id": user_id, "day": date.today().isoformat(),
        "searches": cur["searches"] + searches,
        "tokens_used": cur["tokens_used"] + tokens,
    }, upsert=True, on_conflict="user_id,day", returning=False)


async def claim_schedule_run(user_id: str, limit: int) -> bool:
    """Counts one scheduled run of this user today; False = the daily limit is reached. Deleted schedules count too."""
    try:
        return bool(await db.rpc("claim_schedule_run", {"p_user_id": user_id, "p_limit": limit}))
    except DBError as e:
        if e.status != 404:
            raise
    # migration 20261230000000 is not applied yet: the same, but runs at the same moment can be counted as one
    used = (await usage_today(user_id))["schedule_runs"]
    if used >= limit:
        return False
    await db.insert("user_daily_usage", {"user_id": user_id, "day": date.today().isoformat(),
                                         "schedule_runs": used + 1},
                    upsert=True, on_conflict="user_id,day", returning=False)
    return True


async def products_with_offers(product_ids: list[str]) -> tuple[list[dict], dict[str, list[dict]]]:
    if not product_ids:
        return [], {}
    products = await db.select("products", filters={"id": in_(product_ids)})
    offers = await db.select("offers", filters={"product_id": in_(product_ids)})
    by_product: dict[str, list[dict]] = {}
    for o in offers:
        by_product.setdefault(o["product_id"], []).append(o)
    return products, by_product


async def notify(user_id: str, type_: str, title: str, body: str, *, product_id: str | None = None,
                 data: dict | None = None) -> dict:
    rows = await db.insert("notifications", {
        "user_id": user_id, "type": type_, "title": title[:140], "body": body[:500],
        "product_id": product_id, "data": data or {},
    })
    return rows[0]


# ---- user memory (facts the user shared: name, country, likes) in profiles.memory (jsonb)
_memory_retry_at = 0.0


async def save_memory(user_id: str, memory: dict) -> bool:
    """Store the user's memory facts. Tolerant: when `profiles.memory` doesn't exist yet (migration
    20261217000100_profile_memory.sql not applied) the error is swallowed and the chat falls back to the
    conversation history for recall. Returns True when stored."""
    global _memory_retry_at
    if not memory or time.monotonic() < _memory_retry_at:
        return False
    try:
        await db.update("profiles", {"memory": memory}, {"id": eq(user_id)})
        return True
    except Exception as e:  # noqa: BLE001 - missing column / RLS: memory is best effort
        _memory_retry_at = time.monotonic() + 600  # don't hammer the database every turn
        log.info("profile memory not saved (apply the profile_memory migration?): %s", e)
        return False
