"""Ambiguity engine of the dialogue manager: vague / broad product words -> clarification options.

Table-driven. A message whose product head is ONE vague word ("oil", "charger", "case", "cable"...) is never
searched: the assistant asks which kind first and offers tappable options that are real product phrases
("engine oil", "olive oil"...). A few broad but searchable categories ("laptop", "phone", "headphones", "shoes",
"tv") get ONE refinement question (purpose / type) and, when it helps, a budget question; both have a
"Just search" way out. Messages that already disambiguate ("engine oil", "olive oil", "oil for my toyota") are
not asked anything.

  find(message, ex_phrase)          -> Detection | None     (what the message is about, see Detection)
  match_option(term, text, ...)     -> (Option, extras) | None   (a reply / quick-reply tap -> an option)
  meaning(text)                     -> "skip" | "choose" | "why" | "idk" | None   (meta replies)

Texts in other languages (questions, quick-reply labels) live in app/core/dialogue.py; the alias / label tables
here carry EN + FR + Darija (Latin) + Arabic words so replies in any of them resolve.
"""
# ruff: noqa: E501  (the term tables are data)

import difflib
import re
import unicodedata
from dataclasses import dataclass, field

from app.core import lang as lang_mod

MAX_STEPS = 2  # clarifying turns per product, never more

# ------------------------------------------------------------------ text helpers
_APOS = re.compile(r"[’'`´]")


def norm(text: str) -> str:
    """lowercase, no accents / diacritics, punctuation -> spaces ("L'huile  moteur!" -> "l huile moteur")."""
    t = unicodedata.normalize("NFKD", _APOS.sub(" ", (text or "").lower()))
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = t.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا").replace("ة", "ه").replace("ى", "ي")
    return re.sub(r"[^\w]+", " ", t.replace("_", " ")).strip()


def toks(text: str) -> list[str]:
    return norm(text).split()


_STOP = set("""a an the some any my me i im am want wanna need needs would like to buy get find show search please pls plz
for of and or with in on at is it its this that these those one ones kind type sort looking look something
anything thing things stuff just really very so ok okay yes yeah hi hello can could you your our us
je veux voudrais cherche chercher besoin de du des la le les l un une s il vous plait svp pour avec et ou
bghit bghina bghi kan9lb 9lb 3afak 3fak chi wahd wa7ed wahed ana dyal d li ya ghir fi f mn men b m3a w
اريد ابغي بغيت ابحث عن من في ل ب و ديال""".split())
_MODIFIERS = set("""cheap cheapest cheaper affordable best top good great nice new quality popular recommended budget
decent reliable original authentic premium low price priced pas cher meilleur bon bonne neuf mzyan rkhis rkhiss
ahssan ajdid jdid رخيص احسن جديد""".split())
_PLACES = {w.lower().removeprefix("the ") for w in lang_mod.COUNTRY_NAMES.values()} | {
    "maroc", "morocco", "casablanca", "casa", "rabat", "marrakech", "marrakesh", "tangier", "tanger", "fes",
    "fez", "agadir", "france", "algerie", "algeria", "tunisie", "tunisia", "egypt", "egypte", "usa", "uk", "europe",
    "mghrib", "lmghrib", "المغرب"}
_PREPOSITIONAL = re.compile(
    r"^\W*(?:for|with|without|about|around|like|pour|avec|sans|dyal|dial|l|li|b|3la|لـ|ل|ب|ديال|"
    r"something\s+for|one\s+for|if\s+it'?s\s+for|it'?s\s+for|its\s+for)\b", re.IGNORECASE)


def content_tokens(text: str, drop: set[str] | None = None) -> list[str]:
    drop = drop or set()
    return [t for t in toks(text) if t not in _STOP and t not in _MODIFIERS and t not in _PLACES and t not in drop]


# ------------------------------------------------------------------ meta replies
_SKIP = re.compile(
    r"^\W*(?:just\s+search|search\s+(?:it\s+)?anyway|just\s+(?:search|do\s+it|go)|go\s+ahead|show\s+me\s+(?:the\s+)?"
    r"(?:popular|top|best)(?:\s+(?:ones|gifts|products|options))?|show\s+(?:me\s+)?(?:everything|all)|any(?:thing)?|"
    r"any\s+(?:kind|type|one)|whatever|whichever|no\s+preference|i\s+don'?t\s+(?:care|mind)|dont\s+care|doesn'?t\s+matter|"
    r"no\s+(?:budget\s+)?limit|no\s+budget|not\s+important|surprise\s+me|all\s+of\s+(?:them|the\s+above)|"
    r"(?:the\s+)?popular\s+ones?|n'?importe(?:\s+(?:quoi|lequel|laquelle))?|peu\s+importe|"
    r"(?:lance|lancer|cherche|chercher)\s+(?:la\s+)?(?:recherche|quand\s+m[eê]me)|montre[- ]moi\s+les\s+(?:plus\s+)?populaires|les\s+plus\s+populaires|"
    r"sans\s+limite|pas\s+de\s+budget|"
    r"(?:ay|ayi|ai)\s+(?:haja|7aja|chi\s+7aja|wa7ed)|kif\s+ma\s+knti|ma\s+3lih|ma3lihch|ma\s+kayn\s+(?:fr9|farq)|"
    r"qleb\s+ghir|9lb\s+ghir|ghir\s+qleb|ghir\s+9lb|bla\s+limit|ay\s+7aja|"
    r"اي\s+شيء|أي\s+شيء|اي\s+حاجة|أي\s+حاجة|ابحث\s+فقط|لا\s+يهم|مهما\s+كان)\W*$", re.IGNORECASE)
_CHOOSE = re.compile(
    r"^\W*(?:you\s+(?:decide|choose|pick)|your\s+(?:choice|call|pick)|up\s+to\s+you|"
    r"(?:the\s+)?(?:best|cheapest|most\s+popular|top)(?:\s+(?:one|ones|option|choice))?|recommend(?:\s+me)?\s*(?:one|something)?|"
    r"what\s+(?:do\s+you|would\s+you)\s+(?:recommend|suggest|pick)|(?:tu|vous)\s+(?:choisis|decides?|choisissez)|"
    r"(?:le\s+)?(?:meilleur|moins\s+cher)|c'?est\s+toi\s+qui\s+(?:choisis|decides)|"
    r"nta\s+(?:khtar|khayar)|khtar\s+nta|nta\s+li\s+(?:khtar|decidi)|a7sen\s+wa7ed|ahssan\s+wahed|"
    r"انت\s+اختار|أنت\s+اختر|اختر\s+انت)\W*$", re.IGNORECASE)
_WHY = re.compile(
    r"\b(?:why(?:\s+do\s+you\s+(?:ask|need|want))?|why\s+(?:that|this)|what\s+for|what'?s\s+the\s+difference|"
    r"pourquoi(?:\s+(?:cette\s+question|tu\s+demandes|vous\s+demandez))?|[aà]\s+quoi\s+[cç]a\s+sert|"
    r"3lach|3lash|3la\s+chno|3la\s+ach|chno\s+l(?:a)?\s*fayda|"
    r"لماذا|ليش|علاش|شنو\s+الفرق)\b", re.IGNORECASE)
_IDK = re.compile(
    r"^\W*(?:i\s+(?:do\s*n'?t|dont)\s+know|idk|no\s+idea|not\s+sure|dunno|je\s+(?:ne\s+)?sais\s+pas|"
    r"aucune\s+id[ée]e|pas\s+s[uû]r|ma\s+3rft|ma\s+3reft|ma\s+3arf|ma\s+3rf|mani\s+3arf|machi\s+mt2ked|"
    r"لا\s+اعرف|لا\s+أعرف|ما\s+عرفت|مش\s+متأكد|ما\s+عارف)\W*$", re.IGNORECASE)


def meaning(text: str) -> str | None:
    """skip (any / just search) | choose (you decide / best / cheapest) | idk | why (explain the question), else None."""
    t = (text or "").strip()
    if not t:
        return None
    if _SKIP.match(t):
        return "skip"
    if _IDK.match(t):
        return "idk"
    if _CHOOSE.match(t):
        return "choose"
    if _WHY.search(t) and len(t.split()) <= 8:
        return "why"
    return None


# ------------------------------------------------------------------ data model
@dataclass(frozen=True)
class Option:
    label: str  # shown as the quick reply (English)
    query: str  # the concrete product phrase the research is offered for
    aliases: tuple[str, ...] = ()  # other ways to say it: FR / Darija / Arabic / synonyms
    hints: frozenset[str] = frozenset()  # single words that point to this option ("diesel" -> engine oil)
    loc: tuple[tuple[str, str], ...] = ()  # localized quick-reply labels: (("fr", "Huile moteur"), ...)
    then: tuple["Option", ...] = ()  # sub-options asked at the next step (gift interests -> concrete products)
    budget: float | None = None  # budget answers: the amount (user's currency)

    def label_for(self, language: str) -> str:
        return dict(self.loc).get(language) or self.label

    def phrases(self) -> set[str]:
        out = {norm(self.label), norm(self.query), *(norm(a) for a in self.aliases), *(norm(v) for _, v in self.loc)}
        return {p for p in out if p}

    def keys(self) -> set[str]:
        """Single words that identify this option (label / query / alias words, no filler)."""
        return {t for p in self.phrases() for t in p.split() if t not in _STOP and len(t) > 1}


@dataclass(frozen=True)
class Term:
    key: str
    level: str  # vague (must ask) | broad (one refinement question)
    aliases: frozenset[str]
    names: dict[str, str]  # display name per language: en / fr / ary / ar
    options: tuple[Option, ...]
    base: str = ""  # the head noun used when a free-text refinement is combined ("oil" + "castor")
    question: str = ""  # custom EN question (inline bold options); other languages use the generic template
    why: str = ""  # EN: why the question helps
    default: str | None = None  # product phrase chosen on "you decide" (None: search the broad term)
    budget_eur: tuple[float, float, float] | None = None  # budget step (broad terms): 3 anchors in EUR
    category: str | None = None

    def all_options(self) -> list[Option]:
        out: list[Option] = []
        for o in self.options:
            out.append(o)
            out.extend(o.then)
        return out

    def term_words(self) -> set[str]:
        return {t for a in self.aliases for t in a.split()} | {self.base}


def opt(label: str, query: str | None = None, aliases: str = "", hints: str = "", then: tuple[Option, ...] = (),
      **loc: str) -> Option:
    """Option shorthand: aliases comma-separated, hints space-separated, loc: fr= / ary= / ar= labels."""
    return Option(label=label, query=query or label.lower(),
                  aliases=tuple(a.strip() for a in aliases.split(",") if a.strip()),
                  hints=frozenset(hints.split()), loc=tuple(loc.items()), then=then)


TERMS: dict[str, Term] = {}


def _term(key: str, level: str, aliases: str, names: tuple[str, str, str, str], options: list[Option], *, base: str = "",
          question: str = "", why: str = "", default: str | None = None,
          budget_eur: tuple[float, float, float] | None = None, category: str | None = None) -> None:
    TERMS[key] = Term(key=key, level=level, aliases=frozenset(norm(a) for a in aliases.split(",") if a.strip()),
                      names=dict(zip(("en", "fr", "ary", "ar"), names, strict=True)), options=tuple(options),
                      base=base or key, question=question, why=why, default=default, budget_eur=budget_eur,
                      category=category)


