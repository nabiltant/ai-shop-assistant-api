"""Follow-ups about the conversation's previous research (rule-based; the LLM path returns the same shapes).

  - refinements -> a NEW research offer built from the previous intent ("cheaper options", "under 30 euro",
    "other brands", "not Sony", "from Camelbak", "with a bite valve", "2L", "in black", "more options")
  - questions about the results -> answered from the stored results, no new research ("which one is best",
    "compare top 2", "what's the cheapest", "tell me more about the second one", "is it waterproof", ...)
  - "track price" -> chat reply with a track action for the referenced / top product
A brand-new product is NOT a follow-up: detect() returns None and the normal classifier runs.

Reply text is white-label (never names a store) and uses **bold** for product names and prices.
"""

import math
import re

from app.core import budget, fx
from app.core import intent as intent_mod
from app.core import lang as lang_mod
from app.core.context import ConversationContext, ResultItem
from app.core.ranking import delivery_days, is_solid, is_unrated, money, much_cheaper
from app.core.schemas import FollowUp, Intent

# ------------------------------------------------------------------ references ("the second one", "#2", "top 2")
_ORD = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4, "fifth": 5,
        "5th": 5, "sixth": 6, "6th": 6}
_NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
_REF_ORD = re.compile(r"\b(first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th|sixth|6th|last)\b", re.I)
_REF_HASH = re.compile(r"(?:#|\b(?:number|no\.?|nr\.?|option|pick|product|item|rank)\s*#?)\s*(\d)\b", re.I)
_REF_TOP = re.compile(r"\b(?:top|first|best)\s+(\d|two|three|four|five)\b", re.I)
_BARE_REF = re.compile(r"^\W*(?:and\s+|what\s+about\s+|how\s+about\s+)?(?:the\s+)?"
                       r"(?:#\s*\d|\d(?:st|nd|rd|th)|first|second|third|fourth|fifth|last)(?:\s+one)?\W*$", re.I)


def _refs(text: str, n_results: int) -> list[int]:
    out: list[int] = []
    m = _REF_TOP.search(text)
    if m:
        k = int(m.group(1)) if m.group(1).isdigit() else _NUM[m.group(1).lower()]
        out = list(range(1, k + 1))
    for m in _REF_ORD.finditer(text):
        w = m.group(1).lower()
        n = n_results if w == "last" else _ORD[w]
        if n not in out:
            out.append(n)
    for m in _REF_HASH.finditer(text):
        n = int(m.group(1))
        if n not in out:
            out.append(n)
    # "compare 1 and 3"
    for m in re.finditer(r"\b(\d)\s*(?:and|&|or|vs\.?|versus|,|/)\s*(\d)\b", text):
        for g in m.groups():
            if int(g) not in out:
                out.append(int(g))
    return [n for n in out if 1 <= n <= max(n_results, 1)]


# Once results exist the rules answer (the model never sees shop text), and they read English. Short, whole-message
# follow-ups in the app's other languages are put into the English the rules know.
_FOREIGN = [(re.compile(rf"\W*(?:{words})\W*", re.IGNORECASE), english) for english, words in (
    ("which is best?",
     r"(?:chno|chnou|achno|ashno|ach?men|ina)(?:\s+(?:howa|hiya))?\s+(?:a7sen|hsen|afdal)(?:\s+(?:wahed|we7da|wahda))?"
     r"|(?:chkoun|chno)\s+li\s+(?:a7sen|hsen)"
     r"|(?:lequel|laquelle)\s+est\s+(?:le|la)\s+(?:meilleure?|mieux)|c'?est\s+quoi\s+le\s+meilleur"
     r"|(?:le\s+)?quel\s+est\s+le\s+meilleur"
     r"|(?:ما\s+هو\s+|ما\s+|أيهم\s+|ايهم\s+|أيها\s+|شنو\s+|اشنو\s+|شكون\s+)(?:هو\s+)?(?:ال)?(?:أفضل|افضل|أحسن|احسن)"
     r"|welche[rs]?\s+ist\s+(?:am\s+besten|der\s+beste)|cu[aá]l\s+es\s+(?:el\s+)?mejor"),
    ("cheaper",
     r"(?:(?:bghit|bghina|3tini|werini)\s+)?(?:(?:chi\s+)?(?:haja\s+)?)?(?:rkhes|arkhas|rkhass)(?:\s+(?:men|mn)\s+hadchi)?"
     r"|(?:(?:je\s+veux|des|un|une|quelque\s+chose\s+de)\s+)*(?:moins\s+chers?|moins\s+ch[eè]res?)"
     r"|(?:(?:أريد|اريد|بغيت|عطيني)\s+)?(?:شي\s+حاجة\s+)?(?:أرخص|ارخص|رخص)"
     r"|g[uü]nstiger|billiger|m[aá]s\s+barato"),
    ("compare top 2",
     r"(?:9aren|qaren)\s+(?:bin|bine)?\s*(?:lwlin|louwlin|jouj)(?:\s+lwlin)?"
     r"|compare[rz]?\s+les\s+(?:deux|2)(?:\s+premiers)?|قارن(?:\s+بين)?(?:\s+(?:الأول\s+والثاني|الاثنين|أول\s+اثنين))?"),
)]


def in_english(message: str) -> str:
    return next((english for rx, english in _FOREIGN if rx.fullmatch(message)), message)


# ------------------------------------------------------------------ questions about the results
_COMPARE = re.compile(r"\b(compare|comparison|vs\.?|versus|difference|differences|side[ -]by[ -]side)\b", re.I)
_CHEAPER = re.compile(r"\b(cheaper|less\s+expensive|lower\s+price[sd]?|more\s+affordable|lower\s+budget|"
                      r"budget\s+(options?|ones?|alternatives?|picks?)|too\s+expensive|too\s+pricey|"
                      r"cheap\s+(ones?|options?|alternatives?)|moins\s+ch[eè]re?s?|a?rkhes|günstiger|billiger|"
                      r"más\s+barat[oa]s?|[أا]رخص)\b", re.I)
_CHEAPEST = re.compile(r"\b(cheapest|lowest[- ]priced?|least\s+expensive|most\s+affordable|lowest\s+cost)\b", re.I)
_TOP_RATED = re.compile(r"\b((best|highest|top)[- ]rated|best\s+reviews?|(?:most|more)\s+reviews?|highest\s+rating|"
                        r"best\s+rating|most\s+popular)\b", re.I)
_MOST_REVIEWS = re.compile(r"\b(most|more)\s+(reviews?|reviewed|ratings)\b", re.I)
_FASTEST = re.compile(r"\b(fastest|quickest|soonest|earliest)\b|\bdeliver(?:ed|s|y)?\s+(first|soonest|fastest)\b",
                      re.I)
_BEST = re.compile(
    r"\b(which|what)\b[^?]*\b(best|recommend|recommended|choose|pick|go\s+for|buy|get|better|worth)\b"
    r"|\b(your|the)\s+(top\s+)?(pick|recommendation|choice|favou?rite)\b"
    r"|^\W*which\s+(one|1)\W*$|\bbest\s+(one|option|choice|pick)\b|^\W*best\W*$"
    r"|\b(is|are)\s+(it|they|this|that|these|those)\s+(any\s+good|worth)\b"
    r"|\b(do|would|what)\s+you\s+(recommend|suggest)\b|\bshould\s+i\s+(buy|get|choose|pick|go\s+for)\b"
    r"|\bwhich\s+is\s+(the\s+)?best\b",
    re.I,
)
_WORTH = re.compile(r"\b(worth\s+it|worth\s+(buying|the\s+money)|any\s+good|good\s+(choice|option|deal|value|buy))\b",
                    re.I)
_ONLY_RATED = re.compile(r"\b(only|just)\b[^.?!]*\b(rated|reviewed|ratings?|reviews?)\b|"
                         r"\b(rated|reviewed)\s+(products?|ones|items|options)\b|\bwith\s+(ratings?|reviews?)\b",
                         re.I)
