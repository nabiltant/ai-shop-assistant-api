"""Stores the user names in a message ("the phone with the best camera in Amazon", "chercher sur avito seulement").

The user decides WHERE to look: a named store becomes the only source of the search. `read` works on the user's OWN
message, because the chat model answers with the product phrase only and drops the store. It gives display names; they
travel in `Intent.stores` through the offer, the search and the follow-ups, and `resolve` turns them into provider ids.
A name nobody can search ("Best Buy", "noon.com") is found too, so that the user is told instead of silently getting
other stores.

A bare brand is not a store request: "amazon echo dot" stays a product. A name counts after a preposition or a search
verb, next to "only", or as a web address, and only when no product word follows it ("case for use on amazon fire").
A name on no list needs a clear sign: a web address or the word store / shop / website ("on the Foo website").
Pure and defensive: no store found -> the text comes back unchanged."""
# ruff: noqa: E501  (word lists are data)

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache

from app.core import world_stores

_NOISE = {"maroc", "morocco", "us", "usa", "uk", "de", "fr", "es", "it", "ca", "in", "india", "canada", "com", "shop",
          "store", "online", "france", "germany", "spain", "espana", "portugal", "poland", "egypt", "algeria", "nigeria",
          "kenya", "senegal", "ghana", "romania", "pakistan", "australia", "ae", "sa", "eg", "shopping"}
ARABIC = {"amazon": ("امازون", "أمازون"), "jumia": ("جوميا",), "ebay": ("ايباي", "إيباي"),
          "aliexpress": ("علي اكسبريس", "على اكسبريس", "اليكسبريس", "عليإكسبريس"), "avito": ("افيتو", "أفيتو"),
          "decathlon": ("ديكاتلون",), "marjane": ("مرجان",), "zara": ("زارا",), "temu": ("تيمو",),
          "shein": ("شي ان", "شين"), "etsy": ("إيتسي", "ايتسي"), "alibaba": ("علي بابا", "على بابا"),
          "noon": ("نون",), "jarir": ("جرير",)}
# well-known shops beside app/agent/known_stores.py: named, but maybe not searchable here
_MORE_STORES = """Temu|Shein|Etsy|Alibaba|AliExpress|Amazon|eBay|Wish|Banggood|DHgate|Lowe's|Macy's|Kohl's|Nordstrom|Wayfair|
Micro Center|B&H Photo|GameStop|Sam's Club|Walgreens|CVS|Kroger|Staples|Office Depot|Overstock|Zappos|Chewy|Mercari|
Poshmark|StockX|Swappa|Back Market|Craigslist|Facebook Marketplace|Media Markt|MediaMarkt|Saturn|Zalando|About You|ASOS|
Boohoo|Next|Boots|Tesco|Asda|Sainsbury's|Argos|Halfords|Screwfix|Carrefour|Auchan|Leclerc|Leroy Merlin|Castorama|
Conforama|Rue du Commerce|La Redoute|Vinted|Back Market|Lidl|Aldi|Ikea|Zara|Decathlon|Sephora|Myntra|Meesho|Ajio|
Snapdeal|Nykaa|N11|AliBaba|Ozon|Wildberries|Souq|Namshi|Ounass|Virgin Megastore|Electroplanet|Google Shopping|
Costco|Target|Walmart|Best Buy|Newegg|Kilimall|Tunisianet|BIM"""
# ordinary words (or places, names) that are also shops: a capital letter is needed / only as an address or "X store"
_NEEDS_CAPITAL = {"next", "extra", "wish", "boots", "action", "home", "planet", "sport", "office", "tiki", "very", "game",
                  "overstock", "staples", "bim"}
_ADDRESS_ONLY = {"liverpool", "ricardo", "finn", "exito"}

