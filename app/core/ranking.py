"""Deterministic ranking. The LLM only explains it, so prices and scores can't be hallucinated.

Relevance first: every candidate goes through `app/core/relevance.py` and is DROPPED when it doesn't really
match what the user asked for (accessories, magazines, other models, other brands). What survives is scored
with relevance as the dominant term, so a weakly matching product can never outrank a strongly matching one,
and at most `MAX_RESULTS` (10) products are ever returned for a search. A named product (specific mode) only ever
returns the SAME product (tier 1, the product offered by most stores first; nothing exact = no results, no similar
products); CLOSE matches (tier 2) exist for broad queries only, after the exact ones. Broad searches spread the top 10
over several stores instead of showing one store's listings only.
"""

import logging
import math
import re
from collections import Counter
from dataclasses import dataclass, field

from app.config import get_settings
from app.core import fx, relevance
from app.core.regions import intent_location
from app.core.schemas import Intent

log = logging.getLogger(__name__)

W_PRICE, W_SPEC, W_RATING, W_DELIVERY, W_TRUST = 0.35, 0.25, 0.20, 0.10, 0.10

# Hard cap on the products one search may return (also the upper bound of settings.top_k_products).
MAX_RESULTS = 10
# How much of the final score the quality part (price / specs / rating / delivery / trust) may contribute;
# the rest is relevance. Relevance is multiplied in, so 0.5 relevance can never beat 1.0 relevance.
QUALITY_SHARE = 0.65
# Relevance band used for sorting: products are ordered by relevance in 0.1 steps first, score second.
RELEVANCE_BAND = 0.1


def result_cap() -> int:
    """`settings.top_k_products`, never more than MAX_RESULTS (10) and never less than 1."""
    return max(1, min(MAX_RESULTS, get_settings().top_k_products))

# Trust rule shared by ranking, compare and "which is best": a product with no rating / reviews can only be
# crowned over a solidly reviewed one (>= 4.0★ and >= 50 reviews) when it is much cheaper.
SOLID_RATING, SOLID_REVIEWS, CHEAP_RATIO = 4.0, 50, 2.5


def is_solid(rating: float | None, review_count: int | None) -> bool:
    return rating is not None and float(rating) >= SOLID_RATING and (review_count or 0) >= SOLID_REVIEWS


def is_unrated(rating: float | None, review_count: int | None) -> bool:
    return rating is None or not review_count


def much_cheaper(cheap_eur: float | None, other_eur: float | None) -> bool:
    """True when `cheap_eur` is at least CHEAP_RATIO times cheaper than `other_eur`."""
    return bool(cheap_eur is not None and other_eur is not None and cheap_eur * CHEAP_RATIO <= other_eur)


def to_eur(value: float | None, currency: str | None) -> float | None:
    """Value in EUR for comparisons (live rates, see app.core.fx)."""
    return fx.to_eur(value, currency)


@dataclass
class Ranked:
    product: dict
    best_offer: dict | None
    score: float
    rank: int = 0
    badge: str | None = None
    reason: str = ""
    offer_count: int = 0
    store_ids: set = field(default_factory=set)
    parts: dict = field(default_factory=dict)
    relevance: float = 1.0          # 0..1 match with the user's query (app/core/relevance.py)
    tier: int = 1                   # 1 = exact match, 2 = close match (same base model, other variant)
    relevance_reason: str = ""      # why it matched / what was missing (logged, useful in tests)
    compat: str | None = None       # "fit" | "spam": accessory-for-a-device queries (relevance.compat_check)
    local: bool = False             # sold by a shop of the user's own country: shown before the world shops
    loc: int = 0                    # location constraint: 2 local store, 1 verified shipping, 0 unknown

    @property
    def store_count(self) -> int:
        return len(self.store_ids)


def landed_price(offer: dict) -> float | None:
    """Price + shipping in EUR-equivalent, so offers in different currencies compare fairly."""
    if offer.get("price") is None:
        return None
    return to_eur(float(offer["price"]) + float(offer.get("shipping_cost") or 0), offer.get("currency"))


def delivery_days(eta: str | None) -> float | None:
    if not eta:
        return None
    t = eta.lower()
    if "today" in t or "same day" in t:
        return 0
    if "tomorrow" in t:
        return 1
    nums = [float(n) for n in re.findall(r"\d+(?:\.\d+)?", t)[:2]]
    if not nums:
        return None
    days = sum(nums) / len(nums)
    return days * 7 if "week" in t else days


