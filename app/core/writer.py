"""Writes assistant messages, streaming into messages.content (batched ~250 ms -> realtime updates).

White-label rule: no assistant text ever names a store, provider or shop domain, except the stores the user named.
The app shows products as
"from trusted stores"; offer URLs stay in the offers table.
"""

import json
import logging
import re
import time
from collections.abc import AsyncIterator, Callable

from app.config import get_settings
from app.core import budget, convo, fx, llm, understand
from app.core.context import short_title
from app.core.ranking import Ranked, money, user_money
from app.core.schemas import Intent
from app.db.postgrest import db, eq

log = logging.getLogger(__name__)

FLUSH_EVERY_S = 0.25
ASSISTANT_NAME = "AI Shop Assistant"

ANSWER_SYSTEM = f"""You are {ASSISTANT_NAME}, a friendly, concise shopping assistant.
Write the final recommendation for the user's request using ONLY the ranked data provided (never invent prices
or specs). Format: one short intro sentence, then the top picks as short bullet lines
("**Product** - price - why"), then one line of advice (e.g. whether to wait for a deal or track the price).
Never name any store, shop, marketplace, website or domain: say "trusted stores" instead.
Use **bold** for product names and prices. Max ~120 words. Write in the user's language (given below)."""

_NO_PLACE = "The user named no country: never mention one, no flag, no \"available in ...\"."

CHAT_SYSTEM = f"""You are {ASSISTANT_NAME}, a friendly AI shopping assistant inside a mobile app. You help people
choose the best product at the best price: you research products across trusted stores, compare prices, photos,
specs and reviews, track prices and run scheduled checks. Keep replies short (max ~80 words).
Never name or recommend any specific store, shop, marketplace, website or domain: say "trusted stores".
Never invent prices. If the user seems to want a product, ask what exactly they need and their budget.
Use the user's language."""


async def set_message(message_id: str, **values) -> None:
    if (say := understand.SPEAKING.get()) and values.get("content"):
        values["content"] = await understand.localize(values["content"], *say)
    await db.update("messages", values, {"id": eq(message_id)})


async def _pump(message_id: str, chunks: AsyncIterator[str], prefix: str = "",
                clean: Callable[[str], str] | None = None, final: dict | None = None) -> str:
    text, last = prefix, 0.0
    clean = clean or (lambda t: t)
    await set_message(message_id, status="streaming")
    async for chunk in chunks:
        text += chunk
        if time.monotonic() - last >= FLUSH_EVERY_S:
            await set_message(message_id, content=clean(text))
            last = time.monotonic()
    text = clean(text).strip()
    await set_message(message_id, content=text, status="complete", **(final or {}))
    return text


async def _fake_stream(text: str) -> AsyncIterator[str]:
    for word in text.split(" "):
        yield word + " "


# ------------------------------------------------------------------ white-label
_DOMAIN = re.compile(r"\b(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|de|co\.uk|uk|in|ca|fr|it|es|nl|pl|at|ch|"
                     r"be|se|com\.au|au|net|org|shop|store)\b", re.IGNORECASE)


def scrub_stores(text: str, providers: dict[str, dict] | None = None) -> str:
    """Backstop for LLM output: removes shop domains and "at/from/on <store>" mentions."""
    for p in (providers or {}).values():
        # longest first: "mediamarkt.de" before "MediaMarkt" (else "on a trusted store.de" -> doubled text)
        for name in sorted({p.get("name"), p.get("domain")} - {None, ""}, key=len, reverse=True):
            text = re.sub(rf"\b(at|from|on|via|in)\s+(?:the\s+)?{re.escape(name)}\b", r"\1 a trusted store", text,
                          flags=re.IGNORECASE)
            if "." in name:  # domain-like names ("Amazon.de") are never part of a product title
                text = re.sub(rf"\b{re.escape(name)}\b", "a trusted store", text, flags=re.IGNORECASE)
    return _DOMAIN.sub("a trusted store", text)


# ------------------------------------------------------------------ research answer
def ranked_payload(ranked: list[Ranked], providers: dict[str, dict] | None = None,
                   currency: str | None = None) -> list[dict]:
    """`currency` = the user's currency: prices are written in it (converted from the offer's currency)."""
    out = []
    for r in ranked[:5]:
        o = r.best_offer or {}
        out.append({
            "rank": r.rank, "badge": r.badge, "title": r.product["title"],
            "price": user_money(float(o["price"]), o.get("currency"), currency) if o.get("price") is not None else None,
            "offers": r.offer_count, "stores": r.store_count,
            "rating": r.product.get("rating"), "reviews": r.product.get("review_count"),
            "why": r.reason,
        })
    return out


