"""A pasted shop link: the product name is read from the address. The link is never used as search words and the page is
not opened here."""

import re
from urllib.parse import unquote, urlsplit

_LINK = re.compile(r"https?://\S+", re.IGNORECASE)
_COUNT = re.compile(r"\d+(pcs?|pieces?|pack|set)?", re.IGNORECASE)
MAX_WORDS = 6

UNREADABLE = ("I can't read a product name from this link. Please type the name of the product, "
              "for example “wireless headphones”.")


def _name(link: str) -> str:
    try:
        path = urlsplit(link).path
    except ValueError:
        return ""
    best: list[str] = []
    for part in unquote(path).split("/"):
        part = re.sub(r"\.html?$", "", part, flags=re.IGNORECASE)
        part = re.sub(r"-[gip]-\d+.*$", "", part)  # Temu / shop item numbers
        words = [w.lower() for w in re.split(r"[-_+ ]+", part)
                 if w.isalnum() and len(w) <= 20 and not _COUNT.fullmatch(w)]
        words = list(dict.fromkeys(words))
        if len(words) >= 3 and len(words) > len(best):
            best = words
    return " ".join(best[:MAX_WORDS])


def read(message: str) -> tuple[str, str] | None:
    """None: no link. Else (product name from the first link that has one or "", the user's words around the links)."""
    links = _LINK.findall(message)
    if not links:
        return None
    name = next((n for link in links if (n := _name(link))), "")
    return name, " ".join(_LINK.sub(" ", message).split())
