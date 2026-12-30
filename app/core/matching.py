"""Product dedupe across stores + catalog upserts."""

import hashlib
import logging
import re
from datetime import UTC, datetime, timedelta

from app.config import get_settings
from app.core import fx, provenance
from app.core.provenance import SERVER, Writer
from app.core.regions import cc, store_currency
from app.core.schemas import DiscoverItem, clean_images, clean_title
from app.db.postgrest import db, eq

log = logging.getLogger(__name__)

_NOISE = re.compile(r"\b(new|neu|nouveau|2024|2025|2026|edition|version|with|mit|avec|and|und|et|the|for|für|pour)\b")


def _norm(s: str | None) -> str:
    s = (s or "").lower()
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def fingerprint(item: DiscoverItem) -> str:
    if item.gtin and re.fullmatch(r"\d{8,14}", item.gtin.strip()):
        return f"gtin:{item.gtin.strip().zfill(14)}"
    if item.brand and item.model:
        return f"bm:{_norm(item.brand)}|{_norm(item.model).replace(' ', '')}"
    tokens = _NOISE.sub(" ", _norm(item.title)).split()
    return "t:" + " ".join(sorted(dict.fromkeys(tokens))[:10])


MAX_IMAGES = 12


def merge_images(existing: list[str] | None, *new) -> list[str]:
    """Existing images stay (and keep their order); new ones are appended, deduped, up to MAX_IMAGES."""
    have = clean_images(list(existing or []), limit=MAX_IMAGES)  # also drops logos stored by older versions
    for u in clean_images(*new, limit=MAX_IMAGES * 2):
        if len(have) >= MAX_IMAGES:
            break
        if u not in have:
            have.append(u)
    return have


def _now() -> str:
    return datetime.now(UTC).isoformat()


async def upsert_item(item: DiscoverItem, provider: dict, currency: str,
                      country: str | None = None, *, writer: Writer = SERVER) -> tuple[dict, dict | None]:
    """Create/merge the product and its offer for one discovered listing. Returns (product, offer).
    `country` (the user's) stores what the phone saw about shipping into `offers.ships_to[country]`.
    `writer`: who read the listing. A phone that is not trusted changes nothing on a product others know, and the first
    trusted writer replaces what such a phone said about a product (app/core/provenance.py)."""
    fp = fingerprint(item)
    if provider.get("private_to"):  # a shop only this user typed: never joined with a product other users see
        fp = f"u:{hashlib.sha256(str(provider['private_to']).encode()).hexdigest()[:16]}:{fp}"
    new_product = {
        "fingerprint": fp,
        "title": item.title[:300],
        "brand": item.brand,
        "model": item.model,
        "gtin": item.gtin,
        "images": clean_images(item.image, item.images),
        "rating": item.rating,
        "review_count": item.review_count,
    }
    created = await db.insert("products", new_product, upsert=True, on_conflict="fingerprint", ignore_duplicates=True)
    old = None
    if created:
        product = created[0]
    else:
        product = await db.select_one("products", filters={"fingerprint": eq(fp)})
        if product is None:  # extremely unlikely race; let the caller skip it
            raise RuntimeError(f"product {fp} vanished")
        offers = await _offers_of(product["id"])
        old = next((o for o in offers if o.get("provider_id") == provider["id"] and o.get("url") == item.url), None)
        shared = any(provenance.was_public(o.get("meta")) for o in offers)
        patch = {}
        if writer.trusted and offers and not shared:
            patch = {**new_product, "description": None, "specs": {}, "pros": [], "cons": []}
            patch.pop("fingerprint")
        elif writer.trusted or not shared:
            merged = merge_images(product.get("images"), item.image, item.images)
            if merged != (product.get("images") or []):
                patch["images"] = merged
            if (title := clean_title(product.get("title"))) and title != product.get("title"):
                patch["title"] = title  # stored as "SponsoredFishing Lures ..." by older versions
            for k in ("brand", "model", "gtin"):
                if getattr(item, k) and not product.get(k):
                    patch[k] = getattr(item, k)
            if item.rating is not None and product.get("rating") is None:
                patch["rating"], patch["review_count"] = item.rating, item.review_count
        if patch:
            await db.update("products", patch, {"id": eq(product["id"])})
            product |= patch

    offer = None
    if item.url:
        values = {
            "product_id": product["id"],
            "provider_id": provider["id"],
            "url": item.url,
            "price": item.price,
            "currency": offer_currency(item, provider, currency),
            "last_checked_at": _now(),
        }
        if item.currency_source:
            values["currency_source"] = db_currency_source(item.currency_source)
        old_meta = (old or {}).get("meta")
        if is_price_verify_store(provider) and (provenance.is_trusted(old_meta) or not writer.trusted):
            _keep_verified_price(values, old_meta)
        values["meta"] = await provenance.next_meta(old, writer, listing=True)
        if country and item.ships_to_user is not None:
            values["ships_to"] = merged_ships((old or {}).get("ships_to"), country, item.ships_to_user,
                                              item.shipping_text, writer)
        rows = await _insert_offer(values)
        offer = rows[0] if rows else None
    return product, offer