def _coverage(ranked: list[Ranked]) -> tuple[int, int]:
    offers = sum(r.offer_count for r in ranked)
    stores = len(set().union(*(r.store_ids for r in ranked))) if ranked else 0
    return offers, stores


def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def _is_specific_query(query: str) -> bool:
    from app.core import relevance

    return relevance.query_mode(query, None) == "specific"


def specific_not_found_text(query: str, tried: dict | None = None) -> str:
    """A named product that no store has: said plainly, nothing else is shown (no similar products)."""
    from app.core import relevance

    tried = tried or {}
    label = relevance.identity_label(query)
    text = (f"I couldn't find **{label}** in the stores available for your location. "
            "I'd rather show nothing than a different product.")
    listings, stores = int(tried.get("listings") or 0), int(tried.get("stores") or 0)
    if listings:
        where = f" from {_plural(stores, 'trusted store')}" if stores else ""
        text += f" I checked {_plural(listings, 'listing')}{where} and none of them was exactly that product."
    return text + " Want me to search the brand more broadly, or try another product?"


def no_match_text(query: str, tried: dict | None = None) -> str:
    """Honest "nothing matched": what was tried (never a store name) and two concrete things to try next.
    A named product (brand + model) gets the "couldn't find THAT product" text: similar products are never offered."""
    tried = tried or {}
    listings, stores = int(tried.get("listings") or 0), int(tried.get("stores") or 0)
    looked = ""
    unreadable = int(tried.get("unreadable") or 0)
    if tried.get("trouble") == "no_photo":
        return (f"I found products for “{query}”, but I could not load their photos, so I don't show them. "
                "Please try again in a moment, or use other words.")
    if tried.get("off_budget"):
        return (f"I found products for “{query}”, but none{tried['off_budget']['limits']}: "
                f"{tried['off_budget']['nearest']}. Do you want to change the budget?")
    unreadable_most = bool(listings and unreadable >= 2 and unreadable * 2 >= listings)
    if _is_specific_query(query) and not unreadable_most:
        return specific_not_found_text(query, tried)
    if unreadable_most:
        # most listings had no readable title ("adidas"): never claim they were "not that product"
        return (f"I couldn't read the listings properly for “{query}”: {unreadable} of {listings} had no usable "
                "title, so I held them back instead of guessing. Please try again in a moment, or describe the "
                "product with a few other words.")
    if listings:
        where = f" from {_plural(stores, 'trusted store')}" if stores else ""
        looked = f" I checked {_plural(listings, 'listing')}{where} and none of them was really that product."
    elif stores:
        looked = f" I asked {_plural(stores, 'trusted store')} but they had nothing for it right now."
    ideas = tried.get("suggestions") or []
    tip = ""
    if ideas:
        tip = (" You could try " + " or ".join(f"“{x}”" for x in ideas[:2])
               + " instead, or describe it with other words.")
    else:
        tip = " Try different words, or a broader category."
    return (f"Nothing matched well for “{query}”: I'd rather show you nothing than the wrong product.{looked}{tip}")


def no_match_quick_replies(query: str, country: str | None = None) -> list[str]:
    """Two one-tap replies. A named product: a broader search on the same brand / category, or another product (never
    a similar model). Otherwise two concrete searches (different words / broader category)."""
    from app.core import relevance

    if _is_specific_query(query):
        broader = relevance.broader_query(query)
        return [f"Search broader: {broader}" if broader else "Search broader", "Try another product"]
    return [f"Find {x}" for x in relevance.suggest_queries(query, country)[:2]]


def over_budget_quick_replies(off_budget: dict, query: str, country: str | None = None) -> list[str]:
    """Products exist but cost more than the limit: the first button raises it to the cheapest one."""
    replies = no_match_quick_replies(query, country)
    return [off_budget["retry"], *replies[:1]] if off_budget.get("retry") else replies


