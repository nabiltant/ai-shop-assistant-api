"""Per-store documentation for agents (Hermes, api-anything, any agent that talks to a store).

One row per provider in `provider_docs` (migration 20261222000000_shipping_docs.sql): `markdown` is what an agent
reads, `data` the same facts as JSON. Everything is generated from live state, never typed by hand:

  - the provider row (domain, country, setup status / error, api-anything site) and its operations;
  - every market (store x country): kind local | global, status, path (device | server | both), search URL
    template, shipping verdict, health averages, last error, and the tier it plays for that country;
  - what the phones really got (device_fetch_jobs): languages / currencies / item counts per country;
  - shipping coverage (offers.ships_to: how many listings ship to which country);
  - static quirks per store family (bot checks, consent pages) + the quirks the logs showed (last errors).

`refresh(provider_id)` rebuilds and saves one doc; it is called after onboarding, probes, setup / test runs and
whenever a market changes status. `hermes_notes()` returns a SHORT version for the agent prompts (learn / test).
Every function tolerates the table (or a column) being missing: documentation never breaks a search.
"""

import asyncio
import logging
import time
from collections import Counter
from datetime import UTC, datetime

from app.agent.safe_text import one_line, safe_url
from app.config import get_settings
from app.core import device_fetch
from app.core.regions import AFFINITY, cc
from app.db.postgrest import db, eq, in_

log = logging.getLogger(__name__)

FAMILY_QUIRKS = {
    "amazon": "Robot-check / captcha pages ('Enter the characters you see') for the server; the user's phone loads "
              "it fine. Search language and currency come from `language=` and the `i18n-prefs` cookie; delivery "
              "country from `sp-cdn`. Amazon says 'cannot be shipped to your selected delivery location' for "
              "items that don't ship.",
    "aliexpress": "Server requests hit the punish / slide-to-verify page: load it through the user's phone. Prices "
                  "follow the `aep_usuc_f` cookie (country, currency); the page's own currency is reported, never "
                  "assumed.",
    "ebay": "Search cards show 'Does not ship to <country>' / delivery cost for the visitor's location. The site "
            "(ebay.com global, ebay.fr, ...) is chosen per user country; foreign listings are converted by eBay.",
    "google": "Consent pages (consent.google.com) block the first load in the EU; the shopping cards carry prices "
              "only in some countries and link through google.com/url redirects (the real merchant URL is decoded "
              "into `merchant_url`). A market with items but no prices is demoted automatically.",
    "walmart": "US only; px-captcha for the server.", "bestbuy": "US only; country splash skipped with intl=nosplash.",
    "steam": "Games only: not a physical-product store.", "generic": "Read through JSON-LD / embedded state / "
    "heuristic cards by the generic extractor: the search URL template must work in a normal browser.",
}


SERVER_REFUSED = "The server is refused by this store: use the user's phone (device path) or skip it."


def _iso() -> str:
    return datetime.now(UTC).isoformat()


async def _safe(coro, default):
    try:
        return await coro
    except Exception as e:  # noqa: BLE001 - a missing table / column must never break the caller
        log.debug("provider_docs query failed: %s", e)
        return default


def _tier(provider: dict, market: dict) -> str:
    """The tier this store plays for the market's country."""
    if market.get("country") == "*" or not cc(provider.get("country")):
        return "global"
    if cc(provider.get("country")) == cc(market.get("country")):
        return "local"
    return "affinity" if cc(provider.get("country")) in AFFINITY.get(cc(market.get("country")), []) else "other"


