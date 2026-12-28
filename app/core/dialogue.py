"""Dialogue manager of the rule-based chat path (the LLM path follows the same behaviour through its prompt).

The assistant talks WITH the user instead of rushing to search:

  * a vague word ("oil", "charger", "case"...) is never searched: it asks which kind, with tappable options that are
    real product phrases; a broad category ("laptop", "phone", "shoes", "headphones", "tv") gets ONE refinement
    question (and a budget question when it helps); a gift request ("a present for my wife") asks the budget /
    interests and then proposes concrete product categories;
  * the question is a chat message with `metadata.clarify` (shape below) + `quick_replies`; the user's next message
    (or a quick-reply tap, which sends the label text) is resolved against the pending clarification found in the
    conversation history (`state_from_history`): an option, a free-text refinement ("for my toyota diesel"),
    "any / just search" (broad research), "you decide" (a sensible default), "why?" (explained, asked again with
    other words), a budget answer; a message that is clearly something else (a new product, a follow-up) is
    simply handled as usual;
  * max 2 clarifying turns per product, wording never repeats inside a conversation, the user's own words are
    reflected ("A gift for your wife, lovely idea!"), details already given (budget, recipient) are kept and never
    asked again; replies are written in the user's language (en / fr / Darija in Latin letters / ar).

`metadata` of a clarification message (additive; `quick_replies` keeps working in the Expo app):

  {"type": "chat", "guidance": "clarify",
   "clarify": {"term": "oil", "question": "Which kind of oil...?", "step": 1, "max_steps": 2,
               "kind": "options" | "budget", "lang": "en", "original": "oil",
               "options": [{"label": "Engine oil", "query": "engine oil"}, ...],
               "skip": {"label": "Just search", "query": "oil"},
               "collected": {"budget": 8000, "currency": "MAD", "query": "gaming laptop", "must_have": [...],
                             "recipient": "wife", "group": "female"},
               "parent": "<label of the option being refined>" | null, "repeats": 0},
   "quick_replies": ["Engine oil", "Olive oil", ..., "Just search"]}

`handle()` returns a Turn: action "ask" (write the clarification), "offer" (a research offer for the refined phrase
with the collected budget / must-haves) or "pass" (not our business: the normal pipeline decides).
"""
# ruff: noqa: E501  (reply texts are data)

import logging
import re
from dataclasses import dataclass, field

from app.core import ambiguity as amb
from app.core import budget, fx
from app.core import intent as intent_mod
from app.core import product_lexicon as lex
from app.core.schemas import parse_price

log = logging.getLogger(__name__)

MAX_STEPS = amb.MAX_STEPS
LANGS = ("en", "fr", "ary", "ar")


def _lang(language: str | None) -> str:
    return language if language in LANGS else "en"


# ------------------------------------------------------------------ result of one turn
@dataclass
class Turn:
    action: str = "pass"  # pass | ask | offer
    content: str = ""  # ask: the message; offer: template with {what}
    metadata: dict = field(default_factory=dict)
    request: str = ""  # offer: the refined product phrase (goes through the normal pipeline)
    budget_max: float | None = None
    budget_min: float | None = None
    currency: str | None = None
    must_have: list[str] = field(default_factory=list)
    mode: str = "exact"  # exact | skip | default | free (how the phrase was chosen)
    term: str = ""
    language: str = "en"
    location: dict | None = None  # a place the user gave while the clarification was open ({country, city, text})


# ------------------------------------------------------------------ state kept in the conversation
@dataclass
class ConversationState:
    pending: dict | None = None  # `clarify` of the assistant message right before the user's message
    asked_terms: dict[str, int] = field(default_factory=dict)  # term -> highest step asked in this conversation
    asked_texts: set[str] = field(default_factory=set)  # every assistant text so far (never repeated)
    limits: dict = field(default_factory=dict)  # {budget, budget_min, currency} the user gave earlier
    recipient: str | None = None  # "wife"


def state_from_history(history: list[dict] | None) -> ConversationState:
    st = ConversationState()
    hist = history or []
    prev: dict = {}
    for h in hist:
        was_answer = bool(prev.get("clarify"))  # an answer to a clarifying question belongs to that flow only
        prev = h
        if h.get("role") == "assistant":
            st.asked_texts.add(str(h.get("content") or ""))
            c = h.get("clarify")
            if isinstance(c, dict) and c.get("term"):
                st.asked_terms[c["term"]] = max(st.asked_terms.get(c["term"], 0), int(c.get("step") or 1))
        elif h.get("role") == "user":
            text = str(h.get("content") or "")
            limits = parse_limits(text)
            if limits and not was_answer and _standalone_budget(text):
                st.limits = limits
    if hist and hist[-1].get("role") == "assistant" and isinstance(hist[-1].get("clarify"), dict) \
            and hist[-1]["clarify"].get("term"):
        st.pending = hist[-1]["clarify"]
    return st


def _standalone_budget(text: str) -> bool:
    """"my budget is 500 MAD": a budget statement that is not about a product (a budget inside a product request
    belongs to that research only)."""
    try:
        ex = lex.extract_product(intent_mod._strip_budget(text), None, "en")
        return ex.verdict != "yes" or not ex.phrase or bool(re.search(r"\bbudget\b", text, re.IGNORECASE))
    except Exception:  # noqa: BLE001
        return False


