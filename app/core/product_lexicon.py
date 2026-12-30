"""Smart product extraction + validation for the rule-based chat path (and a safety net for the LLM path).

`extract_product(message)` answers three questions about a chat message, without any LLM:
  1. WHAT is the product?   "I want only gtx 1060 ti GPU" -> "gtx 1060 ti gpu" (identity "GTX 1060 Ti"), never the
     whole sentence. Conversational wrappers ("I want", "looking for", "only", "latest and best") and country /
     city words ("in Morocco", "Casablanca") are stripped; obvious typos are corrected ("Facia Logan" ->
     "Dacia Logan", "iphon 15" -> "iphone 15", "labtop" -> "laptop").
  2. IS it a product?       people / abstract / media / real-estate words ("girls", "movies", "love", "villa")
     are never researched, unless a product noun comes with them ("girls shoes", "kids bike").
  3. Is it a DISCOVERY?     "latest and best products in Morocco", "what should I buy" -> no product yet: the
     assistant asks which category instead of researching.

`analyze(message)` turns that into the action the chat turn takes (research | clarify | discover | none);
`clarify_reply` / `discovery_replies` write the answers (their quick replies are valid product requests
themselves). `same_product` compares two product queries (typo / synonym tolerant) so the same research is
never started twice in one conversation.
"""

import difflib
import re
from dataclasses import dataclass, field

from app.core import intent as intent_mod
from app.core import relevance

# ------------------------------------------------------------------ lexicons
# category nouns the base lexicon (intent.py) does not have: oils, food, clothing, vehicles, moroccan goods...
_EXTRA_NOUNS: dict[str, str] = {}
for _cat, _words in {
    "beauty": "oil oils argan ghassoul henna soap soaps cream creams conditioner hairspray nail nails wig wigs kajal "
              "eyeliner foundation concealer blush lipgloss perfumes",
    "grocery": "honey tea coffee spices spice saffron amlou olive dates nuts almonds snacks chocolate biscuits "
               "cereal pasta rice flour sugar juice milk cheese ketchup mayonnaise",
    "fashion": "clothes clothing outfit outfits djellaba jellaba kaftan caftan babouche babouches abaya hijab "
               "shirts pyjamas pajamas uniform costume watches",
    "home": "furniture appliance appliances stove fans blanket blankets sheets bedding cushion cushions carpets "
            "tajine tagine teapot candle candles mirror mirrors storage cabinet wardrobe",
    "electronics": "battery batteries earpods smartwatch laptops phones tablets gpus cpus monitors chargers cables "
                   "antenna decoder receiver",
    "other": "gift gifts book books pen pens toolbox tool tools generator paint tyre tire",
    "vehicles": "car cars voiture voitures auto autos moto motos motorcycle motorcycles motorbike motorbikes "
                "scooters van truck pickup suv sedan hatchback camion",
}.items():
    for _w in _words.split():
        _EXTRA_NOUNS[_w] = _cat

# ---- vehicles (Morocco / Europe)
_CAR_MODELS: dict[str, list[str]] = {
    "Dacia": ["logan", "sandero", "duster", "lodgy", "dokker", "jogger", "stepway", "spring", "bigster"],
    "Renault": ["clio", "megane", "captur", "kangoo", "symbol", "twingo", "kadjar", "talisman", "scenic", "zoe",
                "koleos", "arkana", "trafic", "master"],
    "Peugeot": ["208", "308", "301", "2008", "3008", "5008", "206", "207", "307", "407", "508", "partner", "expert",
                "rifter", "boxer", "bipper"],
    "Citroen": ["c3", "c4", "c5", "berlingo", "c-elysee", "celysee", "picasso", "jumpy", "jumper", "saxo", "xsara"],
    "Toyota": ["yaris", "corolla", "hilux", "rav4", "auris", "land cruiser", "camry", "aygo", "prius", "fortuner",
               "avensis", "c-hr"],
    "Hyundai": ["i10", "i20", "i30", "tucson", "accent", "elantra", "santa fe", "kona", "creta", "atos", "getz",
                "ioniq"],
    "Kia": ["picanto", "rio", "sportage", "sorento", "ceed", "stonic", "seltos", "sonet", "niro", "cerato"],
    "Fiat": ["panda", "punto", "500", "tipo", "doblo", "uno", "ducato", "fiorino", "egea"],
    "Volkswagen": ["golf", "polo", "passat", "tiguan", "jetta", "touareg", "caddy", "touran", "arteon", "t-roc"],
    "BMW": ["x1", "x3", "x5", "x6", "serie 3", "series 3", "serie 5", "320i", "520d", "118d"],
    "Mercedes": ["classe a", "classe c", "classe e", "c220", "c200", "a180", "gla", "glc", "cla", "vito", "sprinter",
                 "e220"],
    "Audi": ["a1", "a3", "a4", "a5", "a6", "q2", "q3", "q5", "q7"],
    "Ford": ["fiesta", "focus", "kuga", "ranger", "transit", "mustang", "puma", "ecosport", "mondeo"],
    "Opel": ["corsa", "astra", "mokka", "insignia", "crossland", "grandland", "zafira"],
    "Nissan": ["qashqai", "micra", "juke", "sunny", "navara", "x-trail", "xtrail", "patrol", "note"],
    "Suzuki": ["swift", "vitara", "jimny", "celerio", "baleno", "ertiga", "alto"],
    "Skoda": ["octavia", "fabia", "superb", "kodiaq", "karoq", "kamiq", "rapid"],
    "Seat": ["ibiza", "leon", "ateca", "arona"],
    "Honda": ["civic", "accord", "crv", "cr-v", "jazz"],
    "Mazda": ["cx5", "cx-5", "mazda3", "mazda6"],
    "Mitsubishi": ["l200", "pajero", "outlander", "asx"],
    "Chevrolet": ["spark", "aveo", "cruze", "captiva"],
    "Jeep": ["wrangler", "compass", "renegade"],
    "Tesla": ["model 3", "model y", "model s"],
    "Chery": ["tiggo", "arrizo"],
}
_MOTO_BRANDS = ["Yamaha", "Kawasaki", "Vespa", "Piaggio", "Kymco", "Haojue", "Ducati", "Bajaj", "Benelli",
                "Aprilia"]
_MOTO_MODELS = {"tmax": "Yamaha", "nmax": "Yamaha", "xmax": "Yamaha", "mt07": "Yamaha", "pcx": "Honda",
                "sh150": "Honda", "forza": "Honda"}
_VEHICLE_BRANDS = {b.lower(): b for b in [*_CAR_MODELS, *_MOTO_BRANDS] if b not in ("Seat", "Jeep")}
_VEHICLE_BRANDS |= {"vw": "Volkswagen", "merco": "Mercedes", "mercedes-benz": "Mercedes", "citroën": "Citroen"}
# models that are also everyday words / numbers: a vehicle only next to their own brand
_AMBIG_MODELS = {"golf", "polo", "rio", "leon", "focus", "tipo", "uno", "spring", "master", "puma", "note", "alto",
                 "swift", "caddy", "sunny", "rapid", "symbol", "500", "expert", "partner", "boxer", "jazz", "spark",
                 "compass", "forza", "jumper", "superb", "accent", "ranger", "touran", "civic", "accord", "ibiza",
                 "sprinter", "trafic", "scenic", "talisman"}
