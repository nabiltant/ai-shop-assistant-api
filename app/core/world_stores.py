"""Well-known shops the user can name although we never set them up ("fishing lures on Temu").

A shop of this list becomes a `providers` row the first time somebody names it (`ensure`); the phone then loads its
search page like any other local shop. Only the fixed addresses below and in app/agent/known_stores.py are ever used,
never one built from the user's text."""

from __future__ import annotations

import logging
import re
from functools import lru_cache

from app.db import repo
from app.db.postgrest import db, eq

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
    p = catalog().get(provider_id)
    if not p:
        return False
    row = {k: p[k] for k in ("id", "name", "domain", "country", "priority", "is_enabled", "setup_status")}
    try:
        await db.insert("providers", row, upsert=True, on_conflict="id", ignore_duplicates=True, returning=False)
        saved = await db.select_one("providers", columns="id,is_enabled", filters={"id": eq(provider_id)})
    except Exception:  # noqa: BLE001 - the user is told that we can not search it
        log.exception("adding the shop %s failed", provider_id)
        return False
    repo.forget_providers()
    return bool(saved and saved.get("is_enabled", True))