async def collect(provider_id: str) -> dict | None:
    """Everything the doc is made of (None for an unknown provider)."""
    prov = await _safe(db.select_one("providers", filters={"id": eq(provider_id)}), None)
    if not prov:
        return None
    markets = await _safe(db.select("provider_markets", filters={"provider_id": eq(provider_id)},
                                    order="country.asc"), [])
    ops = await _safe(db.select("provider_operations", filters={"provider_id": eq(provider_id)}), [])
    jobs = await _safe(db.select(
        "device_fetch_jobs", columns="country,language,page_language,page_currency,status,item_count,error,extractor",
        filters={"provider_id": eq(provider_id)}, order="created_at.desc", limit=300), [])
    offers = await _safe(db.select("offers", columns="ships_to", filters={"provider_id": eq(provider_id)},
                                   order="last_checked_at.desc", limit=400), [])
    fam = device_fetch.family_of(prov)
    stats: dict[str, dict] = {}
    for j in jobs:
        c = j.get("country") or "?"
        st = stats.setdefault(c, {"jobs": 0, "done": 0, "failed": 0, "items": 0, "languages": Counter(),
                                  "currencies": Counter(), "errors": Counter()})
        st["jobs"] += 1
        st["done"] += int(j.get("status") == "done")
        st["failed"] += int(j.get("status") == "failed")
        st["items"] += int(j.get("item_count") or 0)
        for key, bucket in (("page_language", "languages"), ("page_currency", "currencies")):
            if j.get(key):
                st[bucket][str(j[key])] += 1
        if j.get("error"):
            st["errors"][str(j["error"])[:80]] += 1
    shipping: dict[str, dict] = {}
    for o in offers:
        for c, v in (o.get("ships_to") or {}).items() if isinstance(o.get("ships_to"), dict) else []:
            ok = v.get("ok") if isinstance(v, dict) else v
            if isinstance(ok, bool):
                s = shipping.setdefault(c, {"ships": 0, "does_not_ship": 0})
                s["ships" if ok else "does_not_ship"] += 1
    return {"provider": prov, "family": fam, "markets": markets, "operations": ops, "stats": stats,
            "shipping": shipping}


def build(c: dict) -> tuple[str, dict]:
    """(markdown, data) from `collect()` output. Pure."""
    p = c["provider"]
    fam = c["family"]
    on_phone = bool(fam and device_fetch.supported(p))
    ext = device_fetch.SEARCH_EXTRACTOR.get(fam or "", None)
    ops = [{"task_type": o.get("task_type"), "operation": o.get("operation"), "status": o.get("status"),
            "max_tier": o.get("max_tier")} for o in c["operations"]]
    markets = []
    for m in c["markets"]:
        markets.append({
            "country": m.get("country"), "kind": m.get("kind"), "tier": _tier(p, m), "status": m.get("status"),
            "via": m.get("via"), "ships_to_country": m.get("ships_to_country"),
            "search_url_template": m.get("search_url_template"), "avg_items": m.get("avg_items"),
            "avg_relevance": m.get("avg_relevance"), "success": m.get("success_count"), "fails": m.get("fail_count"),
            "last_ok_at": m.get("last_ok_at"), "last_error": m.get("last_error"), "notes": m.get("notes")})
    served = {k: {"jobs": v["jobs"], "done": v["done"], "failed": v["failed"], "items": v["items"],
                  "languages": dict(v["languages"]), "currencies": dict(v["currencies"]),
                  "errors": dict(v["errors"].most_common(3))} for k, v in c["stats"].items()}
    quirks = [FAMILY_QUIRKS[fam]] if fam in FAMILY_QUIRKS else []
    if p.get("setup_error"):
        quirks.append(f"Setup error: {str(p['setup_error'])[:300]}")
    if p.get("setup_status") in ("blocked", "failed"):
        quirks.append(SERVER_REFUSED)
    for m in markets:
        if m["last_error"] and m["status"] in ("degraded", "blocked", "dead"):
            quirks.append(f"{m['country']}: last error '{str(m['last_error'])[:160]}' ({m['status']})")
    data = {
        "id": p["id"], "name": p.get("name"), "domain": p.get("domain"), "country": p.get("country"),
        "family": fam, "setup_status": p.get("setup_status"), "enabled": p.get("is_enabled", True),
        "needs_proxy": p.get("needs_proxy"), "api_anything_site": p.get("api_anything_site"),
        "loads": {"phone": on_phone, "phone_extractor": ext if on_phone else None,
                  "server": not device_fetch.server_blocked(p) and bool(p.get("api_anything_site")
                                                                         or p.get("search_url_template"))},
        "markets": markets, "served": served, "shipping": c["shipping"], "operations": ops, "quirks": quirks,
        "generated_at": _iso(),
    }
    return render(data), data