_CAR = ("car engine diesel petrol gasoline essence moteur voiture vidange tomobil tomobile siyara سيارة محرك 5w30 5w40 "
        "10w40 0w20 synthetic motor dacia renault peugeot toyota hyundai kia fiat volkswagen vw bmw mercedes audi "
        "ford opel nissan suzuki skoda seat honda mazda citroen")
# ------------------------------------------------------------------ vague terms (always asked)
_term("oil", "vague", "oil,oils,huile,huiles,zit,zit,zeit,زيت,زيوت", ("oil", "huile", "zit", "زيت"), [
    opt("Engine oil", "engine oil", "motor oil,car oil,huile moteur,huile de moteur,zit dyal tomobil,zit tomobil,zit moteur,زيت المحرك,زيت سيارة", _CAR,
      fr="Huile moteur", ary="Zit dyal tomobil", ar="زيت المحرك"),
    opt("Olive oil", "olive oil", "huile d olive,huile olive,zit zitoun,zit zitoune,زيت الزيتون", "olive zitoun zeitoun",
      fr="Huile d'olive", ary="Zit zitoun", ar="زيت الزيتون"),
    opt("Argan oil", "argan oil", "huile d argan,huile argan,zit argan,زيت الاركان,زيت الأركان", "argan arganier",
      fr="Huile d'argan", ary="Zit argan", ar="زيت الأركان"),
    opt("Hair oil", "hair oil", "huile cheveux,huile pour cheveux,huile capillaire,zit chaar,zit cha3r,زيت الشعر",
      "hair cheveux chaar cha3r scalp beard barbe cheveu شعر", fr="Huile cheveux", ary="Zit chaar", ar="زيت الشعر"),
    opt("Massage oil", "massage oil", "body oil,huile de massage,huile massage,huile corps,zit massage,زيت المساج,زيت الجسم",
      "massage body corps jism relax", fr="Huile de massage", ary="Zit massage", ar="زيت المساج"),
    opt("Essential oil", "essential oil", "huile essentielle,huiles essentielles,diffuser oil,aromatherapy,زيت عطري,زيت اساسي",
      "essential essentielle aroma aromatherapy diffuser lavender lavande", fr="Huile essentielle", ary="Zit 3tri", ar="زيت عطري"),
    opt("Cooking oil", "cooking oil", "sunflower oil,vegetable oil,frying oil,huile de cuisine,huile de cuisson,huile alimentaire,huile tournesol,zit tabikh,زيت الطبخ,زيت عباد الشمس",
      "cook cooking cuisine cuisson frying fry salad food kitchen tournesol sunflower vegetable alimentaire tabikh", fr="Huile de cuisine", ary="Zit tabkh", ar="زيت الطبخ"),
    opt("Lubricant oil", "lubricating oil", "lubricant,machine oil,sewing machine oil,chain lube,bike chain oil,huile lubrifiante,lubrifiant,graisse,زيت تشحيم",
      "lubricant lubricate lube lubrifiant chain sewing hinge machine", fr="Lubrifiant", ary="Lubrifiant", ar="زيت تشحيم"),
], base="oil", default=None,
    question="Which kind of oil: **cooking** (olive, argan, sunflower), **car engine**, **hair**, **massage / body**, **essential**, or a **lubricant** (bike chain, sewing machine)?",
    why="Oil can mean cooking, car, hair or body oil, and the stores sell all of them under the same word, so the right type gives you the right results."
    , category="beauty")

_term("charger", "vague", "charger,chargers,chargeur,chargeurs,chargeur telephone,charji,شاحن,شواحن", ("charger", "chargeur", "chargeur", "شاحن"), [
    opt("Phone charger", "phone charger", "chargeur telephone,chargeur portable,charger telephone,charji telephone,شاحن هاتف,شاحن موبايل", "phone telephone portable iphone samsung android usb smartphone", fr="Chargeur téléphone", ary="Charji telephone", ar="شاحن هاتف"),
    opt("Laptop charger", "laptop charger", "chargeur pc,chargeur ordinateur,chargeur laptop,notebook charger,charji pc,شاحن لابتوب", "laptop pc ordinateur notebook macbook dell hp lenovo asus", fr="Chargeur PC", ary="Charji PC", ar="شاحن لابتوب"),
    opt("Car charger", "car phone charger", "chargeur voiture,chargeur allume cigare,charji tomobil,شاحن سيارة", "car voiture cigarette lighter tomobil", fr="Chargeur voiture", ary="Charji tomobil", ar="شاحن سيارة"),
    opt("Wireless charger", "wireless charger", "chargeur sans fil,chargeur induction,qi charger,شاحن لاسلكي", "wireless induction qi magsafe sans fil", fr="Chargeur sans fil", ary="Charji bla fil", ar="شاحن لاسلكي"),
    opt("Power bank", "power bank", "powerbank,batterie externe,batterie portable,باور بانك", "bank powerbank externe portable", fr="Batterie externe", ary="Power bank", ar="باور بانك"),
    opt("Smartwatch charger", "smartwatch charger", "chargeur montre,apple watch charger,watch charger", "watch montre smartwatch"),
], base="charger", question="What do you need to charge: a **phone**, a **laptop**, something in the **car**, a **wireless** pad, or do you want a **power bank**?",
    why="Chargers are not interchangeable: phones, laptops and cars use different connectors and power, so the device decides which one fits.", category="electronics")

_term("cable", "vague", "cable,cables,câble,câbles,kabl,kable,كابل,كابلات,سلك", ("cable", "câble", "kabl", "كابل"), [
    opt("USB-C cable", "usb-c cable", "usb c,type c,type-c cable,cable usb c,câble usb-c,كابل تايب سي", "usbc typec type-c", fr="Câble USB-C", ary="Kabl USB-C", ar="كابل USB-C"),
    opt("Lightning cable", "lightning cable", "iphone cable,cable iphone,câble lightning,كابل ايفون", "lightning iphone ipad", fr="Câble Lightning", ary="Kabl iPhone", ar="كابل آيفون"),
    opt("HDMI cable", "hdmi cable", "cable hdmi,câble hdmi,كابل hdmi", "hdmi tv ecran screen monitor", fr="Câble HDMI", ary="Kabl HDMI", ar="كابل HDMI"),
    opt("Ethernet cable", "ethernet cable", "network cable,lan cable,rj45,cable reseau,câble réseau,كابل شبكة", "ethernet lan rj45 reseau network internet", fr="Câble réseau", ary="Kabl réseau", ar="كابل شبكة"),
    opt("Micro-USB cable", "micro usb cable", "micro usb,cable micro usb,câble micro-usb", "micro microusb"),
    opt("Power extension cable", "extension cord", "rallonge,power cable,extension electrique,cable alimentation,سلك كهرباء", "rallonge extension alimentation electrique power", fr="Rallonge électrique", ary="Rallonge", ar="سلك تمديد"),
    opt("AUX / audio cable", "aux audio cable", "jack cable,cable jack,câble audio,aux", "aux jack audio 3.5"),
], base="cable", question="Which cable: **USB-C**, **Lightning** (iPhone), **HDMI**, **network (Ethernet)**, **micro-USB**, or a **power extension**?",
    why="Cables differ by connector (USB-C, Lightning, HDMI...), so the device on each end decides which one works.", category="electronics")

_term("case", "vague", "case,cases,cover,covers,coque,coques,housse,housses,etui,étui,couverture,kwaver,ghata,غطاء,كفر,جراب,حافظة", ("case", "coque", "coque", "غطاء"), [
    opt("Phone case", "phone case", "coque telephone,coque iphone,coque samsung,etui telephone,phone cover,iphone case,samsung case,kwaver,كفر هاتف,جراب هاتف", "phone telephone iphone samsung xiaomi huawei oppo portable mobile", fr="Coque téléphone", ary="Kwaver telephone", ar="كفر هاتف"),
    opt("Laptop case", "laptop case", "laptop sleeve,housse pc,housse ordinateur,sacoche pc,laptop cover,حقيبة لابتوب", "laptop sleeve pc ordinateur macbook notebook", fr="Housse PC", ary="Housse PC", ar="حقيبة لابتوب"),
    opt("Tablet case", "tablet case", "ipad case,housse tablette,etui tablette,tablet cover", "tablet ipad tablette"),
    opt("AirPods case", "airpods case", "earbuds case,etui airpods,coque airpods,headphone case", "airpods earbuds"),
    opt("Pillowcase", "pillowcase", "pillow cover,taie d oreiller,taie,pillow case,غطاء مخدة", "pillow oreiller coussin bed lit", fr="Taie d'oreiller", ary="Ghata dyal mkhada", ar="غطاء وسادة"),
    opt("Car seat cover", "car seat cover", "housse siege,housse de siege voiture,seat cover,غطاء مقعد", "seat siege voiture car"),
    opt("Sofa cover", "sofa cover", "housse canape,housse de canape,couvre canape,غطاء كنبة", "sofa canape couch"),
], base="case", question="What is the case for: a **phone**, a **laptop**, a **tablet**, **AirPods**, a **pillow**, or a **car seat**?",
    why="Cases and covers are made for one exact device or item, so I need to know what it has to fit.", category="electronics")

_term("filter", "vague", "filter,filters,filtre,filtres,فلتر", ("filter", "filtre", "filtre", "فلتر"), [
    opt("Water filter", "water filter", "filtre a eau,filtre eau,water purifier,tap filter,فلتر ماء", "water eau robinet purifier jug carafe", fr="Filtre à eau", ary="Filtre dyal ma", ar="فلتر ماء"),
    opt("Car oil filter", "car oil filter", "oil filter,filtre a huile,filtre huile", "huile moteur engine"),
    opt("Car air filter", "car air filter", "air filter,filtre a air,filtre air,cabin filter,filtre habitacle,filtre a pollen", "air cabin habitacle pollen"),
    opt("Coffee filter", "coffee filter", "filtre a cafe,paper filter coffee,filtre café", "coffee cafe machine"),
    opt("Air purifier filter", "air purifier filter", "hepa filter,filtre hepa,vacuum filter", "hepa purifier vacuum aspirateur"),
    opt("Pool filter", "pool filter", "filtre piscine,filtre a sable", "pool piscine sand"),
], base="filter", question="Which filter: for **water**, a **car** (oil or air), **coffee**, an **air purifier / vacuum (HEPA)**?",
    why="There are filters for water, cars, coffee machines and air purifiers, and each only fits its own kind of device.")

_term("adapter", "vague", "adapter,adapters,adaptor,adaptors,adaptateur,adaptateurs,adaptateur prise,محول", ("adapter", "adaptateur", "adaptateur", "محول"), [
    opt("Travel plug adapter", "travel plug adapter", "plug adapter,universal adapter,adaptateur prise,adaptateur voyage,travel adapter,مأخذ سفر", "plug prise travel voyage socket uk eu us"),
    opt("USB-C adapter", "usb-c adapter", "usb c adapter,adaptateur usb c,type c adapter,usb c hub", "usbc typec hub dongle"),
    opt("HDMI adapter", "hdmi adapter", "adaptateur hdmi,vga to hdmi,hdmi to vga,displayport adapter", "hdmi vga displayport"),
    opt("Bluetooth adapter", "bluetooth adapter", "bluetooth dongle,adaptateur bluetooth", "bluetooth dongle"),
    opt("WiFi adapter", "wifi adapter", "wifi dongle,usb wifi,adaptateur wifi,carte wifi", "wifi wi-fi wireless"),
    opt("Laptop power adapter", "laptop power adapter", "laptop adapter,adaptateur pc,ac adapter", "laptop pc"),
], base="adapter", question="Which adapter: a **travel plug**, **USB-C**, **HDMI / VGA**, **Bluetooth**, **WiFi**, or a **laptop power** adapter?",
    why="Adapters are built for one specific connection, so I need to know what you are connecting.", category="electronics")

