"""Scheduled price check of ONE product: its own offers are read again, never a search.

Hermes only ever gets the product link (the "price" task of the executor ladder), never a shop title. The price is
compared with the last check of the same schedule, kept in `schedule_runs.result` (else with the stored offer price).
Offers are shared by all users, so what the user's own phone reads stays in `schedule_runs.result`, and a price that
another user's phone wrote is never compared with (`price_history` does not say who wrote a price: it is not used).
Two prices of one offer are only compared in the same currency: exchange rates never make a price drop.
"""

import asyncio
import logging
import re
from datetime import UTC, datetime
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from app.config import get_settings
from app.core import context, device_fetch, fx, matching, provenance, writer
from app.core.executors.base import TaskSpec
from app.core.orchestrator import execute
from app.core.provenance import SERVER
from app.core.schemas import clean_title
from app.db import repo
from app.db.postgrest import db, eq

log = logging.getLogger(__name__)

TYPE = "price_check"  # messages.metadata.type and schedule_runs.result.type
DROP = 0.97  # a price under 97 % of the last one is worth a notification (price tracking uses it too)
OFFERS_PER_CHECK = 5  # every read can cost a Hermes turn
REUSE_S = 300  # a price our server read this recently is not read again
_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December")
# what the app writes when a check is made from a product
_APP_PROMPT = re.compile(r"\s*Check the price of .+ and tell me if it drops\s*", re.DOTALL)
_APP_TITLE = re.compile(r"^\s*(?:Daily|Price) check:\s*")


# ------------------------------------------------------------------ reading the prices
async def read_offers(product_id: str, offers: list[dict], ttl_s: int = 3600) -> dict[str, dict]:
    """The server reads every offer again and stores what it found (no agent_tasks rows: it isn't tied to a user
    search). Returns {offer id: what was read}; an offer that could not be read is missing."""
    provs = await repo.providers_by_id()
    read: dict[str, dict] = {}

    async def one(o: dict, provider: dict) -> None:
        spec = TaskSpec(task_type="price", provider=provider, url=o["url"], product_id=product_id,
                        offer_id=o["id"], currency=o.get("currency") or "EUR",
                        session_key=f"refresh:{product_id}:{provider['id']}",
                        context={"ttl_s": ttl_s, "last_price": o.get("price")})
        data = await execute(spec)
        if data:
            await matching.apply_enrichment("price", data, product_id=product_id, offer_id=o["id"],
                                            writer=spec.context.get("read_by", SERVER))
            read[o["id"]] = data

    await asyncio.gather(*(one(o, provs[o["provider_id"]]) for o in offers if o["provider_id"] in provs),
                         return_exceptions=True)
    return read


async def _read_by_phone(offers: list[dict], profile: dict) -> dict[str, dict]:
    """The same through the user's own phone, when it is online: some stores refuse our server. Nothing is stored in
    the shared offers."""
    if not device_fetch.device_available(profile):
        return {}
    s = get_settings()
    provs = await repo.providers_by_id()
    plans = []
    for o in offers:
        job = o["provider_id"] in provs and device_fetch.build_job(provs[o["provider_id"]], profile, "product",
                                                                  url=o["url"])
        # another country's site of the store has another price
        if job and device_fetch.host_matches(urlparse(o["url"]).hostname, job["allowed_host"]):
            plans.append((o, job))
    if not plans:
        return {}
    rows = await device_fetch.create_jobs(profile["id"], None, [j for _, j in plans], s.device_fetch_job_ttl_s)
    waiter = device_fetch.JobWaiter([r["id"] for r in rows], s.device_fetch_wait_s, s.device_fetch_poll_s)
    runner = asyncio.create_task(waiter.run())
    read: dict[str, dict] = {}

    async def one(offer: dict, job_id: str) -> None:
        row = await waiter.wait(job_id)
        payload = await device_fetch.take_result(job_id) if row and row.get("status") == "done" else None
        item = ((payload or {}).get("items") or [None])[0]
        if not item or item.get("price") is None or not item.get("currency"):
            return
        if matching.is_price_verify_store(provs[offer["provider_id"]]) and not matching.certain_currency(item):
            return
        read[offer["id"]] = item

    await asyncio.gather(*(one(o, r["id"]) for (o, _), r in zip(plans, rows, strict=True)), return_exceptions=True)
    await runner
    return read


async def _read(product_id: str, offers: list[dict], profile: dict) -> dict[str, dict]:
    try:
        read = await _read_by_phone(offers, profile)
    except Exception:  # noqa: BLE001 - then the server reads
        log.exception("price check through the phone failed")
        read = {}
    for o in offers:
        at = provenance.server_read_at(o.get("meta"))
        if o["id"] not in read and at and o.get("price") is not None and _age(at) < REUSE_S:
            read[o["id"]] = {k: o.get(k) for k in ("price", "currency", "in_stock")} | {"at": at}
    # ttl 0: any other stored price is never taken for a new one
    return read | await read_offers(product_id, [o for o in offers if o["id"] not in read], ttl_s=0)


