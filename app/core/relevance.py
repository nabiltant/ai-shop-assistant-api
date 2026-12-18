"""Relevance gate: does a store's product really match what the user asked for?

Stores answer a keyword search, so they happily return magazines for "pc gamer", retinol creams for "oil argan"
and phone cases for a stud finder. This module scores every candidate title against the Intent and drops the
junk BEFORE ranking (see `app/core/ranking.rank`), and decides whether a query is about ONE specific product
("franklin sensors prosensor 710") or a whole category ("wireless headphones").

Everything here is deterministic and language-tolerant:
  - titles come back in English, French, German, Spanish and Arabic -> unicode normalization (NFKD, diacritics
    stripped) + a small synonym map of the most common shopping words;
  - the query's distinctive terms must be represented in the title (IDF-style weights: "argan" / "710" matter
    much more than "professional" / "wireless");
  - items that are accessories FOR the product, or not products at all (magazines, game mods, postcards),
    are dropped unless the query asked for exactly that.
"""

import re
import unicodedata
from dataclasses import dataclass, field

# --------------------------------------------------------------------------- normalization
_PUNCT = re.compile(r"[^\w\s+]", re.UNICODE)
_SPACE = re.compile(r"\s+")


def strip_accents(text: str) -> str:
    """'argán' -> 'argan', 'Kopfhörer' -> 'Kopfhorer', 'crème' -> 'creme'."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def normalize(text: str | None) -> str:
    """Lowercase, accent-free, punctuation-free text ('Huile d'Argan Bio' -> 'huile d argan bio')."""
    t = strip_accents(str(text or "")).lower()
    t = t.replace("ß", "ss").replace("œ", "oe").replace("æ", "ae").replace("ø", "o")
    t = _PUNCT.sub(" ", t)
    return _SPACE.sub(" ", t).strip()


def tokens(text: str | None) -> list[str]:
    return [t for t in normalize(text).split() if t]


# --------------------------------------------------------------------------- word lists
# Stop words across the languages the stores answer in. Dropped from the query's core terms.
STOP_WORDS: set[str] = {
    # en
    "a", "an", "the", "and", "or", "of", "for", "with", "without", "to", "in", "on", "at", "by", "from", "my",
    "me", "i", "you", "your", "is", "are", "be", "best", "good", "great", "nice", "top", "new", "cheap",
    "cheapest", "buy", "find", "show", "need", "want", "looking", "look", "please", "some", "any", "that",
    "this", "it", "its", "about", "near", "around", "under", "over", "all", "more", "most", "very", "really",
    "much", "many", "than", "then", "there", "here", "what", "which", "who", "how", "why", "when", "where",
    "recommend", "recommendation", "recommendations", "suggest", "suggestion", "suggestions", "price", "prices",
    "deal", "deals", "offer", "offers", "option", "options", "online", "shop", "store", "stores", "buying",
    "thing", "things", "stuff", "item", "items", "product", "products", "chose", "produit", "produits",
    "produkt", "produkte", "producto", "productos", "cosa", "sache", "منتج", "شيء",
    # fr
    "le", "la", "les", "un", "une", "des", "du", "de", "et", "ou", "pour", "avec", "sans", "dans", "sur", "au",
    "aux", "ce", "cette", "mon", "ma", "mes", "je", "moi", "meilleur", "meilleure", "meilleurs", "pas", "cher",
    "chere", "acheter", "cherche", "trouver", "quel", "quelle", "est", "sont",
    # de
    "der", "die", "das", "den", "dem", "ein", "eine", "einen", "einem", "einer", "und", "oder", "fur", "mit",
    "ohne", "im", "am", "zum", "zur", "ich", "mein", "meine", "beste", "bester", "bestes", "gunstig", "billig",
    "kaufen", "suche", "brauche", "ist", "sind",
    # es
    "el", "los", "las", "una", "unos", "unas", "y", "o", "para", "con", "sin", "en", "del", "al", "mi",
    "mejor", "mejores", "barato", "comprar", "busco", "quiero", "es", "son",
    # ar (normalized, diacritics stripped)
    "في", "من", "على", "عن", "مع", "الى", "هذا", "هذه", "او", "و", "ال", "ل", "ب", "اريد", "ابحث", "افضل",
    "سعر", "شراء",
}

# Colors / sizes / packaging: never a reason to keep or drop a product.
COLOR_WORDS: set[str] = {
    "black", "white", "red", "blue", "green", "yellow", "pink", "purple", "grey", "gray", "silver", "gold",
    "beige", "brown", "orange", "noir", "noire", "blanc", "blanche", "rouge", "bleu", "bleue", "vert", "verte",
    "jaune", "rose", "violet", "gris", "grise", "argent", "marron", "schwarz", "weiss", "rot", "blau", "grun",
    "gelb", "rosa", "lila", "grau", "silber", "braun", "negro", "blanco", "rojo", "azul", "verde", "amarillo",
    "morado", "plata", "اسود", "ابيض", "احمر", "ازرق",
}
SIZE_WORDS: set[str] = {
    "small", "medium", "large", "big", "xl", "xxl", "xs", "s", "m", "l", "size", "sizes", "petit", "moyen",
    "grand", "grande", "taille", "klein", "mittel", "gross", "grosse", "grossen", "groesse",
    "pequeno", "mediano", "talla",
}
# Words every second listing uses: present in the query they must not decide relevance.
GENERIC_WORDS: set[str] = {
    "pro", "professional", "professionnel", "profi", "profesional", "premium", "deluxe", "original", "official",
    "quality", "qualite", "qualitat", "calidad", "set", "kit", "pack", "lot", "bundle", "edition", "version",
    "model", "modele", "modell", "universal", "universel", "multi", "multifunction", "multifonctionnel",
    "portable", "mini", "max", "plus", "ultra", "smart", "wireless", "bluetooth", "sans", "fil", "kabellos",
    "inalambrico", "rechargeable", "electric", "electrique", "elektrisch", "electrico", "digital", "homme",
    "femme", "men", "women", "man", "woman", "kids", "unisex", "herren", "damen", "hombre", "mujer", "bio",
    "natural", "naturel", "naturlich", "pure", "pur", "100",
}

# Common shopping words across EN / FR / DE / ES / AR. One group = one meaning; a query term matches a title
# term when they share a group. Keep this a maintainable table: add the words users and stores actually use.
SYNONYM_GROUPS: dict[str, tuple[str, ...]] = {
    "oil": ("oil", "oils", "huile", "huiles", "ol", "oel", "aceite", "زيت"),
    "argan": ("argan", "arganoil", "arganol", "اركان", "ارجان"),
    "hair": ("hair", "cheveux", "haar", "haare", "cabello", "pelo", "شعر"),
    "skin": ("skin", "peau", "haut", "piel", "بشرة"),
    "face": ("face", "facial", "visage", "gesicht", "cara", "rostro", "وجه"),
    "headphones": ("headphone", "headphones", "headset", "headsets", "earphone", "earphones", "earbud",
                   "earbuds", "casque", "casques", "ecouteur", "ecouteurs", "kopfhorer", "kopfhoerer",
                   "ohrhorer", "auricular", "auriculares", "cascos", "سماعة", "سماعات"),
    "speaker": ("speaker", "speakers", "enceinte", "enceintes", "lautsprecher", "altavoz", "altavoces", "مكبر"),
    "computer": ("pc", "computer", "desktop", "ordinateur", "rechner", "ordenador", "sobremesa", "كمبيوتر",
                 "حاسوب"),
    "laptop": ("laptop", "laptops", "notebook", "ultrabook", "portatil", "portable", "chromebook", "لابتوب"),
    "phone": ("phone", "phones", "smartphone", "smartphones", "telephone", "handy", "movil", "celular", "هاتف",
              "جوال"),
    "tablet": ("tablet", "tablette", "tableta", "لوحي"),
    "tv": ("tv", "television", "televiseur", "televisor", "fernseher", "تلفاز", "تلفزيون"),
    "monitor": ("monitor", "monitors", "screen", "ecran", "bildschirm", "pantalla", "شاشة"),
    "camera": ("camera", "cameras", "kamera", "appareil", "كاميرا"),
    "keyboard": ("keyboard", "clavier", "tastatur", "teclado"),
    "mouse": ("mouse", "souris", "maus", "raton"),
    "gaming": ("gaming", "gamer", "gamers", "gamen", "jeu", "jeux", "spiel", "spiele", "juego", "juegos",
               "ألعاب", "لعبة"),
    "shoes": ("shoe", "shoes", "sneaker", "sneakers", "trainer", "trainers", "chaussure", "chaussures", "basket",
              "baskets", "schuh", "schuhe", "turnschuhe", "zapato", "zapatos", "zapatillas", "حذاء", "أحذية"),
    "watch": ("watch", "watches", "montre", "montres", "uhr", "uhren", "reloj", "relojes", "ساعة"),
    "bag": ("bag", "bags", "sac", "sacs", "tasche", "taschen", "bolso", "bolsa", "حقيبة"),
    "backpack": ("backpack", "rucksack", "mochila", "sacados"),
    "vacuum": ("vacuum", "aspirateur", "staubsauger", "aspiradora", "مكنسة"),
    "cream": ("cream", "creme", "crema", "كريم"),
    "shampoo": ("shampoo", "shampooing", "شامبو"),
    "perfume": ("perfume", "parfum", "parfums", "fragrance", "عطر"),
    "charger": ("charger", "chargeur", "ladegerat", "ladegeraet", "cargador", "شاحن"),
    "battery": ("battery", "batteries", "batterie", "batterien", "pile", "piles", "bateria", "بطارية"),
    "printer": ("printer", "imprimante", "drucker", "impresora", "طابعة"),
    "fridge": ("fridge", "refrigerator", "refrigerateur", "frigo", "kuhlschrank", "nevera", "ثلاجة"),
    "detector": ("detector", "detectors", "detecteur", "detektor", "ortungsgerat", "finder", "sensor",
                 "sensors", "capteur", "كاشف"),
    "drill": ("drill", "perceuse", "bohrmaschine", "taladro"),
    "bottle": ("bottle", "bouteille", "flasche", "botella", "زجاجة"),
    "chair": ("chair", "chaise", "stuhl", "silla", "كرسي"),
    "table": ("table", "tisch", "mesa", "طاولة"),
    "lamp": ("lamp", "lampe", "lampara", "مصباح"),
    "jacket": ("jacket", "veste", "jacke", "chaqueta", "سترة"),
    "shirt": ("shirt", "tshirt", "chemise", "hemd", "camisa", "قميص"),
    "trousers": ("trousers", "pants", "pantalon", "hose", "pantalones"),
    "toy": ("toy", "toys", "jouet", "jouets", "spielzeug", "juguete", "لعبة"),
    "book": ("book", "books", "livre", "livres", "buch", "bucher", "libro", "كتاب"),
}
WORD_GROUP: dict[str, str] = {w: g for g, words in SYNONYM_GROUPS.items() for w in words}
# Category-ish words carry a bit more weight than a random adjective.
CATEGORY_WORDS: set[str] = set(WORD_GROUP)


# --------------------------------------------------------------------------- country / region words
# The user's country is already known from their profile and drives the store choice: it must never end up in
# the keywords sent to a store ("pc gamer in morocco" matched Morocco-themed antiques on eBay).
COUNTRY_WORDS: set[str] = set()
for _names in (
    ("morocco", "moroccan", "maroc", "marocain", "marocaine", "marokko", "marokkanisch", "marruecos", "المغرب"),
    ("algeria", "algerian", "algerie", "algerien", "argelia", "الجزائر"),
    ("tunisia", "tunisian", "tunisie", "tunesien", "tunez", "تونس"),
    ("egypt", "egyptian", "egypte", "agypten", "egipto", "مصر"),
    ("germany", "german", "allemagne", "deutschland", "alemania", "المانيا"),
    ("france", "french", "francais", "frankreich", "francia", "فرنسا"),
    ("spain", "spanish", "espagne", "spanien", "espana", "اسبانيا"),
    ("italy", "italian", "italie", "italien", "italia", "ايطاليا"),
    ("netherlands", "dutch", "hollande", "niederlande", "holanda"),
    ("belgium", "belgian", "belgique", "belgien", "belgica"),
    ("portugal", "portuguese", "portugais"),
    ("austria", "austrian", "autriche", "osterreich"),
    ("switzerland", "swiss", "suisse", "schweiz", "suiza"),
    ("uk", "britain", "british", "england", "english", "angleterre", "grossbritannien", "reino"),
    ("usa", "us", "america", "american", "etats", "unis", "amerique", "amerika", "estados", "unidos"),
    ("canada", "canadian", "kanada"),
    ("india", "indian", "inde", "indien"),
    ("uae", "emirates", "dubai", "abu", "dhabi", "emirats", "الامارات", "دبي"),
    ("saudi", "arabia", "saoudite", "saudita", "السعودية"),
    ("turkey", "turkish", "turquie", "turkei", "turquia"),
    ("poland", "polish", "pologne", "polen"),
    ("sweden", "swedish", "suede", "schweden"),
    ("japan", "japanese", "japon", "japan"),
    ("australia", "australian", "australie", "australien"),
):
    COUNTRY_WORDS |= {normalize(n) for n in _names}

# Conversational filler that stores should never see as keywords.
_FILLER_PHRASES = (
    "for me", "near me", "around me", "in my country", "pour moi", "pres de moi", "fur mich", "in meiner nahe",
    "para mi", "cerca de mi", "close to me", "delivered to me", "shipped to me",
)
_FILLER_WORDS = {"in", "at", "from", "near", "me", "my", "please", "pls", "here", "around", "nearby", "within",
                 "dans", "chez", "moi", "ici", "pres", "bei", "mir", "hier", "aqui", "cerca"}


def clean_search_text(query: str, country: str | None = None) -> str:
    """The keywords a store should really get: no country / region words, no conversational filler.

    "pc gamer in morocco" -> "pc gamer"; "best laptop for me in Germany" -> "best laptop".
    Nothing is ever emptied: if the cleanup would remove every word, the original query is kept.
    """
    text = " " + normalize(query) + " "
    for phrase in _FILLER_PHRASES:
        text = text.replace(" " + normalize(phrase) + " ", " ")
    out: list[str] = []
    for tok in text.split():
        if tok in COUNTRY_WORDS or tok in _FILLER_WORDS:
            continue
        out.append(tok)
    if country and len(country) == 2:
        out = [t for t in out if t != country.lower()] or out
    cleaned = " ".join(out).strip()
    return cleaned or normalize(query) or query.strip()


# --------------------------------------------------------------------------- model tokens / query mode
_NOT_MODEL = re.compile(
    r"^(\d{1,2}(am|pm|h|hrs?|hours?|mins?|minutes?|s|sec|days?|weeks?|months?|years?|yrs?|x)"
    r"|\d+(st|nd|rd|th)|\d+(k|eur|euros?|usd|gbp|inr|rs|cad|dollars?|bucks|pounds?)"
    r"|mp3|mp4|b2b|2fa|4k|8k|5g|4g|3d)$",
    re.IGNORECASE,
)
_CAPACITY = re.compile(r"^\d+(gb|tb|mb|ml|l|cl|g|kg|mah|wh|hz|w|v|inch|in|cm|mm|mp)$", re.IGNORECASE)


def is_model_token(tok: str) -> bool:
    """A token that names a concrete model / variant: 'xm5', 'a2342', '710', '256gb', 'rtx4070'."""
    if len(tok) < 2 or len(tok) > 20 or _NOT_MODEL.match(tok):
        return False
    if not any(c.isdigit() for c in tok):
        return False
    if _CAPACITY.match(tok):
        return True
    if tok.isdigit():  # "710", "15": a bare number is a model only in the 2-5 digit range, and never a year
        return 2 <= len(tok) <= 5 and not (1800 <= int(tok) <= 2100)
    return any(c.isalpha() for c in tok)


def model_tokens(query: str) -> list[str]:
    return [t for t in tokens(clean_search_text(query)) if is_model_token(t)]


def content_tokens(query: str) -> list[str]:
    """Query words that say something about the product (no stop words, colors, sizes, countries)."""
    out = []
    for t in tokens(clean_search_text(query)):
        if t in STOP_WORDS or t in COLOR_WORDS or t in COUNTRY_WORDS or t in SIZE_WORDS or len(t) < 2:
            continue
        out.append(t)
    return out


def query_mode(query: str, brands: list[str] | None = None) -> str:
    """'specific' (one named product: brand + model, or a long product name with a model token) | 'broad'.

    Signals (all computed from the cleaned query):
      - a model token (alphanumeric 'xm5' / 'a2342' / 'rtx4070', a capacity '256gb' / '50ml', or a bare 2-5
        digit number that is not a year), AND
      - either a known brand from the intent, or at least 3 content words (a full product name).
    Everything else - categories, "best X", "X for Y", opinion questions - stays 'broad'.
    """
    content = content_tokens(query)
    models = [t for t in content if is_model_token(t)]
    if not models:
        return "broad"
    words = [t for t in content if not is_model_token(t) and t not in GENERIC_WORDS]
    if brands:
        return "specific"
    return "specific" if len(words) >= 2 else "broad"


# --------------------------------------------------------------------------- accessory / wrong category
ACCESSORY_NOUNS: set[str] = {
    "case", "cases", "cover", "covers", "holder", "bracket", "mount", "mounts", "stand", "strap", "straps",
    "skin", "skins", "sleeve", "pouch", "protector", "protectors", "film", "glass", "adapter", "adaptor",
    "replacement", "spare", "spares", "cable", "charger", "clip", "grip", "shell", "bumper", "lanyard",
    "etui", "housse", "coque", "coques", "support", "protection", "rechange", "remplacement", "sangle",
    "hulle", "huelle", "schutzhulle", "schutzfolie", "halterung", "halter", "ersatz", "zubehor", "zubehoer",
    "funda", "carcasa", "soporte", "repuesto", "correa", "protectora", "غطاء", "حافظة", "حامل",
}
_FOR_WORDS = {"for", "fits", "fit", "compatible", "kompatibel", "pour", "fur", "fuer", "para", "per",
              "passend", "adapte", "convient"}
_ACCESSORY_PHRASES = (
    "compatible with", "compatible avec", "kompatibel mit", "compatible con", "screen protector",
    "protecteur d ecran", "schutzfolie", "kit for", "kit pour", "accessories", "accessoires", "zubehor",
    "zubehoer", "accesorios", "accessory", "spare part", "spare parts", "piece de rechange", "ersatzteil",
)
_ACCESSORY_LEAD = {"replacement", "spare", "ersatz", "repuesto", "rechange", "remplacement"}


def is_accessory(title: str, query_words: set[str] | None = None) -> bool:
    """True when the title says the item is FOR a product instead of being it ("Hard Case for ProSensor 710").

    Opt-out: when the query itself asks for that kind of item ("case for iphone 15"), nothing is dropped.
    """
    qw = query_words or set()
    if qw & (ACCESSORY_NOUNS | {"accessory", "accessories", "accessoire", "accessoires", "zubehor"}):
        return False
    norm = normalize(title)
    toks = norm.split()
    if any(p in norm for p in _ACCESSORY_PHRASES):
        return True
    if toks and toks[0] in _ACCESSORY_LEAD:
        return True
    for i, tok in enumerate(toks):
        if tok in ACCESSORY_NOUNS and any(t in _FOR_WORDS for t in toks[i + 1: i + 5]):
            return True
    return False


# Obvious non-products for a shopping intent. Each rule drops a title unless the query asks for the same thing.
# (name, title tokens, title phrases, query opt-out words)
WRONG_CATEGORY_RULES: tuple[tuple[str, set[str], tuple[str, ...], set[str]], ...] = (
    ("magazine",
     {"magazine", "magazines", "magazin", "zeitschrift", "revue", "issue", "issues", "numero"},
     ("back issue", "back issues"),
     {"magazine", "magazines", "magazin", "zeitschrift", "revue", "issue", "numero"}),
    ("digital_item",
     {"account", "accounts", "mod", "mods", "modded", "boosting", "boost", "giftcard", "skins"},
     ("class mod", "cd key", "game key", "steam key", "activation key", "license key", "product key",
      "digital code", "digital download", "instant delivery"),
     {"account", "mod", "mods", "key", "boost", "code", "game", "jeu", "spiel", "juego", "gaming"}),
    ("collectible",
     {"postcard", "postcards", "postkarte", "stamp", "stamps", "briefmarke", "poster", "print", "prints",
      "lithograph", "collectible", "collectable", "ephemera", "antique", "antik", "vintage", "memorabilia"},
     ("carte postale", "cartes postales", "ca 19", "old photo", "photo ancienne"),
     {"postcard", "postcards", "stamp", "poster", "print", "vintage", "antique", "collectible", "photo",
      "memorabilia", "carte", "postale"}),
    ("publication",
     {"manual", "handbuch", "paperback", "hardcover", "taschenbuch", "ebook", "audiobook"},
     ("user guide", "owners manual", "instruction manual", "mode d emploi", "guide d utilisation",
      "repair manual", "service manual"),
     {"manual", "book", "books", "guide", "livre", "buch", "ebook", "handbuch"}),
)
_OLD_YEAR = re.compile(r"\b(1[89]\d\d)\b")


def wrong_category(title: str, query_words: set[str] | None = None) -> str | None:
    """The rule name when the title is not a shoppable product for this query, else None."""
    qw = query_words or set()
    norm = normalize(title)
    toks = set(norm.split())
    for name, bad_tokens, phrases, optout in WRONG_CATEGORY_RULES:
        if qw & optout:
            continue
        if (toks & bad_tokens) or any(p in norm for p in phrases):
            return name
        if name == "collectible":
            m = _OLD_YEAR.search(norm)  # "BELGIUM French soldiers in Morocco BYRRH advertising PC 1930"
            if m and int(m.group(1)) <= 1975:
                return name
    if not (qw & {"level", "lvl", "mod", "account", "boost", "game", "gaming", "jeu", "spiel", "juego"}):
        if re.search(r"\b(lvl|level)\s*\d{2,3}\b", norm):
            return "digital_item"
    return None


# --------------------------------------------------------------------------- scoring
# A query term's weight: how much its absence from a title should hurt.
W_MODEL, W_RARE, W_CATEGORY, W_PLAIN, W_GENERIC = 2.5, 1.5, 1.2, 1.0, 0.4

MIN_SCORE_BROAD = 0.55
MIN_SCORE_SPECIFIC = 0.70


def term_weight(term: str, brands: set[str]) -> float:
    if is_model_token(term):
        return W_MODEL
    if term in brands:
        return W_RARE
    if term in GENERIC_WORDS:
        return W_GENERIC
    if term in CATEGORY_WORDS:
        return W_CATEGORY
    if len(term) >= 6:  # a long word nobody uses as filler ("prosensor", "argan" is short but unknown)
        return W_RARE
    return W_PLAIN


def core_terms(query: str, brands: list[str] | None = None) -> list[tuple[str, float]]:
    """The query's content words with their IDF-style weights, most distinctive first."""
    bset = {normalize(b) for b in (brands or [])}
    bwords = {w for b in bset for w in b.split()}
    seen: set[str] = set()
    out: list[tuple[str, float]] = []
    for t in content_tokens(query):
        if t in seen:
            continue
        seen.add(t)
        out.append((t, term_weight(t, bwords)))
    return sorted(out, key=lambda x: -x[1])


def _group_hit(term: str, title_tokens: list[str], title_groups: set[str]) -> bool:
    group = WORD_GROUP.get(term)
    if group and group in title_groups:
        return True
    if not group:
        return False
    for word in SYNONYM_GROUPS[group]:  # compounds: "arganol" contains "argan" / ends with "ol"
        if len(word) >= 4 and any(word in tok for tok in title_tokens):
            return True
        if len(word) <= 3 and any(len(tok) >= 6 and tok.endswith(word) for tok in title_tokens):
            return True
    return False


def term_in_title(term: str, title_tokens: list[str], title_groups: set[str]) -> bool:
    """Is this query term represented in the title (directly, as a compound part, or via the synonym map)?"""
    if term in title_tokens:
        return True
    has_digit = any(c.isdigit() for c in term)
    for tok in title_tokens:
        if tok.rstrip("+") == term.rstrip("+"):  # "710+" on the listing, "710" in the query
            return True
        if has_digit and len(term) >= 2 and tok.startswith(term) and not tok[len(term)].isdigit():
            return True  # "710pro", "15pro"
        if has_digit and len(term) >= 3 and any(c.isalpha() for c in term) and tok.endswith(term):
            return True  # "wh1000xm5" for the query's "xm5"
        if len(term) >= 4 and (tok.startswith(term) or (len(tok) >= 4 and term.startswith(tok))):
            return True
        if len(term) >= 5 and term in tok:
            return True
    return _group_hit(term, title_tokens, title_groups)


@dataclass
class RelevanceVerdict:
    """Why a candidate was kept or dropped. `score` is 0..1; `ok` compares it with the mode's threshold."""

    score: float
    reason: str
    mode: str = "broad"
    accessory: bool = False
    wrong_category: str | None = None
    brand_mismatch: bool = False
    missing: list[str] = field(default_factory=list)
    matched: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.score >= (MIN_SCORE_SPECIFIC if self.mode == "specific" else MIN_SCORE_BROAD)


def judge(title: str, query: str, *, mode: str | None = None, brands: list[str] | None = None,
          must_have: list[str] | None = None, product_brand: str | None = None) -> RelevanceVerdict:
    """Score one product title against the query. See the module docstring for the rules."""
    mode = mode or query_mode(query, brands)
    qwords = set(content_tokens(query)) | {normalize(m) for m in (must_have or [])}
    terms = core_terms(query, brands)
    title_toks = tokens(title)
    title_groups = {WORD_GROUP[t] for t in title_toks if t in WORD_GROUP}

    if is_accessory(title, qwords):
        return RelevanceVerdict(0.0, "accessory for the product, not the product", mode, accessory=True)
    bad = wrong_category(title, qwords)
    if bad:
        return RelevanceVerdict(0.0, f"not a shoppable product ({bad})", mode, wrong_category=bad)

    if not terms:
        return RelevanceVerdict(1.0, "no distinctive query terms to check", mode)

    matched = [t for t, _ in terms if term_in_title(t, title_toks, title_groups)]
    missing = [t for t, _ in terms if t not in matched]
    total = sum(w for _, w in terms)
    score = sum(w for t, w in terms if t in matched) / total if total else 1.0

    # Core-term rule: the most distinctive term(s) must be represented, whatever the rest covers.
    top_weight = terms[0][1]
    if top_weight >= W_CATEGORY:
        core_missing = [t for t, w in terms if w == top_weight and t not in matched]
        if core_missing:
            return RelevanceVerdict(min(score, 0.3), f"missing core term(s): {', '.join(core_missing)}", mode,
                                    missing=missing, matched=matched)

    if mode == "specific":
        needed = [t for t, _ in terms if is_model_token(t)]
        gone = [t for t in needed if t not in matched]
        if gone:
            return RelevanceVerdict(min(score, 0.3), f"different model (missing {', '.join(gone)})", mode,
                                    missing=missing, matched=matched)
        qbrands = {normalize(b) for b in (brands or [])}
        pbrand = normalize(product_brand)
        if qbrands and pbrand and pbrand not in qbrands and not any(b in pbrand or pbrand in b for b in qbrands):
            return RelevanceVerdict(min(score, 0.3), f"different brand ({product_brand})", mode,
                                    brand_mismatch=True, missing=missing, matched=matched)

    reason = "matches every query term" if not missing else f"matches {', '.join(matched) or 'nothing'}"
    return RelevanceVerdict(round(score, 3), reason, mode, missing=missing, matched=matched)


# --------------------------------------------------------------------------- dedupe
_DEDUPE_NOISE = {"new", "neu", "nouveau", "nuevo", "edition", "version", "with", "mit", "avec", "con", "and",
                 "und", "et", "y", "the", "for", "fur", "pour", "para"}


def title_signature(title: str, brand: str | None = None, model: str | None = None) -> str:
    """Key for 'the same product listed twice': brand+model when known, else the significant title words."""
    if brand and model:
        return f"bm:{normalize(brand)}|{normalize(model).replace(' ', '')}"
    toks = [t for t in tokens(title) if t not in _DEDUPE_NOISE and t not in COLOR_WORDS
            and (len(t) > 1 or t.isdigit())]
    return "t:" + " ".join(sorted(dict.fromkeys(toks))[:8])
