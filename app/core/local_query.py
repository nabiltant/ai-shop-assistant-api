"""The query in the language of the store's site.

Shop search engines match words: Jumia Morocco and Decathlon Morocco answer "running shoes" with "no results" and
"chaussures running" with a full page. The dictionary is small and safe: it only touches words it knows (product
nouns, audience, colours, materials); brands, models and numbers stay as typed. A query without a known product noun,
or with one important word we do not know ("mouse pad", "cat bed"), is not changed: half a translation is wrong.
French only for now (the site language of Morocco, Algeria, Tunisia, France, Belgium ...)."""

import re
from functools import lru_cache

from app.core import relevance

_NOUNS_FR = {
    "running shoes": "chaussures running", "hiking shoes": "chaussures randonnée", "shoes": "chaussures",
    "shoe": "chaussures", "sneakers": "baskets", "sneaker": "baskets", "trainers": "baskets", "sandals": "sandales",
    "boots": "bottes", "slippers": "pantoufles", "heels": "talons",
    "washing machine": "machine à laver", "coffee machine": "machine à café", "coffee maker": "machine à café",
    "coffee table": "table basse", "vacuum cleaner": "aspirateur", "robot vacuum": "aspirateur robot",
    "vacuum": "aspirateur", "air fryer": "friteuse sans huile", "airfryer": "friteuse sans huile",
    "air conditioner": "climatiseur", "microwave": "micro-ondes", "oven": "four", "fridge": "réfrigérateur",
    "refrigerator": "réfrigérateur", "freezer": "congélateur", "dishwasher": "lave-vaisselle", "kettle": "bouilloire",
    "toaster": "grille-pain", "blender": "blender", "iron": "fer à repasser", "fan": "ventilateur",
    "heater": "radiateur", "hair dryer": "sèche-cheveux", "steamer": "défroisseur",
    "gaming laptop": "pc portable gamer", "gaming pc": "pc gamer", "gaming computer": "pc gamer",
    "gaming desktop": "pc gamer", "pc gamer": "pc gamer", "laptop bag": "sacoche pc portable", "laptop": "pc portable",
    "computer": "ordinateur", "keyboard": "clavier", "mouse": "souris", "monitor": "écran", "headphones": "casque",
    "headset": "casque", "earbuds": "écouteurs", "earphones": "écouteurs", "speaker": "enceinte",
    "phone case": "coque téléphone", "case": "coque", "screen protector": "protection écran", "charger": "chargeur",
    "power bank": "batterie externe", "smartwatch": "montre connectée", "smart watch": "montre connectée",
    "watch": "montre", "phone": "téléphone", "smartphone": "smartphone", "tablet": "tablette", "tv": "tv",
    "television": "télévision", "printer": "imprimante", "camera": "appareil photo", "cable": "câble",
    "office chair": "chaise de bureau", "gaming chair": "chaise gamer", "chair": "chaise", "desk": "bureau",
    "table": "table", "sofa": "canapé", "couch": "canapé", "bed": "lit", "mattress": "matelas", "pillow": "oreiller",
    "blanket": "couverture", "curtains": "rideaux", "curtain": "rideau", "rug": "tapis", "lamp": "lampe",
    "mirror": "miroir", "towel": "serviette", "wardrobe": "armoire", "shelf": "étagère",
    "frying pan": "poêle", "pan": "poêle", "knife": "couteau",
    "drill": "perceuse", "screwdriver": "tournevis", "hammer": "marteau", "saw": "scie", "ladder": "échelle",
    "paint": "peinture", "toolbox": "boîte à outils", "lawn mower": "tondeuse", "garden hose": "tuyau d'arrosage",
    "t-shirt": "t-shirt", "shirt": "chemise", "jacket": "veste", "coat": "manteau", "dress": "robe", "jeans": "jean",
    "trousers": "pantalon", "pants": "pantalon", "sweater": "pull", "hoodie": "sweat à capuche", "skirt": "jupe",
    "socks": "chaussettes", "belt": "ceinture", "cap": "casquette", "hat": "chapeau", "swimsuit": "maillot de bain",
    "backpack": "sac à dos", "handbag": "sac à main", "suitcase": "valise", "bag": "sac", "wallet": "portefeuille",
    "sunglasses": "lunettes de soleil", "necklace": "collier",
    "perfume": "parfum", "shampoo": "shampooing", "face cream": "crème visage", "hand cream": "crème mains",
    "cream": "crème", "sunscreen": "crème solaire", "lipstick": "rouge à lèvres", "makeup": "maquillage",
    "hair oil": "huile cheveux", "argan oil": "huile d'argan", "olive oil": "huile d'olive", "oil": "huile",
    "football ball": "ballon de football", "yoga mat": "tapis de yoga", "dumbbells": "haltères", "tent": "tente",
    "bicycle": "vélo", "bike": "vélo", "treadmill": "tapis de course", "sleeping bag": "sac de couchage",
    "toys": "jouets", "toy": "jouet", "doll": "poupée", "stroller": "poussette", "baby stroller": "poussette bébé",
    "diapers": "couches", "book": "livre", "books": "livres", "coffee": "café", "honey": "miel",
    "water bottle": "gourde", "bottle": "bouteille", "battery": "batterie", "car battery": "batterie voiture",
    "tires": "pneus", "tyres": "pneus",
}
_MODS_FR = {
    "running": "running", "hiking": "randonnée", "gaming": "gamer", "wireless": "sans fil", "bluetooth": "bluetooth",
    "mechanical": "mécanique", "electric": "électrique", "cordless": "sans fil", "portable": "portable",
    "waterproof": "imperméable", "foldable": "pliable", "folding": "pliable", "leather": "cuir", "cotton": "coton",
    "wooden": "bois", "wood": "bois", "stainless steel": "inox", "noise cancelling": "réduction de bruit",
    "men": "homme", "men's": "homme", "mens": "homme", "man": "homme", "women": "femme", "women's": "femme",
    "womens": "femme", "woman": "femme", "kids": "enfant", "children": "enfant", "child": "enfant", "boys": "garçon",
    "girls": "fille", "baby": "bébé", "black": "noir", "white": "blanc", "red": "rouge", "blue": "bleu",
    "green": "vert", "grey": "gris", "gray": "gris", "pink": "rose", "yellow": "jaune", "brown": "marron",
    "inch": "pouces", "inches": "pouces", "car": "voiture", "outdoor": "extérieur",
    "large": "grand", "small": "petit",
}
_GLUE = {"for", "with", "and", "the", "a", "an", "of", "in", "to", "my", "new", "best", "good", "cheap", "friendly"}
# wishes, not product words: a shop search finds nothing with them, so they are left out of the translation
_WISHES = {"cushioned", "comfortable", "beginner", "beginner-friendly", "lightweight", "breathable", "durable",
           "supportive", "soft", "affordable", "quality"}