_term("battery", "vague", "battery,batteries,batterie,batteries,pile,piles,batarya,بطارية,بطاريات,بطارية", ("battery", "batterie", "batterie", "بطارية"), [
    opt("AA / AAA batteries", "aa batteries", "piles aa,piles aaa,aaa batteries,alkaline batteries,piles alcalines,بطاريات", "aa aaa alkaline remote telecommande"),
    opt("Phone battery", "phone battery", "batterie telephone,batterie iphone,batterie samsung", "phone telephone iphone samsung"),
    opt("Laptop battery", "laptop battery", "batterie pc,batterie ordinateur portable", "laptop pc ordinateur"),
    opt("Car battery", "car battery", "batterie voiture,batterie auto,12v battery,batterie 12v,بطارية سيارة", "car voiture auto 12v tomobil", fr="Batterie voiture", ary="Batterie tomobil", ar="بطارية سيارة"),
    opt("Watch battery", "watch battery", "pile montre,coin cell,button battery,pile bouton,cr2032", "watch montre coin button bouton cr2032"),
    opt("Rechargeable batteries", "rechargeable batteries", "piles rechargeables,accus", "rechargeable accus"),
], base="battery", question="Which battery: **AA/AAA**, for a **phone**, a **laptop**, a **car**, a **watch**, or **rechargeable** ones?",
    why="Batteries are specific to the device or the size (AA, AAA, car 12V...), so the wrong one will not fit.", category="electronics")

_term("mouse", "vague", "mouse,mice,souris,فأرة,ماوس", ("mouse", "souris", "souris", "ماوس"), [
    opt("Wireless mouse", "wireless mouse", "souris sans fil,souris bluetooth,bluetooth mouse", "wireless bluetooth fil"),
    opt("Gaming mouse", "gaming mouse", "souris gamer,souris gaming,rgb mouse", "gaming gamer rgb"),
    opt("Ergonomic mouse", "ergonomic mouse", "vertical mouse,souris ergonomique,souris verticale", "ergonomic vertical ergonomique wrist"),
    opt("Mouse pad", "mouse pad", "mousepad,tapis de souris,desk mat", "pad tapis mat mousepad"),
    opt("Rat trap", "rat trap", "mouse trap,piege a souris,piege souris,piège à rat", "trap piege rat rodent rongeur"),
], base="mouse", question="Which mouse: **wireless**, **gaming**, **ergonomic**, a **mouse pad**, or a **mouse trap** (for rodents)?",
    why="A mouse can be a computer mouse or a rodent trap, and computer mice differ a lot by use.", category="electronics")

_term("keyboard", "vague", "keyboard,keyboards,clavier,claviers,كيبورد,لوحة مفاتيح", ("keyboard", "clavier", "clavier", "كيبورد"), [
    opt("Mechanical keyboard", "mechanical keyboard", "clavier mecanique,gaming keyboard,clavier gamer", "mechanical mecanique gaming gamer"),
    opt("Wireless keyboard", "wireless keyboard", "clavier sans fil,bluetooth keyboard", "wireless bluetooth fil"),
    opt("Keyboard and mouse combo", "keyboard and mouse combo", "keyboard mouse set,pack clavier souris", "combo pack set"),
    opt("Tablet keyboard", "tablet keyboard", "ipad keyboard,clavier tablette", "tablet ipad"),
    opt("Piano keyboard", "digital piano keyboard", "piano keyboard,clavier piano,synthetiseur,piano numerique", "piano music musical synth"),
], base="keyboard", question="Which keyboard: **mechanical / gaming**, **wireless**, a **keyboard + mouse combo**, for a **tablet**, or a **piano keyboard**?",
    why="Keyboards range from typing and gaming models to tablet cases and musical instruments.", category="electronics")

_term("camera", "vague", "camera,cameras,caméra,caméras,appareil photo,كاميرا", ("camera", "caméra", "camera", "كاميرا"), [
    opt("Security camera", "security camera", "surveillance camera,cctv,camera de surveillance,caméra de surveillance,ip camera", "security surveillance cctv home maison"),
    opt("Mirrorless / DSLR camera", "mirrorless camera", "dslr,appareil photo,reflex,photo camera,mirrorless", "dslr reflex photo mirrorless"),
    opt("Action camera", "action camera", "gopro,camera sport,caméra sport", "gopro sport action"),
    opt("Webcam", "webcam", "web camera,pc camera,camera pc", "webcam pc zoom stream"),
    opt("Dash cam", "dash cam", "dashcam,car camera,camera voiture,caméra embarquée", "dash dashcam voiture car"),
    opt("Instant camera", "instant camera", "polaroid,instax,appareil photo instantane", "polaroid instax instant"),
], base="camera", question="Which camera: **security**, **mirrorless / DSLR**, **action (GoPro style)**, a **webcam**, a **dash cam**, or an **instant** camera?",
    why="Cameras cover very different products (security, photography, webcams, car cameras), so the use decides the model.", category="electronics")

_term("lamp", "vague", "lamp,lamps,light,lights,lampe,lampes,lumiere,lumière,éclairage,eclairage,ضوء,مصباح,لمبة", ("lamp", "lampe", "lampe", "مصباح"), [
    opt("LED bulbs", "led bulbs", "ampoule,ampoule led,led bulb,light bulb,bulb,ampoules", "bulb ampoule led e27 e14"),
    opt("Desk lamp", "desk lamp", "lampe de bureau,reading lamp,study lamp", "desk bureau reading study"),
    opt("Floor lamp", "floor lamp", "lampadaire,standing lamp", "floor lampadaire standing"),
    opt("Bedside lamp", "bedside lamp", "lampe de chevet,night light,veilleuse,table lamp", "bedside chevet night veilleuse table"),
    opt("Flashlight", "flashlight", "torch,lampe torche,led torch,headlamp,lampe frontale", "torch flashlight torche frontale headlamp"),
    opt("String lights", "string lights", "fairy lights,guirlande lumineuse,led strip,ruban led,led strips", "fairy guirlande strip ruban decoration"),
    opt("Car headlight bulbs", "car headlight bulbs", "ampoule voiture,ampoule phare,headlight,phare,h7 bulb", "headlight phare h7 h4 voiture car"),
], base="lamp", question="Which light: **LED bulbs**, a **desk lamp**, a **floor lamp**, a **bedside lamp**, a **flashlight**, **string lights**, or **car headlight bulbs**?",
    why="Lights range from bulbs and lamps to flashlights and car bulbs, and each uses a different fitting.", category="home")

_term("bag", "vague", "bag,bags,sac,sacs,sacoche,حقيبة,شنطة,صاك", ("bag", "sac", "sac", "حقيبة"), [
    opt("Backpack", "backpack", "sac a dos,sac à dos,rucksack,school bag,sac d ecole,cartable,حقيبة ظهر", "backpack dos school ecole cartable rucksack", fr="Sac à dos", ary="Sac a dos", ar="حقيبة ظهر"),
    opt("Handbag", "handbag", "sac a main,sac à main,purse,tote bag,sac femme,حقيبة يد", "handbag main purse tote femme women"),
    opt("Laptop bag", "laptop bag", "sacoche ordinateur,sacoche pc,computer bag,حقيبة لابتوب", "laptop pc ordinateur computer"),
    opt("Travel bag / suitcase", "suitcase", "valise,travel bag,sac de voyage,luggage,duffel bag,حقيبة سفر", "travel voyage valise suitcase luggage trolley duffel"),
    opt("Gym / sports bag", "gym bag", "sac de sport,sports bag,duffle gym", "gym sport sports fitness"),
    opt("Shoulder / messenger bag", "messenger bag", "sac bandouliere,bandoulière,crossbody bag,shoulder bag", "shoulder messenger bandouliere crossbody"),
], base="bag", question="Which bag: a **backpack**, a **handbag**, a **laptop bag**, a **suitcase / travel bag**, a **gym bag**, or a **shoulder bag**?",
    why="Bags are designed for very different jobs (school, laptop, travel, fashion), so the use narrows it down fast.", category="fashion")

_term("watch", "vague", "watch,watches,montre,montres,sa3a,ساعة,ساعات", ("watch", "montre", "sa3a", "ساعة"), [
    opt("Smartwatch", "smartwatch", "montre connectee,montre connectée,smart watch,apple watch,ساعة ذكية", "smart connectee apple galaxy fitbit garmin", fr="Montre connectée", ary="Sa3a dakiya", ar="ساعة ذكية"),
    opt("Men's watch", "men's watch", "montre homme,men watch,mens watch,ساعة رجالية", "men homme mens man rijal"),
    opt("Women's watch", "women's watch", "montre femme,women watch,womens watch,ladies watch,ساعة نسائية", "women femme womens ladies lady woman"),
    opt("Sports watch", "sports watch", "montre sport,gps watch,running watch,fitness watch,fitness tracker", "sport sports gps running fitness tracker band"),
    opt("Kids watch", "kids watch", "montre enfant,children watch,montre garcon,montre fille", "kids enfant children child kid"),
    opt("Wall clock", "wall clock", "horloge,pendule,clock,alarm clock,reveil,réveil", "clock horloge pendule wall mural reveil alarm"),
], base="watch", question="Which watch: a **smartwatch**, a **men's** or **women's** watch, a **sports / fitness** watch, a **kids** watch, or a **wall clock**?",
    why="Watches go from smartwatches to classic and sports models, and men's, women's and kids' ones are different products.", category="fashion")

_term("ring", "vague", "ring,rings,bague,bagues,خاتم", ("ring", "bague", "khatem", "خاتم"), [
    opt("Gold ring", "gold ring", "bague en or,bague or,خاتم ذهب", "gold or"),
    opt("Silver ring", "silver ring", "bague argent,bague en argent,خاتم فضة", "silver argent"),
    opt("Engagement ring", "engagement ring", "bague de fiancailles,bague de fiançailles,wedding ring,alliance,خاتم خطوبة", "engagement fiancailles wedding alliance mariage"),
    opt("Men's ring", "men's ring", "bague homme,mens ring", "men homme"),
    opt("Ring light", "ring light", "led ring light,selfie ring light,anneau lumineux", "light selfie lumineux tiktok"),
    opt("Curtain rings", "curtain rings", "anneaux de rideau,key ring,porte cles,porte-clés,keyring", "curtain rideau key cles keyring"),
], base="ring", question="Which ring: **gold**, **silver**, an **engagement / wedding** ring, a **men's** ring, a **ring light**, or **curtain / key rings**?",
    why="Ring can mean jewelry, a camera ring light or a curtain ring, and jewelry depends on the metal and the occasion.", category="fashion")

