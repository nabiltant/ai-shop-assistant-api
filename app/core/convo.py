"""Whole-conversation understanding: every message is read IN the state of the conversation, never in isolation.

`build_state(ctx)` turns the loaded context (history + latest research + pending offer) into a `ConversationState`:
the current product, the constraints collected so far, the unanswered research offer, the last search, the last
question the assistant asked and the trail of the user's recent intents.

`classify(message, state)` decides what the message IS in that state:

  accept / decline   typed reply to the pending research offer ("yes", "yalla", "search now", "no", "not now")
  location           a place with no product ("In Morocco", "from Casablanca", "do you ship to Morocco"): a
                     CONSTRAINT of the current product, never a product (`product_lexicon.is_location_only`)
  orphan_accept      "yes" / "go" with nothing pending: a friendly "yes to what?"
  other              everything else goes through the usual pipeline (new product, refinement, question about the
                     results, answer to a clarification, small talk). `route.location` carries a place found next to
                     a product ("iphone 15 case in Morocco") and `route.new_product` says the message names its own
                     product (so it is not a refinement of the current one).

Nothing in here touches the database or the network: it is pure, so every rule is unit-tested.
"""
# ruff: noqa: E501  (reply texts are data)

import re
from dataclasses import dataclass, field

from app.core import intent as intent_mod
from app.core import lang as lang_mod
from app.core import product_lexicon as lex
from app.core import relevance, suggest
from app.core.schemas import Intent, Location

LANGS = ("en", "fr", "ary", "ar")


def _lang(language: str | None) -> str:
    return language if language in LANGS else "en"


# ------------------------------------------------------------------ typed accept / decline
_ACCEPT_CORE = {
    "yes", "yeah", "yea", "yep", "yup", "ya", "ok", "okay", "k", "kk", "sure", "go", "search", "start", "launch",
    "proceed", "continue", "confirm", "absolutely", "definitely", "certainly", "alright", "yalla", "yala", "wakha",
    "wakkha", "iyeh", "iyah", "iwa", "aywa", "ayeh", "naam", "oui", "ouais", "daccord", "dac", "lance", "lancer",
    "lancez", "vasy", "allez", "bien", "parfait", "evidemment", "ah", "ahh", "ja", "si", "dale",
    "نعم", "اه", "أه", "آه", "واخا", "ايه", "إيه", "ايوا", "أيوا", "يالله", "يلا", "تمام", "حسنا", "حسناً",
}
_DECLINE_CORE = {
    "no", "nope", "nah", "non", "cancel", "stop", "later", "nevermind", "never", "not", "pas", "mashi", "machi",
    "nein", "ماشي", "لا", "مابغيتش",
}
_LA_NO = {"la", "shokran", "shukran", "chokran", "3afak", "afak", "merci", "thanks"}  # "la" alone / "la shokran" = no
_FILLER = {
    "it", "that", "this", "do", "now", "please", "plz", "pls", "svp", "then", "lets", "let", "us", "ahead", "for",
    "me", "the", "research", "thanks", "thank", "you", "thx", "mind", "i", "want", "to", "so", "and", "right",
    "away", "again", "one", "good", "great", "thing", "of", "course", "why", "on", "go", "maintenant", "la",
    "recherche", "merci", "shukran", "shokran", "chokran", "daba", "afak", "3afak", "dir", "bghit", "n9leb", "nqleb",
    "bien", "sur", "sûr", "cherche", "cherchez", "فقط", "الآن", "الان", "من", "فضلك", "شكرا", "ابحث",
    "mazal", "ba3d", "baad", "plus", "tard", "needed", "need", "its", "ok", "yes",
}
_NOT_NOW = {"not", "now"}


def _words(text: str) -> list[str]:
    t = re.sub(r"['’`´\-]", "", text.lower())
    return re.findall(r"[^\W_]+", t, re.UNICODE)


def typed_reply(message: str) -> str | None:
    """"accept" | "decline" | None: a short typed answer to a research offer. Every word must belong to the
    accept (or decline) vocabulary: "yes, but in black" is NOT an acceptance."""
    words = _words(message)
    if not words or len(words) > 5:
        return None
    wset = set(words)
    dec = wset & _DECLINE_CORE
    if "la" in wset and wset <= _LA_NO:
        dec.add("la")
    acc = wset & _ACCEPT_CORE
    if "do" in wset and wset <= {"do", "it", "now", "please", "pls", "plz", "then", "just"}:
        acc.add("do")  # "do it"
    if dec and not acc:
        return "decline" if not (wset - dec - _FILLER - _NOT_NOW - _LA_NO) else None
    if acc and not dec and not (wset - _ACCEPT_CORE - _FILLER - {"do"}):
        return "accept"
    return None


