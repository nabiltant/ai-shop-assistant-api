"""Public products: what people without an account see and search. The products come from everybody's searches, so only
product and offer facts may leave this module, never who searched, what they typed or where they live.

One bounded snapshot of the catalog (newest offers of known stores) is kept in memory for SNAPSHOT_S and every request
is answered from it: the database load does not grow with the traffic and the search text never reaches the database.

Users' phones report many of the offers, and a phone can lie: app/core/provenance.py says whose reports are public."""

import asyncio
import logging
import math
import re
import time
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from statistics import median
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from app.agent.known_stores import is_known_host
from app.agent.safe_text import one_line, safe_url
from app.config import get_settings
from app.core import device_fetch, provenance, ranking, regions, relevance
from app.core.categories import known_categories
from app.core.links import localize_url
from app.core.schemas import clean_images, clean_title
from app.db import repo
from app.db.postgrest import DBError, db, eq, gte, in_

log = logging.getLogger(__name__)

PAGE_SIZE = 12
SNAPSHOT_S = 120.0
SNAPSHOT_OLD_S = 900.0  # an older snapshot is not shown while a new one loads
DB_PAGE, DB_PAGES, MAX_OFFERS = 1000, 10, 5000  # rows per call (Supabase's limit), calls and offers per snapshot
MAX_COUNTRIES, MAX_LISTS = 64, 300  # countries and finished lists (country + search words) that are kept
MAX_LIST = 50 * PAGE_SIZE + 1  # no page after 50 exists
MIN_QUERY, MAX_WORDS = 2, 8
SEARCH_THREADS = 2
MAX_DETAILS, DETAIL_OFFERS, DETAIL_ROWS = 500, 20, 50

MIN_DISCOUNT, MAX_DISCOUNT = 0.10, 0.80  # below: noise; above: a made-up "old price"
MIN_PRICE_SHARE = 0.3  # an offer far below the usual price of the same product is a wrong or fake one
TOP_RATING, TOP_REVIEWS = 4.3, 100

OFFER_COLS = ("id,product_id,provider_id,url,price,original_price,currency,shipping_cost,in_stock,last_checked_at,"
              "ships_to,meta")
# offers a trusted writer has seen (the same rule as provenance.public_row, so the others take no place in the snapshot)
PUBLIC_FILTER = "(meta->source->>trusted.is.null,meta->source->>trusted.eq.true,meta->public.not.is.null)"
CARD_COLS = "id,title,brand,model,images,rating,review_count"

# Query parameters a product page may need. All others go: links were stored from the pages of real users and can carry
# their tracking or session ids.
_URL_PARAMS = {"id", "pid", "productid", "product_id", "sku", "skuid", "variant", "var", "v1", "color", "size"}
_URL_VALUE = re.compile(r"[\w.-]{1,40}")
_NEEDS = {"amazon": re.compile(r"/dp/[A-Z0-9]{10}$"), "ebay": re.compile(r"/itm/"),
          "aliexpress": re.compile(r"/item/\d+\.html$")}

# Image servers of the known shops. Photos on a shop's own site are fine too (known_stores.is_known_host).
_IMAGE_HOSTS = ("media-amazon.com", "images-amazon.com", "ssl-images-amazon.com", "ebayimg.com", "aliexpress-media.com",
                "alicdn.com", "etsystatic.com", "jumia.is", "fnac-static.com", "zara.net", "mediadecathlon.com",
                "walmartimages.com", "bbystatic.com", "target.scene7.com", "assets.mmsrg.com", "ztat.net",
                "neweggimages.com", "kwcdn.com", "nooncdn.com", "ltwebstatic.com")
_IMAGE_FILE = re.compile(r"\.(?:jpe?g|png|webp|avif|gif)$", re.IGNORECASE)
_IMAGE_PARAMS = {"w", "h", "width", "height", "f", "format"}