def _age(ts: str) -> float:
    t = repo._parse_ts(ts)
    return (datetime.now(UTC) - t).total_seconds() if t else float("inf")


# ------------------------------------------------------------------ what was known before
async def last_result(schedule_id: str, product_id: str | None = None) -> dict | None:
    """The result of the last price check of this schedule (for this product)."""
    rows = await db.select("schedule_runs", columns="result", order="created_at.desc", limit=10,
                           filters={"schedule_id": eq(schedule_id), "status": eq("completed")})
    return next((r["result"] for r in rows if (r.get("result") or {}).get("type") == TYPE
                 and product_id in (None, r["result"].get("product_id"))), None)


async def wanted(schedule: dict) -> bool:
    """Is this schedule the check of one product? Also when the product was deleted: the database clears `product_id`
    then, and the prompt that is left holds a shop title that must not become a search. `made_from_product` (migration
    20261230000000) stays; without that column the app's own text and the earlier checks tell."""
    if schedule.get("product_id") or schedule.get("made_from_product"):
        return True
    if _APP_PROMPT.fullmatch(schedule["prompt"]) and _APP_TITLE.match(schedule["title"]):
        return True
    return await last_result(schedule["id"]) is not None


def _stored(offer: dict, user_id: str) -> dict:
    if not provenance.not_from_others(offer.get("meta"), user_id):
        return {"price": None, "currency": offer.get("currency"), "in_stock": None, "at": None}
    return {"price": float(offer["price"]) if offer.get("price") is not None else None,
            "currency": offer.get("currency"), "in_stock": offer.get("in_stock"), "at": offer.get("last_checked_at")}


def _known(offer: dict, before: dict | None, user_id: str) -> dict:
    """The last known price with the day it was really seen (`last_checked_at` also moves when a page had no price)."""
    now = _stored(offer, user_id)
    if before and (now["price"] is None or (now["price"], now["currency"]) == (before["price"], before["currency"])):
        return {**now, **before}
    return now


# ------------------------------------------------------------------ the words
def _money(price: float, currency: str | None, user_currency: str) -> str:
    """"about 326 MAD (32.99 USD)": the shop's own price is exact, the user's currency is not."""
    cur = (currency or "").upper()
    exact = f"{price:,.0f} {cur}" if float(price).is_integer() else f"{price:,.2f} {cur}"
    rates = fx.current_rates()
    if cur == user_currency or cur not in rates or user_currency not in rates:
        return exact.strip()
    v = fx.convert(price, cur, user_currency)
    return f"about {v:,.0f} {user_currency} ({exact})" if v >= 10 else f"about {v:,.2f} {user_currency} ({exact})"


def _day(ts: str | None, timezone: str | None) -> str:
    t = repo._parse_ts(ts)
    if not t:
        return ""
    t = t.astimezone(ZoneInfo(timezone or "UTC"))
    return f" (seen on {t.day} {_MONTHS[t.month - 1]} {t.year})"


def _eur(entry: dict) -> float:
    return fx.to_eur(entry["price"], entry["currency"])


def _worth(offer: dict, known: dict) -> tuple:
    """Which offers are read first: known prices before those only another phone reported, then in stock, cheapest."""
    price = known["price"] if known["price"] is not None else offer.get("price")
    return (known["price"] is None, offer.get("in_stock") is False, price is None,
            fx.to_eur(float(price), known["currency"]) if price is not None else 0)


def _change(now: dict, best: str, before: dict[str, dict], read: dict[str, dict]) -> tuple[float | None, dict | None]:
    """(change in %, the price it is compared with): the best price before among the offers that were read now, so a
    shop that can not be read never looks like a change."""
    same = {i: b for i, b in before.items() if i in read and b["price"]
            and (read[i].get("currency") or b["currency"]) == b["currency"]}
    in_stock = {i: b for i, b in same.items() if b.get("in_stock") is not False}
    pool = in_stock or same
    if not pool:
        return None, None
    old = min(pool, key=lambda i: _eur(pool[i]))
    ratio = now["price"] / pool[old]["price"] if old == best else _eur(now) / _eur(pool[old])
    return round(100 * (ratio - 1), 1), pool[old]


def _lowest(now: dict, last: dict | None) -> dict:
    """The lowest price of the checks of this schedule, in the currency of the price now."""
    old = (last or {}).get("lowest")
    prices = [now["price"], *([old["price"]] if old and old["currency"] == now["currency"] else [])]
    return {"price": min(prices), "currency": now["currency"]}


