"""Small-talk engine of the rule-based chat path (the LLM path has its own memory in agent.py).

The assistant talks like a friendly person AND steers back to shopping: every reply ends with a (varied) shopping
question. It remembers what the user shares (name, country, likes): facts are stored in `profiles.memory`
(jsonb, migration 20261217000100_profile_memory.sql; everything here also works from the conversation history
when that column doesn't exist yet).

  extract_facts(text)            -> {"name": "Nabil", "country": "Morocco", "likes": [...]}   (only what was said)
  known_facts(memory, history)   -> memory + facts found in the user's earlier messages
  respond(text, history, ...)    -> Reply | None   (None = not small talk, the normal classifier decides)
  fallback(history, ...)         -> friendly "I'm not sure I got that, but I'm great at finding products..."

Compound messages work ("my name is nabil and you?" = nice to meet you + who I am + shopping question).
Languages: en, fr, ar, de, es and Latin-script Darija ("ary"); other languages get English.
"""
# ruff: noqa: E501  (reply texts and regex tables are data)

import re
from dataclasses import dataclass

from app.core import intent as intent_mod
from app.core import lang as lang_mod

BOT = "AI Shop Assistant"


@dataclass
class Reply:
    text: str
    topics: list[str]


# ------------------------------------------------------------------ facts
_STOP = set("""and or but you u what who how i im i'm a an the from in at on with for to not no so very really just also
still here there looking searching trying thinking going wondering interested new back ready sure sorry happy sad tired
bored fine good great ok okay hungry angry busy glad confused curious student shopping buying bad well alright doing
feeling cold hot ill sick lost late early old young poor rich free alone single married done home online awake nervous
excited stressed worried lazy cool nice fit hurt fed it this that me my your his her he she we they is are was be been
want need wanna gonna can will would should let lets please thanks thank yes yeah nope nah maybe never always
bghit bghina kanbghi 3ndi mzyan mzyana labas bikhir jay jaya mashi ghadi hna hnaya khayb 3yan mghribi mgharbi jazairi
tounsi masri men mn f li dyal chi wach kifach chno chnou ghir daba wakha safi hamdullah hamdulillah
je suis un une le la les de du des et ou mais tu vous moi ici bien fatigué content triste
ich bin ein eine der die das und oder aber du hier gut müde
soy un una el los las y o pero tú yo aquí bien cansado""".split())
_NAME_WORD = r"([^\W\d_][^\s,.!?;:()\"]{1,24})(?:\s+([^\W\d_][^\s,.!?;:()\"]{1,24}))?"
# strong: the user says it is their name; weak: "I'm X" (could be an adjective / a verb: needs more checks)
_NAME_STRONG = re.compile(
    r"(?:\bmy\s+(?:first\s+)?name\s*(?:is|'s|’s)|\bname\s+is|\bcall\s+me|\bthey\s+call\s+me|\bpeople\s+call\s+me|"
    r"\bi\s+am\s+called|\bi'm\s+called|\bje\s+m'?appelle|\bje\s+me\s+nomme|\bmoi\s+c'?est|\bmon\s+(?:pr[ée]nom|nom)\s+"
    r"(?:est|c'est)|\bappelle[- ]moi|\bich\s+hei(?:ß|ss)e|\bmein\s+name\s+ist|\bnenn\s+mich|\bme\s+llamo|"
    r"\bmi\s+nombre\s+es|\bll[aá]mame|\bsmiti|\basmiti|\bismi|\besmi|\bsmyti|اسمي|إسمي)\s+" + _NAME_WORD,
    re.IGNORECASE)
_NAME_WEAK = re.compile(r"(?:\bi\s*am|\bi'm|\bim|\bje\s+suis|\bich\s+bin|\bsoy|\bana)\s+" + _NAME_WORD, re.IGNORECASE)
_NO_NAME_SUFFIX = ("ing", "ed", "ly", "ful", "less", "ous")
_COUNTRY = re.compile(r"(?:\bi\s*(?:am|'m)\s+from|\bi\s+live\s+in|\bi'm\s+in|\bje\s+viens\s+d[eu']|\bj'habite\s+(?:en|au|à|a)|"
                      r"\bich\s+komme\s+aus|\bich\s+wohne\s+in|\bsoy\s+de|\bvivo\s+en|\bana\s+(?:men|mn)|\bkansken\s+f|"
                      r"\bfrom)\s+(?:the\s+)?([^\W\d_][\w\s]{1,24}?)(?:[.,!?]|\s+and\b|\s+et\b|$)", re.IGNORECASE)
_COUNTRY_WORDS = {name.lower().removeprefix("the "): name.removeprefix("the ") for name in lang_mod.COUNTRY_NAMES.values()}
_COUNTRY_WORDS |= {"maroc": "Morocco", "algérie": "Algeria", "algerie": "Algeria", "tunisie": "Tunisia",
                   "allemagne": "Germany", "espagne": "Spain", "marokko": "Morocco", "marruecos": "Morocco",
                   "deutschland": "Germany", "españa": "Spain", "egypte": "Egypt", "usa": "US", "uk": "UK"}