def money(v: float | None, currency: str | None) -> str:
    return fx.fmt_money(v, currency, trim=True)


def user_money(v: float | None, currency: str | None, user_currency: str | None) -> str:
    """`v` (in `currency`) written in the user's currency (no user currency: the offer's own)."""
    if v is None:
        return "n/a"
    if not user_currency:
        return money(v, currency)
    return money(fx.convert(v, currency, user_currency), user_currency)


def unpriced_offer(offers: list[dict]) -> dict | None:
    """An offer without a price (listing seen, price unread): still a result, ranked after the priced ones."""
    cands = [o for o in offers if o.get("price") is None]
    return next((o for o in cands if o.get("in_stock") is not False), cands[0] if cands else None)


def best_offer(offers: list[dict]) -> dict | None:
    priced = [o for o in offers if landed_price(o) is not None and o.get("in_stock") is not False]
    if not priced:
        priced = [o for o in offers if landed_price(o) is not None]
    return min(priced, key=landed_price) if priced else None


def _spec_fit(product: dict, intent: Intent) -> float:
    text = " ".join([product.get("title") or "", " ".join(f"{k} {v}" for k, v in (product.get("specs") or {}).items())])
    text = text.lower()
    fit = 0.6
    if intent.must_have:
        hits = sum(1 for m in intent.must_have if m.lower() in text)
        fit = 0.3 + 0.7 * hits / len(intent.must_have)
    if intent.brands and (product.get("brand") or "").lower() in {b.lower() for b in intent.brands}:
        fit = min(1.0, fit + 0.2)
    return fit


def _is_excluded(product: dict, excluded: set[str]) -> bool:
    brand = (product.get("brand") or "").lower()
    title = (product.get("title") or "").lower()
    return brand in excluded or any(re.search(rf"\b{re.escape(b)}\b", title) for b in excluded)


def _rating_score(product: dict) -> float:
    r = product.get("rating")
    if r is None:
        return 0.15  # no rating is a penalty, not a neutral
    confidence = min(1.0, math.log10((product.get("review_count") or 0) + 1) / 4)
    return float(r) / 5 * 0.7 + confidence * 0.3


def judge_brands(intent: Intent) -> list[str]:
    """Brands that decide relevance: the ones the user typed (an LLM-inferred "Nvidia" must not drop EVGA cards)."""
    return relevance.effective_brands(intent.query, intent.brands, bool(getattr(intent, "followup", None)))


def judge_products(products: list[dict], intent: Intent,
                   offers_by_product: dict[str, list[dict]] | None = None) -> dict[str, relevance.RelevanceVerdict]:
    """Relevance verdict per product id (see app/core/relevance.judge). Offer URLs are part of the judgement
    (a `/gp/video/` page is a movie whatever its title says)."""
    mode = intent_mode(intent)
    brands = judge_brands(intent)
    return {p["id"]: relevance.judge_local(p.get("title") or "", intent.query, mode=mode, brands=brands,
                                           must_have=intent.must_have, product_brand=p.get("brand"),
                                           urls=[o.get("url") for o in (offers_by_product or {}).get(p["id"], [])
                                                 if o.get("url")])
            for p in products}


def intent_mode(intent: Intent) -> str:
    """'specific' | 'broad' for this intent (computed from the query when the intent doesn't carry it)."""
    mode = getattr(intent, "mode", None)
    if mode in ("specific", "broad"):
        return mode
    return relevance.query_mode(intent.query, judge_brands(intent))


def _dedupe(rows: list[Ranked]) -> list[Ranked]:
    """One card per real product: the same listing repeated (by title signature) collapses to the best one."""
    def key(r: Ranked) -> str:
        sig = relevance.title_signature(r.product.get("title") or "", r.product.get("brand"),
                                        r.product.get("model"))
        return sig if sig.strip(":t ") else f"id:{r.product['id']}"  # nothing to compare: keep the product

    seen: dict[str, Ranked] = {}
    for r in rows:
        keep = seen.get(key(r))
        if keep is None or (-r.tier, r.relevance, r.offer_count, r.score) > (-keep.tier, keep.relevance,
                                                                             keep.offer_count, keep.score):
            seen[key(r)] = r
    return [r for r in rows if seen.get(key(r)) is r]