# offers.currency_source has a DB check constraint (page | meta | symbol | unknown). A currency the API filled in
# itself (host-native / canonical requested, see device_fetch.finish_currency) is stored as 'unknown': the page did
# not say it. Recommended migration: allow 'host' and 'requested' too, then drop this mapping.
DB_CURRENCY_SOURCES = ("page", "meta", "symbol", "unknown")


def db_currency_source(src: str | None) -> str | None:
    return src if src in DB_CURRENCY_SOURCES or src is None else "unknown"


def offer_currency(item: DiscoverItem, provider: dict, currency: str) -> str | None:
    """The currency an offer's price is really in. The item's own currency wins; a single-currency store
    (`providers.country`) is a safe fallback. Smart browsing items always carry one when they have a price (page
    -> host -> canonical requested, device_fetch.finish_currency); a price-less listing keeps no currency."""
    if item.currency:
        return item.currency
    fixed = store_currency(provider)
    if fixed:
        return fixed
    if item.currency_source == "unknown" and item.price is None:
        return None
    return currency


# Optional offer columns: currency_source (20261218000100_device_fetch_resident.sql), ships_to
# (20261222000000_shipping_docs.sql) and meta (20261224000000_price_verification.sql). Without the migration the API
# keeps working: the first write PostgREST rejects
# drops the column and it is not sent again.
OPTIONAL_OFFER_COLS = ("currency_source", "ships_to", "meta")
_missing_cols: set[str] = set()


def _strip(values: dict) -> dict:
    return {k: v for k, v in values.items() if k not in _missing_cols}


def _note_missing(e: Exception) -> bool:
    msg = str(e)
    new = {c for c in OPTIONAL_OFFER_COLS if re.search(rf"\b{c}\b", msg)} - _missing_cols
    _missing_cols.update(new)
    return bool(new)


# ---------------------------------------------------------------------------------------- price verification
# Marketplaces with several prices per product (SKU / colour / bundle): the search card shows one price, the product
# page the DEFAULT SKU's. The page is what the user sees when opening the offer, so a verified page price wins over a
# listing price that differs by more than `price_verify_tolerance` (after fx). The old listing value stays in
# `offers.meta.price_listing`; a verified price is sticky for VERIFIED_TTL (a later search of the same product must
# not write the stale card price over it again).
VERIFIED_TTL = timedelta(hours=12)
_CERTAIN_SOURCES = ("page", "meta", "symbol", "host")  # a real reading of the page (never 'requested' / unknown)


def certain_currency(item: dict) -> bool:
    return item.get("currency_source") in _CERTAIN_SOURCES


def _roots(domain: str | None) -> set[str]:
    parts = (domain or "").lower().removeprefix("www.").split(".")
    return {x for x in parts[:-1] if x}


def is_price_verify_store(provider: dict | None, market_notes: str | None = None) -> bool:
    """PRICE_VERIFY_STORES (AliExpress, Alibaba, Temu, Shein, Banggood by default; provider ids / domain roots) +
    stores whose market notes say they are a generic marketplace (not Amazon / eBay: their cards are exact)."""
    s = get_settings()
    if not s.price_verify or not provider:
        return False
    listed = {x.strip().lower() for x in s.price_verify_stores.split(",") if x.strip()}
    pid = str(provider.get("id") or "").lower()
    roots = _roots(provider.get("domain"))
    if pid in listed or pid.split("_")[0] in listed or roots & listed:
        return True
    notes = (market_notes or "").lower()
    return bool(s.price_verify_marketplaces and "marketplace" in notes and not pid.startswith(("amazon", "ebay"))
                and not roots & {"amazon", "ebay"})


def _fresh(ts: str | None, now: datetime | None = None) -> bool:
    try:
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return False
    return (now or datetime.now(UTC)) - t < VERIFIED_TTL


def verified_recently(offer: dict) -> bool:
    meta = offer.get("meta") if isinstance(offer.get("meta"), dict) else {}
    return bool(meta.get("price_verified_at") and _fresh(meta["price_verified_at"]))


def _keep_verified_price(values: dict, meta: object) -> None:
    """The listing price must not overwrite a page price that was verified a moment ago (in place on `values`)."""
    if not isinstance(meta, dict) or meta.get("verify") != "overwritten" or not _fresh(meta.get("price_verified_at")):
        return
    page = meta.get("price_page") or {}
    if page.get("price") is not None and page.get("currency"):
        values["price"], values["currency"] = page["price"], page["currency"]
        values["currency_source"] = db_currency_source(page.get("source"))


