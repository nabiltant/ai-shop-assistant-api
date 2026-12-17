"""Deterministic ranking. The LLM only explains it, so prices and scores can't be hallucinated."""

import math
import re
from dataclasses import dataclass, field

from app.core.schemas import Intent

W_PRICE, W_SPEC, W_RATING, W_DELIVERY, W_TRUST = 0.35, 0.25, 0.20, 0.10, 0.10
_SYMBOL = {"EUR": "€", "USD": "$", "GBP": "£", "INR": "₹", "CAD": "CA$", "AUD": "A$", "JPY": "¥"}

# Approximate value of 1 unit in EUR. Only used to COMPARE prices of offers in different currencies (an
# AliExpress price in MAD vs an Amazon price in EUR); displayed prices always keep the offer's own currency.
_EUR_PER_UNIT = {"EUR": 1.0, "USD": 0.92, "GBP": 1.17, "MAD": 0.093, "DZD": 0.0069, "TND": 0.30, "EGP": 0.019,
                 "INR": 0.011, "CAD": 0.67, "AUD": 0.60, "JPY": 0.0062, "CHF": 1.05, "AED": 0.25, "SAR": 0.245,
                 "PLN": 0.23, "SEK": 0.088, "TRY": 0.027, "MXN": 0.05, "BRL": 0.17}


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
    """Value in EUR for comparisons (unknown currency: unchanged)."""
    if value is None:
        return None
    return float(value) * _EUR_PER_UNIT.get((currency or "").upper(), 1.0)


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
    if v is None:
        return "n/a"
    sym = _SYMBOL.get((currency or "").upper())
    return f"{sym}{v:,.2f}".replace(".00", "") if sym else f"{v:,.2f} {currency or ''}".strip()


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


def rank(products: list[dict], offers_by_product: dict[str, list[dict]], providers: dict[str, dict],
         intent: Intent) -> list[Ranked]:
    rows: list[Ranked] = []
    if intent.exclude_brands:  # "other brands" / "not Sony" (keep everything if nothing else is left)
        excluded = {b.lower() for b in intent.exclude_brands}
        kept = [p for p in products if not _is_excluded(p, excluded)]
        products = kept or products
    for p in products:
        offers = offers_by_product.get(p["id"], [])
        rows.append(Ranked(product=p, best_offer=best_offer(offers), score=0, offer_count=len(offers),
                           store_ids={o.get("provider_id") for o in offers}))
    if not rows:
        return []

    prices = [landed_price(r.best_offer) for r in rows if r.best_offer]
    lo, hi = (min(prices), max(prices)) if prices else (0.0, 0.0)

    for r in rows:
        lp = landed_price(r.best_offer) if r.best_offer else None
        if lp is None:
            price_s = 0.2
        else:
            price_s = 1.0 if hi == lo else 1 - (lp - lo) / (hi - lo)
            budget = to_eur(intent.budget_max, intent.currency) if intent.budget_max else None
            if budget and lp > budget:
                price_s = max(0.0, price_s - 0.6 * min(1.0, lp / budget - 1) - 0.2)
        days = delivery_days(r.best_offer.get("delivery_eta")) if r.best_offer else None
        delivery_s = 0.5 if days is None else 1 - min(days, 7) / 7
        prio = providers.get(r.best_offer["provider_id"], {}).get("priority", 100) if r.best_offer else 100
        trust_s = max(0.3, min(1.0, 1 - (prio - 5) / 100))
        r.parts = {"price": price_s, "spec": _spec_fit(r.product, intent), "rating": _rating_score(r.product),
                   "delivery": delivery_s, "trust": trust_s}
        r.score = round(100 * (W_PRICE * price_s + W_SPEC * r.parts["spec"] + W_RATING * r.parts["rating"]
                               + W_DELIVERY * delivery_s + W_TRUST * trust_s), 2)

    rows.sort(key=lambda x: x.score, reverse=True)
    _trust_top(rows)
    for i, r in enumerate(rows, start=1):
        r.rank = i
    _assign_badges(rows)
    for r in rows:
        r.reason = _reason(r, providers)
    return rows


def _trust_top(rows: list[Ranked]) -> None:
    """An unrated product never takes best_overall from a solidly reviewed one (moved in place)."""
    top = rows[0]
    if not is_unrated(top.product.get("rating"), top.product.get("review_count")):
        return
    for i, r in enumerate(rows[1:], start=1):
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


def _reason(r: Ranked, providers: dict[str, dict]) -> str:
    """Why this product ranks here. White-label: never names a store, provider or domain."""
    bits = []
    o = r.best_offer
    if o:
        if o.get("price") is not None:
            price = money(float(o["price"]), o.get("currency"))
            bits.append(f"{price}, lowest of {r.store_count} stores" if r.store_count > 1 else price)
        if o.get("original_price") and o.get("price") and float(o["original_price"]) > float(o["price"]) * 1.03:
            pct = round(100 * (1 - float(o["price"]) / float(o["original_price"])))
            bits.append(f"-{pct}%")
        if o.get("shipping_cost") in (0, 0.0, "0"):
            bits.append("free delivery")
        if o.get("delivery_eta"):
            bits.append(f"delivery {o['delivery_eta']}")
    if r.product.get("rating") is not None:
        rc = r.product.get("review_count")
        bits.append(f"{float(r.product['rating']):.1f}★" + (f" ({rc:,} reviews)" if rc else ""))
    return ", ".join(bits) or "Available from a trusted store"
