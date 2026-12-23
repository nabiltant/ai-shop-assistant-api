"""Self-learning store markets: which stores serve which country, and how healthy each one is.

`provider_markets` has one row per (store, country) - country is an ISO-2 code or "*" (served to every country).
`select_markets` turns those rows into the stores of one search; `record_market_result` feeds every real or
probed result back (counters, status transitions, exponential backoff). Everything here tolerates the tables
being missing (migration 20261220000000_provider_markets.sql not applied): the first PostgREST error is logged
once, the tables are not asked again for a while and callers fall back to app/core/regions.py.

Status machine (thresholds are module constants):
  candidate --1 ok--> testing --PROMOTE_SUCCESSES ok and avg_relevance >= PROMOTE_MIN_RELEVANCE--> active
  active --DEGRADE_AFTER fails in a row--> degraded --BLOCK_AFTER fails in a row--> blocked --DEAD_AFTER--> dead
  candidate / testing --EXPLORE_BLOCK_AFTER fails in a row--> blocked
  degraded --1 ok--> active        blocked / dead --1 ok--> degraded (probation)
  blocked / dead --1 ok through the user's phone with >= PROMOTE_MIN_PRODUCTS priced products--> testing
A market the SERVER cannot load (403 / bot check from the data-centre IP) is re-probed through a phone of that
country (`reprobe_via_device`, called by markets_tick and, for never-tried local stores, at the start of a search).
A failed check waits BACKOFF_BASE_S * 2^(fails-1) (max BACKOFF_MAX_S = 7 days) before the next one.
"""

import asyncio
import logging
import random
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import zip_longest
from urllib.parse import quote_plus, urlparse

import httpx

from app.config import get_settings
from app.core import categories, device_fetch, relevance
from app.core.executors import page_images
from app.core.http import client
from app.core.proxy import proxy_url
from app.core.regions import (
    BIG_LOCAL,
    GLOBAL,
    affinity,
    amazon_host,
    cc,
    classify,
    is_local_only,
    local_violation,
    pick_providers,
    shopping_region,
    store_home,
)
from app.db import repo
from app.db.postgrest import db, eq, in_, lt

log = logging.getLogger(__name__)

ACTIVE, DEGRADED, BLOCKED, DEAD, CANDIDATE, TESTING = "active", "degraded", "blocked", "dead", "candidate", "testing"

PROMOTE_SUCCESSES = 3
PROMOTE_MIN_RELEVANCE = 0.6
PROMOTE_MIN_PRODUCTS = 3  # distinct PRODUCT urls with a price a result must show before testing -> active
DEGRADE_AFTER = 3
BLOCK_AFTER = 6
EXPLORE_BLOCK_AFTER = 4
DEAD_AFTER = 20
BACKOFF_BASE_S = 15 * 60
BACKOFF_MAX_S = 7 * 24 * 3600
RECHECK_ACTIVE_S = 12 * 3600  # healthy stores are re-probed by the cron this often (real searches count too)
NEEDS_EXTRACTOR = "needs_extractor"  # in provider_markets.notes: products found, none relevant (extractor mismatch)
NEEDS_EXTRACTOR_S = 6 * 3600
RECHECK_PROBATION_S = 10 * 60  # candidate / testing stores: the next exploration slot may take them again
MIN_SELECTED = 3  # degraded stores (and active ones without a proven path) only fill up to this many stores
EMA = 0.3  # weight of the newest sample in avg_items / avg_relevance
MODE_ORDER = {"local": 0, "global": 1, "near": 2, "filler": 3}  # local -> global -> affinity -> filler

_down_until = 0.0  # tables missing / unreachable: don't ask again before this (monotonic)
_warned = False
_cache: dict[str, tuple[float, list[dict]]] = {}
CACHE_S = 30.0


def reset() -> None:
    """Forget cached rows and the 'tables missing' flag (tests, after the migration was applied)."""
    global _down_until, _warned
    _down_until, _warned = 0.0, False
    _cache.clear()


def enabled() -> bool:
    return get_settings().markets_enabled


def available() -> bool:
    return enabled() and time.monotonic() >= _down_until


def _mark_down(e: Exception) -> None:
    """The first PostgREST error is logged, then the tables are left alone for 5 minutes."""
    global _down_until, _warned
    _down_until = time.monotonic() + 300
    if not _warned:
        _warned = True
        log.warning("provider_markets unavailable (apply 20261220000000_provider_markets.sql?): %s; "
                    "falling back to the regions table", e)


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


# --------------------------------------------------------------------------- loading
async def load(country: str | None) -> list[dict] | None:
    """Market rows of this country plus the global ('*') ones. None when the table is unavailable."""
    if not available():
        return None
    key = cc(country) or ""
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < CACHE_S:
        return hit[1]
    try:
        rows = await db.select("provider_markets", filters={"country": in_([k for k in (key, GLOBAL) if k])})
    except Exception as e:  # noqa: BLE001 - missing table / RLS / network: the regions table takes over
        _mark_down(e)
        return None
    _cache[key] = (time.monotonic(), rows)
    return rows


def overlay(providers: list[dict], rows: list[dict] | None, country: str | None) -> list[dict]:
    """Providers with the market's `search_url_template` (the user's country row first, then '*') so stores
    that have no dedicated extractor can still be loaded by the phone's generic extractor."""
    if not rows:
        return providers
    best: dict[str, dict] = {}
    for r in rows:
        if r.get("search_url_template") and (r["provider_id"] not in best or cc(r.get("country")) == cc(country)):
            best[r["provider_id"]] = r
    return [{**p, "search_url_template": best[p["id"]]["search_url_template"]} if p["id"] in best else p
            for p in providers]


# --------------------------------------------------------------------------- selection
@dataclass
class Selection:
    providers: list[dict]
    explore: dict | None = None  # one candidate / testing store to probe in parallel (results never shown)
    rows: dict[str, dict] = field(default_factory=dict)  # provider_id -> market row that put it in the list
    explore_row: dict | None = None
    source: str = "regions"  # "markets" | "regions"


