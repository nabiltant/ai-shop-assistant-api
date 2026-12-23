"""What a store sells vs what the user wants: a shoe search never asks a DIY shop.

`product_accepts` turns the query (its nouns first, then `intent.category`) into the store categories that sell such a
product, best first. `store_categories` reads what a store sells: the market notes ("onboarding MA [local]: sports,
fashion"), else the curated list (app/agent/known_stores.py), else the store family. `store_fit` compares both.
Everything unknown stays neutral (fit 1): a store is only dropped when we KNOW it cannot sell the product."""

import re
from functools import lru_cache

from app.core import relevance

GENERAL = "general"
MISMATCH, NEUTRAL, MATCH, SPECIALIST = 0, 1, 2, 3
GENERAL_FROM = 4  # a store with this many different categories is a department store / marketplace

# word in the notes -> one canonical category (prefix match on each comma separated part, in order)
_STORE_WORDS: tuple[tuple[str, str], ...] = (
    ("general", GENERAL), ("marketplace", GENERAL), ("department", GENERAL), ("hypermarket", "grocery"),
    ("supermarket", "grocery"), ("grocer", "grocery"), ("food", "grocery"), ("electronic", "electronics"),
    ("tech", "electronics"), ("computer", "electronics"), ("phone", "electronics"), ("photo", "electronics"),
    ("applianc", "appliances"), ("furnitur", "furniture"), ("home", "home"), ("decor", "home"), ("kitchen", "home"),
    ("shoe", "shoes"), ("fashion", "fashion"), ("cloth", "fashion"), ("apparel", "fashion"), ("sport", "sports"),
    ("outdoor", "sports"), ("beauty", "beauty"), ("cosmetic", "beauty"), ("perfum", "beauty"), ("health", "health"),
    ("pharma", "health"), ("toy", "toys"), ("kids", "toys"), ("baby", "baby"), ("garden", "garden"), ("diy", "diy"),
    ("tool", "diy"), ("hardware", "diy"), ("auto parts", "auto"), ("auto", "auto"), ("cars", "vehicles"),
    ("vehicle", "vehicles"), ("motor", "vehicles"), ("book", "books"), ("gaming", "gaming"), ("game", "gaming"),
    ("pet", "pets"), ("classified", "classifieds"), ("used", "used"), ("jewel", "fashion"), ("watch", "fashion"),
)