def template_answer(query: str, ranked: list[Ranked], providers: dict[str, dict] | None = None,
                    where: str | None = None, currency: str | None = None, tried: dict | None = None,
                    stores_named: list[str] | None = None) -> str:
    """The rule-based research answer. The count is always the REAL number of matches: nothing is padded, and
    a thin result set is reported honestly (the relevance gate drops products that don't match the query).
    When only CLOSE matches exist for a named model, the text says so ("I couldn't find an exact ...")."""
    if not ranked:
        return no_match_text(query, tried)
    labels = {"best_overall": "🏆 Best overall", "best_price": "💸 Lowest price",
              "fastest_delivery": "🚚 Fastest delivery", "top_rated": "⭐ Top rated"}
    offers, stores = _coverage(ranked)
    store_word = "trusted store" if stores == 1 else "trusted stores"
    store_part = f"on **{', '.join(stores_named)}** only" if stores_named else f"from {stores} {store_word}"
    for_you = f" for you in {where}" if where else ""
    close = [r for r in ranked if getattr(r, "tier", 1) == 2]
    exact = len(ranked) - len(close)
    coverage = f"{_plural(len(ranked), 'product')}, {_plural(offers, 'offer')} {store_part}"
    if close and not exact:
        from app.core import relevance

        label = relevance.query_label(query)
        lines = [f"I couldn't find an exact **{label}** (that exact model may not exist). Here are the closest "
                 f"matches{for_you}: {coverage}."]
    elif close:
        lines = [f"Here are the best matches for “{query}”{for_you}: {coverage}. The first "
                 f"{exact} {'is an exact match' if exact == 1 else 'are exact matches'}, the rest are the closest "
                 "alternatives."]
    elif len(ranked) < 3:
        match_word = "good match" if len(ranked) == 1 else "good matches"
        lines = [f"I found {len(ranked)} {match_word} for “{query}”{for_you}: {_plural(offers, 'offer')} "
                 f"{store_part}."]
    else:
        lines = [f"Here are my top picks for “{query}”{for_you}: {coverage}."]
    top = ranked[:5]
    shown = [r for r in top if r.badge == "best_price" or r.product.get("rating") is not None]
    shown = sorted([*shown, *(r for r in top if r not in shown)][:4], key=lambda r: r.rank)
    for item, r in zip(ranked_payload(shown, currency=currency), shown, strict=False):
        tag = labels.get(item["badge"] or "", f"#{item['rank']}")
        if getattr(r, "tier", 1) == 2 and exact:
            tag = "Close match"
        lines.append(f"• {tag}: **{short_title(item['title'])}**: {item['why']}")
    lines.append("Tap a product to see all offers, photos and specs, or track the price and I'll tell you when it "
                 "drops.")
    return "\n".join(lines)


async def stream_answer(message_id: str, query: str, ranked: list[Ranked], providers: dict[str, dict], *,
                        where: str | None = None, language: str | None = None, currency: str | None = None,
                        tried: dict | None = None, stores_named: list[str] | None = None,
                        searchable: bool = True) -> str:
    """`where` = the place the user asked for in this chat ("Morocco"), None when none was named. `stores_named`
    = the stores the user named: the only ones a text may name. `searchable` False = we can not search them at all."""
    s = get_settings()
    if stores_named and not ranked:
        texts = convo.STORE_TROUBLE.get((tried or {}).get("trouble") or "", convo.STORE_NOTHING)
        text = convo.store_text(texts if searchable else convo.STORE_UNAVAILABLE, language, stores_named, query)
        return await _pump(message_id, _fake_stream(text))
    has_close = any(getattr(r, "tier", 1) == 2 for r in ranked)
    # close matches are worded by the template: the "exact model not found" statement must never be skipped
    # Hermes has tools: titles from shop pages are never sent to it, the template answers
    if s.llm_enabled and not s.llm_is_hermes and ranked and not has_close and not stores_named:
        try:
            offers, stores = _coverage(ranked)
            data = json.dumps(ranked_payload(ranked, currency=currency), ensure_ascii=False)
            msgs = [
                {"role": "system", "content": ANSWER_SYSTEM},
                {"role": "user", "content": f"Request: {query}\nUser's language: {language or 'same as the request'}"
                                            f"\n{f'The user asked for offers in {where}.' if where else _NO_PLACE}\n"
                                            f"{len(ranked)} product(s) with {offers} offers from {stores} trusted "
                                            f"store(s) matched the request well enough to show"
                                            f" (say the real numbers; never pretend there are more).\n"
                                            f"Ranked data (JSON):\n"
                                            f"{data}"},
            ]
            return await _pump(message_id, llm.stream(msgs), clean=lambda t: scrub_stores(t, providers))
        except Exception as e:  # noqa: BLE001
            log.warning("LLM answer failed, using template: %s", e)
    text = template_answer(query, ranked, where=where, currency=currency, tried=tried, stores_named=stores_named)
    private = [query, where]
    for r in ranked:
        title = r.product.get("title")
        private += [title, short_title(title), r.reason, (r.best_offer or {}).get("delivery_eta")]
    text = await understand.localize(text, language, [x for x in private if x])
    return await _pump(message_id, _fake_stream(text))