def is_orphan_yes(message: str) -> bool:
    """A bare "yes / go / search / yalla" with nothing pending (not a plain "ok", which is an acknowledgement)."""
    words = set(_words(message))
    return typed_reply(message) == "accept" and bool(words & (_ACCEPT_CORE - {"ok", "okay", "k", "kk", "alright",
                                                                          "tmam", "تمام", "حسنا", "حسناً", "ah", "ahh", "آه", "اه", "أه"}))


# ------------------------------------------------------------------ the state
@dataclass
class ConversationState:
    product: Intent | None = None  # what the conversation is about now (pending offer, else the last search)
    phrase: str = ""  # its product phrase ("phone case for pixel 9 pro")
    brand: str | None = None
    category: str | None = None
    mode: str | None = None  # broad | specific
    constraints: dict = field(default_factory=dict)  # budget / colour / condition / must_have / brands / location
    pending_offer: dict | None = None  # {message_id, query, ...}: the assistant's last message is an unanswered offer
    last_search: dict | None = None  # {id, query, status, results, top: [titles]}
    last_question: dict | None = None  # {kind: clarify|need_product|ask, text}
    carry_location: dict | None = None  # a place the user gave before naming any product
    trail: list[str] = field(default_factory=list)  # recent assistant outcomes: product / location / clarify / chat
    profile_country: str | None = None

    @property
    def has_product(self) -> bool:
        return bool(self.product and self.product.query.strip())

    @property
    def location(self) -> dict | None:
        loc = self.constraints.get("location")
        return loc if isinstance(loc, dict) else None


def constraints_of(intent: Intent | None) -> dict:
    """The user's constraints on a product, readable by the app (chips): budget, colour, size, condition,
    must_have (the rest), brands, exclude_brands, location. Empty keys are left out."""
    if intent is None:
        return {}
    out: dict = {}
    if intent.budget_max or intent.budget_min:
        out["budget"] = {k: v for k, v in (("max", intent.budget_max), ("min", intent.budget_min)) if v} | {
            "currency": intent.currency}
    rest = []
    for m in intent.must_have:
        low = m.lower().strip()
        if low in relevance.COLOR_WORDS:
            out.setdefault("colour", m)
        elif low in _CONDITIONS:
            out.setdefault("condition", low)
        elif re.fullmatch(r"\d+(?:[.,]\d+)?\s?(?:gb|tb|l|inch|mah|w|hz|cm|mm|kg|ml)", low) or low in relevance.SIZE_WORDS:
            out.setdefault("size", m)
        else:
            rest.append(m)
    if rest:
        out["must_have"] = rest
    if intent.brands:
        out["brands"] = list(intent.brands)
    if intent.exclude_brands:
        out["exclude_brands"] = list(intent.exclude_brands)
    if intent.location:
        out["location"] = intent.location.model_dump()
    return out


_CONDITIONS = {"original", "genuine", "authentic", "new", "brand new", "used", "second hand", "refurbished", "open box"}


def build_state(ctx, profile_country: str | None = None) -> ConversationState:
    """The ConversationState of a loaded `ConversationContext` (see app/core/context.py)."""
    st = ConversationState(profile_country=profile_country)
    base: Intent | None = ctx.base_intent
    st.product = base
    if base:
        st.phrase = base.query
        st.brand = base.brands[0] if base.brands else None
        st.category = base.category
        st.mode = base.mode
        st.constraints = constraints_of(base)
    if ctx.search:
        st.last_search = {"id": ctx.search.get("id"), "query": ctx.search.get("query"),
                          "status": ctx.search.get("status"), "results": len(ctx.results),
                          "top": [r.short for r in ctx.results[:3]]}
    hist = ctx.history or []
    last = hist[-1] if hist else None
    if last and last.get("role") == "assistant":
        if isinstance(last.get("clarify"), dict):
            st.last_question = {"kind": "clarify", "text": last.get("content") or ""}
        elif last.get("guidance") == "need_product":
            st.last_question = {"kind": "need_product", "text": last.get("content") or ""}
            if isinstance(last.get("location"), dict):
                st.carry_location = last["location"]
        if last.get("type") == "research_offer" and ctx.offer and ctx.offer.get("message_id") == last.get("id") \
                and (last.get("state") or "pending") == "pending":
            st.pending_offer = dict(ctx.offer)
    for h in hist[-8:]:
        if h.get("role") != "assistant":
            continue
        t = h.get("type")
        if t == "research_offer":
            st.trail.append("offer" + (":location" if (h.get("offer") or {}).get("refines") == "location" else ""))
        elif t == "search_answer":
            st.trail.append("researched")
        elif isinstance(h.get("clarify"), dict):
            st.trail.append("clarify")
        elif h.get("guidance") == "need_product":
            st.trail.append("location")
        else:
            st.trail.append("chat")
    return st