_MODEL_BRAND: dict[str, str] = {}
for _b, _ms in _CAR_MODELS.items():
    for _m in _ms:
        _MODEL_BRAND.setdefault(_m, _b)
_MODEL_BRAND.update(_MOTO_MODELS)
_VEHICLE_STRINGS = [f"{b.lower()} {m}" for b, ms in _CAR_MODELS.items() for m in ms]

# ---- not products
_PEOPLE = {
    "girl", "girls", "boy", "boys", "woman", "women", "man", "men", "lady", "ladies", "guy", "guys", "kid", "kids",
    "child", "children", "baby", "babies", "toddler", "toddlers", "teen", "teens", "teenager", "teenagers",
    "friend", "friends", "people", "mom", "mum", "mother", "dad", "father", "wife", "husband", "girlfriend",
    "boyfriend", "son", "daughter", "family", "sister", "brother", "grandma", "grandpa", "bride", "groom",
    "fille", "filles", "garcon", "garcons", "femme", "femmes", "homme", "hommes", "enfant", "enfants", "bebe",
    "frauen", "manner", "kinder", "ninas", "ninos", "mujeres", "hombres", "بنات", "اولاد", "نساء", "رجال",
    "اطفال", "بنت", "ولد", "طفل",
}
_MEDIA = {"movie", "movies", "film", "films", "music", "song", "songs", "series", "anime", "cartoon", "cartoons",
          "video", "videos", "youtube", "netflix", "episode", "episodes", "podcast", "podcasts", "lyrics", "porn",
          "xxx", "musique", "chanson", "chansons", "افلام", "فيلم", "موسيقى", "اغاني"}
_REALESTATE = {"apartment", "apartments", "appartement", "appartements", "house", "houses", "villa", "villas",
               "flat", "flats", "land", "terrain", "terrains", "maison", "maisons", "studio", "studios", "riad",
               "property", "properties", "rent", "rental", "rentals", "immobilier", "penthouse", "duplex", "شقة",
               "منزل", "فيلا"}
_ABSTRACT = {"love", "sex", "dating", "date", "news", "weather", "job", "jobs", "work", "money", "life", "joke",
             "jokes", "time", "hotel", "hotels", "flight", "flights", "trip", "trips", "vacation", "holiday",
             "holidays", "travel", "visa", "university", "school", "doctor", "lawyer", "plumber", "restaurant",
             "restaurants", "taxi", "marriage", "wedding", "politics", "football", "sport", "tourism", "emploi",
             "travail", "meteo", "amour", "اخبار", "طقس", "عمل", "وظيفة"}
_REJECT: dict[str, str] = {}
for _kind, _set in (("person", _PEOPLE), ("media", _MEDIA), ("realestate", _REALESTATE), ("abstract", _ABSTRACT)):
    for _w in _set:
        _REJECT.setdefault(_w, _kind)

_GENERIC = {"product", "products", "stuff", "things", "thing", "items", "item", "gadgets", "gadget", "deals", "deal",
            "offers", "offer", "goods", "something", "anything", "everything", "articles", "article", "tech",
            "devices", "device", "ideas", "idea", "suggestions", "recommendations", "options", "produit", "produits",
            "produkte", "productos", "منتجات", "منتج"}
# brands that are also ordinary words: not a product signal on their own
_WORDY_BRANDS = {"nothing", "tile", "ninja", "polar", "honor", "brother", "stanley", "vans", "cherry", "arctic",
                 "sapphire", "glorious", "marshall", "leopold", "poco", "focal", "shark", "trek", "specialized",
                 "wilson", "lee", "wrangler", "diesel", "guess", "mango", "trust", "genius", "creative", "nitro",
                 "predator", "iris", "mac", "dove", "candy", "head", "nuk", "joie", "gree", "calor", "fila", "kappa",
                 "umbro", "lodge", "gant", "wera", "tapo", "decathlon", "hama", "medion", "condor", "sharp"}

# ---- wrappers (stripped from the start of the message, longest first)
_REQUEST_LEADS_TXT = [
    "can you please help me find", "can you help me find", "can you find me", "can you find", "can you show me",
    "can you please find", "could you find me", "could you find", "could you show me", "could you please find",
    "would you find me", "help me find", "help me buy", "help me choose", "help me get", "help me with",
    "i am really looking for", "i am looking for", "i'm looking for", "im looking for", "i am searching for",
    "i'm searching for", "i am after", "i'm after", "i am looking to buy", "i'm looking to buy", "looking to buy",
    "i want to buy", "i want to get", "i want to find", "i want to purchase", "i want to order", "i wanna buy",
    "i wanna get", "i would like to buy", "i would like to get", "i'd like to buy", "i'd like to get",
    "i would like", "i'd like", "i really want", "i really need", "i just want", "i just need", "i only want",
    "i only need", "i want", "i need", "i wanna", "we want", "we need", "looking for", "look for", "searching for",
    "search for", "search", "shopping for", "shop for", "find me", "find", "show me", "give me", "get me",
    "bring me", "recommend me", "recommend", "suggest me", "suggest", "do you have", "have you got",
    "do you sell", "is there", "are there", "got any", "how much is", "how much are", "how much does",
    "how much do", "how much for", "how much", "what is the price of", "what's the price of", "whats the price of",
    "what are the prices of", "what is the cost of", "price of", "prices of", "price for", "prices for", "cost of",
    "buy me", "buy", "buying", "purchase", "order", "want", "need", "wanna",
    "je cherche", "je recherche", "je veux acheter", "je veux", "je voudrais", "j'aimerais", "j'ai besoin de",
    "j'ai besoin d'", "j'ai besoin", "besoin de", "cherche", "acheter", "prix de", "prix du", "prix des",
    "combien coute", "combien coûte", "avez-vous", "tu as", "trouve moi", "trouve-moi", "montre moi",
    "montre-moi", "ich suche", "ich brauche", "ich möchte", "ich moechte", "kaufen", "busco", "quiero",
    "necesito", "comprar", "bghit", "bghina", "baghi", "bghit nchri", "3tini", "3ndkom", "wach kayn", "fin kayn",
    "chhal taman", "ابغي", "اريد", "ابحث عن", "بغيت", "اشتري",
    "do research on", "do research about", "do a research on", "do a research about", "research about", "research on",
    "research", "search about", "search on", "look up", "look into", "find information about", "find info about",
    "info about", "information about", "tell me more about", "what do you think about", "what do you think of",
    "what about", "how about", "reviews of", "review of", "opinion about", "opinion on", "compare prices of",
    "compare price of", "check price of", "check the price of", "check", "can you check", "can you research",
    "search broader",
]
_SOFT_LEADS_TXT = [
    "what is", "what are", "what's", "whats", "which are", "which is", "tell me about", "tell me", "show", "get",
    "i", "hi", "hello", "hey", "please", "pls", "plz", "so", "ok", "okay", "and", "then", "also", "just", "only",
    "actually", "well", "hmm", "yo", "um", "uh", "any", "chhal", "chno",
]
_REQUEST_LEADS = {tuple(p.split()) for p in _REQUEST_LEADS_TXT}
_LEADS = sorted(_REQUEST_LEADS | {tuple(p.split()) for p in _SOFT_LEADS_TXT}, key=len, reverse=True)
# words that are a preference, not part of a product name (kept as hints)
_HINT_WORDS = {"best", "cheap", "cheapest", "cheaper", "affordable", "budget", "top", "good", "great", "nice",
               "latest", "newest", "new", "trending", "popular", "hot", "recommended", "premium", "decent"}
