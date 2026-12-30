from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, status

from app.config import get_settings
from app.core.schedule_time import (
    RUN_MAX_S,
    RUN_NOW_COOLDOWN_S,
    next_for_row,
    runs_per_day,
    validate_schedule,
)
from app.core.schemas import ScheduleCreate, ScheduleUpdate
from app.db import repo
from app.db.postgrest import db, eq, gte, in_
from app.deps import CurrentUser, current_user
from app.workers.queue import enqueue

router = APIRouter(prefix="/v1/schedules", tags=["schedules"])


def _row(data: dict) -> dict:
    out = {k: (str(v) if k in ("product_id",) and v is not None else v) for k, v in data.items()}
    if "time_of_day" in out and out["time_of_day"] is not None:
        out["time_of_day"] = out["time_of_day"].strftime("%H:%M")
    return out


async def _owned(schedule_id: str, user_id: str) -> dict:
    row = await db.select_one("schedules", filters={"id": eq(schedule_id), "user_id": eq(user_id)})
    if not row:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "schedule not found")
    return row


async def _check_plan(user_id: str) -> None:
    """402 when the free plan has no room for one more active schedule."""
    profile = await repo.get_profile(user_id)
    if profile.get("plan", "free") == "free":
        existing = await db.select("schedules", columns="id", filters={"user_id": eq(user_id),
                                                                         "is_active": eq(True)})
        if len(existing) >= get_settings().free_max_schedules:
            raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, "free plan schedule limit reached")


async def insert_schedule(user_id: str, body: ScheduleCreate) -> dict:
    """Plan limit check + next_run_at + insert. Shared by POST /v1/schedules and the chat schedule confirmation."""
    await _check_plan(user_id)
    row = _row(body.model_dump()) | {"user_id": user_id}
    row["next_run_at"] = next_for_row(row).isoformat() if body.is_active else None
    return (await db.insert("schedules", row))[0]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_schedule(body: ScheduleCreate, user: CurrentUser = Depends(current_user)) -> dict:
    return await insert_schedule(user.id, body)


@router.patch("/{schedule_id}")
async def update_schedule(schedule_id: str, body: ScheduleUpdate, user: CurrentUser = Depends(current_user)) -> dict:
    current = await _owned(schedule_id, user.id)
    changes = _row(body.model_dump(exclude_unset=True))
    merged = current | changes
    try:
        validate_schedule(merged["frequency"], merged.get("days_of_week") or [], merged.get("cron_expression"),
                          merged.get("timezone") or "UTC")
    except ValueError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e)) from e
    if merged["is_active"] and not current["is_active"]:  # resumed: the same limit as a new one
        await _check_plan(user.id)
    changes["next_run_at"] = next_for_row(merged).isoformat() if merged["is_active"] else None
    return (await db.update("schedules", changes, {"id": eq(schedule_id)}, returning=True))[0]


def _too_soon(detail: str, retry_after: int) -> HTTPException:
    return HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, detail, headers={"Retry-After": str(max(1, retry_after))})


@router.post("/{schedule_id}/run-now", status_code=status.HTTP_202_ACCEPTED)
async def run_now(schedule_id: str, user: CurrentUser = Depends(current_user)) -> dict:
    """One run now. 429 (Retry-After) while the schedule runs, within RUN_NOW_COOLDOWN_S of its last run, and when the
    runs of today are used up."""
    await _owned(schedule_id, user.id)
    now = datetime.now(UTC)
    plan = (await repo.get_profile(user.id)).get("plan")
    if (await repo.usage_today(user.id))["schedule_runs"] >= runs_per_day(plan):
        midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        raise _too_soon("You have used all your checks for today. Try again tomorrow.", (midnight - now).seconds)
    if await db.select("schedule_runs", columns="id", limit=1, filters={
            "schedule_id": eq(schedule_id), "status": in_(["queued", "running"]),
            "created_at": gte((now - timedelta(seconds=RUN_MAX_S)).isoformat())}):
        raise _too_soon("This check is already running.", 60)
    # one statement: of many requests at the same moment only one gets the row
    before = (now - timedelta(seconds=RUN_NOW_COOLDOWN_S)).isoformat()
    if not await db.update("schedules", {"last_run_at": now.isoformat()}, {
            "id": eq(schedule_id), "or": f'(last_run_at.is.null,last_run_at.lt."{before}")'}, returning=True):
        raise _too_soon("This check ran a moment ago. Try again in a few minutes.", RUN_NOW_COOLDOWN_S)
    await enqueue("run_schedule", schedule_id=schedule_id, manual=True)
    return {"queued": True}