UNPRICED_FACTOR = 0.6  # score multiplier for a listing whose price is not known yet
UNKNOWN_SHIP_FACTOR = 0.92  # score multiplier for an offer nobody confirmed ships to the user (never hidden)
# Location constraint ("in Morocco", Intent.location): stores OF that country come first, offers verified to ship
# there next, unknown ones last (never hidden). Without a location none of this applies.
HOME_STORE_BOOST = 1.1  # no location asked: a store of the user's own country still wins between equal products
LOC_LOCAL_BOOST, LOC_VERIFIED_BOOST, LOC_UNKNOWN_FACTOR = 1.15, 1.08, 0.85


def loc_rank(offer: dict | None, country: str | None, provider: dict | None) -> int:
    """2 = the offer's store is a store OF `country`, 1 = verified to ship there (ships_to[country].ok), 0 = unknown."""
    c = (country or "").strip().upper()
    if not offer or not c:
        return 0
    if ((provider or {}).get("country") or "").strip().upper() == c:
        return 2
    entry = offer.get("ships_to", {}).get(c) if isinstance(offer.get("ships_to"), dict) else None
    entry = entry.get("ok") if isinstance(entry, dict) else entry
    return 1 if entry is True else 0


def best_offer_near(offers: list[dict], country: str | None, providers: dict[str, dict]) -> dict | None:
    """The cheapest offer among the best location tier (local stores, then verified ones), else the cheapest."""
    top = max((loc_rank(o, country, providers.get(o.get("provider_id"))) for o in offers), default=0)
    pool = [o for o in offers if loc_rank(o, country, providers.get(o.get("provider_id"))) == top] if top else offers
    return best_offer(pool) or best_offer(offers)


def ship_state(offer: dict, country: str | None, provider: dict | None = None) -> bool | None:
    """Does this offer ship to the user's country? True / False from `offers.ships_to[country]` (what a phone of
    that country saw), True for a store of the user's own country, None = nobody knows."""
    c = (country or "").strip().upper()
    if not c:
        return None
    entry = (offer.get("ships_to") or {}).get(c) if isinstance(offer.get("ships_to"), dict) else None
    if isinstance(entry, dict):
        entry = entry.get("ok")
    if isinstance(entry, bool):
        return entry
    pc = ((provider or {}).get("country") or "").strip().upper()
    return True if pc and pc == c else None


def drop_unshippable(products: list[dict], offers_by_product: dict[str, list[dict]], providers: dict[str, dict],
                     country: str | None) -> tuple[list[dict], dict[str, list[dict]]]:
    """Offers the user's country is known NOT to be served by are removed; a product left without any offer
    disappears. Unknown shipping stays (ranked lower, see rank)."""
    if not country:
        return products, offers_by_product
    kept: dict[str, list[dict]] = {}
    for pid, offs in offers_by_product.items():
        kept[pid] = [o for o in offs if ship_state(o, country, providers.get(o.get("provider_id"))) is not False]
    return [p for p in products if kept.get(p["id"]) or not offers_by_product.get(p["id"])], kept


