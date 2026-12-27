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
    are dropped unless the query asked for exactly that;
  - this app sells PHYSICAL products: movies / series / music / e-books / digital codes are dropped (by title AND
    by URL), listings that are really junk (stickers, driver discs, "untested" lots, keyword-stuffed multi-model
    titles) are dropped, and for a named model the verdict carries a TIER: 1 = exact, 2 = close (same base model,
    different / missing suffix: "GTX 1060 6GB" for "GTX 1060 Ti"). Ranking shows exact first, then close ones.
"""

import re
import unicodedata
from dataclasses import dataclass, field, replace
from functools import lru_cache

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

# Words that must never be "core terms" of a query ("only gtx 1060 ti gpu" is about the GTX 1060 Ti).
STOP_WORDS |= {
    "only", "just", "simply", "also", "latest", "newest", "newer", "recent", "exactly", "precisely", "actually",
    "anything", "something", "pls", "plz",
    "seulement", "uniquement", "juste", "seul", "seule", "dernier", "derniere", "nur", "bloss", "aktuell",
    "neueste", "neuste", "solo", "solamente", "ultimo", "فقط",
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
    "gpu": ("gpu", "gpus", "graphics", "graphic", "videocard", "vga", "grafikkarte", "grafica", "graphique",
            "graphiques"),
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
    "steamer": ("steamer", "steamers", "defroisseur", "defroisseurs", "lisseur", "lisseurs", "dampfglatter",
                "kleiderdampfer", "dampfbugler", "vaporera", "vaporizador", "مكواة"),
    "sandals": ("sandal", "sandals", "sandale", "sandalen", "sandalia", "sandalias", "claquettes"),
    "boots": ("boot", "boots", "botte", "bottes", "stiefel", "bota", "botas"),
}
SYNONYM_GROUPS["shoes"] = (*SYNONYM_GROUPS["shoes"], "footwear", "chaussant", "laufschuh", "sportschuhe",
                           "sportschuh", "calzado", "deportivas", "scarpe", "scarpa")
WORD_GROUP: dict[str, str] = {w: g for g, words in SYNONYM_GROUPS.items() for w in words}
# Category-ish words carry a bit more weight than a random adjective.
CATEGORY_WORDS: set[str] = set(WORD_GROUP)

# Modifier groups: cross-language equivalents of words that qualify a product ("running", "men", "kids") without
# being a product category. They help a title match ("Chaussures de course Homme" for "men running shoes"), but
# never make a query term a category noun (so they are not suggested as a broader search).
MODIFIER_GROUPS: dict[str, tuple[str, ...]] = {
    "running": ("running", "run", "jogging", "course", "courir", "laufen", "lauf", "laufschuhe", "correr",
                "carrera", "corsa", "trail", "جري"),
    "men": ("men", "mens", "man", "homme", "hommes", "herren", "herr", "hombre", "hombres", "uomo", "رجال"),
    "women": ("women", "womens", "woman", "femme", "femmes", "damen", "dame", "mujer", "mujeres", "donna",
              "نساء"),
    "garment": ("garment", "garments", "clothes", "clothing", "vetement", "vetements", "kleidung", "kleider",
                "ropa", "prenda", "prendas"),
    "wireless": ("wireless", "kabellos", "kabellose", "kabelloser", "inalambrico", "inalambricos", "inalambrica",
                 "inalambricas", "لاسلكي", "لاسلكية"),
    "kids": ("kids", "kid", "children", "child", "enfant", "enfants", "kinder", "nino", "ninos", "junior", "jr",
             "boys", "girls", "garcon", "fille", "bambini", "اطفال"),
}
MODIFIER_WORD_GROUP: dict[str, str] = {w: g for g, words in MODIFIER_GROUPS.items() for w in words}
_ALL_GROUPS: dict[str, tuple[str, ...]] = {**SYNONYM_GROUPS, **MODIFIER_GROUPS}


# "wireless" written as two words: no single word of the phrase may count alone ("avec fil" is wired)
_WIRELESS_PHRASES = {("sans", "fil"), ("senza", "fili"), ("sin", "cable"), ("sin", "cables")}


def group_of(word: str) -> str | None:
    return WORD_GROUP.get(word) or MODIFIER_WORD_GROUP.get(word)


# Soft words: adjectives / audience / purpose words ("comfortable", "beginners", "handheld", "powerful"). They
# raise a score when the title has them and NEVER drop an item that lacks them.
SOFT_WORDS: set[str] = {
    "comfortable", "comfy", "lightweight", "beginner", "beginners", "handheld",
    "powerful", "strong", "durable", "sturdy", "quiet", "silent", "fast", "quick", "compact", "foldable",
    "folding", "adjustable", "ergonomic", "waterproof", "breathable", "stylish", "trendy", "casual", "modern",
    "classic", "perfect", "ideal", "easy", "simple", "daily", "everyday", "gift", "gifts", "cadeau", "regalo",
    "geschenk", "adults", "adult", "teen", "teens", "boys", "girls", "boy", "girl", "enfant", "enfants",
    "kinder", "ninos", "nino", "mens", "womens", "unisex", "professional", "cheap", "affordable", "budget",
    "efficient", "effective", "ultralight", "versatile", "lasting",
    "confortable", "leger", "legere", "puissant", "puissante", "debutant", "debutants", "portatif",
    "bequem", "leicht", "anfanger", "tragbar", "comodo", "comodos", "ligero", "principiantes", "potente",
    "garment", "garments", "clothes", "clothing", "premium", "nice", "beautiful", "amazing", "awesome",
    "popular", "trending",
    "bestseller",
}
_SOFT_SUFFIX = re.compile(r"^[a-z]{4,}(?:able|ible|ful|proof)$")
_RES_TOKEN = re.compile(r"^(?:\d{3,4}p|\d{1,2}k|\dg|\d{1,3}hz)$")  # 1080p, 4k, 5g, 120hz: soft qualifiers


def is_soft_word(tok: str) -> bool:
    if tok in SOFT_WORDS or _RES_TOKEN.match(tok):
        return True
    return bool(_SOFT_SUFFIX.match(tok)) and tok not in CATEGORY_WORDS


# Spec values with a unit ("1200w", "256 gb", "50ml", "16 inch"): soft too. A DIFFERENT value of the same unit makes
# the item a CLOSE match ("different wattage"), a missing one changes nothing.
_SPEC_UNITS = r"(?:gb|tb|mb|ml|cl|l|g|kg|mah|wh|hz|ghz|mhz|w|kw|v|inch|in|cm|mm|mp|oz|lb|litres?|liters?|watts?)"
_SPEC_RX = re.compile(rf"(?<![\w.])(\d+(?:[.,]\d+)?)\s?({_SPEC_UNITS})(?![a-z0-9])", re.IGNORECASE)
_UNIT_CANON = {"watt": "w", "watts": "w", "litre": "l", "litres": "l", "liter": "l", "liters": "l", "inch": "in"}
_UNIT_LABEL = {"w": "wattage", "kw": "wattage", "gb": "capacity", "tb": "capacity", "mb": "capacity",
               "ml": "volume", "cl": "volume", "l": "volume", "g": "weight", "kg": "weight", "oz": "weight",
               "lb": "weight", "mah": "battery capacity", "wh": "battery capacity", "hz": "refresh rate",
               "ghz": "frequency", "mhz": "frequency", "v": "voltage", "in": "size", "cm": "size", "mm": "size",
               "mp": "resolution"}


def extract_specs(text: str | None) -> list[tuple[str, str]]:
    """[("1200", "w"), ("256", "gb")] from free text: value + unit, glued or spaced."""
    out: list[tuple[str, str]] = []
    for m in _SPEC_RX.finditer(strip_accents((text or "").lower())):
        unit = _UNIT_CANON.get(m.group(2).lower(), m.group(2).lower())
        val = m.group(1).replace(",", ".")
        val = val[:-2] if val.endswith(".0") else val
        out.append((val, unit))
    return out


def strip_specs(text: str) -> str:
    return _SPEC_RX.sub(" ", strip_accents(text.lower()))


def is_spec_token(tok: str) -> bool:
    return bool(re.fullmatch(rf"\d+(?:[.,]\d+)?{_SPEC_UNITS}", tok, re.IGNORECASE))


def spec_gaps(query: str, title: str) -> list[str]:
    """Human notes for query specs the title contradicts: ["different wattage (1500w, not 1200w)"]. A spec the
    title doesn't mention at all is no gap."""
    t_specs = extract_specs(title)
    notes: list[str] = []
    for val, unit in extract_specs(query):
        same = [v for v, u in t_specs if u == unit]
        if same and val not in same:
            notes.append(f"different {_UNIT_LABEL.get(unit, 'spec')} ({same[0]}{unit}, not {val}{unit})")
    return notes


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
    "para mi", "cerca de mi", "close to me", "delivered to me", "shipped to me", "brand new",
)
_FILLER_WORDS = {"in", "at", "from", "near", "me", "my", "please", "pls", "here", "around", "nearby", "within",
                 "dans", "chez", "moi", "ici", "pres", "bei", "mir", "hier", "aqui", "cerca"}
# Words that say nothing about the product: stores answered "only gtx 1060 ti gpu" with stickers and bundles.
_QUERY_FILLER = {"only", "just", "simply", "plz", "some", "any", "the", "latest", "newest", "best", "exactly",
                 "precisely", "seulement", "uniquement", "juste", "nur", "bloss", "solo", "solamente", "فقط"}
_ARTICLES_BEFORE_PRODUCT = {"a", "an"}  # dropped unless last ("vitamin a")
_NEW_KEEP = {"balance", "era", "york", "look", "holland", "castle", "order", "jersey", "zealand", "man", "girl"}
# "i want ...", "looking for ...", "do research about ...", "what do you think of ..." at the start of the query.
# The regexes are written for the RAW text (case-insensitive, accents / apostrophes tolerated): the product words that
# follow are the product, everything in front of them is the user talking to the assistant.
_W_POLITE = (r"(?:(?:hey|hi|hello|hola|salam|bonjour|so|ok|okay|well|please|pls|plz|kindly|and|then|also|just|"
             r"s'il\s+(?:te|vous)\s+pla[iî]t|svp|stp|bitte|por\s+favor)[\s,.!:;-]+)*")
_W_ASK = (r"(?:(?:can|could|would|will|may)\s+(?:you|u)\s+(?:please\s+|kindly\s+)?(?:help\s+me\s+(?:to\s+)?)?"
          r"|(?:peux|pouvez|pourrais|pourriez)[\s-]*(?:tu|vous)\s+(?:me\s+)?"
          r"|(?:i\s+|we\s+)?(?:really\s+)?(?:want|need|would\s+like|['’]?d\s+like|wanna|would\s+love|have)\s+(?:you\s+)?to\s+"
          r"|i['’]d\s+(?:like|love)\s+(?:you\s+)?to\s+|i['’]m\s+(?:trying|going)\s+to\s+"
          r"|(?:i\s+)?(?:am|['’]?m)\s+(?:trying|going)\s+to\s+|help\s+me\s+(?:to\s+)?|let['’]?s\s+|go\s+and\s+)?")