def llm_state_line(history: list[dict] | None) -> str:
    """One line for the LLM prompt: what the assistant is currently clarifying and what it already collected."""
    st = state_from_history(history)
    bits = []
    if st.pending:
        c = st.pending
        opts = ", ".join(str(o.get("label")) for o in c.get("options") or [])
        bits.append(f"You asked a clarifying question about \"{c.get('term')}\" (step {c.get('step')} of "
                    f"{c.get('max_steps', MAX_STEPS)}, options: {opts}); the user's message is probably the answer: "
                    f"map it to the right option, combine free text into the product phrase, and then offer the "
                    f"research (collected so far: {c.get('collected') or {}}).")
    elif st.asked_terms:
        bits.append("Already clarified in this conversation: " + ", ".join(sorted(st.asked_terms)) + ".")
    if st.limits:
        said = budget.phrase(st.limits.get("budget_min"), st.limits.get("budget"), lambda v: f"{v:g}")
        bits.append(f"Budget the user mentioned earlier:{said} {st.limits.get('currency') or ''}".rstrip() + ".")
    return " ".join(bits)


# ------------------------------------------------------------------ texts
def _t(en: list[str], fr: list[str] | None = None, ary: list[str] | None = None, ar: list[str] | None = None) -> dict[str, list[str]]:
    return {"en": en, "fr": fr or en, "ary": ary or fr or en, "ar": ar or en}


OPEN_VAGUE = _t(
    ["{Nm} covers quite a few things, so let me narrow it down. {q}",
     "Happy to help with {nm}! {q}",
     "I want to get this right, and {nm} can mean several things. {q}",
     "{Nm}, got it. {q}",
     "Sure! Before I search for {nm}, one quick question. {q}"],
    ["{Nm}, d'accord ! {q}", "Avec plaisir. {q}", "Pour bien cibler votre recherche de {nm}, une précision. {q}",
     "{Nm} regroupe plusieurs produits. {q}"],
    ["Wakha, {nm}! {q}", "Mzyan, {nm}. Bach nl9a lik l7aja l-s7i7a: {q}", "{Nm} fih bzaf d l-anwa3. {q}",
     "Safi, ghir ma3louma wa7da. {q}"],
    ["حسناً، {nm}. {q}", "بكل سرور! {q}", "{nm} يشمل أنواعاً كثيرة، لنحدد المطلوب. {q}"])
OPEN_BROAD = _t(
    ["{Nm}, nice! {q}",
     "Let's find you the right {nm}. {q}",
     "Great, I can help with that. {q}",
     "Good one. To find the best {nm} for you: {q}"],
    ["{Nm}, très bien ! {q}", "Trouvons le bon produit. {q}", "Avec plaisir. {q}"],
    ["{Nm}, mzyan! {q}", "Nl9aw lik l-a7ssan wa7ed. {q}", "Wakha! {q}"],
    ["{nm}، ممتاز! {q}", "لنجد لك الأنسب. {q}"])
OPEN_GIFT = _t(
    ["{ack} {q}", "{ack} Let's find something they'll love. {q}", "{ack} I'd love to help. {q}"],
    ["{ack} {q}", "{ack} Trouvons quelque chose qui lui plaira. {q}"],
    ["{ack} {q}", "{ack} Nl9aw chi 7aja t3jbo. {q}"],
    ["{ack} {q}", "{ack} سنجد شيئاً يعجبه. {q}"])
REASK = _t(
    ["Thanks, but I still need to know which kind you mean. {q}",
     "I want to pick the right one, so one more detail. {q}",
     "Not sure I caught that one. {q}"],
    ["Merci, mais j'ai encore besoin de savoir lequel. {q}", "Pour viser juste, encore une précision. {q}"],
    ["Shokran, walakin khassni n3rf ina nw3. {q}", "Bach nkhtar mzyan, bghit tafsil akhor. {q}"],
    ["شكراً، لكن ما زلت أحتاج لمعرفة النوع. {q}", "لأختار الأنسب، أحتاج تفصيلاً آخر. {q}"])
DRILL = _t(
    ["Good choice! {q}", "Nice. {q}", "Okay, getting closer. {q}"],
    ["Bon choix ! {q}", "Très bien. {q}"], ["Mzyan! {q}", "Wakha. {q}"], ["اختيار جيد! {q}", "حسناً. {q}"])
BUDGET_Q = _t(
    ["{Lab}, got it. Roughly what budget should I aim for?",
     "{Lab}, nice. What's your budget range?",
     "Noted: {lab}. And how much would you like to spend?"],
    ["{Lab}, noté. Quel budget visez-vous environ ?", "{Lab}, très bien. Quelle fourchette de prix ?"],
    ["{Lab}, wakha. Chhal b9iti tkhlles t9rib?", "{Lab}, mzyan. Ina budget 3ndk?"],
    ["{Lab}، حسناً. ما هي ميزانيتك تقريباً؟", "{Lab}، ممتاز. كم تريد أن تصرف؟"])
GENERIC_Q = {
    "options": _t(["Which kind of {nm} do you mean?"], ["Quel type de {nm} cherchez-vous ?"],
                  ["Ina nw3 dyal {nm} li bghiti?"], ["أي نوع من {nm} تريد؟"]),
    "broad": _t(["What will you use it for, and what matters most?"], ["Pour quel usage, et qu'est-ce qui compte le plus ?"],
                ["F ach ghadi tsta3mlo, w ach homa l7ajat l-mohimma?"], ["لأي استخدام، وما الأهم بالنسبة لك؟"]),
}
WHY_EXTRA = _t(
    ["The more precisely I know what you need, the better the results.",
     "A precise product means better prices and no irrelevant results."],
    ["Plus je sais précisément ce qu'il vous faut, meilleurs sont les résultats."],
    ["Kol ma kan l-wasf dqiq, kayjiw n-natayj a7ssan."],
    ["كلما كان الوصف أدق كانت النتائج أفضل."])