def render(d: dict) -> str:
    lines = [f"# {d['name'] or d['id']} (`{d['id']}`)", "",
             f"- Domain: `{d['domain']}`; store country: {d['country'] or 'global (any country)'}; "
             f"family: {d['family'] or 'none'}",
             f"- Setup: **{d['setup_status']}**" + ("" if d["enabled"] else " (DISABLED)")
             + (f"; api-anything site `{d['api_anything_site']}`" if d["api_anything_site"] else ""),
             "- How it loads: " + ", ".join(x for x in (
                 f"the user's phone (extractor `{d['loads']['phone_extractor']}`)" if d["loads"]["phone"] else "",
                 "the server (api-anything / HTTP)" if d["loads"]["server"] else "") if x) or "- How it loads: unknown"]
    if lines[-1] == "- How it loads: ":
        lines[-1] = "- How it loads: not at all right now"
    lines += ["", "## Markets (which country this store serves, and how it performs)", ""]
    if d["markets"]:
        lines += ["| country | kind | tier | status | path | ships | avg items | relevance | last error |",
                  "|---|---|---|---|---|---|---|---|---|"]
        for m in d["markets"]:
            lines.append(f"| {m['country']} | {m['kind']} | {m['tier']} | {m['status']} | {m['via']} | "
                         f"{m['ships_to_country'] if m['ships_to_country'] is not None else '?'} | "
                         f"{m['avg_items'] if m['avg_items'] is not None else '-'} | "
                         f"{m['avg_relevance'] if m['avg_relevance'] is not None else '-'} | "
                         f"{str(m['last_error'] or '')[:60]} |")
        tpl = [m for m in d["markets"] if m["search_url_template"]]
        if tpl:
            lines += ["", "Search URL templates (`{q}` = the URL-encoded search words):", ""]
            lines += [f"- {m['country']}: `{m['search_url_template']}`" for m in tpl]
    else:
        lines.append("No market rows yet (not onboarded for any country).")
    if d["served"]:
        lines += ["", "## What the users' phones really got", ""]
        for c, v in sorted(d["served"].items()):
            lines.append(f"- {c}: {v['done']}/{v['jobs']} jobs ok, {v['items']} items; languages "
                         f"{v['languages'] or '?'}; currencies {v['currencies'] or '?'}"
                         + (f"; errors {v['errors']}" if v["errors"] else ""))
    if d["shipping"]:
        lines += ["", "## Shipping coverage (listings seen by phones of each country)", ""]
        lines += [f"- {c}: {v['ships']} ship, {v['does_not_ship']} do not ship"
                  for c, v in sorted(d["shipping"].items())]
    if d["operations"]:
        lines += ["", "## api-anything operations", ""]
        lines += [f"- {o['task_type']}: `{o['operation']}` ({o['status']}, max tier {o['max_tier']})"
                  for o in d["operations"]]
        lines.append("Call: `api-anything call <site> <operation> <arg>=<value> --max-tier <n>`")
    if d["quirks"]:
        lines += ["", "## Known quirks", ""] + [f"- {q}" for q in d["quirks"]]
    lines += ["", f"_Generated {d['generated_at']} from live state; do not edit._"]
    return "\n".join(lines)


async def save(provider_id: str) -> dict | None:
    """Rebuild and store one doc. Returns the stored row (None when the provider / table is missing)."""
    c = await collect(provider_id)
    if not c:
        return None
    md, data = build(c)
    row = {"provider_id": provider_id, "markdown": md, "data": data, "updated_at": _iso()}
    try:
        await db.insert("provider_docs", row, upsert=True, on_conflict="provider_id", returning=False)
    except Exception as e:  # noqa: BLE001
        log.debug("provider_docs save skipped (%s)", e)
    return row


_last: dict[str, float] = {}
_tasks: set[asyncio.Task] = set()
MIN_INTERVAL_S = 60.0