# product nouns (EN + FR, accent-free) -> store categories that sell them, best first
_NOUNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("shoe shoes sneaker sneakers trainers footwear boots boot sandals sandal slippers heels chaussure chaussures "
     "basket baskets bottes sandales", ("shoes", "sports", "fashion")),
    ("running jogging fitness gym football soccer basketball tennis yoga cycling bicycle bike velo treadmill dumbbell "
     "dumbbells tent camping hiking swimming swimsuit ballon tapis tente haltere halteres maillot",
     ("sports",)),
    ("shirt tshirt jacket coat dress jeans trousers pants hoodie sweater skirt socks underwear scarf belt cap hat "
     "clothes clothing veste robe pantalon chemise manteau pull jupe chaussettes vetement vetements suit costume "
     "leggings shorts djellaba caftan jersey", ("fashion", "sports")),
    ("bag handbag wallet purse watch sunglasses jewelry necklace ring bracelet earrings montre sac bijoux "
     "lunettes", ("fashion", "electronics", "sports")),
    ("backpack suitcase luggage cartable valise", ("fashion", "sports", "home", "electronics")),
    ("phone smartphone iphone telephone tablet ipad laptop computer pc macbook ordinateur monitor ecran keyboard "
     "clavier mouse souris headphones headset earbuds earphones airpods ecouteurs casque speaker enceinte charger "
     "chargeur cable usb ssd ram gpu cpu router camera drone printer imprimante tv television televiseur projector "
     "smartwatch powerbank console playstation xbox nintendo", ("electronics", "gaming")),
    ("fridge refrigerator refrigerateur freezer oven four microwave dishwasher washer dryer washing vacuum aspirateur "
     "iron kettle bouilloire toaster blender mixer airfryer fryer friteuse fan ventilateur heater radiateur "
     "conditioner climatiseur steamer cafetiere", ("appliances", "electronics", "home", "grocery")),
    ("sofa couch canape bed lit mattress matelas desk bureau chair chaise table wardrobe armoire shelf etagere "
     "cabinet bookcase", ("furniture", "home", "diy")),
    ("pillow oreiller blanket couette curtain rideau rug lamp lampe mirror miroir towel serviette bedding vase "
     "pan poele pot casserole knife cutlery plate mug", ("home", "furniture", "grocery", "diy")),
    ("drill perceuse screwdriver tournevis hammer marteau saw scie wrench toolbox paint peinture ladder echelle "
     "sander ponceuse faucet robinet plumbing screws vis", ("diy", "garden", "home")),
    ("lawnmower hose mower tondeuse shovel plants barbecue bbq grill parasol", ("garden", "diy", "home")),
    ("perfume parfum shampoo shampooing makeup lipstick mascara serum cream creme sunscreen skincare moisturizer "
     "deodorant argan", ("beauty", "health", "grocery")),
    ("vitamin vitamins vitamines supplement supplements thermometer", ("health", "beauty", "grocery")),
    ("toy toys lego doll puzzle jouet jouets poupee", ("toys", "baby", "books", "grocery")),
    ("stroller diaper diapers poussette couches crib biberon", ("baby", "toys", "grocery")),
    ("coffee cafe tea honey rice pasta chocolate milk detergent", ("grocery",)),
    ("book books novel livre livres roman notebook", ("books", "electronics")),
    ("tire tires tyre tyres pneu pneus motor-oil carseat dashcam", ("auto", "vehicles", "baby", "electronics")),
)
# "coffee table", "washing machine": the two words together mean something else than each one
_PHRASES: dict[str, tuple[str, ...]] = {
    "coffee machine": ("appliances", "electronics", "home", "grocery"),
    "coffee maker": ("appliances", "electronics", "home", "grocery"),
    "coffee table": ("furniture", "home"), "gaming chair": ("furniture", "gaming", "electronics", "home"),
    "phone case": ("electronics",), "yoga mat": ("sports",), "car battery": ("auto",), "engine oil": ("auto",),
    "car seat": ("baby", "auto", "toys"), "garden hose": ("garden", "diy", "home"),
    "hair dryer": ("beauty", "appliances", "electronics"), "electric shaver": ("beauty", "appliances", "electronics"),
    "dog food": ("pets", "grocery"), "cat food": ("pets", "grocery"), "office chair": ("furniture", "home"),
    "laundry basket": ("home", "furniture", "grocery", "diy"), "basket hamper": ("home", "furniture"),
    "storage basket": ("home", "furniture", "diy"), "picnic basket": ("home", "garden", "grocery"),
    "bread basket": ("home", "grocery"), "fruit basket": ("home", "grocery"), "bike basket": ("sports",),
    "basket a linge": ("home", "furniture", "grocery", "diy"),
}
_WORD_KINDS: dict[str, tuple[str, ...]] = {}
for _words, _kinds in _NOUNS:
    for _w in _words.split():
        _WORD_KINDS.setdefault(_w, _kinds)

_INTENT_ACCEPTS: dict[str, tuple[str, ...]] = {
    "electronics": ("electronics", "gaming", "appliances"),
    "fashion": ("fashion", "shoes", "sports"),
    "home": ("home", "furniture", "appliances", "diy", "garden", "grocery"),
    "beauty": ("beauty", "health", "grocery"),
    "sports": ("sports", "fashion", "shoes"),
    "toys": ("toys", "baby", "gaming", "books", "grocery"),
    "grocery": ("grocery",),
    "vehicles": ("vehicles",),
}

_FAMILY_CATEGORIES = {"amazon": GENERAL, "ebay": GENERAL, "aliexpress": GENERAL, "google": GENERAL,
                      "walmart": GENERAL, "otto": GENERAL, "bestbuy": "electronics, appliances, gaming",
                      "mediamarkt": "electronics, appliances, gaming", "nike": "shoes, sports, fashion",
                      "steam": "gaming", "craigslist": "classifieds, used"}


def _word_kinds(tok: str) -> tuple[str, ...] | None:
    kinds = _WORD_KINDS.get(tok) or _WORD_KINDS.get(tok.removesuffix("s"))
    group = relevance.group_of(tok) if not kinds else None
    if group:  # German / Spanish / Arabic word of a known synonym group
        kinds = _WORD_KINDS.get(group) or next(
            (_WORD_KINDS[w] for w in relevance.SYNONYM_GROUPS.get(group, ()) if w in _WORD_KINDS), None)
    return kinds