# words dropped anywhere in the message: they never belong to a product name
_NOISE = {"only", "just", "please", "pls", "plz", "any", "some", "the", "a", "an", "available", "availability",
          "online", "locally", "local", "now", "today", "here", "nearby", "there", "really", "very", "like",
          "kindly", "thanks", "thank", "you", "me", "my", "its", "it", "one", "ones", "or", "and", "also", "that",
          "this", "those", "these", "for", "sale", "on", "with", "of", "to", "is", "are", "be", "do", "does",
          "can", "get", "want", "need", "looking", "find", "shop", "store", "stores", "website", "websites", "site",
          "sites", "prices", "price", "delivery", "delivered", "shipped", "shipping", "buy", "purchase", "order",
          # conversational wrappers that survive in the middle of a sentence ("... research about ...")
          "research", "researching", "about", "info", "infos", "information", "informations", "details", "review",
          "reviews", "opinion", "opinions", "thoughts", "think", "know", "tell", "check", "checking", "broader"}
_PREPS = {"in", "from", "at", "near", "to", "au", "aux", "en", "à", "a", "dans", "chez", "bei", "aus", "nach",
          "available", "sale", "for", "based", "sold", "delivered", "shipped", "ships", "ship", "shipping",
          "inside", "within", "across", "around", "de", "du", "d'", "في", "ب"}
_TAIL_PHRASES = [("near", "me"), ("for", "me"), ("for", "sale"), ("on", "sale"), ("in", "stock"), ("right", "now"),
                 ("this", "year"), ("these", "days"), ("at", "the", "moment"), ("pas", "cher"),
                 ("près", "de", "moi"), ("pres", "de", "moi"), ("à", "vendre"), ("a", "vendre"), ("en", "vente")]

# ---- places stripped from the product phrase
_COUNTRIES = set((
    "morocco maroc marruecos marokko المغرب algeria algerie algérie argelia الجزائر tunisia tunisie tunez تونس "
    "egypt egypte egipto مصر libya mauritania senegal nigeria ghana kenya germany deutschland allemagne alemania "
    "france francia frankreich spain espagne espana españa spanien italy italie italia italien portugal belgium "
    "belgique belgica belgien netherlands holland hollande niederlande austria autriche osterreich österreich "
    "switzerland suisse schweiz suiza sweden suede schweden norway denmark finland poland pologne polen ireland "
    "greece turkey turquie turkei türkei canada kanada mexico brazil brasil argentina india inde indien japan "
    "japon china chine australia australie singapore uae emirates dubai qatar kuwait ksa usa uk britain "
    "casablanca casa rabat marrakech marrakesh tanger tangier tetouan tétouan agadir fes fez meknes meknès oujda "
    "kenitra kénitra safi mohammedia nador laayoune dakhla essaouira settat khouribga taza berrechid salé "
    "ouarzazate errachidia larache tiznit paris lyon marseille berlin munich hamburg london madrid barcelona "
    "rome milan lisbon brussels amsterdam vienna zurich geneva cairo tunis algiers riyadh jeddah istanbul "
    "الرباط الدارالبيضاء مراكش طنجة اكادير فاس"
).split())
_COUNTRY_PAIRS = {("saudi", "arabia"), ("united", "states"), ("united", "kingdom"), ("new", "york"),
                  ("el", "jadida"), ("beni", "mellal"), ("south", "africa"), ("abu", "dhabi"), ("el", "kelaa"),
                  ("sidi", "kacem"), ("ben", "guerir"), ("al", "hoceima"), ("united", "arab", "emirates")}
# country words that are also ordinary words: stripped only right after a preposition ("in us")
_COUNTRY_AFTER_PREP = {"us", "america", "american", "england", "english"}

_COMMON = set("""
about above after again against all also always among and any are around because been before being below between
both but can could did does doing down during each few from further had has have having here him his how into
just more most much must not off once only other our out over own same she should some such than that the their
them then there these they this those through too under until very was were what when where which while who
whom why will with would you your
house home mouse horse hours water paper table chair light night right sight class glass grass dress press story
study stuff small large great green white black brown yellow orange purple silver golden world place think years
young first second third another every enough happy hello thanks please sorry tonight tomorrow morning evening
weekend sunday monday tuesday wednesday thursday friday saturday
""".split())

_TOKEN = re.compile(r"[^\W_][\w'’+\-]*", re.UNICODE)
_MODEL_LIKE = re.compile(r"^(?=.*\d)(?=.*[a-z])[a-z0-9\-+]{2,20}$", re.IGNORECASE)
_YEAR = re.compile(r"^(?:19|20)\d\d$")
_GPU_CATEGORY_NOUNS = {"gpu", "gpus", "cpu", "cpus", "processor", "processors", "graphics", "card", "cards"}
_DISCOVERY_RE = [re.compile(p, re.IGNORECASE) for p in (
    r"\bwhat\s+(?:should|can|could|do|shall)\s+(?:i|we)\s+(?:buy|get|purchase|order)\b",
    r"\bwhat\s+to\s+(?:buy|get|purchase)\b",
    r"\b(?:give|show|tell|send)\s+me\s+(?:some\s+|a\s+few\s+)?(?:ideas?|suggestions?|inspiration|recommendations?)\b",
    r"^\W*(?:any|some)\s+(?:ideas?|suggestions?|recommendations?)\W*$",
    r"\bwhat(?:'?s|\s+is|\s+are)\s+(?:good|new|hot|trending|popular|worth\s+buying|cool|nice)\W*"
    r"(?:right\s+now|today|these\s+days|this\s+(?:year|week|month))?\W*$",
    r"\bwhat\s+do\s+you\s+(?:recommend|suggest)\W*$",
    r"\b(?:recommend|suggest)\s+(?:me\s+)?(?:something|anything)\W*$",
    r"\bsurprise\s+me\b",
    r"\bi\s+(?:want|need|wanna)\s+(?:to\s+buy\s+)?(?:something|anything)\W*$",
    r"\b(?:something|anything)\s+(?:cool|good|nice|new|interesting|useful|trending)\W*$",
    r"\b(?:don'?t|do\s+not)\s+know\s+what\s+to\s+(?:buy|get)\b",
    r"\bgift\s+ideas?\W*$", r"\bidees?\s+cadeaux?\W*$",
    r"\bqu'?est[- ]ce\s+que\s+(?:je\s+)?(?:peux|dois)\s+acheter\b",
    r"\bchno\s+nchri\b", r"\bchno\s+kayn\s+jdid\b",
)]


# ------------------------------------------------------------------ result types
@dataclass
class Extraction:
    phrase: str = ""  # what the stores are asked for: "gtx 1060 ti gpu"
    kind: str = "empty"  # vehicle | model | brand | category | named | unknown | person | media | realestate |
    #                       abstract | discovery | empty
    confidence: float = 0.0
    corrected_from: str | None = None  # the words as typed when a typo was corrected ("Facia Logan")
    reason: str = ""
    verdict: str = "empty"  # yes | no | uncertain | discovery | empty
    title: str = ""  # card title: "GTX 1060 Ti", "Dacia Logan"
    category: str | None = None
    brands: list[str] = field(default_factory=list)
    rejected: str | None = None  # the word that made it a non-product ("girls")
    single: bool = False  # one unknown word only
    requested: bool = False  # the message had an explicit request wrapper ("I want ...", "looking for ...")
    hints: list[str] = field(default_factory=list)  # "best" / "cheap" ... (informational)