def judge_price(listing: tuple[float | None, str | None], page: tuple[float | None, str | None],
                tolerance: float) -> tuple[str, float | None]:
    """('overwrite' | 'keep' | 'skip', relative difference after fx). The page price needs a real currency; a
    missing / unconvertible listing price is simply replaced by the page price."""
    p_price, p_cur = page
    if p_price is None or not p_cur or p_price <= 0:
        return "skip", None
    l_price, l_cur = listing
    if l_price is None or not l_cur or l_price <= 0:
        return "overwrite", None
    a, b = fx.to_eur(l_price, l_cur), fx.to_eur(p_price, p_cur)
    if not a or not b:
        return "overwrite", None
    diff = abs(b - a) / a
    return ("overwrite" if diff > tolerance else "keep"), round(diff, 4)


async def apply_verified_price(offer: dict, page: dict, *, tolerance: float | None = None,
                               country: str | None = None, writer: Writer = SERVER) -> dict:
    """Compare the price the PRODUCT PAGE shows (read by the user's own phone, `page` = a cleaned device item) with the
    offer's listing price and write the verdict. Over `tolerance` (default PRICE_VERIFY_TOLERANCE, 25 %) after fx the
    offer price / currency become the page's (`meta.price_listing` keeps the old value, the mismatch is logged); under
    it the listing price stays. Either way `meta.price_verified_at`, `meta.price_page` and the SKU range
    (`price_min` / `price_max`, same currency as the page price) are stored. A page price without a real currency
    (never 'requested' / unknown) is ignored: a verified price is never labelled with a guessed currency.
    Returns {action: overwritten | kept | skipped, diff, price, currency}."""
    tol = get_settings().price_verify_tolerance if tolerance is None else tolerance
    price, cur = page.get("price"), page.get("currency")
    if not certain_currency(page):
        return {"action": "skipped", "reason": "page currency not read from the page"}
    verdict, diff = judge_price((offer.get("price"), offer.get("currency")), (price, cur), tol)
    if verdict == "skip":
        return {"action": "skipped", "reason": "no page price"}
    now = _now()
    meta = {**await provenance.next_meta(offer, writer, listing=False), "price_verified_at": now,
            "price_page": {"price": price, "currency": cur, "source": page.get("currency_source")},
            "verify": "overwritten" if verdict == "overwrite" else "kept"}
    for k in ("price_min", "price_max"):
        if page.get(k) is not None:
            meta[k] = page[k]
    if page.get("price_min") is not None or page.get("price_max") is not None:
        meta["price_range_currency"] = cur
    values: dict = {"meta": meta, "last_checked_at": now}
    if verdict == "overwrite":
        meta["price_listing"] = {"price": offer.get("price"), "currency": offer.get("currency"),
                                 "source": offer.get("currency_source")}
        values |= {"price": price, "currency": cur, "currency_source": db_currency_source(page.get("currency_source"))}
        if page.get("original_price") is not None:
            values["original_price"] = page["original_price"]
        log.warning("price mismatch on %s: listing %s %s vs page %s %s (diff %s): page price wins",
                    str(offer.get("url"))[:100], offer.get("price"), offer.get("currency"), price, cur,
                    f"{diff:.0%}" if diff is not None else "n/a")
    if offer.get("id"):
        await _update_offer(values, offer["id"])
    if country and page.get("ships_to_user") is not None and offer.get("id"):
        await record_shipping(offer["id"], country, page["ships_to_user"], page.get("shipping_text"), writer)
    return {"action": "overwritten" if verdict == "overwrite" else "kept", "diff": diff, "price": price,
            "currency": cur}


def ships_entry(ships: bool, text: str | None = None) -> dict:
    return {"ok": ships, "at": _now(), **({"text": text[:160]} if text else {})}


def merged_ships(cur: object, country: str, ships: bool, text: str | None, writer: Writer = SERVER) -> dict:
    """The offer's `ships_to` map with this country's fresh answer merged in (other countries stay). The answer of a
    phone that is not trusted is marked "new" and never replaces a trusted one."""
    cur = cur if isinstance(cur, dict) else {}
    have = cur.get(cc(country))
    if writer.trusted:
        return {**cur, cc(country): ships_entry(ships, text)}
    if have and not (isinstance(have, dict) and have.get("new")):
        return cur
    return {**cur, cc(country): {**ships_entry(ships, text), "new": True}}


async def record_shipping(offer_id: str | None, country: str | None, ships: bool | None,
                          text: str | None = None, writer: Writer = SERVER) -> None:
    """A product page read by the phone said whether the store ships to the user's country: merge it into the offer."""
    if not offer_id or not country or ships is None or "ships_to" in _missing_cols:
        return
    try:
        row = await db.select_one("offers", columns="ships_to", filters={"id": eq(offer_id)})
        await db.update("offers", {"ships_to": merged_ships((row or {}).get("ships_to"), country, ships, text, writer)},
                        {"id": eq(offer_id)})
    except Exception as e:  # noqa: BLE001
        if not _note_missing(e):
            raise