# criticism / doubt about the assistant's own answer ("not logical", "why do you recommend", "that's wrong")
_FEEDBACK = re.compile(
    r"\b(not|isn'?t|aren'?t|never|no)\s+(very\s+|so\s+|at\s+all\s+)?(logical|logic|right|correct|true|"
    r"sensible|reasonable|fair|good\s+(choice|answer|pick|recommendation))\b|\billogical\b|\bunreasonable\b"
    r"|\b(makes?|made|make)\s+no\s+sense\b|\b(doesn'?t|does\s+not|don'?t|do\s+not|didn'?t)\s+make\s+(any\s+)?sense\b"
    r"|\bno\s+sense\b|\bnonsense\b|\bridiculous\b|\b(stupid|dumb|silly|bad|terrible|awful|poor)\s+"
    r"(choice|answer|pick|recommendation|comparison|verdict|logic|suggestion)\b"
    r"|\b(that'?s|that\s+is|this\s+is|it'?s|it\s+is|you\s+are|you'?re|you\s+r|u\s+r|you\s+were|you\s+got\s+it|"
    r"answer\s+is)\s+(totally\s+|completely\s+|so\s+|just\s+)?(wrong|incorrect|mistaken|false|nonsense)\b"
    r"|\bwrong\s+(answer|choice|pick|product|one|recommendation|comparison)\b|\byou\s+(made\s+a\s+mistake|"
    r"got\s+it\s+wrong|are\s+wrong|were\s+wrong)\b"
    r"|\bwhy\s+(do\s+|did\s+|would\s+|are\s+|were\s+)?(you|u)\s+(recommend|recommended|pick|picked|choose|chose|"
    r"suggest|suggested|put|rank|ranked|crown|crowned|say|said|prefer|select|selected|think|favou?r)\b"
    r"|\bwhy\s+(is\s+|was\s+)?(this|that|it|the\s+(first|second|third|top|winner|\w+\s+one)|#?\s*\d)\s*(one\s+)?"
    r"(the\s+|a\s+)?(best|better|top|first|ranked|recommended|winner|chosen|number\s+(1|one))\b"
    r"|\bwhy\s+(this|that|the\s+(first|second|third))\s+one\b|\bwhy\s+(the\s+)?best\s+(choice|pick|option|one)\b"
    r"|\bhow\s+(come|is\s+(it|this|that))\s+[^?]*\b(best|better|winner|recommended)\b"
    r"|\b(has|have|had|with|got|having)\s+no\s+(rating|ratings|review|reviews|stars|feedback)\b"
    r"|\bwithout\s+(any\s+)?(rating|ratings|review|reviews)\b|\bno\s+(rating|ratings)\s+(and|or|&)\s+(reviews?)\b"
    r"|\b(not|never)\s+(rated|reviewed)\b"
    # French
    r"|\bpas\s+(logique|normal|coh[ée]rent)\b|\bn'?a\s+pas\s+de\s+sens\b|\bn'?importe\s+quoi\b|\bc'?est\s+(faux|"
    r"nul|bizarre)\b|\btu\s+(te\s+trompes|as\s+tort)\b|\bpourquoi\s+(tu|vous)\s+(recommandes?|recommandez|"
    r"choisis|choisissez|proposes?|conseilles?)\b|\bsans\s+(note|avis)\b|\baucun\s+avis\b"
    # Darija / Arabic
    r"|\b(machi|mashi)\s+(m3?qoul|ma3?qoul|logique)\b|\bma\s*(m3?qoul|3qoul|ma3?qoul)\w*\b|\bghalt\b|\bghalat\b|"
    r"\b3lach\s+(katnsa7|tnsa7|nsa7t|khtart|ikhtart)\b|\bbla\s+(note|avis|rating|reviews?)\b"
    r"|غير\s*منطقي|غلط|خطأ|لماذا\s+(ترشح|اخترت|تنصح)",
    re.I)
_TRACK = re.compile(r"^\W*track\b|\b(track|watch|monitor|follow)\s+(the\s+|its\s+|this\s+|that\s+)?(price|it|them|"
                    r"one|product|this|that)\b|\bprice\s+(alert|drop\s+alert|tracking)\b|\balert\s+me\b|"
                    r"\bnotify\s+me\b|\blet\s+me\s+know\s+when\b", re.I)
_STOCK = re.compile(r"\b(in\s+stock|available|availability|sold\s+out|out\s+of\s+stock)\b", re.I)
_DELIVERY = re.compile(r"\b(deliver(y|ed)?|shipping|ship|ships|arrive|arrives|arrival)\b", re.I)
_PRICE_Q = re.compile(r"\b(how\s+much|what'?s\s+the\s+price|what\s+does\s+(it|that|this)\s+cost|price\s+of|"
                      r"cost)\b|^\W*(the\s+)?price\W*$", re.I)
_DETAIL = re.compile(r"\b(tell\s+me\s+(more\s+)?about|more\s+(info|information|details)|details|specs|"
                     r"what\s+about|how\s+about|describe|info\s+on)\b", re.I)
_FEATURE_Q = re.compile(
    r"^\W*(?:and\s+)?(is|are|does|do|has|have|can|will|would)\s+(?:the\s+)?"
    r"(it|they|this|that|these|those|one|ones|(?:\w+\s+)?one|#\s*\d|\w+)\b\s*(?P<rest>.*)$", re.I)
_WHAT_FEATURE = re.compile(
    r"\b(?:what(?:'s|\s+is|\s+are)?(?:\s+the)?|how)\s+(?P<f>size|capacity|volume|weight|dimensions?|material|"
    r"colou?rs?|battery(?:\s+life)?|warranty|heavy|big|large|long|wide|tall|much\s+does\s+it\s+weigh|"
    r"power|wattage|resolution|storage|memory|screen\s+size)\b", re.I)
_WHICH_HAS = re.compile(r"^\W*(?:and\s+)?which\s+(?:one|ones|of\s+them|of\s+these|\w+)?\s*"
                        r"(?:has|have|is|are|comes?\s+with|supports?|includes?)\s+(?:an?\s+|the\s+)?"
                        r"(?P<f>[^?.!]+)", re.I)
_FEATURE_SYNONYMS: dict[str, list[str]] = {
    "size": ["size", "dimension", "capacity", "volume", "liter", "litre", "inch", "cm", "mm"],
    "capacity": ["capacity", "volume", "liter", "litre", " l", "ml", "mah", "gb", "tb"],
    "volume": ["volume", "capacity", "liter", "litre", "ml"],
    "weight": ["weight", "weighs", "kg", " g"], "heavy": ["weight", "kg"], "much does it weigh": ["weight"],
    "big": ["size", "dimension", "capacity", "volume"], "large": ["size", "dimension", "capacity"],
    "long": ["length", "dimension", "size"], "wide": ["width", "dimension"], "tall": ["height", "dimension"],
    "dimension": ["dimension", "size"], "dimensions": ["dimension", "size"],
    "color": ["color", "colour"], "colors": ["color", "colour"], "colour": ["color", "colour"],
    "colours": ["color", "colour"], "battery": ["battery"], "battery life": ["battery"],
    "warranty": ["warranty", "guarantee"], "material": ["material", "fabric"], "power": ["power", "watt", "w"],
    "wattage": ["watt", "power"], "storage": ["storage", "gb", "tb"], "memory": ["memory", "ram"],
    "resolution": ["resolution"], "screen size": ["screen", "display", "inch"],
    "waterproof": ["waterproof", "water resistant", "water-resistant", "ipx", "ip6", "ip5"],
    "wireless": ["wireless", "bluetooth"], "bpa free": ["bpa"], "bpa-free": ["bpa"],
}
_STOP = {"it", "they", "this", "that", "these", "those", "one", "ones", "the", "a", "an", "any", "have", "has",
         "is", "are", "does", "do", "come", "comes", "with", "of", "and", "also", "really", "very", "please",
         "good", "for", "in", "on", "to", "be", "there", "first", "second", "third", "last", "top", "pick",
         "or", "not", "still", "too", "so", "both", "them", "its", "their", "support", "supports", "include",
         "includes", "work", "works", "fit", "fits", "got", "get"}

# ------------------------------------------------------------------ refinements
_BUDGET_WORDS = re.compile(r"\b(under|below|less than|max(imum)?|up to|budget|around|about|for|within)\b", re.I)
_OTHER_BRANDS = re.compile(r"\b(other|different|another)\s+brands?\b|\bno\s+name\b|\bbesides\s+(these|them)\b",
                           re.I)