def rank(products: list[dict], offers_by_product: dict[str, list[dict]], providers: dict[str, dict],
         intent: Intent, currency: str | None = None, country: str | None = None,
         location: dict | None = None) -> list[Ranked]:
    """Relevance gate + deterministic score, capped at `result_cap()` (<= 10) products.

    `currency` = the user's currency: the texts (reason) are written in it; prices are compared in EUR.
    `country` = the user's country: offers known not to ship there are dropped, unknown ones rank lower.
    `location` = the resolved Intent.location ({"country": "MA", ...}, regions.resolve_location): when present
    (or on the intent) its country is the shopping country and LOCAL stores / verified shippers rank first.
    """
    rows: list[Ranked] = []
    loc = location or intent_location(intent)
    if loc:
        country = loc["country"]
    products, offers_by_product = drop_unshippable(products, offers_by_product, providers, country)
    if intent.exclude_brands:  # "other brands" / "not Sony" (keep everything if nothing else is left)
        excluded = {b.lower() for b in intent.exclude_brands}
        kept = [p for p in products if not _is_excluded(p, excluded)]
        products = kept or products

    # Relevance gate: junk never reaches the ranking (nothing is padded back in - a short, honest list is better)
    verdicts = judge_products(products, intent, offers_by_product)
    limits = (getattr(intent, "budget_min", None), intent.budget_max)
    low, high = (to_eur(b, intent.currency) if b else None for b in limits)
    for p in products:
        v = verdicts[p["id"]]
        if not v.ok:
            log.debug("relevance: dropped %r (%.2f, %s)", (p.get("title") or "")[:80], v.score, v.reason)
            continue
        offers = offers_by_product.get(p["id"], [])
        if (low or high) and any(_price_eur(o) is not None for o in offers):
            offers = [o for o in offers if (e := _price_eur(o)) is not None and (low or 0) <= e <= (high or math.inf)]
            if not offers:
                continue  # "under 290" shows nothing above it, "over 500" nothing below
        best = (best_offer_near(offers, country, providers) if loc else best_offer(offers)) or unpriced_offer(offers)
        rows.append(Ranked(product=p, best_offer=best, score=0,
                           offer_count=len(offers),
                           store_ids={o.get("provider_id") for o in offers},
                           relevance=v.score, relevance_reason=v.reason, tier=v.tier or 1))
        rows[-1].compat = v.compat
        rows[-1].local = is_local_shop(best, country, providers)
    if any(r.compat == "fit" and r.tier == 1 for r in rows):
        # "case for pixel 9 pro": universal keyword-stuffed listings (many models / brands) only fill when no clean
        # listing of the exact model exists
        rows = [r for r in rows if r.compat != "spam"]
    if not rows:
        return []

    prices = [lp for lp in (landed_price(r.best_offer) for r in rows if r.best_offer) if lp is not None]
    lo, hi = (min(prices), max(prices)) if prices else (0.0, 0.0)

    for r in rows:
        lp = landed_price(r.best_offer) if r.best_offer else None
        if lp is None:
            price_s = 0.0
        else:
            price_s = 1.0 if hi == lo else 1 - (lp - lo) / (hi - lo)
            # the budget is in the user's currency (intent.currency): same unit as the EUR-converted offer
            budget = to_eur(intent.budget_max, intent.currency) if intent.budget_max else None
            if budget and lp > budget:
                price_s = max(0.0, price_s - 0.6 * min(1.0, lp / budget - 1) - 0.2)
        days = delivery_days(r.best_offer.get("delivery_eta")) if r.best_offer else None
        delivery_s = 0.5 if days is None else 1 - min(days, 7) / 7
        prio = providers.get(r.best_offer["provider_id"], {}).get("priority", 100) if r.best_offer else 100
        trust_s = max(0.3, min(1.0, 1 - (prio - 5) / 100))
        r.parts = {"price": price_s, "spec": _spec_fit(r.product, intent), "rating": _rating_score(r.product),
                   "delivery": delivery_s, "trust": trust_s, "relevance": r.relevance}
        quality = (W_PRICE * price_s + W_SPEC * r.parts["spec"] + W_RATING * r.parts["rating"]
                   + W_DELIVERY * delivery_s + W_TRUST * trust_s)
        # Relevance is multiplied in: it is the dominant term, so the scores actually separate good from bad
        # (a 0.6-relevance product tops out at ~60 where a perfect match sits at ~95).
        r.score = round(100 * r.relevance * ((1 - QUALITY_SHARE) + QUALITY_SHARE * quality), 2)
        if country and r.best_offer and ship_state(r.best_offer, country,
                                                   providers.get(r.best_offer.get("provider_id"))) is None:
            r.score = round(r.score * UNKNOWN_SHIP_FACTOR, 2)  # shipping unverified: lower, never hidden
        if not loc and r.best_offer and loc_rank(r.best_offer, country,
                                                 providers.get(r.best_offer.get("provider_id"))) == 2:
            r.score = round(r.score * HOME_STORE_BOOST, 2)
        if loc and r.best_offer:
            lr = loc_rank(r.best_offer, country, providers.get(r.best_offer.get("provider_id")))
            r.loc = lr
            r.score = round(r.score * (LOC_LOCAL_BOOST if lr == 2 else LOC_VERIFIED_BOOST if lr == 1
                                       else LOC_UNKNOWN_FACTOR), 2)
        if lp is None:
            r.score = round(r.score * UNPRICED_FACTOR, 2)  # no price read yet: shown ("Price on request"), last

    rows = _dedupe(rows)
    # Relevance band first, score second: a weak match can never outrank a strong one. In 'specific' mode the
    # product offered by the most stores comes first, so the user compares the SAME product's prices.
    specific = intent_mode(intent) == "specific"
    rows.sort(key=lambda x: (x.tier == 1, x.local and _has_price(x), _band(x.relevance), _has_price(x), x.loc,
                             x.store_count if specific else 0, x.score), reverse=True)
    if not specific:
        rows = _spread_over_stores(rows)
    _trust_top(rows)
    rows = rows[: result_cap()]
    for i, r in enumerate(rows, start=1):
        r.rank = i
    _assign_badges(rows)
    for r in rows:
        r.reason = _reason(r, providers, currency)
    return rows