WHY_TAIL = _t(["So, which one?", "Which one fits?", "Pick one, or just tell me in your own words."],
              ["Alors, lequel ?", "Dites-moi ce qui convient."], ["Ina wa7ed?", "Ghir 9ol li bghiti."], ["فأيها تريد؟", "أخبرني بما تريد."])
NOTED_BUDGET = _t(["Noted, up to {m}.", "Budget noted: {m}."], ["Noté, budget jusqu'à {m}.", "Budget noté : {m}."],
                  ["Wakha, l-budget {m}.", "Budget {m}, safi."], ["حسناً، الميزانية {m}."])
SKIP_LABEL = {"en": "Just search", "fr": "Lancer la recherche", "ary": "Qleb ghir", "ar": "ابحث فقط"}
GIFT_SKIP_LABEL = {"en": "Show me popular ones", "fr": "Les plus populaires", "ary": "Qleb ghir", "ar": "ابحث فقط"}
NO_BUDGET_LABEL = {"en": "No budget limit", "fr": "Sans limite de budget", "ary": "Bla limit", "ar": "بدون حد"}
UNDER = {"en": "Under {m}", "fr": "Moins de {m}", "ary": "Under {m}", "ar": "أقل من {m}"}

OFFER = {
    "exact": _t(
        ["Got it: **{what}**{budget}. Want me to run a deep research across trusted stores and compare prices, photos and reviews?",
         "**{what}**{budget}, that's a clear target. Shall I start the research and bring back the best-ranked options?",
         "Perfect, I'll look for **{what}**{budget}. Should I start the research?"],
        ["C'est noté : **{what}**{budget}. Je lance une recherche approfondie dans des boutiques fiables ?",
         "**{what}**{budget}, c'est clair. Je démarre la recherche et je vous ramène les meilleures offres ?"],
        ["Wakha: **{what}**{budget}. Nbda l-ba7t f stores m3tamadin w nqarn l-athman w r-rwis?",
         "**{what}**{budget}, wad7. Nbda l-ba7t?"],
        ["تمام: **{what}**{budget}. هل أبدأ بحثاً معمّقاً في متاجر موثوقة؟", "**{what}**{budget}، واضح. هل أبدأ البحث؟"]),
    "skip": _t(
        ["No problem, I'll keep it broad with **{what}**{budget}. Should I start? You can tell me the exact type any time to narrow it down.",
         "Okay, **{what}**{budget} in general then. Want me to run the research and show the popular options?"],
        ["Pas de souci, je reste large avec **{what}**{budget}. Je lance la recherche ?",
         "D'accord, **{what}**{budget} en général. Je montre les options populaires ?"],
        ["Ma3lich, ghadi nqleb 3la **{what}**{budget} b chekl 3am. Nbda?", "Wakha, **{what}**{budget} 3amm. Nbda l-ba7t?"],
        ["لا مشكلة، سأبحث بشكل عام عن **{what}**{budget}. هل أبدأ؟", "حسناً، **{what}**{budget} بشكل عام. أبدأ البحث؟"]),
    "default": _t(
        ["I'd go with **{what}**{budget}, it's the most popular choice. Shall I start the research?",
         "My pick to start: **{what}**{budget}. Want me to run the research?"],
        ["Je pars sur **{what}**{budget}, c'est le choix le plus courant. Je lance la recherche ?"],
        ["Ghadi nkhtar **{what}**{budget}, hwa l-akthar tlab. Nbda?"],
        ["سأختار **{what}**{budget}، فهو الأكثر شيوعاً. هل أبدأ؟"]),
}
OFFER["free"] = OFFER["exact"]
NOTED_LIMITS = {"en": "Noted, {m}.", "fr": "Noté, {m}.", "ary": "Wakha, {m}.", "ar": "حسناً، {m}."}

GIFT_Q = {
    "ask_both": _t(
        ["What's your budget, and what are {poss} interests?", "Do you have a budget in mind, and what is {poss} style?",
         "Roughly how much would you like to spend, and what are {poss} hobbies?"],
        ["Quel est votre budget, et qu'est-ce qui lui plaît ?", "Un budget en tête, et quels sont ses centres d'intérêt ?"],
        ["Chhal b9iti tkhlles, w ach kay3jbo?", "3ndk budget? w ach kay7eb?"],
        ["ما ميزانيتك، وما الذي يحبه؟", "هل لديك ميزانية، وما اهتماماته؟"]),
    "ask_interest": _t(
        ["What are {poss} interests?", "Which of these sounds like {obj}?", "What are {poss} hobbies?"],
        ["Qu'est-ce qui lui plaît ?", "Lequel lui ressemble le plus ?"], ["Ach kay3jbo?", "Ina wa7ed kay7eb?"],
        ["ما الذي يحبه؟", "أيها يناسبه؟"]),
    "ideas": _t(
        ["Here are some ideas that usually work well. Pick one, or tell me more about {poss} taste.",
         "A few categories that make great gifts. Which one speaks to you?"],
        ["Voici des idées qui marchent bien. Choisissez-en une, ou dites-m'en plus sur ses goûts.",
         "Quelques catégories qui font de beaux cadeaux. Laquelle vous parle ?"],
        ["Hna chi afkar mzyanin. Khtar wa7da, awla gol lia 3la dwqo.", "Hna chi anwa3 dyal hdaya. Ina wa7da?"],
        ["هذه أفكار تناسب الهدايا. اختر واحدة أو أخبرني أكثر عن ذوقه.", "بعض الفئات التي تصلح هدايا. أيها يعجبك؟"]),
}
GIFT_ACK = {
    "en": ["A gift for {who}, lovely idea!", "A present for {who}, nice!", "Great, a gift for {who}."],
    "fr": ["Un cadeau pour {who}, belle idée !", "Un cadeau pour {who}, super."],
    "ary": ["Hdiya l {who}, fikra mzyana!", "Hdiya l {who}, wakha!"],
    "ar": ["هدية لـ{who}، فكرة جميلة!", "هدية لـ{who}، رائع!"],
}
GIFT_ACK_ANON = {"en": ["A gift, lovely!", "A present, nice idea!"], "fr": ["Un cadeau, belle idée !"],
                 "ary": ["Hdiya, fikra mzyana!"], "ar": ["هدية، فكرة جميلة!"]}
