"""The daily deal push: one message a day, around noon local time, only to phones that turned it on (guests too)."""

import logging
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from app.core import ranking, storefront
from app.db.postgrest import db, eq, in_
from app.workers import notifier

log = logging.getLogger(__name__)
HOURS = (12, 13)  # local time; the second hour catches a missed run
PAGE = 1000


def _local(timezone: str | None, now: datetime) -> datetime:
    try:
        return now.astimezone(ZoneInfo(timezone or "UTC"))
    except Exception:  # noqa: BLE001 - unknown name
        return now


async def _due(now: datetime) -> dict[tuple[str, str], list[str]]:
    """{(country, local date): row ids} of the phones whose noon it is and that got no deal today."""
    due: dict[tuple[str, str], list[str]] = {}
    offset = 0
    while True:
        rows = await db.select("push_tokens", columns="id,country,timezone,last_deal_on",
                               filters={"deals": eq(True)}, order="id.asc", limit=PAGE, offset=offset)
        for r in rows:
            local = _local(r.get("timezone"), now)
            today = local.date().isoformat()
            if r.get("country") and local.hour in HOURS and r.get("last_deal_on") != today:
                due.setdefault((r["country"], today), []).append(r["id"])
        if len(rows) < PAGE:
            return due
        offset += PAGE


async def send_daily_deals(now: datetime | None = None) -> int:
    now = now or datetime.now(UTC)
    sent = 0
    for (country, today), ids in (await _due(now)).items():
        items, _ = await storefront.cards(country, "", 1)
        deals = [c for c in items if c["badge"] == "deal"]
        if not deals:
            continue
        deal = deals[datetime.fromisoformat(today).toordinal() % len(deals)]  # not the same one every day
        body = f"{deal['title'][:80]} for {ranking.money(deal['price'], deal['currency'])}"
        for i in range(0, len(ids), 100):
            chunk = {"id": in_(ids[i : i + 100])}
            tokens = await db.select("push_tokens", columns="token", filters=chunk)
            await db.update("push_tokens", {"last_deal_on": today}, chunk)  # marked first: never twice a day
            await notifier.send([{"to": t["token"], "title": "🔥 Deal of the day", "body": body,
                                  "data": {"route": "/product", "id": deal["id"]}} for t in tokens])
            sent += len(tokens)
    if sent:
        log.info("daily deal sent to %s phones", sent)
    return sent
