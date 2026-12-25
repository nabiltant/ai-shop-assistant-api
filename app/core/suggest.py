"""The buttons under an answer: about the product of this conversation, the general examples only when there is none.

Every label is a message the user sends by tapping it, so each one must be understood by the rules
(tests/test_suggest.py taps them all). No word of a shop page or a photo is used: fixed labels only."""

from __future__ import annotations

import re

from app.core.schemas import Intent

ALL_STORES = {"en": "Search all stores", "fr": "Chercher dans toutes les boutiques", "ary": "9elleb f ga3 les stores",
              "ar": "ابحث في كل المتاجر", "de": "In allen Shops suchen", "es": "Buscar en todas las tiendas"}
AMAZON = {"en": "Try on Amazon", "fr": "Chercher sur Amazon", "ary": "9elleb f Amazon", "ar": "ابحث في أمازون",
          "de": "Bei Amazon suchen", "es": "Buscar en Amazon"}
CHEAPER = {"en": "Cheaper options", "fr": "Moins cher", "ary": "Rkhes", "ar": "أرخص", "de": "Günstiger",
           "es": "Más barato"}
QUESTIONS = ["Which is best?", "Compare top 2"]  # about the results; read in English only
# a word of the product -> what else such a buyer looks for
RELATED = (
    (r"lures?|baits?|fishing", ("Show me soft baits", "Show me fishing rods")),
    (r"headphones?|earbuds?|headsets?", ("Show me wireless earbuds",)),
    (r"laptops?|notebooks?", ("Show me laptop backpacks",)),
    (r"phones?|smartphones?|iphone|galaxy|pixel", ("Show me phone cases",)),
    (r"cameras?", ("Show me camera bags",)),
    (r"coffee|espresso", ("Show me coffee grinders",)),
    (r"bikes?|bicycles?", ("Show me bike helmets",)),
    (r"tents?|camping", ("Show me sleeping bags",)),
    (r"keyboards?", ("Show me gaming mouse",)),
)
_GENERAL = re.compile(r"\W*(?:find wireless headphones|best laptop under .*|compare running shoes|what can you do)\W*",
                      re.IGNORECASE)


def _lang(language: str | None, intent: Intent | None = None) -> str:
    """A short message ("ebay?") looks English: then the language of the request counts."""
    if language in ALL_STORES and language != "en":
        return language
    return intent.language if intent and intent.language in ALL_STORES else "en"


def related(query: str) -> list[str]:
    words = set(re.findall(r"\w+", query.lower()))
    for rx, labels in RELATED:
        if any(re.fullmatch(rx, w) for w in words):
            return [x for x in labels if not set(x.lower().split()[2:]) <= words]
    return []


def general(currency: str | None) -> list[str]:
    from app.core import writer

    return writer.quick_replies(currency or "EUR")


def store_failed(language: str | None, stores: list[str] | None = None, query: str = "") -> list[str]:
    """Nothing came from the shop the user named."""
    lang = language if language in ALL_STORES else "en"
    out = [ALL_STORES[lang]]
    if stores and "amazon" not in " ".join(stores).lower():
        out.append(AMAZON[lang])
    return out + (related(query)[:1] if lang == "en" else [])


def for_product(intent: Intent | None, currency: str | None, language: str | None = None, *,
                has_results: bool = False) -> list[str]:
    if intent is None or not intent.query.strip():
        return general(currency)
    lang = _lang(language, intent)
    out = list(QUESTIONS) if has_results and lang == "en" else []
    out.append(CHEAPER[lang])
    if has_results and lang == "en":
        out.append("Track price")
    if intent.stores:
        out.append(ALL_STORES[lang])
    if "amazon" not in " ".join(intent.stores).lower():
        out.append(AMAZON[lang])
    return (out + (related(intent.query) if lang == "en" else []))[:5]


def keep(labels: list[str], intent: Intent | None) -> list[str]:
    """The chat model's own buttons, without the general examples when there is a product to talk about."""
    if intent is None or not intent.query.strip():
        return labels
    return [x for x in labels if not _GENERAL.fullmatch(x)]