_EXCLUDE = re.compile(r"\b(?:not|no|except|without|excluding|anything\s+but|other\s+than|but\s+not)\s+"
                      r"(?:from\s+|by\s+)?(?P<b>[A-Za-z][\w&'-]*(?:\s+[A-Z][\w&'-]*)?)", re.I)
_FROM_BRAND = re.compile(r"\b(?:from|by|made\s+by|brand)\s+(?P<b>[A-Za-z][\w&'-]*(?:\s+[A-Z][\w&'-]*)?)", re.I)
_BRAND_ONES = re.compile(r"\b(?P<b>[A-Za-z][\w&'-]+)\s+(?:ones|one|version|model|models)\b", re.I)
_MORE = re.compile(r"\b(more|other|different|new|alternative|similar)\s+(options?|results?|products?|ones|picks|"
                   r"choices|alternatives|suggestions)\b|\bshow\s+(me\s+)?more\b|\balternatives?\b|"
                   r"\bsomething\s+else\b|\bsearch\s+again\b|\btry\s+again\b|\bany\s+others?\b", re.I)
_PREMIUM = re.compile(r"\b(more\s+expensive|higher[- ]end|high[- ]end|premium|better\s+quality|top[- ]of[- ]the[- ]"
                      r"line|luxury|best\s+money\s+can\s+buy|no\s+budget)\b", re.I)
_WITH = re.compile(r"\b(?:with|that\s+has|that\s+have|which\s+has|including|has|having)\s+(?:an?\s+|the\s+|some\s+)?"
                   r"(?P<f>[\w][\w\s-]{1,40}?)(?=$|[?.!,;]|\s+(?:and|but|under|below|for|from|please|then|in)\b)",
                   re.I)
_WITHOUT = re.compile(r"\bwithout\s+(?:an?\s+|the\s+)?(?P<f>[\w][\w\s-]{1,30}?)(?=$|[?.!,;]|\s+(?:and|but)\b)", re.I)
_MEASURE = re.compile(r"\b(\d+(?:[.,]\d+)?)\s*(l|lt|liters?|litres?|ml|gb|tb|inch(?:es)?|in|\"|cm|mm|kg|w|watts?|"
                      r"mah|hz|tb)\b", re.I)
_COLORS = ["black", "white", "red", "blue", "green", "grey", "gray", "pink", "purple", "yellow", "orange",
           "silver", "gold", "beige", "brown", "navy", "rose gold", "olive", "khaki", "camo", "transparent"]
_COLOR = re.compile(r"\b(" + "|".join(_COLORS) + r")\b", re.I)
_CONDITION = re.compile(r"\b(original|genuine|authentic|refurbished|renewed|second[- ]hand|used|brand[- ]new|"
                        r"open[- ]box)\b|^\W*(new|neuf|used|occasion)\W*$", re.I)
_CONDITION_NAME = {"genuine": "original", "authentic": "original", "second hand": "used", "second-hand": "used",
                   "brand new": "new", "brand-new": "new", "neuf": "new", "occasion": "used", "renewed": "refurbished",
                   "open box": "refurbished", "open-box": "refurbished"}
_COMPARATIVE = {"bigger": "large", "larger": "large", "smaller": "compact", "lighter": "lightweight",
                "quieter": "quiet", "stronger": "durable", "sturdier": "durable", "longer": "long",
                "thinner": "slim", "slimmer": "slim", "faster": "fast", "warmer": "warm", "softer": "soft",
                "louder": "loud", "brighter": "bright", "wider": "wide"}
_COMPARATIVE_RE = re.compile(r"\b(" + "|".join(_COMPARATIVE) + r")\b", re.I)
_SHORT_FOLLOW = re.compile(r"^\W*(and|what\s+about|how\s+about|any|anything|maybe|or|but|ok(ay)?|then|also|"
                           r"same\s+but|preferably|ideally|only)\b", re.I)
_ONES_END = re.compile(r"\b(ones|versions?|models?|kind)\W*$", re.I)
_SHOP_START = re.compile(r"^\W*(?:(?:hi|hey|hello)\W+)?(?:i'?m\s+|i\s+am\s+)?(?:now\s+)?(looking\s+for|searching\s+for|"
                         r"shopping\s+for|find(?:\s+me)?|search(?:\s+for)?|show\s+me|get\s+me|buy|i\s+(?:also\s+)?"
                         r"(?:need|want)|i'?d\s+like|recommend(?:\s+me)?|suggest)\b", re.I)
_NOT_BRAND = {"the", "a", "an", "them", "these", "those", "there", "this", "that", "it", "list", "results", "above",
              "before", "earlier", "here", "you", "me", "trusted", "store", "stores", "other", "another", "any",
              "all", "same", "one", "ones", "brand", "brands", "too", "really", "sure", "bad", "expensive", "cheap",
              "now", "yet", "so", "more", "less", "much", "only", "just", "under", "over", "in", "at"}
_REFINE_VOCAB = {"cheaper", "options", "option", "ones", "one", "other", "brands", "brand", "more", "with", "from",
                 "by", "without", "not", "bigger", "smaller", "larger", "lighter", "and", "what", "about", "how",
                 "any", "something", "else", "alternatives", "alternative", "similar", "premium", "version",
                 "model", "models", "colour", "color", "size", "under", "below", "max", "then"}


def _words(text: str) -> set[str]:
    out: set[str] = set()
    for tok in re.findall(r"[a-z0-9][a-z0-9'-]*", text.lower()):
        out.update(intent_mod._singulars(tok))
    return out


def _product_nouns(text: str) -> set[str]:
    low = text.lower()
    nouns = {p for p in intent_mod._PHRASES if re.search(rf"\b{re.escape(p)}s?\b", low)}
    for tok in re.findall(r"[a-z0-9][a-z0-9'-]*", low):
        for s in intent_mod._singulars(tok):
            if s in intent_mod._CAT_LOOKUP:
                nouns.add(s)
                break
    return nouns


def _is_new_product(text: str, sig: intent_mod.Signals, base: Intent) -> bool:
    """A different product than the conversation's current one: normal classification, not a follow-up."""
    base_words = _words(base.query + " " + " ".join(base.must_have))
    nouns = _product_nouns(text)
    if any(not (_words(n) & base_words) for n in nouns):
        return True
    if any(m.lower() not in base.query.lower() for m in sig.models):
        return True
    m = _SHOP_START.match(text)
    if m:
        rest = intent_mod.normalize_query(intent_mod._strip_budget(text[m.end():]))
        rest = _FROM_BRAND.sub(" ", rest)
        content = [w for w in intent_mod._content_words(rest)
                   if w not in _REFINE_VOCAB and not _COLOR.fullmatch(w) and w.lower() not in intent_mod._BRAND_LOOKUP
                   and not _MEASURE.fullmatch(w) and w not in _COMPARATIVE]
        if content and not (_words(" ".join(content)) & base_words) and not _CHEAPER.search(text):
            return True
    return False


def _is_same_product_again(text: str, sig: intent_mod.Signals, base: Intent) -> bool:
    """The message just names the conversation's current product again (no budget / "cheaper" change)."""
    if sig.priced or _CHEAPER.search(text):
        return False
    from app.core import product_lexicon as lex

    try:
        ex = lex.extract_product(text)
        return ex.verdict == "yes" and bool(ex.phrase) and lex.same_product(ex.phrase, base.query)
    except Exception:  # noqa: BLE001
        return False


def _brand_name(raw: str) -> str | None:
    raw = raw.strip(" ?.!,'\"")
    words = raw.split()
    if not words or words[0].lower() in _NOT_BRAND:
        return None
    if len(words) > 1 and (words[1].lower() in _NOT_BRAND or not words[1][:1].isupper()):
        words = words[:1]
    name = " ".join(words)
    known = intent_mod._BRAND_LOOKUP.get(name.lower()) or intent_mod._BRAND_LOOKUP.get(words[0].lower())
    if known:
        return known
    if name.lower() in intent_mod._NON_PRODUCT or _COLOR.fullmatch(name) or re.search(r"\d", name):
        return None
    return name if any(c.isupper() for c in name) else name.capitalize()


def _clean_feature(f: str) -> str:
    words = [w for w in re.findall(r"[\w-]+", f.lower()) if w not in _STOP]
    return " ".join(words[:4]).strip()