# ------------------------------------------------------------------ chat replies
def example_budget(eur: float, currency: str | None) -> str:
    """A round example budget (about `eur` euros) written in the user's currency: "€800", "9,000.00 MAD"."""
    v = fx.convert(eur, "EUR", currency) or eur
    step = 10 ** max(0, len(str(int(v))) - 2)  # two significant digits
    return money(max(step, round(v / step) * step), currency)


def quick_replies(currency: str = "EUR") -> list[str]:
    return ["Find wireless headphones", f"Best laptop under {example_budget(800, currency)}",
            "Compare running shoes", "What can you do?"]


# Several variants per reply type and language: the assistant never sends the exact same text twice in a row
# (see pick_variant). The first English variant of each topic is the "canonical" one.
_N = ASSISTANT_NAME
CHAT_TEMPLATES: dict[str, dict[str, list[str]]] = {
    "greeting": {
        "en": [f"Hi! I'm your {_N}. What product are you looking for today?",
               "Hey there! Tell me what you'd like to buy and I'll find the best options for you.",
               "Hello again! What can I help you find?"],
        "fr": ["Bonjour ! Je suis votre assistant shopping. Quel produit recherchez-vous aujourd'hui ?",
               "Salut ! Dites-moi ce que vous voulez acheter et je vous trouve les meilleures options."],
        "ar": ["أهلاً! أنا مساعدك للتسوق. ما المنتج الذي تبحث عنه اليوم؟",
               "مرحباً! أخبرني ماذا تريد أن تشتري وسأجد لك أفضل الخيارات."],
        "de": ["Hallo! Ich bin dein Einkaufsassistent. Welches Produkt suchst du heute?",
               "Hi! Sag mir, was du kaufen möchtest, und ich finde die besten Angebote."],
        "es": ["¡Hola! Soy tu asistente de compras. ¿Qué producto buscas hoy?",
               "¡Hola de nuevo! Dime qué quieres comprar y te encuentro las mejores opciones."],
    },
    "thanks": {
        "en": ["You're welcome! Is there anything else you'd like me to find or compare?",
               "Happy to help! Want me to look at something else?",
               "Anytime! Tell me if another product is on your list."],
        "fr": ["Avec plaisir ! Voulez-vous que je cherche ou compare autre chose ?",
               "De rien ! Dites-moi s'il y a un autre produit sur votre liste."],
        "ar": ["على الرحب والسعة! هل تريد أن أبحث لك عن شيء آخر؟", "بكل سرور! أخبرني إذا كان هناك منتج آخر تريده."],
        "de": ["Gern geschehen! Soll ich noch etwas anderes suchen oder vergleichen?",
               "Immer gern! Was steht noch auf deiner Liste?"],
        "es": ["¡De nada! ¿Quieres que busque o compare algo más?", "¡Con gusto! Dime si buscas otro producto."],
    },
    "how_are_you": {
        "en": ["I'm doing great, thanks for asking! I'm ready to help you shop smarter. "
               "What are you looking for today?",
               "All good here, thanks! Got something on your shopping list?",
               "Great, thanks! What can I find for you?"],
        "fr": ["Très bien, merci ! Je suis prêt à vous aider. Que cherchez-vous ?",
               "Ça va bien, merci ! Vous avez un produit en tête ?"],
        "ar": ["أنا بخير، شكراً لسؤالك! ماذا تبحث عن اليوم؟", "بخير والحمد لله! هل هناك منتج تريد شراءه؟"],
        "de": ["Mir geht's gut, danke! Was suchst du heute?",
               "Alles bestens, danke! Hast du etwas auf der Einkaufsliste?"],
        "es": ["¡Muy bien, gracias! ¿Qué estás buscando hoy?",
               "¡Todo bien, gracias! ¿Tienes algo en mente para comprar?"],
    },
    "about": {
        "en": [f"I'm your {_N}. Tell me what you want to buy and I'll run a deep research across trusted stores: I "
               "compare prices, photos, specs and reviews, rank the best options for you, track prices and can even "
               "run scheduled price checks.",
               "I'm an AI shopping assistant: give me a product (and a budget if you have one) and I'll compare offers "
               "from trusted stores, explain the trade-offs and tell you which one I'd pick."],
        "fr": ["Je suis votre assistant shopping IA : dites-moi ce que vous voulez acheter et je compare les prix, "
               "photos, caractéristiques et avis dans des boutiques fiables, puis je vous recommande le meilleur "
               "choix."],
        "ar": ["أنا مساعد تسوق بالذكاء الاصطناعي: أخبرني بالمنتج الذي تريده وسأقارن الأسعار والصور "
               "والمواصفات والتقييمات "
               "في متاجر موثوقة وأقترح عليك أفضل خيار."],
        "de": ["Ich bin dein KI-Einkaufsassistent: Nenn mir ein Produkt und ich vergleiche Preise, Fotos, Daten und "
               "Bewertungen in vertrauenswürdigen Shops und empfehle dir die beste Wahl."],
        "es": ["Soy tu asistente de compras con IA: dime un producto y comparo precios, fotos, especificaciones y "
               "opiniones en tiendas de confianza, y te recomiendo la mejor opción."],
    },
    "help": {
        "en": ["Just tell me what you need, for example “wireless headphones under {budget}” or “a good laptop for "
               "students”. I'll offer to research it across trusted stores and show you the best picks. You can also "
               "ask me to check a price every morning.",
               "Type a product name, like “argan oil” or “running shoes under {budget}”, and I'll take it from there."],
        "fr": ["Écrivez simplement le produit, par exemple « huile d'argan » ou « écouteurs sans fil à moins de "
               "{budget} », et je m'occupe du reste."],
        "ar": ["اكتب فقط اسم المنتج، مثلاً «سماعات لاسلكية» أو «زيت الأركان»، وسأتكفل بالباقي."],
        "de": ["Schreib einfach das Produkt, z. B. „kabellose Kopfhörer unter {budget}“, und ich mache den Rest."],
        "es": ["Escribe el producto, por ejemplo «auriculares inalámbricos por menos de {budget}», y yo me encargo."],
    },
    "bye": {
        "en": ["Bye! Come back anytime you need help finding something.", "See you soon, happy shopping!"],
        "fr": ["À bientôt ! Revenez quand vous voulez.", "Bonne journée et bon shopping !"],
        "ar": ["إلى اللقاء! عد متى احتجت مساعدة.", "مع السلامة، تسوق سعيد!"],
        "de": ["Tschüss! Melde dich, wenn du wieder etwas suchst.", "Bis bald und viel Spaß beim Einkaufen!"],
        "es": ["¡Adiós! Vuelve cuando quieras.", "¡Hasta pronto y felices compras!"],
    },
    "ack": {
        "en": ["Great! What would you like to look at next?", "Alright. Tell me the next product you have in mind.",
               "Okay! I'm here whenever you want to compare something."],
        "fr": ["Parfait ! Que voulez-vous regarder ensuite ?",
               "D'accord. Dites-moi le prochain produit qui vous intéresse."],
        "ar": ["تمام! ماذا تريد أن نبحث عنه الآن؟", "حسناً، أخبرني بالمنتج التالي الذي يهمك."],
        "de": ["Super! Was möchtest du als Nächstes ansehen?", "Okay. Nenn mir das nächste Produkt."],
        "es": ["¡Perfecto! ¿Qué quieres ver ahora?", "Vale. Dime el siguiente producto que te interesa."],
    },
    "meta": {
        "en": ["Sorry about that, you're right: I gave you the same answer instead of understanding you. Just type "
               "the product name (for example “argan oil” or “olive oil 1L”) and I'll offer to research it right away.",
               "My apologies, that wasn't helpful. I work best with a product name and, if you have one, a budget, "
               "e.g. “argan oil under {budget}”. What are you looking for?",
               "Fair point, and sorry. Let's try again: which product should I find for you?"],
        "fr": ["Désolé, vous avez raison : je me suis répété au lieu de vous comprendre. Écrivez simplement le nom du "
               "produit (par exemple « huile d'argan ») et je vous propose une recherche tout de suite.",
               "Toutes mes excuses. Donnez-moi juste un produit et un budget si vous en avez un, et je m'en occupe."],
        "ar": ["آسف على ذلك، معك حق: كررت نفس الرد بدل أن أفهمك. اكتب فقط اسم المنتج (مثلاً «زيت الأركان») وسأقترح "
               "عليك البحث فوراً.",
               "أعتذر، لم يكن ذلك مفيداً. أعطني اسم المنتج وميزانيتك إن وجدت، وسأتكفل بالباقي."],
        "de": ["Entschuldige, du hast recht: Ich habe mich wiederholt. Schreib einfach den Produktnamen und ich "
               "schlage dir sofort eine Recherche vor.",
               "Sorry, das war nicht hilfreich. Nenn mir ein Produkt und ggf. ein Budget."],
        "es": ["Perdona, tienes razón: me repetí en vez de entenderte. Escribe el nombre del producto y te propongo "
               "una búsqueda enseguida.",
               "Lo siento, no fue útil. Dime un producto y, si quieres, un presupuesto."],
    },
    "confused": {
        "en": ["Sorry if I wasn't clear! I help you find and compare products. What would you like to buy?",
               "Let me make it simpler: type a product, like “argan oil”, and I'll find the best offers."],
        "fr": ["Désolé si je n'étais pas clair ! Je vous aide à trouver et comparer des produits. Que voulez-vous "
               "acheter ?"],
        "ar": ["آسف إن لم أكن واضحاً! أساعدك في إيجاد المنتجات ومقارنتها. ماذا تريد أن تشتري؟"],
        "de": ["Sorry, wenn das unklar war! Ich helfe dir, Produkte zu finden und zu vergleichen. "
               "Was möchtest du kaufen?"],
        "es": ["¡Perdona si no fui claro! Te ayudo a encontrar y comparar productos. ¿Qué quieres comprar?"],
    },
    "bot": {
        "en": [f"Yes, I'm an AI, your {_N}, and sorry if I sounded robotic! I compare real offers from trusted "
               "stores so you don't have to. What can I find for you?",
               "I'm an AI shopping assistant, not a human, but I'll do my best to be useful. What are you shopping "
               "for?"],
        "fr": ["Oui, je suis une IA, votre assistant shopping, désolé si j'ai paru robotique ! Que puis-je trouver "
               "pour vous ?"],
        "ar": ["نعم، أنا مساعد تسوق بالذكاء الاصطناعي، وآسف إن بدوت آلياً! ماذا يمكنني أن أجد لك؟"],
        "de": ["Ja, ich bin eine KI, dein Einkaufsassistent. Sorry, falls ich roboterhaft klang! Was soll ich finden?"],
        "es": ["Sí, soy una IA, tu asistente de compras. ¡Perdona si sonaba robótico! ¿Qué te busco?"],
    },
    "fallback": {
        "en": ["I'm here to help you shop. What product are you looking for? Tell me what it is and your budget, "
               "and I'll compare the best options for you.",
               "I didn't quite catch that. Could you tell me the product you have in mind? A name like “argan oil” "
               "or “gaming mouse” is enough.",
               "Hmm, I'm not sure I understood. Is there a product you'd like me to look up? Just type its name.",
               "I may have missed something. Tell me what you'd like to buy (and your budget, if you have one)."],
        "fr": ["Je suis là pour vous aider à acheter malin. Quel produit cherchez-vous ? Donnez-moi son nom et votre "
               "budget.",
               "Je n'ai pas bien compris. Quel produit avez-vous en tête ? Un nom comme « huile d'argan » suffit.",
               "Pardon, je ne suis pas sûr d'avoir compris. Dites-moi simplement ce que vous voulez acheter."],
        "ar": ["أنا هنا لمساعدتك في التسوق. ما المنتج الذي تبحث عنه؟ اكتب اسمه (ويفضل بالفرنسية أو الإنجليزية) "
               "وميزانيتك إن وجدت.",
               "لم أفهم جيداً. ما هو المنتج الذي تفكر فيه؟ يكفي اسم مثل «زيت الأركان».",
               "عذراً، لست متأكداً أنني فهمت. أخبرني فقط بما تريد شراءه."],
        "de": ["Ich helfe dir beim Einkaufen. Welches Produkt suchst du? Nenn mir den Namen und dein Budget.",
               "Das habe ich nicht ganz verstanden. Welches Produkt meinst du?"],
        "es": ["Estoy aquí para ayudarte a comprar. ¿Qué producto buscas? Dime el nombre y tu presupuesto.",
               "No te entendí bien. ¿Qué producto tienes en mente?"],
    },
}