# ------------------------------------------------------------------ the check
async def _check(schedule: dict, profile: dict, product: dict | None, name: str) -> tuple[str, dict, dict | None]:
    """(the answer, schedule_runs.result, the notification or None)."""
    pid, uid = schedule.get("product_id"), schedule["user_id"]
    result: dict = {"type": TYPE, "product_id": pid, "status": "gone"}
    if not product:
        return (f"**{name}** is no longer available in the app, so I can't check its price. "
                "You can delete this check.", result, None)
    offers = await db.select("offers", filters={"product_id": eq(pid)})
    if not offers:
        return (f"There is no shop offer for **{name}** any more, so I can't check its price.",
                result | {"status": "no_offers"}, None)

    await fx.ensure_fresh()
    user_cur = (profile.get("currency") or "EUR").upper()
    provs = await repo.providers_by_id()
    last = await last_result(schedule["id"], pid)
    if last and last.get("offers"):
        before = last["offers"]
    else:  # the first check. A listing price of a store with several prices per product says nothing about its page
        before = {o["id"]: _stored(o, uid) | (
            {"price": None} if matching.is_price_verify_store(provs.get(o["provider_id"])) else {}) for o in offers}
    state = {o["id"]: _known(o, before.get(o["id"]), uid) for o in offers}

    seen = {}
    order = sorted((o for o in offers if o["provider_id"] in provs), key=lambda o: _worth(o, state[o["id"]]))
    for i, data in (await _read(pid, order[:OFFERS_PER_CHECK], profile)).items():
        if data.get("price") is None and data.get("in_stock") is not False:
            continue  # a page without a price: not read
        seen[i] = data
        if data.get("price") is not None:
            state[i] |= {"price": data["price"], "currency": data.get("currency") or state[i]["currency"],
                         "at": data.get("at") or repo.now_iso()}
        if data.get("in_stock") is not None:
            state[i]["in_stock"] = data["in_stock"]
    result["offers"] = state
    if last and last.get("lowest"):
        result["lowest"] = last["lowest"]

    buyable = [i for i, d in seen.items() if d.get("price") is not None and d.get("in_stock") is not False]
    if not buyable:
        priced = [s for s in state.values() if s["price"] is not None]
        old = min(priced, key=_eur) if priced else None
        old_text = (f" The last known price was {_money(old['price'], old['currency'], user_cur)}"
                    f"{_day(old['at'], schedule.get('timezone'))}.") if old else ""
        if seen:
            return f"**{name}** is out of stock right now.{old_text}", result | {"status": "out_of_stock"}, None
        return (f"I could not read the price of **{name}** this time.{old_text} I will try again at the next check.",
                result | {"status": "unreadable"}, None)

    best = min(buyable, key=lambda i: _eur(state[i]))
    now = state[best]
    change, was = _change(now, best, before, seen)
    lowest = _lowest(now, last)
    back = (bool(before) and all(b.get("in_stock") is False for b in before.values())
            and any(seen[i].get("in_stock") for i in buyable))
    price = _money(now["price"], now["currency"], user_cur)

    text = [f"**{name}** costs {price} now."]
    if back:
        text.append("It is back in stock.")
    if change is None:
        text.append("I have no earlier price to compare with yet.")
    elif change == 0:
        text.append("The price has not changed since the last check.")
    else:
        text.append(f"The price is {'down' if change < 0 else 'up'} {abs(change):g}% since the last check "
                    f"(it was {_money(was['price'], was['currency'], user_cur)}).")
    if last and last.get("lowest"):
        text.append("This is the lowest price of your checks so far." if lowest["price"] >= now["price"] else
                    f"The lowest price of your checks is {_money(lowest['price'], lowest['currency'], user_cur)}.")

    push = None
    if back:
        push = {"type_": "back_in_stock", "title": "✅ Back in stock", "body": f"{name} is back in stock: {price}"}
    elif change is not None and change < 100 * (DROP - 1):
        push = {"type_": "price_drop", "title": "📉 Price drop",
                "body": f"{name} is now {price} (-{abs(change):g}%)"}
    return " ".join(text), result | {"status": "ok", "price": now["price"], "currency": now["currency"],
                                     "change_pct": change, "lowest": lowest}, push


async def run(schedule: dict, conversation_id: str, profile: dict) -> tuple[str, dict, dict | None]:
    """Writes the check into the conversation. Returns (summary, result, notification or None)."""
    pid = schedule.get("product_id")
    product = await db.select_one("products", columns="id,title", filters={"id": eq(pid)}) if pid else None
    name = context.short_title(clean_title(product["title"]) if product else _APP_TITLE.sub("", schedule["title"]))
    when = {"daily": "Daily price check", "weekly": "Weekly price check"}.get(schedule["frequency"], "Price check")
    row = {"conversation_id": conversation_id, "user_id": schedule["user_id"],
           "metadata": {"type": TYPE, "product_id": pid}}
    _, msg = await repo.insert_pair({**row, "role": "system", "content": f"{when}: {name}"},
                                    {**row, "role": "assistant", "status": "pending", "content": ""})
    try:
        text, result, push = await _check(schedule, profile, product, name)
    except Exception:
        await writer.set_message(msg["id"], status="error",
                                 content="Sorry, this price check failed. I will try again at the next check.")
        raise
    await writer.set_message(msg["id"], status="complete", content=text)
    return text, result, push