def _nice_floor(v: float) -> float:
    if v < 20:
        return float(math.floor(v))
    if v < 100:
        return float(math.floor(v / 5) * 5)
    if v < 1000:
        return float(math.floor(v / 10) * 10)
    return float(math.floor(v / 50) * 50)


def cheaper_budget(ctx: ConversationContext, base: Intent) -> float | None:
    """A bit under the cheapest product shown (a stray one far below the others does not count). A limit already below
    that, or no result: a bit under the limit."""
    med = ctx.median_price()  # in the user's currency
    if med:
        user_cur = next((r.currency_user for r in ctx.results if r.price is not None), None)
        low = min(p for p in ctx.prices() if p >= med * 0.4)
        low = fx.convert(low, user_cur, base.currency) or low  # the budget is written in the intent's currency
        if not base.budget_max or low <= base.budget_max:
            return max(1.0, _nice_floor(low * 0.9))
    return max(1.0, _nice_floor(base.budget_max * 0.8)) if base.budget_max else None


def _refine(text: str, sig: intent_mod.Signals, base: Intent, ctx: ConversationContext) -> Intent | None:
    new = base.model_copy(deep=True)
    new.kind = "research"
    new.schedule = None
    changes: list[str] = []

    if _CHEAPER.search(text) and not sig.priced:
        new.budget_max = cheaper_budget(ctx, base)
        if new.budget_min and new.budget_max and new.budget_min >= new.budget_max:
            new.budget_min = None
        changes.append("cheaper")
    if sig.priced and (_BUDGET_WORDS.search(text) or sig.currency_code or sig.budget_min):
        same = not sig.currency_code or sig.currency_code == base.currency
        new.budget_min, new.budget_max = budget.merge((base.budget_min, base.budget_max) if same else (None, None),
                                                      (sig.budget_min, sig.budget))
        if sig.currency_code:
            new.currency = sig.currency_code
        changes.append("budget")
    if _PREMIUM.search(text) and not changes:
        new.budget_max = None
        if "premium" not in new.must_have:
            new.must_have.append("premium")
        changes.append("premium")

    if _OTHER_BRANDS.search(text):
        excluded = list(base.brands) or [r.brand for r in ctx.results[:3] if r.brand]
        new.exclude_brands = list(dict.fromkeys([*new.exclude_brands, *excluded]))
        new.brands = []
        changes.append("exclude")
    else:
        for m in _EXCLUDE.finditer(text):
            raw = m.group("b")
            brand = _brand_name(raw)
            is_brand = brand and (brand.lower() in intent_mod._BRAND_LOOKUP or any(
                (r.brand or "").lower() == brand.lower() for r in ctx.results) or raw[:1].isupper())
            if is_brand:
                new.exclude_brands = list(dict.fromkeys([*new.exclude_brands, brand]))
                new.brands = [b for b in new.brands if b.lower() != brand.lower()]
                changes.append("exclude")

    brands = [b for b in sig.brands if b.lower() not in {x.lower() for x in new.exclude_brands}]
    for pat in (_FROM_BRAND, _BRAND_ONES):
        for m in pat.finditer(text):
            b = _brand_name(m.group("b"))
            if b and b.lower() not in {x.lower() for x in [*brands, *new.exclude_brands]} and \
                    b.lower() not in _REFINE_VOCAB and not _COMPARATIVE_RE.fullmatch(b) and \
                    (pat is _FROM_BRAND or b.lower() in intent_mod._BRAND_LOOKUP
                     or any((r.brand or "").lower() == b.lower() for r in ctx.results)
                     or (m.group("b")[:1].isupper() and m.start("b") > 0 and text[:m.start("b")].strip())):
                brands.append(b)
    if brands and "exclude" not in changes:
        new.brands = list(dict.fromkeys(brands))
        changes.append("brands")

    must: list[str] = []
    for m in _MEASURE.finditer(text):
        unit = m.group(2).lower()
        unit = {"lt": "L", "liter": "L", "liters": "L", "litre": "L", "litres": "L", "l": "L", "\"": "inch",
                "in": "inch", "inches": "inch", "watt": "W", "watts": "W", "w": "W", "gb": "GB", "tb": "TB",
                "mah": "mAh", "hz": "Hz"}.get(unit, unit)
        must.append(f"{m.group(1).replace(',', '.')}{'' if unit in ('L', 'GB', 'TB', 'W') else ' '}{unit}".strip())
    must += [c.lower() for c in _COLOR.findall(text)]
    for m in _CONDITION.finditer(text):  # "original", "used", "refurbished", "brand new"
        cond = (m.group(1) or m.group(2)).lower()
        cond = _CONDITION_NAME.get(cond, cond)
        if cond not in must:
            must.append(cond)
    must += [_COMPARATIVE[c.lower()] for c in _COMPARATIVE_RE.findall(text)]
    for m in _WITH.finditer(text):
        f = _clean_feature(m.group("f"))
        if f and not _MEASURE.fullmatch(f) and f not in must:
            must.append(f)
    for m in _WITHOUT.finditer(text):
        f = _clean_feature(m.group("f"))
        if f and f.lower() not in {b.lower() for b in new.exclude_brands}:
            must.append(f"without {f}")

    if not must and not changes and not _MORE.search(text):
        # short follow-up with plain feature words: "any waterproof ones?", "insulated?", "and with straps"
        short = len(text.split()) <= 6 and (_SHORT_FOLLOW.match(text) or _ONES_END.search(text))
        if short and not intent_mod.chat_topic(text):
            q = intent_mod.normalize_query(text)
            words = [w for w in intent_mod._content_words(q) if w not in _REFINE_VOCAB and w not in _STOP]
            if words:
                must.append(" ".join(words[:3]))

    if must:
        new.must_have = list(dict.fromkeys([*new.must_have, *must]))
        changes.append("must_have")
    if not changes and _MORE.search(text):
        changes.append("more")
    if not changes:
        return None
    new.followup = FollowUp(type="refine", change=changes[0])
    return new


def _answer_type(text: str, ctx: ConversationContext) -> FollowUp | None:
    n = len(ctx.results)
    refs = _refs(text, n)
    if _TRACK.search(text):
        return FollowUp(type="track", refs=refs[:1])
    if _COMPARE.search(text):
        return FollowUp(type="compare", refs=refs if len(refs) >= 2 else [1, 2][:n])
    if _CHEAPER.search(text):
        return None  # a refinement, not a question
    if _CHEAPEST.search(text):
        return FollowUp(type="cheapest")
    if _ONLY_RATED.search(text):
        return FollowUp(type="rated")
    if _MOST_REVIEWS.search(text):
        return FollowUp(type="top_rated", feature="reviews")
    if _TOP_RATED.search(text):
        return FollowUp(type="top_rated")
    if _FASTEST.search(text):
        return FollowUp(type="fastest")
    if _STOCK.search(text) and re.search(r"\bwhich\b", text, re.I):
        return FollowUp(type="stock", change="any")
    wm = _WHICH_HAS.match(text)
    if wm and not _BEST.search(text):
        feature = _clean_feature(wm.group("f"))
        if feature:
            return FollowUp(type="feature", feature=feature, change="any")
    if (_BEST.search(text) and not _FEATURE_Q.match(text)) or _WORTH.search(text):
        if len(refs) >= 2:  # "which is better, 1 or 2?"
            return FollowUp(type="compare", refs=refs)
        return FollowUp(type="best", refs=refs)
    fm = _WHAT_FEATURE.search(text)
    if fm:
        return FollowUp(type="feature", refs=refs[:1], feature=fm.group("f").lower())
    if _STOCK.search(text):
        return FollowUp(type="stock", refs=refs[:1])
    if _DELIVERY.search(text):
        return FollowUp(type="delivery", refs=refs[:1])
    if _PRICE_Q.search(text):
        return FollowUp(type="price", refs=refs[:1])
    qm = _FEATURE_Q.match(text)
    if qm:
        rest = qm.group("rest")
        rest = re.sub(r"\b(come\s+with|have|has|include|includes|support|supports|got)\b", " ", rest, flags=re.I)
        feature = _clean_feature(re.sub(r"[?!.]", " ", rest))
        if feature and _MEASURE.search(feature) is None:
            return FollowUp(type="feature", refs=refs[:1], feature=feature)
    if refs and (_DETAIL.search(text) or _BARE_REF.match(text) or len(text.split()) <= 6):
        return FollowUp(type="detail", refs=refs[:1])
    if re.search(r"\btell\s+me\s+more\b|\bmore\s+(details|info)\b", text, re.I):
        return FollowUp(type="detail", refs=[1])
    return None