def recent_assistant_texts(history: list[dict] | None, n: int = 6) -> list[str]:
    return [h.get("content") or "" for h in (history or []) if h.get("role") == "assistant"][-n:]


def pick_variant(options: list[str], history: list[dict] | None = None) -> str:
    """The first variant not used in the recent assistant messages; if all were used, the least recent one.
    Deterministic, so the same conversation state always gives the same reply."""
    opts = [o for o in options if o]
    if not opts:
        return ""
    recent = recent_assistant_texts(history)
    for o in opts:
        if o not in recent:
            return o
    last_use = {o: max(i for i, r in enumerate(recent) if r == o) for o in opts}
    return min(opts, key=lambda o: last_use[o])


def chat_template(topic: str | None, currency: str = "EUR", *, language: str = "en",
                  history: list[dict] | None = None) -> str:
    by_lang = CHAT_TEMPLATES.get(topic or "fallback") or CHAT_TEMPLATES["fallback"]
    options = by_lang.get(language) or by_lang["en"]
    return pick_variant(options, history).replace("{budget}", example_budget(200, currency))


def chat_metadata(currency: str = "EUR") -> dict:
    return {"type": "chat", "quick_replies": quick_replies(currency)}


def context_fallback(what: str, has_results: bool, history: list[dict] | None = None) -> str:
    """Fallback reply when the conversation is about a product but the message wasn't understood."""
    if has_results:
        options = [
            f"I can compare the **{what}** I found, tell you which one I'd pick, look for cheaper options or track a "
            "price. Or tell me about something else you're shopping for.",
            f"Not sure I got that. Want my top pick among the **{what}**, a side-by-side of the top 2, or cheaper "
            "options? You can also name a new product.",
            f"Sorry, I didn't catch that. Ask me anything about the **{what}** I found (price, specs, delivery) or "
            "type another product.",
        ]
    else:
        options = [
            f"Want me to research **{what}**, or change the budget or brand first? You can also ask me about "
            "something else.",
            f"Shall I go ahead with **{what}**? Tell me a budget or brand if you have one, or name another product.",
        ]
    return pick_variant(options, history)