_term("cream", "vague", "cream,creams,creme,crème,cremes,crèmes,kerim,krim,كريم", ("cream", "crème", "krim", "كريم"), [
    opt("Face cream", "face cream", "creme visage,crème visage,moisturizer,hydratant visage,كريم وجه", "face visage moisturizer hydratant anti-age wrinkle"),
    opt("Hand cream", "hand cream", "creme mains,crème pour les mains,creme main,hand lotion", "hand mains main"),
    opt("Body lotion", "body lotion", "body cream,lait corporel,creme corporelle,crème corps,lotion corps", "body corps corporel lotion"),
    opt("Sunscreen", "sunscreen", "creme solaire,crème solaire,sun cream,spf,ecran solaire,كريم شمس", "sun solaire spf soleil"),
    opt("Anti-aging cream", "anti aging cream", "creme anti age,crème anti-âge,anti wrinkle cream,anti rides", "aging age rides wrinkle anti-age"),
    opt("Shaving cream", "shaving cream", "mousse a raser,crème à raser,shaving foam", "shaving raser rasage beard"),
    opt("Foot cream", "foot cream", "creme pieds,crème pour les pieds,heel cream", "foot feet pieds heel"),
], base="cream", question="Which cream: for the **face**, **hands**, **body**, **sun protection**, **anti-aging**, **shaving**, or **feet**?",
    why="Creams are made for specific skin areas and needs, so face, hand, body and sun creams are not interchangeable.", category="beauty")

_term("soap", "vague", "soap,soaps,savon,savons,sabon,صابون", ("soap", "savon", "sabon", "صابون"), [
    opt("Hand soap", "hand soap", "savon mains,savon liquide,liquid soap", "hand mains liquid liquide"),
    opt("Shower gel", "shower gel", "body wash,gel douche,savon corps,body soap", "shower douche body corps wash"),
    opt("Black soap", "black soap", "savon noir,savon beldi,beldi soap,sabon beldi,صابون بلدي,صابون أسود", "black noir beldi hammam"),
    opt("Laundry detergent", "laundry detergent", "lessive,washing powder,poudre a laver,detergent", "laundry lessive washing detergent poudre linge"),
    opt("Dish soap", "dish soap", "liquide vaisselle,dishwashing liquid,savon vaisselle", "dish vaisselle dishwashing"),
    opt("Natural handmade soap", "natural handmade soap", "savon naturel,savon artisanal,argan soap,savon d alep,aleppo soap", "natural handmade artisanal naturel aleppo alep"),
], base="soap", question="Which soap: **hand soap**, **shower gel**, **black soap (savon beldi)**, **laundry detergent**, **dish soap**, or **natural handmade** soap?",
    why="Soap covers hand, body, laundry and dish products, which are made differently.", category="beauty")

_term("paint", "vague", "paint,paints,peinture,peintures,sbagh,seboghat,دهان,صباغة", ("paint", "peinture", "sbagh", "دهان"), [
    opt("Wall paint", "wall paint", "peinture murale,peinture mur,interior paint,peinture interieure,emulsion", "wall mur interior interieure murale emulsion"),
    opt("Exterior / facade paint", "exterior paint", "peinture facade,peinture exterieure,facade paint", "exterior facade exterieure outdoor"),
    opt("Spray paint", "spray paint", "peinture en spray,bombe de peinture,aerosol paint", "spray bombe aerosol"),
    opt("Wood paint / varnish", "wood paint", "vernis bois,wood varnish,lasure,peinture bois", "wood bois varnish vernis lasure"),
    opt("Acrylic art paint", "acrylic paint", "peinture acrylique,art paint,peinture artiste,watercolor", "acrylic art artist acrylique watercolor"),
    opt("Car paint / touch-up", "car touch up paint", "peinture voiture,car paint,retouche peinture", "car voiture touch retouche"),
], base="paint", question="Which paint: for **walls**, an **exterior facade**, a **spray can**, **wood (varnish)**, **art (acrylic)**, or a **car touch-up**?",
    why="Paints are formulated for the surface (wall, wood, metal, car) and for indoor or outdoor use.", category="home")

_term("glue", "vague", "glue,glues,colle,colles,adhesive,adhesif,adhésif,غراء,صمغ", ("glue", "colle", "colle", "غراء"), [
    opt("Super glue", "super glue", "colle forte,colle instantanee,superglue,cyanoacrylate,krazy glue", "super instant instantanee forte cyano"),
    opt("Wood glue", "wood glue", "colle a bois,colle bois,carpenter glue", "wood bois"),
    opt("Hot glue gun sticks", "hot glue gun", "pistolet a colle,pistolet colle,glue gun,hot glue", "gun pistolet hot chaude"),
    opt("Epoxy glue", "epoxy glue", "colle epoxy,epoxy,two part epoxy,araldite", "epoxy araldite metal"),
    opt("Tile adhesive", "tile adhesive", "colle carrelage,colle a carrelage,mastic", "tile carrelage carreaux"),
    opt("Silicone sealant", "silicone sealant", "silicone,joint silicone,mastic silicone", "silicone sealant joint"),
], base="glue", question="Which glue: **super glue**, **wood glue**, a **hot glue gun**, **epoxy**, **tile adhesive**, or **silicone sealant**?",
    why="Glues bond specific materials (wood, metal, plastic, tiles), so the material decides which one holds.", category="home")

_term("tape", "vague", "tape,tapes,scotch,adhesive tape,ruban adhesif,ruban,شريط", ("tape", "scotch", "scotch", "شريط"), [
    opt("Duct tape", "duct tape", "gaffer tape,ruban toile,silver tape", "duct gaffer toile"),
    opt("Double-sided tape", "double sided tape", "ruban double face,double face,mounting tape", "double face mounting"),
    opt("Masking tape", "masking tape", "painter tape,ruban de masquage,papier masque", "masking painter masquage"),
    opt("Packing tape", "packing tape", "ruban d emballage,scotch emballage,shipping tape", "packing emballage shipping box carton"),
    opt("Electrical tape", "electrical tape", "ruban isolant,isolant electrique,insulating tape", "electrical isolant insulating electric"),
    opt("Measuring tape", "measuring tape", "metre ruban,mètre ruban,tape measure,metre", "measuring measure metre mesure"),
], base="tape", question="Which tape: **duct**, **double-sided**, **masking (painter)**, **packing**, **electrical**, or a **measuring tape**?",
    why="Tapes are made for different jobs (packing, painting, wiring, measuring), so the use decides the type.", category="home")

_term("pump", "vague", "pump,pumps,pompe,pompes,مضخة", ("pump", "pompe", "pompe", "مضخة"), [
    opt("Water pump", "water pump", "pompe a eau,pompe eau,garden pump,surface pump,pompe de jardin,مضخة ماء", "water eau garden jardin well puits surface submersible"),
    opt("Bike pump", "bike pump", "pompe a velo,pompe vélo,bicycle pump", "bike velo bicycle"),
    opt("Tire inflator / air compressor", "tire inflator", "compresseur,air compressor,gonfleur,gonfleur pneu,car compressor", "compressor compresseur inflator gonfleur pneu tire"),
    opt("Aquarium pump", "aquarium pump", "pompe aquarium,fish tank pump", "aquarium fish poisson"),
    opt("Fuel pump", "fuel pump", "pompe a essence,pompe carburant,pompe gasoil", "fuel essence carburant diesel"),
    opt("Soap / lotion pump", "soap dispenser pump", "distributeur savon,pompe savon,lotion pump", "soap dispenser distributeur lotion"),
], base="pump", question="Which pump: for **water**, a **bike**, a **tire inflator / compressor**, an **aquarium**, a **fuel pump**, or a **soap dispenser**?",
    why="Pumps are built for one use (water, air, fuel...), with very different power and fittings.")

_term("fan", "vague", "fan,fans,ventilateur,ventilateurs,مروحة,مراوح", ("fan", "ventilateur", "ventilateur", "مروحة"), [
    opt("Desk fan", "desk fan", "table fan,ventilateur de bureau,usb fan,mini fan", "desk table bureau usb mini"),
    opt("Standing fan", "standing fan", "pedestal fan,ventilateur sur pied,floor fan", "standing pedestal pied floor"),
    opt("Ceiling fan", "ceiling fan", "ventilateur de plafond,plafonnier ventilateur", "ceiling plafond"),
    opt("Portable handheld fan", "handheld fan", "ventilateur portable,neck fan,mini ventilateur main", "handheld portable neck cou main"),
    opt("PC / laptop cooling fan", "pc cooling fan", "ventilateur pc,laptop cooling pad,case fan,cooler", "pc laptop cooling cooler case gpu cpu"),
    opt("Extractor fan", "extractor fan", "extracteur,ventilateur extracteur,bathroom fan,hotte", "extractor extracteur bathroom hotte"),
], base="fan", question="Which fan: a **desk fan**, a **standing fan**, a **ceiling fan**, a **handheld** one, a **PC cooling fan**, or an **extractor fan**?",
    why="Fans range from room fans to PC coolers and extractors, and each is sized for its place.", category="home")

_term("heater", "vague", "heater,heaters,chauffage,chauffages,radiateur,radiateurs,chauffe,مدفأة,سخان", ("heater", "chauffage", "chauffage", "مدفأة"), [
    opt("Electric room heater", "electric room heater", "chauffage electrique,radiateur electrique,fan heater,soufflant,مدفأة كهربائية", "electric electrique room soufflant"),
    opt("Oil radiator", "oil radiator heater", "radiateur a bain d huile,radiateur bain d'huile", "radiator radiateur bain"),
    opt("Gas heater", "gas heater", "chauffage a gaz,radiateur gaz,butane heater,salamandre", "gas gaz butane"),
    opt("Water heater", "water heater", "chauffe eau,chauffe-eau,cumulus,boiler,سخان ماء", "water eau chauffe cumulus boiler"),
    opt("Bathroom heater", "bathroom heater", "seche serviette,sèche-serviettes,towel warmer", "bathroom towel serviette"),
    opt("Patio / outdoor heater", "patio heater", "chauffage exterieur,outdoor heater", "patio outdoor exterieur terrace"),
], base="heater", question="Which heater: an **electric room heater**, an **oil radiator**, a **gas heater**, a **water heater**, or a **bathroom** one?",
    why="Heaters differ by energy (electric, gas) and use (room, water, bathroom), so I need to know which one you mean.", category="home")

_term("chair", "vague", "chair,chairs,chaise,chaises,fauteuil,fauteuils,كرسي,كراسي", ("chair", "chaise", "chaise", "كرسي"), [
    opt("Office chair", "office chair", "chaise de bureau,fauteuil de bureau,desk chair,ergonomic chair,كرسي مكتب", "office bureau desk ergonomic ergonomique"),
    opt("Gaming chair", "gaming chair", "chaise gamer,fauteuil gamer,siege gamer", "gaming gamer"),
    opt("Dining chair", "dining chair", "chaise salle a manger,chaise de cuisine,kitchen chair", "dining manger kitchen cuisine"),
    opt("Folding / camping chair", "folding chair", "chaise pliante,camping chair,chaise de camping,beach chair", "folding pliante camping beach plage"),
    opt("Armchair", "armchair", "fauteuil,fauteuil salon,relax chair,recliner", "arm armchair recliner relax salon"),
    opt("Baby high chair", "baby high chair", "chaise haute,chaise haute bebe,high chair", "baby bebe high haute"),
], base="chair", question="Which chair: for the **office**, **gaming**, **dining**, **folding / camping**, an **armchair**, or a **baby high chair**?",
    why="Chairs are built for very different uses, from desk work to dining to camping.", category="home")