# Words that ask for an accessory, a film, a used item ...: only then a "noise" product is an answer
_NOISE_WORDS = set().union(
    relevance.ACCESSORY_NOUNS, relevance.PART_NOUNS, relevance.JUNK_TOKENS_STRONG, relevance.JUNK_TOKENS_SPECIFIC,
    relevance.DEFECT_OPTOUT, relevance.LOT_OPTOUT, relevance.MEDIA_OPTOUT, {"accessory", "accessories", "accessoires"},
    *(opt for _name, _tokens, _phrases, opt in relevance.WRONG_CATEGORY_RULES))

# Sex products are never public. Whole words / phrases of the normalized title: "unisex", "Essex", "adult size" stay.
_ADULT_WORDS = {
    "sex", "sexe", "sexo", "sexual", "sextoy", "sextoys", "vibrator", "vibrators", "vibromasseur", "vibrador",
    "vibratore", "dildo", "dildos", "gode", "godemichet", "consolador", "masturbator", "masturbateur", "masturbador",
    "fleshlight", "onahole", "buttplug", "bdsm", "fetish", "fetisch", "bondage", "erotic", "erotik", "erotique",
    "erotico", "erotica", "porn", "porno", "pornographic", "xxx", "hentai", "nsfw", "anal", "clitoral", "clitoris",
    "clitoridien", "penis", "vagina", "condom", "condoms", "kondom", "kondome", "preservatif", "preservatifs",
    "preservativos", "viagra", "cialis", "kamagra", "aphrodisiac", "aphrodisiaque", "orgasm", "جنسي", "جنسية"}
_ADULT_PHRASES = ("butt plug", "cock ring", "love doll", "strap on dildo", "nipple clamp", "nipple clamps",
                  "lubrifiant intime", "intimate lubricant", "personal lubricant", "adult toy", "adult toys",
                  "jouet pour adulte", "crotchless", "g spot")

# the shops of the feed without a search: a guest may be in any country. Local shops show in search results.
_GLOBAL_SHOPS = frozenset({"amazon", "ebay", "aliexpress", "etsy.com"})

# how near an offer is to a country
OWN, SHIPS, WORLD, FAR = 3, 2, 1, 0


@dataclass(slots=True)
class Offer:
    store: str
    shop: str  # one key per shop: amazon.de and amazon.fr are the same shop
    host: str
    home: str | None
    url: str
    price: float
    currency: str
    original_price: float | None
    eur: float  # price + shipping, only to compare
    by_server: bool  # our server read the price
    ships: dict[str, bool]
    checked_at: str


@dataclass(slots=True)
class Item:
    row: dict
    text: str  # " words of title and brand", for the search
    signature: str
    noise: bool  # accessories, stickers, films, gift cards ...
    noise_words: frozenset[str]  # its words that a search must hold to get a noise product
    images: list[str]
    offers: list[Offer] = field(default_factory=list)


@dataclass(slots=True)
class Pick:
    item: Item
    offer: Offer
    near: int
    badge: str | None
    score: float


@dataclass
class _State:
    items: list[Item] | None = None
    loaded: float = 0.0
    loading: asyncio.Task | None = None
    picks: OrderedDict[str, list[Pick]] = field(default_factory=OrderedDict)  # per country
    lists: OrderedDict[tuple, list[Pick]] = field(default_factory=OrderedDict)  # per country + search words
    threads: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(SEARCH_THREADS))
    details: dict[str, tuple[float, tuple[dict, list[Offer]] | None]] = field(default_factory=dict)


_state = _State()


def reset() -> None:
    global _state
    _state = _State()