_W_ACT = (r"(?:(?:do|make|run|start|perform|conduct|launch|begin)\s+(?:a\s+|an\s+|some\s+|the\s+|me\s+(?:a\s+)?)?"
          r"(?:deep\s+|quick\s+|full\s+|detailed\s+|price\s+|web\s+|online\s+|good\s+)?"
          r"(?:research|search|check|comparison|investigation|lookup)"
          r"|research(?:ing)?|search(?:ing)?|look(?:ing)?\s*up|look(?:ing)?\s+(?:into|for|at)|find(?:ing)?(?:\s+out)?|"
          r"check(?:ing)?(?:\s+out)?|compare|comparing|investigate|give\s+me|show\s+me|tell\s+me(?:\s+more)?|"
          r"get\s+me|get|buy|purchase|order|know|learn|read|hear|see|explain|review)")
_W_INFO = (r"(?:\s+(?:me\s+)?(?:more\s+|some\s+|all\s+the\s+|the\s+)?"
           r"(?:info(?:rmation)?s?|details?|specs?|specifications?|reviews?|opinions?|prices?|costs?|everything|anything|"
           r"something|stuff)(?=\s))?")
_W_PREP = r"(?:\s+(?:about|on|for|into|of|regarding|concerning|abt|at))?"
_W_FIXED = (
    # questions about a product
    r"what\s+(?:do\s+you|do\s+u|would\s+you|did\s+you)\s+think\s+(?:about|of|on)",
    r"what(?:['’]?s|\s+is)\s+your\s+(?:opinion|take|view|thought|thoughts)\s+(?:on|about|of)",
    r"what\s+(?:about|do\s+you\s+know\s+about|can\s+you\s+tell\s+me\s+about|is\s+known\s+about)",
    r"how\s+(?:about|good\s+is|is|are)",
    r"(?:any\s+)?(?:thoughts|opinions?|reviews?|feedback)\s+(?:on|about|of|for)",
    r"your\s+(?:opinion|thoughts)\s+(?:on|about|of)",
    r"is\s+(?:it|this)\s+(?:good|worth)(?:\s+to\s+buy)?",
    r"(?:what(?:['’]?s|\s+is|\s+are)\s+(?:the\s+)?)?(?:best\s+)?(?:price|prices|cost|costs)\s+(?:of|for)",
    r"how\s+much\s+(?:is|are|does|do|for|would)",
    r"compare\s+(?:the\s+)?(?:prices?|costs?)\s+(?:of|for)",
    r"(?:i\s+)?(?:wanna|want\s+to|would\s+like\s+to|['’]?d\s+like\s+to|need\s+to)\s+know\s+(?:more\s+)?(?:about|on|of)",
    r"tell\s+me\s+(?:the\s+)?(?:price|prices|cost)\s+(?:of|for)",
    # French
    r"(?:fais|fait|faire|fait[- ]moi|fais[- ]moi)\s+(?:une\s+|un\s+)?(?:recherche|comparatif|comparaison)"
    r"\s+(?:sur|pour|de|des|du)",
    r"recherch(?:e|er|es)(?:[\s-]+moi)?\s+(?:sur|pour|de|des|du|d['’])?",
    r"renseigne[\s-]*moi\s+(?:sur|à\s+propos\s+de|a\s+propos\s+de)",
    r"parle[\s-]*moi\s+(?:de|du|des|d['’])",
    r"dis[\s-]*moi\s+(?:tout\s+)?(?:sur|de|du|des|d['’])",
    r"(?:que|qu['’]en)\s+penses[\s-]*tu\s+(?:de|du|des|d['’])?",
    r"qu['’]en\s+pens(?:es|ez)[\s-]*(?:tu|vous)\s+(?:de|du|des|d['’])?",
    r"(?:infos?|informations?|renseignements?|d[ée]tails|avis)\s+(?:sur|de|du|des|d['’]|à\s+propos\s+de)",
    r"je\s+(?:veux|voudrais|souhaite)\s+(?:savoir|connaitre|connaître)\s+(?:plus\s+)?(?:sur|de|du|des|d['’])?",
    r"c['’]est\s+quoi|combien\s+(?:co[uû]te|co[uû]tent|vaut)",
    r"(?:quel\s+est\s+)?(?:le\s+)?prix\s+(?:de|du|des|d['’])",
    r"cherche(?:r)?(?:[\s-]+moi)?|trouve[\s-]*moi|montre[\s-]*moi|donne[\s-]*moi",
    # German
    r"recherchiere\s+(?:bitte\s+)?(?:über|ueber|nach|zu)?", r"informationen\s+(?:über|ueber|zu|von)",
    r"was\s+(?:hältst|haeltst|haltst)\s+du\s+von", r"erz[äa]hl\s+mir\s+(?:von|über|ueber)",
    r"(?:der\s+)?preis\s+(?:von|für|fuer)", r"wie\s+viel\s+kostet", r"suche\s+(?:bitte\s+)?(?:nach)?",
    # Spanish
    r"investiga(?:r)?\s+(?:sobre|acerca\s+de)?", r"busca(?:r)?\s+(?:informaci[oó]n\s+)?(?:sobre|de|acerca\s+de)?",
    r"informaci[oó]n\s+(?:sobre|de|acerca\s+de)", r"h[aá]blame\s+(?:de|sobre)", r"qu[ée]\s+opinas\s+(?:de|sobre)",
    r"(?:el\s+)?precio\s+(?:de|del)", r"cu[aá]nto\s+(?:cuesta|vale)",
    # Darija / Arabic (latin letters)
    r"(?:ach|chh?|ash|sh)\s*[37]?al\s+(?:taman|ta?man|s[3a]ar|s3ar)(?:\s+(?:dyal|d|dial|dyial))?",
    r"(?:chh?al|shh?al|ach[37]al)\s+(?:ktaman|kayt?man|ka?ydir|howa)", r"(?:taman|s3ar|se3r)\s+(?:dyal|d|dial)",
    r"(?:bghit|bgh?it|bghina|bghi|baghi)\s+(?:n|ne)?(?:3ref|3rf|e3ref|3araf|n3ref)\s+(?:3la|ela|3lach|f|fi)",
    r"(?:bghit|bghi|baghi|bghina)\s+n?[9q]ell?[ae]b\s+(?:3la|fi|ela)",
    r"(?:bghit|bghi|baghi|bghina)\s+nchouf\s+(?:3la|fi)?", r"(?:9|q)ell?[ae]b\s+(?:liya\s+)?(?:3la|fi|ela)",
    r"(?:dir|dirli|dir\s+liya)\s+(?:chi\s+)?(?:recherche|research|bahth|search)\s+(?:3la|fi|ela|about)?",
    r"chouf\s+(?:liya\s+)?(?:3la|fi)?", r"3tini\s+(?:info|ma3lomat)\s+(?:3la|3an)",
    r"ma3lomat\s+(?:3la|3an)", r"ach\s+kat(?:dir|gol|7al)\s+(?:3la|fi)", r"search\s+broader",
    # Arabic script
    r"ابحث\s+لي\s+عن", r"ابحث\s+عن", r"بحث\s+عن", r"معلومات\s+عن", r"ما\s+رأيك\s+(?:في|ب)", r"كم\s+(?:سعر|ثمن)",
    r"بغيت\s+(?:نعرف|نقلب)\s+(?:على|علی|عن)", r"قلب\s+لي\s+(?:على|عن)", r"شحال\s+(?:ثمن|تمن|سعر)",
    r"(?:سعر|ثمن|تمن)",
)
_W_ART = r"(?:(?:the|a|an|my|this|that|la|le|les|el|los|las|un|une|der|die|das)\s+|l['’])?"
_WRAPPER_LEAD = re.compile(
    rf"^\s*{_W_POLITE}(?:(?:{'|'.join(_W_FIXED)})|{_W_ASK}{_W_ACT}{_W_INFO}{_W_PREP})(?=[\s:,\-]+\S)[\s:,\-]*{_W_ART}",
    re.IGNORECASE)
_WRAPPER_TAIL = re.compile(
    r"(?:[\s,.!?-]+(?:please|pls|plz|thanks|thank\s+you|merci|svp|stp|bitte|gracias|"
    r"s['’]il\s+(?:te|vous)\s+pla[iî]t|is\s+(?:it|this)\s+(?:any\s+|really\s+)?(?:good|worth(?:\s+it|\s+buying)?)|"
    r"worth\s+(?:it|buying)|(?:any\s+|some\s+)?(?:reviews?|opinions?|feedback)|(?:full\s+)?(?:specs|specifications)|"
    r"(?:any\s+)?(?:info|information)|details|prices?|price\s+(?:in|at|for)\s+\w+(?:\s+\w+)?|"
    r"(?:ch|sh|ach)[37]?al\s+(?:taman|ktaman)|taman|s3ar|prix|precio|preis|"
    r"vs\.?\s+(?:others?|alternatives?)|comparison|compare\s+prices?))+[\s.!?]*$", re.IGNORECASE)
# words that are conversation, never a brand / product: the long-query shortener must not pick them
WRAPPER_WORDS: set[str] = {
    "research", "researching", "search", "searching", "about", "info", "information", "informations", "infos",
    "details", "review", "reviews", "opinion", "opinions", "thoughts", "think", "compare", "comparison", "check",
    "checking", "know", "tell", "explain", "regarding", "concerning", "recherche", "renseigne", "renseignements",
    "avis", "investiga", "informacion", "recherchiere", "informationen", "taman", "s3ar", "lookup", "look", "please",
    "pls", "plz", "hello", "hi", "hey", "kindly", "specs", "worth", "good", "prices", "price", "cost", "give",
    "show", "find", "get", "do", "does", "did", "can", "could", "would", "should", "want", "need", "wanna", "like",
    "love", "buy", "purchase", "order", "some", "any", "thing", "stuff", "just", "only", "really", "very", "more",
    "bghit", "bghina", "baghi", "chhal", "ach7al", "chouf", "dir", "3la",
}


def strip_wrappers(text: str | None) -> str:
    """"Do research about Keychron C2 Pro" -> "Keychron C2 Pro": the conversational wrapper around the product
    (EN / FR / DE / ES / Darija / Arabic) removed from the start and the end of the raw text. A text that is ONLY a
    wrapper is returned unchanged (never emptied)."""
    t = (text or "").strip()
    out = t
    for _ in range(4):
        m = _WRAPPER_LEAD.match(out)
        if not m or m.end() >= len(out):
            break
        out = out[m.end():].lstrip()
    for _ in range(2):
        m = _WRAPPER_TAIL.search(out)
        if not m or m.start() == 0:
            break
        out = out[: m.start()].rstrip()
    return out or t


_LEAD_PHRASE = re.compile(
    r"^(?:(?:hey|hi|hello|salam|hola)\s+)?(?:i\s+(?:really\s+)?(?:want|need|am looking for|m looking for|d like|"
    r"would like|am searching for|m searching for|ve been looking for)|(?:can|could) you (?:please )?(?:find|show|get|"
    r"search for)(?: for)?(?: me)?|do you (?:have|sell)|(?:looking|look|search|searching) for|"
    r"(?:find|show|give|get) me|je (?:cherche|veux|voudrais)|ich (?:suche|brauche)|busco|quiero|cherche|bghit|بغيت)\s+")