_term("table", "vague", "table,tables,طاولة,مائدة", ("table", "table", "tabla", "طاولة"), [
    opt("Dining table", "dining table", "table a manger,table de salle a manger,kitchen table,table de cuisine", "dining manger kitchen cuisine"),
    opt("Coffee table", "coffee table", "table basse,salon table,table de salon", "coffee basse salon"),
    opt("Office desk", "office desk", "bureau,desk,computer desk,bureau ordinateur,gaming desk,مكتب", "desk bureau office computer"),
    opt("Folding table", "folding table", "table pliante,camping table,table de camping", "folding pliante camping"),
    opt("Bedside table", "bedside table", "table de chevet,nightstand,chevet", "bedside chevet nightstand night"),
    opt("Dressing / vanity table", "vanity table", "coiffeuse,dressing table,table maquillage", "vanity coiffeuse dressing makeup"),
], base="table", question="Which table: a **dining table**, a **coffee table**, an **office desk**, a **folding table**, a **bedside table**, or a **vanity**?",
    why="Tables are sized and built for different rooms and uses, so the room helps me find the right one.", category="home")

_term("bed", "vague", "bed,beds,lit,lits,سرير,اسرة", ("bed", "lit", "lit", "سرير"), [
    opt("Double bed", "double bed", "lit double,queen bed,king bed,lit 2 places,lit deux places", "double queen king 2 deux"),
    opt("Single bed", "single bed", "lit simple,lit 1 place,lit une place", "single simple 1 une"),
    opt("Baby crib", "baby crib", "lit bebe,lit bébé,berceau,cot,crib,سرير طفل", "baby bebe crib cot berceau"),
    opt("Bunk bed", "bunk bed", "lits superposes,lits superposés,lit superpose", "bunk superposes"),
    opt("Sofa bed", "sofa bed", "canape lit,canapé-lit,clic clac,futon", "sofa canape futon clic"),
    opt("Bed sheets", "bed sheets", "draps,drap,bedding set,parure de lit,bed linen,literie", "sheets draps bedding parure linen literie"),
], base="bed", question="Which bed: a **double bed**, a **single bed**, a **baby crib**, a **bunk bed**, a **sofa bed**, or **bed sheets**?",
    why="Beds come in different sizes and types, and the mattress size has to match.", category="home")

_term("bike", "vague", "bike,bikes,bicycle,bicycles,velo,vélo,velos,vélos,bicyclette,دراجة,دراجات,bisklit", ("bike", "vélo", "bisklit", "دراجة"), [
    opt("Mountain bike", "mountain bike", "vtt,mtb,velo vtt,vélo de montagne,دراجة جبلية", "mountain vtt mtb montagne"),
    opt("Road bike", "road bike", "velo de course,vélo de route,racing bike", "road course route racing"),
    opt("City bike", "city bike", "velo de ville,vélo de ville,commuter bike,velo urbain", "city ville urban urbain commuter"),
    opt("Kids bike", "kids bike", "velo enfant,vélo enfant,children bike,velo pour enfant,دراجة اطفال", "kids enfant children child"),
    opt("Electric bike", "electric bike", "velo electrique,vélo électrique,e-bike,ebike,دراجة كهربائية", "electric electrique ebike e-bike"),
    opt("Exercise bike", "exercise bike", "velo d appartement,vélo d'appartement,spinning bike,stationary bike", "exercise appartement spinning stationary fitness"),
], base="bike", question="Which bike: a **mountain bike**, **road bike**, **city bike**, **kids bike**, **electric bike**, or an **exercise bike**?",
    why="Bikes are built for different terrain and riders, and the type changes price and size a lot.", category="sports")

_term("tire", "vague", "tire,tires,tyre,tyres,pneu,pneus,عجلة,اطار,إطار,رويدة", ("tire", "pneu", "pneu", "إطار"), [
    opt("Car tires", "car tires", "pneus voiture,pneu voiture,pneus auto,car tyres,إطارات سيارة", "car voiture auto tomobil"),
    opt("Motorcycle tires", "motorcycle tires", "pneu moto,pneus moto,scooter tire,pneu scooter", "motorcycle moto scooter motorbike"),
    opt("Bike tires", "bike tires", "pneu velo,pneu vélo,bicycle tire,chambre a air", "bike velo bicycle"),
    opt("Truck / van tires", "van tires", "pneu camionnette,pneu camion,truck tyres", "van truck camion camionnette"),
    opt("Winter / all-season tires", "all season tires", "pneus hiver,pneus 4 saisons,winter tyres", "winter hiver season saisons"),
], base="tire", question="Which tires: for a **car**, a **motorcycle / scooter**, a **bike**, or a **van / truck**? The size (e.g. 205/55 R16) helps too.",
    why="Tires depend on the vehicle and on the exact size, so I need the vehicle type at least.", category="vehicles")

_term("brush", "vague", "brush,brushes,brosse,brosses,pinceau,فرشاة", ("brush", "brosse", "brosse", "فرشاة"), [
    opt("Hair brush", "hair brush", "brosse a cheveux,brosse cheveux,detangling brush,فرشاة شعر", "hair cheveux detangling"),
    opt("Toothbrush", "toothbrush", "brosse a dents,electric toothbrush,brosse a dent electrique,فرشاة اسنان", "tooth dents dent electric electrique teeth"),
    opt("Paint brush", "paint brush", "pinceau,paintbrush,rouleau peinture", "paint peinture pinceau"),
    opt("Makeup brushes", "makeup brush set", "pinceaux maquillage,make up brush,brush set makeup", "makeup maquillage"),
    opt("Cleaning brush", "cleaning brush", "brosse de nettoyage,scrub brush,toilet brush,brosse wc", "cleaning nettoyage scrub toilet wc"),
    opt("Beard brush", "beard brush", "brosse a barbe", "beard barbe"),
], base="brush", question="Which brush: a **hair brush**, a **toothbrush**, a **paint brush**, **makeup brushes**, a **cleaning brush**, or a **beard brush**?",
    why="Brush could be hair, teeth, paint, makeup or cleaning, and each is a different product.", category="beauty")

_term("knife", "vague", "knife,knives,couteau,couteaux,sekin,skin,سكين,سكاكين", ("knife", "couteau", "skin", "سكين"), [
    opt("Kitchen knife", "kitchen knife", "couteau de cuisine,chef knife,couteau chef", "kitchen cuisine chef cooking"),
    opt("Knife set", "knife set", "set de couteaux,block couteaux,coffret couteaux", "set block coffret"),
    opt("Pocket / folding knife", "pocket knife", "couteau de poche,couteau pliant,folding knife,swiss army knife", "pocket poche folding pliant swiss"),
    opt("Hunting / camping knife", "hunting knife", "couteau de chasse,couteau camping,survival knife", "hunting chasse camping survival outdoor"),
    opt("Knife sharpener", "knife sharpener", "aiguiseur,aiguiseur couteau,sharpening stone,pierre a aiguiser", "sharpener aiguiseur sharpening pierre"),
], base="knife", question="Which knife: a **kitchen knife**, a **knife set**, a **pocket knife**, a **hunting / camping knife**, or a **sharpener**?",
    why="Knives are made for the kitchen, the outdoors or everyday carry, and each has different blades and rules.", category="home")

_term("pen", "vague", "pen,pens,stylo,stylos,styl,قلم,اقلام", ("pen", "stylo", "stylo", "قلم"), [
    opt("Ballpoint pens", "ballpoint pens", "stylo bille,stylos a bille,bic,biro", "ballpoint bille bic biro"),
    opt("Fountain pen", "fountain pen", "stylo plume,plume", "fountain plume ink encre"),
    opt("Gel pens", "gel pens", "stylo gel,stylos gel,roller pen", "gel roller"),
    opt("Markers / highlighters", "markers highlighters", "feutres,surligneurs,marqueurs,permanent marker", "marker markers highlighter surligneur feutre marqueur"),
    opt("Stylus pen (tablet)", "stylus pen", "stylet,apple pencil,pen tablette", "stylus stylet tablet tablette pencil ipad"),
], base="pen", question="Which pen: **ballpoint**, **fountain**, **gel**, **markers / highlighters**, or a **stylus** for a tablet?",
    why="Pens range from simple ballpoints to fountain pens, markers and tablet styluses.", category="other")

_term("bottle", "vague", "bottle,bottles,bouteille,bouteilles,gourde,قنينة,زجاجة", ("bottle", "bouteille", "bouteille", "قنينة"), [
    opt("Water bottle", "water bottle", "gourde,reusable bottle,bouteille d eau,sports bottle,insulated bottle", "water eau gourde sport reusable insulated"),
    opt("Thermos flask", "thermos flask", "thermos,vacuum flask,bouteille isotherme,flask", "thermos flask isotherme vacuum hot"),
    opt("Baby bottle", "baby bottle", "biberon,biberons,feeding bottle", "baby bebe biberon feeding"),
    opt("Spray bottle", "spray bottle", "pulverisateur,vaporisateur,flacon spray", "spray pulverisateur vaporisateur"),
    opt("Glass bottles / jars", "glass bottles", "bouteilles en verre,bocaux,glass jars,flacon verre", "glass verre jar bocal bocaux"),
], base="bottle", question="Which bottle: a **water bottle**, a **thermos flask**, a **baby bottle**, a **spray bottle**, or **glass bottles / jars**?",
    why="Bottles cover drinking, baby feeding, spraying and storage, which are very different products.", category="home")

_term("box", "vague", "box,boxes,boite,boîte,boites,boîtes,caisse,صندوق,علبة", ("box", "boîte", "boite", "علبة"), [
    opt("Storage box", "storage box", "boite de rangement,boîte de rangement,plastic storage box,caisse rangement", "storage rangement plastic"),
    opt("Toolbox", "toolbox", "boite a outils,caisse a outils,tool box,tool case", "tool outils"),
    opt("Lunch box", "lunch box", "lunchbox,boite repas,boîte à repas,bento", "lunch repas bento food"),
    opt("Jewelry box", "jewelry box", "boite a bijoux,boîte à bijoux,jewellery box", "jewelry jewellery bijoux"),
    opt("Gift box", "gift box", "boite cadeau,coffret cadeau,gift packaging", "gift cadeau packaging emballage"),
    opt("Cardboard boxes", "cardboard boxes", "cartons,carton demenagement,moving boxes,boites carton", "cardboard carton moving demenagement"),
], base="box", question="Which box: **storage**, a **toolbox**, a **lunch box**, a **jewelry box**, a **gift box**, or **cardboard / moving boxes**?",
    why="Boxes are made for different things (storage, tools, food, jewelry, shipping), so the use decides which.", category="home")

_term("toy", "vague", "toy,toys,jouet,jouets,juguete,لعبة,العاب,ألعاب", ("toy", "jouet", "jouet", "لعبة"), [
    opt("Educational toys", "educational toys", "jouets educatifs,jouet éducatif,learning toys,montessori", "educational educatif learning montessori stem"),
    opt("Building blocks / LEGO", "lego building blocks", "lego,construction toys,jeux de construction,blocks", "lego blocks construction building"),
    opt("Dolls", "dolls", "poupee,poupée,poupees,barbie,doll", "doll dolls poupee barbie"),
    opt("Remote control car", "remote control car", "voiture telecommandee,voiture télécommandée,rc car", "remote control telecommande rc car"),
    opt("Baby toys", "baby toys", "jouets bebe,jouets bébé,rattle,hochet", "baby bebe rattle hochet"),
    opt("Outdoor toys", "outdoor toys", "jouets exterieur,ball,ballon,trampoline,scooter enfant", "outdoor exterieur ball ballon trampoline"),
], base="toy", question="What kind of toy, and for what age: **educational**, **building blocks / LEGO**, **dolls**, **remote-control cars**, **baby toys**, or **outdoor** toys?",
    why="Toys depend a lot on the child's age and what they enjoy, and safety ratings differ by age.", category="toys")