def llm_line(st: ConversationState) -> str:
    """The state as ONE paragraph for the LLM prompt (the model must read the whole conversation)."""
    bits = []
    if st.has_product:
        c = st.constraints
        desc = ", ".join(f"{k}={v}" for k, v in c.items()) or "none yet"
        bits.append(f"CURRENT PRODUCT: \"{st.phrase}\" (constraints so far: {desc}).")
    else:
        bits.append("CURRENT PRODUCT: none yet.")
    if st.pending_offer:
        bits.append("PENDING OFFER: your last message was a research offer the user has not answered. A typed "
                    "yes / ok / go / search / yalla / wakha / oui accepts it, no / not now / cancel declines it.")
    if st.last_search:
        bits.append(f"LAST SEARCH: \"{st.last_search.get('query')}\" ({st.last_search.get('status')}, "
                    f"{st.last_search.get('results')} results).")
    if st.last_question:
        bits.append(f"YOUR LAST QUESTION ({st.last_question['kind']}) is waiting for an answer: \"{st.last_question['text'][:200]}\".")
    if st.carry_location:
        bits.append(f"The user already told you the place ({st.carry_location.get('text')}) and you asked for the product.")
    if st.trail:
        bits.append("Recent turns: " + " > ".join(st.trail[-6:]) + ".")
    bits.append("A message that is only a place (country / city: \"In Morocco\", \"from Casablanca\", \"do you ship "
                "to Morocco\") or only a qualifier (colour, size, budget, new / used, original, brand) REFINES the "
                "current product: keep the same query, add the constraint (intent.location for a place). A country "
                "or city is NEVER a product.")
    return " ".join(bits)


# ------------------------------------------------------------------ classification
@dataclass
class Route:
    role: str = "other"  # accept | decline | orphan_accept | location | other
    location: dict | None = None  # the place the message names (alone, or next to a product)
    new_product: bool = False  # the message names its own product: not a refinement of the current one
    rest: str = ""  # the message without its place wording (other)


def names_own_product(rest: str, base: Intent | None) -> bool:
    """`rest` (a message without its place words) names a product of its own: a brand / model / category noun that is
    not the current product's. "iphone 15 case" next to "phone case for pixel 9 pro" -> True; "black one", "cheaper",
    "the original" -> False."""
    if not rest.strip():
        return False
    try:
        ex = lex.extract_product(rest)
    except Exception:  # noqa: BLE001
        return False
    if ex.verdict != "yes" or not ex.phrase or ex.kind not in ("model", "brand", "vehicle", "category"):
        return False
    if base is None:
        return True
    if lex.same_product(ex.phrase, base.query):
        return False
    base_words = set(re.findall(r"[a-z0-9]+", base.query.lower()))
    brands = {b.lower() for b in ex.brands}
    if brands and not brands & ({b.lower() for b in base.brands} | base_words):
        return True
    phrase_words = set(re.findall(r"[a-z0-9]+", ex.phrase.lower()))
    sig = intent_mod.Signals(ex.phrase)
    if any(m.lower() not in base_words for m in sig.models):
        return True
    nouns = {n for n in phrase_words if n in intent_mod._CAT_LOOKUP or n.rstrip("s") in intent_mod._CAT_LOOKUP}
    return bool(nouns and not (nouns & base_words or {n.rstrip("s") for n in nouns} & base_words))


def classify(message: str, st: ConversationState) -> Route:
    text = (message or "").strip()
    if not text:
        return Route()
    if st.pending_offer:
        reply = typed_reply(text)
        if reply in ("accept", "decline"):
            return Route(role=reply)
    elif is_orphan_yes(text) and not st.last_question:
        return Route(role="orphan_accept")
    only = lex.is_location_only(text)
    if only:
        return Route(role="location", location=only)
    loc = lex.extract_location(text)
    if loc:
        rest = lex.strip_location(text)
        return Route(role="other", location=loc, rest=rest, new_product=names_own_product(rest, st.product))
    return Route(role="other", rest=text)


# ------------------------------------------------------------------ texts
def _t(en, fr=None, ary=None, ar=None) -> dict[str, list[str]]:
    return {"en": en, "fr": fr or en, "ary": ary or fr or en, "ar": ar or en}


_FR_PLACES = {"Morocco": "le Maroc", "Germany": "l'Allemagne", "France": "la France", "Spain": "l'Espagne",
              "Algeria": "l'Algérie", "Tunisia": "la Tunisie", "Egypt": "l'Égypte", "Italy": "l'Italie",
              "Belgium": "la Belgique", "the UK": "le Royaume-Uni", "the US": "les États-Unis"}