def clean_search_text(query: str, country: str | None = None) -> str:
    """The keywords a store should really get: no country / region words, no conversational filler.

    "pc gamer in morocco" -> "pc gamer"; "best laptop for me in Germany" -> "laptop";
    "i want only gtx 1060 ti gpu" -> "gtx 1060 ti gpu".
    Nothing is ever emptied: if the cleanup would remove every word, the original query is kept.
    """
    text = " " + normalize(strip_wrappers(query)) + " "
    for phrase in _FILLER_PHRASES:
        text = text.replace(" " + normalize(phrase) + " ", " ")
    text = text.strip()
    for _ in range(2):
        text = _LEAD_PHRASE.sub("", text).strip()
    toks = text.split()
    out: list[str] = []
    for i, tok in enumerate(toks):
        last = i == len(toks) - 1
        if tok in COUNTRY_WORDS or tok in _FILLER_WORDS or tok in _QUERY_FILLER:
            continue
        if tok in _ARTICLES_BEFORE_PRODUCT and not last:
            continue
        if tok == "new" and (last or (toks[i + 1] not in _NEW_KEEP)):
            continue
        out.append(tok)
    if country and len(country) == 2:
        out = [t for t in out if t != country.lower()] or out
    cleaned = " ".join(out).strip()
    return cleaned or normalize(query) or query.strip()


def is_short_title(title: str | None) -> bool:
    """A suspiciously short listing title ("adidas", "PUMA", "Feethit"): the card gave the brand, not the title."""
    t = (title or "").strip()
    return len(t) <= 12 or len(t.split()) <= 2


def typed_brands(query: str, brands: list[str] | None) -> list[str]:
    """The brands the user really wrote in the query. The LLM happily infers "Nvidia" for "gtx 1060 ti": such a
    brand must neither be sent to the stores nor decide relevance (an EVGA card is a GTX 1060 too)."""
    qn = " " + normalize(query) + " "
    return [b for b in (brands or []) if b and (" " + normalize(b) + " ") in qn]


def effective_brands(query: str, brands: list[str] | None, followup: bool = False) -> list[str]:
    """Brands that count for this search: the typed ones; a follow-up refinement ("only Sony") counts as typed."""
    return list(brands or []) if followup else typed_brands(query, brands)


# soft words a shop's search still understands and that change the product ("waterproof boots", "foldable chair")
_USEFUL_SOFT = {"waterproof", "foldable", "folding", "adjustable", "handheld", "ergonomic", "unisex", "adults", "adult"}


def _is_opinion(extra: str) -> bool:
    """"comfortable", "beginner-friendly", "stylish": shops match words, such a word turns a full result page into an
    empty (or an absurd) one. It still counts in the ranking."""
    words = [w for w in re.split(r"[\s\-]+", normalize(extra)) if w not in ("for", "and", "friendly", "very")]
    return all((w in SOFT_WORDS or _SOFT_SUFFIX.match(w)) and w not in _USEFUL_SOFT and w not in CATEGORY_WORDS
               and w not in MODIFIER_WORD_GROUP for w in words)


def store_query(query: str, brands: list[str] | None = None, must_have: list[str] | None = None,
                country: str | None = None, *, followup: bool = False) -> str:
    """The exact text sent to the stores: the cleaned query, and nothing the user did not say.

    - no filler / country words (clean_search_text);
    - a category search ("wireless headphones" + brand Sony from a refinement) keeps its refinements: brands and
      must-haves are appended as before;
    - a search for a NAMED MODEL ("gtx 1060 ti") gets neither: an inferred "Nvidia" would only exclude the EVGA /
      MSI listings, and the model number already names the product."""
    q = clean_search_text(query, country).strip() or query.strip()
    typed = effective_brands(query, brands)
    if is_long_query(q):
        q = shorten_query(q, typed)
    low = " " + normalize(q) + " "
    refine = followup or query_mode(q, typed) != "specific"
    pool = list(brands or []) if refine else typed
    bs = [b for b in pool[:2] if (" " + normalize(b) + " ") not in low]
    extras: list[str] = []
    if refine:
        extras = [m for m in (must_have or [])[:3]
                  if (" " + normalize(m) + " ") not in low and not m.lower().startswith("without ")
                  and not _is_opinion(m)]
    return " ".join([*bs, q, *extras]).strip()


_VARIANT_SUFFIX_RX = r"(?:ti|super|xt|xtx|gt|gte|se|le|oc|fe)"
_GENERIC_CATEGORY_NOUNS = {"gpu", "gpus", "card", "cards", "graphics", "device", "devices", "product", "products",
                           "item", "items"}


def query_variants(text: str) -> list[str]:
    """Alternative store searches for a query that found too little: the model token spelled glued / apart
    ("1060 ti" <-> "1060ti"), and the query without a trailing category noun ("gtx 1060 ti gpu" -> "gtx 1060 ti").
    The original is never returned; at most 2."""
    base = normalize(text)
    out: list[str] = []
    glued = re.sub(rf"\b(\d{{2,5}}) ({_VARIANT_SUFFIX_RX})\b", r"\1\2", base)
    unglued = re.sub(rf"\b(\d{{2,5}})({_VARIANT_SUFFIX_RX})\b", r"\1 \2", base)
    toks = base.split()
    if len(toks) >= 3 and (toks[-1] in _GENERIC_CATEGORY_NOUNS or toks[-1] in CATEGORY_WORDS):
        out.append(" ".join(toks[:-1]))
    for v in (glued, unglued):
        if v != base:
            out.append(v)
    core = [t for t in toks if not _RES_TOKEN.match(t)]  # "keychron c2 pro 8k keyboard" -> "keychron c2 pro"
    while len(core) >= 3 and (core[-1] in _GENERIC_CATEGORY_NOUNS or core[-1] in CATEGORY_WORDS):
        core.pop()
    if len(core) >= 2 and " ".join(core) != base:
        out.append(" ".join(core))
    seen: list[str] = []
    for v in out:
        if v and v != base and v not in seen:
            seen.append(v)
    return seen[:2]


_UPPER_LABEL = {"gtx", "rtx", "gpu", "cpu", "ssd", "hdd", "usb", "tv", "led", "oled", "rgb", "gt", "xt", "pc", "ram",
                "hdmi", "amd", "wifi", "ps5", "ps4"}


def query_label(query: str, country: str | None = None) -> str:
    """The model name as the user would write it in a sentence: "gtx 1060 ti" -> "GTX 1060 Ti"."""
    toks = clean_search_text(query, country).split()
    while len(toks) > 2 and toks[-1] in _GENERIC_CATEGORY_NOUNS:
        toks.pop()  # "gtx 1060 ti gpu" -> "GTX 1060 Ti"
    words = []
    for t in toks:
        words.append(t.upper() if (t in _UPPER_LABEL or any(c.isdigit() for c in t)) else t.capitalize())
    return " ".join(words)


_GROUP_LABEL = {"gpu": "graphics card", "computer": "computer", "headphones": "headphones", "tv": "tv"}
_HINT_LABEL = {"gtx": "graphics card", "rtx": "graphics card", "geforce": "graphics card",
               "radeon": "graphics card", "iphone": "smartphone", "galaxy": "smartphone", "airpods": "earbuds"}


def suggest_queries(query: str, country: str | None = None) -> list[str]:
    """Up to 2 concrete searches to try after nothing matched: the same product without its variant suffix /
    last word, and its broader category ("graphics card").

    A NAMED product (brand + model) never gets a neighbouring model as a suggestion ("gtx 1060" for "gtx 1060 ti",
    "keychron c2" for "keychron c2 pro"): only the broader brand / category search."""
    if query_mode(query, None) == "specific":
        broader = broader_query(query)
        return [broader] if broader else []
    toks = clean_search_text(query, country).split()
    out: list[str] = []
    no_suffix = [t for t in toks if not re.fullmatch(_VARIANT_SUFFIX_RX, t)]
    if no_suffix and no_suffix != toks:
        out.append(" ".join(no_suffix))
    elif len(toks) >= 3:
        out.append(" ".join(toks[:-1]))
    for t in toks:
        group = WORD_GROUP.get(t)
        label = _HINT_LABEL.get(t) or (_GROUP_LABEL.get(group, group) if group else None)
        if label and not any(c.isdigit() for c in t):
            if label not in out and label != " ".join(toks):
                out.append(label)
            break
    return out[:2]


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


# "mid-range", "high end", "entry level": a price level, not words a product title has to contain.
_PRICE_TIER = re.compile(
    r"\b(?:(?:mid|high|low|entry)[\s-]?(?:range|end)|entry[\s-]level|budget[\s-]friendly|"
    r"(?:haut|milieu|entree|entrée|bas)[\s-]de[\s-]gamme)\b", re.IGNORECASE)


def strip_price_tier(query: str) -> str:
    """The query without its price-level phrase (kept as it is when nothing else would be left)."""
    return " ".join(_PRICE_TIER.sub(" ", query).split()) or query


def content_tokens(query: str) -> list[str]:
    """Query words that say something about the product (no stop words, colors, sizes, countries)."""
    out = []
    for t in tokens(clean_search_text(strip_price_tier(query))):
        if t in STOP_WORDS or t in COLOR_WORDS or t in COUNTRY_WORDS or t in SIZE_WORDS or len(t) < 2:
            continue
        out.append(t)
    return out


def query_mode(query: str, brands: list[str] | None = None) -> str:
    """'specific' (one named product: brand + model, or a long product name with a model token) | 'broad'.

    Signals (all computed from the cleaned query):
      - a model token (alphanumeric 'xm5' / 'a2342' / 'rtx4070', a capacity '256gb' / '50ml', or a bare 2-5
        digit number that is not a year), AND
      - either a known brand from the intent, or a product-line word + model ("gtx 1060"), or at least 2
        content words (a full product name).
    Everything else - categories, "best X", "X for Y", opinion questions - stays 'broad'.
    """
    content = content_tokens(query)
    models = [t for t in content if is_model_token(t) and not is_spec_token(t)]
    if not models:
        return "broad"
    words = [t for t in content if not is_model_token(t) and t not in GENERIC_WORDS and not is_soft_word(t)]
    if brands:
        return "specific"
    if len(words) == 1 and words[0] not in CATEGORY_WORDS and words[0] not in COLOR_WORDS:
        return "specific"  # "gtx 1060", "iphone 15": a product line + its model number
    return "specific" if len(words) >= 2 else "broad"