async def reply_chat(message_id: str, message: str, history: list[dict], *, topic: str | None = None,
                     currency: str = "EUR", context_block: str = "", fallback: str | None = None,
                     quick: list[str] | None = None, language: str = "en", use_llm: bool = True) -> str:
    """Normal assistant reply (no research). LLM when configured (and `use_llm`), varied templates otherwise.
    `context_block` (previous research + results) is given to the LLM; `fallback` replaces the generic
    fallback template when the conversation already has a product."""
    s = get_settings()
    meta = {"metadata": {"type": "chat", "quick_replies": quick} if quick else chat_metadata(currency)}
    if s.llm_is_hermes and (context_block or any(h.get("role") == "assistant" for h in history)):
        use_llm = False  # Hermes has tools: it never gets shop page text (titles in the results / earlier answers)
    if s.llm_enabled and use_llm:
        try:
            system = CHAT_SYSTEM
            if context_block:
                system += ("\nThe conversation already has this research (answer questions about it from this data "
                           "only, use **bold** for product names and prices):\n" + context_block)
            msgs = [{"role": "system", "content": system}] + [
                {"role": h["role"], "content": h["content"]}
                for h in history[-10:]
                if h["role"] in ("user", "assistant") and h.get("content")
            ]
            if not msgs[1:] or msgs[-1]["role"] != "user":
                msgs.append({"role": "user", "content": message})
            return await _pump(message_id, llm.stream(msgs), clean=scrub_stores, final=meta)
        except Exception as e:  # noqa: BLE001
            log.warning("LLM chat failed, using template: %s", e)
    if fallback and not topic:
        text = fallback
    else:
        text = chat_template(topic, currency, language=language, history=history)
    await set_message(message_id, content=text, status="complete", **meta)
    return text