# --------------------------------------------------------------------------------------------------------- one offer
def _clean_url(url: object) -> str | None:
    """The stored link without tracking, or None when it is not a safe link to one product."""
    link = safe_url(url)
    if not link or len(link) > 2000 or relevance.is_search_url(link) or device_fetch.is_search_url(link):
        return None
    try:
        u = urlsplit(link)
        if u.username or u.password or u.port not in (None, 80, 443):
            return None
    except ValueError:
        return None
    family = device_fetch.family_of_host(u.hostname)
    if family == "amazon" and not regions.site_family(u.hostname):
        return None
    if family in ("amazon", "aliexpress"):  # the country changes only the Amazon site, see links.py
        link = localize_url(link, regions.site_family(u.hostname))
        u = urlsplit(link)
    if u.path in ("", "/") or (family in _NEEDS and not _NEEDS[family].search(u.path)):
        return None
    query = [(k, v) for k, v in parse_qsl(u.query) if k.lower() in _URL_PARAMS and _URL_VALUE.fullmatch(v)]
    return urlunsplit((u.scheme, u.netloc, u.path, urlencode(query), ""))


def _offer(row: dict, provider: dict | None, oldest: datetime) -> Offer | None:
    """The public view of an offer row; None when it may not be shown to anybody."""
    row = provenance.public_row(row)
    if row is None:
        return None
    price, currency = row.get("price"), str(row.get("currency") or "").upper()
    checked = repo._parse_ts(row.get("last_checked_at"))
    if (not provider or price is None or float(price) <= 0 or not re.fullmatch(r"[A-Z]{3}", currency)
            or row.get("in_stock") is False or checked is None or checked < oldest):
        return None
    url = _clean_url(row.get("url"))
    host = (urlsplit(url).hostname or "").removeprefix("www.") if url else ""
    if not url or not is_known_host(host) or regions.is_local_only(host, known_categories(host)):
        return None  # classifieds: everybody can write an ad there
    price, old = float(price), float(row.get("original_price") or 0)
    domain = str(provider.get("domain") or "").lower().removeprefix("www.")
    ships = row.get("ships_to") if isinstance(row.get("ships_to"), dict) else {}
    ships = {regions.cc(c): v.get("ok") for c, v in ships.items() if isinstance(v, dict) and not v.get("new")}
    return Offer(
        # an "amazon_de" row can hold an amazon.fr page: the link says which shop it is
        store=str(provider.get("name") or host) if host == domain else host[:1].upper() + host[1:],
        shop=device_fetch.family_of_host(host) or host, host=host,
        # the provider's country comes last: some rows have a wrong one (kleinanzeigen.de as a Moroccan shop)
        home=(regions.site_family(host) or regions.domain_country(host) or regions.cc(provider.get("country")) or None),
        url=url, price=price, currency=currency,
        original_price=old if price < old <= price / (1 - MAX_DISCOUNT) else None,
        eur=ranking.landed_price({**row, "currency": currency}) or price,
        by_server=provenance.read_by_server(row.get("meta")),
        ships={c: v for c, v in ships.items() if isinstance(v, bool)},
        checked_at=checked.replace(hour=0, minute=0, second=0, microsecond=0).isoformat())  # the day is enough


def _nearness(offer: Offer, country: str) -> int | None:
    """OWN / SHIPS / WORLD / FAR, None = never shown in this country."""
    ships, own = offer.ships.get(country), offer.home in regions.home_countries(country)
    if ships is False:
        return None
    if own:
        return OWN
    if ships:
        return SHIPS
    if offer.home is None or offer.host in (regions.GLOBAL_AMAZON, regions.GLOBAL_EBAY):
        return WORLD
    return WORLD if offer.home in regions.affinity(country) else FAR


def _drop_absurd(offers: list[Offer]) -> list[Offer]:
    """Without the offers that cost far less than the other offers of the same product.
    A price our server read stays."""
    def fair(i: int, o: Offer) -> bool:
        rest = [x.eur for j, x in enumerate(offers) if j != i]
        return o.by_server or not rest or o.eur >= MIN_PRICE_SHARE * median(rest)

    return [o for i, o in enumerate(offers) if fair(i, o)]