# only these count as the first word: "amazon phone with the best camera", never "amazon echo dot"
_BIG = {"amazon", "ebay", "aliexpress", "walmart", "jumia", "temu", "etsy", "bestbuy", "alibaba", "flipkart", "noon"}
_OWN_PRODUCTS = {"tablet", "tv", "television", "speaker", "ereader", "e-reader", "doorbell", "router", "thermostat",
                 "headphones", "earbuds"}  # Amazon makes these itself

_ONLY = r"(?:only|just|seulement|uniquement|juste|ghir|gha|nur|solo|solamente|فقط)"
_PREP = (r"(?:from|on|in|at|via|using|through|within|sur|chez|depuis|dans|de|en|auf|bei|von|f|fi|mn|"
         r"في|على|من|فى|ب)")
_ARTICLE = r"(?:(?:the|le|la|site|website|store|boutique|magasin|موقع|متجر)\s+(?:de\s+|d['’]\s*)?|d['’]\s*|l['’]\s*)"
_VERB = (r"(?:search|check|try|use|browse|visit|look\s+up|cherche[rz]?|regarde[rz]?|essaye[rz]?|essaie|utilise[rz]?|"
         r"suche|busca|chouf|qelleb|9elleb|n9leb)")
# how people write or dictate the big shops; only used when the message names no shop as it is written
_MISSPELLED = {
    "temu": r"t[eé]m[oô]|t[eé]muu|temou|teemu|timu", "amazon": r"ama[sz]one|amazn|amzon|amazan|amason|ammazon|amazom|amozon|amazonn",
    "aliexpress": r"ali[\s-]+expres+|alli?[\s-]*expres+|aliexpres|ali[\s-]*exprese|aliexperss|aliexprss|aliexprees",
    "alibaba": r"ali[\s-]+baba|alibab|allibaba", "ebay": r"e[\s-]+bay|ebey|ebayy", "walmart": r"wall[\s-]*mart|wal[\s-]+mart|walmat",
    "shein": r"shien|sheinn", "jumia": r"jumya|joumia|jumiya|jumai", "etsy": r"etsi|esty", "banggood": r"bang[\s-]+good|bangood"}
_MISSPELLED_RX = [(re.compile(rf"(?<![\w.-])(?:{rx})(?![\w-]|\.\w)", re.IGNORECASE), name)
                  for name, rx in _MISSPELLED.items()]
# "Timo" is also a first name: only right after on / from ..., or as the whole message
_MISSPELLED_RX.append((re.compile(r"(?:(?<=\bon )|(?<=\bin )|(?<=\bfrom )|(?<=\bsur )|(?<=\bf ))timo(?!\w)|"
                                  r"(?<=^)timo(?=(?:\s+(?:store|shop|app|site|website))?\W*$)", re.IGNORECASE), "temu"))
_KIND = r"(?:(?:official\s+|online\s+)?(?:store|shop|site|website|web\s?site|app|marketplace|boutique|magasin)|prime)"
_LEAD = (rf"(?:(?:{_ONLY}\s+)?(?:{_VERB}\s+)?(?:{_ONLY}\s+)?{_PREP}\s+{_ARTICLE}?|{_VERB}\s+(?:{_ONLY}\s+)?{_ARTICLE}?|"
         rf"{_ONLY}\s+{_ARTICLE}?|(?:what|how)\s+about\s+(?:{_PREP}\s+)?)")