_LIKES = re.compile(r"\bi\s+(?:really\s+)?(?:like|love|prefer|enjoy|am\s+into|collect)\s+(?!to\s+(?:buy|find|get|shop)|"
                    r"you\b|it\b|this\b|that\b|talking\b|chatting\b)([a-z][a-z' -]{2,30}?)\s*(?:[.,!?]|\band\b|$)",
                    re.IGNORECASE)


def _clean_name(first: str, second: str | None, original: str, weak: bool) -> str | None:
    w1 = first.strip("'’-")
    low = w1.lower()
    if not 2 <= len(w1) <= 24 or not re.fullmatch(r"[^\W\d_][\w'’-]*", w1, re.UNICODE) or low in _STOP:
        return None
    if weak and not w1[0].isupper():
        # "i'm nabil": fine; "i'm waiting", "i am happy", "ana bghit": not names
        if low.endswith(_NO_NAME_SUFFIX) or len(original.split()) > 3:
            return None
    name = w1[0].upper() + w1[1:] if w1.islower() else w1
    if second and second[0].isupper() and second.lower() not in _STOP and re.fullmatch(r"[^\W\d_][\w'’-]*", second):
        name += " " + second
    return name


def strip_intro(text: str) -> str:
    """'I'm Nabil and I want argan oil' -> 'I want argan oil' (the name clause is not part of the product)."""
    for pat, weak in ((_NAME_STRONG, False), (_NAME_WEAK, True)):
        m = pat.search(text)
        if m and _clean_name(m.group(1), m.group(2), text, weak):
            rest = (text[: m.start()] + " " + text[m.end():]).strip()
            rest = re.sub(r"^\W*(?:and|et|und|y|w)\b\W*", "", rest, flags=re.IGNORECASE).strip()
            return rest or text
    return text


def extract_name(text: str) -> str | None:
    """'my name is nabil and you?' -> 'Nabil'; 'i'm looking for a laptop' -> None."""
    for pat, weak in ((_NAME_STRONG, False), (_NAME_WEAK, True)):
        m = pat.search(text)
        if m:
            n = _clean_name(m.group(1), m.group(2), text, weak)
            if n:
                return n
    return None


def extract_facts(text: str) -> dict:
    """Facts the user shares in this message: name, country (a name, e.g. 'Morocco'), likes (list)."""
    facts: dict = {}
    name = extract_name(text)
    if name:
        facts["name"] = name
    m = _COUNTRY.search(text)
    if m:
        c = _COUNTRY_WORDS.get(m.group(1).strip().lower())
        if c:
            facts["country"] = c
    likes = [m.group(1).strip().lower() for m in _LIKES.finditer(text)]
    likes = [x for x in likes if x and len(x.split()) <= 4]
    if likes:
        facts["likes"] = likes[:3]
    return facts


def merge_memory(memory: dict | None, facts: dict) -> dict:
    out = dict(memory or {})
    for k, v in facts.items():
        if k == "likes":
            out["likes"] = list(dict.fromkeys([*v, *(out.get("likes") or [])]))[:8]
        elif v:
            out[k] = v
    return out


def known_facts(memory: dict | None, history: list[dict] | None) -> dict:
    """Stored memory, completed (older keys win less) by what the user said earlier in this conversation."""
    facts: dict = {}
    for h in history or []:
        if h.get("role") == "user" and h.get("content"):
            facts = merge_memory(facts, extract_facts(str(h["content"])))
    return merge_memory(facts, {k: v for k, v in (memory or {}).items() if v})


def facts_line(facts: dict) -> str:
    bits = []
    if facts.get("name"):
        bits.append(f"name: {facts['name']}")
    if facts.get("country"):
        bits.append(f"country: {facts['country']}")
    if facts.get("likes"):
        bits.append("likes: " + ", ".join(facts["likes"]))
    return "; ".join(bits)


# ------------------------------------------------------------------ language
_DARIJA = {"salam", "slm", "labas", "bghit", "bghina", "chno", "chnou", "wach", "kifach", "smiti", "smitek", "ismi",
           "mzyan", "hamdullah", "hamdulillah", "wakha", "safi", "daba", "3afak", "shukran", "choukran", "bzaf",
           "kidayr", "kidayra", "nta", "nti", "ana", "dyal", "mrhba", "marhba", "bslama", "besslama", "khouya",
           "khoya", "sahbi", "sa7bi", "3ndi", "fin", "chkoun", "chkon", "3lach", "machi", "mashi", "katnsa7", "wa7ed",
           "m3qoul", "ma3qoul", "ghalat", "ghalt", "bla", "katn9ter7"}