# --------------------------------------------------------------------------- accessory / wrong category
ACCESSORY_NOUNS: set[str] = {
    "case", "cases", "cover", "covers", "holder", "bracket", "mount", "mounts", "stand", "strap", "straps",
    "skin", "skins", "sleeve", "pouch", "protector", "protectors", "film", "glass", "adapter", "adaptor",
    "replacement", "spare", "spares", "cable", "charger", "clip", "grip", "shell", "bumper", "lanyard",
    "etui", "housse", "coque", "coques", "support", "protection", "rechange", "remplacement", "sangle",
    "hulle", "huelle", "schutzhulle", "schutzfolie", "halterung", "halter", "ersatz", "zubehor", "zubehoer",
    "funda", "carcasa", "soporte", "repuesto", "correa", "protectora", "غطاء", "حافظة", "حامل",
    "sticker", "stickers", "decal", "decals", "heatsink", "shroud", "backplate", "riser", "extender", "latch",
    "autocollant", "autocollants", "aufkleber", "pegatina", "pegatinas", "ventilateur", "lufter", "ventilador",
    "keycap", "keycaps", "wristrest", "puller", "stabilizer", "stabilizers", "dustcover", "touches", "tastenkappen",
}
# Parts / add-ons that are sold on their own and say what they are FOR without saying "for": "Keychron C2 Pro Keycap
# Set". Such a title is an accessory unless it also names the full product ("... Keyboard with PBT keycaps").
PART_NOUNS: set[str] = {"keycap", "keycaps", "keycapset", "puller", "stabilizer", "stabilizers", "wristrest",
                        "palmrest", "switchtester", "dustcover", "lubricant", "tastenkappen", "touches"}
PART_PHRASES: tuple[str, ...] = ("wrist rest", "palm rest", "switch puller", "keycap puller", "key cap", "key caps",
                                 "switch tester", "dust cover", "desk mat", "cable tie")
FULL_PRODUCT_NOUNS: set[str] = {"keyboard", "keyboards", "clavier", "tastatur", "teclado", "mouse", "souris", "maus",
                                "headset", "headphones", "laptop", "phone", "smartphone", "monitor", "tv", "speaker",
                                "console", "controller", "gamepad", "camera", "drone", "router", "printer", "watch",
                                "tablet", "pc", "computer"}
_FOR_WORDS = {"for", "fits", "fit", "compatible", "kompatibel", "pour", "fur", "fuer", "para", "per",
              "passend", "adapte", "convient"}
_ACCESSORY_PHRASES = (
    "compatible with", "compatible avec", "kompatibel mit", "compatible con", "screen protector",
    "protecteur d ecran", "schutzfolie", "kit for", "kit pour", "accessories", "accessoires", "zubehor",
    "zubehoer", "accesorios", "accessory", "spare part", "spare parts", "piece de rechange", "ersatzteil",
)
_ACCESSORY_LEAD = {"replacement", "spare", "ersatz", "repuesto", "rechange", "remplacement"}


# things that are mostly sold as a kit or a box: "Fishing Lures Kit for Bass", "Tackle Box with Tackle Included"
_SOLD_AS_KITS = {"fishing", "lure", "lures", "bait", "baits", "tackle", "hook", "hooks", "sewing", "knitting", "craft",
                 "crafts", "painting", "makeup"}
_KITS = {"kit", "kits", "box", "boxes", "set", "pack", "bag"}


_COMPUTER_WORDS = {"pc", "computer", "ordinateur"}
_CASE_NOUNS = {"case", "cases", "chassis", "boitier"}
_CASE_PHRASES = (" pc case", " computer case", " gaming case", " case pc ", " boitier pc ", " boitier gaming ")
_TOWER_WORDS = {"tower", "atx", "matx", "itx"}
_CPU_NAMED = re.compile(r"\b(?:ryzen|intel|i[3579]|celeron|pentium|xeon|athlon|threadripper)")


def _is_empty_pc_case(norm: str, toks: list[str]) -> bool:
    """An empty computer case ("Mid Tower Gaming PC Case"): a title that names a processor is a full PC."""
    words = set(toks)
    if not words & _CASE_NOUNS or _CPU_NAMED.search(norm):
        return False
    return bool(words & _TOWER_WORDS) or any(p in f" {norm} " for p in _CASE_PHRASES)


def is_accessory(title: str, query_words: set[str] | None = None) -> bool:
    """True when the title says the item is FOR a product instead of being it ("Hard Case for ProSensor 710").

    Opt-out: when the query itself asks for that kind of item ("case for iphone 15"), nothing is dropped.
    """
    qw = query_words or set()
    if qw & (ACCESSORY_NOUNS | {"accessory", "accessories", "accessoire", "accessoires", "zubehor"}):
        return False
    norm = normalize(title)
    toks = norm.split()
    if qw & _COMPUTER_WORDS and _is_empty_pc_case(norm, toks):
        return True
    kits = _KITS if qw & _SOLD_AS_KITS else set()
    if any(p in norm for p in _ACCESSORY_PHRASES if p.split()[0] not in kits):
        return True
    if toks and toks[0] in _ACCESSORY_LEAD:
        return True
    for i, tok in enumerate(toks):
        if tok in ACCESSORY_NOUNS and tok not in kits and any(t in _FOR_WORDS for t in toks[i + 1: i + 5]):
            return True
    if not (qw & PART_NOUNS):
        tset = set(toks)
        part = (tset & PART_NOUNS) or any(p in f" {norm} " for p in PART_PHRASES)
        if part and not (tset & FULL_PRODUCT_NOUNS) and not (qw & PART_NOUNS):
            return True
    return False


# --------------------------------------------------------------------------- store search pages
# A store's own search-results page is never a product ("Résultats de recherche pour 'keychron' | Electroplanet").
_SEARCH_TITLE = re.compile(
    r"(?:resultats?\s+(?:de\s+(?:la\s+)?)?(?:recherche|pour)|search\s+results?|results?\s+for|suchergebnisse?|"
    r"resultados?\s+(?:de\s+(?:la\s+)?)?(?:busqueda|para)|risultati(?:\s+(?:di|per))?(?:\s+ricerca)?|"
    r"zoekresultaten|wyniki\s+wyszukiwania|recherche\s+(?:pour|de|:)|^\s*(?:search|recherche|suche|busqueda|"
    r"buscar|ricerca|zoeken)\s*[:\-–|]|\bsearch\s+for\s*[:'\"]|نتائج\s+البحث|نتايج\s+البحث|"
    r"\bsearch\s+page\b|\bpage\s+de\s+recherche\b)", re.IGNORECASE)
_SEARCH_URL = re.compile(
    r"(?:catalogsearch/(?:result|advanced)|/search[/?]|/search$|/recherche[/?]|/suche[/?]|/busqueda[/?]|/s\?(?:k|q)=|"
    r"/sch/i\.html|[?&](?:q|query|search|search_query|searchtext|searchterm|s)=|"
    r"/shop/search|/products/search|/catalog/search|/ricerca[/?]|/zoeken[/?])", re.IGNORECASE)


_PRODUCT_URL = re.compile(r"/(?:dp|gp/product|itm|ip|p)/[^/?#]+", re.IGNORECASE)


def is_search_url(url: str | None) -> bool:
    if not url or _PRODUCT_URL.search(str(url)):  # amazon /dp/..., ebay /itm/... carry search params but are products
        return False
    return bool(_SEARCH_URL.search(str(url)))


def search_page_kind(title: str | None, urls: list[str] | None = None) -> str | None:
    """"store search page" when the title says so, or when EVERY url is the store's own search / listing page."""
    t = strip_accents(str(title or "")).lower()
    if _SEARCH_TITLE.search(t):
        return "title"
    clean = [u for u in (urls or []) if u]
    if clean and all(is_search_url(u) for u in clean):
        return "url"
    return None


# --------------------------------------------------------------------------- junk listings
# Listings that are stickers / driver discs / extenders / "untested" lots... for a product instead of the product.
# They carry the model number in their title (often many of them) so the term matching alone keeps them.
JUNK_TOKENS_STRONG: set[str] = {
    "sticker", "stickers", "decal", "decals", "autocollant", "autocollants", "aufkleber", "pegatina", "pegatinas",
    "adesivo", "adesivi",
}
JUNK_PHRASES_STRONG: tuple[str, ...] = (
    "driver disc", "driver disk", "drivers disc", "drivers disk", "driver cd", "drivers cd", "driver dvd",
    "installation disc", "installation disk", "installation cd", "driver installation", "software disc",
    "software cd", "treiber cd", "treiber dvd", "pilote cd", "cd pilote", "disque pilote", "pilotes cd",
    "fan only", "heatsink only", "heat sink only", "cooler only", "box only", "empty box", "packaging only",
    "boite vide", "leere box", "leerer karton", "thermal pad", "thermal pads", "thermal paste", "thermal grease",
    "thermal compound", "pate thermique", "warmeleitpaste", "cooling fan replacement", "fan replacement",
    "replacement fan", "backplate only", "shroud only", "cover only", "bracket only", "extender latch",
    "latch bracket", "video card extender", "graphics card extender", "gpu extender", "support bracket",
)
# tokens that make a listing an add-on for a NAMED model (a cable / bracket is fine when the query asks for one)
JUNK_TOKENS_SPECIFIC: set[str] = {
    "cable", "cables", "kabel", "adapter", "adapters", "adaptor", "bracket", "brackets", "latch", "extender",
    "riser", "backplate", "shroud", "label", "labels", "badge", "badges", "wrap", "skin", "skins", "halterung",
    "halter",
    # cases / covers / straps: "iPhone 15 Pro Case" is not the iPhone ("... with case" is fine, see junk_kind)
    "case", "cases", "cover", "covers", "etui", "housse", "coque", "coques", "huelle", "hulle", "funda", "carcasa",
    "sleeve", "pouch", "protector", "protectors", "strap", "straps", "lanyard", "bumper", "tempered",
}
_WITH_WORDS = {"with", "avec", "mit", "incl", "including", "inclus", "inkl", "plus", "con", "and", "und", "et",
               "y", "includes", "included", "w"}
DEFECT_PHRASES: tuple[str, ...] = (
    "untested", "not tested", "for parts", "parts only", "parts or repair", "spares or repair", "spares repair",
    "for repair", "needs repair", "not working", "non working", "does not work", "doesn t work", "doesnt work",
    "as is", "sold as is", "defective", "faulty", "broken", "pour pieces", "hors service", "en panne", "defekt",
    "bastler", "ersatzteilspender", "para piezas", "no funciona", "no probado", "nicht getestet", "non teste",
)
DEFECT_OPTOUT = {"untested", "parts", "repair", "broken", "defective", "faulty", "defekt", "spares", "bastler",
                 "piezas", "pieces"}
LOT_PHRASES: tuple[str, ...] = ("lot of", "lots of", "job lot", "wholesale lot", "lot de", "lote de", "konvolut",
                                "posten")
LOT_OPTOUT = {"lot", "lots", "set", "sets", "bundle", "bundles", "bulk", "pack", "packs", "kit", "kits",
              "pieces", "pcs", "wholesale", "lote", "konvolut"}
_SET_OF = re.compile(r"\b(?:set|pack|kit|lot) of \d+\b|\b\d+ ?(?:pcs|pieces|pack) (?:set|lot|bundle)\b")
_MODEL_NUM = re.compile(r"^(\d{3,4})(?:ti|super|xt|xtx|gt|gs|se|le)?$")
_NUM_UNITS = {"gb", "tb", "mb", "mhz", "ghz", "hz", "w", "v", "mm", "cm", "p", "k", "x", "ml", "mah", "rpm", "pcs",
              "pc", "inch", "in", "watt", "kg", "g", "pin", "bit"}


