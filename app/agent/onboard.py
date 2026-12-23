"""Country onboarding and market self-healing (background only, never blocks a search).

  request_onboarding(country)  first search from a country -> ONE `onboard_country` arq job; never again once done
  onboard_country(country)     Hermes lists the country's local + global stores -> providers + provider_markets
                               (candidate) -> cheap probes (the phone of a user from that country when online,
                               plain server HTTP) -> only stores that return products get Hermes / api-anything
                               learn + test -> markets promoted -> country_onboarding updated
  markets_tick()               cron: re-check markets whose next_check_at passed, resume unfinished onboardings

Hermes spend is capped and metered by app/agent/hermes_budget.py: before EVERY Hermes call (scout, learn, test) an
estimate is reserved in ONE shared counter (ONBOARD_DAILY_TOKEN_BUDGET per rolling 24 h over ALL countries and runs,
ONBOARD_MAX_TOKENS_PER_RUN per run), the real tokens are accounted after the call, and the run stops the moment the
next call does not fit (the rest stays `candidate`, resumes later). Only one onboarding run works at a time system-wide.
ONBOARD_COUNTRIES=false is a kill switch checked at every step. ONBOARD_MAX_STORES_PER_RUN also bounds learn/test runs.
Nothing here raises to a user.
"""

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

from app.agent import hermes_budget, known_stores, prompts
from app.agent import setup as agent_setup
from app.config import get_settings
from app.core import categories, device_fetch, markets, provider_docs, regions
from app.core.executors import api_anything
from app.core.executors.base import TaskSpec
from app.core.lang import country_name
from app.core.regions import cc
from app.db import repo
from app.db.postgrest import db, eq, gte, lt

log = logging.getLogger(__name__)

PENDING_STALE = timedelta(minutes=30)  # a queued job that never ran is claimed again after this
RUNNING_STALE = timedelta(hours=2)
DEFER = timedelta(minutes=5)  # another onboarding run holds the global lock
FAILED_RETRY = timedelta(hours=6)
BUDGET_WINDOW = timedelta(hours=24)
ATTEMPT_RX = re.compile(r"\(attempt (\d+)\)")
MAX_PROBES_PER_RUN = 40
DOMAIN_RX = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$")

_asked: dict[str, float] = {}  # country -> monotonic time of the last DB check (one check per 10 min and process)
_running: set[str] = set()
ASK_TTL_S = 600


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime | None = None) -> str:
    return (dt or _now()).isoformat()


def reset() -> None:
    _asked.clear()
    _setup_asked.clear()
    _running.clear()


# --------------------------------------------------------------------------- claim / trigger
async def claim_onboarding(country: str, *, requested_by: str | None = None, force: bool = False) -> bool:
    """True when THIS caller must enqueue the onboarding job: no row yet, or a refresh / retry is due, or a
    pending / running row went stale. The row is the lock (insert on the primary key; conditional update on the
    status we read), so two workers or two searches can never both enqueue."""
    country = cc(country)
    now = _now()
    try:
        row = await db.select_one("country_onboarding", filters={"country": eq(country)})
        if row is None:
            await db.insert("country_onboarding", {"country": country, "status": "pending",
                                                    "requested_by": requested_by, "requested_at": _iso(now)},
                            returning=False)
            return True
    except Exception as e:  # noqa: BLE001 - missing table, or a concurrent insert won the primary key
        if "duplicate" not in str(e).lower() and "409" not in str(e) and "23505" not in str(e):
            markets._mark_down(e)
        return False
    status = row.get("status")
    nxt, started, requested = (repo._parse_ts(row.get(k)) for k in ("next_refresh_at", "started_at", "requested_at"))
    if status == "running":
        claimable = bool(started and now - started > RUNNING_STALE)
    elif status == "pending":
        claimable = force or (nxt is not None and nxt <= now) or (
            nxt is None and bool(requested and now - requested > PENDING_STALE))
    elif status == "done":
        claimable = force  # one-time setup: only an admin can run it again
    else:  # failed: retried while a next_refresh_at is set (see ONBOARD_MAX_ATTEMPTS)
        claimable = force or (nxt is not None and nxt <= now)
    if not claimable:
        return False
    try:
        rows = await db.update("country_onboarding", {"status": "pending", "requested_at": _iso(now),
                                                      "next_refresh_at": None},
                               {"country": eq(country), "status": eq(status)}, returning=True)
    except Exception as e:  # noqa: BLE001
        markets._mark_down(e)
        return False
    return bool(rows)


async def request_onboarding(country: str | None, user_id: str | None = None, *, force: bool = False,
                             ignore_budget: bool = False) -> bool:
    """Called on every search: queue `onboard_country` ONCE when the country has no (fresh) onboarding row.
    Cheap (one cached DB read per country every 10 minutes per process). Returns True when a job was queued."""
    s = get_settings()
    c = cc(country)
    if not (s.onboard_countries and markets.available() and len(c) == 2 and c.isalpha()):
        return False
    if not force:
        if s.hermes_mode != "http":  # nothing could be discovered anyway
            return False
        if time.monotonic() - _asked.get(c, -1e9) < ASK_TTL_S:
            return False
    _asked[c] = time.monotonic()
    if not await claim_onboarding(c, requested_by=user_id, force=force):
        return False
    from app.workers.queue import enqueue

    extra = {"ignore_budget": True} if ignore_budget else {}
    await enqueue("onboard_country", _job_id=f"onboard:{c}", _defer_by=5, country=c, **extra)  # after the search
    return True