# ------------------------------------------------------------------ research offer
_OFFER_TEXTS: dict[str, list[str]] = {
    "en": ["Looks like you're shopping for **{what}**{budget}. Want me to run a deep research across trusted stores "
           "and compare prices, photos, specs and reviews?",
           "**{what}**{budget}, good choice! Shall I run a deep research across trusted stores and bring back the "
           "best options with prices, photos and reviews?",
           "I can run a deep research on **{what}**{budget} for you: prices, specs, photos and reviews from trusted "
           "stores, ranked. Should I start?"],
    "fr": ["Vous cherchez **{what}**{budget} ? Voulez-vous que je lance une recherche approfondie dans des boutiques "
           "fiables pour comparer prix, photos, caractéristiques et avis ?",
           "**{what}**{budget}, bon choix ! Je lance une recherche approfondie pour vous trouver les meilleures "
           "offres ?"],
    "ar": ["يبدو أنك تبحث عن **{what}**{budget}. هل تريد أن أقوم ببحث معمّق في متاجر موثوقة وأقارن الأسعار والصور "
           "والمواصفات والتقييمات؟",
           "**{what}**{budget}، اختيار جيد! هل أبدأ بحثاً معمّقاً لأجد لك أفضل العروض؟"],
    "de": ["Du suchst **{what}**{budget}? Soll ich eine gründliche Recherche in vertrauenswürdigen Shops starten und "
           "Preise, Fotos, Daten und Bewertungen vergleichen?",
           "**{what}**{budget}, gute Wahl! Soll ich die besten Angebote für dich heraussuchen?"],
    "es": ["¿Buscas **{what}**{budget}? ¿Quieres que haga una búsqueda a fondo en tiendas de confianza y compare "
           "precios, fotos, especificaciones y opiniones?",
           "**{what}**{budget}, ¡buena elección! ¿Busco las mejores ofertas para ti?"],
}