def place_name(loc: dict | Location | None, lang: str = "en") -> str:
    """The place as written in a sentence: "Morocco" ("le Maroc" in French)."""
    text = (loc.get("text") if isinstance(loc, dict) else getattr(loc, "text", "")) or ""
    if lang == "fr" and text in _FR_PLACES:
        return _FR_PLACES[text]
    return text


_OTHER_NAMES = {  # how a reply in another language writes the user's country
    "MA": ("Maroc", "Marruecos", "Marokko", "Maghrib", "المغرب"), "DZ": ("Algérie", "Algerie", "الجزائر"),
    "TN": ("Tunisie", "تونس"), "EG": ("Égypte", "Egypte", "مصر"), "DE": ("Deutschland", "Allemagne"),
    "ES": ("España", "Espagne"), "IT": ("Italia", "Italie"), "BE": ("Belgique", "België"), "CH": ("Suisse", "Schweiz"),
    "US": ("the United States", "the USA", "États-Unis", "USA"), "GB": ("the United Kingdom", "Royaume-Uni"),
    "AE": ("the United Arab Emirates", "Émirats", "الإمارات"), "SA": ("Arabie saoudite", "السعودية"),
}


def named_a_place(message: str, ctx) -> bool:
    """Did the user name a country or city in this conversation (now or before)?"""
    said = [message, *(str(h.get("content") or "") for h in ctx.history or [] if h.get("role") == "user")]
    return any(lex.extract_location(t) for t in said)


def without_place(text: str, country: str | None) -> str:
    """`text` without "in <the user's country>" and its flag: the chat model knows the country and likes to say it."""
    code = (country or "").strip().upper()
    names = [n for n in (lang_mod.country_name(code), *_OTHER_NAMES.get(code, ())) if n]
    if not text or not names:
        return text
    flag = "".join(chr(0x1F1E6 + ord(c) - 65) for c in code) if re.fullmatch(r"[A-Z]{2}", code) else ""
    out = text.replace(flag, "") if flag else text
    one = "|".join(map(re.escape, sorted(names, key=len, reverse=True)))
    prep = (r"(?:for you\s+|available\s+|disponibles?\s+|pour vous\s+)?(?:in|to|from|within|across|for|au|aux|en|pour le|pour la|"
            r"f|fi|in der|nach|para|في)")
    out = re.sub(rf"\s*\(\s*(?:{prep}\s+)?\**(?:{one})\**\s*\)", "", out)
    out = re.sub(rf"\s+{prep}\s+(\**)(?:{one})(?!\w)\1", "", out, flags=re.IGNORECASE)
    return re.sub(r"[ \t]{2,}", " ", out).strip() if out != text else text


def in_place(loc: dict | Location | None, lang: str = "en") -> str:
    """" in Morocco" / " au Maroc" / " f Morocco" (leading space), "" without a place."""
    p = place_name(loc, lang)
    if not p:
        return ""
    return {"en": f" in {p}", "fr": f" ({p})" if not p.startswith(("le ", "la ", "l'", "les ")) else f" ({p})",
            "ary": f" f {p}", "ar": f" في {p}"}.get(lang, f" in {p}")


LOCATION_OFFER = _t(
    ["Got it, **{what}**: I'll focus on offers available in **{place}**. Want me to search again?",
     "Understood, still **{what}**, now for **{place}**. Shall I run the search with that?",
     "Noted! **{what}** available in **{place}**. Should I start the research?"],
    ["C'est noté, **{what}** : je me concentre sur les offres disponibles pour **{place}**. Je relance la recherche ?",
     "Compris, toujours **{what}**, pour **{place}**. Je lance la recherche ?"],
    ["Wakha, **{what}**: ghadi nrkz 3la l-3orod li kaynin f **{place}**. Nbda l-ba7t?",
     "Fhemt, **{what}** l **{place}**. Nbda?"],
    ["تمام، **{what}**: سأركّز على العروض المتوفرة في **{place}**. هل أبدأ البحث؟",
     "فهمت، ما زال **{what}**، لـ **{place}**. هل أبدأ؟"])
LOCATION_OFFER_CITY = _t(
    ["Got it, **{what}**: I'll look for offers that reach **{place}**. Want me to search?",
     "Noted: **{what}** for **{place}**. Shall I start the research?"],
    ["C'est noté, **{what}** : je cherche des offres livrables à **{place}**. Je lance la recherche ?"],
    ["Wakha, **{what}**: ghadi n9leb 3la l-3orod li kaywslo l **{place}**. Nbda?"],
    ["تمام، **{what}**: سأبحث عن عروض تصل إلى **{place}**. هل أبدأ؟"])