_PRON = {"female": {"poss": "her", "obj": "her"}, "male": {"poss": "his", "obj": "him"},
         "kid": {"poss": "their", "obj": "them"}, "neutral": {"poss": "their", "obj": "them"}}
GIFT_DEFAULT = {"female": "perfume", "male": "men's watch", "kid": "educational toys", "neutral": "perfume"}
_WHO_FR = {"wife": "votre femme", "mom": "votre maman", "mum": "votre maman", "mother": "votre mère", "sister": "votre sœur",
           "husband": "votre mari", "dad": "votre papa", "father": "votre père", "brother": "votre frère",
           "friend": "un ami"}


def _first_unused(variants: list[str], used: set[str], seed: int = 0) -> str:
    """The first (already formatted) variant the conversation has not seen; all seen -> cycle by `seed`."""
    for v in variants:
        if v not in used:
            return v
    return variants[seed % len(variants)]


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:]


def fmt_money(v: float, currency: str | None) -> str:
    s = fx.fmt_money(v, currency, trim=True)
    return re.sub(r"\.00(?= [A-Z]{3}$)", "", s)


def _round2(v: float) -> float:
    step = 10 ** max(0, len(str(int(v))) - 2)
    return float(max(step, round(v / step) * step))


# ------------------------------------------------------------------ building the messages
def _nm(term: amb.Term, lang: str, shown: str = "") -> str:
    if shown and lang in ("en", "fr") and re.match(r"^[a-z' -]+$", shown):
        return shown
    return term.names.get(lang) or term.names["en"]


def _question(term: amb.Term, lang: str, kind: str, nm: str) -> str:
    if lang == "en" and term.question:
        return term.question
    key = "broad" if term.level == "broad" else "options"
    return GENERIC_Q[key][lang][0].format(nm=nm)


def _labels(options: list[amb.Option], lang: str) -> list[dict]:
    return [{"label": o.label_for(lang), "query": o.query} for o in options]


def _metadata(term: amb.Term, lang: str, step: int, kind: str, question: str, options: list[dict],
              skip: dict, original: str, collected: dict, parent: str | None, repeats: int, group: str | None,
              extra_quick: list[str] | None = None) -> dict:
    quick = [o["label"] for o in options] + (extra_quick or []) + [skip["label"]]
    clarify = {"term": term.key, "question": question, "step": step, "max_steps": MAX_STEPS, "kind": kind,
               "lang": lang, "original": original, "options": options, "skip": skip, "collected": collected,
               "parent": parent, "repeats": repeats}
    if group:
        clarify["group"] = group
    return {"type": "chat", "guidance": "clarify", "clarify": clarify, "quick_replies": quick[:10]}


def _collected_note(collected: dict, lang: str, currency: str | None, skip_budget: bool = False) -> str:
    b = collected.get("budget")
    if collected.get("budget_min") and not skip_budget:
        return NOTED_LIMITS[lang].format(m=_limits_text(collected, lang, currency).strip()) + " "
    if not b or skip_budget:
        return ""
    return NOTED_BUDGET[lang][0].format(m=fmt_money(b, collected.get("currency") or currency)) + " "