# --------------------------------------------------------------------------- helpers
async def onboarding_tokens_24h() -> int:
    """Hermes tokens spent by country onboarding in the last 24 h (rolling): the runs that finished in the window
    (`country_onboarding.tokens_used`, accumulated while a country keeps resuming). Setup runs of earlier days /
    the provider setup CLI are NOT counted, and NULLs count as 0."""
    try:
        rows = await db.select("country_onboarding", columns="tokens_used,finished_at",
                               filters={"finished_at": gte(_iso(_now() - BUDGET_WINDOW))})
    except Exception as e:  # noqa: BLE001
        log.warning("onboarding budget lookup failed (%s): counting 0", e)
        return 0
    return sum(max(int(r.get("tokens_used") or 0), 0) for r in rows)


async def run_tokens(since_iso: str) -> int:
    """Tokens Hermes logged (agent_setup_runs) since an instant: what the current onboarding run has spent."""
    rows = await db.select("agent_setup_runs", columns="tokens_used", filters={"started_at": gte(since_iso)})
    return sum(max(int(r.get("tokens_used") or 0), 0) for r in rows)


async def budget_state() -> dict:
    """The GLOBAL rolling-24h Hermes token budget: {budget, used, reserved, remaining, by_country, ...}. `used` is
    the larger of the shared counter and what the finished onboarding rows recorded (nothing is ever under-counted);
    `by_country` merges both sources (per-country spend)."""
    st = await hermes_budget.state()
    db_used = await onboarding_tokens_24h()
    used = max(st["used"], db_used)
    by = dict(st["by_country"])
    try:
        for r in await db.select("country_onboarding", columns="country,tokens_used,finished_at",
                                 filters={"finished_at": gte(_iso(_now() - BUDGET_WINDOW))}):
            by[r["country"]] = max(by.get(r["country"], 0), int(r.get("tokens_used") or 0))
    except Exception:  # noqa: BLE001
        pass
    st |= {"used": used, "remaining": max(st["budget"] - used - st["reserved"], 0), "by_country": by}
    return st


async def tokens_today() -> int:
    """Backward compatible name: onboarding tokens spent in the rolling 24 h window."""
    return await onboarding_tokens_24h()


def retry_delay(attempt: int) -> timedelta:
    """Backoff after the Nth consecutive failed run: ONBOARD_RETRY_HOURS (default 1 h, 6 h, then 24 h)."""
    try:
        hours = [float(x) for x in get_settings().onboard_retry_hours.split(",") if x.strip()] or [1, 6, 24]
    except ValueError:
        hours = [1, 6, 24]
    return timedelta(hours=min(hours[min(max(attempt, 1), len(hours)) - 1], 24))


def next_retry(attempt: int) -> timedelta | None:
    """Delay before the next try, or None after ONBOARD_MAX_ATTEMPTS failed runs (no more automatic tries)."""
    return retry_delay(attempt) if attempt < get_settings().onboard_max_attempts else None


async def seed_fallback(country: str) -> int:
    """Register the built-in well-known stores of a country as candidate markets (never active). Returns how
    many were new. Used when Hermes fails / returns nothing so a country is never left without stores."""
    if not get_settings().onboard_seed_fallback:
        return 0
    stores = known_stores.known_stores(country, get_settings().onboard_max_stores_listed)
    if not stores:
        return 0
    try:
        return await register_stores(country, stores)
    except Exception as e:  # noqa: BLE001
        log.warning("seed fallback for %s failed: %s", country, e)
        return 0


async def _set_onboarding(country: str, **values) -> None:
    try:
        await db.update("country_onboarding", values, {"country": eq(country)})
    except Exception as e:  # noqa: BLE001
        log.warning("country_onboarding update failed: %s", e)


async def device_profile(country: str | None) -> dict | None:
    """A user's profile whose phone is online right now (of this country when given): cheap probes run there."""
    s = get_settings()
    if not s.device_fetch:
        return None
    cutoff = _iso(_now() - timedelta(seconds=s.device_fetch_online_s))
    filters = {"device_fetch_enabled": eq(True), "device_seen_at": gte(cutoff)}
    if country and country != "*":
        filters["country"] = eq(country)
    try:
        prof = await db.select_one("profiles", filters=filters)
    except Exception:  # noqa: BLE001
        return None
    return prof if device_fetch.device_available(prof) else None


def parse_stores(data, country: str, max_n: int) -> list[dict]:
    """Hermes' store list -> clean store dicts. Everything is validated here (Hermes read web pages): the domain
    must be a plain public hostname, the search URL must stay on that domain and contain {q}."""
    raw = data.get("stores") if isinstance(data, dict) else None
    out, seen = [], set()
    for st in raw if isinstance(raw, list) else []:
        if not isinstance(st, dict):
            continue
        dom = str(st.get("domain") or "").strip().lower()
        if "://" in dom:
            dom = urlparse(dom).hostname or ""
        dom = dom.split("/")[0].removeprefix("www.")
        if not DOMAIN_RX.match(dom) or dom in seen:
            continue
        conf = st.get("confidence")
        if isinstance(conf, (int, float)) and not isinstance(conf, bool) and conf < 0.3:
            continue  # Hermes itself is not sure this store exists / sells physical goods
        seen.add(dom)
        tpl = str(st.get("search_url") or "").strip()
        probe = urlparse(tpl.replace("{q}", "x")) if "{q}" in tpl else None
        host = (probe.hostname or "").lower() if probe else ""
        if not probe or probe.scheme not in ("http", "https") or not (host == dom or host.endswith("." + dom)):
            tpl = ""
        ships = st.get("ships_to_country")
        tier = str(st.get("tier") or st.get("kind") or "local").strip().lower()
        tier = tier if tier in ("local", "global", "affinity") else ("global" if str(st.get("kind")).lower() == "global"
                                                                       else "local")
        home = cc(str(st.get("home_country") or st.get("store_country") or ""))
        out.append({
            "name": (str(st.get("name") or dom).strip() or dom)[:80], "domain": dom,
            "kind": "local" if tier == "local" else "global", "tier": tier,
            "home": home if len(home) == 2 and home.isalpha() and home != cc(country) else None,
            "ships": ships if isinstance(ships, bool) else None, "template": tpl[:500] or None,
            "categories": ", ".join(str(c) for c in (st.get("categories") or [])[:6]
                                    if isinstance(c, str))[:200],
        })
        out[-1]["local_only"] = bool(st.get("local_only")) or regions.is_local_only(dom, out[-1]["categories"])
        if len(out) >= max_n:
            break
    return out