@dataclass
class Analysis:
    action: str  # research | clarify | discover | none
    extraction: Extraction


# ------------------------------------------------------------------ vocabulary for typo correction
def _sing(tok: str) -> tuple[str, ...]:
    return intent_mod._singulars(tok)


def _build_vocab() -> tuple[set[str], list[str], list[str]]:
    singles: set[str] = set()
    singles |= {b.lower() for b in intent_mod._BRAND_LOOKUP if " " not in b and "'" not in b}
    singles |= {w for w in intent_mod._LINES if " " not in w}
    singles |= set(_VEHICLE_BRANDS)
    singles |= {m for m in _MODEL_BRAND if " " not in m and not re.search(r"\d", m)}
    singles |= {w for w in intent_mod._CAT_LOOKUP if " " not in w and "-" not in w}
    singles |= {w for w in _EXTRA_NOUNS if "-" not in w}
    singles |= set(intent_mod._AMBIG_PLURAL_OK)
    multi = set(intent_mod._PHRASES) | {b.lower() for b in intent_mod._BRAND_LOOKUP if " " in b}
    multi |= set(_VEHICLE_STRINGS)
    return singles, sorted(multi), sorted(w for w in singles if len(w) >= 5)


_VOCAB, _MULTI, _TARGETS = _build_vocab()
_KNOWN = (_VOCAB | _COMMON | _NOISE | _HINT_WORDS | _GENERIC | _COUNTRIES | set(_REJECT) | _PREPS
          | set(intent_mod._NOT_NOUN_PHRASE) | set(intent_mod._NON_PRODUCT) | set(intent_mod._AMBIGUOUS)
          | set(intent_mod._DETERMINERS) | set(intent_mod._LINE_SUFFIX) | relevance.STOP_WORDS
          | relevance.COLOR_WORDS | relevance.SIZE_WORDS | relevance.GENERIC_WORDS | set(relevance.WORD_GROUP))


def _known(tok: str, extra: set[str]) -> bool:
    if len(tok) < 4 or not tok.isalpha() or not tok.isascii() or tok in extra:
        return True
    return any(s in _KNOWN or s in extra for s in _sing(tok))


# ------------------------------------------------------------------ tokenising / stripping
def _tokenize(text: str) -> tuple[list[str], list[str]]:
    """(lowercase tokens, tokens as typed). Possessives of people words are normalised: women's -> women."""
    low: list[str] = []
    orig: list[str] = []
    for raw in _TOKEN.findall(text.replace("’", "'")):
        t = raw.strip("'-+").strip()
        if not t:
            continue
        tl = t.lower()
        base = re.sub(r"'s?$", "", tl)
        if base != tl and base in _PEOPLE:
            tl, t = base, t[: len(base)]
        low.append(tl)
        orig.append(t)
    return low, orig


def _strip_leads(toks: list[str], orig: list[str]) -> tuple[list[str], list[str], bool]:
    requested = False
    i = 0
    while i < len(toks):
        for p in _LEADS:
            n = len(p)
            if tuple(toks[i:i + n]) == p:
                requested = requested or p in _REQUEST_LEADS
                i += n
                break
        else:
            break
    return toks[i:], orig[i:], requested


def _keep_noise(toks: list[str], k: int) -> bool:
    """Noise words that belong to the product phrase: 'for' in 'gift for mom', 'on' in 'on running'."""
    t = toks[k]
    if t == "for":
        return 0 < k < len(toks) - 1 and toks[k - 1] not in _NOISE | _HINT_WORDS | _PREPS
    if t == "on":
        return (k + 1 < len(toks) and toks[k + 1] == "running") or (k > 0 and toks[k - 1] == "hoka")
    return False


def _strip_places_and_noise(toks: list[str], orig: list[str]) -> tuple[list[str], list[str], list[str]]:
    n = len(toks)
    drop = [False] * n
    i = 0
    while i < n:  # countries / cities (also multiword ones) with the preposition in front of them
        hit = 0
        for size in (4, 3, 2):
            if tuple(toks[i:i + size]) in _COUNTRY_PAIRS:
                hit = size
                break
        if not hit and (toks[i] in _COUNTRIES or (toks[i] in _COUNTRY_AFTER_PREP and i and toks[i - 1] in _PREPS)):
            hit = 1
        if hit:
            for k in range(i, i + hit):
                drop[k] = True
            j = i - 1
            while j >= 0 and toks[j] in _PREPS and not drop[j]:
                drop[j] = True
                j -= 1
            i += hit
        else:
            i += 1
    for k in range(1, n):  # "in 2026"
        if _YEAR.match(toks[k]) and toks[k - 1] in {"in", "of", "for", "this", "en"}:
            drop[k] = drop[k - 1] = True
    changed = True
    while changed:  # tail phrases ("near me", "for sale", "in stock")
        changed = False
        live = [k for k in range(n) if not drop[k]]
        for p in _TAIL_PHRASES:
            if len(live) >= len(p) and tuple(toks[k] for k in live[-len(p):]) == p:
                for k in live[-len(p):]:
                    drop[k] = True
                changed = True
                break
    hints: list[str] = []
    for k in range(n):
        t = toks[k]
        if drop[k]:
            continue
        if t in _HINT_WORDS and not (t == "new" and k + 1 < n and toks[k + 1] == "balance"):
            drop[k] = True
            hints.append(t)
        elif t in _NOISE and not _keep_noise(toks, k):
            drop[k] = True
    keep = [k for k in range(n) if not drop[k]]
    return [toks[k] for k in keep], [orig[k] for k in keep], hints


def _trim_edges(toks: list[str], orig: list[str]) -> tuple[list[str], list[str]]:
    edge = _PREPS | _NOISE | {"for", "and", "or", "the"}
    while toks and toks[-1] in edge:
        toks, orig = toks[:-1], orig[:-1]
    while toks and toks[0] in edge:
        toks, orig = toks[1:], orig[1:]
    return toks, orig