NEED_PRODUCT = _t(
    ["Happy to look in **{place}**! Which product are you after?",
     "Sure, I'll keep **{place}** in mind. What would you like to buy?",
     "**{place}**, noted. Which product should I look for?"],
    ["Avec plaisir, je cherche pour **{place}** ! Quel produit vous intéresse ?",
     "C'est noté pour **{place}**. Que souhaitez-vous acheter ?"],
    ["Wakha, ghadi n9leb f **{place}**! Ina produit bghiti?",
     "Safi, **{place}** t7sbat. Ach bghiti tchri?"],
    ["بكل سرور، سأبحث في **{place}**! أي منتج تريد؟", "تمام، **{place}**. ماذا تريد أن تشتري؟"])
NEED_PRODUCT_QUICK = {"en": ["Phones", "Laptops", "Headphones", "Shoes", "Home appliances", "Beauty"],
                      "fr": ["Téléphones", "Ordinateurs portables", "Écouteurs", "Chaussures", "Électroménager", "Beauté"],
                      "ary": ["Telephones", "Laptops", "Ecouteurs", "Sbabet", "Electromenager", "Beauté"],
                      "ar": ["هواتف", "حواسيب محمولة", "سماعات", "أحذية", "أجهزة منزلية", "جمال"]}
ORPHAN_YES = _t(
    ["Happy to! What would you like me to look for?",
     "Yes to what? Tell me the product and I'll start from there.",
     "I'm ready: which product are we looking for?"],
    ["Avec plaisir ! Que dois-je chercher ?", "Oui, mais pour quoi ? Dites-moi le produit."],
    ["Wakha! Ach bghiti n9leb 3lih?", "Wakha, walakin 3la ach? 9olli l-produit."],
    ["بكل سرور! عن ماذا أبحث؟", "موافق، لكن على ماذا؟ أخبرني بالمنتج."])
NOT_PENDING = _t(["That offer is already answered. Tell me what to look for next."],
                 ["Cette proposition a déjà reçu une réponse. Que cherchons-nous ?"],
                 ["Had l-3ard tjaweb 3lih. Ach bghiti daba?"], ["تم الرد على هذا العرض. ماذا نبحث الآن؟"])
LIMIT_TEXT = _t(["You've reached today's free search limit. It resets tomorrow, or you can upgrade for more searches."],
                ["Vous avez atteint la limite de recherches gratuites du jour. Elle se réinitialise demain."],
                ["Wsslti l-limit dyal l-ba7t l-mjani lyoum. Ghadi y3awd ghda."],
                ["وصلت إلى حد البحث المجاني اليوم. سيتجدد غداً."])
CLARIFY_NOTE = _t(["Noted, **{place}**. "], ["Noté pour **{place}**. "], ["Wakha, **{place}**. "], ["تمام، **{place}**. "])


# ------------------------------------------------------------------ stores the user named (app/core/store_names.py)
STORE_OFFER = _t(
    ["Got it: **{what}**, only on **{stores}**. Shall I start the research?",
     "I'll look for **{what}** only on **{stores}**. Want me to start?"],
    ["C'est noté : **{what}**, uniquement sur **{stores}**. Je lance la recherche ?",
     "Je cherche **{what}** uniquement sur **{stores}**. Je lance ?"],
    ["Wakha: **{what}**, ghir f **{stores}**. Nbda l-ba7t?"],
    ["تمام: **{what}**، فقط على **{stores}**. هل أبدأ البحث؟"])
ALL_STORES_OFFER = _t(
    ["OK, I'll look for **{what}** in all stores. Shall I start the research?"],
    ["D'accord, je cherche **{what}** dans toutes les boutiques. Je lance la recherche ?"],
    ["Wakha, ghadi n9leb 3la **{what}** f ga3 les stores. Nbda?"],
    ["حسناً، سأبحث عن **{what}** في كل المتاجر. هل أبدأ؟"])
STORE_UNAVAILABLE = _t(
    ["I can't search **{stores}** yet, and I won't show you other stores in its place without asking. "
     "Do you want me to search all stores for **{what}**?"],
    ["Je ne peux pas encore chercher sur **{stores}**, et je ne veux pas utiliser d'autres boutiques sans vous le "
     "demander. Voulez-vous que je cherche **{what}** dans toutes les boutiques ?"],
    ["Mazal ma n9derch n9leb f **{stores}**, w ma bghitch nst3mel stores khrin bla ma nsowlek. "
     "Bghiti n9leb 3la **{what}** f ga3 les stores?"],
    ["لا أستطيع البحث في **{stores}** حالياً، ولن أعرض متاجر أخرى بدلاً منه دون أن أسألك. "
     "هل تريد أن أبحث عن **{what}** في كل المتاجر؟"])