def reply_language(text: str) -> str:
    base = lang_mod.detect(text)
    words = set(re.findall(r"[a-z0-9']+", text.lower()))
    if base in ("en", "fr") and words & (_DARIJA - {"ana", "fin", "nta", "nti"}):
        return "ary"
    return base


# ------------------------------------------------------------------ detectors
_RECALL = re.compile(
    r"(?:what(?:'s|\s+is|s)\s+my\s+name|do\s+you\s+(?:know|remember)\s+(?:my\s+name|who\s+i\s+am|me)\b|who\s+am\s+i\b|"
    r"you\s+(?:know|remember)\s+my\s+name|tell\s+me\s+my\s+name|"
    r"comment\s+je\s+m'?appelle|quel\s+est\s+mon\s+(?:nom|pr[ée]nom)|tu\s+(?:connais|te\s+souviens\s+de)\s+(?:mon|moi)|"
    r"wie\s+hei(?:ß|ss)e\s+ich|wei(?:ß|ss)t\s+du\s+(?:wie\s+ich|meinen)|c[oó]mo\s+me\s+llamo|sabes\s+mi\s+nombre|"
    r"chno\s+(?:smiti|ismi)|chnou\s+(?:smiti|ismi)|achno\s+(?:smiti|ismi)|wach\s+(?:3arfni|kat3rafni|kat3arfni)|"
    r"ما\s+هو\s+اسمي|شنو\s+اسمي|ما\s+اسمي|هل\s+تعرفني)", re.IGNORECASE)
_ASK_NAME = re.compile(
    r"(?:\bwhat(?:'s|\s+is|s)\s+your\s+name\b|\bwhat\s+should\s+i\s+call\s+you\b|\byour\s+name\b|"
    r"\band\s+(?:you|u|yourself)\s*[?!.\s]*$|\bwhat\s+about\s+you\b|\bhow\s+about\s+you\b|\bwho\s+r\s+u\b|"
    r"\bcomment\s+(?:tu\s+t'?appelles|vous\s+appelez[- ]vous|t'appelles[- ]tu)|\bton\s+nom\b|\bton\s+pr[ée]nom\b|"
    r"\bet\s+(?:toi|vous)\s*[?!.\s]*$|\bwie\s+hei(?:ß|ss)t\s+du\b|\bdein\s+name\b|\bund\s+(?:du|dir)\s*[?!.\s]*$|"
    r"\bc[oó]mo\s+te\s+llamas\b|\by\s+t[uú]\s*[?!.\s]*$|\btu\s+nombre\b|"
    r"\bchno\s+smitek\b|\bchnou\s+smitek\b|\bsmitk\b|\bsmitek\b|\bw\s*(?:nta|nti)\s*\??\s*$|\bwnta\b|\bwnti\b|"
    r"\bchkoun\s+nta\b|"
    r"ما\s+اسمك|شنو\s+اسمك|اسمك|وأنت\s*[؟?]?\s*$|وانت\s*[؟?]?\s*$)", re.IGNORECASE)
_HOW = re.compile(
    r"(?:\bhow\s+(?:are|r)\s+(?:you|u)\b|\bhow'?s\s+it\s+going\b|\bhow\s+are\s+things\b|\bwhat'?s\s+up\b|\bwassup\b|"
    r"\bhow\s+do\s+you\s+do\b|\bhow\s+is\s+your\s+day\b|\bhow\s+you\s+doing\b|"
    r"\bcomment\s+(?:vas[- ]tu|allez[- ]vous|[cç]a\s+va)\b|\b[cç]a\s+va\s*\??\s*$|\bwie\s+geht'?s\b|\bwie\s+geht\s+es\b|"
    r"\bc[oó]mo\s+est[aá]s\b|\bqu[eé]\s+tal\b|\blabas\b|\bkidayr\b|\bkif\s+dayr\b|\bkifach\s+nta\b|\bki\s+dayr\b|"
    r"كيف\s+حالك|كيفك|شلونك|كيف\s+الحال|اخبارك|أخبارك|لباس)", re.IGNORECASE)
_BOT_Q = re.compile(r"\b(?:are|r)\s+(?:you|u)\s+(?:a\s+|an\s+)?(?:bot|robot|human|real|real\s+person|ai|machine|"
                    r"chatgpt|person|alive)\b|\bt'?es\s+(?:un|une)\s+(?:robot|bot|humain|ia)\b|\bbist\s+du\s+(?:ein\s+)?"
                    r"(?:roboter|bot|mensch)\b|\beres\s+(?:un\s+)?(?:robot|humano|persona)\b|\bnta\s+(?:robot|bot)\b|"
                    r"هل\s+أنت\s+(?:روبوت|انسان|إنسان)", re.IGNORECASE)