# ------------------------------------------------------------------------------------------------------ one product
def _images(urls: object) -> list[str]:
    """The photos that lie on a known shop's own servers, without needless query values."""
    out = []
    for link in clean_images(urls):
        try:
            u = urlsplit(link)
            if u.username or u.password or u.port not in (None, 443):
                continue
        except ValueError:
            continue
        host = (u.hostname or "").lower()
        if any(host == d or host.endswith("." + d) for d in _IMAGE_HOSTS):
            pass
        elif not is_known_host(host) or not _IMAGE_FILE.search(u.path):
            continue
        query = [(k, v) for k, v in parse_qsl(u.query) if k.lower() in _IMAGE_PARAMS and _URL_VALUE.fullmatch(v)]
        out.append(urlunsplit(("https", host, u.path, urlencode(query), "")))
    return list(dict.fromkeys(out))


def _is_noise(title: str, url: str) -> bool:
    return bool(relevance.is_accessory(title) or relevance.junk_kind(title) or relevance.media_kind(title, [url])
                or relevance.wrong_category(title))


def _is_adult(text: str) -> bool:
    padded = f" {text} "
    return not _ADULT_WORDS.isdisjoint(padded.split()) or any(f" {p} " in padded for p in _ADULT_PHRASES)


def _text(row: dict) -> tuple[str, str | None]:
    """(title, brand) as plain single lines."""
    return one_line(clean_title(row.get("title")), 300), one_line(row.get("brand"), 100) or None


def _hidden(title: str, brand: str | None) -> bool:
    """Not a product, or not one for everybody's eyes."""
    return (not title or bool(relevance.search_page_kind(title))
            or _is_adult(relevance.normalize(f"{title} {brand or ''}")))


# ------------------------------------------------------------------------------------------------------- the snapshot
def _build(rows: list[dict], providers: dict[str, dict], oldest: datetime) -> list[Item]:
    """Everything that is the same for all requests is worked out here, once per snapshot."""
    products: dict[str, dict] = {}
    offers: dict[str, dict[str, Offer]] = {}
    for row in rows:
        offer = _offer(row, providers.get(row.get("provider_id")), oldest)
        if offer and row.get("product"):
            products[row["product"]["id"]] = row["product"]
            offers.setdefault(row["product"]["id"], {}).setdefault(row["id"], offer)
    items = []
    for pid, p in products.items():
        title, brand = _text(p)
        images = _images(p.get("images"))
        if not images or _hidden(title, brand):  # a card without a photo is never shown
            continue
        words = relevance.normalize(f"{title} {brand or ''}")
        kept = _drop_absurd(list(offers[pid].values()))
        items.append(Item(
            row={**p, "title": title}, text=" " + words, images=images,
            signature=relevance.title_signature(title, brand, p.get("model")), offers=kept,
            noise=_is_noise(title, kept[0].url), noise_words=frozenset(_NOISE_WORDS.intersection(words.split()))))
    return items


def _oldest() -> datetime:
    return datetime.now(UTC) - timedelta(days=get_settings().public_max_age_days)


async def _load() -> None:
    oldest = _oldest()
    providers = {k: p for k, p in (await repo.providers_by_id()).items() if is_known_host(p.get("domain"))}
    rows: list[dict] = []
    per_account: Counter = Counter()
    limit = get_settings().public_max_offers_per_account
    for page in range(DB_PAGES if providers else 0):
        got = await db.select(
            "offers", columns=f"{OFFER_COLS},product:products!inner({CARD_COLS})",
            filters={"provider_id": in_(providers), "price": gte(0.01), "in_stock": "not.is.false",
                     "last_checked_at": gte(oldest.isoformat()), "or": PUBLIC_FILTER},
            order="last_checked_at.desc,id.desc", limit=DB_PAGE, offset=page * DB_PAGE)
        for row in got:
            meta = row.get("meta")
            if not provenance.was_public(meta):
                continue
            # a row with the kept price of an earlier writer does not count for the phone that wrote last
            account = provenance.account_of(meta) if provenance.is_trusted(meta) else None
            per_account[account] += 1
            if account is None or per_account[account] <= limit:
                rows.append(row)
        if len(got) < DB_PAGE or len(rows) >= MAX_OFFERS:
            break
    _state.items = await asyncio.to_thread(_build, rows[:MAX_OFFERS], providers, oldest)
    _state.loaded = time.monotonic()
    _state.picks.clear()
    _state.lists.clear()