_TAIL = rf"(?:\s+{_KIND}(?!\w))?(?:\s+{_ONLY}(?!\w))?(?:\s+(?:please|plz|pls|svp|stp|لو سمحت)(?!\w))?"
# what may follow a store name; any other word belongs to a product name ("amazon echo", "zara dress")
_NEXT = (r"(?=\s*$|\s*[,.;:!?()؟،\"/&+-]|\s+(?:\d|[€$£]|(?:"
         r"and|or|under|below|less|max|maximum|up|over|above|between|around|about|for|with|without|that|which|who|in|on|"
         r"from|at|to|near|if|but|then|now|today|not|cheaper|cheapest|because|since|so|there|where|when|i|is|are|it|my|"
         r"me|the|an|what|which|whats|what's|any|some|best|good|find|show|get|give|search|look|want|need|buy|i['’]m|i['’]d|suchen?|donne|donnez|montre|cherche|trouve|bghit|first|instead|too|also|directly|again|right|by|as|than|how|only|please|"
         r"le|la|les|un|une|des|quel|quelle|quels|quelles|der|die|das|den|ein|eine|einen|el|los|las|una|"
         r"et|ou|à|a|moins|sous|pour|avec|sans|qui|du|de|entre|pas|si|mais|au|aux|dans|par|en|seulement|uniquement|svp|"
         r"und|oder|unter|für|mit|bis|nur|bitte|y|o|menos|con|para|sin|hasta|por|solo|w|b|m3a|li|l|3afak|ghir|"
         r"و|او|أو|تحت|في|على|من|مع|بدون|الى|إلى|ل|ب|فقط|لو|بأقل|باقل|بسعر)(?!\w)))")
# "not on amazon", "cheaper than on amazon", "I saw it on amazon": the store is not where to look
_NOT_A_WISH = re.compile(
    r"(?:\b(?:not|never|except|besides|than|unlike|avoid|without|like|saw|seen|bought|ordered|pas|sauf|sans|hors|que|"
    r"comme|vu|achet[ée]e?|nicht|außer|machi|ma?chi)|n['’]t|ليس|غير|إلا|الا|شفته?|شريته?)\s+"
    r"(?:(?:it|this|one|them|that|these|the|only|just|search|use|look|show|me|seulement)\s+){0,3}$", re.IGNORECASE)

_CLEAR = re.compile(
    r"(?:\b(?:in|on|from|at|across|sur|dans|f)\s+)?(?:"
    r"\b(?:all|any|every|other|different)\s+(?:of\s+)?(?:the\s+|your\s+)?(?:other\s+|trusted\s+|online\s+)*"
    r"(?:stores?|shops?|websites?|marketplaces?|retailers?)\b|\b(?:all|every)\s+(?:the\s+)?sites?\b|"
    r"(?<!\bcan )\b(?:search|look|shop|check|find|cherche[rz]?|such(?:e|en)|busca[r]?)\s+(?:(?:it|them|for|this|that|now|le|la|es)\s+)*"
    r"(?:(?:any|every)where(?:\s+else)?|partout|überall|n['’]importe\s+où|en\s+todas\s+partes)\b|"
    r"\btou(?:s|tes)\s+les\s+(?:autres\s+)?(?:boutiques|magasins|sites)\b|"
    r"\b(?:d['’])?autres\s+(?:boutiques|magasins|sites)\b|"
    r"\bn['’]importe\s+quel(?:le)?\s+(?:boutique|magasin|site)\b|"
    r"\b(?:ga3|kol|koul)\s+(?:les\s+)?(?:stores?|sites?|magasins?|boutiques?)\b|"
    r"\balle[nr]?\s+(?:shops|läden|geschäfte[n]?)\b|\b(?:todas\s+las|otras)\s+tiendas\b|"
    r"(?:كل|جميع|اي|أي)\s+(?:المتاجر|المواقع|متجر|موقع)|ابحث\s+في\s+(?:كل|اي|أي)\s+مكان|متاجر\s+(?:اخرى|أخرى))", re.IGNORECASE)

# web addresses. The short endings are also words ("good phone.It works"): they need a preposition or "www." in front
_ADDRESS = re.compile(
    rf"(?P<lead>(?<!\w){_LEAD})?(?P<www>(?:https?://)?(?:www\.)|https?://)?(?<![\w@.])"
    r"(?P<host>[a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)*\.(?P<tld>com|net|org|shop|store|co\.uk|com\.[a-z]{2}|co\.[a-z]{2}|"
    r"[a-z]{2}))(?![\w@-]|\.\w)(?P<path>/\S+)?/?" + _TAIL, re.IGNORECASE)
