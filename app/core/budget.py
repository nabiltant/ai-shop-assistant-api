"""The price limits a user writes: "under 500$" is a maximum, "over 500$" a minimum, "from 500 to 900" both.

`parse` reads them, `strip` removes them from the product words, `phrase` says them the right way round."""

from __future__ import annotations

import re
from collections.abc import Callable

from app.core.schemas import parse_price

CUR_WORDS = r"€|\$|£|₹|eur(?:os?)?|usd|dollars?|bucks|gbp|pounds?|inr|rs\.?|rupees?|cad|ca\$|c\$|mad|dhs?|dirhams?"
_NOT_MONEY = (r"(?!\s*(?:hours?|hrs?|h\b|mins?|minutes?|days?|weeks?|months?|years?|yrs?|ans\b|kg|g\b|cm|mm|m\b|inch|"
              r"inches|\"|”|lbs?|watts?|w\b|people|persons|players|kids|%|am\b|pm\b|gb|tb|mb|hz|khz|mah|mp\b|l\b|"
              r"lit(?:er|re)s?|cores?|fps|stars?|reviews?|ratings?|pieces?|pcs|x\b))")


def _num(i: int) -> str:
    return (rf"(?P<c{i}>ca\$|c\$|[€$£₹])?\s*(?P<n{i}>\d[\d.,]*(?<![.,])(?:\s\d{{3}}(?!\d))*)\s*(?P<k{i}>k\b)?(?![\d])"
            rf"{_NOT_MONEY}(?:\s*(?P<d{i}>{CUR_WORDS})(?![a-z]))?")


_NEGATED = re.compile(r"\b(?:no|not)\s+(?:more\s+than|over|above|higher\s+than)\b|\b(?:pas|non)\s+plus\s+(?:de|que)\b|"
                      r"\bno\s+m[aá]s\s+de\b|\bnicht\s+(?:mehr\s+als|über)\b|(?:ليس|لا)\s+(?:[اأ]كثر)\s+من",
                      re.IGNORECASE)
_NEGATED_MIN = re.compile(r"\b(?:no|not)\s+(?:less\s+than|under|below|cheaper\s+than)\b|\bpas\s+moins\s+de\b|"
                          r"\bno\s+menos\s+de\b|\bnicht\s+(?:weniger\s+als|unter)\b|لا\s+[اأ]قل\s+من", re.IGNORECASE)
_RANGE = re.compile(
    r"(?:(?<!\w)(?P<lead>from|between|de|entre|zwischen|von|desde|bin|mn|من|بين|ما\s+بين)\s+)?" + _num(1)
    + r"\s*(?:-|–|(?<!\w)(?:to|and|à|a|et|y|bis|und|hasta|w|l|7tta|إلى|الى|و|حتى)(?!\w)|\bup\s+to\b)\s*و?" + _num(2),
    re.IGNORECASE)
_SURE_MIN = (r"over|above|more\s+than|higher\s+than|at\s+least|upwards?\s+of|north\s+of|min(?:imum)?(?:\s+of)?|"
             r"starting\s+(?:at|from)|plus\s+de|au\s+moins|au[- ]dessus\s+de|sup[ée]rieure?s?\s+[àa]|à\s+partir\s+de|"
             r"m[aá]s\s+de|al\s+menos|como\s+m[ií]nimo|m[ií]nimo|a\s+partir\s+de|por\s+encima\s+de|über|mehr\s+als|"
             r"mindestens|a?kt[ae]r\s+m[ne]n?|fo9|[أا]كثر\s+من|فوق|على\s+الأقل|لا\s+يقل\s+عن|ابتداء\s+من|ابتداءً\s+من|>=?")
_MIN = re.compile(rf"(?<!\w)(?:(?P<sure>{_SURE_MIN})|(?P<loose>from|dès|desde|ab|من))\s*" + _num(1), re.IGNORECASE)
_MIN_AFTER = re.compile(_num(1) + r"\s*(?:\+(?!\s*\d)|(?:and|or)\s+(?:up|more|above|over)\b|(?:minimum|min)\b|"
                        r"(?:et|ou)\s+plus\b|(?:o|y)\s+m[aá]s\b|(?:und|oder)\s+mehr\b|(?:أو|او|و)\s*[أا]كثر|فما\s+فوق)",
                        re.IGNORECASE)