def stuffed_models(title: str) -> int:
    """How many DISTINCT 3-4 digit model numbers a title lists ("GTX 1650 1060 1080 1080 ti 1070 1660 super" = 5):
    seller keyword stuffing, never a single product. Numbers followed / preceded by a unit or 'x' do not count."""
    toks = tokens(title)
    found: set[str] = set()
    for i, t in enumerate(toks):
        m = _MODEL_NUM.match(t)
        if not m:
            continue
        nxt = toks[i + 1] if i + 1 < len(toks) else ""
        prv = toks[i - 1] if i else ""
        if nxt in _NUM_UNITS or prv in ("x", "qty", "pack", "lot", "set", "of", "size", "no", "nr", "n", "model"):
            continue
        found.add(m.group(1))
    return len(found)


def _singular(w: str) -> str:
    return w[:-1] if len(w) > 3 and w.endswith("s") else w


def _asked(qwords: set[str], *words: str) -> bool:
    qs = {_singular(w) for w in qwords}
    return any(_singular(w) in qs for w in words)


def junk_kind(title: str, qwords: set[str] | None = None, mode: str = "broad") -> str | None:
    """Why this title is a junk listing (sticker, driver disc, extender, untested / lot, keyword stuffing), else
    None. Every rule is skipped when the query itself asks for that kind of item."""
    qw = qwords or set()
    norm = normalize(title)
    toks = norm.split()
    padded = f" {norm} "
    if any(t in JUNK_TOKENS_STRONG for t in toks) and not _asked(qw, *JUNK_TOKENS_STRONG):
        return "junk:sticker"
    for p in JUNK_PHRASES_STRONG:
        if f" {p} " in padded and not _asked(qw, *p.split()[:1], *p.split()[-1:]):
            return f"junk:{p}"
    if not (qw & DEFECT_OPTOUT):
        for p in DEFECT_PHRASES:
            if f" {p} " in padded:
                return "junk:defective / untested"
    if not (qw & LOT_OPTOUT):
        if any(f" {p} " in padded for p in LOT_PHRASES):
            return "junk:lot"
    if mode == "specific":
        for i, t in enumerate(toks):
            if t in JUNK_TOKENS_SPECIFIC and not _asked(qw, t) and not (set(toks[max(0, i - 2):i]) & _WITH_WORDS):
                return f"junk:{t}"
        if not (qw & LOT_OPTOUT) and (_SET_OF.search(norm) or "bundle" in toks):
            return "junk:set / bundle"
        if stuffed_models(title) >= 3 and stuffed_models(" ".join(qw)) < 3:
            return "junk:keyword-stuffed"
    return None


# --------------------------------------------------------------------------- digital / media (physical products only)
MEDIA_URL = re.compile(
    r"(/gp/video/|/video/detail|/prime-?video|primevideo\.|/amazon-video|/gp/prime/video|ref=atv_|/kindle-dbs/|"
    r"/gp/kindle|/ebooks?/|/e-books?/|/audible|audible\.[a-z.]+/|/gp/audible|/audiobooks?/|netflix\.com|spotify\.com|"
    r"music\.apple\.com|/stream(?:ing)?/|play\.google\.com/store/(?:movies|books|music)|/movies?/|/tv-shows?/|"
    r"/movies-tv)", re.IGNORECASE)
MEDIA_OPTOUT = {"movie", "movies", "film", "films", "video", "videos", "series", "season", "episode", "episodes",
                "dvd", "dvds", "bluray", "blu", "ray", "soundtrack", "album", "music", "cd", "vinyl", "ebook",
                "ebooks", "kindle", "audiobook", "audiobooks", "audible", "book", "books", "livre", "livres",
                "buch", "bucher", "libro", "libros", "streaming", "netflix", "prime", "spotify", "podcast"}
_MEDIA_HARD: tuple[str, ...] = (
    "prime video", "amazon video", "kindle edition", "kindle ebook", "kindle book", "ebook", "e book", "audiobook",
    "audio book", "audible", "soundtrack", "original motion picture", "original score", "full movie", "tv series",
    "tv show", "complete series", "complete season", "rent or buy", "buy episodes", "rent episodes", "episodes",
    "episode", "digital copy", "digital hd", "movies anywhere", "vudu", "itunes", "audio cd", "mp3 download",
    "music download", "amazon music", "spotify",
)
_MEDIA_SOFT: tuple[str, ...] = ("streaming", "watch now", "watch free", "blu ray", "bluray", "dvd", "4k uhd",
                                "uhd blu", "movie", "movies")
_MEDIA_HARDWARE = {
    "player", "projector", "projecteur", "beamer", "camera", "camcorder", "recorder", "drive", "drives", "burner",
    "reader", "lecteur", "speaker", "speakers", "headphones", "headset", "tv", "television", "monitor", "screen",
    "stand", "holder", "tripod", "light", "lamp", "blank", "blanks", "vierge", "rohling", "cable", "adapter",
    "case", "kit", "device", "stick", "box", "microphone", "mic", "webcam", "console", "controller", "tablet",
    "laptop", "phone", "rw", "rom", "writer", "machine", "maker", "popcorn", "lens", "film", "protector",
}
_SEASON = re.compile(r"\b(?:season|saison|staffel|temporada)s? \d+\b|\bs\d{1,2} ?e\d{1,2}\b")


def is_media_url(url: str | None, qwords: set[str] | None = None) -> bool:
    """True for a movie / series / e-book / audio page (Amazon `/gp/video/detail/...`, Prime Video, Kindle...)."""
    if not url or (qwords and (qwords & MEDIA_OPTOUT)):
        return False
    return bool(MEDIA_URL.search(str(url)))


def media_kind(title: str | None, urls: list[str] | None = None, qwords: set[str] | None = None) -> str | None:
    """'media' when the listing is a film / series / music / e-book / digital code, judged from its title AND
    its URL(s). Not a physical product, so this app never shows it (unless the query asks for it)."""
    qw = qwords or set()
    if qw & MEDIA_OPTOUT:
        return None
    for u in urls or []:
        if is_media_url(u):
            return "media:url"
    norm = normalize(title)
    padded = f" {norm} "
    toks = set(norm.split())
    if any(f" {p} " in padded for p in _MEDIA_HARD) or _SEASON.search(norm):
        return "media:title"
    if not (toks & _MEDIA_HARDWARE) and any(f" {p} " in padded for p in _MEDIA_SOFT):
        return "media:title"
    return None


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
    ("digital_code",
     {"giftcard", "voucher", "robux", "vbucks", "topup", "recharge"},
     ("gift card", "top up", "v bucks", "psn card", "xbox live", "game pass", "steam wallet", "itunes card",
      "google play card", "nintendo eshop", "eshop card", "email delivery", "digital key", "carte cadeau",
      "geschenkkarte", "tarjeta regalo"),
     {"gift", "giftcard", "voucher", "robux", "vbucks", "topup", "recharge", "wallet", "psn", "xbox", "eshop",
      "steam", "subscription", "code", "key", "cadeau", "geschenkkarte", "regalo"}),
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
            if m and int(m.group(1)) <= 1975 and not re.search(
                    rf"\b{m.group(1)} ?x ?\d|\d ?x ?{m.group(1)}\b|\b{m.group(1)} ?p\b", norm):  # 1920 x 1080
                return name
    if not (qw & {"level", "lvl", "mod", "account", "boost", "game", "gaming", "jeu", "spiel", "juego"}):
        if re.search(r"\b(lvl|level)\s*\d{2,3}\b", norm):
            return "digital_item"
    return None


# --------------------------------------------------------------------------- scoring
# A query term's weight: how much its absence from a title should hurt.
W_MODEL, W_RARE, W_CATEGORY, W_PLAIN, W_GENERIC = 2.5, 1.5, 1.2, 1.0, 0.4
W_BRAND_SOFT = 0.6

MIN_SCORE_BROAD = 0.55
MIN_SCORE_SPECIFIC = 0.70


def term_weight(term: str, brands: set[str]) -> float:
    if is_spec_token(term):
        return W_GENERIC
    if is_model_token(term):
        return W_MODEL
    if term in brands:
        return W_RARE
    if term in GENERIC_WORDS or is_soft_word(term):
        return W_GENERIC
    if term in CATEGORY_WORDS:
        return W_CATEGORY
    if len(term) >= 6:  # a long word nobody uses as filler ("prosensor", "argan" is short but unknown)
        return W_RARE
    return W_PLAIN


LONG_QUERY_TOKENS = 7  # a pasted product title: judged and searched on its distinctive core only
STORE_QUERY_MAX = 4  # keywords a shortened store query keeps (brand + product noun + model + one qualifier)


@dataclass
class Distilled:
    """The distinctive core of a long pasted-title query."""

    brands: list[str]
    heads: list[str]
    models: list[str]
    extras: list[str]
    order: list[str]


def _spec_free_tokens(query: str) -> list[str]:
    """Content tokens of the query without spec values ("1200w", "256 gb"): those are soft, judged apart."""
    text = strip_specs(normalize(clean_search_text(query)))
    out = []
    for t in tokens(text):
        if t in STOP_WORDS or t in COLOR_WORDS or t in COUNTRY_WORDS or t in SIZE_WORDS or len(t) < 2:
            continue
        out.append(t)
    return out


def is_long_query(query: str) -> bool:
    return len(content_tokens(query)) >= LONG_QUERY_TOKENS


def shorten_query(query: str, brands: list[str] | None = None) -> str:
    """A pasted product title -> the 3-5 keywords a store search works best with: brand + product noun + model id
    (+ its variant words: "c2 pro 8k") (+ one more qualifying noun), in the user's order; filler adjectives, audience
    words and spec values go. The brand and every model token are NEVER dropped.
    "beautural steamer for clothes handheld garment fabric wrinkle remover 1200w" -> "beautural steamer clothes";
    "keychron c2 pro 8k wired mechanical keyboard" -> "keychron c2 pro 8k keyboard"."""
    d = distill_query(query, brands)
    picked = list(d.order)
    seq = [t for t in dict.fromkeys(_spec_free_tokens(query))]
    keep_tail: list[str] = []
    for i, t in enumerate(seq):  # "c2" + "pro" + "8k": the words that make the model what it is
        if t in d.models:
            j = i + 1
            while j < len(seq) and (seq[j] in _TAIL_WORDS or _RES_TOKEN.match(seq[j])):
                keep_tail.append(seq[j])
                j += 1
    picked += keep_tail
    for t in d.extras:
        if len(picked) >= STORE_QUERY_MAX - 1:
            break
        picked.append(t)
    if not picked:
        return query
    pos = {t: i for i, t in enumerate(_spec_free_tokens(query))}
    return " ".join(sorted(dict.fromkeys(picked), key=lambda t: pos.get(t, 99)))[:200]