_LONG_TLD = re.compile(r"com|net|org|shop|store|co\.uk|com\..*|co\..*", re.IGNORECASE)

# a store on no list: "on the Foo Bar website"
_NAME = r"[^\W\d_][\w'’&-]*"
_NAMED_KIND = re.compile(
    rf"(?<!\w){_LEAD}(?P<name>{_NAME}(?:\s+{_NAME}){{0,2}}?)\s+(?:official\s+|online\s+)?"
    rf"(?:store|shop|website|web\s?site|site|marketplace)(?!\w)" + _TAIL, re.IGNORECASE)
_NOT_A_NAME = set("""a an any all the my your our this that these those local online good best trusted nearest other same
official web different another cheap app apps play physical nearby every some each reliable real single one new big small
near favorite favourite favori mon ma un une ce cet cette le la les bon bonne autre same second first top your their
sale sales offer offers discount promo promotion black white friday cyber monday tuesday wednesday thursday saturday
sunday january february march april may june july august september october november december christmas xmas eid ramadan
halloween easter vacation holiday holidays santa valentine valentine's mother's father's birthday android ios windows mac macos linux pc tv usb bluetooth
wifi wi-fi home work night day morning time stock budget demand top internet web youtube scratch abroad here there
moi toi lui nous vous mes amazon""".split()) - {"amazon"}

# "iphone 15 jumia": a store as the last word, but not after these ("works with amazon", "I love amazon")
_NOT_BEFORE_LAST = set("""with for by of like love hate trust than the a an is are was as to and or not but about no called named
hi hello hey avec pour par comme de du que est et ou und oder für mit y para con works use using""".split())

# words that say nothing about a product: a message with only these beside the store is about the store
_FILLER = set("""search look looking find show give me us it them these those this that same one ones for in on at from only
just please plz pls can could would you i i'd i'm want need to now again and also then what about how try use check buy get
the a an my see go do is are there any available yes yeah ok okay but no not instead prefer rather let's lets product
products item items result results option options stuff thing things price prices offer offers store stores shop shops site
website app if possible shopping hi hello hey thanks
cherche chercher cherchez recherche trouve trouver montre montrez moi je veux voudrais sur dans chez les des le la un une
uniquement seulement svp stp et ou aussi alors plutôt plutot oui non mais produits produit résultats prix peux tu vous
pouvez regarde acheter
nur bitte auf bei suche suchen und solo por favor busca buscar en y
bghit 3afak afak ghir f fi mn w daba qelleb 9elleb n9leb chouf wakha li liya dyal
ابحث بحث لي عن في على من فقط اريد أريد بغيت ليا نفس المنتج هذا هل يمكنك و لو سمحت""".split())