@lru_cache(maxsize=512)
def product_accepts(query: str, category: str | None = None) -> tuple[str, ...]:
    """Store categories that sell this product, best first. () = not known: no store may be dropped."""
    text = relevance.normalize(query)
    found: list[tuple[str, ...]] = []
    for phrase, kinds in _PHRASES.items():
        if re.search(rf"\b{re.escape(phrase)}s?\b", text):
            found.append(kinds)
            text = re.sub(rf"\b{re.escape(phrase)}s?\b", " ", text)
    for tok in reversed(text.split()):  # the head noun of an English product name comes last
        kinds = _word_kinds(tok)
        if kinds:
            found.append(kinds)
    cat = (category or "").strip().lower()
    accepts = list(dict.fromkeys(k for kinds in found for k in kinds)) or list(_INTENT_ACCEPTS.get(cat, ()))
    if cat in accepts:  # "running shoes" + sports: sport shops before fashion shops
        accepts.remove(cat)
        accepts.insert(0, cat)
    return tuple(accepts)


@lru_cache(maxsize=512)
def parse_categories(text: str) -> tuple[str, ...]:
    """'electronics, home [needs_extractor]' -> ('electronics', 'home')."""
    out: list[str] = []
    for part in re.sub(r"\[[^\]]*\]", " ", (text or "").lower()).split(","):
        part = part.strip()
        hit = next((kind for word, kind in _STORE_WORDS if part.startswith(word)), None) or next(
            (kind for word, kind in _STORE_WORDS if re.search(rf"\b{re.escape(word)}", part)), None)
        if hit and hit not in out:
            out.append(hit)
    return tuple(out)


@lru_cache(maxsize=1)
def _known_by_domain() -> dict[str, str]:
    from app.agent.known_stores import KNOWN  # local import: the agent package imports app.core

    return {domain: cats for stores in KNOWN.values() for _name, domain, _tpl, cats in stores}


def known_categories(domain: str | None) -> str:
    return _known_by_domain().get((domain or "").lower().removeprefix("www."), "")


def store_categories(provider: dict, row: dict | None = None) -> tuple[str, ...]:
    """What this store sells (canonical categories, main one first); () = nothing known."""
    from app.core import device_fetch
    from app.core.markets import market_categories  # local import: markets imports this module

    family = _FAMILY_CATEGORIES.get(device_fetch.family_of(provider) or "")
    return parse_categories(family or "") or parse_categories(market_categories(row)) or parse_categories(
        known_categories(provider.get("domain")))


def fit(store: tuple[str, ...], accepts: tuple[str, ...]) -> int:
    """MISMATCH (cannot sell it) | NEUTRAL (sells everything / unknown) | MATCH | SPECIALIST (its main category)."""
    if not store or not accepts:
        return NEUTRAL
    if set(store) == {"classifieds", "vehicles"} or set(store) == {"vehicles"}:
        return SPECIALIST if "vehicles" in accepts else MISMATCH  # a car site
    if GENERAL in store or "classifieds" in store or len(store) >= GENERAL_FROM:
        return NEUTRAL
    if store[0] in accepts:
        return SPECIALIST
    return MATCH if any(c in accepts for c in store) else MISMATCH


def store_fit(provider: dict, row: dict | None, accepts: tuple[str, ...] | None) -> int:
    return fit(store_categories(provider, row), accepts) if accepts else NEUTRAL


def fit_rank(provider: dict, row: dict | None, accepts: tuple[str, ...] | None) -> tuple[int, int]:
    """Sort key: best fit first, then how high the store's categories stand in `accepts`."""
    if not accepts:
        return 0, 0
    store = store_categories(provider, row)
    pos = min((accepts.index(c) for c in store if c in accepts), default=len(accepts))
    return -fit(store, accepts), pos


def keep_fitting(providers: list[dict], accepts: tuple[str, ...] | None) -> list[dict]:
    """Drop the stores that cannot sell the product (regions-table path); never an empty list."""
    return [p for p in providers if store_fit(p, None, accepts) != MISMATCH] or providers