def is_feedback(text: str, sig: intent_mod.Signals | None = None) -> bool:
    """Criticism / doubt about the assistant's previous answer ("not logical", "why do you recommend ...")."""
    if not _FEEDBACK.search(text):
        return False
    sig = sig or intent_mod.Signals(text)
    # "I want a phone that isn't bad": an explicit request with a product is still a request
    return not (sig.strong and sig.strong_verb and not re.search(r"\brecommend|\bsuggest|\bcompare", text, re.I))


def detect(message: str, ctx: ConversationContext | None) -> Intent | None:
    """Rule-based follow-up detection. None -> not a follow-up (normal classification)."""
    if not ctx or not ctx.base_intent:
        return None
    text = message.strip()
    if not text or intent_mod._SCHEDULE.search(text):
        return None
    base = ctx.base_intent
    sig = intent_mod.Signals(text)
    if ctx.results and is_feedback(text, sig):  # criticism of the previous answer: never a product query
        return Intent(kind="answer", query=base.query, currency=base.currency,
                      followup=FollowUp(type="feedback", feature=text[:300]))
    if _is_same_product_again(text, sig, base):
        return None  # "gtx 1060 ti" again: not a refinement; the chat turn reuses the research already done
    if _is_new_product(text, sig, base):
        return None
    if ctx.results:
        fu = _answer_type(text, ctx)
        if fu:
            return Intent(kind="answer", query=base.query, currency=base.currency, followup=fu)
    topic = intent_mod.chat_topic(text)
    if topic and topic not in ("ack",) and not (sig.priced or _CHEAPER.search(text)):
        return None
    if topic == "ack" and not sig.priced:
        return None
    return _refine(text, sig, base, ctx)


# ------------------------------------------------------------------ texts
def plural(what: str) -> str:
    """'hydration bladder' -> 'hydration bladders' (model names stay as they are)."""
    words = what.split()
    if not words:
        return what
    last = words[-1]
    low = last.lower()
    if (re.search(r"\d", last) or low in intent_mod._LINE_SUFFIX or low in intent_mod._LINES
            or low in intent_mod._BRAND_LOOKUP or last.isupper() or low.endswith("s")
            or low in {"equipment", "gear", "furniture", "jewelry", "jewellery", "clothing", "software"}):
        return what
    if low.endswith("y") and len(low) > 1 and low[-2] not in "aeiou":
        last = last[:-1] + "ies"
    elif low.endswith(("ch", "sh", "x", "z")):
        last += "es"
    else:
        last += "s"
    return " ".join([*words[:-1], last])


def _b(s: str) -> str:
    return f"**{s}**"


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def refine_text(intent: Intent, what: str) -> str:
    """The research-offer sentence for a refinement: "Want me to look for cheaper **hydration bladders** under
    **€35**?" `what` is the in-sentence product ("hydration bladder")."""
    change = intent.followup.change if intent.followup else None
    limits = budget.phrase(intent.budget_min, intent.budget_max, lambda v: _b(money(v, intent.currency)))
    extras = [m for m in intent.must_have if m != "premium"]
    with_ = ""
    if extras and change == "must_have":
        # single words read best in front ("black 2L hydration bladders"), longer ones after "with"
        pre = [m for m in extras if len(m.split()) == 1]
        withs = [m for m in extras if len(m.split()) > 1 and not m.startswith("without ")]
        withouts = [m[len("without "):] for m in extras if m.startswith("without ")]
        what = " ".join([*pre, what])
        with_ = (f" with {_join([_b(m) for m in withs])}" if withs else "") + \
            (f" without {_join([_b(m) for m in withouts])}" if withouts else "")
    product = _b(plural(what))
    if change == "cheaper":
        head = f"Want me to look for cheaper {product}{limits}?"
    elif change == "budget":
        head = f"Want me to look for {product}{limits}?"
    elif change == "brands":
        head = f"Want me to look for {product} from {_join([_b(b) for b in intent.brands])}{limits}?"
    elif change == "exclude":
        nots = f" (not {_join([_b(b) for b in intent.exclude_brands])})" if intent.exclude_brands else ""
        head = f"Want me to look for {product} from other brands{nots}{limits}?"
    elif change == "premium":
        head = f"Want me to look for higher-end {product}?"
    elif change == "more":
        head = f"Want me to look for more {product} options{limits}?"
    else:
        head = f"Want me to look for {product}{with_}{limits}?"
    if intent.location and intent.location.text and change != "location":
        head = head[:-1] + f" in {_b(intent.location.text)}?"
    return head + " I'll compare prices, specs and reviews across trusted stores."


def _line(r: ResultItem) -> str:
    bits = [_b(r.price_text) if r.price is not None else "price n/a"]
    if r.original_price and r.price and r.original_price > r.price * 1.03:
        bits.append(f"-{round(100 * (1 - r.price / r.original_price))}%")
    if r.rating is not None:
        bits.append(f"{r.rating:.1f}★" + (f" ({r.review_count:,} reviews)" if r.review_count else ""))
    if r.delivery_eta:
        bits.append(f"delivery {r.delivery_eta}")
    if r.in_stock is False:
        bits.append("out of stock")
    return ", ".join(bits)


def _key_specs(r: ResultItem, n: int = 3) -> str:
    return "; ".join(f"{k}: {v}" for k, v in list(r.specs.items())[:n])


def _find_feature(r: ResultItem, feature: str) -> tuple[str, str] | None:
    """(where, value) when the product data mentions the feature, else None."""
    f = feature.lower().strip()
    terms = _FEATURE_SYNONYMS.get(f) or _FEATURE_SYNONYMS.get(f.rstrip("s")) or [f]
    if f not in terms:
        terms = [f, *terms]
    for k, v in r.specs.items():
        kl = k.lower()
        if any(t.strip() and t.strip() in kl for t in terms):
            return k, v
    for k, v in r.specs.items():
        vl = f" {v.lower()}"
        if any(t in vl for t in terms if len(t.strip()) > 1):
            return k, v
    title = f" {r.title.lower()}"
    if any(t in title for t in terms if len(t.strip()) > 1):
        return "title", r.title
    return None


# ------------------------------------------------------------------ compare (structured, rendered as a table)
def _compare_picks(ctx: ConversationContext, refs: list[int]) -> list[ResultItem]:
    picks: list[ResultItem] = []
    for n in (refs or [1, 2]):
        p = ctx.by_rank(n)
        if p and p not in picks:
            picks.append(p)
    if len(picks) < 2:  # "compare" with one ref: that one against the top pick
        picks += [r for r in ctx.results if r not in picks][: 2 - len(picks)]
    return picks[:3]


def _winner(values: list[float | None], *, lowest: bool) -> int | None:
    known = [(v, i) for i, v in enumerate(values) if v is not None]
    if len(known) < 2:
        return None
    best = (min if lowest else max)(v for v, _ in known)
    idx = [i for v, i in known if abs(v - best) < 1e-9]
    return idx[0] if len(idx) == 1 else None