# ------------------------------------------------------------------ typo correction
def _correct(toks: list[str], orig: list[str], extra: set[str]) -> tuple[list[str], list[str], str | None]:
    """Fuzzy-fix unknown words against brands / vehicles / category nouns. Returns (tokens, typed, corrected_from)."""
    toks, orig = list(toks), list(orig)
    typed_parts: list[str] = []
    i = 0
    while i < len(toks):  # phrases first: "facia logan" -> "dacia logan" (the 2nd word confirms the 1st)
        done = False
        for n in (3, 2):
            win = toks[i:i + n]
            if len(win) < n or all(_known(t, extra) or re.search(r"\d", t) for t in win):
                continue
            if any(len(t) < 3 for t in win):
                continue
            cand = " ".join(win)
            m = difflib.get_close_matches(cand, _MULTI, n=1, cutoff=0.84)
            if m and m[0] != cand:
                new = m[0].split()
                changed = [o for o, w in zip(orig[i:i + n], new, strict=False) if o.lower() != w]
                typed_parts.append(" ".join(changed if len(new) == n and changed else orig[i:i + n]))
                toks[i:i + n] = new
                orig[i:i + n] = new
                i += len(new)
                done = True
                break
        if not done:
            i += 1
    for i, t in enumerate(toks):
        if _known(t, extra) or re.search(r"\d", t):
            continue
        plural = t.endswith("s") and len(t) > 5
        base = t[:-1] if plural else t
        cutoff = 0.82 if len(base) >= 6 else 0.86
        best = None
        # "Keychron C2": an unknown word right before a model id is most likely a brand nobody listed, not a typo
        brand_model = i + 1 < len(toks) and bool(_MODEL_LIKE.match(toks[i + 1]))
        for cand in difflib.get_close_matches(base, _TARGETS, n=3, cutoff=0.9 if brand_model else cutoff):
            if cand[0] == base[0] or difflib.SequenceMatcher(None, base, cand).ratio() >= 0.9:
                best = cand
                break
        if best and best != base:
            typed_parts.append(orig[i])
            fixed = best + ("s" if plural and not best.endswith("s") else "")
            toks[i], orig[i] = fixed, fixed
    return toks, orig, (" ".join(typed_parts) if typed_parts else None)


# ------------------------------------------------------------------ signals
def _vehicle(toks: list[str]) -> tuple[str | None, str | None]:
    """(brand, model) of a vehicle mentioned in the tokens, or (None, None)."""
    text = " " + " ".join(toks) + " "
    brand = next((_VEHICLE_BRANDS[t] for t in toks if t in _VEHICLE_BRANDS), None)
    model = None
    for m in sorted(_MODEL_BRAND, key=len, reverse=True):
        if f" {m} " not in text:
            continue
        if m in _AMBIG_MODELS and not (brand and _MODEL_BRAND.get(m) == brand):
            continue
        if m.isdigit() and not brand:
            continue  # "500", "208": a car only with its brand
        model = m
        break
    if model and not brand:
        brand = _MODEL_BRAND[model]
    return brand, model


def _signals(toks: list[str]) -> dict:
    cats: list[str] = []
    text = " ".join(toks)
    for phrase, cat in intent_mod._PHRASES.items():
        if re.search(rf"\b{re.escape(phrase)}s?\b", text):
            cats.append(cat)
    weak = False
    for t in toks:
        cat = next((intent_mod._CAT_LOOKUP[s] for s in _sing(t) if s in intent_mod._CAT_LOOKUP), None) or next(
            (_EXTRA_NOUNS[s] for s in _sing(t) if s in _EXTRA_NOUNS), None)
        if cat:
            cats.append(cat)
        elif t in intent_mod._AMBIG_PLURAL_OK:
            cats.append(next((intent_mod._AMBIGUOUS[x] for x in _sing(t) if x in intent_mod._AMBIGUOUS), "other"))
        elif t in intent_mod._AMBIGUOUS:
            weak = True
    brands = [intent_mod._BRAND_LOOKUP[t] for t in toks if t in intent_mod._BRAND_LOOKUP and t not in _WORDY_BRANDS]
    for n in (3, 2):  # multi-word brands: "royal kludge", "cooler master", "new balance"
        for k in range(len(toks) - n + 1):
            key = " ".join(toks[k:k + n])
            if key in intent_mod._BRAND_LOOKUP and key not in intent_mod._AMBIGUOUS_BRANDS:
                brands.append(intent_mod._BRAND_LOOKUP[key])
    brands += [intent_mod._LINES[t] for t in toks if t in intent_mod._LINES]
    models = [t for t in toks if _MODEL_LIKE.match(t) and not intent_mod._NOT_MODEL.match(t)
              and not _YEAR.match(t)]
    return {"cats": cats, "weak": weak, "brands": brands, "models": models,
            "units": [t for t in toks if intent_mod._UNIT.match(t)], "vehicle": _vehicle(toks),
            "numbers": [t for t in toks if t.isdigit() and len(t) >= 3 and not _YEAR.match(t)]}


def _title(phrase: str, kind: str, sig: dict, typed: str = "") -> str:
    """The card title. When the user typed the name with capitals ("Keychron C2 Pro 8K Wired Mechanical Keyboard")
    their casing is kept; a lower-case message gets the usual pretty-printing."""
    toks = phrase.split()
    if kind == "vehicle":
        return " ".join(w.upper() if (re.search(r"\d", w) and len(w) <= 4) else w.capitalize() for w in toks)
    ident = toks
    cased = typed.split()
    if len(cased) == len(toks) and any(w[1:] != w[1:].lower() or w[:1].isupper() for w in cased[1:]) \
            and not typed.isupper():
        ident = cased
    # "gtx 1060 ti gpu" -> "GTX 1060 Ti": the trailing category noun is not part of the product's identity
    if len(ident) > 2 and ident[-1].lower() in _GPU_CATEGORY_NOUNS and (sig["models"] or sig["numbers"]):
        while ident and ident[-1].lower() in _GPU_CATEGORY_NOUNS:
            ident = ident[:-1]
    return intent_mod.offer_title(" ".join(ident) or phrase)


# ------------------------------------------------------------------ extraction
_SPLIT_BRANDS = ((re.compile(r"\bone\s+plus\b", re.I), "OnePlus"), (re.compile(r"\bi\s+phone\b", re.I), "iPhone"),
                 (re.compile(r"\bair\s+pods\b", re.I), "AirPods"), (re.compile(r"\bmac\s+book\b", re.I), "MacBook"),
                 (re.compile(r"\bplay\s+station\b", re.I), "PlayStation"), (re.compile(r"\bgo\s+pro\b", re.I), "GoPro"))


def join_split_brands(text: str) -> str:
    """"one plus 12" -> "OnePlus 12": a brand typed as two words must not lose its first word ("one" is a filler word
    and was dropped, leaving "plus 12")."""
    for rx, rep in _SPLIT_BRANDS:
        text = rx.sub(rep, text)
    return text