def placement(country: str, st: dict, prov: dict | None = None, language: str | None = None) -> dict | None:
    """Where a discovered / known store may be registered for `country` (the central LOCAL / AFFINITY rule), or None
    when it must NOT be registered at all. Returns {"mcountry", "kind", "tier", "home"}:

    * the store's HOME country comes from the scout (`home`), the existing provider row, the classifieds table or the
      domain TLD (`.de` -> DE); `.com`-style domains have none;
    * a LOCAL row is only legal when the home is the user's country (or an alias, e.g. AT -> DE) or unknown;
    * a store of another country is never local: it is an AFFINITY store (kind global, a row of THIS country) when
      its home is one of the country's AFFINITY families, a retailer (not classifieds) and not known to refuse the
      country; otherwise it is dropped (a Moroccan shopper never gets kleinanzeigen.de, leboncoin.fr, amazon.de ...);
    * classifieds / used-goods sites (`local_only`) exist for their home country only: never affinity, never global;
    * a global marketplace (no home) is a `*` row."""
    country = cc(country)
    tier = st.get("tier") or st["kind"]
    dom = st["domain"]
    cats = st.get("categories") or ""
    lo = bool(st.get("local_only")) or regions.is_local_only(dom, cats)
    home = regions.store_home(dom, (prov or {}).get("country"), st.get("home"))
    homes = regions.home_countries(country)
    if st.get("ships") is False:
        return None
    if home is None or home in homes:
        if lo and tier == "global":
            return None  # a classifieds site is never a global store
        if tier == "local" or lo:
            return {"mcountry": country, "kind": "local", "tier": "local", "home": home or country}
        if tier == "global" or st["kind"] == "global":
            return {"mcountry": "*", "kind": "global", "tier": "global", "home": None}
        if tier == "affinity":  # no home known (noon.com for a Gulf country): a global row of this country
            return {"mcountry": country, "kind": "global", "tier": "affinity", "home": None}
        return {"mcountry": country, "kind": "local", "tier": "local", "home": home or country}
    # a store of ANOTHER country
    if lo or not regions.affinity_allowed(country, dom, (prov or {}).get("country"), home=st.get("home"),
                                          categories=cats, language=language):
        return None
    return {"mcountry": country, "kind": "global", "tier": "affinity", "home": home}


async def register_stores(country: str, stores: list[dict]) -> int:
    """Upsert providers (is_enabled, needs_proxy, setup_status 'pending' = not set up yet) and candidate market
    rows. Existing stores / markets keep their counters (only a missing search template is filled in)."""
    provs = await db.select("providers", columns="id,domain,country")
    by_dom = {str(p["domain"]).removeprefix("www."): p for p in provs}
    ids = {p["id"] for p in provs}
    rows = await db.select("provider_markets", filters={"country": eq(country)}) + await db.select(
        "provider_markets", filters={"country": eq("*")})
    have = {(r["provider_id"], r["country"]): r for r in rows}
    added = 0
    for st in stores:
        # affinity stores (amazon.fr for Morocco) are stores of ANOTHER country: their market row belongs to the
        # user's country (kind 'global': not a store OF this country), so health / shipping are tracked per country.
        # A store whose home country is not the user's is NEVER registered as a local one (see `placement`).
        prov = by_dom.get(st["domain"])
        plan = placement(country, st, prov)
        if plan is None:
            log.info("onboarding %s: %s not registered (foreign / classifieds store, or no shipping)", country,
                     st["domain"])
            continue
        mcountry, tier = plan["mcountry"], plan["tier"]
        kind = plan["kind"]
        if prov and prov.get("country") and kind == "global" and tier == "global":
            continue  # amazon.de listed as "global" for MA: the DE store stays a DE store (links are localized)
        if not prov:
            pid = agent_setup._slug(st["domain"])
            while pid in ids:
                pid += "_2"
            ids.add(pid)
            await db.insert("providers", {
                "id": pid, "name": st["name"], "domain": st["domain"],
                "country": country if kind == "local" else (plan["home"] if tier == "affinity" else None),
                "priority": 60, "is_enabled": True,
                "needs_proxy": True, "setup_status": "pending"}, returning=False)
            prov = {"id": pid, "domain": st["domain"]}
            by_dom[st["domain"]] = prov
        cur = have.get((prov["id"], mcountry))
        if cur:
            patch = {k: v for k, v in (("search_url_template", st["template"]), ("ships_to_country", st["ships"]))
                     if v is not None and cur.get(k) is None}
            if patch:
                await db.update("provider_markets", patch, {"provider_id": eq(prov["id"]),
                                                            "country": eq(mcountry)})
            continue
        await db.insert("provider_markets", {
            "provider_id": prov["id"], "country": mcountry, "kind": kind,
            "priority": 70 if kind == "global" else 50, "status": "candidate", "via": "none",
            "ships_to_country": st["ships"], "search_url_template": st["template"],
            "notes": f"onboarding {country} [{tier}]: {st['categories']}"[:300]},
            upsert=True, on_conflict="provider_id,country", ignore_duplicates=True, returning=False)
        added += 1
    markets._cache.clear()
    return added