def research_offer(intent: Intent, title: str, what: str | None = None, content: str | None = None,
                   history: list[dict] | None = None) -> tuple[str, dict]:
    """The message that proposes a research instead of starting one. Returns (content, metadata).
    `title` is the short card title ("Wireless headphones"), `what` the in-sentence form ("wireless headphones").
    `content` overrides the sentence (follow-up refinements: "Want me to look for cheaper ...?")."""
    what = what or title
    language = intent.language if intent.language in _OFFER_TEXTS else "en"
    if intent.location and not content:
        what += convo.in_place(intent.location, language)  # "phone case for Pixel 9 Pro in Morocco"
    limits = budget.phrase(intent.budget_min, intent.budget_max, lambda v: money(v, intent.currency), language)
    if intent.stores:  # the text must say where the search is limited to, whoever wrote `content`
        extras = [m for m in intent.must_have if m.lower() not in what.lower()]
        full = " ".join([*(b for b in intent.brands if b.lower() not in what.lower()), what]) \
            + (f" ({', '.join(extras)})" if extras else "")
        if intent.location and content:
            full += convo.in_place(intent.location, language)
        content = convo.store_text(convo.STORE_OFFER, language, intent.stores, full + limits, history)
    if not content:
        options = [t.format(what=what, budget=limits) for t in _OFFER_TEXTS[language]]
        content = pick_variant(options, history)
    offer = {
        "query": intent.query, "title": title, "budget_max": intent.budget_max, "budget_min": intent.budget_min,
        "currency": intent.currency,
        "category": intent.category, "must_have": intent.must_have, "brands": intent.brands,
        "exclude_brands": intent.exclude_brands, "intent": intent.model_dump(mode="json"),
        "constraints": convo.constraints_of(intent),  # additive: the app can show chips (budget, colour, place...)
    }
    if intent.stores:
        offer["stores"] = list(intent.stores)
    if intent.location:
        offer["location"] = intent.location.model_dump()
    if intent.followup and intent.followup.type == "refine":
        offer["refines"] = intent.followup.change  # follow-up of the previous research (cheaper, brands, ...)
    return content, {"type": "research_offer", "state": "pending", "offer": offer}


DECLINE_TEXT = "No problem! Tell me if you want to compare something else."