def _loaded(task: asyncio.Task) -> None:
    if _state.loading is task:
        _state.loading = None
    if not task.cancelled() and task.exception():
        log.warning("public products not refreshed: %s", type(task.exception()).__name__)


async def _items() -> list[Item]:
    """The snapshot. A slightly old one is answered at once while one task loads the next."""
    age = time.monotonic() - _state.loaded
    if _state.items is not None and age < SNAPSHOT_S:
        return _state.items
    if _state.loading is None:
        _state.loading = asyncio.create_task(_load())
        _state.loading.add_done_callback(_loaded)
    if _state.items is None or age >= SNAPSHOT_OLD_S:
        try:
            await asyncio.shield(_state.loading)
        except httpx.HTTPError as e:
            raise DBError(503, type(e).__name__, "load public products") from e
    return _state.items or []


# ------------------------------------------------------------------------------------------------- list and search
def _pick(item: Item, country: str, shops: frozenset[str] | None = None) -> Pick | None:
    """The offer this country sees first (nearest, then cheapest) and what is special about it."""
    near = [(n, o) for o in item.offers
            if (shops is None or o.shop in shops) and (n := _nearness(o, country)) is not None]
    if not near:
        return None
    top = max(n for n, _ in near)
    offer = min((o for n, o in near if n == top), key=lambda o: o.eur)
    discount = 1 - offer.price / offer.original_price if offer.original_price else 0.0
    rating, reviews = float(item.row.get("rating") or 0), int(item.row.get("review_count") or 0)
    others = [o.eur for _, o in near if o.shop != offer.shop]
    badge = None
    if discount >= MIN_DISCOUNT:
        badge = "deal"
    elif rating >= TOP_RATING and reviews >= TOP_REVIEWS:
        badge = "top_rated"
    elif others and offer.eur < min(others):
        badge = "best_price"
    score = discount + rating / 5 * min(1.0, math.log10(reviews + 1) / 4) + (0.1 if others else 0)
    score += 0.3 if item.images else 0  # a card with a photo is more useful
    return Pick(item, offer, top, badge, score)


def _ordered(picks: list[Pick]) -> list[Pick]:
    """Nearest first; inside one step the shops take turns, the best product of each first. No product twice."""
    turn: Counter = Counter()
    seen: set[str] = set()
    out = []
    for p in sorted(picks, key=lambda p: (-p.near, -p.score, p.item.row["id"])):
        if p.item.signature in seen:
            continue
        seen.add(p.item.signature)
        out.append((-p.near, turn[p.near, p.offer.shop], p))
        turn[p.near, p.offer.shop] += 1
    return [p for *_, p in sorted(out, key=lambda x: x[:2])]


def _matches(picks: list[Pick], words: tuple[str, ...]) -> list[Pick]:
    starts = [" " + relevance._singular(w) for w in words]
    return [p for p in picks if all(w in p.item.text for w in starts)
            and (not p.item.noise or not p.item.noise_words.isdisjoint(words))]


def _find(items: list[Item], picks: list[Pick] | None, country: str,
          words: tuple[str, ...]) -> tuple[list[Pick], list[Pick]]:
    """(what this country sees of every product, the ordered list for these words). Runs in a thread."""
    if picks is None:
        picks = [p for i in items if (p := _pick(i, country))]
    if words:
        found = _matches(picks, words)
    else:
        found = [p for i in items
                 if not i.noise and (p := _pick(i, country, _GLOBAL_SHOPS)) and p.badge]
    return picks, _ordered(found)[:MAX_LIST]