STORE_LEFT_OUT = _t(["I can't search **{stores}** yet, so I left it out."],
                    ["Je ne peux pas encore chercher sur **{stores}**, je ne l'ai donc pas inclus."],
                    ["Mazal ma n9derch n9leb f **{stores}**, dakchi 3lach ma zedtouch."],
                    ["لا أستطيع البحث في **{stores}** حالياً، لذلك لم أضفه."])
STORE_NOTHING = _t(
    ["I looked only on **{stores}** and found nothing that matches “{what}”. It may not be there, or I could not read "
     "the page. Do you want me to search all stores?"],
    ["J'ai cherché uniquement sur **{stores}** et je n'ai rien trouvé pour « {what} ». Le produit n'y est peut-être pas, "
     "ou je n'ai pas pu lire la page. Voulez-vous que je cherche dans toutes les boutiques ?"],
    ["9lebt ghir f **{stores}** w ma l9it walo 3la “{what}”. Bghiti n9leb f ga3 les stores?"],
    ["بحثت فقط في **{stores}** ولم أجد شيئاً يطابق «{what}». ربما المنتج غير موجود هناك أو لم أستطع قراءة الصفحة. "
     "هل تريد أن أبحث في كل المتاجر؟"])
# why a named store gave nothing, when we know it (SearchRun.trouble)
STORE_TROUBLE = {
    "login": _t(
        ["**{stores}** asks you to sign in before it shows products, so I can't read it. "
         "Do you want me to search all stores for “{what}”?"],
        ["**{stores}** demande de se connecter avant de montrer ses produits, je ne peux donc pas le lire. "
         "Voulez-vous que je cherche « {what} » dans toutes les boutiques ?"],
        ["**{stores}** kaytleb login 9bel ma ybeyyen les produits, dakchi 3lach ma 9dertch n9rah. "
         "Bghiti n9leb 3la “{what}” f ga3 les stores?"],
        ["يطلب **{stores}** تسجيل الدخول قبل عرض المنتجات، لذلك لا أستطيع قراءته. "
         "هل تريد أن أبحث عن «{what}» في كل المتاجر؟"]),
    "blocked": _t(
        ["**{stores}** blocked the page with a robot check, so I can't read its products now. "
         "Do you want me to search all stores for “{what}”?"],
        ["**{stores}** a bloqué la page avec un contrôle anti-robot, je ne peux pas lire ses produits maintenant. "
         "Voulez-vous que je cherche « {what} » dans toutes les boutiques ?"],
        ["**{stores}** blokka la page b contrôle dyal robot, ma 9dertch n9ra les produits daba. "
         "Bghiti n9leb 3la “{what}” f ga3 les stores?"],
        ["حظر **{stores}** الصفحة بفحص الروبوت، لذلك لا أستطيع قراءة منتجاته الآن. "
         "هل تريد أن أبحث عن «{what}» في كل المتاجر؟"]),
    "slow": _t(
        ["**{stores}** took too long to load on your phone. Please try again in a moment, or I can search all stores "
         "for “{what}”. Do you want that?"],
        ["**{stores}** a mis trop de temps à charger sur votre téléphone. Réessayez dans un instant, ou je cherche "
         "« {what} » dans toutes les boutiques. Voulez-vous ?"],
        ["**{stores}** t3ettel bezzaf f tilifoun dyalk. 3awd jereb mn b3d, wla n9leb 3la “{what}” f ga3 les stores?"],
        ["استغرق تحميل **{stores}** وقتاً طويلاً على هاتفك. حاول بعد قليل، أو أبحث عن «{what}» في كل المتاجر؟"]),
    "no_photo": _t(
        ["I found products on **{stores}** for “{what}”, but I could not load their photos, so I don't show them. "
         "Do you want me to search all stores?"],
        ["J'ai trouvé des produits sur **{stores}** pour « {what} », mais sans photo lisible, je ne les montre donc pas. "
         "Voulez-vous que je cherche dans toutes les boutiques ?"],
        ["L9it produits f **{stores}** 3la “{what}”, walakin bla tsawer, dakchi 3lach ma werritchomch. "
         "Bghiti n9leb f ga3 les stores?"],
        ["وجدت منتجات في **{stores}** لـ«{what}» لكن لم أستطع تحميل صورها، لذلك لا أعرضها. "
         "هل تريد أن أبحث في كل المتاجر؟"]),
}
for _why, _de, _es in (
    ("login", "**{stores}** verlangt eine Anmeldung, bevor Produkte erscheinen. Soll ich „{what}“ in allen Shops suchen?",
     "**{stores}** pide iniciar sesión antes de mostrar productos. ¿Busco «{what}» en todas las tiendas?"),
    ("blocked", "**{stores}** hat die Seite mit einer Roboter-Prüfung gesperrt. Soll ich „{what}“ in allen Shops suchen?",
     "**{stores}** bloqueó la página con un control de robots. ¿Busco «{what}» en todas las tiendas?"),
    ("slow", "**{stores}** hat zu lange geladen. Soll ich „{what}“ in allen Shops suchen?",
     "**{stores}** tardó demasiado en cargar. ¿Busco «{what}» en todas las tiendas?"),
    ("no_photo", "Bei **{stores}** gibt es Treffer zu „{what}“, aber ohne Foto zeige ich sie nicht. In allen Shops suchen?",
     "Encontré productos en **{stores}** para «{what}», pero sin foto no los muestro. ¿Busco en todas las tiendas?"),
):
    STORE_TROUBLE[_why]["de"], STORE_TROUBLE[_why]["es"] = [_de], [_es]