def _spec_key(k: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", k.lower()).strip()


def _only_side(values: list[float | None]) -> int | None:
    """The one side that has data (the other has none): it wins the row. None when both / neither have data."""
    known = [i for i, v in enumerate(values) if v is not None]
    return known[0] if len(known) == 1 else None


def overall_scores(picks: list[ResultItem]) -> list[float]:
    """Quality / trust weighted score per product: price 2 (EUR-normalised, cheapest = 1), rating 3, reviews 2
    (log-scaled), stock 2, delivery 1. Missing rating / reviews score 0 (a penalty, not a neutral)."""
    eurs = [p.eur for p in picks if p.price is not None and p.eur is not None]
    low = min(eurs) if eurs else None
    out: list[float] = []
    for p in picks:
        price_s = 0.0 if p.price is None or not p.eur or low is None else min(1.0, low / p.eur)
        rating_s = 0.0 if p.rating is None else max(0.0, min(1.0, p.rating / 5))
        reviews_s = min(1.0, math.log10((p.review_count or 0) + 1) / 5)
        stock_s = 0.5 if p.in_stock is None else (1.0 if p.in_stock else 0.0)
        days = delivery_days(p.delivery_eta)
        delivery_s = 0.5 if days is None else 1 - min(days, 14) / 14
        out.append(2 * price_s + 3 * rating_s + 2 * reviews_s + 2 * stock_s + delivery_s)
    return out


def overall_best(picks: list[ResultItem]) -> int:
    """Index of the overall winner. A product without ratings / reviews never beats a solidly reviewed one
    (>= 4.0★ and >= 50 reviews) unless it is more than 2.5x cheaper."""
    score = overall_scores(picks)
    best = max(range(len(picks)), key=lambda i: (score[i], -i))  # ties: the better-ranked product
    if is_unrated(picks[best].rating, picks[best].review_count):
        solid = [i for i, p in enumerate(picks) if is_solid(p.rating, p.review_count)]
        if solid:
            cand = max(solid, key=lambda i: (score[i], -i))
            if not much_cheaper(picks[best].eur, picks[cand].eur):
                best = cand
    return best


def trusted_top(res: list[ResultItem]) -> ResultItem:
    """The ranking's top pick, unless it has no ratings while a solidly reviewed result exists."""
    top = res[0]
    if is_unrated(top.rating, top.review_count):
        for r in res[1:]:
            if is_solid(r.rating, r.review_count):
                return r
    return top


def _well_reviewed(p: ResultItem) -> str:
    return f"{p.rating:.1f}★, {p.review_count:,} reviews"


def _approx_price(p: ResultItem) -> str:
    return p.price_text


def _trust_verdict(picks: list[ResultItem], best: int) -> str | None:
    """Honest trade-off sentence when ratings / reviews are missing on some side; None when nothing is missing."""
    b = picks[best]
    others = [p for p in picks if p is not b]
    if is_unrated(b.rating, b.review_count):
        solid = [p for p in others if is_solid(p.rating, p.review_count)]
        if not solid:
            return None
        s0 = solid[0]
        return (f"I'd pick #{b.rank} only for the price ({_approx_price(b)}, much cheaper than #{s0.rank}), but it "
                f"has no reviews, so it's riskier. #{s0.rank} is well reviewed ({_well_reviewed(s0)}).")
    if not any(is_unrated(p.rating, p.review_count) for p in others):
        return None
    if is_solid(b.rating, b.review_count):
        v = f"I'd pick #{b.rank}: it's well reviewed ({_well_reviewed(b)})."
    else:
        v = f"I'd pick #{b.rank}: it has ratings and the other doesn't."
    for p in others:
        if p.price is not None and b.price is not None and p.eur < b.eur:
            if is_unrated(p.rating, p.review_count):
                v += f" #{p.rank} is cheaper ({_approx_price(p)}) but has no ratings, so it's a gamble."
            else:
                v += f" #{p.rank} is cheaper ({p.price_text}) if price matters most."
        elif is_unrated(p.rating, p.review_count):
            v += f" #{p.rank} has no ratings yet, so it's a gamble."
    return v


def compare(picks: list[ResultItem]) -> tuple[str, dict]:
    """(text, metadata.compare) for 2-3 results: products, table rows with a winner per row, a one-sentence
    verdict and the overall winner. Row winners: lowest price (EUR-equivalent), highest rating / more reviews
    (a product with data beats one without), faster delivery, in stock. Overall winner: weighted quality / trust
    score (see overall_scores / overall_best); the verdict states the trade-off honestly."""
    products = [{
        "product_id": p.product_id, "title": p.short, "image": p.images[0] if p.images else None,
        "images": p.images[:8], "price": p.price, "currency": p.currency, "original_price": p.original_price,
        "price_user": p.price_user, "currency_user": p.currency_user,
        "rating": p.rating, "review_count": p.review_count, "in_stock": p.in_stock,
        "delivery_eta": p.delivery_eta, "badge": p.badge, "specs": dict(list(p.specs.items())[:6]),
    } for p in picks]
    na = "n/a"
    no_reviews = "No reviews yet"
    days = [delivery_days(p.delivery_eta) for p in picks]
    stock_score = [None if p.in_stock is None else (1.0 if p.in_stock else 0.0) for p in picks]
    stock_win = _winner(stock_score, lowest=False)
    rows: list[dict] = []
    wins: dict[str, int | None] = {}

    def add(key: str, label: str, values: list[str], win: int | None, known: bool = True) -> None:
        wins[key] = win
        if known:
            rows.append({"label": label, "values": values, "winner": win})

    def price_cell(p: ResultItem) -> str:
        if p.price is None:
            return na
        return p.price_text

    ratings = [p.rating for p in picks]
    reviews = [float(p.review_count) if p.review_count else None for p in picks]
    add("price", "Price", [price_cell(p) for p in picks],
        _winner([p.eur for p in picks], lowest=True), any(p.price is not None for p in picks))
    add("rating", "Rating", [f"{p.rating:.1f}★" if p.rating is not None else no_reviews for p in picks],
        _winner(ratings, lowest=False) if sum(r is not None for r in ratings) > 1 else _only_side(ratings),
        any(r is not None for r in ratings))
    add("reviews", "Reviews", [f"{p.review_count:,}" if p.review_count else no_reviews for p in picks],
        _winner(reviews, lowest=False) if sum(r is not None for r in reviews) > 1 else _only_side(reviews),
        any(r is not None for r in reviews))
    add("delivery", "Delivery", [p.delivery_eta or na for p in picks], _winner(days, lowest=True),
        any(p.delivery_eta for p in picks))
    add("stock", "Stock", ["In stock" if p.in_stock else ("Out of stock" if p.in_stock is False else na)
                           for p in picks], stock_win, any(p.in_stock is not None for p in picks))
    # spec rows present on every product (same key), up to 5
    keys = {_spec_key(k): k for k in picks[0].specs}
    for norm, label in keys.items():
        if len(rows) >= 10:
            break
        vals = [next((v for k, v in p.specs.items() if _spec_key(k) == norm), None) for p in picks]
        if all(vals) and sum(1 for r in rows if r.get("spec")) < 5:
            rows.append({"label": label[:30], "values": [v[:60] for v in vals], "winner": None, "spec": True})
    for r in rows:
        r.pop("spec", None)

    best = overall_best(picks)
    why = {"price": "the lower price", "rating": "the higher rating", "reviews": "more reviews",
           "delivery": "faster delivery", "stock": "stock availability"}
    mine = [why[k] for k in why if wins.get(k) == best]
    tag = f"#{picks[best].rank}"
    verdict = _trust_verdict(picks, best)
    if verdict:
        pass
    elif mine:
        verdict = f"I'd pick {tag}: it has {_join(mine)}."
        cost = picks[best].price is not None and any(
            p is not picks[best] and p.price is not None and p.eur < picks[best].eur for p in picks)
        if cost:
            cheaper = min((p for p in picks if p.price is not None), key=lambda p: p.eur)
            verdict += f" #{cheaper.rank} is cheaper ({cheaper.price_text}) if price matters most."
    else:
        verdict = f"They're very close, so I'd start with #{picks[0].rank}, my top-ranked pick."
        best = 0
    parts = []
    for i, p in enumerate(picks):
        won = [lbl for lbl, k in (("price", "price"), ("rating", "rating"), ("reviews", "reviews"),
                                  ("delivery", "delivery"), ("stock", "stock")) if wins.get(k) == i]
        if won:
            parts.append(f"**#{p.rank}** wins on {_join(won)}")
    text = "Here's the head-to-head. " + ("; ".join(parts) + ". " if parts else "") + verdict
    data = {"products": products, "rows": rows, "verdict": verdict, "winner_index": best}
    return text, data


def _pick(ctx: ConversationContext, refs: list[int]) -> ResultItem:
    return (ctx.by_rank(refs[0]) if refs else None) or ctx.results[0]


def answer(intent: Intent, ctx: ConversationContext, currency: str | None = None) -> tuple[str, dict]:
    """Reply (content, metadata) for kind=answer, built only from the stored results (never invents data).
    The metadata is a `chat` message, or a `research_offer` when the data doesn't have the answer.
    `currency` = the user's currency: every price in the text is written in it."""
    if currency:
        for r in ctx.results:
            r.user_currency = currency
    currency = currency or "EUR"
    fu = intent.followup or FollowUp(type="best")
    res = ctx.results
    meta = {"type": "chat", "quick_replies": followup_quick_replies()}
    top = res[0]

    if fu.type == "track":
        r = _pick(ctx, fu.refs)
        text = (f"Tap **Track** on {_b(r.short)} and I'll let you know when the price drops"
                f" (now {_b(r.price_text)}).") if r.price is not None else \
            f"Tap **Track** on {_b(r.short)} and I'll let you know when the price drops."
        return text, {"type": "chat", "action": {"kind": "track", "product_id": r.product_id},
                      "quick_replies": ["Compare top 2", "Cheaper options", "Which is best?"]}

    if fu.type == "compare":
        picks = _compare_picks(ctx, fu.refs)
        if len(picks) < 2:
            return f"I only found one good match: {_b(top.short)}, {_line(top)}.", meta
        text, data = compare(picks)
        return text, {**meta, "compare": data}

    if fu.type == "best" and fu.refs and fu.refs[0] != 1 and ctx.by_rank(fu.refs[0]):
        r = ctx.by_rank(fu.refs[0])
        text = f"{_b(r.short)} is a solid option ranked #{r.rank}: {r.reason or _line(r)}."
        text += f" My top pick is still {_b(top.short)} at {_b(top.price_text)}."
        return text, meta

    if fu.type == "best":
        r = trusted_top(res)
        why = r.reason or _line(r)
        alt = next((x for x in res if x is not r and x.price is not None and r.price is not None
                    and x.eur < r.eur), None)
        text = f"I'd go for {_b(r.short)}: it ranks best overall on price, specs, reviews and delivery ({why})."
        if r is not top:
            text += f" It's ahead of #{top.rank}, which has no ratings yet, so that one is riskier."
        if alt:
            risky = " but it has no ratings, so it's a gamble" if is_unrated(alt.rating, alt.review_count) else ""
            text += f" On a tighter budget, {_b(alt.short)} costs {_b(alt.price_text)}{risky}."
        return text, meta

    if fu.type == "rated":
        rated = [r for r in res if not is_unrated(r.rating, r.review_count)]
        if not rated:
            return "None of these products have ratings or reviews yet, so I can't filter on them.", meta
        lines = ["Only the products with ratings and reviews:"] + [
            f"• #{r.rank} {_b(r.short)}, {_b(r.price_text)}, {r.rating:.1f}★ ({r.review_count:,} reviews)"
            for r in sorted(rated, key=lambda x: x.rank)[:5]]
        if len(rated) < len(res):
            lines.append(f"({len(res) - len(rated)} without ratings left out.)")
        return "\n".join(lines), {**meta, "quick_replies": ["Which is best?", "Compare top 2", "Cheaper options",
                                                          "Track price"]}

    if fu.type == "feedback":
        return feedback(ctx, fu.feature or "")

    if fu.type == "cheapest":
        priced = [r for r in res if r.price is not None]
        if not priced:
            return "I don't have prices for these yet. Pull to refresh the products, or ask me to look again.", meta
        r = min(priced, key=lambda x: x.eur)
        text = f"The cheapest is {_b(r.short)} at {_b(r.price_text)}" + (
            f" ({r.rating:.1f}★)." if r.rating is not None else ".")
        if r is not top:
            text += f" My overall pick is still {_b(top.short)} at {_b(top.price_text)}."
        return text, meta

    if fu.type == "top_rated" and fu.feature == "reviews":
        counted = [r for r in res if r.review_count]
        if not counted:
            return "None of these products have reviews yet.", meta
        r = max(counted, key=lambda x: x.review_count)
        rating = f", {r.rating:.1f}★" if r.rating is not None else ""
        price = f" at {_b(r.price_text)}" if r.price is not None else ""
        return f"{_b(r.short)} has the most reviews: {r.review_count:,}{rating}{price}.", meta

    if fu.type == "top_rated":
        rated = [r for r in res if r.rating is not None]
        if not rated:
            return "I don't have ratings for these products yet.", meta
        r = max(rated, key=lambda x: (x.rating, x.review_count or 0))
        rc = f" from {r.review_count:,} reviews" if r.review_count else ""
        return f"The best rated is {_b(r.short)}: {r.rating:.1f}★{rc}, {_b(r.price_text)}.", meta

    if fu.type == "fastest":
        timed = [r for r in res if delivery_days(r.delivery_eta) is not None]
        if not timed:
            return "I don't have delivery times for these yet. Open a product to see each offer.", meta
        r = min(timed, key=lambda x: delivery_days(x.delivery_eta))
        return f"Fastest delivery: {_b(r.short)}, {r.delivery_eta}, for {_b(r.price_text)}.", meta

    if fu.type == "feature" and fu.feature and fu.change == "any":
        hits = [(r, h) for r in res if (h := _find_feature(r, fu.feature))]
        if not hits:
            return _unknown_feature(fu.feature, top, ctx, currency)
        lines = [f"These mention **{fu.feature}**:"]
        for r, (where, value) in hits[:4]:
            detail = "" if where == "title" else f" ({where}: {value})"
            lines.append(f"• #{r.rank} {_b(r.short)}, {_b(r.price_text)}{detail}")
        return "\n".join(lines), meta

    if fu.type == "stock" and fu.change == "any":
        avail = [r for r in res if r.in_stock]
        if not avail:
            return "I don't have confirmed stock for these right now. Open a product to see each offer.", meta
        lines = ["In stock right now:"] + [f"• #{r.rank} {_b(r.short)}, {_b(r.price_text)}" for r in avail[:5]]
        return "\n".join(lines), meta

    r = _pick(ctx, fu.refs)
    if fu.type == "price":
        if r.price is None:
            return f"I don't have a current price for {_b(r.short)} yet.", meta
        was = (f" (was {money(r.original_price_user, r.currency_user)})"
               if r.original_price and r.original_price > r.price else "")
        return f"{_b(r.short)} is {_b(r.price_text)}{was}, the lowest price I found across trusted stores.", meta
    if fu.type == "stock":
        state = {True: "is in stock", False: "is currently out of stock"}.get(r.in_stock, "has no stock info yet")
        text = f"{_b(r.short)} {state}."
        if r.in_stock is False:
            alt = next((x for x in res if x.in_stock and x is not r), None)
            if alt:
                text += f" {_b(alt.short)} is available at {_b(alt.price_text)}."
        return text, meta
    if fu.type == "delivery":
        if not r.delivery_eta:
            return f"I don't have a delivery estimate for {_b(r.short)} yet. Open it to see each offer.", meta
        return f"{_b(r.short)}: delivery in {r.delivery_eta} with the best offer ({_b(r.price_text)}).", meta
    if fu.type == "feature" and fu.feature:
        hit = _find_feature(r, fu.feature)
        if hit:
            where, value = hit
            if where == "title":
                return f"Yes, {_b(r.short)} mentions **{fu.feature}** in its product name.", meta
            return f"{_b(r.short)}: {where}: **{value}**.", meta
        return _unknown_feature(fu.feature, r, ctx, currency)
    # detail
    lines = [f"#{r.rank} {_b(r.short)}: {_line(r)}."]
    spec = _key_specs(r, 5)
    if spec:
        lines.append(f"Specs: {spec}.")
    if r.reason:
        lines.append(f"Why it's here: {r.reason}.")
    lines.append("Tap the card for all offers and photos.")
    return "\n".join(lines), meta


_FB = {
    "en": {
        "ack_unrated": "You're right: **{prev}** (#{pr}) has no ratings or reviews yet, so I shouldn't have put it "
                       "ahead. Price alone isn't enough.",
        "how": "It only won on {won}.",
        "pick": "I'd pick #{cr} **{cur}** instead: it's well reviewed ({rev}) at {price}.",
        "gamble": "#{pr} is cheaper ({cheap}) but there's nothing to tell how good it is, so it's a gamble.",
        "explain": "Here's how I chose **{prev}** (#{pr}): it won on {won}.",
        "explain_none": "Here's how I chose **{prev}** (#{pr}): it ranked best overall on the data I have.",
        "fair": "Fair point to check: {gaps}.",
        "same": "Having re-checked the numbers, I'd still pick #{pr}: {rev}.",
        "switch": "Looking at it again, I'd pick #{cr} **{cur}** ({rev}) instead.",
        "gap_unrated": "#{n} has no ratings or reviews",
        "no_data": "I only have these results to go on, so tell me what matters most (price, ratings, delivery).",
    },
    "fr": {
        "ack_unrated": "Vous avez raison : **{prev}** (#{pr}) n'a ni note ni avis pour l'instant, je n'aurais pas "
                       "dû le placer devant. Le prix seul ne suffit pas.",
        "how": "Il ne gagnait que sur {won}.",
        "pick": "Je choisirais plutôt #{cr} **{cur}** : bien noté ({rev}), à {price}.",
        "gamble": "#{pr} est moins cher ({cheap}) mais rien ne prouve sa qualité : c'est risqué.",
        "explain": "Voici pourquoi j'ai choisi **{prev}** (#{pr}) : il gagne sur {won}.",
        "explain_none": "Voici pourquoi j'ai choisi **{prev}** (#{pr}) : c'est le meilleur sur l'ensemble des données.",
        "fair": "Point à vérifier : {gaps}.",
        "same": "Après vérification, je garde #{pr} : {rev}.",
        "switch": "Après réflexion, je choisirais plutôt #{cr} **{cur}** ({rev}).",
        "gap_unrated": "#{n} n'a ni note ni avis",
        "no_data": "Dites-moi ce qui compte le plus (prix, notes, livraison).",
    },
    "ary": {
        "ack_unrated": "3ndek l7a9: **{prev}** (#{pr}) ma 3ndou la note la avis, ma kanch khassni nqeddmou. "
                       "Taman bohdou ma kafich.",
        "how": "Ghir rba7 f {won}.",
        "pick": "Ana kan5tar #{cr} **{cur}**: 3ndou avis mzyanin ({rev}) b {price}.",
        "gamble": "#{pr} arkhs ({cheap}) walakin ma kayn ma yt2kd mn jawdtou: mkhatra.",
        "explain": "Hakda khtart **{prev}** (#{pr}): rba7 f {won}.",
        "explain_none": "Hakda khtart **{prev}** (#{pr}): howa l-a7san 3la 7ssab l-ma3loumat.",
        "fair": "No9ta khassha t-t2kd: {gaps}.",
        "same": "Mn b3d ma t2kdt, mazal kan5tar #{pr}: {rev}.",
        "switch": "Mn b3d ma 3awdt n9ra, kan5tar #{cr} **{cur}** ({rev}).",
        "gap_unrated": "#{n} ma 3ndou la note la avis",
        "no_data": "9olli cho7ssn lli khassk (taman, notes, tawsil).",
    },
}


def _fb_lang(text: str) -> str:
    from app.core import smalltalk

    lang = smalltalk.reply_language(text) if text else "en"
    return lang if lang in _FB else "en"


def _previous_pick(ctx: ConversationContext, picks: list[ResultItem]) -> ResultItem:
    """The product my last answer put first: the comparison's winner, else the top result."""
    c = ctx.last_compare
    if c and isinstance(c.get("winner_index"), int):
        prods = c.get("products") or []
        if 0 <= c["winner_index"] < len(prods):
            pid = prods[c["winner_index"]].get("product_id")
            hit = next((r for r in ctx.results if r.product_id == pid), None)
            if hit:
                return hit
    return picks[0]


def _feedback_picks(ctx: ConversationContext) -> list[ResultItem]:
    c = ctx.last_compare
    if c:
        ids = [p.get("product_id") for p in c.get("products") or []]
        picks = [r for pid in ids for r in ctx.results if r.product_id == pid]
        if len(picks) >= 2:
            return picks
    return ctx.results[:2] if len(ctx.results) >= 2 else list(ctx.results)


def _won_rows(ctx: ConversationContext, prev: ResultItem) -> list[str]:
    c = ctx.last_compare
    if not c:
        return []
    idx = next((i for i, p in enumerate(c.get("products") or []) if p.get("product_id") == prev.product_id), None)
    if idx is None:
        return []
    return [str(r["label"]).lower() for r in c.get("rows") or [] if r.get("winner") == idx
            and r.get("label") in ("Price", "Rating", "Reviews", "Delivery", "Stock")]


def feedback(ctx: ConversationContext, message: str = "") -> tuple[str, dict]:
    """Reply to criticism / doubt about my previous answer ("not logical", "why do you recommend ..."): explains
    from the stored data how the pick was made, admits the valid point (an unrated pick ahead of a well-reviewed
    one) and gives the corrected pick. Never a research offer."""
    t = _FB[_fb_lang(message)]
    meta = {"type": "chat", "quick_replies": ["Show only rated products", "Cheaper options", "Which is best?",
                                               "Compare top 2"]}
    picks = _feedback_picks(ctx)
    if not picks:
        return t["no_data"], meta
    prev = _previous_pick(ctx, picks)
    if len(picks) < 2:
        return t["explain_none"].format(prev=prev.short, pr=prev.rank) + " " + t["no_data"], meta
    best = picks[overall_best(picks)]
    pool = picks if prev in picks else [prev, *picks]
    solid_other = next((p for p in pool if p is not prev and is_solid(p.rating, p.review_count)), None)
    won = _won_rows(ctx, prev)
    fmt = {"prev": prev.short, "pr": prev.rank, "cur": best.short, "cr": best.rank,
           "rev": _well_reviewed(best) if best.rating is not None and best.review_count else "",
           "price": best.price_text, "cheap": _approx_price(prev), "won": _join(won) if won else "price"}
    parts: list[str] = []
    if is_unrated(prev.rating, prev.review_count) and solid_other:
        parts.append(t["ack_unrated"].format(**fmt))
        if won:
            parts.append(t["how"].format(**fmt))
        pick = solid_other if best is prev else best
        fmt.update(cur=pick.short, cr=pick.rank, rev=_well_reviewed(pick), price=pick.price_text)
        parts.append(t["pick"].format(**fmt))
        if prev.price is not None and pick.price is not None and prev.eur < pick.eur:
            parts.append(t["gamble"].format(**fmt))
    else:
        parts.append(t["explain"].format(**fmt) if won else t["explain_none"].format(**fmt))
        gaps = [t["gap_unrated"].format(n=p.rank) for p in pool if is_unrated(p.rating, p.review_count)]
        if gaps:
            parts.append(t["fair"].format(gaps="; ".join(gaps)))
        if best is prev:
            parts.append(t["same"].format(**fmt) if fmt["rev"] else t["no_data"])
        else:
            parts.append(t["switch"].format(**fmt))
    return " ".join(parts), meta


def _unknown_feature(feature: str, r: ResultItem, ctx: ConversationContext, currency: str) -> tuple[str, dict]:
    from app.core import writer

    base = ctx.base_intent or Intent(query=r.title, currency=currency)
    new = base.model_copy(deep=True)
    new.kind = "research"
    new.must_have = list(dict.fromkeys([*new.must_have, feature]))
    new.followup = FollowUp(type="refine", change="must_have")
    what = intent_mod.pretty(new.query)
    title = intent_mod.offer_title(new.query)
    _, meta = writer.research_offer(new, title, what)
    text = (f"I don't have that detail for {_b(r.short)} in the data I collected. Want me to research "
            f"{_b(plural(what))} with “{feature}” confirmed? I'll check specs and reviews across trusted stores.")
    return text, meta


def shop_text(ctx: ConversationContext) -> list[str]:
    """Every string of the results that a shop page wrote: masked before a reply is translated."""
    out: list[str] = []
    for r in ctx.results:
        out += [r.title, r.short, r.brand, r.delivery_eta, r.reason, _line(r), _key_specs(r)]
        for key, value in r.specs.items():
            out += [str(key), str(value)]
    return [s for s in out if s]


def read_by_rules(message: str, ctx: ConversationContext) -> bool:
    """Plain English the rules already understand: no translation needed."""
    if not message.isascii() or lang_mod.detect(message) != "en":
        return False
    return bool(_CHEAPER.search(message) or _answer_type(message, ctx) or intent_mod.chat_topic(message))


def followup_quick_replies() -> list[str]:
    return ["Which is best?", "Compare top 2", "Cheaper options", "Track price"]