def _price_eur(offer: dict) -> float | None:
    return to_eur(offer["price"], offer.get("currency")) if offer.get("price") is not None else None


def is_local_shop(offer: dict | None, country: str | None, providers: dict[str, dict]) -> bool:
    """An offer of a shop of the user's own country (the world shops, amazon.de for Germany, do not count)."""
    from app.core import world_core

    shop = providers.get((offer or {}).get("provider_id"))
    return loc_rank(offer, country, shop) == 2 and world_core.family(shop) is None


def _has_price(r: Ranked) -> bool:
    return bool(r.best_offer) and landed_price(r.best_offer) is not None


def _store_of(r: Ranked) -> str:
    return str((r.best_offer or {}).get("provider_id") or "")


def _spread_over_stores(rows: list[Ranked], penalty: float = 6.0, store_cap: int = 4) -> list[Ranked]:
    """Broad searches: within the same tier / relevance band, the next card prefers a store that has few cards
    already (each card from a store costs `penalty` score points), so the top 10 is not one marketplace's page.
    A store that has `store_cap` cards waits for the other stores' priced matches of the same tier."""
    if len({_store_of(r) for r in rows}) < 2:
        return rows
    left, out, used = list(rows), [], Counter()
    while left:
        best = max(left, key=lambda r: (r.tier == 1, _has_price(r), used[_store_of(r)] < store_cap,
                                        r.local, _band(r.relevance), r.loc, r.score - penalty * used[_store_of(r)]))
        left.remove(best)
        used[_store_of(best)] += 1
        out.append(best)
    return out


def _band(rel: float) -> float:
    """Relevance rounded down to RELEVANCE_BAND steps (the primary sort key)."""
    return int(max(0.0, min(1.0, rel)) / RELEVANCE_BAND) * RELEVANCE_BAND


def _trust_top(rows: list[Ranked]) -> None:
    """An unrated product never takes best_overall from a solidly reviewed one of the SAME relevance band
    (relevance always wins: a better-matching product is never pushed down by reviews)."""
    top = rows[0]
    if not is_unrated(top.product.get("rating"), top.product.get("review_count")):
        return
    for i, r in enumerate(rows[1:], start=1):
        if _band(r.relevance) < _band(top.relevance) or r.tier != top.tier or r.local != top.local:
            return
        if _has_price(top) and not _has_price(r):
            continue
        if is_solid(r.product.get("rating"), r.product.get("review_count")):
            rows.insert(0, rows.pop(i))
            return


def _assign_badges(rows: list[Ranked]) -> None:
    rows[0].badge = "best_overall"
    rest = [r for r in rows[1:] if r.best_offer]

    def take(badge: str, key, reverse: bool = False) -> None:
        pool = [r for r in rest if r.badge is None and key(r) is not None]
        if pool:
            pick = (max if reverse else min)(pool, key=key)
            pick.badge = badge

    take("best_price", lambda r: landed_price(r.best_offer))
    take("fastest_delivery", lambda r: delivery_days(r.best_offer.get("delivery_eta")))
    take("top_rated", lambda r: r.product.get("rating"), reverse=True)


def _reason(r: Ranked, providers: dict[str, dict], currency: str | None = None) -> str:
    """Why this product ranks here. White-label: never names a store, provider or domain."""
    bits = []
    o = r.best_offer
    if o:
        if o.get("price") is not None:
            price = user_money(float(o["price"]), o.get("currency"), currency)
            bits.append(f"{price}, lowest of {r.store_count} stores" if r.store_count > 1 else price)
        if o.get("original_price") and o.get("price") and float(o["original_price"]) > float(o["price"]) * 1.03:
            pct = round(100 * (1 - float(o["price"]) / float(o["original_price"])))
            bits.append(f"-{pct}%")
        if o.get("shipping_cost") in (0, 0.0, "0"):
            bits.append("free delivery")
        elif o.get("shipping_cost") not in (None, ""):
            try:
                bits.append(f"+{user_money(float(o['shipping_cost']), o.get('currency'), currency)} shipping")
            except (TypeError, ValueError):
                pass
        if o.get("delivery_eta"):
            bits.append(f"delivery {o['delivery_eta']}")
    if r.product.get("rating") is not None:
        rc = r.product.get("review_count")
        bits.append(f"{float(r.product['rating']):.1f}★" + (f" ({rc:,} reviews)" if rc else ""))
    return ", ".join(bits) or "Available from a trusted store"