async def _offers_of(product_id: str) -> list[dict]:
    """The product's offers with everything a later write must keep."""
    for _ in range(len(OPTIONAL_OFFER_COLS) + 1):
        cols = [c for c in ("ships_to", "meta") if c not in _missing_cols]
        try:
            return await db.select("offers", columns=",".join(["id", "provider_id", "url", *provenance.PUBLIC_KEYS,
                                                               *cols]), filters={"product_id": eq(product_id)})
        except Exception as e:  # noqa: BLE001 - an older DB without these columns must still work
            if not _note_missing(e):
                raise
    return []


async def _may_change(product_id: str, writer: Writer, offer_id: str | None) -> bool:
    """May this read change photos, specs, rating of the product? Not when others know the product already and the
    phone, or the link that was read (`offer_id`), is not trusted."""
    if writer.trusted and not offer_id:
        return True
    offers = await _offers_of(product_id)
    if not any(provenance.was_public(o.get("meta")) for o in offers):
        return True  # only phones that are not trusted know it: guests do not see it
    read = next((o for o in offers if o["id"] == offer_id), None)
    return writer.trusted and (read is None or provenance.was_public(read.get("meta")))


async def _insert_offer(values: dict) -> list[dict]:
    try:
        return await db.insert("offers", _strip(values), upsert=True, on_conflict="product_id,provider_id,url")
    except Exception as e:  # noqa: BLE001 - an older DB (no offers.currency_source / ships_to) must still work
        if not _note_missing(e):
            raise
        return await db.insert("offers", _strip(values), upsert=True, on_conflict="product_id,provider_id,url")


async def _update_offer(values: dict, offer_id: str) -> None:
    try:
        await db.update("offers", _strip(values), {"id": eq(offer_id)})
    except Exception as e:  # noqa: BLE001
        if not _note_missing(e):
            raise
        await db.update("offers", _strip(values), {"id": eq(offer_id)})


async def apply_enrichment(task_type: str, data: dict, *, product_id: str | None, offer_id: str | None,
                           writer: Writer | None = SERVER) -> None:
    """Write a finished enrich task into the catalog (each write is a realtime event for the app). `writer`: who read
    the data; None = it comes from the catalog itself (cache), so its source stays."""
    if task_type != "price" and product_id and writer and not await _may_change(product_id, writer, offer_id):
        return
    if task_type == "price" and offer_id:
        values = {k: data.get(k) for k in ("price", "original_price", "shipping_cost", "in_stock", "delivery_eta",
                                           "seller", "coupon") if data.get(k) is not None}
        if data.get("currency"):
            values["currency"] = data["currency"]
            if data.get("currency_source"):
                values["currency_source"] = db_currency_source(data["currency_source"])
        values["last_checked_at"] = _now()
        if writer and product_id:
            old = next((o for o in await _offers_of(product_id) if o["id"] == offer_id), None)
            if old:
                values["meta"] = meta = await provenance.next_meta(old, writer, listing=False)
                if writer.by == "server" and provenance.read_by_server(meta) and values.get("price") is not None:
                    meta["source"] = {**meta["source"], "price_at": values["last_checked_at"]}
        await _update_offer(values, offer_id)
    elif task_type == "images" and product_id and data.get("images"):
        row = await db.select_one("products", columns="images", filters={"id": eq(product_id)})
        current = (row or {}).get("images") or []
        merged = merge_images(current, data["images"])
        if merged != current:
            await db.update("products", {"images": merged}, {"id": eq(product_id)})
    elif task_type == "specs" and product_id:
        values = {k: data[k] for k in ("brand", "model", "gtin", "description") if data.get(k)}
        if isinstance(data.get("specs"), dict) and data["specs"]:
            # MERGE, never replace: a later server task must not wipe the specs the phone read off the page
            row = await db.select_one("products", columns="specs", filters={"id": eq(product_id)})
            current = (row or {}).get("specs")
            merged = dict(current) if isinstance(current, dict) else {}
            for k, v in data["specs"].items():
                if v not in (None, "") and (k not in merged or merged[k] in (None, "")):
                    merged[k] = v
            if merged != current:
                values["specs"] = dict(list(merged.items())[:60])
        if values:
            await db.update("products", values, {"id": eq(product_id)})
    elif task_type == "reviews" and product_id:
        values = {k: data[k] for k in ("rating", "review_count") if data.get(k) is not None}
        if data.get("pros"):
            values["pros"] = data["pros"][:6]
        if data.get("cons"):
            values["cons"] = data["cons"][:6]
        if values:
            await db.update("products", values, {"id": eq(product_id)})
