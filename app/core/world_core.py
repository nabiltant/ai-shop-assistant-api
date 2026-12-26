"""World shops first: eBay, Amazon, AliExpress, Google Shopping and Etsy are part of every search, in every country.

The user's phone loads them, so a refusal of our SERVER (provider_markets.status blocked / dead / degraded) does not
leave them out. Without a phone only the ones our server can reach are used. Other shops (local ones first) are a
bonus: they come after the core and never hold up the answer (orchestrator.discover)."""

from app.core import categories, device_fetch
from app.core.regions import GLOBAL, amazon_host, cc, ebay_host, shopping_region

FAMILIES = ("ebay", "amazon", "aliexpress", "google", "etsy")  # the phone loads 3 pages at a time, in this order
ETSY_SEARCH = "https://www.etsy.com/search?q={q}"  # used when its market row has no search address
MIN_PHONE_TRIES = 5


def _domain(p: dict) -> str:
    return str(p.get("domain") or "").lower().removeprefix("www.")


def family(p: dict) -> str | None:
    """Which core shop this is; None for every other shop."""
    if _domain(p) == "etsy.com":
        return "etsy"
    fam = device_fetch.family_of(p)
    return fam if fam in FAMILIES else None


def with_search_url(providers: list[dict]) -> list[dict]:
    return [{**p, "search_url_template": ETSY_SEARCH}
            if _domain(p) == "etsy.com" and not p.get("search_url_template") else p for p in providers]


def poor_on_phone(row: dict | None) -> bool:
    """Phones mostly failed to load this shop: not worth one of the few bonus places."""
    ok, bad = int((row or {}).get("device_ok_count") or 0), int((row or {}).get("device_fail_count") or 0)
    return ok + bad >= MIN_PHONE_TRIES and ok * 2 < bad


BONUS_MIN = 3  # places for other shops, the user's local ones first, even when the core fills the limit
_NO_PAGE = ("name_not_resolved", "not on the store's host", "http_404", "http 404")


def local_shops(providers: list[dict], rows: list[dict], homes: set[str] | tuple | list,
                accepts: tuple[str, ...] | None) -> list[tuple[dict, dict]]:
    """(shop, its market row) of the shops of the user's country the phone can try, best first: those that sell such
    products, then those a phone read before. Not the ones whose address is known to be wrong."""
    by_id = {p["id"]: p for p in providers}
    out = []
    for r in rows:
        p = by_id.get(r["provider_id"])
        if (not p or not p.get("is_enabled", True) or cc(p.get("country")) not in homes or family(p)
                or cc(r.get("country")) not in homes or r.get("ships_to_country") is False
                or not device_fetch.supported(p) or categories.store_fit(p, r, accepts) == categories.MISMATCH):
            continue
        ok, bad = int(r.get("device_ok_count") or 0), int(r.get("device_fail_count") or 0)
        if not ok and any(k in str(r.get("last_error") or "").lower() for k in _NO_PAGE):
            continue
        out.append(((not ok, categories.fit_rank(p, r, accepts), -ok / (ok + bad + 1), p["id"]), p, r))
    return [(p, r) for _, p, r in sorted(out, key=lambda x: x[0])]


def pick(providers: list[dict], rows: list[dict] | None, country: str | None, currency: str | None, device: bool,
         language: str | None = None) -> list[tuple[dict, dict | None]]:
    """(shop, its market row) of the core shops of this search, one per family."""
    region = shopping_region(country, currency) or ""
    mine: dict[str, dict] = {}
    for r in rows or []:
        own = bool(region) and cc(r.get("country")) == region
        if own or (r.get("country") == GLOBAL and r["provider_id"] not in mine):
            mine[r["provider_id"]] = r

    def usable(p: dict) -> bool:
        row = mine.get(p["id"]) or {}
        if not p.get("is_enabled", True) or row.get("ships_to_country") is False:
            return False
        if device and device_fetch.supported(p):
            return True
        return not device_fetch.server_blocked(p) and row.get("status") not in ("blocked", "dead")

    def key(p: dict) -> tuple:
        """The shop of the very site this user gets first, then the .com one, then one with a market row."""
        host_of = {"amazon": amazon_host, "ebay": ebay_host}.get(family(p) or "")
        site = host_of(region, None, language) if host_of else _domain(p)
        loads = host_of(region, p.get("country"), language) if host_of else site
        return (loads != site, _domain(p) != site, _domain(p) != f"{family(p)}.com", p["id"] not in mine, 
                p.get("priority") or 100, p["id"])

    out = []
    for fam in FAMILIES:
        pool = [p for p in providers if family(p) == fam and usable(p)]
        if pool:
            best = min(pool, key=key)
            out.append((best, mine.get(best["id"])))
    if region in device_fetch.GOOGLE_FOREIGN_CURRENCY:  # its prices are in another currency there: last of the core
        out.sort(key=lambda c: family(c[0]) == "google")
    return out
