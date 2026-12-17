"""Rough language detection for the rule-based replies (the LLM path detects the language itself).

Arabic script -> "ar"; otherwise a few very common words decide between French, German, Spanish and English.
Moroccan Darija written in Latin letters ("salam", "bghit", "chno") is answered in French (the closest the
templates have; the LLM path answers in Darija).
"""

import re

_ARABIC = re.compile(r"[؀-ۿݐ-ݿࢠ-ࣿ]")
_WORD = re.compile(r"[a-zà-ÿœæß']+", re.IGNORECASE)

_MARKERS: dict[str, set[str]] = {
    "fr": {"bonjour", "bonsoir", "salut", "merci", "je", "j'ai", "j'aimerais", "veux", "voudrais", "cherche",
           "besoin", "pourquoi", "quoi", "c'est", "est-ce", "vous", "tu", "avec", "pour", "une", "des", "du",
           "pas", "moins", "cher", "acheter", "huile", "comment", "oui", "non", "bien", "aide", "s'il", "svp",
           "trouve", "trouver", "quel", "quelle", "meilleur", "bghit", "chno", "wach", "kifach", "3afak", "chokran",
           "labas"},
    "de": {"hallo", "danke", "ich", "suche", "brauche", "möchte", "bitte", "nicht", "warum", "und", "eine", "einen",
           "für", "kaufen", "wie", "geht", "guten", "tag", "morgen", "günstig", "billig", "wieso", "was", "kannst",
           "du", "mir", "bester", "beste", "unter"},
    "es": {"hola", "gracias", "quiero", "busco", "necesito", "por", "favor", "qué", "porque", "por qué", "para",
           "comprar", "barato", "mejor", "buenos", "días", "cómo", "estás", "una", "unos", "aceite"},
}
# words shared with English that should not count on their own
_WEAK = {"une", "des", "du", "pas", "pour", "non", "was", "und", "tag", "para", "por", "unter", "bien"}


def detect(text: str) -> str:
    """'ar' | 'fr' | 'de' | 'es' | 'en'."""
    if not text:
        return "en"
    if len(_ARABIC.findall(text)) >= 2:
        return "ar"
    words = [w.lower() for w in _WORD.findall(text)]
    if not words:
        return "en"
    best, best_score = "en", 0.0
    for lang, markers in _MARKERS.items():
        score = sum(0.5 if w in _WEAK else 1.0 for w in words if w in markers)
        if score > best_score:
            best, best_score = lang, score
    if best_score >= 1.0 or (best_score >= 0.5 and len(words) <= 2):
        return best
    if re.search(r"[éèêàçùœ]", text.lower()):
        return "fr"
    if re.search(r"[äöüß]", text.lower()):
        return "de"
    if re.search(r"[ñ¿¡]", text.lower()):
        return "es"
    return "en"


COUNTRY_NAMES = {
    "MA": "Morocco", "DZ": "Algeria", "TN": "Tunisia", "EG": "Egypt", "DE": "Germany", "AT": "Austria",
    "CH": "Switzerland", "FR": "France", "BE": "Belgium", "LU": "Luxembourg", "NL": "the Netherlands",
    "ES": "Spain", "PT": "Portugal", "IT": "Italy", "IE": "Ireland", "GB": "the UK", "US": "the US",
    "CA": "Canada", "MX": "Mexico", "BR": "Brazil", "IN": "India", "AE": "the UAE", "SA": "Saudi Arabia",
    "TR": "Turkey", "PL": "Poland", "SE": "Sweden", "JP": "Japan", "AU": "Australia", "SG": "Singapore",
}


def country_name(code: str | None) -> str | None:
    c = (code or "").strip().upper()
    c = "GB" if c == "UK" else c
    return COUNTRY_NAMES.get(c)