def _words(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", s.lower().replace("’", "'"))).strip()


def _key(s: str) -> str:
    return re.sub(r"[\W_]+", "", s.lower())


def _short_name(name: str) -> str:
    """"Amazon.com" -> "Amazon", "Jumia Maroc" -> "Jumia", "eBay" -> "eBay"."""
    parts = re.findall(r"[\w'’&-]+", name)
    kept = [p for p in parts if p.lower() not in _NOISE]
    return " ".join(kept) if kept and len(kept) < len(parts) else name.strip()


def aliases(provider: dict) -> set[str]:
    """Names a user may call this store by: its display name without country words, and its id root."""
    out: set[str] = set()
    name = [w for w in _words(str(provider.get("name") or "")).split() if w not in _NOISE]
    if name:
        out.add(" ".join(name))
    full = _words(str(provider.get("name") or ""))  # "amazon de": the exact store of a family
    if full and full not in out and not any(w in _NOISE for w in full.split()[:1]):
        out.add(full)
    root = str(provider.get("id") or "").split("_")[0].lower()
    if len(root) >= 3 and root not in _NOISE:
        out.add(root)
    return {a for a in out if len(a) >= 3}


def _rank(p: dict, country: str | None) -> tuple:
    pc = (p.get("country") or "").upper()
    pid = str(p.get("id") or "")
    main = pid.endswith("_com")  # amazon_com before amazon_es for a country without its own Amazon
    return (0 if country and pc == country.upper() else 1 if main else 2 if not pc else 3, pid)


class _Book:
    """Every store name we know: the shops we can search, then the well-known ones we may not."""

    def __init__(self, shops: tuple[tuple[str, str, str], ...]):
        from app.agent.known_stores import KNOWN
        from app.core.intent import _BRAND_LOOKUP

        self.display: dict[str, str] = {}  # key of a name -> the name shown to the user
        self.hosts = {d.lower().removeprefix("www."): n for _, n, d in shops if d}
        spellings: dict[str, str] = {}  # key -> how it is written, words separated by spaces
        for pid, name, _ in shops:
            for a in aliases({"id": pid, "name": name}):
                if re.search(r"\s(?:\w\w|com)$", a):
                    continue  # "amazon de": only as an address (else "sur amazon de préférence")
                full = a == _words(name) and a != _words(_short_name(name))
                spellings.setdefault(_key(a), a)
                self.display.setdefault(_key(a), name.strip() if full else _short_name(name) or name)
        listed = [s[0] for stores in KNOWN.values() for s in stores] + _MORE_STORES.replace("\n", "").split("|")
        for name in listed:
            short = _short_name(name.strip())
            if len(_key(short)) >= 3 and short.lower() not in _BRAND_LOOKUP:  # a brand we have no shop of: a brand
                spellings.setdefault(_key(short), _words(short))
                self.display.setdefault(_key(short), short)
        for root, names in ARABIC.items():
            if root in self.display:
                for n in names:
                    spellings.setdefault(_key(n), n)
                    self.display.setdefault(_key(n), self.display[root])
        one = "|".join(r"[\s.'’&-]*".join(map(re.escape, s.split()))
                       for s in sorted(spellings.values(), key=len, reverse=True) if _key(s) not in _ADDRESS_ONLY)
        self.named = re.compile(rf"(?<!\w)(?P<lead>{_LEAD}|[بف](?=[؀-ۿ]))(?P<store>{one})(?!\w){_TAIL}{_NEXT}", re.I)
        self.only = re.compile(rf"(?<!\w)(?P<store>{one})(?:\s+{_KIND})?\s+{_ONLY}(?!\w){_NEXT}", re.I)
        self.more = re.compile(rf"\s*(?:,|&|/|\b(?:and|et|or|ou|und|oder|y|o|w)\b|و|أو|او)\s*(?:{_PREP}\s+)?"
                               rf"(?P<store>{one})(?!\w){_TAIL}{_NEXT}", re.I)
        self.last = re.compile(rf"(?<![\w-])(?P<before>[\w'’-]+)[\s,;:–-]+(?P<store>{one})\W*$", re.I)
        self.first = re.compile(rf"(?<!\w)(?P<store>{one})\s+(?P<next>[\w'’-]+)", re.I)
        self.whole = re.compile(rf"\W*(?:(?:and|et|w|ok|yes|no|و)\W+)?(?P<store>{one})(?:\s+{_KIND})?\W*", re.I)


@lru_cache(maxsize=8)
def _book(shops: tuple[tuple[str, str, str], ...]) -> _Book:
    return _Book(shops)


@dataclass
class Ask:
    """What a message says about stores."""

    text: str  # the message without the store wording
    stores: list[str] = field(default_factory=list)  # display names, in the user's order
    clear: bool = False  # "search all stores": no store limit any more
    alone: bool = False  # nothing but the store wish: no product, no other change


def _plausible(store: str, lead: str) -> bool:
    key, lead = _key(store), lead.lower()
    if key == "amazon" and re.search(r"\bthe\s*$", lead):  # "camping in the Amazon"
        return False
    if key in _NEEDS_CAPITAL:
        return store[:1].isupper()
    if key == "google":  # "a phone from google" is the brand
        return not re.search(r"\b(?:from|de|von|mn|at|chez)\b|من", lead)
    if key == "noon":  # "at noon"
        return not re.search(r"\b(?:at|in|from)\b", lead) or store[:1].isupper()
    return True


def read(message: str, providers: list[dict], *, unlisted: bool = True, bare: bool = False) -> Ask:
    """`_read`, and once more with the usual misspellings of the big shops corrected ("on temo", "ali express")."""
    fixed = message or ""
    for rx, name in _MISSPELLED_RX:
        fixed = rx.sub(name, fixed)
    if fixed != (message or ""):
        ask = _read(fixed, providers, unlisted=unlisted, bare=bare)
        if ask.stores or ask.clear:
            return ask
    return _read(message, providers, unlisted=unlisted, bare=bare)


def _read(message: str, providers: list[dict], *, unlisted: bool, bare: bool) -> Ask:
    """What `message` says about stores.
    `unlisted`: also names on no list ("on the Foo website"). `bare`: a message that is just a store name counts (there
    is a product it can be about)."""
    text = message or ""
    if _CLEAR.search(text):
        rest = _CLEAR.sub(" ", text)
        return Ask(_tidy(rest), [], clear=True, alone=_only_filler(rest))
    book = _book(tuple((str(p.get("id") or ""), str(p.get("name") or ""), str(p.get("domain") or ""))
                       for p in providers if p.get("is_enabled", True)))
    found: list[str] = []
    spans: list[tuple[int, int]] = []

    def add(name: str, start: int, end: int) -> None:
        if name not in found:
            found.append(name)
        spans.append((start, end))
        while m := book.more.match(text, end):  # "from amazon and ebay"
            if book.display[_key(m["store"])] not in found:
                found.append(book.display[_key(m["store"])])
            spans.append(m.span())
            end = m.end()

    def free(m: re.Match) -> bool:
        return (not any(a < m.end() and m.start() < b for a, b in spans)
                and not _NOT_A_WISH.search(text[:m.start()]))

    for m in _ADDRESS.finditer(text):
        sure = m["www"] or m["lead"] or _LONG_TLD.fullmatch(m["tld"])
        if m["path"] or not sure or not free(m):  # a link to one page is not a store
            continue
        host = m["host"].lower().removeprefix("www.")
        root = _key(host.split(".")[0])
        add(book.hosts.get(host) or book.display.get(root) or host, *m.span())
    if bare and (m := book.whole.fullmatch(text)) and not found:
        return Ask("", [book.display[_key(m["store"])]], alone=True)
    for rx in (book.named, book.only):
        for m in rx.finditer(text):
            kind = re.search(rf"\s{_KIND}(?!\w)", m.group(0)[m.end("store") - m.start():], re.I)  # "the amazon website"
            if free(m) and _plausible(m["store"], (m.groupdict().get("lead") or "") + ("site" if kind else "")):
                add(book.display[_key(m["store"])], *m.span())
    if not found and (m := book.last.search(text)) and free(m) and _plausible(m["store"], "from"):
        rest = text[:m.start("store")]
        if m["before"].lower() not in _NOT_BEFORE_LAST and not _only_filler(rest):
            add(book.display[_key(m["store"])], m.start("store"), m.end())
    if not found and (m := book.first.search(text)) and free(m) and _only_filler(text[:m.start()]) \
            and _key(m["store"]) in _BIG and _is_product_word(m["next"]):
        add(book.display[_key(m["store"])], *m.span("store"))
    if unlisted:
        for m in _NAMED_KIND.finditer(text):
            if free(m) and _is_store_kind(m["name"]):
                add(m["name"], *m.span())
    if not found:
        return Ask(message)
    rest = text
    for a, b in sorted(spans, reverse=True):
        rest = rest[:a] + " " + rest[b:]
    return Ask(_tidy(rest), found, alone=_only_filler(rest))


def _is_product_word(word: str) -> bool:
    from app.core import intent as intent_mod

    forms = set(intent_mod._singulars(word.lower()))
    return any(f in intent_mod._CAT_LOOKUP for f in forms) and not (forms & _OWN_PRODUCTS)


def _is_store_kind(name: str) -> bool:
    """"on the Foo website": yes. "from a good shop", "in Morocco shop": no. "Apple Store" is one, "phone shop" not."""
    from app.core import intent as intent_mod
    from app.core import product_lexicon as lex

    words = [w.lower() for w in name.split()]
    return not (any(w in _NOT_A_NAME or w in _FILLER for w in words) or lex.is_location_only(f"in {name}")
                or any(s in intent_mod._CAT_LOOKUP or s in intent_mod._AMBIGUOUS
                       for w in words for s in intent_mod._singulars(w)))


def _only_filler(text: str) -> bool:
    return all(w in _FILLER for w in re.findall(r"[\w'’-]+", text.lower().replace("’", "'")))


def _tidy(text: str) -> str:
    text = re.sub(r"\(\s*\)", " ", text)
    text = re.sub(r"\b([^\W\d_]+(?:\s+[^\W\d_]+)?)(?:\s+\1\b)+", r"\1", text, flags=re.IGNORECASE)  # "give me give me"
    text = re.sub(r"^\W*(?:ok|okay|yes|yeah|so|well)\b[\s,]+(?=[^\W\d_]+\s+[^\W\d_]+)", "", text, flags=re.IGNORECASE)
    text = re.sub(r"^\W*(?:give|show)\s+me\s+(?=\w)", "", text, flags=re.IGNORECASE)  # the product is left
    text = re.sub(r"\s+([,.;:!?])", r"\1", re.sub(r"\s+", " ", text)).strip(" ,;:-")
    return re.sub(rf"\s+(?:{_PREP}|and|et|or|ou|و)\s*$", "", text, flags=re.IGNORECASE).strip()


def limit(intent, providers: list[dict], profile: dict) -> dict:
    """{"stores": names, "store_ids": provider ids} of a store-limited search, {} when all stores may be used. Saved with
    the search (it uses exactly these ids) and in the metadata of its answer (the app shows only their offers)."""
    from app.core.regions import intent_location

    if not intent.stores:
        return {}
    place = intent_location(intent)
    ids, _ = resolve(intent.stores, providers, place["country"] if place else profile.get("country"), typed=True)
    return {"stores": list(intent.stores), "store_ids": ids}


def saved_limit(intent: dict | None) -> dict:
    """`limit` of a stored search."""
    intent = intent or {}
    if not intent.get("stores") or not isinstance(intent.get("store_ids"), list):
        return {}
    return {"stores": intent["stores"], "store_ids": intent["store_ids"]}


def resolve(names: list[str], providers: list[dict], country: str | None = None, *,
            typed: bool = False) -> tuple[list[str], list[str]]:
    """(provider ids, names we can not search). The best store of each family for `country` (Jumia -> jumia_ma for
    Morocco, Amazon -> amazon_com when the country has no Amazon of its own); "Amazon.de" is that very store.
    `typed`: the user wrote these names, so a shop on no list may be tried on the phone (world_stores.typed)."""
    families: dict[str, list[dict]] = {}
    for p in providers:
        if p.get("is_enabled", True):
            for a in aliases(p):
                families.setdefault(_key(a), []).append(p)
    ids: list[str] = []
    missing: list[str] = []
    for name in names:
        shops = families.get(_key(name)) or world_stores.named(_key(name))  # not set up yet: added when searched
        if not shops and typed and (web := world_stores.typed(name)):
            shops = [web]
        if not shops:
            missing.append(name)
            continue
        best = min(shops, key=lambda p: _rank(p, country))["id"]
        if best not in ids:
            ids.append(best)
    return ids, missing