# --------------------------------------------------------------------------- probing
@dataclass
class Verdict:
    ok: bool = False
    via: str | None = None  # device | server | both
    items: int = 0
    relevance: float | None = None
    server_state: str = "error"  # ok | empty | blocked | error
    error: str | None = None
    titles: list[str] = field(default_factory=list)
    kind: str = "error"  # ok | blocked | dead | extractor (products, none relevant) | empty | error
    products: int = 0  # DISTINCT product urls with a price (search pages never count): promotion needs >= 3


async def device_search_state(provider: dict, profile: dict, query: str) -> tuple[list[dict] | None, str, str | None]:
    """Items the user's phone loads for this store's search page + what happened: (items | None, state, error) with
    state ok | empty | blocked (403 / bot check ON THE PHONE) | error (the page failed) | timeout (no answer: the phone
    went away, says nothing about the store) | nojob (no job possible for this store)."""
    s = get_settings()
    job = device_fetch.build_job(provider, profile, "search", query=query)
    if not job:
        return None, "nojob", None
    rows = await device_fetch.create_jobs(profile["id"], None, [job], s.device_fetch_job_ttl_s)
    waiter = device_fetch.JobWaiter([rows[0]["id"]], s.device_fetch_wait_s, s.device_fetch_poll_s)
    runner = asyncio.create_task(waiter.run())
    try:
        done = await waiter.wait(rows[0]["id"])
    finally:
        await runner
    if not done or done.get("status") == "expired":
        return None, "timeout", (done or {}).get("error")
    if done.get("status") != "done":
        err = str(done.get("error") or "")
        return None, "blocked" if "block" in err.lower() or "403" in err else "error", err or None
    items = ((await device_fetch.take_result(rows[0]["id"])) or {}).get("items") or []
    return items, "ok" if items else "empty", None


async def device_search(provider: dict, profile: dict, query: str) -> list[dict] | None:
    """Items the user's phone loads for this store's search page (None: no job possible / no answer)."""
    items, state, _ = await device_search_state(provider, profile, query)
    return items if state in ("ok", "empty") else None


async def probe(provider: dict, country: str | None, profile: dict | None, query: str, *,
                use_server: bool = True) -> Verdict:
    """Cheapest check first: the phone (when one of the country is online and the store has a job) and plain
    server HTTP, both 0 tokens. ok = at least one result passes the relevance gate for `query`.
    `use_server=False`: the phone only (the re-probe of a store the server is refused by: no point asking it again).
    A phone that never answered gives kind "skipped" there (nothing is learned about the store)."""
    v = Verdict()
    items_by_path: dict[str, list[dict]] = {}
    dev_state, dev_error = "nojob", None
    if profile and device_fetch.supported(provider):
        try:
            items, dev_state, dev_error = await device_search_state(provider, profile, query)
            if items:
                items_by_path["device"] = items
        except Exception as e:  # noqa: BLE001
            dev_state = "timeout"
            log.info("device probe of %s failed: %s", provider["id"], type(e).__name__)
    if use_server and provider.get("search_url_template"):
        p = await markets.probe_server(provider, query, country, get_settings().discover_timeout_s)
        v.server_state, v.error = p.state, p.error
        if p.items:
            items_by_path["server"] = p.items
    elif "device" not in items_by_path:
        v.error = "no search url template and no device result" if use_server else dev_error or f"phone: {dev_state}"
    if not items_by_path:
        if v.server_state == "blocked" or dev_state == "blocked":
            v.kind = "blocked"
            v.error = v.error if v.server_state == "blocked" else f"phone: {dev_error or 'blocked'}"
        elif v.error == "ConnectError" or (dev_error and markets.is_dns_error(dev_error)):
            v.kind = "dead"  # the host does not resolve / refuses connections
        elif not use_server and dev_state in ("timeout", "nojob"):
            v.kind = "skipped"
        elif not use_server and dev_state == "error":
            v.kind = "error"
        else:
            v.kind = "empty" if (v.server_state == "empty" or dev_state == "empty") else "error"
        return v
    v.via = "both" if len(items_by_path) == 2 else next(iter(items_by_path))
    best = max(items_by_path.values(), key=len)
    v.titles = [str(i.get("title") or "") for i in best]
    v.items = len(best)
    v.products = len({str(i.get("url")) for i in best if i.get("url") and i.get("price") is not None})
    n_ok, v.relevance = markets.relevance_stats(v.titles, query)
    v.ok = n_ok > 0
    v.kind = "ok" if v.ok else "extractor"
    if not v.ok:
        v.error = "products found but none relevant"
    return v


async def probe_queries(provider: dict, country: str | None, profile: dict | None, queries: list[str], *,
                        use_server: bool = True) -> Verdict:
    """Probe with the store's canned queries (two, relevant to its category): stops at the first relevant result or
    at a blocked / unreachable store (more queries would not change that); "extractor" when products came back
    for a query but none was relevant (our extraction does not fit the store)."""
    last = Verdict()
    extractor: Verdict | None = None
    for q in queries[:2] or [markets.canned_query(country)]:
        last = await probe(provider, country, profile, q, use_server=use_server)
        if last.ok or last.kind in ("blocked", "dead"):
            return last
        if last.kind == "extractor":
            extractor = extractor or last
    return extractor or last