def _ask_options(term: amb.Term, st: ConversationState, lang: str, *, step: int, options: list[amb.Option],
                 shown: str, original: str, collected: dict, currency: str, name: str | None = None,
                 parent: str | None = None, repeats: int = 0, reask: bool = False, why: bool = False,
                 group: str | None = None, ack: str = "") -> Turn:
    nm = _nm(term, lang, shown)
    gift = term.level == "gift"
    skip = {"label": (GIFT_SKIP_LABEL if gift else SKIP_LABEL)[lang], "query": _skip_query(term, group, original)}
    note = _collected_note(collected, lang, currency)
    seed = len(st.asked_texts)
    if gift:
        pron = _PRON.get(group or "neutral", _PRON["neutral"])
        if why:
            variants = [f"{WHY_EXTRA[lang][0]} {t}" for t in WHY_TAIL[lang]]
            question = variants[0]
        elif parent:  # step 2: concrete categories
            question = GIFT_Q["ideas"][lang][0].format(**pron)
            variants = [note + d.format(q=GIFT_Q["ideas"][lang][i % len(GIFT_Q["ideas"][lang])].format(**pron))
                        for i, d in enumerate(DRILL[lang])]
        else:
            key = "ask_interest" if collected.get("budget") else "ask_both"
            qs = [x.format(**pron) for x in GIFT_Q[key][lang]]
            question = qs[0]
            acks = [ack] if ack else GIFT_ACK_ANON[lang]
            variants = [f"{note}{a} {q}" for a in acks for q in qs]
        text = _first_unused(variants, st.asked_texts, seed)
    else:
        question = _question(term, lang, "options", nm)
        if why:
            extra = term.why if (lang == "en" and term.why) else WHY_EXTRA[lang][0]
            variants = [f"{extra} {t}" for t in WHY_TAIL[lang]]
        elif parent:
            variants = [v.format(q=note + _drill_q(parent, lang)) for v in DRILL[lang]]
        elif reask:
            variants = [note + v.format(q=question) for v in REASK[lang]]
        else:
            tpl = OPEN_BROAD if term.level == "broad" else OPEN_VAGUE
            variants = [note + v.format(nm=nm, Nm=_cap(nm), q=question) for v in tpl[lang]]
            if name and not st.asked_terms and lang == "en":
                first = variants[0]
                variants.insert(0, f"{name}, {first[:1].lower()}{first[1:]}" if not note else f"{name}, {first}")
        text = _first_unused(variants, st.asked_texts, seed)
    meta = _metadata(term, lang, step, "options", question, _labels(options, lang), skip, original, collected, parent,
                     repeats, group)
    return Turn(action="ask", content=text, metadata=meta, term=term.key, language=lang)


def _drill_q(parent: str, lang: str) -> str:
    return {"en": f"Which {parent.lower()} exactly?", "fr": f"Lequel exactement ({parent}) ?",
            "ary": f"Ina wa7ed b-diqqa ({parent})?", "ar": f"أيها بالتحديد ({parent})؟"}[lang]


def _skip_query(term: amb.Term, group: str | None, original: str) -> str:
    if term.level == "gift":
        return GIFT_DEFAULT.get(group or "neutral", "perfume")
    return term.default or original or term.base


def _budget_options(term: amb.Term, currency: str) -> list[dict]:
    out = []
    for eur in term.budget_eur or ():
        v = _round2(fx.convert(eur, "EUR", currency) or eur)
        out.append((v, fmt_money(v, currency)))
    return [{"v": v, "m": m} for v, m in out]


def _ask_budget(term: amb.Term, st: ConversationState, lang: str, *, query: str, label: str, collected: dict,
                currency: str, original: str, repeats: int = 0) -> Turn:
    chips = _budget_options(term, currency)
    variants = [v.format(Lab=_cap(label), lab=label) for v in BUDGET_Q[lang]]
    text = _first_unused(variants, st.asked_texts, len(st.asked_texts))
    options = [{"label": UNDER[lang].format(m=c["m"]), "query": query, "budget": c["v"]} for c in chips]
    skip = {"label": NO_BUDGET_LABEL[lang], "query": query}
    coll = {**collected, "query": query}
    meta = _metadata(term, lang, 2, "budget", text, options, skip, original, coll, None, repeats, None)
    return Turn(action="ask", content=text, metadata=meta, term=term.key, language=lang)


def _offer(term_key: str, query: str, mode: str, collected: dict, lang: str, currency: str, st: ConversationState,
           must_have: list[str] | None = None) -> Turn:
    bstr = _limits_text(collected, lang, currency)
    variants = [v.replace("{budget}", bstr) for v in OFFER[mode][lang]]
    text = variants[len(st.asked_texts) % len(variants)]  # {what} is filled by the caller (cleaned title)
    return Turn(action="offer", content=text, request=query, budget_max=collected.get("budget"),
                budget_min=collected.get("budget_min"), currency=collected.get("currency"),
                must_have=list(must_have or collected.get("must_have") or []), mode=mode, term=term_key, language=lang,
                location=collected.get("location") if isinstance(collected.get("location"), dict) else None)


# ------------------------------------------------------------------ parsing a reply
def _limits_text(collected: dict, lang: str, currency: str | None) -> str:
    cur = collected.get("currency") or currency
    return budget.phrase(collected.get("budget_min"), collected.get("budget"), lambda v: fmt_money(v, cur), lang)


def parse_limits(text: str, loose: bool = False) -> dict:
    """{"budget": maximum, "budget_min": minimum, "currency"}, {} when the text names no price."""
    low, b, cur = intent_mod._limits(text)
    if b is None and low is None and loose:
        m = re.search(r"(?<![\w.])(\d[\d.,]*)\s*(k)?(?![\w])", text.lower())
        if m:
            v = parse_price(m.group(1))
            if v:
                b = v * 1000 if m.group(2) else v
    if b is None and low is None:
        return {}
    return {"budget": b, "currency": cur} | ({"budget_min": low} if low else {})


def _strip_budget(text: str) -> str:
    return intent_mod._strip_budget(text) if parse_limits(text) else text


def _looks_unrelated(text: str, language: str, probe) -> bool:
    """The reply is a new product request / a follow-up of a research, not an answer to the question."""
    try:
        if probe and probe(text):
            return True
        if re.search(r"\b\d+\s*(?:gb|tb|mb|mah|inch|hz|w|kg|l|ml|cm|mm|pouces?)\b", text.lower()):
            return False  # "16gb ram", "55 inch": an attribute of the product being clarified
        ex = lex.extract_product(text, None, language)
        if ex.verdict == "yes" and not amb.is_prepositional(text):
            many = len(amb.content_tokens(text)) >= 2 or bool(re.search(r"\d", text))
            if ex.kind in ("model", "vehicle", "category") or (ex.kind == "brand" and many):
                return True
        return ex.verdict == "no"
    except Exception:  # noqa: BLE001
        return False


