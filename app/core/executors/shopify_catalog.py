"""Shopify Global Catalog: products of many Shopify shops from one server call (SHOPIFY_CATALOG, off by default).

Docs: https://shopify.dev/docs/agents/catalog/global-catalog. Shopify's rules: requests without a key share one limit
and are not meant for production; price / stock may be kept 10 minutes, texts / pictures 24 hours; links stay as given.

Its texts and links are written by shop owners, so they are untrusted: cleaned here, never sent to Hermes, and the
shop pages are never opened by our server (orchestrator.execute refuses this provider)."""

import asyncio
import json
import logging
import time
from urllib.parse import urlsplit

from app.agent.safe_text import one_line, safe_url
from app.config import get_settings
from app.core import fx, http
from app.core.schemas import DiscoverResult
from app.db.postgrest import db

log = logging.getLogger(__name__)
PROVIDER_ID = "shopify_catalog"
URL = "https://catalog.shopify.com/api/ucp/mcp"
AGENT_PROFILE = "https://shopify.dev/ucp/agent-profiles/examples/2026-08-25/valid-with-capabilities.json"
# disabled on purpose: it is no shop page a search, the onboarding or the price tracker could load
PROVIDER = {"id": PROVIDER_ID, "name": "Shopify", "domain": "shopify.com", "country": None, "priority": 40,
            "is_enabled": False, "needs_proxy": False, "setup_status": "active"}
IMAGE_HOST = "cdn.shopify.com"
MAX_ITEMS = 10  # it gave 10 also when asked for more
MAX_BYTES = 3_000_000
CACHE_S = 600  # Shopify: price and stock at most 10 minutes
CACHE_MAX = 200
PAUSE_S = 60  # after a refusal or an error
PAUSE_MAX_S = 3600
MIN_PRICE_EUR, MAX_PRICE_EUR = 0.1, 50_000  # outside it is a placeholder (0.01, 99999.99), not a price
# ISO 4217: how many digits the smallest unit has (2 for every other currency)
_NO_DECIMALS = set("BIF CLP DJF GNF JPY KMF KRW PYG RWF UGX UYI VND VUV XAF XOF XPF".split())
_THREE_DECIMALS = set("BHD IQD JOD KWD LYD OMR TND".split())

_cache: dict[tuple, tuple[float, list[dict]]] = {}
_paused_until = 0.0
_registered = False
_sem = asyncio.Semaphore(4)


def reset() -> None:
    global _paused_until, _registered, _sem
    _cache.clear()
    _paused_until, _registered, _sem = 0.0, False, asyncio.Semaphore(4)


def enabled() -> bool:
    return get_settings().shopify_catalog


def _pause(seconds: object = None) -> None:
    global _paused_until
    try:
        wait = float(seconds)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        wait = PAUSE_S
    wait = min(wait, PAUSE_MAX_S) if wait > 0 else PAUSE_S
    _paused_until = time.monotonic() + wait


def _dict(v: object) -> dict:
    return v if isinstance(v, dict) else {}


def _list(v: object) -> list:
    return v if isinstance(v, list) else []


def money(value: object) -> tuple[float | None, str | None]:
    """{"amount": 4599, "currency": "EUR"} -> (45.99, "EUR"); (None, None) for anything else."""
    amount, cur = _dict(value).get("amount"), _dict(value).get("currency")
    if type(amount) is not int or amount <= 0 or not isinstance(cur, str) or not (cur.isascii() and cur.isalpha()
                                                                                 and len(cur) == 3):
        return None, None
    cur = cur.upper()
    digits = 0 if cur in _NO_DECIMALS else 3 if cur in _THREE_DECIMALS else 2
    return round(amount / 10 ** digits, digits), cur


def _shop_link(url: object) -> str | None:
    link = safe_url(url)
    if not link or len(link) > 2000:
        return None
    parts = urlsplit(link)
    host = parts.hostname or ""
    try:
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or port not in (None, 443) or "." not in host or not host[-1].isalpha():
        return None  # no IP address, no bare name
    return link


def _images(*sources: object) -> list[str]:
    out = []
    for m in (m for src in sources for m in _list(src)):
        link = _shop_link(_dict(m).get("url"))
        if link and urlsplit(link).hostname == IMAGE_HOST and link not in out:
            out.append(link)
    return out[:6]