_term("game", "vague", "game,games,jeu,jeux,لعبة فيديو", ("game", "jeu", "jeu", "لعبة فيديو"), [
    opt("PS5 games", "ps5 games", "jeux ps5,playstation 5 games,jeu ps5", "ps5 playstation sony"),
    opt("Xbox games", "xbox games", "jeux xbox,xbox series games", "xbox microsoft"),
    opt("Nintendo Switch games", "nintendo switch games", "jeux switch,switch games,jeux nintendo", "switch nintendo"),
    opt("Board games", "board games", "jeux de societe,jeu de société,jeux de société,board game", "board societe societé family famille"),
    opt("Puzzles", "puzzles", "puzzle,jigsaw,casse tete,casse-tête", "puzzle jigsaw casse"),
    opt("Card games", "card games", "jeux de cartes,cartes,uno,playing cards", "card cards cartes uno"),
], base="game", question="Which games: for **PS5**, **Xbox**, **Nintendo Switch**, **board games**, **puzzles**, or **card games**?",
    why="Games are specific to a console or a format, so I need the platform or type.", category="toys")

_term("tools", "vague", "tools,tool,outils,outil,outillage,عدة,ادوات,أدوات", ("tools", "outils", "outils", "أدوات"), [
    opt("Cordless drill", "cordless drill", "perceuse,perceuse sans fil,drill,perceuse visseuse,دريل", "drill perceuse visseuse"),
    opt("Tool set", "tool set", "coffret outils,boite a outils complete,mechanic tool set,jeu d outils", "set coffret mechanic complete"),
    opt("Screwdriver set", "screwdriver set", "jeu de tournevis,tournevis,screwdrivers", "screwdriver tournevis"),
    opt("Angle grinder", "angle grinder", "meuleuse,meuleuse d angle,grinder", "grinder meuleuse"),
    opt("Wrench / spanner set", "wrench set", "jeu de cles,clés,spanner set,cle a molette", "wrench spanner cles cle"),
    opt("Garden tools", "garden tools", "outils de jardin,outillage jardin,secateur,sécateur", "garden jardin secateur"),
], base="tools", question="Which tools: a **cordless drill**, a full **tool set**, **screwdrivers**, an **angle grinder**, **wrenches**, or **garden tools**?",
    why="Tools are very specific to the job (drilling, cutting, tightening, gardening), so the job decides.", category="other")

_term("phone accessories", "vague", "phone accessories,phone accessory,accessoires telephone,accessoires téléphone,accessoires portable,accessoire telephone,اكسسوارات الهاتف,اكسسوارات هاتف", ("phone accessories", "accessoires téléphone", "accessoires telephone", "اكسسوارات هاتف"), [
    opt("Phone case", "phone case", "coque,coque telephone,kwaver"),
    opt("Screen protector", "screen protector", "protege ecran,protège-écran,verre trempe,tempered glass,film protecteur", "screen protector verre trempe tempered glass ecran"),
    opt("Phone charger", "phone charger", "chargeur,chargeur telephone"),
    opt("Power bank", "power bank", "batterie externe,powerbank"),
    opt("Wireless earbuds", "wireless earbuds", "ecouteurs,earphones,airpods"),
    opt("Car phone holder", "car phone holder", "support telephone voiture,phone mount,support voiture", "holder support mount"),
    opt("Selfie stick / tripod", "selfie stick tripod", "perche selfie,trepied,tripod", "selfie tripod perche"),
], base="phone accessories", question="Which accessory: a **case**, a **screen protector**, a **charger**, a **power bank**, **earbuds**, a **car holder**, or a **selfie stick / tripod**?",
    why="Phone accessories are a huge range, and most must match your exact phone model.", category="electronics")

_term("lock", "vague", "lock,locks,cadenas,serrure,serrures,قفل", ("lock", "cadenas", "cadenas", "قفل"), [
    opt("Padlock", "padlock", "cadenas,cadenas a code,combination lock,قفل", "padlock cadenas combination code"),
    opt("Door lock", "door lock", "serrure,serrure de porte,deadbolt,serrure porte", "door porte serrure deadbolt"),
    opt("Smart lock", "smart lock", "serrure connectee,serrure connectée,fingerprint lock,digital lock,serrure empreinte", "smart connectee fingerprint empreinte digital"),
    opt("Bike lock", "bike lock", "antivol velo,antivol vélo,bicycle lock,u lock,antivol", "bike velo antivol bicycle"),
    opt("Luggage lock", "luggage lock", "cadenas valise,tsa lock", "luggage valise tsa travel"),
], base="lock", question="Which lock: a **padlock**, a **door lock**, a **smart lock**, a **bike lock**, or a **luggage lock**?",
    why="Locks are made for a specific use (door, bike, luggage, locker), so the use decides.")

# ------------------------------------------------------------------ broad terms (searchable; ONE refinement question)
_term("laptop", "broad", "laptop,laptops,notebook,notebooks,pc portable,pc portables,ordinateur portable,ordinateurs portables,portable pc,laptob,labtop,لابتوب,حاسوب محمول,كمبيوتر محمول",
      ("laptop", "PC portable", "PC portable", "لابتوب"), [
    opt("Gaming", "gaming laptop", "gaming,gamer,games,jeux,jeu,ألعاب,lcab", "gaming gamer gamers games jeux fps esport rtx", fr="Gaming", ary="Gaming", ar="ألعاب"),
    opt("Study / student", "student laptop", "study,studying,student,school,university,etudes,études,etudiant,étudiant,ecole,école,dirasa,qraya,دراسة,طلاب", "study student school university etudes etudiant ecole college homework", fr="Études", ary="Dirasa", ar="دراسة"),
    opt("Work / office", "office laptop", "work,office,business,travail,bureau,professional,khdma,عمل,مكتب", "work office business travail bureau professional pro excel", fr="Travail", ary="Khdma", ar="عمل"),
    opt("Video editing / design", "video editing laptop", "video editing,editing,montage,montage video,design,graphic design,creative,photoshop,3d,montage vidéo", "video editing montage design graphic creative photoshop premiere 3d render", fr="Montage vidéo", ary="Montage", ar="مونتاج"),
    opt("Light & portable", "ultrabook", "light,lightweight,portable,ultrabook,thin,leger,léger,travel,voyage", "light lightweight ultrabook thin leger travel voyage battery autonomy", fr="Léger", ary="Khfif", ar="خفيف"),
], base="laptop", question="What will you mainly use the laptop for: **gaming**, **study**, **work**, or **video editing**? Any budget in mind?",
    why="A laptop for gaming needs a strong graphics card, while one for study or office work can be lighter and cheaper, so the use changes everything.",
    default="laptop", budget_eur=(400, 800, 1500), category="electronics")

_term("phone", "broad", "phone,phones,smartphone,smartphones,mobile,mobile phone,cell phone,cellphone,telephone,téléphone,telephones,portable,telephone portable,smartphon,tel,tlf,téléfone,هاتف,هواتف,موبايل,تيليفون",
      ("phone", "téléphone", "telephone", "هاتف"), [
    opt("Great camera", "smartphone with great camera", "camera,photo,photos,appareil photo,meilleur appareil photo,camera phone,تصوير", "camera photo photos selfie video filming photographie", fr="Bon appareil photo", ary="Camera mzyana", ar="كاميرا ممتازة"),
    opt("Long battery", "smartphone with long battery life", "battery,batterie,autonomy,autonomie,long battery,bateria,بطارية", "battery batterie autonomy autonomie 5000mah", fr="Longue batterie", ary="Batterie twil", ar="بطارية قوية"),
    opt("Gaming", "gaming phone", "gaming,gamer,games,jeux,ألعاب", "gaming gamer games jeux pubg", fr="Gaming", ary="Gaming", ar="ألعاب"),
    opt("Budget / cheap", "budget smartphone", "cheap,budget,pas cher,economique,économique,low cost,rkhis,رخيص", "cheap budget economique low rkhis", fr="Pas cher", ary="Rkhis", ar="رخيص"),
    opt("Premium / flagship", "flagship smartphone", "premium,flagship,high end,haut de gamme,iphone pro,top", "premium flagship high-end haut gamme", fr="Haut de gamme", ary="Premium", ar="فاخر"),
    opt("For kids / simple", "simple smartphone for kids", "kids,child,enfant,simple,senior,grandma,personnes agees,أطفال", "kids child enfant simple senior grandma agees", fr="Enfant / simple", ary="Lwlad / basit", ar="للأطفال"),
], base="phone", question="What matters most in a phone: a great **camera**, **battery life**, **gaming**, a **low price**, or a **premium** model? Any budget in mind?",
    why="Phones are priced from under 100 EUR to over 1,000 EUR, and the camera, battery and performance trade off against price, so your priority narrows it down.",
    default="smartphone", budget_eur=(150, 300, 700), category="electronics")

_term("headphones", "broad", "headphones,headphone,earphones,earphone,earbuds,earbud,headset,headsets,casque,casques,ecouteurs,écouteurs,ecouteur,écouteur,kask,kaskat,سماعات,سماعة,سماعات اذن",
      ("headphones", "casque", "casque", "سماعات"), [
    opt("Wireless earbuds", "wireless earbuds", "earbuds,in ear,in-ear,ecouteurs sans fil,écouteurs sans fil,airpods,true wireless,tws", "earbuds in-ear airpods tws buds intra", fr="Écouteurs sans fil", ary="Ecouteurs bla fil", ar="سماعات أذن لاسلكية"),
    opt("Over-ear headphones", "over ear headphones", "over ear,over-ear,casque audio,circum-aural,studio headphones", "over-ear circum studio large", fr="Casque audio", ary="Casque audio", ar="سماعات رأس"),
    opt("Noise-cancelling", "noise cancelling headphones", "noise cancelling,anc,reduction de bruit,réduction de bruit,noise canceling", "noise cancelling anc canceling bruit", fr="Réduction de bruit", ary="Noise cancelling", ar="عازلة للضوضاء"),
    opt("Gaming headset", "gaming headset", "gaming,gamer,headset,casque gamer,micro casque", "gaming gamer headset micro mic", fr="Casque gamer", ary="Casque gamer", ar="سماعة ألعاب"),
    opt("Sports / running", "sports earbuds", "sport,sports,running,course,gym,workout,fitness", "sport sports running course gym workout fitness waterproof", fr="Sport", ary="Sport", ar="رياضة"),
    opt("Wired", "wired headphones", "wired,filaire,avec fil,jack,3.5mm,usb headphones", "wired filaire jack 3.5mm", fr="Filaire", ary="Bfil", ar="سلكية"),
], base="headphones", question="Which headphones: **in-ear earbuds**, **over-ear**, **noise-cancelling**, a **gaming headset**, **sports** ones, or **wired**? Any budget?",
    why="In-ear, over-ear, wireless and gaming headphones suit very different uses, and prices range from 10 EUR to 400 EUR.",
    default="wireless headphones", budget_eur=(30, 80, 200), category="electronics")