# ------------------------------------------------------------------ the pending clarification
def _term_of(c: dict) -> amb.Term | None:
    key = c.get("term")
    if key == "gift":
        return amb.gift_term(c.get("group") or "neutral")
    return amb.TERMS.get(key)


def _current_options(term: amb.Term, c: dict) -> list[amb.Option]:
    parent = c.get("parent")
    if parent:
        for o in term.options:
            if o.label == parent or o.query == parent.lower():
                return list(o.then)
    return list(term.options)


def _resolve_pending(st: ConversationState, message: str, *, language: str, name: str | None, currency: str,
                     probe) -> Turn | None:
    c = st.pending or {}
    term = _term_of(c)
    if term is None:
        return None
    lang = c.get("lang") if c.get("lang") in LANGS else "en"
    detected = amb.lang_mod.detect(message)
    if detected in ("fr", "ar") and detected != lang and len(message.split()) >= 3:
        lang = detected
    step = int(c.get("step") or 1)
    collected = dict(c.get("collected") or {})
    original = c.get("original") or term.base
    kind = c.get("kind") or "options"
    group = c.get("group")
    text = message.strip()
    limits = parse_limits(text, loose=(kind == "budget"))
    if limits:
        collected.pop("budget_min", None)
        collected |= {**limits, "currency": limits["currency"] or collected.get("currency")}
    rest = _strip_budget(text) if limits else text
    rest = rest.strip()
    meta = amb.meaning(rest) if rest else None
    gift = term.level == "gift"

    def finish(query: str, mode: str, must: list[str] | None = None) -> Turn:
        return _offer(term.key, query, mode, collected, lang, currency, st, must)

    # ---- budget step
    if kind == "budget":
        query = collected.get("query") or original
        if limits or meta in ("skip", "idk", "choose"):
            return finish(query, "exact")
        if meta == "why":
            return _ask_budget(term, st, lang, query=query, label=query, collected=collected, currency=currency,
                               original=original, repeats=int(c.get("repeats") or 0) + 1)
        if rest and _looks_unrelated(rest, language, probe):
            return None
        extras = [t for t in amb.content_tokens(rest, term.term_words())][:4]
        must = [e for e in extras if e not in query.split()]
        return finish(query, "exact", must)

    # ---- options step
    opts = _current_options(term, c)
    repeats = int(c.get("repeats") or 0)
    if meta == "why":
        if repeats >= 1:
            return finish(_skip_query(term, group, original), "skip")
        return _ask_options(term, st, lang, step=step, options=opts, shown=original, original=original,
                            collected=collected, currency=currency, parent=c.get("parent"), repeats=repeats + 1,
                            why=True, group=group)
    if meta in ("skip", "idk"):
        return finish(_skip_query(term, group, original), "skip")
    if meta == "choose":
        dq = term.default or (None if not gift else GIFT_DEFAULT.get(group or "neutral"))
        if dq:
            return finish(dq, "default")
        return finish(original or term.base, "skip")
    rest, attrs = _split_attrs(rest)
    if attrs:
        collected["must_have"] = list(dict.fromkeys([*collected.get("must_have", []), *attrs]))
    hit = amb.match_option(term, rest, opts) if rest else None
    if hit is None and rest:
        hit = amb.match_option(term, rest)  # the user jumped to another level / option
    if hit is None:
        if not rest:  # only a budget: keep it, ask the same thing again (no step consumed)
            return _ask_options(term, st, lang, step=step, options=opts, shown=original, original=original,
                                collected=collected, currency=currency, parent=c.get("parent"),
                                repeats=repeats + 1, group=group, reask=True)
        if _looks_unrelated(rest, language, probe):
            return None
        other = amb.find(rest)
        if other is not None and other.term.key != term.key:
            return None  # another vague word ("case" while asked about chargers): a new request
        ct = amb.content_tokens(rest, term.term_words())
        if gift:
            if step < MAX_STEPS:
                return _ask_options(term, st, lang, step=step + 1, options=opts, shown=original, original=original,
                                    collected=collected, currency=currency, parent=c.get("parent"),
                                    group=group, reask=True)
            return finish(_skip_query(term, group, original), "skip")
        if ct and len(ct) <= 3 and not amb.is_prepositional(rest):
            return _after_option(term, st, lang, f"{' '.join(ct)} {term.base}".strip(), "free", collected, currency,
                                 step, original, [], False)
        if step < MAX_STEPS:
            return _ask_options(term, st, lang, step=step + 1, options=opts, shown=original, original=original,
                                collected=collected, currency=currency, parent=c.get("parent"), group=group,
                                reask=True)
        return finish(original or term.base, "skip", ct[:4])
    option, extras = hit
    if option.then and step < MAX_STEPS and not extras:
        collected["interest"] = option.label
        return _ask_options(term, st, lang, step=step + 1, options=list(option.then), shown=original,
                            original=original, collected=collected, currency=currency, parent=option.label,
                            group=group)
    query = " ".join([option.query, *[e for e in extras if e not in option.query.split()]]).strip()
    return _after_option(term, st, lang, query, "exact", collected, currency, step, original, [], True)