async def _apply_probe(provider: dict, row: dict, v: Verdict) -> dict | None:
    """Feed one probe into the health machine. A blocked store -> `blocked` (backoff), an unreachable one -> `dead`
    after ONBOARD_DEAD_AFTER_ERRORS tries, products-but-none-relevant on an unproven store -> `needs_extractor` in
    the notes and NOT promoted; the reason stays in `last_error` (GET /v1/admin/markets)."""
    unproven = row.get("status") in ("candidate", "testing")
    thin = (v.ok and v.via in ("device", "both") and v.products < markets.PROMOTE_MIN_PRODUCTS
            and row.get("status") in ("blocked", "dead"))
    if v.ok and not thin:
        outcome, hint = "ok", None
    elif thin:
        # the phone got through but fewer than 3 distinct priced product urls came back: our extraction does not fit
        # this store yet (a search page is not a product). Never promoted from that; the reason stays visible.
        outcome, hint = "extractor", None
        v.error = (f"phone loaded the store but only {v.products} priced product url(s) "
                   f"(need {markets.PROMOTE_MIN_PRODUCTS})")
    elif v.kind == "extractor" and unproven:
        outcome, hint = "extractor", None
    else:
        outcome, hint = "fail", v.kind if v.kind in ("blocked", "dead") else None
    return await markets.record_market_result(
        provider["id"], row["country"], outcome, items=v.items, relevance=v.relevance,
        error=v.error, via=v.via, hint=hint, products=v.products if v.ok else None)


async def online_device_profiles(limit: int = 40) -> dict[str, dict]:
    """country -> the profile of ONE user of that country whose phone is online (heartbeat within the window)."""
    s = get_settings()
    if not s.device_fetch:
        return {}
    cutoff = _iso(_now() - timedelta(seconds=s.device_fetch_online_s))
    try:
        rows = await db.select("profiles", filters={"device_fetch_enabled": eq(True), "device_seen_at": gte(cutoff)},
                               limit=limit)
    except Exception:  # noqa: BLE001
        return {}
    out: dict[str, dict] = {}
    for prof in rows:
        c = device_fetch.user_country(prof)
        if c and c not in out and device_fetch.device_available(prof):
            out[c] = prof
    return out


async def reprobe_device_market(provider: dict, row: dict, profile: dict) -> str | None:
    """One server-blocked / unproven market through a phone of its own country: BOTH canned category queries
    (phone only), every result judged and recorded with via='device'. Returns "ok" / "fail", or None when the phone
    never answered (nothing recorded)."""
    country = row["country"]
    queries = markets.canned_queries(country, markets.market_categories(row))[:2]
    cur, outcome = row, None
    for q in queries:
        v = await probe(provider, country, profile, q, use_server=False)
        if v.kind == "skipped":
            continue
        if not v.ok:
            v.via = "device"  # a failure of the phone path (403 on the phone too) belongs to the device counters
        rec = await _apply_probe(provider, cur, v)
        cur = rec or cur
        outcome = "ok" if v.ok and outcome != "fail" else ("fail" if not v.ok else outcome)
        if v.kind in ("blocked", "dead"):
            break  # a second query would not change that
    return outcome


# --------------------------------------------------------------------------- the job
async def onboard_country(country: str, ignore_budget: bool = False) -> dict:
    """Discover, register, probe and set up the stores of one country. Deduplicated per process; never raises.
    Only ONE onboarding run works at a time across the whole system (hermes_budget.onboarding_lock): others defer
    themselves 5 minutes (the country_onboarding row stays `pending`, markets_tick queues it again)."""
    country = cc(country)
    if country in _running:
        return {"country": country, "skipped": "already running"}
    if hermes_budget.kill_switch_on():
        return {"country": country, "skipped": "ONBOARD_COUNTRIES=false"}
    _running.add(country)
    try:
        async with hermes_budget.onboarding_lock() as got:
            if not got:
                await _set_onboarding(country, status="pending", next_refresh_at=_iso(_now() + DEFER),
                                      error="another onboarding run is active; deferred")
                return {"country": country, "skipped": "another onboarding run is active; deferred"}
            with hermes_budget.run(country, ignore_budget=ignore_budget) as r:
                return await _onboard(country, r, ignore_budget=ignore_budget)
    except Exception as e:  # noqa: BLE001 - background job: record, don't raise
        log.exception("onboarding %s failed", country)
        await _set_onboarding(country, status="failed", finished_at=_iso(), error=f"{type(e).__name__}: {e}"[:500],
                              next_refresh_at=None)  # unexpected crash: no automatic repeat
        return {"country": country, "status": "failed", "error": str(e)}
    finally:
        _running.discard(country)


async def _finish(country: str, status: str, *, error: str | None = None, retry: timedelta | None = None,
                  tokens: int = 0) -> dict:
    rows = await markets.country_rows(country)
    glob = await db.select("provider_markets", filters={"country": eq("*")}) if rows else []
    active = sum(1 for r in rows + glob if r.get("status") == "active")  # stores that serve this country
    prev = await db.select_one("country_onboarding", filters={"country": eq(country)}) or {}
    fin = repo._parse_ts(prev.get("finished_at"))
    carried = int(prev.get("tokens_used") or 0) if fin and _now() - fin < BUDGET_WINDOW else 0  # rolling window
    values = {"status": status, "stores_found": len(rows), "stores_active": active, "error": error,
              "next_refresh_at": _iso(_now() + retry) if retry is not None else None}
    if tokens > 0 or not carried:  # a run that spent nothing must not keep old spend inside the 24 h window
        values |= {"finished_at": _iso(), "tokens_used": max(tokens, 0) + carried}
    await _set_onboarding(country, **values)
    try:  # every store of this country gets a fresh agent doc (markets, languages, shipping, quirks)
        await provider_docs.refresh_all(sorted({r["provider_id"] for r in rows + glob}), force=True)
    except Exception:  # noqa: BLE001
        log.exception("provider docs refresh after onboarding failed")
    return {"country": country, **{k: values[k] for k in ("status", "stores_found", "stores_active", "error")}}