def _rating(value: object) -> tuple[float | None, int | None]:
    r = _dict(value)
    score, top, count = r.get("value"), r.get("scale_max") or 5, r.get("count")
    if type(score) not in (int, float) or type(top) not in (int, float) or top <= 0 or not 0 < score <= top:
        return None, None
    return round(score * 5 / top, 2), count if type(count) is int and count > 0 else None


def parse(data: object, country: str | None) -> list[dict]:
    """Cleaned search items of one answer; broken products are left out."""
    if _dict(data).get("error"):
        raise ValueError("the catalog answered with an error")
    result = _dict(_dict(data).get("result"))
    products = _dict(result.get("structuredContent")).get("products")
    if result.get("isError") or not isinstance(products, list):
        raise ValueError("no product list in the answer")
    items = []
    for p in map(_dict, products):
        for v in map(_dict, _list(p.get("variants"))):
            url, (price, currency) = _shop_link(v.get("url")), money(v.get("price"))
            title = one_line(p.get("title"), 200) if isinstance(p.get("title"), str) else ""
            if (not url or price is None or len(title) < 2
                    or not MIN_PRICE_EUR <= (fx.to_eur(price, currency) or 0) <= MAX_PRICE_EUR
                    or v.get("source") not in (None, "shopify")
                    or _dict(v.get("availability")).get("available") is False):
                continue
            rating, count = _rating(v.get("rating") or p.get("rating"))
            images = _images(v.get("media"), p.get("media"))
            items.append({
                "title": title, "url": url, "price": price, "currency": currency, "currency_source": "page",
                "ships_to_user": True if country else None,  # the request asks only for shops that ship there
                "image": images[0] if images else None, "images": images, "rating": rating, "review_count": count})
            break  # one offer per product
    return [i.model_dump(mode="json") for i in DiscoverResult.model_validate({"items": items}).items]


async def _call(query: str, country: str | None, currency: str | None, language: str | None) -> list[dict]:
    context = {k: v for k, v in (("address_country", country), ("currency", currency), ("language", language)) if v}
    catalog: dict = {"query": query, "context": context, "pagination": {"limit": MAX_ITEMS}}
    if country:
        catalog["filters"] = {"ships_to": {"country": country}}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "search_catalog", "arguments": {"meta": {"ucp-agent": {"profile": AGENT_PROFILE}}, "catalog": catalog}}}
    async with http.client("shopify", follow_redirects=False).stream(
            "POST", URL, json=body, headers={"Accept": "application/json"}) as res:
        if res.status_code != 200:
            if res.status_code == 429:
                _pause(res.headers.get("retry-after"))
            raise ValueError(f"HTTP {res.status_code}")
        raw = b""
        async for chunk in res.aiter_bytes():
            raw += chunk
            if len(raw) > MAX_BYTES:
                raise ValueError("answer too large")
    return parse(json.loads(raw), country)


async def search(query: str, country: str | None, currency: str | None, language: str | None = None) -> list[dict]:
    """Search items for this user, [] when it is off, resting or failed. Never raises."""
    query = one_line(query, 200)
    if not enabled() or len(query) < 2:
        return []
    key = (query.lower(), country, currency, language)
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < CACHE_S:
        return hit[1]
    if time.monotonic() < _paused_until:
        return []
    try:
        async with asyncio.timeout(get_settings().shopify_catalog_timeout_s), _sem:
            items = await _call(query, country, currency, language)
    except Exception as e:  # noqa: BLE001 - one source failing must never break a search
        if time.monotonic() >= _paused_until:
            _pause()
        log.warning("shopify catalog: %s", one_line(f"{type(e).__name__}: {e}", 200))
        return []
    if len(_cache) >= CACHE_MAX:
        _cache.pop(min(_cache, key=lambda k: _cache[k][0]))
    _cache[key] = (time.monotonic(), items)
    return items


async def provider() -> dict:
    """The row our offers point to (offers.provider_id is a foreign key); created the first time it is needed."""
    global _registered
    if not _registered:
        await db.insert("providers", PROVIDER, upsert=True, on_conflict="id", ignore_duplicates=True, returning=False)
        _registered = True
    return PROVIDER