def _keep(cache: OrderedDict, key: object, value: list, limit: int) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > limit:
        cache.popitem(last=False)


async def _list(country: str, words: tuple[str, ...]) -> list[Pick]:
    """The ordered products for these words (none: global specials). At most SEARCH_THREADS lists are made at once."""
    state, key = _state, (country, words)
    await _items()
    if (hit := state.lists.get(key)) is not None:
        state.lists.move_to_end(key)
        return hit
    async with state.threads:
        if (hit := state.lists.get(key)) is not None:  # worked out while this request waited
            return hit
        items = state.items or []
        picks, found = await asyncio.to_thread(_find, items, state.picks.get(country), country, words)
        if items is state.items:  # no new snapshot in between
            _keep(state.picks, country, picks, MAX_COUNTRIES)
            _keep(state.lists, key, found, MAX_LISTS)
    return found


def _facts(row: dict) -> dict:
    return {"id": row["id"], "title": row["title"],
            "rating": row.get("rating"), "review_count": row.get("review_count")}


async def cards(country: str, q: str, page: int) -> tuple[list[dict], bool]:
    """(products of this page, is there a next page)."""
    words: tuple[str, ...] = ()
    if q:
        words = tuple(sorted(dict.fromkeys(relevance.tokens(q)[:MAX_WORDS]))) if len(q) >= MIN_QUERY else ()
        if not words:
            return [], False
    country, start = regions.cc(country), (page - 1) * PAGE_SIZE
    ordered = await _list(country, words)
    return [{**_facts(p.item.row), "image": next(iter(p.item.images), None),
             "price": p.offer.price, "currency": p.offer.currency, "original_price": p.offer.original_price,
             "badge": p.badge, "local": p.near >= SHIPS, "url": localize_url(p.offer.url, country)}
            for p in ordered[start:start + PAGE_SIZE]], len(ordered) > start + PAGE_SIZE


# -------------------------------------------------------------------------------------------------------- one product
async def _detail(product_id: str) -> tuple[dict, list[Offer]] | None:
    hit = _state.details.get(product_id)
    if hit and time.monotonic() - hit[0] < SNAPSHOT_S:
        return hit[1]
    try:
        providers = await repo.providers_by_id()
        row, offers = await asyncio.gather(
            db.select_one("products", columns=CARD_COLS, filters={"id": eq(product_id)}),
            db.select("offers", columns=OFFER_COLS, filters={"product_id": eq(product_id)},
                      order="last_checked_at.desc", limit=DETAIL_ROWS))
    except httpx.HTTPError as e:
        raise DBError(503, type(e).__name__, "load public product") from e
    oldest = _oldest()
    ok = _drop_absurd([o for r in offers if (o := _offer(r, providers.get(r["provider_id"]), oldest))])
    found = None
    if row and ok:
        title, brand = _text(row)
        images = _images(row.get("images"))
        if images and not _hidden(title, brand):
            found = {**row, "title": title, "brand": brand, "images": images}, ok
    if len(_state.details) >= MAX_DETAILS:
        _state.details.pop(next(iter(_state.details)))
    _state.details[product_id] = (time.monotonic(), found)
    return found


async def product(product_id: str, country: str) -> dict | None:
    """The product page; None = unknown, or no offer this country may see."""
    country = regions.cc(country)
    found = await _detail(product_id)
    if not found:
        return None
    row, offers = found
    near = sorted(((n, o) for o in offers if (n := _nearness(o, country)) is not None),
                  key=lambda x: (-x[0], x[1].eur))
    if not near:
        return None
    # no description: it is free text that mostly came from phones, and nothing says which one did not
    return {**_facts(row), "brand": row["brand"], "description": None, "images": row["images"],
            "offers": [{"store": o.store, "price": o.price, "currency": o.currency,
                        "original_price": o.original_price, "url": localize_url(o.url, country),
                        "local": n >= SHIPS, "checked_at": o.checked_at} for n, o in near[:DETAIL_OFFERS]]}