_ABOUT = re.compile(r"\b(?:who\s+are\s+you|what\s+are\s+you|what\s+can\s+you\s+do|what\s+do\s+you\s+do|"
                    r"how\s+do\s+you\s+work|how\s+does\s+(?:this|it|the\s+app)\s+work|what\s+is\s+this|"
                    r"introduce\s+yourself|tell\s+me\s+about\s+yourself|"
                    r"qui\s+(?:es|êtes)[- ]?(?:tu|vous)|que\s+sais[- ]tu\s+faire|wer\s+bist\s+du|was\s+kannst\s+du|"
                    r"qui[eé]n\s+eres|qu[eé]\s+puedes\s+hacer|chkoun\s+nta|chno\s+kat9dar)\b", re.IGNORECASE)
_THANKS = re.compile(r"\b(?:thanks?|thank\s+(?:you|u)|thx|ty|cheers|appreciate\s+it|merci|danke|gracias|chokran|"
                     r"shukran|shokran|choukran)\b|شكرا|شكراً", re.IGNORECASE)
_BYE = re.compile(r"^\W*(?:bye+|goodbye|good\s*night|see\s+(?:you|ya)|cya|later|au\s+revoir|[àa]\s+bient[ôo]t|tsch[üu]ss|"
                  r"adi[óo]s|hasta\s+luego|bslama|besslama|ma3a\s+salama)\b|مع\s+السلامة", re.IGNORECASE)
_ACK = re.compile(r"^\W*(?:ok(?:ay)?|k|cool|nice|great|perfect|awesome|got\s+it|alright|sure|fine|good|lol|haha+|wow|"
                  r"yes|yeah|yep|no|nope|nah|hmm+|d'accord|dacc?|super|génial|genial|klar|gut|vale|bueno|wakha|safi|"
                  r"mzyan|تمام|حسنا|حسناً)[\s\W]*$", re.IGNORECASE)
_COMPLIMENT = re.compile(r"\b(?:you(?:'re|\s+are|r)?|u\s+r|ur)\s+(?:so\s+|very\s+|really\s+)?(?:smart|clever|great|awesome|"
                         r"amazing|the\s+best|helpful|nice|cool|funny|good|brilliant|cute|kind)\b|\bgood\s+(?:bot|job)\b|"
                         r"\bwell\s+done\b|\bi\s+like\s+you\b|\bnice\s+(?:one|work|job)\b|\btu\s+es\s+(?:g[ée]nial|super|"
                         r"intelligent)\b|\bdu\s+bist\s+(?:toll|klug|super)\b|\beres\s+(?:genial|incre[ií]ble)\b|"
                         r"\bnta\s+(?:mzyan|zwin|3abqari)\b|انت\s+(?:ذكي|رائع|جميل)", re.IGNORECASE)
_JOKE = re.compile(r"\b(?:tell\s+me\s+a\s+joke|a\s+joke|joke\s+please|make\s+me\s+laugh|something\s+funny|"
                   r"raconte[- ]moi\s+une\s+blague|une\s+blague|erz[äa]hl\s+(?:mir\s+)?(?:einen\s+)?witz|cu[eé]ntame\s+un\s+chiste|"
                   r"nokta|nkta)\b|نكتة", re.IGNORECASE)
_ORIGIN = re.compile(r"\b(?:where\s+(?:are\s+you|do\s+you)\s+(?:from|live)|where\s+r\s+u\s+from|"
                     r"o[uù]\s+(?:es-tu|habites-tu|vis-tu)|d'o[uù]\s+viens[- ]tu|woher\s+kommst\s+du|"
                     r"de\s+d[oó]nde\s+eres|mn\s+fin\s+nta|men\s+fin\s+nta|fin\s+kat(?:skn|sken))\b", re.IGNORECASE)
_CREATOR = re.compile(r"\b(?:who\s+(?:made|created|built|developed|programmed|owns)\s+(?:you|u)|who'?s\s+your\s+"
                      r"(?:creator|maker|developer|owner|boss)|qui\s+t'?a\s+(?:cr[ée]{1,2}|fait|d[ée]velopp[ée])|"
                      r"wer\s+hat\s+dich\s+(?:gemacht|erstellt|programmiert)|qui[eé]n\s+te\s+(?:cre[oó]|hizo)|"
                      r"chkoun\s+(?:li\s+)?(?:dar|sawb|khdm)ek)\b", re.IGNORECASE)
_LOVE = re.compile(r"\b(?:i\s+love\s+you|love\s+you|je\s+t'aime|ich\s+liebe\s+dich|te\s+quiero|kanbghik)\b", re.IGNORECASE)
_GREET = re.compile(r"^\W*(?:hi+|hello+|hey+|hiya|yo|howdy|hallo|salut|salam|bonjour|bonsoir|hola|ciao|marhaba|ahlan|"
                    r"coucou|slm|good\s+(?:morning|afternoon|evening|day)|guten\s+(?:tag|morgen|abend)|buenos\s+d[ií]as|"
                    r"مرحبا|السلام\s+عليكم|سلام|اهلا|أهلا)\b(?:\s+(?:there|bro|man|friend|buddy|again|all))?[\s\W]*$",
                    re.IGNORECASE)