def _viable(row: dict, p: dict, device: bool) -> str | None:
    """'main' (a PRIMARY slot), 'filler' (only to reach MIN_SELECTED) or None (never for this search).

    Only PROVEN markets take primary slots: `active` with a working path (`via` != 'none'), or `blocked` / `dead`
    ones through a working phone path. `candidate` / `testing` markets are unproven: they are never selected here,
    only returned as the single exploration probe (`pick_explore`) until the health machine promotes them.
    Production bug: jumia_ma / marjane_ma (candidate) and electroplanet_ma (testing, HTTP 403) filled 3 of 5 slots,
    all failed and the search sat at 50% waiting for them."""
    if row.get("ships_to_country") is False or not p.get("is_enabled", True):
        return None
    status, via = row.get("status"), row.get("via") or "none"
    device_ok = device and via in ("device", "both")
    server_ok = not device_fetch.server_blocked(p) or via in ("server", "both")
    reachable = server_ok or (device and device_fetch.supported(p))
    if status in (BLOCKED, DEAD):
        return "main" if device_ok else None  # blocked for the server, the user's phone still loads it
    if status == ACTIVE:
        if via == "none":
            return "filler" if reachable else None  # no path proven yet: never a primary slot
        return "main" if reachable or device_ok else None
    if status == DEGRADED:
        return "filler" if (reachable or device_ok) and via != "none" else None
    return None  # candidate / testing: exploration only


def store_wait_budget(market: dict | None, device: bool = False) -> float:
    """`device`: the user's phone is loading this store now. Real pages of slow local shops take 8-15 s there, so the
    phone always gets the normal window (6 s cut Jumia / Decathlon off just before their products arrived).

    Seconds one store may hold a search: the normal window (STORE_WAIT_ACTIVE_S) for proven markets (and
    regions-table stores without a market row), STORE_WAIT_UNPROVEN_S (6 s) for degraded / unproven ones, so a failing
    store can never keep the progress at 50% "Comparing offers...". Call it per store task in the orchestrator."""
    s = get_settings()
    if not market or device:
        return s.store_wait_active_s
    status, via = market.get("status"), market.get("via") or "none"
    if status == ACTIVE and via != "none":
        return s.store_wait_active_s
    if status in (BLOCKED, DEAD) and via in ("device", "both"):
        return s.store_wait_active_s  # the phone path was proven
    return min(s.store_wait_unproven_s, s.store_wait_active_s)


def why_not_active(row: dict) -> str | None:
    """Plain-language reason a market is not a primary store (admin view). None for healthy active markets."""
    status, via = row.get("status"), row.get("via") or "none"
    notes = str(row.get("notes") or "")
    if row.get("ships_to_country") is False:
        return "does not ship to this country"
    if status == ACTIVE:
        return "active but no working path yet (via=none): filler only" if via == "none" else None
    parts = [f"status={status}"]
    if NEEDS_EXTRACTOR in notes:
        parts.append("needs_extractor: products found but none relevant, no extractor fits this store yet")
    if row.get("last_error"):
        parts.append(f"last_error: {row['last_error']}")
    if status in (CANDIDATE, TESTING):
        parts.append(f"needs {PROMOTE_SUCCESSES} relevant results to be promoted "
                     f"({int(row.get('success_count') or 0)} so far)")
    if row.get("next_check_at"):
        parts.append(f"next check {row['next_check_at']}")
    return "; ".join(parts)


async def record_timeout(provider_id: str, country: str, waited_s: float, via: str | None = None) -> dict | None:
    """A store task that hit its wait budget / crashed is a failed check: the health machine must learn from it."""
    return await record_market_result(provider_id, country, "fail", error=f"timeout after {waited_s:.0f}s", via=via)


def _order(row: dict, p: dict) -> tuple:
    return (row.get("priority") if row.get("priority") is not None else 100, p.get("priority") or 100, p["id"])


def row_violation(row: dict, provider: dict | None) -> str | None:
    """Why this market row breaks the LOCAL rule (None = fine): a `local` row of country X is only legal for a store
    whose home country is X or one of X's aliases (regions.local_violation); classifieds are home-only. Global ('*')
    and affinity (kind 'global') rows are not checked here."""
    country = row.get("country")
    if not provider or country in (None, "", GLOBAL) or row.get("kind") != "local":
        return None
    return local_violation(country, provider.get("domain"), provider.get("country"),
                           categories=market_categories(row))


async def audit_foreign_locals(fix: bool = True) -> list[dict]:
    """Find (and with `fix` repair) every `local` market row that breaks the LOCAL rule: a foreign store registered as
    a store of the user's country (production: kleinanzeigen_de / leboncoin_fr as local stores of Morocco). A
    non-classifieds store whose home country is one of the country's AFFINITY families is demoted to an affinity row
    (kind 'global', `[affinity]` in the notes, its provider gets its real country); anything else is deleted. Returns
    one dict per violation {provider_id, country, domain, home, reason, action}. Never raises; [] without tables."""
    if not available():
        return []
    try:
        rows = await db.select("provider_markets", filters={"kind": eq("local")})
        provs = {p["id"]: p for p in await db.select("providers", columns="id,domain,country")}
    except Exception as e:  # noqa: BLE001
        _mark_down(e)
        return []
    out: list[dict] = []
    for r in rows:
        p = provs.get(r["provider_id"])
        reason = row_violation(r, p)
        if not reason or not p:
            continue
        home = store_home(p.get("domain"))  # the domain says where it really lives (not the bad provider row)
        classifieds = is_local_only(p.get("domain"), market_categories(r))
        demote = bool(home and not classifieds and home in affinity(r["country"]))
        entry = {"provider_id": r["provider_id"], "country": r["country"], "domain": p.get("domain"),
                 "home": home, "reason": reason, "action": "demote" if demote else "delete"}
        out.append(entry)
        if not fix:
            continue
        try:
            keys = {"provider_id": eq(r["provider_id"]), "country": eq(r["country"])}
            if home and cc(p.get("country")) != home:
                await db.update("providers", {"country": home}, {"id": eq(p["id"])})  # it is a store of `home`
            if demote:
                notes = str(r.get("notes") or "")
                await db.update("provider_markets", {"kind": "global", "notes": (
                    f"{notes} [affinity] demoted from local: {reason}")[:300]}, keys)
            else:
                await db.delete("provider_markets", keys)
            log.warning("market audit: %s %s/%s: %s", entry["action"], r["provider_id"], r["country"], reason)
        except Exception as e:  # noqa: BLE001
            log.warning("market audit of %s/%s failed: %s", r["provider_id"], r["country"], e)
    if out and fix:
        _cache.clear()
    return out