async def refresh(provider_id: str, *, force: bool = False) -> dict | None:
    """`save` with a per-provider debounce (a doc is rebuilt at most once a minute unless forced). Never raises."""
    if not get_settings().provider_docs_enabled:
        return None
    now = time.monotonic()
    if not force and now - _last.get(provider_id, -1e9) < MIN_INTERVAL_S:
        return None
    _last[provider_id] = now
    try:
        return await save(provider_id)
    except Exception:  # noqa: BLE001
        log.exception("provider doc refresh failed for %s", provider_id)
        return None


def schedule(provider_id: str) -> None:
    """Fire-and-forget `refresh` (needs a running loop; silently does nothing otherwise)."""
    if not get_settings().provider_docs_enabled:
        return
    try:
        t = asyncio.get_running_loop().create_task(refresh(provider_id))
    except RuntimeError:
        return
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


async def refresh_all(provider_ids: list[str] | None = None, *, force: bool = True) -> int:
    ids = provider_ids
    if ids is None:
        ids = [p["id"] for p in await _safe(db.select("providers", columns="id"), [])]
    n = 0
    for pid in ids:
        n += bool(await refresh(pid, force=force))
    return n


async def get(provider_id: str) -> dict | None:
    """The stored doc, building (and storing) it when missing."""
    row = await _safe(db.select_one("provider_docs", filters={"provider_id": eq(provider_id)}), None)
    return row or await save(provider_id)


async def index() -> list[dict]:
    """One line per doc: id, name, status, countries, updated_at."""
    rows = await _safe(db.select("provider_docs", columns="provider_id,data,updated_at"), [])
    out = []
    for r in rows:
        d = r.get("data") or {}
        out.append({"id": r["provider_id"], "name": d.get("name"), "domain": d.get("domain"),
                    "setup_status": d.get("setup_status"),
                    "countries": sorted({m["country"] for m in d.get("markets", [])
                                         if m.get("status") in ("active", "testing", "degraded")}),
                    "updated_at": r.get("updated_at")})
    return sorted(out, key=lambda x: x["id"])


def _template(url: str) -> str | None:
    """A search URL pattern that is safe in a prompt (`{q}` kept), or None."""
    clean = safe_url(url.replace("{q}", "QUERYWORDS"))
    return clean.replace("QUERYWORDS", "{q}") if clean else None


def short(d: dict) -> str:
    """3-6 lines about one store for a Hermes prompt. Hermes has tools: the error texts (setup error, last error) can
    hold words of a shop page or of a phone, so they stay in the admin document and only our own quirks are given."""
    active = [m["country"] for m in d.get("markets", []) if m.get("status") == "active"]
    bad = [f"{m['country']}:{m['status']}" for m in d.get("markets", [])
           if m.get("status") in ("degraded", "blocked", "dead")]
    bits = [f"- {one_line(d.get('name') or d['id'], 80)} ({one_line(d.get('domain'), 200)}): "
            f"setup {d.get('setup_status')}; "
            f"active in {', '.join(active) or 'no country yet'}" + (f"; problems {', '.join(bad)}" if bad else "")]
    loads = d.get("loads") or {}
    bits.append("  loads: " + ("phone" if loads.get("phone") else "") + (" server" if loads.get("server") else ""))
    for m in d.get("markets", []):
        tpl = _template(m.get("search_url_template") or "")
        if tpl:
            bits.append(f"  search URL {m['country']}: {tpl}")
            break
    for q in [q for q in d.get("quirks") or [] if q in (*FAMILY_QUIRKS.values(), SERVER_REFUSED)][:2]:
        bits.append(f"  quirk: {q[:200]}")
    return "\n".join(bits)


async def hermes_notes(provider_ids: list[str] | None = None, *, max_chars: int = 2500) -> str:
    """Short, current store notes for the Hermes learn / test prompts ('' when there are none)."""
    if not get_settings().provider_docs_enabled:
        return ""
    if provider_ids:
        rows = await _safe(db.select("provider_docs", columns="provider_id,data",
                                     filters={"provider_id": in_(provider_ids)}), [])
    else:
        rows = await _safe(db.select("provider_docs", columns="provider_id,data", order="updated_at.desc", limit=12),
                           [])
    text = "\n".join(short(r["data"]) for r in rows if r.get("data"))
    return text[:max_chars]