# ------------------------------------------------------------------ texts: topic -> language -> variants
def _t(en: list[str], fr=None, ar=None, de=None, es=None, ary=None) -> dict[str, list[str]]:
    return {"en": en, "fr": fr or en, "ar": ar or en, "de": de or en, "es": es or en, "ary": ary or fr or en}


NUDGES = {
    "en": ["What product are you looking for today?", "What can I help you find?",
           "Got something on your shopping list?", "Tell me what you'd like to buy and I'll find the best deals.",
           "Is there a product you'd like me to look up?"],
    "fr": ["Quel produit cherchez-vous aujourd'hui ?", "Que puis-je vous aider à trouver ?",
           "Un produit en tête ? Dites-moi lequel et je m'en occupe.", "Vous voulez que je cherche quelque chose ?"],
    "ar": ["ما المنتج الذي تبحث عنه اليوم؟", "ماذا يمكنني أن أجد لك؟", "هل هناك منتج تريد أن أبحث لك عنه؟"],
    "de": ["Welches Produkt suchst du heute?", "Was kann ich für dich finden?",
           "Hast du etwas auf deiner Einkaufsliste?", "Sag mir, was du kaufen möchtest, und ich suche die besten Angebote."],
    "es": ["¿Qué producto buscas hoy?", "¿Qué puedo ayudarte a encontrar?", "¿Tienes algo en tu lista de compras?",
           "Dime qué quieres comprar y busco las mejores ofertas."],
    "ary": ["Chno bghiti tqleb 3lih lyoum?", "Chno nqdar nlqa lik?", "3ndek chi produit f balek? Gul liya o ana n9lleb.",
            "Chno bghiti tchri? Gul liya smiyto."],
}

