"""A store named in the request ("hybrid book from amazon", "iphone case on jumia", "chercher sur avito seulement").

The user decides WHERE to look: the store becomes the only source of the search and the store words leave the product
query (so "from amazon" is never matched against titles). A bare brand is not a store request: "amazon echo dot" or
"jumia bag" without a preposition stay product queries - the store name must follow a preposition ("from / on / in /
at / via / sur / chez / depuis / في / على / من") or be followed by "only".
Pure and defensive: no store matches -> the query is returned unchanged."""

from __future__ import annotations

import re

_PREP = r"(?:from|on|in|at|via|using|through|sur|chez|depuis|dans|de|en|في|على|من|فى|ب)"
_AFTER = r"(?:\s+(?:only|please|plz|store|site|website|app|seulement|uniquement|svp|stp|فقط|لو سمحت))*"
_NOISE = {"maroc", "morocco", "us", "usa", "uk", "de", "fr", "es", "it", "ca", "in", "india", "canada", "com", "shop",
          "store", "online", "france", "germany", "spain"}
ARABIC = {"amazon": ("امازون", "أمازون", "امازون"), "jumia": ("جوميا",), "ebay": ("ايباي", "إيباي"),
          "aliexpress": ("علي اكسبريس", "على اكسبريس", "اليكسبريس", "عليإكسبريس"), "avito": ("افيتو", "أفيتو"),
          "decathlon": ("ديكاتلون",), "marjane": ("مرجان",), "zara": ("زارا",), "temu": ("تيمو",),
          "shein": ("شي ان", "شين"), "etsy": ("إيتسي", "ايتسي"), "alibaba": ("علي بابا", "على بابا")}


def _words(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", s.lower().replace("’", "'"))).strip()


def aliases(provider: dict) -> set[str]:
    """Names a user may call this store by: its display name without country words, and its id root."""
    out: set[str] = set()
    name = [w for w in _words(str(provider.get("name") or "")).split() if w not in _NOISE]
    if name:
        out.add(" ".join(name))
    full = _words(str(provider.get("name") or ""))  # "amazon de": the exact store of a family
    if full and full not in out and not any(w in _NOISE for w in full.split()[:1]):
        out.add(full)
    root = str(provider.get("id") or "").split("_")[0].lower()
    if len(root) >= 3 and root not in _NOISE:
        out.add(root)
    return {a for a in out if len(a) >= 3}


def _rank(p: dict, country: str | None) -> tuple:
    pc = (p.get("country") or "").upper()
    pid = str(p.get("id") or "")
    return (0 if country and pc == country.upper() else 1 if not pc else 2, 0 if pid.endswith("_com") else 1, pid)


def detect(query: str, providers: list[dict], country: str | None = None) -> tuple[str, list[str]]:
    """(query without the store words, provider ids named). The best store of each named family for `country`
    (Jumia -> jumia_ma for Morocco, Amazon -> amazon_com when the user's country has no Amazon of its own)."""
    if not query or not providers:
        return query, []
    families: dict[str, list[dict]] = {}
    for p in providers:
        if not p.get("is_enabled", True):
            continue
        for a in aliases(p):
            families.setdefault(a, []).append(p)
    for root, names in ARABIC.items():  # Arabic spellings -> the same family as the latin root
        if root in families:
            for n in names:
                families.setdefault(n, families[root])
    text = _words(query) if query.isascii() else re.sub(r"\s+", " ", query.strip())
    found: list[dict] = []
    for _pass in (1, 2):  # pass 2: "... from amazon and ebay" - the second store follows a conjunction
        if _pass == 2 and not found:
            break
        pre = rf"(?:{_PREP}\s+" + (r"|(?:and|et|or|ou|و)\s+" if _pass == 2 else "") + ")"
        for alias in sorted(families, key=len, reverse=True):
            rx = re.compile(rf"(?:^|\s){pre}?(?<!\w){re.escape(alias)}(?!\w){_AFTER}(?=\s*$|\s+(?:and|et|و|or)\b)",
                            re.IGNORECASE)
            for m in rx.finditer(text):
                seg = m.group(0).strip()
                only = re.search(r"\b(only|seulement|uniquement)\b|فقط", seg)
                if not re.match(r"(?:" + _PREP + r"|and|et|or|ou|و)\s", seg) and not only:
                    continue  # a bare brand in a product phrase ("amazon echo dot")
                best = sorted(families[alias], key=lambda p: _rank(p, country))[0]
                if best not in found:
                    found.append(best)
                text = (text[:m.start()] + " " + text[m.end():]).strip()
                break
    if not found:
        return query, []
    clean = re.sub(rf"\s+(?:{_PREP})\s*$", "", re.sub(r"\s+", " ", text)).strip(" ,.;:!?-")
    return (clean or query), [p["id"] for p in found]