# what the phone met at the shop -> texts in en, fr, ary, ar, de, es
for _why, *_said in (
    ("unreadable",
     "I opened **{stores}** on your phone, but it showed no product I can read. Some shops ask visitors to sign in or "
     "do a robot check first. Do you want me to search all stores for “{what}”?",
     "J'ai ouvert **{stores}** sur votre téléphone, mais aucun produit lisible n'est apparu. Certaines boutiques "
     "demandent d'abord une connexion ou un contrôle anti-robot. Je cherche « {what} » dans toutes les boutiques ?",
     "7ellit **{stores}** f tilifoun dyalk, walakin ma ban 7ta produit n9der n9rah. Chi stores kaytlbo login wla "
     "contrôle dyal robot. Bghiti n9leb 3la “{what}” f ga3 les stores?",
     "فتحت **{stores}** على هاتفك، لكن لم يظهر أي منتج أستطيع قراءته. بعض المتاجر تطلب تسجيل الدخول أو فحص الروبوت "
     "أولاً. هل تريد أن أبحث عن «{what}» في كل المتاجر؟",
     "Ich habe **{stores}** auf deinem Handy geöffnet, aber kein lesbares Produkt gesehen. Manche Shops verlangen erst "
     "eine Anmeldung oder Roboter-Prüfung. Soll ich „{what}“ in allen Shops suchen?",
     "Abrí **{stores}** en tu teléfono, pero no mostró ningún producto legible. Algunas tiendas piden antes iniciar "
     "sesión o un control de robots. ¿Busco «{what}» en todas las tiendas?"),
    ("unreachable",
     "I tried **{stores}**, but its page did not open. Please check the name or send me the web address. Or do you want "
     "me to search all stores for “{what}”?",
     "J'ai essayé **{stores}**, mais la page ne s'ouvre pas. Vérifiez le nom ou envoyez-moi l'adresse du site. Ou je "
     "cherche « {what} » dans toutes les boutiques ?",
     "Jerrebt **{stores}**, walakin la page ma t7ellatch. Chouf smiya wla sifet lia l'adresse dyal site. Wla n9leb 3la "
     "“{what}” f ga3 les stores?",
     "جربت **{stores}** لكن الصفحة لم تفتح. تأكد من الاسم أو أرسل لي عنوان الموقع. أو هل أبحث عن «{what}» في كل المتاجر؟",
     "Ich habe **{stores}** versucht, aber die Seite öffnet sich nicht. Prüfe den Namen oder schick mir die "
     "Web-Adresse. Oder soll ich „{what}“ in allen Shops suchen?",
     "Probé **{stores}**, pero su página no se abre. Revisa el nombre o envíame la dirección web. ¿O busco «{what}» en "
     "todas las tiendas?"),
    ("no_phone",
     "I can open **{stores}** only through your phone, and smart browsing is not active now. Turn it on in the app "
     "settings and try again. Or do you want me to search all stores for “{what}”?",
     "Je peux ouvrir **{stores}** seulement avec votre téléphone, et la navigation intelligente n'est pas active. "
     "Activez-la dans les réglages et réessayez. Ou je cherche « {what} » dans toutes les boutiques ?",
     "N9der n7ell **{stores}** ghir b tilifoun dyalk, w smart browsing mamfe3elch daba. Fe3lou f les réglages w 3awd "
     "jereb. Wla n9leb 3la “{what}” f ga3 les stores?",
     "أستطيع فتح **{stores}** فقط عبر هاتفك، والتصفح الذكي غير مفعّل الآن. فعّله في الإعدادات وحاول مجدداً. أو هل أبحث "
     "عن «{what}» في كل المتاجر؟",
     "**{stores}** kann ich nur über dein Handy öffnen, und Smart Browsing ist nicht aktiv. Schalte es in den "
     "Einstellungen ein und versuche es erneut. Oder soll ich „{what}“ in allen Shops suchen?",
     "Solo puedo abrir **{stores}** con tu teléfono, y la navegación inteligente no está activa. Actívala en los "
     "ajustes e inténtalo de nuevo. ¿O busco «{what}» en todas las tiendas?"),
):
    STORE_TROUBLE[_why] = {k: [t] for k, t in zip(("en", "fr", "ary", "ar", "de", "es"), _said, strict=True)}