TOPICS: dict[str, dict[str, list[str]]] = {
    "intro": _t(["Nice to meet you, {name}!", "Great to meet you, {name}!", "Pleasure to meet you, {name}!",
                 "Welcome, {name}, glad you're here!"],
                ["Enchanté, {name} !", "Ravi de faire votre connaissance, {name} !", "Bienvenue, {name} !"],
                ["تشرفنا يا {name}!", "أهلاً بك يا {name}!"],
                ["Freut mich, {name}!", "Schön, dich kennenzulernen, {name}!"],
                ["¡Encantado, {name}!", "¡Mucho gusto, {name}!"],
                ["Metsharfin, {name}!", "Mrhba bik a {name}!", "Farhan bik, {name}!"]),
    "bot_name": _t(["I'm " + BOT + ", your shopping buddy.", "Me? I'm " + BOT + ".", "People call me " + BOT + "."],
                   ["Moi, c'est " + BOT + ", votre assistant shopping.", "Je suis " + BOT + "."],
                   ["أنا " + BOT + "، مساعدك في التسوق."], ["Ich bin " + BOT + ", dein Einkaufsassistent."],
                   ["Yo soy " + BOT + ", tu asistente de compras."], ["Ana " + BOT + ", sa7bek f tsawwuq."]),
    "recall_known": _t(["Your name is {name}.", "You told me your name is {name}.", "That's {name}, right?",
                        "{name}, of course I remember!"],
                       ["Vous vous appelez {name}.", "Vous m'avez dit que vous êtes {name}."],
                       ["اسمك {name}."], ["Du heißt {name}."], ["Te llamas {name}."], ["Smitek {name}."]),
    "recall_unknown": _t(["I don't think you've told me your name yet, but I'd love to know it!",
                          "You haven't told me your name yet. You can tell me anytime!"],
                         ["Vous ne m'avez pas encore dit votre prénom, mais je serais ravi de le connaître !"],
                         ["لم تخبرني باسمك بعد، يسعدني أن أعرفه!"],
                         ["Du hast mir deinen Namen noch nicht gesagt, ich würde ihn gern wissen!"],
                         ["Aún no me has dicho tu nombre, ¡me encantaría saberlo!"],
                         ["Mazal ma gultich liya smitek, gulha liya!"]),
    "how_are_you": _t(["I'm doing great, thanks for asking!", "All good here, thanks!",
                       "Feeling fantastic, thanks for asking!", "Doing great, {name}, thanks for asking!",
                       "Can't complain, I get to help people shop all day!"],
                      ["Très bien, merci de demander !", "Ça va super, merci !", "Tout va bien, merci {name} !"],
                      ["أنا بخير، شكراً لسؤالك!", "بخير والحمد لله!"],
                      ["Mir geht's super, danke der Nachfrage!", "Alles bestens, danke!"],
                      ["¡Muy bien, gracias por preguntar!", "¡Todo genial, gracias!"],
                      ["Labas, hamdullah! Choukran 3la swal.", "Mzyan hamdullah, o nta?"]),
    "thanks": _t(["You're welcome!", "Happy to help!", "Anytime!", "My pleasure, {name}!"],
                 ["Avec plaisir !", "De rien !", "Avec plaisir, {name} !"], ["على الرحب والسعة!", "بكل سرور!"],
                 ["Gern geschehen!", "Immer gern!"], ["¡De nada!", "¡Con gusto!"],
                 ["Bla jmil!", "Mrhba bik!", "Dima, a {name}!"]),
    "bye": _t(["Bye for now!", "See you soon, happy shopping!", "Take care, {name}!"],
              ["À bientôt !", "Bonne journée et bon shopping !"], ["إلى اللقاء!", "مع السلامة، تسوق سعيد!"],
              ["Tschüss!", "Bis bald und viel Spaß beim Einkaufen!"], ["¡Hasta pronto!", "¡Adiós, felices compras!"],
              ["Bslama!", "Nchufek men b3d, tsawq mzyan!"]),
    "ack": _t(["Great!", "Alright!", "Cool!", "Nice, {name}!", "Got it!"], ["Parfait !", "D'accord !", "Super !"],
              ["تمام!", "حسناً!"], ["Super!", "Alles klar!"], ["¡Genial!", "¡Vale!"], ["Wakha!", "Safi, mzyan!"]),
    "bot": _t(["I'm an AI, not a human, but I try to be a friendly one!",
               "Yes, I'm an AI: " + BOT + ". No coffee breaks, just great deals!",
               "I'm a digital assistant, so not human, but I do love a good bargain."],
              ["Je suis une IA, pas un humain, mais j'essaie d'être sympa !",
               "Oui, je suis une IA : " + BOT + "."],
              ["أنا مساعد بالذكاء الاصطناعي، لست إنساناً، لكنني أحاول أن أكون ودوداً!"],
              ["Ich bin eine KI, kein Mensch, aber ich gebe mir Mühe, nett zu sein!"],
              ["Soy una IA, no una persona, ¡pero intento ser amable!"],
              ["Ana robot dyal dkaa2 istina3i, machi bnadem, walakin ghadi nkoun sa7bek!"]),
    "about": _t(["I'm " + BOT + ": I compare prices, photos, specs and reviews across trusted stores, rank the best "
                 "options, track prices and can run scheduled price checks.",
                 "I'm an AI shopping assistant: give me a product (and a budget if you have one) and I'll compare "
                 "offers, explain the trade-offs and tell you which one I'd pick."],
                ["Je suis " + BOT + " : je compare prix, photos, caractéristiques et avis dans des boutiques fiables "
                 "et je vous recommande le meilleur choix."],
                ["أنا " + BOT + ": أقارن الأسعار والصور والمواصفات والتقييمات في متاجر موثوقة وأقترح عليك الأفضل."],
                ["Ich bin " + BOT + ": Ich vergleiche Preise, Fotos, Daten und Bewertungen und empfehle dir die beste "
                 "Wahl."],
                ["Soy " + BOT + ": comparo precios, fotos, especificaciones y opiniones y te recomiendo la mejor "
                 "opción."],
                ["Ana " + BOT + ": kanqarn les prix, tswar o avis f chi mtajer mawthouqin o kanqtarh lik l'afdal."]),
    "compliment": _t(["Aww, thank you, that's kind of you!", "You're making me blush (digitally)!",
                      "Thanks, {name}! You just made my day."],
                     ["Merci, c'est gentil !", "Vous me faites rougir (numériquement) !"],
                     ["شكراً، هذا لطف منك!"], ["Danke, das ist lieb von dir!"], ["¡Gracias, qué amable!"],
                     ["Choukran bzaf, nta mzyan!"]),
    "joke": _t(["Why did the smartphone go shopping? It needed a new case!",
                "I'd tell you a joke about price tags, but it costs too much.",
                "Why was the shopping cart so calm? It had no real baggage."],
               ["Pourquoi le smartphone est-il allé faire du shopping ? Il lui fallait une nouvelle coque !",
                "Je ferais bien une blague sur les étiquettes de prix, mais elle coûte trop cher."],
               ["لماذا ذهب الهاتف للتسوق؟ لأنه احتاج غطاءً جديداً!"],
               ["Warum ging das Handy einkaufen? Es brauchte eine neue Hülle!"],
               ["¿Por qué el móvil fue de compras? ¡Necesitaba una funda nueva!"],
               ["Ach7al kayswa telephone? Ghir ykoun fih l'couvercle jdid!"]),
    "origin": _t(["I live in the cloud, right inside your phone, but I shop the whole world for you.",
                  "I'm from the cloud! No passport needed."],
                 ["J'habite dans le cloud, au creux de votre téléphone !"],
                 ["أعيش في السحابة، داخل هاتفك!"], ["Ich wohne in der Cloud, direkt in deinem Handy!"],
                 ["Vivo en la nube, ¡dentro de tu móvil!"], ["Kansken f cloud, f telephone dyalek!"]),
    "creator": _t(["I was built by the " + BOT + " team to make shopping easier and smarter.",
                   "A team of developers built me to find you the best deals."],
                  ["Une équipe de développeurs m'a créé pour rendre vos achats plus simples."],
                  ["بناني فريق مطورين ليجعل التسوق أسهل."], ["Ein Entwicklerteam hat mich gebaut, damit Einkaufen einfacher wird."],
                  ["Un equipo de desarrolladores me creó para facilitar tus compras."],
                  ["Fari9 dyal developers hiya li sawbatni bach tsahl 3lik tchri."]),
    "love": _t(["That's sweet, thank you! I love a good deal.", "Aww, I'm a big fan of you too, {name}!"],
               ["C'est adorable, merci ! J'adore les bonnes affaires."], ["هذا لطيف، شكراً! أحب الصفقات الجيدة."],
               ["Wie lieb, danke! Ich liebe gute Angebote."], ["¡Qué dulce, gracias! Me encantan las buenas ofertas."],
               ["Choukran bzaf! Kanbghi les bonnes affaires."]),
    "greeting": _t(["Hey {name}! Good to see you again.", "Welcome back, {name}!", "Hi {name}! Great to hear from you."],
                   ["Salut {name} ! Content de vous revoir.", "Bon retour, {name} !"], ["أهلاً بعودتك يا {name}!"],
                   ["Hallo {name}! Schön, dich wiederzusehen."], ["¡Hola {name}! Qué bueno verte de nuevo."],
                   ["Salam {name}! Mrhba bik mera okhra."]),
    "country": _t(["Thanks for telling me, I'll remember you shop from {country}!",
                   "{country}, nice! I'll keep that in mind."],
                  ["Merci, je retiens que vous achetez depuis {country} !"]),
    "likes": _t(["Good to know, I'll remember that you like {likes}!", "Noted: you like {likes}."],
                ["Bon à savoir, je retiens que vous aimez {likes} !"]),
}