# --- which failures say something about the store, and for how long. A search that found nothing relevant once (wrong
# words, wrong URL, a slow page) must not exclude a good store forever; a domain that does not exist may.
_DNS_ERROR = re.compile(r"name_not_resolved|connecterror|getaddrinfo|dns", re.IGNORECASE)
_REFUSED_ERROR = re.compile(r"blocked|bot check|http[_ ]40[13]", re.IGNORECASE)
RETRY_DNS_S = 30 * 24 * 3600
RETRY_REFUSED_S = 3 * 24 * 3600
RETRY_SOFT_S = 12 * 3600
DNS_CONFIRMATIONS = 3  # one phone without internet reports a DNS error too: pause long only after this many in a row
SOFT_FAILS = 4  # this many soft failures in a row: at most one retry every RETRY_SOFT_S
RETRY_SLOTS = 2  # unproven local stores of the right category that one search may give another chance


def is_dns_error(error: str | None) -> bool:
    return bool(_DNS_ERROR.search(error or ""))


def _cooling_down(row: dict, now: datetime) -> bool:
    """True while the last failure of this market still counts for the user's PHONE."""
    failed = repo._parse_ts(row.get("last_fail_at") or row.get("last_checked_at"))
    if not failed or not row.get("last_error"):
        return False
    age, error = (now - failed).total_seconds(), str(row["last_error"])
    if is_dns_error(error):
        confirmed = int(row.get("consecutive_fails") or 0) >= DNS_CONFIRMATIONS
        return age < (RETRY_DNS_S if confirmed else RETRY_SOFT_S)
    if device_untried(row) and (row.get("via") or "none") in ("none", "server"):
        return False  # only the server was refused; the phone is another visitor
    if _REFUSED_ERROR.search(error):
        return age < RETRY_REFUSED_S
    return int(row.get("consecutive_fails") or 0) >= SOFT_FAILS and age < RETRY_SOFT_S


def _worth_retry(row: dict, p: dict, accepts: tuple[str, ...], now: datetime) -> bool:
    """A local store that sells exactly this kind of product but is not proven: the user's phone tries it."""
    return bool(row.get("ships_to_country") is not False and p.get("is_enabled", True)
                and categories.store_fit(p, row, accepts) >= categories.MATCH
                and device_fetch.supported(p) and not _cooling_down(row, now))


def _pick_amazon(providers: list[dict], rows: dict[str, dict], country: str, language: str | None,
                 device: bool, now: datetime) -> dict | None:
    """The Amazon store that can work for this user: the country's own site / amazon.com before a regional one."""
    def usable(p: dict) -> bool:
        row = rows.get(p["id"]) or {}
        if not p.get("is_enabled", True) or row.get("ships_to_country") is False:
            return False
        if device:
            return not _cooling_down(row, now)
        return not device_fetch.server_blocked(p) and row.get("status") not in (BLOCKED, DEAD)

    pool = [p for p in providers if device_fetch.family_of(p) == "amazon" and usable(p)]
    glob = amazon_host(country, None, language)
    return min(pool, key=lambda p: (amazon_host(country, p.get("country"), language) != glob,
                                    p["id"] != "amazon_com", p.get("priority") or 100, p["id"]), default=None)


def _compose(primary: list[tuple], aff: list[tuple], last: list[tuple], retry: list[tuple], amazon: dict | None,
             rows: dict[str, dict], region: str, language: str | None, limit: int) -> list[tuple]:
    """Category-aware order of one search: local stores that sell the product, then the global ones (Amazon always
    among them, two slots are kept for them), then affinity stores and whatever is left."""
    local = [c for c in primary if c[2] == "local"]
    glob = [c for c in primary if c[2] == "global"]

    def is_amazon(c: tuple) -> bool:
        return device_fetch.family_of(c[0]) == "amazon"

    have = {c[0]["id"] for c in local}
    local += [c for c in retry if c[0]["id"] not in have]
    if not any(is_amazon(c) for c in local):
        if amazon and not any(is_amazon(c) for c in glob):
            glob.insert(0, (amazon, rows.get(amazon["id"]), "global"))
        glob.sort(key=lambda c: not is_amazon(c))  # stable
    if region in device_fetch.GOOGLE_FOREIGN_CURRENCY:  # its prices are not in the user's currency there
        glob.sort(key=lambda c: device_fetch.family_of(c[0]) == "google")
    keep = min(2, len(glob))
    first = local[:max(limit - keep, 1)]
    ordered = first + glob[:2] + aff[:1] + glob[2:] + local[len(first):] + aff[1:] + last
    out: list[tuple] = []
    seen: set[str] = set()
    for c in ordered:
        # two Amazon stores that load the same site for this user (amazon_fr -> amazon.com) are one store
        key = f"amazon:{amazon_host(region, c[0].get('country'), language)}" if is_amazon(c) else c[0]["id"]
        if key not in seen:
            seen.add(key)
            out.append(c)
    return out[:limit]


def pick_explore(providers_by_id: dict[str, dict], rows: list[dict], chosen: set[str], region: str,
                 device: bool, now: datetime, rng: random.Random,
                 accepts: tuple[str, ...] | None = None) -> tuple[dict, dict] | None:
    """The one candidate / testing market to probe on this search: due for a check, loadable somehow, and the
    least recently checked first (ties random), so every candidate of the country gets its turn."""
    pool = []
    for r in rows:
        p = providers_by_id.get(r["provider_id"])
        if not p or r["provider_id"] in chosen or r.get("status") not in (CANDIDATE, TESTING):
            continue
        if cc(r.get("country")) not in (region, "") and r.get("country") != GLOBAL:
            continue
        if r.get("ships_to_country") is False:
            continue
        if accepts and categories.store_fit(p, r, accepts) == categories.MISMATCH:
            continue  # a car site says nothing useful about a shoe search (and takes a phone slot)
        due = repo._parse_ts(r.get("next_check_at"))
        if due and due > now:
            continue
        loadable = (r.get("search_url_template") or p.get("search_url_template")
                    or (device and device_fetch.supported(p)) or p.get("setup_status") in ("active", "partial"))
        if loadable:
            pool.append((str(r.get("last_checked_at") or ""), rng.random(), p, r))
    if not pool:
        return None
    pool.sort(key=lambda x: (x[0], x[1]))
    return pool[0][2], pool[0][3]