STORE_NEED_PRODUCT = _t(["Sure, I'll look only on **{stores}**. Which product do you want?"],
                        ["D'accord, je chercherai uniquement sur **{stores}**. Quel produit voulez-vous ?"],
                        ["Wakha, ghadi n9leb ghir f **{stores}**. Ina produit bghiti?"],
                        ["حسناً، سأبحث فقط في **{stores}**. أي منتج تريد؟"])
STORE_NOTED = _t(["Noted, only on **{stores}**. "], ["Noté, uniquement sur **{stores}**. "],
                 ["Wakha, ghir f **{stores}**. "], ["تمام، فقط على **{stores}**. "])
for _texts, _de, _es in (  # research offers exist in German and Spanish too (writer._OFFER_TEXTS)
    (STORE_OFFER, "Alles klar: **{what}**, nur bei **{stores}**. Soll ich die Suche starten?",
     "Entendido: **{what}**, solo en **{stores}**. ¿Empiezo la búsqueda?"),
    (ALL_STORES_OFFER, "OK, ich suche **{what}** in allen Shops. Soll ich starten?",
     "Vale, busco **{what}** en todas las tiendas. ¿Empiezo?"),
    (STORE_UNAVAILABLE, "**{stores}** kann ich noch nicht durchsuchen, und ohne Rückfrage nehme ich keine anderen Shops. "
     "Soll ich **{what}** in allen Shops suchen?",
     "Todavía no puedo buscar en **{stores}** y no quiero usar otras tiendas sin preguntarte. "
     "¿Quieres que busque **{what}** en todas las tiendas?"),
    (STORE_LEFT_OUT, "**{stores}** kann ich noch nicht durchsuchen, deshalb ist es nicht dabei.",
     "Todavía no puedo buscar en **{stores}**, por eso no está incluido."),
    (STORE_NOTHING, "Ich habe nur bei **{stores}** gesucht und nichts zu „{what}“ gefunden. Soll ich in allen Shops suchen?",
     "He buscado solo en **{stores}** y no he encontrado nada para «{what}». ¿Busco en todas las tiendas?"),
    (STORE_NEED_PRODUCT, "Gern, ich suche nur bei **{stores}**. Welches Produkt möchtest du?",
     "Claro, buscaré solo en **{stores}**. ¿Qué producto quieres?"),
    (STORE_NOTED, "Notiert, nur bei **{stores}**. ", "Anotado, solo en **{stores}**. "),
):
    _texts["de"], _texts["es"] = [_de], [_es]
_AND = {"en": " and ", "fr": " et ", "ary": " w ", "ar": " و ", "de": " und ", "es": " y "}


def store_text(texts: dict[str, list[str]], language: str | None, stores: list[str], what: str = "",
               history: list[dict] | None = None) -> str:
    lang = language if language in _AND else "en"
    named = ", ".join(stores[:-1]) + _AND[lang] + stores[-1] if len(stores) > 1 else "".join(stores)
    return _pick([t.format(stores=named, what=what) for t in texts[lang]], history)


def store_empty_metadata(language: str | None, stores: list[str] | None = None, query: str = "") -> dict:
    """The answer of a search that found nothing at the named store: "yes" or a tap searches all stores."""
    return {"guidance": "store_empty", "quick_replies": suggest.store_failed(language, stores, query)}


def _pick(options: list[str], history: list[dict] | None) -> str:
    from app.core import writer  # lazy: writer imports this module

    return writer.pick_variant(options, history)


def location_offer_text(what: str, loc: dict | Location, lang: str, history: list[dict] | None) -> str:
    lang = _lang(lang)
    d = loc if isinstance(loc, dict) else loc.model_dump()
    pool = (LOCATION_OFFER_CITY if d.get("city") else LOCATION_OFFER)[lang]
    return _pick([t.format(what=what, place=place_name(d, lang)) for t in pool], history)


def need_product_reply(loc: dict, lang: str, history: list[dict] | None) -> tuple[str, list[str]]:
    lang = _lang(lang)
    text = _pick([t.format(place=place_name(loc, lang)) for t in NEED_PRODUCT[lang]], history)
    return text, list(NEED_PRODUCT_QUICK[lang])


def orphan_yes_reply(lang: str, history: list[dict] | None) -> str:
    return _pick(list(ORPHAN_YES[_lang(lang)]), history)