def distill_query(query: str, brands: list[str] | None = None) -> Distilled:
    """Reduce a pasted product title to brand + head noun(s) + model ids (+ the remaining distinctive nouns):
    "beautural steamer for clothes handheld garment fabric wrinkle remover 1200w"
    -> brands [beautural], heads [steamer], models [], extras [clothes, garment, fabric, wrinkle, remover].
    A conversational word ("research", "about", "please") is never the brand (the real-world failure: "research
    about keychron c2 pro ..." was shortened to "research c2 keyboard")."""
    toks = [t for t in dict.fromkeys(_spec_free_tokens(query)) if t not in WRAPPER_WORDS or t in CATEGORY_WORDS]
    bwords = {w for b in (brands or []) for w in normalize(b).split()}
    models = [t for t in toks if is_model_token(t)]
    rest = [t for t in toks if t not in models and not is_soft_word(t) and t not in GENERIC_WORDS
            and t not in MODIFIER_WORD_GROUP]
    brand_toks = [t for t in rest if t in bwords]
    heads = [t for t in rest if t in CATEGORY_WORDS and t not in brand_toks][:2]
    if not brand_toks:
        brand_toks = [t for t in rest if t in set(w for alt in query_brand(query, brands) for w in alt)][:2]
    if not brand_toks and rest:
        cand = rest[0]  # a pasted title starts with its brand
        if cand not in CATEGORY_WORDS and len(cand) >= 3 and cand.isalpha() and cand not in WRAPPER_WORDS:
            brand_toks = [cand]
    if not heads:
        tail = [t for t in rest if t not in brand_toks]
        heads = tail[-1:] if tail else []
    extras = [t for t in rest if t not in brand_toks and t not in heads]
    order = [t for t in toks if t in brand_toks or t in heads or t in models]
    return Distilled(brand_toks, heads, models, extras, order)


# --------------------------------------------------------------------------- brand / model identity
# Words that follow a model id and make it ANOTHER product: C2 vs C2 Pro, 15 vs 15 Pro vs 15 Pro Max, 1060 vs 1060 Ti,
# S24 vs S24+ (plus) vs S24 Ultra. "oc" (factory overclock) and colours are not variants of the model.
_TAIL_WORDS = {"ti", "super", "xt", "xtx", "gt", "gte", "gs", "se", "le", "lite", "fe", "pro", "max", "plus", "ultra",
               "mini", "air", "neo", "slim", "edge", "fold", "flip"}
_GLUED_TAIL = re.compile(r"^([a-z]*\d+[a-z]*?)(ti|super|xtx|xt|gte|gt|se|lite|fe|pro|max|plus|ultra|mini)$")


def expand_variant_tokens(toks: list[str]) -> list[str]:
    """"1060ti" -> "1060", "ti"; "s24+" -> "s24", "plus"; "15pro" -> "15", "pro"."""
    out: list[str] = []
    for t in toks:
        if len(t) > 2 and t.endswith("+") and any(c.isdigit() for c in t[:-1]):
            out += [t.rstrip("+"), "plus"]
            continue
        m = _GLUED_TAIL.match(t)
        if m and is_model_token(m.group(1)) and not _CAPACITY.match(t):
            out += [m.group(1), m.group(2)]
        else:
            out.append(t)
    return out


def variant_tails(toks: list[str], model: str) -> list[frozenset[str]]:
    """The variant words right after each exact occurrence of `model` in the (expanded) tokens."""
    out: list[frozenset[str]] = []
    for i, t in enumerate(toks):
        if t == model:
            j, run = i + 1, []
            while j < len(toks) and toks[j] in _TAIL_WORDS:
                run.append(toks[j])
                j += 1
            out.append(frozenset(run))
    return out


def _brand_lookup() -> dict[str, str]:
    from app.core import intent as intent_mod  # lazy: intent imports this module

    return intent_mod._BRAND_LOOKUP


def _model_ahead(toks: list[str], i: int, window: int = 4) -> bool:
    return any(is_model_token(t) and not is_spec_token(t) for t in toks[i + 1: i + 1 + window])


def query_brand(query: str, brands: list[str] | None = None) -> list[list[str]]:
    """The brand(s) a named-product query is about, as word lists: the brands the user typed, else the "Brand Model"
    pattern ("keychron c2 pro", "flywoo naked gopro v2", "royal kludge rk61") even for a brand no list knows.
    Product lines (gtx, iphone) are not brands here: they are ordinary query terms."""
    typed = [normalize(b).split() for b in typed_brands(query, brands)]
    if typed:
        return typed
    from app.core import intent as intent_mod

    toks = tokens(clean_search_text(query))
    skip = STOP_WORDS | COLOR_WORDS | GENERIC_WORDS | SOFT_WORDS | WRAPPER_WORDS | set(MODIFIER_WORD_GROUP)
    i = 0
    while i < len(toks) and toks[i] in skip:
        i += 1
    if i >= len(toks):
        return []
    lookup = _brand_lookup()
    for n in (3, 2):  # multi-word brands ("royal kludge", "cooler master")
        key = " ".join(toks[i:i + n])
        if len(toks[i:i + n]) == n and key in lookup and _model_ahead(toks, i + n - 1):
            return [toks[i:i + n]]
    cand = toks[i]
    if (not cand.isalpha() or len(cand) < 3 or cand in CATEGORY_WORDS or cand in intent_mod._CAT_LOOKUP
            or cand in intent_mod._LINES or cand in intent_mod._NON_PRODUCT or is_model_token(cand)):
        return []
    return [[cand]] if _model_ahead(toks, i) else []


def brand_in_title(brand_alts: list[list[str]], title_toks: list[str], product_brand: str | None = None) -> bool:
    """Is (any of) the brand(s) in the title - glued / prefixed spellings included - or the product's brand field?"""
    if not brand_alts:
        return True
    pb = normalize(product_brand)
    for words in brand_alts:
        if all(any(tok == w or (len(w) >= 3 and tok.startswith(w)) or (len(w) >= 5 and w in tok)
                   for tok in title_toks) or (pb and w in pb.split()) for w in words):
            return True
    return False


def identity_label(query: str, brands: list[str] | None = None) -> str:
    """The product's name as a sentence would say it: "keychron c2 pro 8k wired mechanical keyboard" -> "Keychron C2
    Pro"; "gtx 1060 ti gpu" -> "GTX 1060 Ti" (brand .. model + variant words; no category noun, no spec values)."""
    from app.core import intent as intent_mod

    toks = expand_variant_tokens(tokens(clean_search_text(query)))
    end = None
    for i, t in enumerate(toks):
        if is_model_token(t) and not is_spec_token(t) and not _CAPACITY.match(t):
            end = i
            while end + 1 < len(toks) and toks[end + 1] in _TAIL_WORDS:
                end += 1
            break
    if end is None:
        return query_label(query)
    alts = query_brand(query, brands)
    start = 0
    if alts:
        first = alts[0][0]
        start = next((i for i, t in enumerate(toks) if t == first), 0)
    words = toks[start: end + 1]
    return intent_mod.pretty(" ".join(words)) if words else query_label(query)


def broader_query(query: str, brands: list[str] | None = None) -> str | None:
    """A wider search that is still on topic: "keychron c2 pro" -> "Keychron keyboards" (brand + category noun)."""
    from app.core import intent as intent_mod

    toks = tokens(clean_search_text(query))
    noun = next((t for t in reversed(toks) if t in CATEGORY_WORDS and not any(c.isdigit() for c in t)
                 and t not in {"gpu", "gpus", "graphics", "graphic"}), None)
    alts = query_brand(query, brands)
    brand = intent_mod.pretty(" ".join(alts[0])) if alts else None
    if noun:
        plural = noun if noun.endswith("s") else noun + "s"
        return " ".join(x for x in (brand, plural) if x)
    for t in toks:
        group = WORD_GROUP.get(t)
        label = _HINT_LABEL.get(t) or (_GROUP_LABEL.get(group, group) if group else None)
        if label and not any(c.isdigit() for c in t):
            return label
    return brand


def core_terms(query: str, brands: list[str] | None = None) -> list[tuple[str, float]]:
    """The query's content words with their IDF-style weights, most distinctive first. Spec values ("1200w") are
    not terms (see `spec_gaps`); soft words weigh little; a long pasted title is reduced to its distinctive core
    (a brand the user did not type as such weighs W_BRAND_SOFT: a missing one makes the item CLOSE, not wrong)."""
    query = strip_price_tier(query)
    bset = {normalize(b) for b in (brands or [])}
    bwords = {w for b in bset for w in b.split()}
    if is_long_query(query):
        d = distill_query(query, brands)
        out = [(t, W_MODEL) for t in d.models]
        out += [(t, W_CATEGORY) for t in d.heads]
        out += [(t, W_RARE if t in bwords else W_BRAND_SOFT) for t in d.brands]
        return sorted(dict(out).items(), key=lambda x: -x[1])
    seen: set[str] = set()
    out = []
    for t in _spec_free_tokens(query):
        if t in seen:
            continue
        seen.add(t)
        out.append((t, term_weight(t, bwords)))
    return sorted(out, key=lambda x: -x[1])


def _group_hit(term: str, title_tokens: list[str], title_groups: set[str]) -> bool:
    group = group_of(term)
    if group and group in title_groups:
        return True
    if not group:
        return False
    for word in _ALL_GROUPS[group]:  # compounds: "arganol" contains "argan" / ends with "ol"
        if len(word) >= 4 and any(word in tok for tok in title_tokens):
            return True
        if len(word) <= 3 and group in SYNONYM_GROUPS and any(len(tok) >= 6 and tok.endswith(word)
                                                               for tok in title_tokens):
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


TIER_EXACT, TIER_CLOSE = 1, 2
# variant words that make a model a DIFFERENT product ("1060" vs "1060 ti", "iphone 15" vs "iphone 15 pro")
VARIANT_SUFFIXES = {"ti", "super", "xt", "xtx", "gt", "gte", "gs", "se", "le", "lite", "oc", "fe", "pro", "max",
                    "plus", "ultra", "mini"}


def query_variants_needed(query: str) -> list[tuple[str, str]]:
    """[(number, suffix)] the query names: "gtx 1060 ti" -> [("1060", "ti")], "1060ti" -> the same."""
    toks = tokens(clean_search_text(query))
    out: list[tuple[str, str]] = []
    for i, t in enumerate(toks):
        m = re.fullmatch(r"(\d{2,5})([a-z]+)", t)
        if m and m.group(2) in VARIANT_SUFFIXES:
            out.append((m.group(1), m.group(2)))
        elif t.isdigit() and i + 1 < len(toks) and toks[i + 1] in VARIANT_SUFFIXES:
            out.append((t, toks[i + 1]))
    return out


def has_variant(title_tokens: list[str], number: str, suffix: str) -> bool:
    """The title names this exact variant: "1060 ti" (adjacent) or "1060ti" (glued)."""
    for i, t in enumerate(title_tokens):
        if t == number + suffix:
            return True
        if t == number and i + 1 < len(title_tokens) and title_tokens[i + 1] == suffix:
            return True
    return False