def extract_product(message: str, history: list[dict] | None = None, language: str = "en",
                    fix_typos: bool = True) -> Extraction:
    """The product phrase of a chat message + whether it is a shoppable product. Never raises."""
    text = join_split_brands(message.strip())
    if not text:
        return Extraction()
    if intent_mod._limits(text)[:2] != (None, None):
        text = intent_mod._strip_budget(text)
    if is_location_only(text):  # "In Morocco", "pour le Maroc": a place, there is NO product in it
        return Extraction(reason="location only", requested=True)
    if any(p.search(text) for p in _DISCOVERY_RE):
        return Extraction(kind="discovery", verdict="discovery", confidence=0.9, reason="discovery request")
    wrapped = relevance.strip_wrappers(text)  # "Do research about X" / "what do you think of X" -> "X"
    wrapper_removed = wrapped != text
    text = wrapped
    if language in ("fr", "de", "es"):
        text = intent_mod._FILLER_I18N.sub(" ", text)
    toks, orig = _tokenize(text)
    toks, orig, requested = _strip_leads(toks, orig)
    requested = requested or wrapper_removed
    toks, orig, hints = _strip_places_and_noise(toks, orig)
    toks, orig = _trim_edges(toks, orig)
    toks, orig, again = _strip_leads(toks, orig)
    requested = requested or again
    if not toks or all(t in _GENERIC for t in toks):
        generic = bool(toks or hints or requested)
        return Extraction(kind="discovery" if generic else "empty", verdict="discovery" if generic else "empty",
                          confidence=0.8 if generic else 0.0, reason="no product named", requested=requested,
                          hints=hints)

    extra = {w for h in (history or []) if h.get("role") == "user"
             for w in _tokenize(str(h.get("content") or ""))[0]}
    corrected_from = None
    if language == "en" and fix_typos:
        toks, orig, corrected_from = _correct(toks, orig, extra)
    sig = _signals(toks)
    phrase = " ".join(toks)
    brands = list(dict.fromkeys(b for b in sig["brands"] if b))
    if not brands and sig["models"] and language in ("en", "fr", "de", "es", "ary", "ar"):
        for alt in relevance.query_brand(phrase)[:1]:  # "Keychron C2 Pro": a brand no list knows, named before a model
            brands.append(intent_mod.pretty(" ".join(alt)))
    vbrand, vmodel = sig["vehicle"]
    ex = Extraction(phrase=phrase, corrected_from=corrected_from, requested=requested, hints=hints)

    strong = bool(sig["cats"] or sig["brands"] or sig["models"] or sig["units"] or vbrand or vmodel
                  or sig["numbers"])
    rej = next((t for t in toks if t in _REJECT), None)
    if strong:
        ex.verdict, ex.confidence = "yes", 0.9
        if vbrand or vmodel or (sig["cats"] and sig["cats"][0] == "vehicles"):
            ex.kind, ex.category = "vehicle", "vehicles"
            if vbrand and vbrand not in brands:
                brands.append(vbrand)
        else:
            ex.kind = "model" if sig["models"] else "brand" if sig["brands"] else "category"
            ex.category = sig["cats"][0] if sig["cats"] else ("electronics" if sig["models"] else None)
        ex.reason = f"{ex.kind} signal"
    elif rej and not (sig["weak"] and len(toks) >= 2 and _REJECT[rej] == "person"):  # "men watch" is a product
        ex.verdict, ex.kind, ex.rejected, ex.confidence = "no", _REJECT[rej], rej, 0.9
        ex.reason = f"'{rej}' is not a product"
    elif sig["weak"] and (len(toks) >= 2 or requested):
        ex.verdict, ex.kind, ex.confidence, ex.reason = "yes", "category", 0.6, "ambiguous noun with context"
        ex.category = next((intent_mod._AMBIGUOUS[t] for t in toks if t in intent_mod._AMBIGUOUS), None)
    elif len(toks) >= 2:
        ex.verdict, ex.kind, ex.confidence, ex.reason = "uncertain", "named", 0.5, "unknown multi-word name"
    else:
        ex.verdict, ex.kind, ex.confidence, ex.reason = "uncertain", "unknown", 0.3, "unknown single word"
        ex.single = True
    ex.brands = brands
    if ex.verdict in ("yes", "uncertain"):
        ex.title = _title(phrase, ex.kind, sig, " ".join(orig))
    return ex


# ------------------------------------------------------------------ the chat-turn decision
def analyze(message: str, language: str = "en", history: list[dict] | None = None,
            fix_typos: bool = True) -> Analysis:
    """research | clarify | discover | none for one chat message (see module docstring)."""
    ex = extract_product(message, history, language, fix_typos)
    if ex.verdict == "discovery":
        return Analysis("discover", ex)
    if ex.verdict == "yes":
        return Analysis("research", ex)
    if ex.verdict not in ("no", "uncertain"):
        return Analysis("none", ex)
    sig = intent_mod.Signals(message)
    asked = ex.requested or sig.shop_verb or intent_mod.looks_like_product(message, ex.phrase, language)
    if not asked:
        return Analysis("none", ex)
    if ex.verdict == "no":
        return Analysis("clarify", ex)
    # uncertain: a named thing (2+ words, a digit, a capitalised name) is offered; one bare unknown word is asked
    words = message.split()
    capitalised = any(w[:1].isupper() for w in words[1:]) and not message.isupper()
    if not ex.single or ex.requested or re.search(r"\d", ex.phrase) or capitalised:
        return Analysis("research", ex)
    return Analysis("clarify", ex)


# ------------------------------------------------------------------ replies
_DISCOVER_CATEGORIES = ["Phones", "Laptops", "Headphones", "Shoes", "Home appliances", "Beauty"]
_DISCOVER_TEXTS = {
    "en": ["Happy to help you discover something good! What kind of product are you after? Pick a category below "
           "or just tell me what you have in mind.",
           "Let's find you something great. Which category should I look at first?",
           "Good idea to browse! Tell me a category (or a budget) and I'll look for the best-rated options."],
    "fr": ["Avec plaisir ! Quel type de produit vous intéresse ? Choisissez une catégorie ci-dessous ou dites-moi "
           "ce que vous avez en tête.",
           "Cherchons quelque chose de bien. Quelle catégorie voulez-vous voir en premier ?"],
}
_DISCOVER_WITH_COUNTRY = {
    "en": ["Happy to help! What are you in the mood for? Pick a category and I'll look for the best-rated, "
           "well-priced options for you in {country}.",
           "Let's find you something great in {country}. Which category should I look at first?"],
    "fr": ["Avec plaisir ! Quelle catégorie vous intéresse ? Je cherche les meilleures offres pour vous ({country})."],
}
_PERSON_REPLIES = {
    "girl": ("a girl", ["Gift for a girl", "Girls' shoes", "Girls' clothes", "Toys for girls"]),
    "boy": ("a boy", ["Gift for a boy", "Boys' shoes", "Boys' clothes", "Toys for boys"]),
    "woman": ("a woman", ["Gift for a woman", "Women's perfume", "Women's shoes", "Women's watches"]),
    "man": ("a man", ["Gift for a man", "Men's watches", "Men's shoes", "Men's perfume"]),
    "kid": ("a kid", ["Gift for a kid", "Kids' shoes", "Kids' bikes", "Toys for kids"]),
    "baby": ("a baby", ["Baby stroller", "Baby toys", "Baby clothes", "Diapers"]),
}
_PERSON_GROUP = {
    **dict.fromkeys(("girl", "girls", "fille", "filles", "ninas", "بنات", "بنت"), "girl"),
    **dict.fromkeys(("boy", "boys", "garcon", "garcons", "ninos", "اولاد", "ولد"), "boy"),
    **dict.fromkeys(("woman", "women", "lady", "ladies", "femme", "femmes", "frauen", "mujeres", "نساء"), "woman"),
    **dict.fromkeys(("man", "men", "guy", "guys", "homme", "hommes", "manner", "hombres", "رجال"), "man"),
    **dict.fromkeys(("kid", "kids", "child", "children", "enfant", "enfants", "kinder", "toddler", "toddlers",
                     "teen", "teens", "teenager", "teenagers", "اطفال", "طفل"), "kid"),
    **dict.fromkeys(("baby", "babies", "bebe"), "baby"),
}


def discovery_replies(language: str = "en", country: str | None = None,
                      history: list[dict] | None = None) -> tuple[str, list[str]]:
    """(text, quick replies) for "latest and best products" / "what should I buy": ask for a category."""
    from app.core import writer

    lang = language if language in _DISCOVER_TEXTS else "en"
    options = list(_DISCOVER_TEXTS[lang])
    if country:
        options = [t.format(country=country) for t in _DISCOVER_WITH_COUNTRY.get(lang, _DISCOVER_WITH_COUNTRY["en"])
                   ] + options
    return writer.pick_variant(options, history), list(_DISCOVER_CATEGORIES)