FALLBACK = _t(
    ["I'm not sure I got that, but I'm great at finding products. What are you looking for?",
     "Hmm, that one went over my head! Products are my thing: what would you like me to find?",
     "I didn't quite catch that, but if there's something you want to buy, I'm all ears.",
     "Not sure what you mean, {name}, but I'm great at hunting down deals. What can I find for you?",
     "Sorry, I missed that one. I'm best at finding and comparing products: what's on your list?",
     "Interesting! I'm not sure how to help with that, but name any product and I'll compare the best offers."],
    ["Je ne suis pas sûr d'avoir compris, mais je suis très fort pour trouver des produits. Que cherchez-vous ?",
     "Hmm, celle-là m'échappe ! Les produits, c'est mon rayon : que voulez-vous que je trouve ?",
     "Pardon, je n'ai pas saisi. Dites-moi simplement ce que vous voulez acheter."],
    ["لست متأكداً أنني فهمت، لكنني ممتاز في إيجاد المنتجات. ماذا تبحث عنه؟",
     "عذراً، لم أفهم جيداً. أخبرني فقط بما تريد شراءه."],
    ["Das habe ich nicht ganz verstanden, aber Produkte finden kann ich richtig gut. Was suchst du?",
     "Hmm, das ist mir entgangen! Nenn mir ein Produkt und ich vergleiche die besten Angebote."],
    ["No estoy seguro de haber entendido, pero soy muy bueno encontrando productos. ¿Qué buscas?",
     "Perdona, no lo capté. Dime qué quieres comprar y busco las mejores ofertas."],
    ["Ma fhemtch mzyan, walakin ana mzyan f lqlan 3la lproduits. Chno bghiti?",
     "Smeh liya, ma fhemtch. Gul liya chno bghiti tchri."])


# ------------------------------------------------------------------ composition
def _plain_first(opts: list[str], name: str | None, **fmt: str) -> list[str]:
    """Variants usable now (a {name} variant only when the name is known), plain and personal ones interleaved
    so the name is used only occasionally."""
    plain = [o for o in opts if "{name}" not in o and not any(f"{{{k}}}" in o for k in ("country", "likes"))]
    named = [o for o in opts if o not in plain and "{name}" in o and name]
    other = [o for o in opts if o not in plain and "{name}" not in o]  # country / likes templates
    out: list[str] = []
    for i in range(max(len(plain), len(named))):
        if i < len(plain):
            out.append(plain[i])
        if i < len(named):
            out.append(named[i])
    out += other
    return [o.format(name=name or "", **fmt) if (name or fmt) else o for o in out]


def _compose(segments: list[list[str]], nudges: list[str], history: list[dict] | None, nudge_start: int = 0) -> str:
    cands: list[str] = []
    for o in range(12):
        parts = [s[(o + k) % len(s)] for k, s in enumerate(segments) if s]
        text = " ".join(parts + [nudges[(o + nudge_start) % len(nudges)]]).strip()
        if text not in cands:
            cands.append(text)
    return _pick(cands, history)