def _split_attrs(text: str) -> tuple[str, list[str]]:
    """"gaming with 16gb ram" -> ("gaming", ["16gb ram"]): explicit feature requests become must-haves."""
    m = re.search(r"\b(?:with|avec|b)\s+([^,.;]{2,40}?)\s*[,.;]?\s*$", text.strip(), re.IGNORECASE)
    if not m:
        return text.strip(" ,.;"), []
    return text[:m.start()].strip(" ,.;"), [m.group(1).strip().lower()]


def _after_option(term: amb.Term, st: ConversationState, lang: str, query: str, mode: str, collected: dict,
                  currency: str, step: int, original: str, must: list[str], is_option: bool) -> Turn:
    """The refined phrase is known. Broad terms still without a budget get ONE budget question (step 2)."""
    collected = {**collected}
    if must:
        collected["must_have"] = list(dict.fromkeys([*collected.get("must_have", []), *must]))
    if term.level == "broad" and term.budget_eur and not (collected.get("budget") or collected.get("budget_min")) and step < MAX_STEPS:
        label = query
        return _ask_budget(term, st, lang, query=query, label=label, collected=collected, currency=currency,
                           original=original)
    return _offer(term.key, query, mode, collected, lang, currency, st)


# ------------------------------------------------------------------ starting a clarification
_GIFT_WORDS = {norm for norm in amb.GIFT_ALIASES}
_FILLER_GIFT = set("""a an the my our your for to of and or with some something anything me i want need looking buy get
find please pls give gift gifts present presents idea ideas suggestion suggestions recommend help what should can you
could would like im im i'm am is it as this that one ones special nice good great best""".split())


def _gift_info(message: str) -> tuple[bool, str | None, str | None, list[str]]:
    """(is a gift request, recipient word, occasion, leftover content words)."""
    toks = amb.toks(message)
    recipient = next((t for t in toks if t in amb.GIFT_RECIPIENTS), None)
    occasion = next((t for t in toks if t in amb.GIFT_OCCASIONS), None)
    open_ended = {"something", "anything", "surprise", "quelque", "surprendre"} & set(toks)
    if not any(t in _GIFT_WORDS for t in toks) and not (recipient and (occasion or open_ended)):
        return False, None, None, []
    if not recipient and not occasion and {"ideas", "idea", "idees", "idee", "suggestions"} & set(toks):
        return False, None, None, []  # "gift ideas": a discovery request (product_lexicon)
    drop = _FILLER_GIFT | set(amb.GIFT_RECIPIENTS) | set(amb.GIFT_OCCASIONS) | amb._PLACES | amb._MODIFIERS
    # the French / Darija wrappers are in amb._STOP already
    left = [t for t in toks if t not in drop and t not in amb._STOP and not t.isdigit() and t not in {"mad", "dh", "dhs", "eur", "usd", "k"}]
    return True, recipient, occasion, left


def _who(recipient: str | None, message: str, lang: str) -> str:
    if not recipient:
        return ""
    possessive = bool(re.search(r"\b(?:my|mon|ma|mes|our)\s+" + re.escape(recipient), message, re.IGNORECASE)) or lang == "ary"
    if lang == "fr":
        return _WHO_FR.get(recipient, ("votre " if possessive else "") + recipient)
    if lang == "ary":
        return recipient
    if lang == "ar":
        return recipient
    return ("your " if possessive else "a ") + recipient


def _start_gift(message: str, st: ConversationState, lang: str, currency: str, name: str | None) -> Turn | None:
    is_gift, recipient, occasion, left = _gift_info(message)
    if not is_gift:
        return None
    group = amb.GIFT_RECIPIENTS[recipient][0] if recipient else "neutral"
    term = amb.gift_term(group)
    collected: dict = {}
    if recipient:
        collected["recipient"] = recipient
    if occasion:
        collected["occasion"] = occasion
    collected |= parse_limits(message) or st.limits
    if left:  # "gift watch for dad": the interest / product is already named
        hit = amb.match_option(term, " ".join(left))
        if not hit:
            return None
        option, extras = hit
        if option.then:
            collected["interest"] = option.label
            return _ask_options(term, st, lang, step=2, options=list(option.then), shown="gift", original="gift",
                                collected=collected, currency=currency, parent=option.label, group=group)
        return _offer("gift", option.query, "exact", collected, lang, currency, st)
    who = _who(recipient, message, lang)
    if who:
        ack = _first_unused([a.format(who=who) for a in GIFT_ACK[lang]], st.asked_texts, len(st.asked_texts))
    else:
        ack = ""
    if occasion and who and lang == "en":
        ack = ack.rstrip("!.") + f" for the {occasion}!" if occasion not in ("mother's day", "father's day") else ack
    return _ask_options(term, st, lang, step=1, options=list(term.options), shown="gift", original="gift",
                        collected=collected, currency=currency, group=group, ack=ack, name=name)


def _start(message: str, st: ConversationState, *, language: str, name: str | None, currency: str,
           has_results: bool, probe) -> Turn | None:
    lang = _lang(language)
    gift = _start_gift(message, st, lang, currency, name)
    if gift is not None:
        return gift
    limits = parse_limits(message)
    text = _strip_budget(message) if limits else message
    try:
        ex = lex.extract_product(text, None, "fr" if language in ("fr", "ary") else "en")
        phrase = ex.phrase if ex.verdict in ("yes", "uncertain") else ""
        typo = bool(ex.corrected_from)
    except Exception:  # noqa: BLE001
        phrase, typo = "", False
    det = amb.find(text, phrase)
    if det is None:
        return None
    term = det.term
    if typo and term.level == "broad":
        return None  # "labtop": the normal offer says "I assumed you meant laptop"; no second question on top
    toks = amb.toks(message)
    modifier = any(t in amb._MODIFIERS for t in toks)
    if term.level == "broad" and (has_results or modifier or (probe and probe(message))):
        return None  # a searching sentence ("best laptop"), or the user is mid-research: offer it as usual
    collected: dict = dict(limits or (st.limits if term.level == "broad" else {}))
    if det.direct:
        query = " ".join([det.direct.query, *[e for e in det.extras if e not in det.direct.query.split()]])
        return _offer(term.key, query, "exact", collected, lang, currency, st)
    return _ask_options(term, st, lang, step=1, options=list(term.options), shown=det.shown, original=det.shown,
                        collected=collected, currency=currency, name=name)