_term("shoes", "broad", "shoes,shoe,chaussures,chaussure,sneakers,sneaker,baskets,basket,souliers,sabbat,sbbat,sabat,حذاء,احذية,أحذية,صباط,سباط",
      ("shoes", "chaussures", "sabat", "أحذية"), [
    opt("Men's running shoes", "men's running shoes", "running men,homme running,men running,chaussures running homme,sport homme", "running course jogging sport", fr="Running homme", ary="Sabat sport rajl", ar="جري رجال"),
    opt("Women's running shoes", "women's running shoes", "running women,femme running,chaussures running femme,sport femme", "running course jogging sport women femme", fr="Running femme", ary="Sabat sport nsa", ar="جري نساء"),
    opt("Men's casual sneakers", "men's sneakers", "men casual,sneakers homme,baskets homme,casual men,men sneakers,chaussures homme", "men homme casual sneakers baskets mens", fr="Baskets homme", ary="Sabat rajl", ar="رجالي"),
    opt("Women's casual sneakers", "women's sneakers", "women casual,sneakers femme,baskets femme,casual women,women sneakers,chaussures femme", "women femme casual sneakers baskets womens", fr="Baskets femme", ary="Sabat nsa", ar="نسائي"),
    opt("Formal shoes", "men's formal shoes", "formal,classic,chaussures de ville,chaussures classiques,dress shoes,oxford,derby,elegant", "formal classic ville dress oxford derby elegant mariage wedding", fr="Chaussures de ville", ary="Sabat classic", ar="رسمي"),
    opt("Kids' shoes", "kids shoes", "kids,children,enfant,enfants,chaussures enfant,school shoes,أطفال", "kids children enfant enfants child school", fr="Chaussures enfant", ary="Sabat dyal drari", ar="أطفال"),
], base="shoes", question="For whom and for what: **men**, **women** or **kids**, and **running**, **casual** or **formal**? Your size helps too.",
    why="Shoes differ by who wears them and what for (running, daily wear, formal), and the wrong type is the main reason people return them.",
    default="sneakers", category="fashion")

_term("tv", "broad", "tv,tvs,television,télévision,televisions,tele,télé,smart tv,téléviseur,televiseur,تلفاز,تلفزيون,شاشة تلفاز",
      ("TV", "télé", "tele", "تلفاز"), [
    opt("32 inch TV", "32 inch tv", "32,32 pouces,petite tv,small tv,small", "32 small petite pouces"),
    opt("43 inch Smart TV", "43 inch smart tv", "43,43 pouces,smart tv 43", "43"),
    opt("50-55 inch 4K TV", "55 inch 4k tv", "55,50,55 pouces,50 pouces,4k tv,4k", "55 50 4k uhd"),
    opt("65 inch+ TV", "65 inch tv", "65,75,65 pouces,big tv,grande tv,large tv", "65 75 big grande large"),
    opt("Gaming TV", "gaming tv 120hz", "gaming,120hz,ps5 tv,gamer", "gaming 120hz ps5 xbox gamer"),
], base="tv", question="Which TV: **32\"**, **43\" smart**, **50-55\" 4K**, **65\" or bigger**, or a **gaming** TV? Any budget in mind?",
    why="TV prices vary a lot with the screen size and the panel, and the size should fit the room and viewing distance.",
    default="smart tv", budget_eur=(250, 450, 900), category="electronics")

_term("speaker", "vague", "speaker,speakers,enceinte,enceintes,haut parleur,haut-parleur,مكبر صوت,سماعة بلوتوث", ("speaker", "enceinte", "enceinte", "مكبر صوت"), [
    opt("Bluetooth speaker", "bluetooth speaker", "portable speaker,enceinte bluetooth,enceinte portable,jbl", "bluetooth portable jbl"),
    opt("Soundbar", "soundbar", "barre de son,sound bar,tv speaker", "soundbar barre tv"),
    opt("PC / desktop speakers", "pc speakers", "enceintes pc,computer speakers,desktop speakers", "pc computer desktop ordinateur"),
    opt("Party / karaoke speaker", "party speaker karaoke", "enceinte soiree,enceinte karaoke,karaoke speaker,boombox", "party karaoke soiree boombox"),
    opt("Smart speaker", "smart speaker", "alexa,google home,enceinte connectee,assistant vocal", "smart alexa google voice"),
    opt("Home theater system", "home theater system", "home cinema,home cinéma,5.1", "theater cinema home 5.1"),
], base="speaker", question="Which speaker: a **Bluetooth** portable one, a **soundbar**, **PC speakers**, a **party / karaoke** speaker, a **smart speaker**, or a **home theater**?",
    why="Speakers range from pocket Bluetooth models to soundbars and home theaters, so the room and use matter.", category="electronics")

_term("jacket", "vague", "jacket,jackets,veste,vestes,blouson,manteau,coat,coats,jaket,جاكيت,معطف", ("jacket", "veste", "jaket", "جاكيت"), [
    opt("Winter jacket", "winter jacket", "veste d hiver,manteau d hiver,doudoune,puffer jacket,parka", "winter hiver puffer doudoune parka warm chaud"),
    opt("Leather jacket", "leather jacket", "veste en cuir,blouson cuir", "leather cuir"),
    opt("Rain jacket / windbreaker", "rain jacket", "coupe vent,coupe-vent,imperméable,impermeable,windbreaker", "rain pluie windbreaker coupe vent waterproof"),
    opt("Denim jacket", "denim jacket", "veste en jean,jean jacket", "denim jean jeans"),
    opt("Sports / track jacket", "sports jacket", "veste de sport,track jacket,survetement veste", "sport sports track"),
    opt("Kids' jacket", "kids jacket", "veste enfant,manteau enfant", "kids enfant children child"),
], base="jacket", question="Which jacket: **winter / puffer**, **leather**, **rain / windbreaker**, **denim**, **sports**, or for **kids**? Men's or women's?",
    why="Jackets are made for different weather and styles, and cuts differ for men, women and kids.", category="fashion")

_term("shirt", "vague", "shirt,shirts,chemise,chemises,t-shirt,tshirt,tee,قميص,تيشرت", ("shirt", "chemise", "chemise", "قميص"), [
    opt("Men's T-shirt", "men's t-shirt", "t-shirt homme,tee shirt homme,men tshirt,tshirt men", "tshirt t-shirt tee men homme"),
    opt("Men's dress shirt", "men's dress shirt", "chemise homme,chemise classique,formal shirt,chemise habillee", "dress formal classique chemise homme"),
    opt("Women's blouse / top", "women's blouse", "chemisier,blouse femme,top femme,women top", "blouse chemisier top women femme"),
    opt("Polo shirt", "polo shirt", "polo,polo homme,polo femme", "polo"),
    opt("Sports shirt / jersey", "sports jersey", "maillot,maillot de foot,football shirt,jersey,sport shirt", "jersey maillot football foot sport"),
    opt("Kids' T-shirt", "kids t-shirt", "t-shirt enfant,children tshirt", "kids enfant children child"),
], base="shirt", question="Which shirt: a **men's T-shirt**, a **dress shirt**, a **women's blouse**, a **polo**, a **sports jersey**, or a **kids'** one?",
    why="Shirts differ by style (casual, formal, sports) and by cut for men, women and kids.", category="fashion")

# ------------------------------------------------------------------ gift flow data
GIFT_ALIASES = {"gift", "gifts", "present", "presents", "cadeau", "cadeaux", "hdiya", "hadia", "hedya", "hdaya", "هدية", "هدايا"}
GIFT_RECIPIENTS: dict[str, tuple[str, str]] = {  # word -> (group, label)
    **{w: ("female", w) for w in ("wife", "girlfriend", "fiancee", "mom", "mum", "mother", "mommy", "sister", "grandma",
                                  "grandmother", "aunt", "woman", "lady", "femme", "copine", "maman", "mere", "mère",
                                  "soeur", "sœur", "grand-mere", "tante", "mra", "mrati", "lmra", "mama", "khti", "jedda",
                                  "زوجتي", "امي", "أمي", "اختي", "أختي", "جدتي", "صديقتي", "colleague_f")},
    **{w: ("male", w) for w in ("husband", "boyfriend", "fiance", "dad", "father", "daddy", "brother", "grandpa",
                                "grandfather", "uncle", "man", "guy", "mari", "copain", "papa", "pere", "père", "frere",
                                "frère", "grand-pere", "oncle", "rajli", "ra9li", "baba", "khoya", "jeddi",
                                "زوجي", "ابي", "أبي", "اخي", "أخي", "جدي", "صديقي")},
    **{w: ("kid", w) for w in ("son", "daughter", "kid", "kids", "child", "children", "baby", "boy", "girl", "niece",
                               "nephew", "toddler", "enfant", "enfants", "fils", "fille", "bebe", "bébé", "garcon",
                               "garçon", "wldi", "bnti", "ولدي", "بنتي", "طفل", "طفلتي")},
    **{w: ("neutral", w) for w in ("friend", "friends", "boss", "colleague", "coworker", "teacher", "ami", "amie",
                                   "collegue", "collègue", "patron", "sahbi", "sa7bi", "صديق", "مديري")},
}
GIFT_OCCASIONS = {"birthday", "anniversary", "wedding", "eid", "christmas", "graduation", "valentine", "valentines",
                  "mother's day", "father's day", "anniversaire", "mariage", "noel", "noël", "aid", "عيد", "ميلاد",
                  "zawaj", "3id", "3ids", "azdiyad"}

_BROWSE = (opt("Perfume", "perfume"), opt("Watches", "watches"), opt("Wireless earbuds", "wireless earbuds"), opt("Handbags", "handbags"))
_GIFT_THEN: dict[str, tuple[Option, ...]] = {
    "beauty": (opt("Perfume", "perfume", "parfum,perfume gift"), opt("Skincare set", "skincare gift set", "soin visage,skincare"),
               opt("Makeup set", "makeup gift set", "maquillage,makeup,palette"), opt("Argan beauty set", "argan oil gift set", "coffret argan,argan"),
               opt("Hair dryer / straightener", "hair dryer", "seche cheveux,lisseur,hair straightener")),
    "jewelry": (opt("Gold / silver necklace", "necklace", "collier,bracelet,jewelry,jewellery,bijoux,necklace"), opt("Elegant watch", "women's watch", "montre,watch,montre femme"),
                opt("Earrings", "earrings", "boucles d oreilles,earring"), opt("Bracelet", "bracelet", "bracelet,bangle")),
    "fashion": (opt("Handbag", "handbag", "sac a main,sac,bag,purse"), opt("Scarf / hijab", "scarf", "echarpe,foulard,hijab,voile"),
                opt("Sneakers", "sneakers", "baskets,shoes,chaussures"), opt("Sunglasses", "sunglasses", "lunettes de soleil,lunettes,glasses")),
    "home": (opt("Coffee / tea machine", "coffee machine", "machine a cafe,cafetiere,tea maker,electric kettle"), opt("Cookware set", "cookware set", "casseroles,batterie de cuisine,cooking pots"),
             opt("Scented candles", "scented candles", "bougies,bougie parfumee,candles"), opt("Decor", "home decor", "decoration,deco,decor,vase,cadre")),
    "tech": (opt("Wireless earbuds", "wireless earbuds", "ecouteurs,airpods,earphones"), opt("Smartwatch", "smartwatch", "montre connectee,apple watch"),
             opt("Power bank", "power bank", "batterie externe,powerbank"), opt("Bluetooth speaker", "bluetooth speaker", "enceinte,speaker,jbl"), opt("Tablet", "tablet", "tablette,ipad")),
    "male_watch": (opt("Men's watch", "men's watch", "montre homme,watch,montre"), opt("Leather wallet", "leather wallet", "portefeuille,wallet"),
                   opt("Belt", "men's leather belt", "ceinture,belt"), opt("Sunglasses", "sunglasses", "lunettes,glasses")),
    "grooming": (opt("Perfume", "men's perfume", "parfum,perfume,cologne"), opt("Beard trimmer", "beard trimmer", "tondeuse barbe,trimmer,tondeuse"),
                 opt("Shaving kit", "shaving kit", "rasoir,razor,coffret rasage"), opt("Grooming set", "men's grooming gift set", "coffret,gift set")),
    "sport": (opt("Running shoes", "running shoes", "baskets,shoes,sport shoes"), opt("Fitness tracker", "fitness tracker", "smartband,bracelet connecte"),
              opt("Sports bag", "gym bag", "sac de sport,bag"), opt("Football / sports gear", "football", "ballon,foot,maillot")),
    "toys": (opt("Educational toys", "educational toys", "educatif,jouets educatifs"), opt("LEGO / building blocks", "lego", "construction,blocks"),
             opt("Dolls", "dolls", "poupee,barbie"), opt("Remote control car", "remote control car", "voiture telecommandee,rc car")),
    "kidsclothes": (opt("Kids' sneakers", "kids sneakers", "baskets,shoes,chaussures enfant"), opt("Kids' clothes set", "kids clothes set", "vetements enfant,clothes,tenue"),
                    opt("Backpack", "backpack", "sac a dos,cartable,school bag"), opt("Pajamas", "kids pajamas", "pyjama,pajamas")),
    "school": (opt("School backpack", "school backpack", "cartable,sac a dos,backpack"), opt("Stationery set", "stationery set", "fournitures,trousse,stationery"),
               opt("Kids' books", "kids books", "livres,books,livre enfant"), opt("Pencil case set", "pencil case", "trousse,pencil")),
    "kidstech": (opt("Kids' tablet", "kids tablet", "tablette enfant,tablet"), opt("Kids' smartwatch", "kids smartwatch", "montre enfant,watch"),
                 opt("Headphones for kids", "kids headphones", "casque enfant,headphones"), opt("Gaming console", "gaming console", "console,ps5,nintendo switch")),
}