def _pick(options: list[str], history: list[dict] | None) -> str:
    from app.core.writer import pick_variant  # late: writer imports the LLM stack

    return pick_variant(options, history)


def fallback(history: list[dict] | None = None, *, language: str = "en", name: str | None = None) -> str:
    """Friendly 'I didn't get that, but I'm great at finding products' reply (varies, never repeats in a row)."""
    lang = language if language in FALLBACK else "en"
    opts = _plain_first(FALLBACK[lang], name)
    return _pick(opts, history)


def _flags(text: str) -> dict[str, bool]:
    t = text.strip()
    topic = intent_mod.chat_topic(t)
    name = extract_name(t)
    return {
        "name": bool(name),
        "recall": bool(_RECALL.search(t)),
        "ask_name": bool(_ASK_NAME.search(t)) and not _RECALL.search(t),
        "how": bool(_HOW.search(t)) or topic == "how_are_you",
        "bot": bool(_BOT_Q.search(t)) or topic == "bot",
        "about": bool(_ABOUT.search(t)) or (topic == "about" and not _ASK_NAME.search(t)),
        "thanks": bool(_THANKS.search(t)) or topic == "thanks",
        "bye": bool(_BYE.search(t)) or topic == "bye",
        "compliment": bool(_COMPLIMENT.search(t)),
        "joke": bool(_JOKE.search(t)),
        "origin": bool(_ORIGIN.search(t)),
        "creator": bool(_CREATOR.search(t)),
        "love": bool(_LOVE.search(t)),
        "greeting": bool(_GREET.match(t)),
        "ack": bool(_ACK.match(t)),
    }


PERSONAL = ("name", "recall", "ask_name", "how", "bot", "about", "creator", "origin", "joke", "compliment", "love")


def is_personal(text: str) -> bool:
    """Messages about the user / the assistant ("my name is X", "what's my name?", "and you?", "how are you",
    "are you a robot"): answered here before any product classification, in any supported language.
    (Thanks / bye / ok / bare greetings are left to the classifier: they may come with a product request.)"""
    f = _flags(text)
    return any(f[k] for k in PERSONAL)


def respond(text: str, history: list[dict] | None = None, *, memory: dict | None = None, language: str | None = None,
            facts: dict | None = None) -> Reply | None:
    """A small-talk reply (always ending with a shopping question), or None when the message isn't small talk
    (or is a bare greeting / thanks the older canned templates answer). `facts` = facts of this very message."""
    text = (text or "").strip()
    if not text:
        return None
    f = _flags(text)
    said = facts if facts is not None else extract_facts(text)
    known = merge_memory(known_facts(memory, history), said)
    name = known.get("name")
    lang = language or reply_language(text)
    lang = lang if lang in NUDGES else "en"
    # a bare greeting / thanks / ack without anything personal: the canned templates handle them,
    # unless we know the user's name (then we use it)
    topics = [k for k, v in f.items() if v]
    if topics == ["greeting"] and not name:
        return None
    if not topics and not said.get("country") and not said.get("likes"):
        return None
    if f["ack"] and not (f["name"] or f["recall"] or f["ask_name"]):
        topics = ["ack"]
    segs: list[list[str]] = []
    used: list[str] = []

    def add(topic: str, **fmt: str) -> None:
        opts = TOPICS[topic].get(lang) or TOPICS[topic]["en"]
        segs.append(_plain_first(opts, name, **fmt))
        used.append(topic)

    only_greeting = topics == ["greeting"]
    if only_greeting:
        add("greeting")
    if f["name"] and said.get("name"):
        add("intro")
    if f["recall"]:
        add("recall_known" if name else "recall_unknown")
    if f["ask_name"]:
        add("bot_name")
    if f["how"]:
        add("how_are_you")
    if f["bot"]:
        add("bot")
    if f["about"] and not f["bot"]:
        add("about")
    for key in ("creator", "origin", "joke", "compliment", "love", "thanks", "bye"):
        if f[key]:
            add(key)
    if f["ack"] and not used:
        add("ack")
    if said.get("country") and not (f["name"] and len(used) > 1):
        add("country", country=said["country"])
    if said.get("likes") and not used:
        add("likes", likes=" and ".join(said["likes"][:2]))
    if not segs:
        return None
    segs = segs[:3]
    nudges = list(NUDGES[lang])
    if f["bye"]:
        nudges = {"en": ["Anything else you'd like me to look up before you go?"],
                  "fr": ["Avant de partir, voulez-vous que je cherche autre chose ?"],
                  "ar": ["قبل أن تذهب، هل تريد أن أبحث لك عن شيء آخر؟"],
                  "de": ["Soll ich vor dem Gehen noch etwas für dich suchen?"],
                  "es": ["Antes de irte, ¿quieres que busque algo más?"],
                  "ary": ["Qbel matmchi, bghiti nqleb lik 3la chi haja?"]}[lang]
    start = 1 if "recall_known" in used else 0
    return Reply(_compose(segs, nudges, history, start), used)