def clarify_reply(ex: Extraction, language: str = "en", history: list[dict] | None = None) -> tuple[str, list[str]]:
    """The answer to a message that is not (clearly) a product: a clarification plus quick replies that are valid
    product requests themselves."""
    from app.core import writer

    word = (ex.rejected or ex.phrase or "that")
    shown = word[:1].upper() + word[1:]
    fr = language == "fr"
    if ex.verdict == "no" and ex.kind == "person":
        key = _PERSON_GROUP.get(ex.rejected or "")
        if key:
            who, quick = _PERSON_REPLIES[key]
            if fr:
                return (f"**{shown}** n'est pas un produit que je peux chercher. Cherchez-vous un cadeau, des "
                        "vêtements ou des jouets ? Dites-moi ce que vous voulez acheter.", quick)
            return writer.pick_variant([
                f"**{shown}** isn't a product I can search for. Are you after a gift, clothes or toys for "
                f"{who}? Tell me what you'd like to buy.",
                f"I can't search for **{word}** themselves, but I can find gifts and products for {who}. "
                "What would you like?"], history), quick
        return (f"**{shown}** isn't a product I can search for. Looking for a gift for them? Tell me what you'd "
                "like to buy.", [f"Gift for my {word}", "Perfume", "Watches", "Handbags"])
    if ex.verdict == "no" and ex.kind == "media":
        return (f"I only search for physical products to buy, not {word}. Looking for a console, a speaker or "
                "headphones instead? Tell me what you'd like to buy.",
                ["Gaming consoles", "Headphones", "Speakers", "Gift ideas"])
    if ex.verdict == "no" and ex.kind == "realestate":
        return (f"I can't search for {word}: I help you find and compare products. Furnishing a place? I can look "
                "for furniture or home appliances.", ["Furniture", "Home appliances", "Mattresses", "Lamps"])
    if ex.verdict == "no":
        return (f"**{shown}** isn't a product I can search for. I find and compare physical products, so tell me "
                "what you'd like to buy: a product name, a category or a budget.", list(_DISCOVER_CATEGORIES))
    what = ex.phrase or "that"  # one unknown word
    return (f"I'm not sure **{what}** is something I can shop for. What exactly are you looking for? A product "
            "name, brand or model works best, e.g. “running shoes” or “iPhone 15”.",
            [f"Search for {what}", *_DISCOVER_CATEGORIES[:3]])


# ------------------------------------------------------------------ same product? (no repeated research)
_DROP_WHEN_MODEL = {"gpu", "gpus", "cpu", "cpus", "phone", "smartphone", "graphics", "card", "processor"}


def identity_tokens(query: str) -> list[str]:
    toks = [relevance.WORD_GROUP.get(t, t) for t in relevance.content_tokens(query)
            if t not in _NOISE and t not in _HINT_WORDS]
    if any(re.search(r"\d", t) for t in toks):
        toks = [t for t in toks if t not in _DROP_WHEN_MODEL]
    return sorted(set(toks))


def same_product(a: str, b: str) -> bool:
    """Typo / synonym tolerant: same model tokens and content words ("gtx 1060 ti gpu" == "GTX 1060 Ti")."""
    ta, tb = identity_tokens(a), identity_tokens(b)
    if not ta or len(ta) != len(tb):
        return False
    rest = list(tb)
    for t in ta:
        match = next((u for u in rest if u == t or (not re.search(r"\d", t + u) and len(t) >= 5
                                                    and difflib.SequenceMatcher(None, t, u).ratio() >= 0.86)), None)
        if match is None:
            return False
        rest.remove(match)
    return True


_REFRESH = re.compile(r"^\W*(?:refresh(?:\s+(?:the\s+)?results?)?|search\s+again|redo\s+(?:the\s+)?search|"
                      r"update\s+(?:the\s+)?results?)\W*$", re.IGNORECASE)


def is_refresh_request(message: str) -> bool:
    return bool(_REFRESH.match(message.strip()))


# ------------------------------------------------------------------ places: a location is a CONSTRAINT, never a product
# "In Morocco", "available in Casablanca", "do you ship to Germany", "pour le Maroc", "fi lmaghrib".
# `is_location_only(message)` -> the place when the message names nothing else; `extract_location(message)` -> the
# place named inside a product request; `strip_location(message)` -> the message without the place wording.
_PLACE_INDEX: dict[tuple[str, ...], tuple[str | None, str | None, str]] = {}  # tokens -> (iso, city, display)


def _place(iso: str | None, display: str, *names: str, city: bool = False) -> None:
    for n in (display.lower(), *names):
        key = tuple(_PLACE_TOKEN.findall(n.lower().replace("’", "'")))
        if key:
            _PLACE_INDEX[key] = (iso, display if city else None, display)


_PLACE_TOKEN = re.compile(r"[^\W_][\w'’+\-]*", re.UNICODE)

for _iso, _disp, _names in (
    ("MA", "Morocco", "maroc marruecos marokko morroco marocco المغرب بالمغرب للمغرب lmaghrib lmaghreb lmghrib "
                      "elmaghrib maghrib morrocco"),
    ("DZ", "Algeria", "algerie algérie argelia الجزائر dzayer algerien"),
    ("TN", "Tunisia", "tunisie tunez تونس"),
    ("EG", "Egypt", "egypte egipto مصر ägypten"),
    ("LY", "Libya", "libye libia ليبيا"),
    ("MR", "Mauritania", "mauritanie موريتانيا"),
    ("SN", "Senegal", "sénégal senegal"),
    ("NG", "Nigeria", ""), ("GH", "Ghana", ""), ("KE", "Kenya", ""), ("ZA", "South Africa", ""),
    ("DE", "Germany", "deutschland allemagne alemania alemanha"),
    ("FR", "France", "francia frankreich"),
    ("ES", "Spain", "espagne espana españa spanien"),
    ("IT", "Italy", "italie italia italien"),
    ("PT", "Portugal", ""),
    ("BE", "Belgium", "belgique belgica belgien"),
    ("NL", "the Netherlands", "netherlands holland hollande niederlande"),
    ("AT", "Austria", "autriche osterreich österreich"),
    ("CH", "Switzerland", "suisse schweiz suiza"),
    ("SE", "Sweden", "suede schweden"), ("NO", "Norway", ""), ("DK", "Denmark", ""), ("FI", "Finland", ""),
    ("PL", "Poland", "pologne polen"), ("IE", "Ireland", ""), ("GR", "Greece", ""),
    ("TR", "Turkey", "turquie turkei türkei turkiye"),
    ("GB", "the UK", "uk britain united kingdom england great britain"),
    ("US", "the US", "usa united states america u.s.a"),
    ("CA", "Canada", "kanada"), ("MX", "Mexico", ""), ("BR", "Brazil", "brasil"), ("AR", "Argentina", ""),
    ("IN", "India", "inde indien"), ("JP", "Japan", "japon"), ("CN", "China", "chine"),
    ("AU", "Australia", "australie"), ("SG", "Singapore", ""),
    ("AE", "the UAE", "uae emirates united arab emirates"),
    ("SA", "Saudi Arabia", "ksa"), ("QA", "Qatar", ""), ("KW", "Kuwait", ""),
):
    _place(_iso, _disp, *_names.split())