_MAX_MORE = re.compile(r"(?<!\w)(?:jusqu['’]?\s*[àa]|inf[ée]rieure?s?\s+[àa]|menos\s+de|hasta|weniger\s+als|höchstens|"
                       r"a?9[ae]ll?\s+m[ne]n?|(?:ب)?[أا]قل\s+من|تحت|حتى|لا\s+يزيد\s+عن)\s*" + _num(1), re.IGNORECASE)
_MIN_PHRASE = {"en": " over {lo}", "fr": " à plus de {lo}", "ary": " kter mn {lo}", "ar": " بأكثر من {lo}",
               "de": " über {lo}", "es": " por más de {lo}"}
_MAX_PHRASE = {"en": " under {hi}", "fr": " à moins de {hi}", "ary": " 9ell mn {hi}", "ar": " بأقل من {hi}",
               "de": " unter {hi}", "es": " por menos de {hi}"}
_RANGE_PHRASE = {"en": " between {lo} and {hi}", "fr": " entre {lo} et {hi}", "ary": " bin {lo} w {hi}",
                 "ar": " بين {lo} و{hi}", "de": " zwischen {lo} und {hi}", "es": " entre {lo} y {hi}"}


def _value(m: re.Match, i: int, k: bool = False) -> float | None:
    v = parse_price(re.sub(r"\s", "", m[f"n{i}"]))
    return v * 1000 if v is not None and (m[f"k{i}"] or k) else v


def _currency(m: re.Match, i: int) -> str | None:
    return m[f"c{i}"] or m[f"d{i}"]


def read(text: str) -> tuple[float | None, float | None, str | None, str]:
    """(minimum, maximum, currency as written, the text without them). The plain "under 500" and "500$" are left in the
    text: app/core/intent.py reads those."""
    text = _NEGATED_MIN.sub(" over ", _NEGATED.sub(" under ", text))
    for m in _RANGE.finditer(text):
        cur = _currency(m, 2) or _currency(m, 1)
        lo, hi = _value(m, 1, bool(m["k2"]) and not cur and not m["k1"]), _value(m, 2)
        lead = m["lead"] and (cur or (hi or 0) >= 20)
        if (cur or lead) and lo is not None and hi and lo < hi:
            return lo, hi, cur, text[:m.start()] + " " + text[m.end():]
    low = high = cur = None
    for rx in (_MIN_AFTER, _MIN):
        for m in rx.finditer(text):
            c, v = _currency(m, 1), _value(m, 1)
            # without a currency only a clear word and a real amount: not "from 2 sellers", "min 5"
            if v and (c or (rx is _MIN and m["sure"] and v >= 20)):
                low, cur, text = v, c, text[:m.start()] + " " + text[m.end():]
                break
        if low is not None:
            break
    m = _MAX_MORE.search(text)
    if m and (v := _value(m, 1)) and (_currency(m, 1) or v >= 20):
        high, cur, text = v, _currency(m, 1) or cur, text[:m.start()] + " " + text[m.end():]
    return low, high, cur, text


def merge(old: tuple[float | None, float | None], new: tuple[float | None, float | None]) -> tuple:
    """The limits after a follow-up: "under 900" after "over 500" is both, "over 1000" after "under 900" replaces it."""
    lo, hi = new
    if lo is None and hi is not None and old[0] is not None and old[0] < hi:
        lo = old[0]
    elif hi is None and lo is not None and old[1] is not None and lo < old[1]:
        hi = old[1]
    return lo, hi


def phrase(low: float | None, high: float | None, money: Callable[[float], str], language: str | None = "en") -> str:
    """" over $500", " under $900", " between $500 and $900" or ""."""
    texts = _RANGE_PHRASE if low and high else _MIN_PHRASE if low else _MAX_PHRASE if high else None
    if texts is None:
        return ""
    return texts.get(language or "en", texts["en"]).format(lo=money(low) if low else "", hi=money(high) if high else "")