@dataclass
class RelevanceVerdict:
    """Why a candidate was kept or dropped. `score` is 0..1; `ok` compares it with the tier's threshold.

    `tier`: 1 = exact match, 2 = CLOSE match (same base model, different / missing variant suffix; only for
    queries about a named model), 0 = dropped."""

    score: float
    reason: str
    mode: str = "broad"
    accessory: bool = False
    wrong_category: str | None = None
    brand_mismatch: bool = False
    missing: list[str] = field(default_factory=list)
    matched: list[str] = field(default_factory=list)
    tier: int = 0
    junk: str | None = None
    media: str | None = None
    variant: str | None = None  # same product, other colour / capacity / layout ("different capacity (128gb, ...)")
    compat: str | None = None  # accessory-for-a-device queries: "fit" | "spam" | "misfit" (see compat_check)
    wrong_noun: bool = False  # the title names another kind of product (see _missing_noun)

    @property
    def close(self) -> bool:
        return self.tier == TIER_CLOSE

    @property
    def ok(self) -> bool:
        if self.tier == 0:
            return False
        if self.tier == TIER_CLOSE:
            return self.score >= MIN_SCORE_BROAD
        return self.score >= (MIN_SCORE_SPECIFIC if self.mode == "specific" else MIN_SCORE_BROAD)


def judge(title: str, query: str, *, mode: str | None = None, brands: list[str] | None = None,
          must_have: list[str] | None = None, product_brand: str | None = None,
          urls: list[str] | None = None) -> RelevanceVerdict:
    """Score one product title against the query. See the module docstring for the rules. Queries of the form
    "<accessory> for <device model>" additionally go through the compatibility judge (`compat_check`): a listing
    that names another variant of the model (Pixel 9 Pro XL for a Pixel 9 Pro) is dropped, a keyword-stuffed
    universal listing (>= 5 models / >= 3 brands) is only a CLOSE (tier 2) match."""
    target = compat_target(query)
    # "phone case for pixel 9 pro": the device named after "for" says it is a phone; a title "Case for Google Pixel 9
    # Pro" must not be dropped for lacking the word "phone"
    base_query = _COMPAT_GENERIC_RX.sub(" ", query).strip() if target else query
    v = _judge_base(title, base_query or query, mode=mode, brands=brands, must_have=must_have,
                    product_brand=product_brand, urls=urls)
    if not target or v.tier == 0:
        return v
    kind, why = compat_check(title, target)
    if kind == "misfit":
        return replace(v, score=min(v.score, 0.3), reason=why, tier=0, compat="misfit")
    if kind == "spam":
        return replace(v, score=min(v.score, 0.58), reason=why, tier=TIER_CLOSE, compat="spam")
    return replace(v, compat=kind) if kind else v


def judge_local(title: str, query: str, *, mode: str | None = None, **kw) -> RelevanceVerdict:
    """`judge`, plus a second look with the French words of the query when a broad query only failed because its words
    are missing: a local store lists "Poele antiadhesive 28 cm" for a "frying pan". Media / junk / accessories /
    other models are never given that second look."""
    v = judge(title, query, mode=mode, **kw)
    if (v.ok or v.mode == "specific" or v.media or v.junk or v.accessory or v.wrong_category or v.compat
            or v.brand_mismatch):
        return v
    from app.core.local_query import localize  # local import: local_query uses this module

    french = localize(query, "fr")
    if normalize(french) == normalize(query):
        return v
    again = judge(title, french, mode="broad", **kw)
    return again if again.ok else v


def _judge_base(title: str, query: str, *, mode: str | None = None, brands: list[str] | None = None,
                must_have: list[str] | None = None, product_brand: str | None = None,
                urls: list[str] | None = None) -> RelevanceVerdict:
    mode = mode or query_mode(query, brands)
    qwords = set(content_tokens(query)) | {normalize(m) for m in (must_have or [])}
    terms = core_terms(query, brands)
    title_toks = tokens(title)
    title_groups = {g for g in (group_of(t) for t in title_toks) if g}
    if _WIRELESS_PHRASES & set(zip(title_toks, title_toks[1:], strict=False)):
        title_groups.add("wireless")

    if search_page_kind(title, urls):  # the store's own search page, never a product (every mode)
        return RelevanceVerdict(0.0, "junk listing (store search page)", mode, wrong_category="search_page",
                                junk="junk:store search page")
    media = media_kind(title, urls, qwords)
    if media:
        return RelevanceVerdict(0.0, "not a physical product (movie / series / music / e-book / digital)", mode,
                                wrong_category="media", media=media)
    if is_accessory(title, qwords):
        return RelevanceVerdict(0.0, "accessory for the product, not the product", mode, accessory=True)
    bad = wrong_category(title, qwords)
    if bad:
        return RelevanceVerdict(0.0, f"not a shoppable product ({bad})", mode, wrong_category=bad)
    junk = junk_kind(title, qwords, mode)
    if junk:
        return RelevanceVerdict(0.0, f"junk listing ({junk[5:]})", mode, junk=junk)

    if not terms:
        return RelevanceVerdict(1.0, "no distinctive query terms to check", mode, tier=TIER_EXACT)

    if mode == "specific" and any(is_model_token(t) for t, _ in terms):
        # the model number names the product: a category noun ("gpu", "headphones") the title doesn't repeat
        # ("GeForce GTX 1060 6GB" has no "gpu") must not pull a real match down
        terms = sorted(((t, W_GENERIC if (t in CATEGORY_WORDS and not is_model_token(t) and w < W_RARE) else w)
                        for t, w in terms), key=lambda x: -x[1])
    wanted_variants = query_variants_needed(query)
    matched = [t for t, _ in terms if term_in_title(t, title_toks, title_groups)
               or any(t == sfx and has_variant(title_toks, n, sfx) for n, sfx in wanted_variants)]
    missing = [t for t, _ in terms if t not in matched]
    gaps = spec_gaps(query, title)  # "different wattage (1500w, not 1200w)"
    q_groups = {g for g in (group_of(t) for t in tokens(query)) if g}
    for want, other in (("men", "women"), ("women", "men")):
        if want in q_groups and other not in q_groups and other in title_groups and want not in title_groups:
            gaps.append(f"made for {other}")
    soft_brand_missing = [t for t, w in terms if w == W_BRAND_SOFT and t not in matched]
    total = sum(w for _, w in terms)
    score = sum(w for t, w in terms if t in matched) / total if total else 1.0

    # Core-term rule: the most distinctive term(s) must be represented, whatever the rest covers.
    top_weight = terms[0][1]
    if top_weight >= W_CATEGORY:
        core_missing = [t for t, w in terms if w == top_weight and t not in matched]
        if core_missing:
            return RelevanceVerdict(min(score, 0.3), f"missing core term(s): {', '.join(core_missing)}", mode,
                                    missing=missing, matched=matched)

    if mode != "specific":
        noun = _missing_noun(terms, matched, title_toks, title_groups)
        if noun:
            return RelevanceVerdict(min(score, 0.3), f"another kind of product (no '{noun}' in the title)", mode,
                                    missing=missing, matched=matched, wrong_noun=True)

    if mode == "specific":
        return _judge_specific(title, query, terms, title_toks, matched, missing, gaps, soft_brand_missing, score,
                               mode, brands, product_brand)

    if gaps or soft_brand_missing:  # not a named model: a neighbour of what was asked is still shown, as CLOSE
        why = f"close: {gaps[0]}" if gaps else f"close: other brand than {', '.join(soft_brand_missing)}"
        return RelevanceVerdict(round(score, 3), why, mode, missing=missing, matched=matched, tier=TIER_CLOSE)

    reason = "matches every query term" if not missing else f"matches {', '.join(matched) or 'nothing'}"
    return RelevanceVerdict(round(score, 3), reason, mode, missing=missing, matched=matched, tier=TIER_EXACT)


# product lines whose titles often leave the noun out ("Asics Gel-Nimbus 26 running homme")
_NOUN_HINTS: dict[str, set[str]] = {
    "shoes": {"pegasus", "ultraboost", "nimbus", "kayano", "duramo", "clifton", "novablast", "vomero", "speedcross",
              "gel", "footwear", "spikes", "crampons"},
}
_NOT_NOUN_GROUPS = {"gaming", "hair", "skin", "face", "oil", "argan"}  # they describe a product, they do not name it
_SAME_PRODUCT = ({"shoes", "boots", "sandals"}, {"laptop", "computer"}, {"tv", "monitor"}, {"bag", "backpack"})


def _missing_noun(terms: list[tuple[str, float]], matched: list[str], title_toks: list[str],
                  title_groups: set[str]) -> str | None:
    """The product noun of a broad query when the title does not name that kind of product (production bug: "BigLinux
    OS | RUN Android | USB" shown for "running shoes": "run" alone covered 55 % of the query). A title with the typed
    brand / model but no noun is kept unless it names ANOTHER product."""
    nouns = [t for t, _ in terms if t in WORD_GROUP and WORD_GROUP[t] not in _NOT_NOUN_GROUPS]
    if not nouns or any(t in matched for t in nouns):
        return None
    wanted = {WORD_GROUP[t] for t in nouns}
    if any(_NOUN_HINTS.get(g, set()) & set(title_toks) for g in wanted):
        return None
    family = wanted.union(*(s for s in _SAME_PRODUCT if s & wanted))
    others = {g for g in title_groups if g in SYNONYM_GROUPS and g not in _NOT_NOUN_GROUPS and g not in family}
    named = [t for t, w in terms if t in matched and (w >= W_RARE) and not group_of(t)]
    if (named and not others) or title_groups & family:
        return None
    return nouns[-1]


def _judge_specific(title: str, query: str, terms: list[tuple[str, float]], title_toks: list[str],
                    matched: list[str], missing: list[str], gaps: list[str], soft_brand_missing: list[str],
                    score: float, mode: str, brands: list[str] | None,
                    product_brand: str | None) -> RelevanceVerdict:
    """A named product (brand + model, or a model id): THE SAME PRODUCT or nothing. There is no "close" tier here.

    Exact = every model token + the brand (typed, or the "Brand Model" pattern) are in the title, the variant words
    after the model are the same ("C2" is not "C2 Pro", "15 Pro" is not "15 Pro Max" / "15", "1060" is not "1060
    Ti"), and nothing else says another product. A different colour / switch / layout / capacity of the same model
    is a VARIANT: kept, labelled."""
    def drop(why: str, **kw) -> RelevanceVerdict:
        return RelevanceVerdict(min(score, 0.3), why, mode, missing=missing, matched=matched, **kw)

    needed = [t for t, _ in terms if is_model_token(t)]
    gone = [t for t in needed if t not in matched]
    if gone:
        return drop(f"different model (missing {', '.join(gone)})")
    qbrands = {normalize(b) for b in (brands or [])}
    pbrand = normalize(product_brand)
    if qbrands and pbrand and pbrand not in qbrands and not any(b in pbrand or pbrand in b for b in qbrands):
        return drop(f"different brand ({product_brand})", brand_mismatch=True)
    alts = query_brand(query, brands)
    if alts and not brand_in_title(alts, title_toks, product_brand):
        return drop(f"different brand (title has no {' '.join(alts[0])})", brand_mismatch=True)
    q_ex = expand_variant_tokens(tokens(clean_search_text(query)))
    t_ex = expand_variant_tokens(title_toks)
    for model in dict.fromkeys(t for t in q_ex if is_model_token(t) and not is_spec_token(t)
                               and not _CAPACITY.match(t)):
        have = variant_tails(t_ex, model)
        if not have:
            continue  # the model matched loosely ("wh1000xm5" for "xm5"): no variant words to compare
        want = variant_tails(q_ex, model)[0]
        if want not in have:
            title_says = " ".join([model.upper(), *sorted(have[0])])
            return drop(f"different model ({title_says}, not {' '.join([model.upper(), *sorted(want)])})")
    made_for = [g for g in gaps if g.startswith("made for")]
    if made_for:
        return drop(f"different product ({made_for[0]})")
    if soft_brand_missing:
        return drop(f"different brand (not {', '.join(soft_brand_missing)})")
    if score < MIN_SCORE_SPECIFIC:
        return drop(f"not the same product (missing {', '.join(missing)})")
    note = gaps[0] if gaps else None
    reason = "same product" + (f", variant: {note}" if note else "")
    return RelevanceVerdict(round(score, 3), reason, mode, missing=missing, matched=matched, tier=TIER_EXACT,
                            variant=note)