def _interest(label: str, then_key: str, aliases: str = "", hints: str = "", **loc: str) -> Option:
    return opt(label, label.lower(), aliases, hints, then=_GIFT_THEN[then_key], **loc)


GIFT_INTERESTS: dict[str, tuple[Option, ...]] = {
    "female": (_interest("Beauty & perfume", "beauty", "beauty,perfume,parfum,skincare,makeup,maquillage,beaute,beauté,تجميل", "beauty perfume parfum skincare makeup maquillage beaute", fr="Beauté & parfum"),
               _interest("Jewelry & watches", "jewelry", "jewelry,jewellery,bijoux,watches,montres,necklace,collier,مجوهرات", "jewelry jewellery bijoux watches montres necklace collier bracelet", fr="Bijoux & montres"),
               _interest("Fashion & bags", "fashion", "fashion,mode,clothes,vetements,bags,sacs,handbag,scarf,hijab", "fashion mode clothes vetements bags sacs handbag scarf hijab shoes", fr="Mode & sacs"),
               _interest("Home & kitchen", "home", "home,kitchen,maison,cuisine,decor,deco,coffee,cooking", "home kitchen maison cuisine decor deco cooking coffee tea", fr="Maison & cuisine"),
               _interest("Tech & gadgets", "tech", "tech,gadgets,electronics,phone,high tech,technologie", "tech gadgets electronics earbuds smartwatch technologie", fr="High-tech")),
    "male": (_interest("Watches & accessories", "male_watch", "watches,watch,montres,wallet,belt,accessories,accessoires", "watches watch montres wallet belt accessories accessoires", fr="Montres & accessoires"),
             _interest("Tech & gadgets", "tech", "tech,gadgets,electronics,phone,technologie,high tech", "tech gadgets electronics earbuds smartwatch technologie gaming", fr="High-tech"),
             _interest("Perfume & grooming", "grooming", "perfume,parfum,grooming,beard,barbe,shaving", "perfume parfum grooming beard barbe shaving cologne", fr="Parfum & soin"),
             _interest("Sports & outdoor", "sport", "sport,sports,fitness,football,running,outdoor,gym", "sport sports fitness football running outdoor gym", fr="Sport"),
             _interest("Fashion & shoes", "fashion", "fashion,mode,shoes,chaussures,clothes,vetements", "fashion mode shoes chaussures clothes vetements", fr="Mode & chaussures")),
    "kid": (_interest("Toys & games", "toys", "toys,games,jouets,jeux,lego,dolls", "toys games jouets jeux lego dolls puzzle", fr="Jouets & jeux"),
            _interest("Clothes & shoes", "kidsclothes", "clothes,shoes,vetements,chaussures,sneakers", "clothes shoes vetements chaussures sneakers", fr="Vêtements & chaussures"),
            _interest("School & books", "school", "school,books,ecole,livres,stationery,fournitures", "school books ecole livres stationery fournitures backpack", fr="École & livres"),
            _interest("Tech for kids", "kidstech", "tech,tablet,console,electronics,gaming", "tech tablet console electronics gaming ps5", fr="High-tech enfant")),
    "neutral": (_interest("Beauty & perfume", "beauty", "beauty,perfume,parfum,skincare,makeup", "beauty perfume parfum skincare makeup", fr="Beauté & parfum"),
                _interest("Tech & gadgets", "tech", "tech,gadgets,electronics,phone,technologie", "tech gadgets electronics earbuds smartwatch", fr="High-tech"),
                _interest("Home & kitchen", "home", "home,kitchen,maison,cuisine,decor", "home kitchen maison cuisine decor coffee", fr="Maison & cuisine"),
                _interest("Fashion & accessories", "fashion", "fashion,mode,accessories,bags,watches,jewelry", "fashion mode accessories bags watches jewelry", fr="Mode & accessoires")),
}


def gift_term(group: str) -> Term:
    """A Term for the gift flow of one recipient group (interests, then concrete product categories)."""
    return Term(key="gift", level="gift", aliases=frozenset(norm(a) for a in GIFT_ALIASES),
                names={"en": "gift", "fr": "cadeau", "ary": "hdiya", "ar": "هدية"},
                options=GIFT_INTERESTS.get(group) or GIFT_INTERESTS["neutral"], base="gift",
                why="A gift is easy to get right once I know your budget and what the person enjoys.")


# ------------------------------------------------------------------ alias index / detection
def _sing(t: str) -> str:
    return t[:-1] if len(t) > 3 and t.endswith("s") and not t.endswith("ss") else t


_ALIAS_INDEX: dict[str, str] = {}
for _k, _t in TERMS.items():
    for _a in _t.aliases:
        _ALIAS_INDEX.setdefault(_a, _k)
        _ALIAS_INDEX.setdefault(" ".join(_sing(w) for w in _a.split()), _k)


def lookup(words: list[str]) -> str | None:
    """The term key when `words` (already without filler) is exactly one alias."""
    if not words:
        return None
    joined = " ".join(words)
    return _ALIAS_INDEX.get(joined) or _ALIAS_INDEX.get(" ".join(_sing(w) for w in words))


@dataclass
class Detection:
    term: Term
    shown: str  # the user's own word(s) for it ("oil", "huile")
    extras: list[str] = field(default_factory=list)  # other content words the message had
    direct: Option | None = None  # the extras already pick an option ("oil for my toyota" -> engine oil)


def _find_alias_span(words: list[str]) -> tuple[str, int, int] | None:
    """(term key, start, end) of the longest alias inside `words`."""
    for n in range(min(3, len(words)), 0, -1):
        for i in range(0, len(words) - n + 1):
            key = lookup(words[i:i + n])
            if key:
                return key, i, i + n
    return None


def find(message: str, ex_phrase: str = "") -> Detection | None:
    """Is `message` about ONE vague / broad term, with nothing that already makes it specific?
    None -> not ambiguous (specific product, several words, another category...)."""
    if re.match(r"^(?:i m|i am|im|je suis)\s+(?!looking|searching|after|trying|in need|besoin)", norm(message)):
        return None  # "I'm a fan": a statement about the user, not a product
    candidates = []
    if ex_phrase:
        candidates.append(ex_phrase)
    candidates.append(message)
    for text in candidates:
        words = [w for w in toks(text) if w not in _STOP and w not in _MODIFIERS and w not in _PLACES]
        if not words or len(words) > 5:
            continue
        span = _find_alias_span(words)
        if not span:
            continue
        key, i, j = span
        term = TERMS[key]
        extras = words[:i] + words[j:]
        shown = " ".join(words[i:j])
        if not extras:
            return Detection(term, shown)
        if term.level == "broad":
            continue  # "gaming laptop", "wireless headphones": already specific
        opt_keys = set()
        for o in term.all_options():
            opt_keys |= o.keys()
        opt_keys -= term.term_words()
        if any(e in opt_keys for e in extras):
            continue  # "olive oil", "engine oil": specific enough, the normal pipeline offers it
        hit = match_option(term, " ".join(extras), allow_hints_only=True)
        if hit:
            return Detection(term, shown, extras, direct=hit[0])
        continue  # "red case", "samsung charger": the user said something specific, trust it
    return None


# ------------------------------------------------------------------ resolving a reply against options
def _key_match(tok: str, keys: set[str]) -> bool:
    if tok in keys:
        return True
    if len(tok) >= 5:
        return any(len(k) >= 5 and difflib.SequenceMatcher(None, tok, k).ratio() >= 0.86 for k in keys)
    return False


def match_option(term: Term, text: str, options: list[Option] | None = None, *,
                 allow_hints_only: bool = False) -> tuple[Option, list[str]] | None:
    """Map a reply / quick-reply tap to one of the options (fuzzy, multilingual). Returns (option, extra words the
    reply added beyond the option's own phrase) or None."""
    options = options if options is not None else term.all_options()
    n = norm(text)
    if not n:
        return None
    if n.isdigit() and 1 <= int(n) <= len(options) and options is not None and len(n) == 1:
        return options[int(n) - 1], []
    for o in options:  # exact label / query / alias
        if n in o.phrases():
            return o, []
    drop = term.term_words()
    ct = [t for t in toks(text) if t not in _STOP and t not in _PLACES]
    core = [t for t in ct if t not in drop]
    if not core:
        return None
    best: tuple[float, int, Option] | None = None
    for idx, o in enumerate(options):
        keys = o.keys() - drop
        hints = set(o.hints)
        in_keys = [t for t in core if _key_match(t, keys)]
        in_hints = [t for t in core if t in hints and t not in in_keys]
        if allow_hints_only:
            score = 0.7 if in_hints and not in_keys else 0.0
        elif in_keys:
            score = 0.6 + 0.4 * len(in_keys) / len(core)
            if len(in_keys) == len(core):
                score += 0.05 * len(in_keys) / max(1, len(keys))
        elif in_hints:
            score = 0.6 + 0.1 * len(in_hints) / len(core)
        else:
            score = 0.0
        if score >= 0.6 and (best is None or score > best[0] + 1e-9):
            best = (score, idx, o)
    if not best:
        return None
    o = best[2]
    own = set(toks(o.query)) | set(toks(o.label))
    okeys = o.keys()
    extras = [t for t in core if t not in own and t not in okeys and t not in drop]
    return o, extras


def is_prepositional(text: str) -> bool:
    return bool(_PREPOSITIONAL.match(text.strip()))