_place("GB", "the UK", "united kingdom", "great britain")
_place("US", "the US", "united states", "united states of america")
_place("AE", "the UAE", "united arab emirates")
_place("SA", "Saudi Arabia", "saudi arabia")
_place("ZA", "South Africa", "south africa")
_place("NL", "the Netherlands", "the netherlands")
for _iso, _cities in {
    "MA": "Casablanca|casa|الدارالبيضاء|الدار البيضاء;Rabat|الرباط;Marrakech|marrakesh|مراكش;Tangier|tanger|طنجة;"
          "Tetouan|tétouan;Agadir|اكادير|أكادير;Fes|fez|فاس;Meknes|meknès;Oujda;Kenitra|kénitra;Mohammedia;Nador;"
          "Laayoune;Dakhla;"
          "Essaouira;Settat;Khouribga;Taza;Berrechid;Sale|salé;Ouarzazate;Errachidia;Larache;Tiznit;El Jadida;"
          "Beni Mellal;Al Hoceima;Sidi Kacem;Ben Guerir;El Kelaa;Safi",
    "FR": "Paris;Lyon;Marseille",
    "DE": "Berlin;Munich|münchen|muenchen;Hamburg;Frankfurt;Cologne|köln",
    "GB": "London", "ES": "Madrid;Barcelona", "IT": "Rome|roma;Milan|milano", "PT": "Lisbon|lisboa",
    "BE": "Brussels|bruxelles", "NL": "Amsterdam", "AT": "Vienna|wien", "CH": "Zurich;Geneva|genève",
    "EG": "Cairo|le caire", "TN": "Tunis", "DZ": "Algiers|alger", "SA": "Riyadh;Jeddah", "TR": "Istanbul",
    "AE": "Dubai;Abu Dhabi", "US": "New York",
}.items():
    for _entry in _cities.split(";"):
        _first, *_alts = _entry.split("|")
        _place(_iso, _first, *_alts, city=True)
# words that are also ordinary words: a place only right after a location preposition
_PLACE_NEEDS_PREP = {("safi",), ("us",), ("america",), ("england",), ("sale",), ("casa",), ("turkey",), ("rome",)}
_LOC_PREPS = {"in", "from", "at", "near", "to", "for", "au", "aux", "en", "à", "dans", "chez", "pour", "fi", "f", "l",
              "ila", "mn", "men", "bei", "aus", "nach", "available", "sold", "based", "within", "inside", "around",
              "nearby", "de", "du", "في", "ب", "ل", "dyal", "dial", "ship", "shipping", "ships", "deliver",
              "delivered", "delivery", "livraison", "livrer", "vers", "desde", "para", "hacia", "closest", "nearest"}
_LOC_WORDS = _LOC_PREPS | set("""
the a an my our your their its it they them there here this that these those one ones and or but then so also only just
please pls plz thanks thank you do does did can could would will should is are am be been im i'm i we me us my
live lives living located based ship shipping ships shipped deliver delivers delivered delivering delivery sold sale
available availability avail stock stores store shop shops offers offer prices price items item products product
local locally country city town region area what whats what's about how any anywhere somewhere let's lets go
want need wanna get buy find search look looking show give see check yes ok okay
le la les l' un une des est il elle vous tu on disponible dispo livrez expediez expédiez vendu ou et je j' veux
wach wash kayn kayna kaynin 3ndkom tweslo twsl tsift tsiftou w b d dyal dial bghit bghina mazal chi
el los las lo para hay tienen envian envían
ich wir sie ihr der die das ein eine und oder gibt es
""".split())
_LOC_WORDS -= {"it's"}
_LOC_WORDS |= {"من", "الى", "إلى", "هل", "يوجد", "متوفر", "متاح", "توصيل", "في"}


@dataclass
class PlaceHit:
    start: int  # char span of the place (and the location wrapper words right before it) in the message
    end: int
    place_start: int
    place_end: int
    iso: str | None
    city: str | None
    display: str


def _spans(text: str) -> list[tuple[int, int, str]]:
    return [(m.start(), m.end(), m.group(0).strip("'-+").lower().replace("’", "'"))
            for m in _PLACE_TOKEN.finditer(text)]


def _find_places(text: str) -> tuple[list[tuple[int, int, str]], list[PlaceHit]]:
    toks = _spans(text)
    hits: list[PlaceHit] = []
    i = 0
    while i < len(toks):
        found = None
        for size in (4, 3, 2, 1):
            key = tuple(t[2] for t in toks[i:i + size])
            if len(key) == size and key in _PLACE_INDEX:
                found = (size, key)
                break
        if not found:
            i += 1
            continue
        size, key = found
        if key in _PLACE_NEEDS_PREP and not (i and toks[i - 1][2] in _LOC_PREPS):
            i += 1
            continue
        iso, city, display = _PLACE_INDEX[key]
        j = i
        while j > 0 and toks[j - 1][2] in _LOC_WORDS and (toks[j - 1][2] in _LOC_PREPS or j - 1 < i):
            j -= 1
        # only the wrapper words directly in front (up to 4): "do you ship to", "available in", "pour le"
        j = max(j, i - 4)
        hits.append(PlaceHit(toks[j][0], toks[i + size - 1][1], toks[i][0], toks[i + size - 1][1], iso, city, display))
        i += size
    return toks, hits


def _location_of(hits: list[PlaceHit]) -> dict | None:
    if not hits:
        return None
    city = next((h.city for h in hits if h.city), None)
    iso = next((h.iso for h in hits if h.iso), None)
    country = next((h.display for h in hits if not h.city), None)
    if city and country:
        text = f"{city}, {country}"
    else:
        text = city or country or ""
    return {"country": iso, "city": city, "text": text}


def extract_location(message: str) -> dict | None:
    """The place named in a message ({country: ISO, city, text}) or None. A bare place word counts only after a
    location preposition or at the very end ("Dacia Logan Morocco"): "us" / "safi" need the preposition."""
    if not message or not message.strip():
        return None
    toks, hits = _find_places(message)
    keep = []
    for h in hits:
        in_front = message[h.start:h.place_start].strip()
        at_end = not message[h.place_end:].strip(" .!?,;")
        if in_front or at_end or h.place_start == h.start:
            keep.append(h)
    return _location_of(keep)


def is_location_only(message: str) -> dict | None:
    """The place ({country, city, text}) when the message is nothing but a location phrase ("In Morocco", "from
    Casablanca", "do you ship to Morocco?", "pour le Maroc"); None as soon as any other word (a product) is in it."""
    if not message or not message.strip():
        return None
    toks, hits = _find_places(message)
    if not hits:
        return None
    covered = [False] * len(toks)
    for k, (s, _e, word) in enumerate(toks):
        if any(h.place_start <= s < h.place_end for h in hits) or word in _LOC_WORDS:
            covered[k] = True
    if not all(covered):
        return None
    return _location_of(hits)


def strip_location(message: str) -> str:
    """The message without its place wording ("iphone 15 case in Morocco" -> "iphone 15 case")."""
    toks, hits = _find_places(message)
    if not hits:
        return message
    out = message
    for h in sorted(hits, key=lambda h: h.start, reverse=True):
        out = out[:h.start] + " " + out[h.end:]
    return re.sub(r"\s+", " ", out).strip(" ,.;:!?-")