# --------------------------------------------------------------------------- accessory compatibility
# "phone case for pixel 9 pro", "screen protector for iphone 15", "charger for macbook air m2": the accessory must
# FIT the named device. A title lists the models it fits ("Pixel 9 Pro XL", "9/9 Pro", "Pixel 10 9 Pro XL 8A"); the
# target model must be one of them with exactly the same variant words (Pixel 9 Pro != Pixel 9 Pro XL != Pixel 9),
# and a title stuffed with many models / brands is a universal-spam listing.
_COMPAT_FOR = {"for", "pour", "para", "fur", "fuer", "per", "fits", "fit"}
_COMPAT_SKIP = {"my", "new", "the", "a", "an", "your", "mon", "ma", "mi", "mein", "meine", "le", "la", "el", "il",
                "der", "die", "das", "compatible", "with", "avec", "con", "mit", "device", "phone", "smartphone"}
_DEVICE_FAMILY_BRAND = {"pixel": "google", "iphone": "apple", "ipad": "apple", "macbook": "apple",
                        "airpods": "apple", "galaxy": "samsung", "redmi": "xiaomi", "poco": "xiaomi",
                        "xperia": "sony", "thinkpad": "lenovo", "surface": "microsoft", "zenfone": "asus",
                        "rog": "asus", "moto": "motorola", "oneplus": "oneplus"}
_BRAND_FAMILY = {"samsung": "galaxy", "google": "pixel"}  # "Samsung S24" == "Galaxy S24"
_PHONE_BRANDS = {"google", "apple", "samsung", "oneplus", "huawei", "xiaomi", "oppo", "vivo", "motorola", "nokia",
                 "sony", "realme", "honor", "lg", "tecno", "infinix", "nothing", "asus", "lenovo", "microsoft",
                 "zte", "tcl", "hmd", "blackberry", "cat", "fairphone"}
_DEVICE_VARIANTS = {"pro", "xl", "max", "plus", "ultra", "mini", "fold", "flip", "air", "lite", "fe", "se", "neo",
                    "edge", "z", "prime", "go"}
_GLUED_VARIANTS = ("pro", "max", "plus", "ultra", "xl", "fe", "a", "e", "t", "s")
_MODEL_SPLIT = re.compile(r"[\s/&,|()\[\]+\-\u2013\u2014:;*]+")
_NUM_ONLY = re.compile(r"^\d{1,3}$")
_NUM_GLUED = re.compile(rf"^(\d{{1,3}})({'|'.join(_GLUED_VARIANTS)})$")
_NUM_ALNUM = re.compile(r"^[a-z]{1,2}\d{1,3}[a-z]{0,2}$")
SPAM_MODELS = 5
SPAM_BRANDS = 3
_COMPAT_GENERIC_RX = re.compile(r"\b(?:phone|smartphone|cellphone|mobile|cell)\s+(?=[a-z]+\s+(?:for|pour|para)\b)",
                                re.IGNORECASE)
_FAMILY_LABEL = {"iphone": "iPhone", "ipad": "iPad", "macbook": "MacBook", "airpods": "AirPods", "pixel": "Pixel"}
_VARIANT_ORDER = ["z", "air", "pro", "max", "plus", "ultra", "xl", "mini", "fold", "flip", "lite", "fe", "se"]


@dataclass(frozen=True)
class DeviceModel:
    family: str  # identity family: "pixel", "iphone", "galaxy", "macbook", a brand name ...
    number: str  # "9", "15", "s24", "m2"
    variants: frozenset[str]

    def label(self) -> str:
        fam = _FAMILY_LABEL.get(self.family, self.family.title() if len(self.family) > 3 else self.family.upper())
        vs = sorted(self.variants, key=lambda v: (_VARIANT_ORDER.index(v) if v in _VARIANT_ORDER else 99, v))
        return " ".join([fam, self.number.upper() if not self.number.isdigit() else self.number,
                         *(v.title() if len(v) > 2 else v.upper() for v in vs)])


def _model_tokens(text: str | None) -> list[str]:
    return [t for t in _MODEL_SPLIT.split(strip_accents(str(text or "")).lower()) if t]


def _num_token(tok: str) -> tuple[str, str | None] | None:
    """A model-number token -> (number, glued variant or None): "9" "9a" "s24" "m2" "p30"; "5g" / "2024" -> None."""
    if _NUM_ONLY.match(tok):
        return tok, None
    m = _NUM_GLUED.match(tok)
    if m:
        return m.group(1), m.group(2)
    if _NUM_ALNUM.match(tok) and not _CAPACITY.match(tok) and not tok.endswith(("gb", "tb", "mm", "cm", "hz", "mp")):
        return tok, None
    return None


def parse_device_models(text: str | None) -> tuple[list[DeviceModel], set[str]]:
    """(the device models a text names, the phone brands it mentions). A family / brand word opens a context; the
    number-ish tokens that follow are models, the variant words around a number belong to it ("9 Pro XL" -> pro,
    xl; "Air M2" -> air); any other word closes the context."""
    toks = _model_tokens(text)
    models: list[DeviceModel] = []
    brands: set[str] = set()
    i, n = 0, len(toks)
    while i < n:
        t = toks[i]
        fam = t if (t in _DEVICE_FAMILY_BRAND or t in _PHONE_BRANDS) else None
        if not fam:
            i += 1
            continue
        brand = _DEVICE_FAMILY_BRAND.get(fam, fam)
        if brand in _PHONE_BRANDS:
            brands.add(brand)
        j = i + 1
        while j < n and (toks[j] in _PHONE_BRANDS or toks[j] in _DEVICE_FAMILY_BRAND):  # "google pixel", "apple iphone"
            nb = toks[j]
            fam = nb if nb in _DEVICE_FAMILY_BRAND or fam in _PHONE_BRANDS else fam
            brands.add(_DEVICE_FAMILY_BRAND.get(nb, nb))
            j += 1
        family = _BRAND_FAMILY.get(fam, fam)
        pre: set[str] = set()
        cur: list | None = None  # [number, variants]
        runs: list[tuple[str, set[str]]] = []
        while j < n:
            tk = toks[j]
            num = _num_token(tk) if tk not in _DEVICE_VARIANTS else None
            if num:
                if cur:
                    runs.append((cur[0], cur[1]))
                cur = [num[0], set(pre) if not runs and not cur else set()]
                if num[1]:
                    cur[1].add(num[1])
            elif tk in _DEVICE_VARIANTS:
                if cur is None:
                    pre.add(tk)
                elif tk in cur[1]:  # "9 Pro / Pro XL": the second "pro" opens a new model with the same number
                    runs.append((cur[0], cur[1]))
                    cur = [cur[0], {tk}]
                else:
                    cur[1].add(tk)
            else:
                break
            j += 1
        if cur:
            runs.append((cur[0], cur[1]))
        models.extend(DeviceModel(family, num_, frozenset(vs)) for num_, vs in runs)
        i = max(j, i + 1)
    return models, brands


@lru_cache(maxsize=256)
def compat_target(query: str) -> DeviceModel | None:
    """The device model of an "<accessory> for <device model>" query, else None."""
    toks = _model_tokens(query)
    for i, t in enumerate(toks):
        if t in _COMPAT_FOR and i > 0 and any(w in ACCESSORY_NOUNS for w in toks[:i]):
            rest = [w for w in toks[i + 1:] if w not in _COMPAT_SKIP]
            models, _ = parse_device_models(" ".join(rest))
            if models:
                return models[0]
            return None
    return None


def compat_check(title: str, target: DeviceModel) -> tuple[str | None, str]:
    """('fit' | 'misfit' | 'spam' | None, reason). None = the title does not say which models it fits (left to the
    normal term matching). 'misfit' = it names the target's model number with other variant words only (Pixel 9
    Pro XL / Pixel 9 for a Pixel 9 Pro). 'spam' = it fits the target but lists >= SPAM_MODELS distinct models or
    >= SPAM_BRANDS phone brands (universal keyword stuffing)."""
    models, brands = parse_device_models(title)
    distinct = set(models)
    fits = target in distinct
    if not fits:  # the model string followed by something that is not a variant word ("Pixel 9 Pro Magnetic Case")
        toks = _model_tokens(title)
        seq = [target.number, *sorted(target.variants)]
        for i in range(len(toks)):
            if toks[i] == target.family or _BRAND_FAMILY.get(toks[i]) == target.family:
                window: list[str] = []
                k = i + 1
                while k < len(toks) and (toks[k] in _DEVICE_VARIANTS or _num_token(toks[k])) and len(window) < 8:
                    window.append(toks[k])
                    k += 1
                if sorted(window) == sorted(seq):
                    fits = True
                    break
    spam = len(distinct) >= SPAM_MODELS or len(brands) >= SPAM_BRANDS
    if fits:
        if spam:
            return "spam", (f"universal listing ({len(distinct)} models, {len(brands)} brands), "
                            f"not made for {target.label()}")
        return "fit", f"fits {target.label()}"
    same_number = [m for m in distinct if m.family == target.family and m.number == target.number]
    if same_number:
        got = same_number[0]
        return "misfit", f"fits {got.label()}, not {target.label()}"
    return None, ""


# --------------------------------------------------------------------------- dedupe
_DEDUPE_NOISE = {"new", "neu", "nouveau", "nuevo", "edition", "version", "with", "mit", "avec", "con", "and",
                 "und", "et", "y", "the", "for", "fur", "pour", "para"}


def title_signature(title: str, brand: str | None = None, model: str | None = None) -> str:
    """Key for 'the same product listed twice': brand+model when known, else the significant title words."""
    if brand and model:
        return f"bm:{normalize(brand)}|{normalize(model).replace(' ', '')}"
    toks = list(dict.fromkeys(t for t in tokens(title) if t not in _DEDUPE_NOISE and t not in COLOR_WORDS
                              and (len(t) > 1 or t.isdigit())))
    # model-like tokens (anything with a digit) first: they tell "GTX 1060 6GB" from "GTX 1060 3GB" even in a
    # long title, where an alphabetical cut-off used to drop them and merge different products
    nums = sorted(t for t in toks if any(c.isdigit() for c in t))[:6]
    words = sorted(t for t in toks if t not in nums)
    return "t:" + " ".join(sorted((nums + words)[:10]))