async def _onboard(country: str, run: hermes_budget.Run, ignore_budget: bool = False) -> dict:
    s = get_settings()
    used0 = await onboarding_tokens_24h()
    await hermes_budget.floor_to(used0)  # the shared counter never says less than the recorded history
    budget = s.onboard_daily_token_budget
    ob = await db.select_one("country_onboarding", filters={"country": eq(country)}) or {}
    prev_err = str(ob.get("error") or "")
    resume = "resumes later" in prev_err  # the previous run stopped early (cap / budget)
    m = ATTEMPT_RX.search(prev_err) if ob.get("status") != "done" else None
    attempt = (int(m.group(1)) if m else 0) + 1  # consecutive failed runs including this one
    await _set_onboarding(country, status="running", started_at=_iso(), error=None)

    async def fail(why: str, *, status: str = "failed") -> dict:
        """Hermes unusable / nothing came back: seed the well-known stores, retry later with a backoff."""
        seeded = await seed_fallback(country)
        log.warning("onboarding %s: %s (attempt %d); seeded %d known stores; retry in %s", country, why, attempt,
                    seeded, retry_delay(attempt))
        return await _finish(country, status, error=f"{why} (attempt {attempt})"[:500],
                             retry=next_retry(attempt), tokens=run.spent)

    async def stopped(why: str) -> dict:
        """Budget / cap / kill switch: stop right now, leave the rest as candidates, resume later."""
        log.warning("onboarding %s stopped: %s", country, why)
        await seed_fallback(country)
        return await _finish(country, "pending", retry=timedelta(hours=1), tokens=run.spent,
                             error=f"{why}; resumes later" if resume or run.calls else f"{why}; will retry")

    if s.hermes_mode != "http":
        return await fail("Hermes is not in http mode")
    if hermes_budget.kill_switch_on():
        return await stopped("ONBOARD_COUNTRIES=false (kill switch)")
    if not ignore_budget:
        st = await hermes_budget.state()
        need = hermes_budget.estimate("learn" if resume else "scout")
        if st["remaining"] < need:
            log.warning("onboarding %s: token budget exhausted: used %d of %d in the last 24h", country,
                        st["used"], budget)
            await seed_fallback(country)
            return await _finish(country, "pending", retry=timedelta(hours=1), error=(
                f"daily token budget exhausted (used {st['used']} of {budget} in the last 24h, "
                f"reserved {st['reserved']}); " + ("resumes later" if resume else "will retry")))
    inst = await agent_setup.latest_install()
    if not inst:
        return await fail("api-anything is not installed yet")

    # 1. discovery (skipped when the previous run stopped early and left stores to set up: resume, don't pay twice)
    hermes_failed: str | None = None
    if not resume:
        known = sorted({str(p["domain"]).removeprefix("www.") for p in await db.select("providers",
                                                                                      columns="domain")})
        run_id, t_run = await agent_setup._log_start("learn"), time.monotonic()
        try:
            async with hermes_budget.call("scout") as held:  # reserve first; real tokens are accounted after
                data, tokens, _ = await agent_setup._ask(
                    prompts.market_scout_prompt(country, country_name(country) or country, known,
                                                s.onboard_max_stores_listed,
                                                ", ".join(regions.affinity(country))),
                    timeout=s.setup_timeout_s, session=f"onboard-{country}")
                held.tokens = tokens
        except hermes_budget.BudgetExhausted as e:
            await agent_setup._log_end(run_id, "failed", error=f"onboard {country}: {e}", t0=t_run)
            return await stopped(str(e))
        except Exception as e:  # noqa: BLE001
            await agent_setup._log_end(run_id, "failed", error=f"onboard {country}: {e}", t0=t_run)
            hermes_failed = f"{type(e).__name__}: {e}"[:300]
        else:
            stores = parse_stores(data, country, s.onboard_max_stores_listed)
            await agent_setup._log_end(run_id, "completed", output={"onboard": country, "stores": len(stores)},
                                       tokens=tokens, t0=t_run)
            if stores:
                await register_stores(country, stores)
            else:
                hermes_failed = "Hermes returned no stores"
        if hermes_failed:
            seeded = await seed_fallback(country)
            log.warning("onboarding %s: %s; seeded %d known stores", country, hermes_failed, seeded)
            if not await markets.country_rows(country):
                return await fail(hermes_failed)

    # 2. probe cheaply (phone / server HTTP, 0 tokens); only stores that return products get Hermes setup.
    #    Work = markets not set up yet: never probed or due again (candidate), or probed fine and waiting (testing).
    query = markets.canned_query(country)  # used for the Hermes test run; probes use per-category queries
    profile = await device_profile(country)
    provs = {p["id"]: p for p in await db.select("providers", filters={"is_enabled": eq(True)})}
    now = _now()

    def pending(r: dict) -> bool:
        due = repo._parse_ts(r.get("next_check_at"))
        return (r.get("status") in ("candidate", "testing") and (provs.get(r["provider_id"]) or {}).get(
            "setup_status") == "pending" and (r["status"] == "testing" or not due or due <= now))

    candidates = [r for r in await markets.country_rows(country) if pending(r)]
    for r in candidates:
        if r.get("search_url_template") and r["provider_id"] in provs:
            provs[r["provider_id"]] = {**provs[r["provider_id"]], "search_url_template": r["search_url_template"]}
    work = [(provs[r["provider_id"]], r) for r in candidates[:MAX_PROBES_PER_RUN] if r["provider_id"] in provs]
    sem = asyncio.Semaphore(max(1, min(2, s.onboard_concurrency)))
    learned = 0
    stop_budget = False
    lock = asyncio.Lock()

    async def one(provider: dict, row: dict) -> None:
        nonlocal learned, stop_budget
        async with sem:
            if hermes_budget.kill_switch_on():
                stop_budget = True
                return
            v = await probe_queries(provider, country, profile,
                                    markets.canned_queries(country, markets.market_categories(row)))
            await _apply_probe(provider, row, v)
            if not (v.items and v.server_state != "blocked"):
                return  # nothing to set up: no products, or the server is blocked (the phone path is enough)
            async with lock:
                if learned >= s.onboard_max_stores_per_run:
                    return
                try:
                    await hermes_budget.check("learn")  # remaining budget AND per-run cap, before EVERY call
                except hermes_budget.BudgetExhausted:
                    stop_budget = True
                    return
                learned += 1
            status = await agent_setup.setup_provider(provider, inst, query=query, emit=log.info)
            if status == "deferred":  # the budget refused the learn / test call: stop, nothing is wrong with the store
                stop_budget = True
                return
            via = "both" if v.via in ("device", "both") else "server"
            if status == "active" and v.products >= markets.PROMOTE_MIN_PRODUCTS:
                await _promote(provider, row, "active", via)
            elif status == "active":  # too few real priced products: a search page never proves a store
                await _promote(provider, row, "testing", via)
            elif status == "partial":
                await _promote(provider, row, "testing", via)

    await asyncio.gather(*(one(p, r) for p, r in work), return_exceptions=True)

    left = [r for r in await markets.country_rows(country) if r.get('status') == 'testing'
            and (provs.get(r['provider_id']) or {}).get('setup_status') == 'pending']
    tokens = run.spent
    if hermes_failed:  # seed stores were probed, but Hermes has to be asked again later (backoff)
        return await _finish(country, "failed", error=f"{hermes_failed} (attempt {attempt})"[:500],
                             retry=next_retry(attempt), tokens=tokens)
    if stop_budget:
        why = run.stopped or "token budget reached"
        log.warning("onboarding %s: %s (run spent %d)", country, why, run.spent)
        return await _finish(country, "pending", error=f"{why}; resumes later", retry=timedelta(hours=1),
                             tokens=tokens)
    if left or len(candidates) > len(work) or learned >= s.onboard_max_stores_per_run:
        return await _finish(country, "pending", error="more stores to set up; resumes later",
                             retry=timedelta(minutes=10), tokens=tokens)
    return await _finish(country, "done", tokens=tokens)