def select_markets(providers: list[dict], rows: list[dict] | None, country: str | None, currency: str | None,
                   device_available: bool, limit: int, *, now: datetime | None = None,
                   rng: random.Random | None = None, language: str | None = None,
                   accepts: tuple[str, ...] | None = None) -> Selection:
    """The stores of one search, from the market rows of the user's country (see the README "Store tiers"):

    1. LOCAL: ACTIVE markets of the user's own country; GLOBAL: ACTIVE '*' markets (+ the `.com` Amazon store for
       countries without an Amazon site of their own). They are interleaved (local first) so both get slots;
       blocked / dead ones only when the user's phone can load them;
    2. AFFINITY (regions.AFFINITY: Morocco -> the French / Spanish / German stores): at most `limit // 3` slots,
       the rest only when local + global give fewer stores; with local markets one affinity store is kept;
    3. markets known NOT to ship to the user's country are skipped; degraded stores only fill up to MIN_SELECTED;
    4. at most one candidate / testing market is returned in `.explore` for the exploration slot.
    The result is ordered local -> global -> affinity -> filler.
    `accepts` (categories.product_accepts of the query; () = not known) turns the category rules on: stores that
    cannot sell the product are dropped (unless nothing would be left), local stores come first by how well they fit,
    up to RETRY_SLOTS unproven local specialists get another chance on the user's phone, and one Amazon store that can
    work is always included.
    Nothing usable in the table -> the legacy regions.pick_providers list (source == "regions")."""
    now = now or _now()
    legacy = pick_providers(categories.keep_fitting(providers, accepts), country, currency, limit, language=language)
    if not rows:
        return Selection(legacy)
    region = shopping_region(country, currency) or ""
    by_id = {p["id"]: p for p in providers}
    mine = [r for r in rows if r["provider_id"] in by_id and (cc(r.get("country")) == region and region
                                                               or r.get("country") == GLOBAL)
            and not row_violation(r, by_id[r["provider_id"]])]  # never a foreign store as a LOCAL one
    local_rows: dict[str, dict] = {}
    global_rows: dict[str, dict] = {}
    aff_rows: dict[str, dict] = {}  # stores of ANOTHER country registered for this one (amazon.fr for Morocco)
    for r in mine:
        pc = cc(by_id[r["provider_id"]].get("country"))
        if r.get("country") == GLOBAL:
            global_rows[r["provider_id"]] = r
        elif r.get("kind") == "global" and pc and pc != region:
            aff_rows[r["provider_id"]] = r
        else:
            local_rows[r["provider_id"]] = r
    for pid in list(global_rows):
        if pid in local_rows or pid in aff_rows:  # a store listed for the country AND globally counts as local
            del global_rows[pid]
    all_rows = {**global_rows, **aff_rows, **local_rows}

    def fits(p: dict, r: dict | None) -> bool:
        return categories.store_fit(p, r, accepts) != categories.MISMATCH

    def grade(rs: dict[str, dict], want: str) -> list[tuple[dict, dict]]:
        out = [(by_id[pid], r) for pid, r in rs.items()
               if _viable(r, by_id[pid], device_available) == want and fits(by_id[pid], r)]
        return sorted(out, key=lambda x: (categories.fit_rank(x[0], x[1], accepts), _order(x[1], x[0])))

    local_main, global_main, aff_main = grade(local_rows, "main"), grade(global_rows, "main"), grade(aff_rows, "main")
    filler = grade(local_rows, "filler") + grade(global_rows, "filler") + grade(aff_rows, "filler")

    # stores the tier table (regions.py) adds without a market row of this country: the `.com` Amazon store is
    # GLOBAL (a Moroccan user gets amazon.com), the affinity families' stores (amazon.fr ...) are AFFINITY
    used = {p["id"] for p, _ in local_main + global_main + aff_main}
    wide = pick_providers(providers, country, currency, max(len(providers), limit), language=language)
    extra_global, near_all = [], []
    for p in wide:
        if p["id"] in used or p["id"] in local_rows or p["id"] in global_rows or p["id"] in aff_rows:
            continue
        if not fits(p, None):
            continue
        kind = classify(p, country, currency, language, pool=providers)
        if kind == "global" and cc(p.get("country")):
            extra_global.append((p, None))
        elif kind == "affinity":
            near_all.append((p, None))
    near_all = aff_main + near_all
    near = near_all if not local_main else near_all[:1]
    # affinity stores whose shipping to this country is not CONFIRMED (market row ships_to_country is not true, or
    # no row at all) are fillers of last resort: they come after the local / global stores, never in reserved slots
    confirmed = [(p, r) for p, r in near if r and r.get("ships_to_country") is True]
    unconfirmed = [(p, r) for p, r in near if not (r and r.get("ships_to_country") is True)]
    global_all = global_main + extra_global

    primary: list[tuple[dict, dict | None, str]] = []
    for pair in zip_longest(local_main, global_all):
        for kind, item in zip(("local", "global"), pair, strict=True):
            if item is not None and not any(c[0]["id"] == item[0]["id"] for c in primary):
                primary.append((item[0], item[1], kind))
    aff = [(p, r, "near") for p, r in confirmed]
    last = [(p, r, "near") for p, r in unconfirmed]
    reserve = min(len(aff), limit // 3)
    if region in BIG_LOCAL:
        reserve = min(reserve, 1)
    take = max(limit - reserve, 0)
    if accepts is None:
        chosen = primary[:take] + aff + primary[take:] + last  # confirmed affinity fills the reserved slots
        chosen = chosen[:limit]
    else:
        retry = []
        if accepts and device_available:
            tried = {c[0]["id"] for c in primary}
            again = [(by_id[pid], r) for pid, r in local_rows.items()
                     if pid not in tried and _worth_retry(r, by_id[pid], accepts, now)]
            again.sort(key=lambda x: (categories.fit_rank(x[0], x[1], accepts), _order(x[1], x[0])))
            retry = [(p, r, "local") for p, r in again[:RETRY_SLOTS]]
        amazon = _pick_amazon(providers, all_rows, region, language, device_available, now)
        chosen = _compose(primary, aff, last, retry, amazon, all_rows, region, language, limit)
    for p, r in filler:
        if len(chosen) >= min(limit, MIN_SELECTED):
            break
        if not any(c[0]["id"] == p["id"] for c in chosen):
            chosen.append((p, r, "filler"))
    if not chosen:
        return Selection(legacy)
    chosen.sort(key=lambda c: MODE_ORDER[c[2]])  # stable: priority order inside a kind

    sel = Selection([c[0] for c in chosen], rows={c[0]["id"]: c[1] for c in chosen if c[1]}, source="markets")
    if get_settings().markets_explore:
        picked = pick_explore(by_id, mine, {p["id"] for p in sel.providers}, region, device_available,
                              now, rng or random.Random(), accepts)
        if picked:
            sel.explore, sel.explore_row = picked
    return sel


# --------------------------------------------------------------------------- results
def _ema(prev: float | None, new: float | None) -> float | None:
    if new is None:
        return prev
    return new if prev is None else round(float(prev) * (1 - EMA) + new * EMA, 4)


def backoff_s(consecutive_fails: int) -> int:
    return int(min(BACKOFF_BASE_S * 2 ** max(0, consecutive_fails - 1), BACKOFF_MAX_S))


def _paths(row: dict, via: str | None) -> tuple[str, ...]:
    """The path(s) a result belongs to: the reported `via`; unknown -> the paths the market already uses
    (a failure with no `via` means every available path failed)."""
    if via in ("device", "server"):
        return (via,)
    if via == "both":
        return ("device", "server")
    cur = row.get("via")
    return ("device", "server") if cur == "both" else (cur,) if cur in ("device", "server") else ("server",)


def _other_path_works(row: dict, failed: str) -> bool:
    """True when the OTHER path (device vs server) is known to deliver for this market. Uses the per-path
    counters when the columns exist (20261221000000_markets_paths.sql), else `via` + the success count."""
    other = "server" if failed == "device" else "device"
    if f"{other}_ok_count" in row:
        ok, bad = int(row.get(f"{other}_ok_count") or 0), int(row.get(f"{other}_fail_count") or 0)
        return ok > 0 and ok >= bad and (row.get("via") or "none") in (other, "both")
    return (row.get("via") or "none") in (other, "both") and int(row.get("success_count") or 0) > 0


def apply_result(row: dict, outcome: str, *, items: int = 0, relevance_score: float | None = None,
                 error: str | None = None, via: str | None = None, now: datetime | None = None,
                 hint: str | None = None, products: int | None = None) -> dict:
    """Column updates for one result (pure). `outcome`: "ok" (relevant products came back), "fail" (nothing
    usable), "neutral" (products came back but none fit this query: only the averages / check time move) or
    "extractor" (products come back for the canned queries but none is relevant: our extraction does not fit this
    store; `needs_extractor` goes into the notes, the status is NOT touched, so it is never promoted).
    `products` = how many DISTINCT product urls with a price the result showed (search pages never count): below
    PROMOTE_MIN_PRODUCTS a `testing` market is not promoted to `active` (None = not known, e.g. API-anything checks).
    `hint` refines a failure: "blocked" (403 / bot check: candidate / testing -> blocked at once, with backoff) or
    "dead" (ConnectError / DNS: dead after ONBOARD_DEAD_AFTER_ERRORS failures in a row)."""
    now = now or _now()
    status = row.get("status") or CANDIDATE
    u: dict = {"last_checked_at": _iso(now)}
    notes = str(row.get("notes") or "")
    if outcome == "extractor":
        u |= {"fail_count": int(row.get("fail_count") or 0) + 1, "last_fail_at": _iso(now),
              "last_error": (error or "products found but none relevant (needs_extractor)")[:500],
              "next_check_at": _iso(now + timedelta(seconds=NEEDS_EXTRACTOR_S)), "updated_at": _iso(now)}
        if NEEDS_EXTRACTOR not in notes:
            u["notes"] = f"{notes} [{NEEDS_EXTRACTOR}]".strip()[:300]
        return u
    if outcome == "neutral":
        # products came back but none matched this particular query: no verdict on the store, only the sample
        # (items == 0: the store itself said "no results" for this query)
        u |= {"avg_items": _ema(row.get("avg_items"), float(items) if items else None),
              "avg_relevance": _ema(row.get("avg_relevance"), relevance_score),
              "next_check_at": _iso(now + timedelta(seconds=RECHECK_PROBATION_S)), "updated_at": _iso(now)}
        return u
    paths = _paths(row, via)
    if outcome == "ok":
        succ = int(row.get("success_count") or 0) + 1
        u |= {"success_count": succ, "consecutive_fails": 0, "last_ok_at": _iso(now), "last_error": None,
              "avg_items": _ema(row.get("avg_items"), float(items)),
              "avg_relevance": _ema(row.get("avg_relevance"), relevance_score)}
        for p in paths:
            if f"{p}_ok_count" in row:
                u[f"{p}_ok_count"] = int(row.get(f"{p}_ok_count") or 0) + 1
        rel = u["avg_relevance"]
        if NEEDS_EXTRACTOR in notes:
            u["notes"] = notes.replace(f"[{NEEDS_EXTRACTOR}]", "").strip()
        if status == CANDIDATE:
            status = TESTING
        if (status == TESTING and succ >= PROMOTE_SUCCESSES and (rel or 0) >= PROMOTE_MIN_RELEVANCE
                and (products is None or products >= PROMOTE_MIN_PRODUCTS)):
            status = ACTIVE
        elif status == DEGRADED:
            status = ACTIVE
        elif status in (BLOCKED, DEAD):
            # the server was refused but the user's own phone loaded real products (>= PROMOTE_MIN_PRODUCTS distinct
            # priced urls): straight to `testing`, so the promotion machine (3 relevant results) takes over
            # (a thinner phone result moves nothing: a search page / one stray card is not a working store)
            if via in ("device", "both"):
                status = TESTING if (products or 0) >= PROMOTE_MIN_PRODUCTS else status
            else:
                status = DEGRADED
        cur = row.get("via") or "none"
        if via == "both":
            u["via"] = "both"
        elif via in ("device", "server") and cur != via:
            u["via"] = via if cur == "none" else "both"
        wait = RECHECK_ACTIVE_S if status == ACTIVE else RECHECK_PROBATION_S
    else:
        u |= {"fail_count": int(row.get("fail_count") or 0) + 1,
              "last_fail_at": _iso(now), "last_error": (error or "no relevant products")[:500]}
        for p in paths:
            if f"{p}_fail_count" in row:
                u[f"{p}_fail_count"] = int(row.get(f"{p}_fail_count") or 0) + 1
        if via in ("device", "server") and _other_path_works(row, via):
            # one path failed but the other one is known to work (AliExpress: the server gets nothing, the phone
            # loads it fine): the market is healthy. Only the per-path counter / last_error move.
            u["next_check_at"] = _iso(now + timedelta(seconds=RECHECK_ACTIVE_S))
            u["updated_at"] = _iso(now)
            u["status"] = status
            if status in (DEGRADED, BLOCKED, DEAD):
                u["status"], u["consecutive_fails"] = ACTIVE, 0
            return u
        cf = int(row.get("consecutive_fails") or 0) + 1
        u["consecutive_fails"] = cf
        if status == ACTIVE and cf >= DEGRADE_AFTER:
            status = DEGRADED
        elif status == DEGRADED and cf >= BLOCK_AFTER:
            status = BLOCKED
        elif status in (CANDIDATE, TESTING) and cf >= EXPLORE_BLOCK_AFTER:
            status = BLOCKED
        elif status == BLOCKED and cf >= DEAD_AFTER:
            status = DEAD
        if hint == "blocked" and status in (CANDIDATE, TESTING):
            status = BLOCKED  # 403 / bot check: the server is refused, retried later with the backoff below
        elif hint == "dead" and cf >= get_settings().onboard_dead_after_errors and status in (
                CANDIDATE, TESTING, DEGRADED, BLOCKED):
            status = DEAD  # the host does not resolve / refuses connections, several checks in a row
        wait = backoff_s(cf)
    u["status"] = status
    u["next_check_at"] = _iso(now + timedelta(seconds=wait))
    u["updated_at"] = _iso(now)
    return u


async def record_market_result(provider_id: str, country: str, outcome: str, items: int = 0,
                               relevance: float | None = None, error: str | None = None,
                               via: str | None = None, hint: str | None = None,
                               products: int | None = None) -> dict | None:
    """Update the market row of (store, country) after a search / probe. Returns the new row (None when there is
    no such row or the tables are unavailable). Never raises: health bookkeeping must not break a search.
    Read-modify-write without a lock: two results landing in the same millisecond may lose one count, which only
    delays a transition by a search."""
    if not available():
        return None
    try:
        row = await db.select_one("provider_markets", filters={"provider_id": eq(provider_id),
                                                               "country": eq(country)})
        if not row:
            return None
        values = apply_result(row, outcome, items=items, relevance_score=relevance, error=error, via=via,
                              hint=hint, products=products)
        await db.update("provider_markets", values, {"provider_id": eq(provider_id), "country": eq(country)})
        _cache.clear()
        if values.get("status", row.get("status")) != row.get("status"):
            log.info("market %s/%s: %s -> %s", provider_id, country, row.get("status"), values["status"])
            from app.core import provider_docs  # local import: the docs read the markets tables

            provider_docs.schedule(provider_id)  # a material change: the store's agent doc follows
        return {**row, **values}
    except Exception as e:  # noqa: BLE001
        _mark_down(e)
        return None


def relevance_stats(titles: list[str], query: str, *, mode: str | None = None, brands: list[str] | None = None,
                    must_have: list[str] | None = None) -> tuple[int, float | None]:
    """(how many titles pass the relevance gate, pass rate 0..1 or None without titles)."""
    if not titles:
        return 0, None
    ok = sum(1 for t in titles if relevance.judge(t or "", query, mode=mode, brands=brands, must_have=must_have).ok)
    return ok, round(ok / len(titles), 3)


# --------------------------------------------------------------------------- probing
CANNED = {"fr": "téléphone portable", "de": "Handy", "es": "teléfono móvil", "it": "telefono cellulare",
          "pt": "telemóvel", "nl": "telefoon"}


def canned_query(country: str | None) -> str:
    """A query every store sells something for, in the country's language."""
    return CANNED.get(device_fetch.COUNTRY_LANG.get(cc(country), "en"), "phone")


CATEGORY_QUERIES = {  # category keyword in the market notes / provider -> two canned queries (English; localized below)
    "electronic": ("smartphone", "laptop"), "phone": ("smartphone", "phone case"), "computer": ("laptop", "keyboard"),
    "appliance": ("microwave", "vacuum cleaner"), "home": ("pillow", "lamp"), "furniture": ("office chair", "desk"),
    "fashion": ("sneakers", "t-shirt"), "cloth": ("t-shirt", "jeans"), "shoe": ("sneakers", "sandals"),
    "beauty": ("perfume", "shampoo"), "health": ("vitamin", "thermometer"), "sport": ("football", "yoga mat"),
    "toy": ("lego", "puzzle"), "baby": ("baby stroller", "diaper"), "grocery": ("olive oil", "coffee"),
    "food": ("olive oil", "coffee"), "diy": ("drill", "screwdriver"), "tool": ("drill", "screwdriver"),
    "garden": ("garden hose", "lawn mower"), "auto": ("car battery", "engine oil"), "book": ("novel", "notebook"),
    "pet": ("dog food", "cat litter"), "gaming": ("gaming mouse", "controller"), "general": ("phone", "headphones"),
}
LOCAL_QUERIES = {"fr": {"smartphone": "smartphone", "laptop": "ordinateur portable", "phone": "téléphone portable",
                        "headphones": "écouteurs", "sneakers": "baskets", "pillow": "oreiller", "lamp": "lampe",
                        "perfume": "parfum", "shampoo": "shampooing", "football": "ballon de football",
                        "yoga mat": "tapis de yoga", "drill": "perceuse", "screwdriver": "tournevis",
                        "microwave": "micro-ondes", "vacuum cleaner": "aspirateur", "novel": "roman",
                        "sandals": "sandales", "desk": "bureau", "office chair": "chaise de bureau"},
                 "es": {"smartphone": "smartphone", "laptop": "portátil", "phone": "teléfono móvil",
                        "headphones": "auriculares"},
                 "de": {"smartphone": "Smartphone", "laptop": "Laptop", "phone": "Handy", "headphones": "Kopfhörer"}}


def canned_queries(country: str | None, categories: str | None = None) -> list[str]:
    """TWO canned queries for one store, relevant to its category ("electronics, home" -> smartphone, laptop) so a
    clothing shop is not judged on a phone query. Falls back to the generic phone + headphones pair."""
    text = (categories or "").lower()
    pair = next((q for key, q in CATEGORY_QUERIES.items() if key in text), CATEGORY_QUERIES["general"])
    loc = LOCAL_QUERIES.get(device_fetch.COUNTRY_LANG.get(cc(country), "en"), {})
    out = [loc.get(q, q) for q in pair]
    return out if out[0] != out[1] else out[:1] + [canned_query(country)]


def market_categories(row: dict | None) -> str:
    """The categories Hermes listed for the store (kept in the notes: 'onboarding MA [local]: electronics, home')."""
    notes = str((row or {}).get("notes") or "")
    if "]:" in notes:
        return notes.partition("]:")[2]
    # "onboarding MA: sports, fashion" (no [local] tag): the categories follow the first colon
    return notes.partition(":")[2] if notes.startswith("onboarding") else ""


@dataclass
class Probe:
    items: list[dict] = field(default_factory=list)
    state: str = "empty"  # ok | empty | blocked | error
    error: str | None = None

    @property
    def titles(self) -> list[str]:
        return [str(i.get("title") or "") for i in self.items]


# Search URLs that look right but are not: Decathlon answers `/search?Ntt=` with its HOME page (nothing relevant).
_BAD_TEMPLATES = ((re.compile(r"^(https?://(?:www\.)?decathlon\.ma)/search/?\?Ntt=\{q\}$", re.IGNORECASE),
                   r"\1/search/?query={q}"),)


def fix_template(template: str | None) -> str | None:
    """A stored search URL with the known mistakes corrected (no database change needed)."""
    for rx, good in _BAD_TEMPLATES:
        template = rx.sub(good, template) if template else template
    return template


def search_url(template: str | None, query: str) -> str | None:
    """The template with {q} filled in; only https/http URLs with a host."""
    template = fix_template(template)
    if not template or "{q}" not in template:
        return None
    url = template.replace("{q}", quote_plus(query.strip()[:120]))
    u = urlparse(url)
    return url if u.scheme in ("http", "https") and u.hostname else None


async def probe_server(provider: dict, query: str, country: str | None, timeout_s: float = 8.0) -> Probe:
    """Cheap server-side check: GET the store's search page (country proxy when configured) and read the
    products it declares (JSON-LD / og: meta). 0 tokens. Never raises; never tries to get around a block."""
    url = search_url(provider.get("search_url_template"), query)
    if not url:
        return Probe(state="error", error="no search url template")
    proxy = proxy_url(country, f"probe:{provider['id']}")
    try:
        kw = {"headers": page_images.HEADERS, "follow_redirects": True,
              "timeout": httpx.Timeout(timeout_s, connect=4.0)}
        if proxy:
            async with httpx.AsyncClient(proxy=proxy, **kw) as c:
                r = await c.get(url)
        else:
            r = await client("market_probe", **kw).get(url)
    except httpx.HTTPError as e:
        return Probe(state="error", error=type(e).__name__)
    page, final = r.text[: page_images.MAX_BYTES], str(r.url)
    if r.status_code in (401, 403, 429) or page_images.bot_check(page, final):
        return Probe(state="blocked", error=f"HTTP {r.status_code}" if r.status_code >= 400 else "bot check")
    if r.status_code >= 400:
        return Probe(state="error", error=f"HTTP {r.status_code}")
    host = (urlparse(final).hostname or "").lower()
    items = []
    for raw in await asyncio.to_thread(device_fetch.parse_html, page, final, url):  # CPU-bound: off the loop
        it = device_fetch.clean_item(raw, base=final, allowed_host=host, page_currency=None,
                                     page_currency_source=None, search_url=url)
        if it:
            items.append(it)
    return Probe(items=items, state="ok" if items else "empty")


# --------------------------------------------------------------------------- device re-probe
DEVICE_REPROBE_STATUSES = (BLOCKED, DEAD, CANDIDATE, TESTING)
DEVICE_REPROBE_BATCH = 6
DEVICE_PROBE_CONCURRENCY = 3


def device_counts(row: dict) -> tuple[int, int]:
    """(device_ok_count, device_fail_count) of a market row (0, 0 when the per-path columns do not exist)."""
    return int(row.get("device_ok_count") or 0), int(row.get("device_fail_count") or 0)


def device_untried(row: dict) -> bool:
    return sum(device_counts(row)) == 0


DEVICE_RETRY_S = 20 * 60  # a phone may retry this soon while it failed fewer than DEVICE_FAILS_BACKOFF times
DEVICE_FAILS_BACKOFF = 4


def _device_due(row: dict, now: datetime) -> bool:
    """Is this market due for a PHONE try? The server's backoff (`next_check_at`, pushed to tomorrow by HTTP 403s from
    the data-centre IP) says nothing about the phone: until the phone itself failed DEVICE_FAILS_BACKOFF times in a
    row-ish, it may try again every DEVICE_RETRY_S. Production bug: Jumia / Avito / Zara / Decathlon loaded on the
    phone but the first (generic-extractor) verdict pushed the next try to the next day, so Morocco stayed eBay-only."""
    if is_dns_error(row.get("last_error")) and _cooling_down(row, now):
        return False  # the domain does not exist: no phone can load it
    if device_counts(row)[1] < DEVICE_FAILS_BACKOFF:
        last = repo._parse_ts(row.get("last_checked_at"))
        return not last or (now - last).total_seconds() >= DEVICE_RETRY_S
    due = repo._parse_ts(row.get("next_check_at"))
    return not (due and due > now)


def device_reprobe_targets(rows: list[dict], providers: dict[str, dict], country: str, now: datetime, *,
                           only_untried: bool = False, exclude: set[str] | frozenset[str] = frozenset(),
                           limit: int = DEVICE_REPROBE_BATCH,
                           accepts: tuple[str, ...] | None = None) -> list[tuple[dict, dict]]:
    """(provider, market row) pairs of the user's own country the SERVER cannot judge (blocked / dead / not yet
    proven) and that are due: they are worth a try through a phone of that country. A market already proven on a
    phone (`via` device / both, active / degraded) is left to the normal health machine, a store the phone has no
    job for is skipped.
    Never-tried-on-a-phone markets first, then the least recently checked. `only_untried`: the opportunistic
    start-of-search probe (device_ok_count + device_fail_count == 0)."""
    c = cc(country)
    out = []
    for r in rows:
        p = providers.get(r.get("provider_id"))
        if not p or r["provider_id"] in exclude or cc(r.get("country")) != c or r.get("country") == GLOBAL:
            continue
        if r.get("status") not in DEVICE_REPROBE_STATUSES or r.get("ships_to_country") is False:
            continue
        proven_on_phone = r.get("via") in ("device", "both") and r.get("status") not in (BLOCKED, DEAD, TESTING)
        if not p.get("is_enabled", True) or proven_on_phone:
            continue
        if only_untried and not device_untried(r):
            continue
        if accepts and categories.store_fit(p, r, accepts) == categories.MISMATCH:
            continue
        if not _device_due(r, now):
            continue
        prov = {**p, "search_url_template": r.get("search_url_template") or p.get("search_url_template")}
        if not device_fetch.supported(prov):
            continue
        out.append((not device_untried(r), str(r.get("last_checked_at") or ""), prov, r))
    out.sort(key=lambda x: (x[0], x[1]))
    return [(p, r) for _, _, p, r in out[:limit]]


async def reprobe_via_device(country: str | None, *, limit: int = DEVICE_REPROBE_BATCH,
                             profile: dict | None = None, rows: list[dict] | None = None) -> dict:
    """Re-probe the markets of `country` that the server cannot load, through the phone of a user OF THAT COUNTRY that
    is online (never a phone of another country: the page would be localized / blocked for the wrong place).

    Per market: two `search` jobs with the store's canned category queries; each result is judged (>= 3 distinct
    priced product urls + relevance) and recorded per path (`via='device'`). Success: via=device, blocked / dead ->
    testing (-> active after PROMOTE_SUCCESSES relevant results); 403 / bot check on the phone too: stays `blocked`
    with the exponential backoff; a phone that never answered is not recorded at all. Returns
    {"country", "probed", "ok", "skipped"}. Never raises."""
    from app.agent import onboard  # local import: onboard imports this module

    out = {"country": cc(country), "probed": 0, "ok": 0, "skipped": 0}
    try:
        c = cc(country)
        if not available() or not c or c == GLOBAL:
            return out
        profile = profile or await onboard.device_profile(c)
        if not profile or not device_fetch.device_available(profile) or device_fetch.user_country(profile) != c:
            return out  # no phone of this country online
        rows = rows if rows is not None else await country_rows(c)
        provs = {p["id"]: p for p in await repo.providers()}
        targets = device_reprobe_targets(rows, provs, c, _now(), limit=limit)
        sem = asyncio.Semaphore(DEVICE_PROBE_CONCURRENCY)

        async def one(prov: dict, row: dict) -> None:
            async with sem:
                res = await onboard.reprobe_device_market(prov, row, profile)
            out["probed"] += int(res is not None)
            out["ok"] += int(res == "ok")
            out["skipped"] += int(res is None)

        await asyncio.gather(*(one(p, r) for p, r in targets), return_exceptions=True)
    except Exception:  # noqa: BLE001 - background bookkeeping
        log.exception("device re-probe of %s failed", country)
    return out


HEARTBEAT_PROBE_EVERY_S = 10 * 60
_hb_last: dict[str, float] = {}
_hb_running: set[str] = set()


async def reprobe_on_heartbeat(profile: dict) -> dict | None:
    """The phone of a user just reported online: re-probe the due local markets of ITS country right now (at most one
    run per country every HEARTBEAT_PROBE_EVERY_S, one at a time). The 15-minute cron only sees phones that happen to
    be online at that very minute, so on a quiet system the local stores of a country would never be tried."""
    import time

    c = cc((profile or {}).get("country"))
    if not c or c == GLOBAL or c in _hb_running or not available():
        return None
    now = time.monotonic()
    if now - _hb_last.get(c, -1e9) < HEARTBEAT_PROBE_EVERY_S:
        return None
    _hb_last[c] = now
    _hb_running.add(c)
    try:
        return await reprobe_via_device(c, profile=profile)
    except Exception:  # noqa: BLE001 - background bookkeeping
        log.exception("heartbeat re-probe of %s failed", c)
        return None
    finally:
        _hb_running.discard(c)


# --------------------------------------------------------------------------- scheduling
async def due_markets(limit: int) -> list[dict]:
    """Markets whose next_check_at passed (oldest first); [] when the table is unavailable."""
    if not available():
        return []
    try:
        rows = await db.select("provider_markets", filters={"next_check_at": lt(_iso(_now()))},
                               order="next_check_at.asc", limit=limit)
    except Exception as e:  # noqa: BLE001
        _mark_down(e)
        return []
    return rows


async def country_rows(country: str) -> list[dict]:
    """Every market row of one country (uncached, for onboarding / admin); [] when unavailable."""
    if not available():
        return []
    try:
        return await db.select("provider_markets", filters={"country": eq(cc(country))}, order="priority.asc")
    except Exception as e:  # noqa: BLE001
        _mark_down(e)
        return []
