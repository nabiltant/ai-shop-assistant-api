"""Next-run computation for schedules. days_of_week uses 0=Sunday..6=Saturday (same as the DB)."""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter


def validate_schedule(frequency: str, days_of_week: list[int], cron_expression: str | None, timezone: str) -> None:
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ValueError(f"unknown timezone '{timezone}'") from e
    if any(d not in range(7) for d in days_of_week):
        raise ValueError("days_of_week must be integers 0 (Sunday) .. 6 (Saturday)")
    if frequency == "weekly" and not days_of_week:
        raise ValueError("weekly schedules need at least one day in days_of_week")
    if frequency == "custom":
        if not cron_expression or not croniter.is_valid(cron_expression):
            raise ValueError("custom schedules need a valid 5-field cron_expression")
        # Guard against abuse: at most once per hour
        it = croniter(cron_expression, datetime(2026, 1, 1))
        a, b = it.get_next(datetime), it.get_next(datetime)
        if (b - a) < timedelta(hours=1):
            raise ValueError("custom schedules can run at most once per hour")


def _as_time(t: time | str) -> time:
    if isinstance(t, time):
        return t
    parts = [int(p) for p in str(t).split(":")[:2]]
    return time(parts[0], parts[1] if len(parts) > 1 else 0)


def next_occurrence(
    frequency: str,
    time_of_day: time | str,
    days_of_week: list[int] | None,
    cron_expression: str | None,
    timezone: str,
    after: datetime | None = None,
) -> datetime:
    """Return the next run strictly after `after` (UTC-aware), as a UTC datetime."""
    tz = ZoneInfo(timezone)
    after = (after or datetime.now(UTC)).astimezone(tz)

    if frequency == "custom" and cron_expression:
        nxt = croniter(cron_expression, after).get_next(datetime)
        if nxt.tzinfo is None:
            nxt = nxt.replace(tzinfo=tz)
        return nxt.astimezone(UTC)

    tod = _as_time(time_of_day)
    allowed = set(days_of_week or []) if frequency == "weekly" else set(range(7))
    for offset in range(0, 8):
        day = (after + timedelta(days=offset)).date()
        candidate = datetime.combine(day, tod, tzinfo=tz)
        sun0 = (candidate.weekday() + 1) % 7
        if candidate > after and sun0 in allowed:
            return candidate.astimezone(UTC)
    raise ValueError("could not compute next occurrence")


def next_for_row(row: dict, after: datetime | None = None) -> datetime:
    return next_occurrence(
        row["frequency"],
        row.get("time_of_day") or "09:00",
        row.get("days_of_week") or [],
        row.get("cron_expression"),
        row.get("timezone") or "UTC",
        after,
    )