# ---- one-time setup of a local store, asked by the first search that uses it
SETUP_ASK_TTL_S = 6 * 3600
_setup_asked: dict[str, float] = {}


async def request_store_setup(provider: dict, country: str) -> bool:
    """Queue `setup_local_store` ONCE for a local store without a verdict (`setup_status` pending). Needs the direct
    api-anything URL: without it a learned store would still cost an agent turn per search, so nothing is spent."""
    s = get_settings()
    pid = provider["id"]
    if not (s.api_anything_enabled and s.hermes_mode == "http" and markets.available()
            and not hermes_budget.kill_switch_on()) or provider.get("setup_status") not in (None, "pending"):
        return False
    if time.monotonic() - _setup_asked.get(pid, -1e9) < SETUP_ASK_TTL_S:
        return False
    _setup_asked[pid] = time.monotonic()
    from app.workers.queue import enqueue

    await enqueue("setup_local_store", _job_id=f"setup:{pid}", _defer_by=10, provider_id=pid, country=cc(country))
    return True


SETUP_TRIES = 3
_TRY = re.compile(r"^try (\d+)/")
_TRANSIENT = re.compile(r"time[d ]*\s?out|did not finish|connect|network|readerror|protocolerror|"
                        r"unavailable|temporar|name_not_resolved|getaddrinfo|\bdns\b|\b50[234]\b", re.IGNORECASE)


async def _setup_later(provider: dict, error: str) -> str:
    """No verdict on the store (timeout, connection error, job stopped): it stays `pending` and a later search asks
    again, SETUP_TRIES times in total. The count is in `setup_error` ("try 1/3: ...")."""
    m = _TRY.match(provider.get("setup_error") or "")
    n = int(m.group(1)) + 1 if m else 1
    status = "pending" if n < SETUP_TRIES else "failed"
    await db.update("providers", {"setup_status": status, "last_setup_at": _iso(),
                                  "setup_error": f"try {n}/{SETUP_TRIES}: {error}"[:1000]}, {"id": eq(provider["id"])})
    log.info("setup of %s: no verdict (%s), %s", provider["id"], error[:200], status)
    return status


async def setup_local_store(provider_id: str, country: str) -> str:
    """`_setup_store`, but a job that is stopped (timeout, worker restart) never leaves the store in `learning`, and
    a connection problem is not a verdict."""
    provider = await db.select_one("providers", filters={"id": eq(provider_id)})
    if not provider or provider.get("setup_status") not in (None, "pending"):
        return "skipped"
    try:
        status = await _setup_store(provider, country)
    except asyncio.CancelledError:
        await _setup_later(provider, "the setup job was stopped")
        raise
    except Exception as e:  # noqa: BLE001 - the direct API test raises when the API does not answer
        status, error = "failed", f"{type(e).__name__}: {e}"
    else:
        if status != "failed":
            return status
        error = str((await db.select_one("providers", filters={"id": eq(provider_id)}) or {}).get("setup_error") or "")
    return await _setup_later(provider, error) if _TRANSIENT.search(error) else status