_LONG_BRAND = 3  # words of the longest brand name we look for ("the north face")
_LONGEST = max(len(k.split()) for k in (*_NOUNS_FR, *_MODS_FR))
# words that prove the query is French already
_FRENCH = {w for v in (*_NOUNS_FR.values(), *_MODS_FR.values()) for w in v.lower().split() if len(w) >= 4} - {
    w for k in (*_NOUNS_FR, *_MODS_FR) for w in k.split()}


def _brand_at(low: list[str], i: int) -> int:
    """How many words from `i` are a known brand (0 = none). A product word wins ("tile", "apple" stay brands)."""
    from app.core.intent import _BRAND_LOOKUP  # local import: intent imports the relevance helpers too

    for n in range(min(_LONG_BRAND, len(low) - i), 0, -1):
        key = " ".join(low[i:i + n])
        if key in _BRAND_LOOKUP and key not in _NOUNS_FR and key not in _MODS_FR:
            return n
    return 0


@lru_cache(maxsize=1024)
def localize(query: str, language: str | None) -> str:
    """`query` in the site language ('fr'), noun first ("nike running shoes men" -> "chaussures running nike homme").
    Any other language, a query that is already French or has no known product noun: returned unchanged."""
    text = re.sub(r"\s+", " ", (query or "").strip())
    if (language or "").lower()[:2] != "fr" or not text:
        return text
    words = text.split(" ")
    low = [w.lower().replace("’", "'").strip(",.;:!?\"") for w in words]
    if any(w in _FRENCH for w in low):
        return text
    kept = [(w, x) for w, x in zip(words, low, strict=True) if x not in _WISHES]
    words, low = [w for w, _ in kept], [x for _, x in kept]
    nouns: list[str] = []
    rest: list[str] = []
    i = 0
    while i < len(low):
        n = _brand_at(low, i)
        if n:
            rest += [w.strip(",;") for w in words[i:i + n]]
            i += n
            continue
        for n in range(min(_LONGEST, len(low) - i), 0, -1):
            key = " ".join(low[i:i + n])
            if key in _NOUNS_FR:
                nouns.append(_NOUNS_FR[key])
                break
            if key in _MODS_FR:
                rest.append(_MODS_FR[key])
                break
        else:
            n = 1
            w = low[i]
            plain = relevance.normalize(w)
            soft = all(relevance.is_soft_word(p) and not any(c.isdigit() for c in p) or p in _GLUE
                       for p in plain.split())
            if plain and not soft:
                if len(plain) > 1 and not any(c.isdigit() for c in plain):
                    return text  # a word we do not know may change what the product is
                rest.append(words[i].strip(",;"))  # models, sizes, numbers
        i += n
    if not nouns:
        return text
    # English puts the main noun last, French first
    return " ".join(dict.fromkeys([*reversed(nouns), *rest]))