def handle(message: str, history: list[dict] | None, *, language: str = "en", name: str | None = None,
           currency: str = "EUR", has_results: bool = False, probe=None) -> Turn:
    """One user message -> pass | ask | offer. `probe(text)` says whether a text is a follow-up of the previous
    research (those are never treated as clarification answers). Never raises."""
    try:
        st = state_from_history(history)
        lang = _lang(language)
        if st.pending:
            pend_lang = st.pending.get("lang")
            if language == "en" and pend_lang in LANGS and len(message.split()) <= 3:
                lang = pend_lang
            turn = _resolve_pending(st, message, language=language, name=name, currency=currency, probe=probe)
            if turn is not None:
                return turn
        return _start(message, st, language=lang, name=name, currency=currency, has_results=has_results,
                      probe=probe) or Turn()
    except Exception:  # noqa: BLE001 - the dialogue layer must never break the chat
        log.exception("dialogue manager failed")
        return Turn()


# ------------------------------------------------------------------ helpers for the chat turn
def offer_text(turn: Turn, what: str) -> str:
    return turn.content.replace("{what}", what)


_RECOMMEND = re.compile(r"\b(?:best|top|recommend\w*|good|meilleurs?|meilleure|conseill\w+|a7ssan|ahssan)\b", re.IGNORECASE)


def budget_note(query: str, message: str, budget_known: bool, currency: str, lang: str) -> str:
    """"best laptops for students" (no budget): one optional sentence that invites a budget. "" when not useful."""
    if budget_known or not _RECOMMEND.search(message):
        return ""
    words = amb.toks(query)
    term = next((amb.TERMS[k] for k in (amb.lookup([w]) for w in words) if k and amb.TERMS[k].budget_eur), None)
    if not term or not term.budget_eur:
        return ""
    ex = fmt_money(_round2(fx.convert(term.budget_eur[1], "EUR", currency) or term.budget_eur[1]), currency)
    lang = _lang(lang)
    return {"en": f" Prices vary a lot here: tell me a budget (say, under {ex}) and I'll narrow it down, or I'll show the best across all prices.",
            "fr": f" Les prix varient beaucoup : dites-moi un budget (par ex. moins de {ex}) pour affiner, sinon je montre le meilleur tous prix confondus.",
            "ary": f" L-athman kat-tbdl bzaf: gol lia l-budget (b7al {ex}) w n9ddha, ola nbayn lik l-a7ssan.",
            "ar": f" الأسعار تتفاوت كثيراً: أخبرني بميزانيتك (مثلاً أقل من {ex}) لأضيّق النتائج."}[lang]


MAX_OPTIONS = 5


def clarify_from_llm(data: dict | None, lang: str = "en") -> tuple[dict, list[str]] | None:
    """Validate the `clarify` object an LLM returned -> (metadata.clarify, quick replies), or None."""
    if not isinstance(data, dict):
        return None
    term = str(data.get("term") or "").strip()[:40]
    question = str(data.get("question") or "").strip()[:300]
    raw = data.get("options")
    options = []
    if isinstance(raw, list):
        for o in raw:
            if isinstance(o, dict) and str(o.get("label") or "").strip():
                label = str(o["label"]).strip()[:40]
                options.append({"label": label, "query": str(o.get("query") or label).strip()[:80]})
            elif isinstance(o, str) and o.strip():
                options.append({"label": o.strip()[:40], "query": o.strip()[:80]})
    # the skip button is ours: the model likes to add its own "Just search" as an option
    skips = {s.lower() for s in SKIP_LABEL.values()} | {"just search"}
    options = [o for o in options if o["label"].lower() not in skips][:MAX_OPTIONS]
    if not term or not options:
        return None
    try:
        step = max(1, min(MAX_STEPS, int(data.get("step") or 1)))
    except (TypeError, ValueError):
        step = 1
    skip = {"label": SKIP_LABEL[_lang(lang)], "query": term}
    clarify = {"term": term, "question": question, "step": step, "max_steps": MAX_STEPS, "kind": "options",
               "lang": lang, "original": term, "options": options, "skip": skip,
               "collected": data.get("collected") if isinstance(data.get("collected"), dict) else {},
               "parent": None, "repeats": 0}
    return clarify, [o["label"] for o in options] + [skip["label"]]


def vague_query(query: str, history: list[dict] | None, has_results: bool = False) -> Turn:
    """Safety net for the LLM path: its research query is a vague bare word we have not clarified yet -> the rule
    clarification (None-action Turn when the query is fine)."""
    st = state_from_history(history)
    det = amb.find(query)
    if det is None or det.term.level == "broad" or st.asked_terms.get(det.term.key) or st.pending:
        return Turn()
    return _ask_options(det.term, st, "en", step=1, options=list(det.term.options), shown=det.shown,
                        original=det.shown, collected={}, currency="EUR")