async def _setup_store(provider: dict, country: str) -> str:
    """The one-time setup: learned already (only its test was missing) -> test it through the API (0 tokens); a store
    that refuses the server -> phone only, no Hermes; else Hermes learns search + product operations (inside the global
    token budget). Any verdict ends it: active / partial / blocked / failed stores are not set up again here."""
    provider_id = provider["id"]
    inst = await agent_setup.latest_install()
    if not inst:
        return "skipped"
    row = await db.select_one("provider_markets", filters={"provider_id": eq(provider_id), "country": eq(country)})
    categories_ = markets.market_categories(row) or categories.known_categories(provider.get("domain"))
    query = markets.canned_queries(country, categories_)[0]
    ops = await db.select("provider_operations", filters={"provider_id": eq(provider_id), "status": eq("active"),
                                                           "task_type": eq("discover")})
    if ops and provider.get("api_anything_site"):
        status = str((await agent_setup.test(provider, inst, query=query)).get("status"))
    else:
        template = (row or {}).get("search_url_template") or provider.get("search_url_template")
        probe = await markets.probe_server({**provider, "search_url_template": template}, query, country)
        if probe.state == "blocked":
            await db.update("providers", {"setup_status": "blocked", "last_setup_at": _iso(), "setup_error":
                            f"server check: {probe.error}; the user's phone loads this store"}, {"id": eq(provider_id)})
            return "blocked"
        if probe.state != "ok" and _TRANSIENT.search(probe.error or ""):
            return await _setup_later(provider, f"server check: {probe.error}")
        with hermes_budget.run(country):
            try:
                await hermes_budget.check("learn")
            except hermes_budget.BudgetExhausted as e:
                log.info("setup of %s deferred: %s", provider_id, e)
                return "deferred"
            status = await agent_setup.setup_provider(provider, inst, query=query, emit=log.info)
    if row and status in ("active", "partial"):
        via = "both" if row.get("via") in ("device", "both") else "server"
        await _promote(provider, row, "active" if status == "active" else "testing", via)
    return status


async def _promote(provider: dict, row: dict, status: str, via: str) -> None:
    """A Hermes / api-anything verdict (search op verified against our own validators) sets the market directly."""
    wait = markets.RECHECK_ACTIVE_S if status == "active" else markets.RECHECK_PROBATION_S
    await db.update("provider_markets", {
        "status": status, "via": via, "consecutive_fails": 0, "last_error": None, "last_ok_at": _iso(),
        "next_check_at": _iso(_now() + timedelta(seconds=wait))},
        {"provider_id": eq(provider["id"]), "country": eq(row["country"])})
    markets._cache.clear()


# --------------------------------------------------------------------------- self-healing cron
async def recheck_market(row: dict, provider: dict) -> str | None:
    """Re-probe one market through the cheapest working path with a canned query and record the result.
    Returns the outcome, or None when no path exists (the check is simply pushed back)."""
    country = None if row["country"] == "*" else row["country"]
    queries = markets.canned_queries(country, markets.market_categories(row))  # two, relevant to the category
    query = queries[0]
    s = get_settings()
    v: Verdict | None = None
    if s.api_anything_enabled and provider.get("api_anything_site") and provider.get("setup_status") in (
            "active", "partial"):
        spec = TaskSpec(task_type="discover", provider=provider, query=query, country=country,
                        session_key=f"markets:{provider['id']}")
        try:
            res = await api_anything.run(spec, timeout=s.discover_timeout_s)
            titles = [str(i.get("title") or "") for i in (res.data or {}).get("items") or []]
            n_ok, rate = markets.relevance_stats(titles, query)
            v = Verdict(ok=n_ok > 0, via="server", items=len(titles), relevance=rate, server_state="ok",
                        kind="ok" if n_ok else "extractor")
        except Exception as e:  # noqa: BLE001 - Unavailable / Blocked / timeouts: a failed check
            v = Verdict(error=f"{type(e).__name__}: {e}"[:200])
    if v is None and (row.get("search_url_template") or provider.get("search_url_template")):
        prov = {**provider, "search_url_template": row.get("search_url_template")
                or provider.get("search_url_template")}
        unproven = row.get("status") in ("blocked", "dead", "candidate", "testing")
        v = await probe_queries(prov, country, await device_profile(country)
                                if row.get("via") in ("device", "both") or (unproven and country) else None, queries)
    elif v is None and row.get("via") in ("device", "both"):
        prof = await device_profile(country)
        if prof:
            v = await probe_queries(provider, country, prof, queries)
    if v is None:
        await db.update("provider_markets", {"next_check_at": _iso(_now() + timedelta(
            seconds=markets.RECHECK_ACTIVE_S))}, {"provider_id": eq(row["provider_id"]),
                                                   "country": eq(row["country"])})
        return None
    await _apply_probe(provider, row, v)
    return "ok" if v.ok else "fail"


async def markets_tick() -> dict:
    """Cron (every 15 min): re-check due markets (a few per run), then resume / refresh due onboardings."""
    out = {"checked": 0, "ok": 0, "onboard_queued": 0, "foreign_locals": 0, "device_probed": 0, "device_ok": 0}
    if not markets.available():
        return out
    s = get_settings()
    try:  # a foreign store registered as a LOCAL one (kleinanzeigen_de for Morocco) is demoted / removed
        out["foreign_locals"] = len(await markets.audit_foreign_locals())
    except Exception:  # noqa: BLE001
        log.exception("market audit failed")
    try:  # server-blocked markets (HTTP 403 from the data-centre IP): the phone of a user of that country tries them
        for c, prof in list((await online_device_profiles()).items())[:3]:
            res = await markets.reprobe_via_device(c, limit=markets.DEVICE_REPROBE_BATCH, profile=prof)
            out["device_probed"] += res["probed"]
            out["device_ok"] += res["ok"]
    except Exception:  # noqa: BLE001
        log.exception("device re-probe failed")
    due = await markets.due_markets(s.markets_tick_batch * 3)
    provs = {p["id"]: p for p in await repo.providers()}
    for row in due:
        if out["checked"] >= s.markets_tick_batch:
            break
        prov = provs.get(row["provider_id"])
        if not prov:
            continue
        try:
            res = await recheck_market(row, prov)
        except Exception:  # noqa: BLE001
            log.exception("market recheck failed")
            continue
        out["checked"] += 1
        out["ok"] += int(res == "ok")
    if s.onboard_countries and s.hermes_mode == "http":
        try:
            rows = await db.select("country_onboarding", filters={"next_refresh_at": lt(_iso())})
        except Exception as e:  # noqa: BLE001
            markets._mark_down(e)
            rows = []
        for r in rows:
            if await request_onboarding(r["country"], force=False):
                out["onboard_queued"] += 1
    return out
