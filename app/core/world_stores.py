"""Well-known shops the user can name although we never set them up ("fishing lures on Temu").

A shop of this list becomes a `providers` row the first time somebody names it (`ensure`); the phone then loads its
search page like any other local shop, at the fixed addresses below and in app/agent/known_stores.py.

A shop on no list ("kilishop.com", "the Kilishop website") is only tried on the phone of the user who typed it
(`typed`): https, a public domain, a few fixed search paths, no Hermes and no page load from our server. Its row is
disabled, so no other search, the home feed or the tracker ever uses it."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
from functools import lru_cache

from app.db import repo
from app.db.postgrest import db, eq, in_

log = logging.getLogger(__name__)

# (id, name, domain, search URL, home country). Shops of one country are in known_stores.KNOWN.
WORLD: tuple[tuple[str, str, str, str, str | None], ...] = (
    ("temu", "Temu", "temu.com", "https://www.temu.com/search_result.html?search_key={q}", None),
    ("shein", "SHEIN", "shein.com", "https://us.shein.com/pdsearch/{q}/", None),
    ("walmart", "Walmart", "walmart.com", "https://www.walmart.com/search?q={q}", "US"),
    ("bestbuy", "Best Buy", "bestbuy.com", "https://www.bestbuy.com/site/searchpage.jsp?st={q}&intl=nosplash", "US"),
    ("target", "Target", "target.com", "https://www.target.com/s?searchTerm={q}", "US"),
    ("etsy", "Etsy", "etsy.com", "https://www.etsy.com/search?q={q}", None),
    ("noon", "Noon", "noon.com", "https://www.noon.com/uae-en/search/?q={q}", None),
    ("alibaba", "Alibaba", "alibaba.com", "https://www.alibaba.com/trade/search?SearchText={q}", None),
    ("banggood", "Banggood", "banggood.com", "https://www.banggood.com/search/{q}.html", None),
    ("dhgate", "DHgate", "dhgate.com", "https://www.dhgate.com/wholesale/search.do?searchkey={q}", None),
    ("wish", "Wish", "wish.com", "https://www.wish.com/search/{q}", None),
    ("asos", "ASOS", "asos.com", "https://www.asos.com/search/?q={q}", None),
    ("ikea", "IKEA", "ikea.com", "https://www.ikea.com/us/en/search/?q={q}", None),
    ("wayfair", "Wayfair", "wayfair.com", "https://www.wayfair.com/keyword.php?keyword={q}", "US"),
    ("gamestop", "GameStop", "gamestop.com", "https://www.gamestop.com/search/?q={q}", "US"),
    ("bhphoto", "B&H Photo", "bhphotovideo.com", "https://www.bhphotovideo.com/c/search?q={q}", "US"),
    ("zara", "Zara", "zara.com", "https://www.zara.com/us/en/search?searchTerm={q}", None),
    ("sephora", "Sephora", "sephora.com", "https://www.sephora.com/search?keyword={q}", None),
    ("backmarket", "Back Market", "backmarket.com", "https://www.backmarket.com/en-us/search?q={q}", None),
)
_COUNTRY_WORDS = {"maroc", "morocco", "us", "usa", "uk", "canada", "france", "espana", "germany", "egypt", "india",
                  "com"}
PRIORITY = 95  # behind every shop that was set up


def _key(s: str) -> str:
    return re.sub(r"[\W_]+", "", s.lower())


@lru_cache(maxsize=1)
def catalog() -> dict[str, dict]:
    """provider id -> provider dict (as in the `providers` table, plus its search URL)."""
    from app.agent.known_stores import KNOWN

    rows = [{"id": i, "name": n, "domain": d, "country": c, "search_url_template": t} for i, n, d, t, c in WORLD]
    for country, shops in KNOWN.items():
        for name, domain, template, _ in shops:
            root = re.sub(r"[^a-z0-9]+", "", domain.lower().removeprefix("www.").split(".")[0])
            rows.append({"id": f"{root}_{country.lower()}", "name": name, "domain": domain, "country": country,
                         "search_url_template": template})
    out: dict[str, dict] = {}
    for r in rows:
        if r["search_url_template"].startswith("https://"):
            out.setdefault(r["id"], {**r, "is_enabled": True, "priority": PRIORITY, "setup_status": "pending"})
    return out


@lru_cache(maxsize=1)
def _by_name() -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for p in catalog().values():
        short = " ".join(w for w in p["name"].split() if w.lower() not in _COUNTRY_WORDS) or p["name"]
        for k in {_key(p["name"]), _key(short), _key(p["domain"])}:
            out.setdefault(k, []).append(p)
    return out


def named(key: str) -> list[dict]:
    """The catalog shops with this name (letters and digits only, lower case)."""
    return _by_name().get(key, [])


# ------------------------------------------------------------------ shops on no list
TYPED = "web_"  # id of such a shop: "web_" + its domain, "." written as "_" (a domain has no "_")
# search page of Shopify and many others, WooCommerce, Magento
SEARCH_PATHS = ("/search?q={q}", "/?s={q}&post_type=product", "/catalogsearch/result/?q={q}")
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_LOCAL_TLD = set("local localhost internal intranet lan home corp private test example invalid onion arpa zip".split())
_SECOND_LEVEL = {"co", "com", "net", "org", "gov", "ac", "edu"}
_ANY_IP = {"nip.io", "sslip.io", "xip.io", "localtest.me", "lvh.me", "vcap.me", "lacolhost.com"}  # names for any IP
_SHOP_HOSTS = {"myshopify.com"}  # every shop is a subdomain


def typed_domain(name: str) -> str | None:
    """The public domain for what the user typed: "www.a.com" -> "a.com", one plain word -> "<word>.com"."""
    host = (name or "").strip().lower().removeprefix("www.")
    if "." not in host:
        word = re.sub(r"['’]", "", host)
        return f"{word}.com" if re.fullmatch(r"[a-z][a-z0-9]{2,29}", word) else None
    labels = host.split(".")
    if len(host) > 100 or not all(_LABEL.fullmatch(x) for x in labels):
        return None
    if not re.fullmatch(r"[a-z]{2,24}", labels[-1]) or labels[-1] in _LOCAL_TLD:  # also every IP address
        return None
    size = 3 if (len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL) or ".".join(labels[-2:]) in _SHOP_HOSTS else 2
    domain = ".".join(labels[-size:])
    return domain if len(labels) >= size and domain not in _ANY_IP else None


def typed(name: str) -> dict | None:
    """The shop on no list that the user named, or None when it has no usable address."""
    domain = typed_domain(name)
    if not domain:
        return None
    pages = [f"https://{domain}{path}" for path in SEARCH_PATHS]
    return {"id": TYPED + domain.replace(".", "_"), "name": domain, "domain": domain, "country": None,
            "search_url_template": pages[0], "more_search_urls": pages[1:], "is_enabled": True, "priority": PRIORITY,
            "setup_status": "pending", "typed": True}


def is_typed(provider_id: object) -> bool:
    return str(provider_id or "").startswith(TYPED)


def by_id(provider_id: str) -> dict | None:
    """A shop of the catalog, or a typed one (its address is checked again)."""
    if not is_typed(provider_id):
        return catalog().get(provider_id)
    p = typed(provider_id.removeprefix(TYPED).replace("_", "."))
    return p if p and p["id"] == provider_id else None


async def public_address(domain: str) -> bool:
    """The domain exists and points only to public addresses (the phone must not open something in the user's home)."""
    try:
        async with asyncio.timeout(5):
            found = await asyncio.get_running_loop().getaddrinfo(domain, 443, type=socket.SOCK_STREAM)
        return bool(found) and all(ipaddress.ip_address(a[4][0].split("%")[0]).is_global for a in found)
    except (OSError, ValueError):  # also the timeout
        return False


def on_demand(provider: dict) -> dict:
    """The provider of a shop the user named: with a search URL, and loadable from any country."""
    out = {**provider, "on_demand": True}
    if not out.get("search_url_template"):
        domain = str(out.get("domain") or "").lower().removeprefix("www.")
        same = catalog().get(str(out.get("id"))) or next((p for p in catalog().values() if p["domain"] == domain), None)
        if same and same["domain"] == domain:
            out["search_url_template"] = same["search_url_template"]
    return out


async def ensure(provider_id: str) -> bool:
    """The `providers` row of this shop exists (offers and jobs point to it) and an admin did not switch it off."""
    p = by_id(provider_id)
    if not p:
        return False
    row = {k: p[k] for k in ("id", "name", "domain", "country", "priority", "is_enabled", "setup_status")}
    try:
        if p.get("typed"):
            row["is_enabled"] = False  # see the top of this file
            same = await db.select("providers", columns="id,is_enabled", filters={
                "domain": in_([p["domain"], f"www.{p['domain']}"])})
            if any(not r.get("is_enabled", True) and not is_typed(r["id"]) for r in same):
                return False
        await db.insert("providers", row, upsert=True, on_conflict="id", ignore_duplicates=True, returning=False)
        saved = await db.select_one("providers", columns="id,is_enabled", filters={"id": eq(provider_id)})
    except Exception:  # noqa: BLE001 - the user is told that we can not search it
        log.exception("adding the shop %s failed", provider_id)
        return False
    if p.get("typed"):
        return bool(saved)
    repo.forget_providers()
    return bool(saved and saved.get("is_enabled", True))
