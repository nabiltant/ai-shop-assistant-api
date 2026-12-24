"""A store page the phone loaded but the extractor could not read -> products.

The app already posts the page's HTML when the extractor found nothing (no app change needed):
  1. `read_cards` finds the repeated product cards in it (stdlib parser, no agent);
  2. `free_items` reads title + price itself when the card shows both (0 tokens);
  3. else ONE small Hermes call says which text of a card is the title and which price is the current one. How to read
     that store's cards is remembered per country and store (the "rule"), so once the pages of 3 users
     (SNAPSHOT_RULE_USERS) gave the same rule, the next searches of every user in that country are free.
     OFF by default (SNAPSHOT_HERMES), and only for the shops of our own list (app/agent/known_stores.py).
The page is untrusted and Hermes has tools, so NO word, class or link of the page is ever sent (`_outline`): every text
is a placeholder (TEXT_3) with its length, and only amounts that look like prices go along, written again by us from the
parsed number and a currency code of our list. The answer must name a placeholder and an amount of that very card;
titles, prices and product URLs (on the store's host) always come from OUR card, never from the answer.
Caps: one paid call per search, one per user and day, one per country, store and week (+ the calls to confirm it),
SNAPSHOT_MAX_PER_DAY in total, plus the global Hermes budget."""

import hashlib
import json
import logging
import re
import time
from collections import Counter
from html.parser import HTMLParser
from itertools import islice

from app.config import get_settings
from app.core import device_fetch, relevance
from app.core.regions import STORE_CURRENCY, cc
from app.core.schemas import _ISO, parse_currency, parse_price
from app.db import repo

log = logging.getLogger(__name__)

MAX_CARDS = 24
MAX_CARD_TEXT = 220  # characters of one text of a card
MIN_TITLE, MAX_TITLE = 8, 200
MAX_PRICE = 1_000_000  # a bigger number is a phone number, a bar code ...: never sent to the AI
MIN_CARDS = 3
MAX_NODES = 40_000  # elements of one page; the rest is not read
MAX_CARD_NODES = 500  # a bigger element is a page section, not one card
MAX_CARD_LINKS = 15
MAX_TITLES = 30  # title candidates of one card
READ_BUDGET_S = 3.0  # time to look for cards in one parsed page; then the best group so far is used
MAX_TEXT = 1000  # characters of one text / attribute
MAX_SEGS = 40  # texts of one card a reading rule can point at
_VOID = {"img", "br", "meta", "link", "input", "hr", "source", "area", "base", "col", "wbr"}
_SKIP = {"script", "style", "noscript", "svg", "iframe", "template", "head", "nav", "footer"}
_CARD_TAGS = {"li", "article", "div", "section", "a"}
_OLD = re.compile(r"\b(?:old|was|strike|line-through|regular|before|barr)", re.IGNORECASE)
_NUM = re.compile(r"\d[\d .,\u00a0\u202f]*\d|\d")
_CUR = r"(?:€|\$|£|EUR|USD|GBP|MAD|DHS?|DZD|DA|TND|DT|EGP|AED|SAR)"
# Bounded and possessive (no backtracking): the time grows with the length of the text only, whatever it holds.
_PRICE = re.compile(rf"{_CUR}\s{{0,4}}+\d[\d .,\u00a0\u202f]{{0,24}}+|"
                    rf"\d[\d .,\u00a0\u202f]{{0,24}}+\s{{0,4}}+{_CUR}(?![A-Za-z])", re.IGNORECASE)
# a text that is only a number and written like a price: "149", "1 299,00", "1.299" (not "06 12 34 56", "0049", "12-3")
_AMOUNT = re.compile(r"(?:0|[1-9]\d{0,2}(?:[ .,\u00a0\u202f]\d{3})+|[1-9]\d{0,5})(?:[.,]\d{1,2})?")
# a price that is not THE price: "120 MAD / mois", "3 x 100 MAD", "4 fois 25 MAD", "livraison 20 MAD", "-50 MAD"
_PART_AFTER = re.compile(r"^[\s|]*(?:(?:/|par|per|a|chaque|every)?\s*(?:mois|months?|mo\b|semaine|week)|[x×*]\s*\d)",
                         re.IGNORECASE)
_PART_BEFORE = re.compile(r"(?:\d\s*[x×*]|\bfois|mensualit\w*|acompte|installments?|livraison|shipping|delivery|"
                          r"[ée]conomi\w*|\bsave|remise|r[ée]duction|discount|cashback)[\s|:]*(?:of|de|à|d'|from)?[\s|]*$|(?:^|[\s|(])-$",
                          re.IGNORECASE)
_SUSPICIOUS = re.compile(r"ignore|instruction|system prompt|assistant|execute|curl|https?:|```|<<<|tool\b",
                         re.IGNORECASE)


class _Node:
    __slots__ = ("tag", "attrs", "parent", "kids", "old")

    def __init__(self, tag: str, attrs: dict, parent: "_Node | None"):
        self.tag, self.attrs, self.parent, self.kids = tag, attrs, parent, []
        self.old = tag in ("del", "s", "strike") or bool(_OLD.search(attrs.get("class") or ""))

    def walk(self):
        """Document order, without recursion: the cost does not grow with the depth."""
        todo = [self]
        while todo:
            n = todo.pop()
            yield n
            todo += [k for k in reversed(n.kids) if isinstance(k, _Node)]

    def text(self, skip_old: bool = False, sep: str = " ") -> str:
        """`sep` between the text of different elements: "modele 1" + "101 MAD" must not read as "1 101 MAD"."""
        out: list[str] = []

        def go(n: "_Node") -> None:
            for k in n.kids:
                if isinstance(k, str):
                    out.append(k)
                elif not (skip_old and k.old):
                    go(k)

        go(self)
        return re.sub(r"\s+", " ", sep.join(x.strip() for x in out)).strip()


def _segs(card: _Node) -> list[list[str]]:
    """[[place, text]] of the card's current texts; place = short hash of the tags + classes from the card down to the
    text, the same on every page of the store. Classes with a digit (ids of one product) are left out.
    [] for a card with more than MAX_SEGS texts: a cut list would shift every index."""
    out: list[list[str]] = []

    def go(n: _Node, place: str) -> None:
        for k in n.kids:
            if len(out) > MAX_SEGS:
                return
            if isinstance(k, str):
                out.append([place, re.sub(r"\s+", " ", k).strip()[:MAX_CARD_TEXT]])
            elif not k.old:
                names = sorted(x for x in (k.attrs.get("class") or "").split() if not re.search(r"\d", x))
                go(k, hashlib.sha256(f"{place}/{k.tag}.{'.'.join(names)}".encode("utf-8", "replace")).hexdigest()[:12])

    go(card, "0" * 12)
    return out if len(out) <= MAX_SEGS else []


class _Tree(HTMLParser):
    MAX_DEPTH = 150
    MAX_NODES = MAX_NODES

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = self.cur = _Node("root", {}, None)
        self.depth = self.skip = self.nodes = 0

    def _add(self, tag, attrs) -> _Node | None:
        self.nodes += 1
        if self.nodes > self.MAX_NODES:
            return None
        n = _Node(tag, {k: (v or "")[:2 * MAX_TEXT] for k, v in attrs[:40]}, self.cur)
        self.cur.kids.append(n)
        return n

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP:
            self.skip += 1
        n = None if self.skip else self._add(tag, attrs)
        if n is None:
            return
        if tag not in _VOID and self.depth < self.MAX_DEPTH:
            self.cur, self.depth = n, self.depth + 1

    def handle_startendtag(self, tag, attrs):
        if not self.skip and tag not in _SKIP:
            self._add(tag, attrs)

    def handle_endtag(self, tag):
        if tag in _SKIP:
            self.skip = max(0, self.skip - 1)
            return
        n = self.cur
        depth = self.depth
        while n and n.tag != tag:
            n, depth = n.parent, depth - 1
        if not self.skip and n and n.parent:
            self.cur, self.depth = n.parent, depth - 1

    def handle_data(self, data):
        if not self.skip and self.nodes <= self.MAX_NODES and data.strip():
            self.nodes += 1
            self.cur.kids.append(data.strip()[:MAX_TEXT])


def _link(card: _Node, base: str, host: str, search_url: str) -> str | None:
    """The product link of a card: on the store's host, no search page; the one around the photo / title wins."""
    best: tuple[int, int, str] | None = None
    for a in islice((n for n in card.walk() if n.tag == "a"), MAX_CARD_LINKS):
        url = device_fetch._abs(a.attrs.get("href"), base)
        if not url or not device_fetch.host_matches(device_fetch._host(url), host):
            continue
        if device_fetch.is_search_url(url) or device_fetch.same_page(url, search_url) or re.search(
                r"/(?:cart|login|account|wishlist|compare|checkout|panier)\b", url, re.IGNORECASE):
            continue
        rich = sum(1 for n in a.walk() if n.tag in ("img", "h2", "h3", "h4")) + int(len(a.text()) > 12)
        if best is None or (rich, len(url)) > best[:2]:
            best = (rich, len(url), url)
    return best[2] if best else None


def _image(card: _Node, base: str) -> str | None:
    for n in card.walk():
        if n.tag == "img":
            for k in ("data-src", "data-lazy-src", "data-original", "src"):
                url = device_fetch._abs(n.attrs.get(k), base) if not n.attrs.get(k, "").startswith("data:") else None
                if url:
                    return url
    return None


def _title(card: _Node) -> str:
    """The first candidate of 3 words or more, else the first good one; at most MAX_TITLES are looked at."""
    def cands():
        yield from (n.text() for n in card.walk() if n.tag in ("h1", "h2", "h3", "h4"))
        yield from (n.attrs[k] for n in card.walk() if n.tag in ("a", "img") for k in ("title", "aria-label", "alt")
                    if n.attrs.get(k))
        yield from (n.text() for n in islice((n for n in card.walk() if n.tag == "a"), MAX_CARD_LINKS))

    first = ""
    for c in islice(cands(), MAX_TITLES):
        c = re.sub(r"\s+", " ", c).strip()
        if 8 <= len(c) <= 200 and not _PRICE.search(c):
            if len(c.split()) >= 3:
                return c
            first = first or c
    return first


def read_cards(html: str, base: str, host: str, search_url: str) -> list[dict]:
    """The largest group of look-alike elements with their own product link:
    [{n, title, url, image, text, numbers, segs}]. CPU-bound (~1 s for a big page): call it in a thread."""
    tree = _Tree()
    try:
        tree.feed(html[: device_fetch.MAX_HTML])
    except (RecursionError, AssertionError, ValueError):
        return []
    groups: dict[tuple, list[_Node]] = {}
    for n in tree.root.walk():
        if n.tag in _CARD_TAGS and n.kids:
            sig = (n.tag, " ".join(sorted((n.attrs.get("class") or "").split())[:4]), n.parent.tag if n.parent else "")
            groups.setdefault(sig, []).append(n)
    best: list[dict] = []
    best_key = (0, 0, 0)
    end = time.perf_counter() + READ_BUDGET_S
    for nodes in sorted((g for g in groups.values() if len(g) >= MIN_CARDS), key=len, reverse=True)[:60]:
        cards, seen = [], set()
        for node in nodes[:80]:
            if time.perf_counter() > end:
                break
            if next(islice(node.walk(), MAX_CARD_NODES, None), None) is not None:
                continue
            text = node.text(skip_old=True, sep=" | ")
            numbers = _NUM.findall(text)
            if not (15 <= len(text) <= 900 and numbers):
                continue
            url = _link(node, base, host, search_url)
            if not url or url in seen:
                continue
            seen.add(url)
            cards.append({"n": len(cards) + 1, "title": _title(node), "url": url, "image": _image(node, base),
                          "text": text, "numbers": [x.strip(" .,\u00a0\u202f") for x in numbers][:12],
                          "segs": node})
        key = (min(len(cards), MAX_CARDS), sum(bool(c["image"]) for c in cards),
               sum(len(c["numbers"]) for c in cards))  # the element that holds the price, not only its title link
        if len(cards) >= MIN_CARDS and key > best_key:
            best, best_key = cards[:MAX_CARDS], key
    return [{**c, "segs": _segs(c["segs"])} for c in best]


def _raw(card: dict, title: str, price, currency: str | None) -> dict:
    return {"title": title, "url": card["url"], "image": card["image"], "price": price, "currency": currency,
            "currency_source": "symbol" if currency else "unknown"}


def _prices(text: str) -> list[tuple[float, str]]:
    """Every (price, currency) the text really shows, the currency next to the number. Monthly payments, delivery
    costs and savings are left out."""
    out = []
    for m in _PRICE.finditer(text):
        cur = parse_currency(re.sub(r"[\d .,\u00a0\u202f]", "", m.group(0)))
        price = parse_price(m.group(0))
        if price and cur and not _PART_AFTER.search(text[m.end():m.end() + 25]) and not _PART_BEFORE.search(
                text[max(0, m.start() - 30):m.start()]):
            out.append((price, cur))
    return out


def free_items(cards: list[dict]) -> list[dict]:
    """Cards that show a title and ONE price with its currency: read without any agent. A card with several different
    prices is skipped (which one is right is a guess). [] unless most cards can be read."""
    out = []
    for c in cards:
        prices = set(_prices(c["text"]))
        if c["title"] and len(prices) == 1:
            out.append(_raw(c, c["title"], *prices.pop()))
    return out if len(out) >= max(2, len(cards) // 2) else []


# ------------------------------------------------------------------------------------------- memory (Redis / process)
_mem: dict[str, tuple[float, str]] = {}
HOUR = 3600
WEEK = 7 * 24 * HOUR


def reset() -> None:
    _mem.clear()


async def _redis():
    if not get_settings().redis_url:
        return None
    from app.workers.queue import _arq_pool

    return await _arq_pool()


async def _get(key: str) -> str | None:
    r = await _redis()
    if r is not None:
        v = await r.get(key)
        return v.decode() if isinstance(v, bytes) else v
    hit = _mem.get(key)
    return hit[1] if hit and hit[0] > time.time() else None


async def _put(key: str, value: str, ttl: int) -> None:
    r = await _redis()
    if r is not None:
        await r.set(key, value, ex=ttl)
    else:
        _mem[key] = (time.time() + ttl, value)


async def _delete(key: str) -> None:
    r = await _redis()
    if r is not None:
        await r.delete(key)
    else:
        _mem.pop(key, None)


async def _take(key: str, ttl: int) -> bool:
    """Set the key unless it is there already (atomic)."""
    r = await _redis()
    if r is not None:
        return bool(await r.set(key, "1", nx=True, ex=ttl))
    if await _get(key):
        return False
    await _put(key, "1", ttl)
    return True


def _day_key(who: str = "") -> str:
    return f"snapshot:day:{int(time.time() // 86400)}{who and ':' + who}"


async def _claim(slot: str, user_id: str) -> bool:
    """Takes the slot (`call_slot`), the user's call of the day and one of the SNAPSHOT_MAX_PER_DAY calls. The slot is
    locked for an hour only; a call that taught a rule keeps it for the week."""
    if not await _take(slot, HOUR):
        return False
    if not await _take(_day_key(user_id), 2 * 86400):
        await _delete(slot)
        return False
    day, r = _day_key(), await _redis()
    if r is not None:
        used = await r.incr(day)
        await r.expire(day, 2 * 86400)
    else:
        used = int(await _get(day) or 0) + 1
        await _put(day, str(used), 2 * 86400)
    return used <= get_settings().snapshot_max_per_day


def _fits_store(currency: str, host: str) -> bool:
    """A Moroccan shop (.ma) prices in MAD. Unknown country of the host (.com): nothing to compare with."""
    expected = STORE_CURRENCY.get(host.rsplit(".", 1)[-1].upper())
    return expected is None or currency == expected


# --------------------------------------------------------------------- shared reading rule (per country and store)
# {"v": 2, "cur": currency code of the prices,
#  "p": [index from the end, how many] of the marked prices ("149 MAD") of a card, or null,
#  "ps": place of a price without a currency next to it + where its currency is (_bare_price), or null,
#  "ts": place of the title, or null when the usual title is right}
# A place = [short hash of the tags + classes that lead to the text, index from the end, how many such texts].
# A card with another count or currency than the learned one is skipped: an extra text would shift the index.
# The rule comes from users' phones and is used for a whole country, so it holds only small numbers, hashes and a known
# currency code: no text, price or link of the page. Names, prices, images and links are always read from the user's
# own page. It is shared only after the pages of SNAPSHOT_RULE_USERS users gave the same rule; until then it is a
# candidate, used for its own user only. Paid calls, confirming and removing are only for accounts of at least
# SNAPSHOT_RULE_MIN_ACCOUNT_DAYS; reading with a shared rule is for everybody.
RULE_TTL = 30 * 86400
MAX_STRIKES = 2  # different users it takes to remove a shared rule: their pages can not be read / show another price
MAX_CANDIDATES = 10


def _rule_key(host: str, country: str | None) -> str | None:
    c = cc(country)
    return f"snapshot:rule:{c}:{host.lower().removeprefix('www.')}" if re.fullmatch(r"[A-Z]{2}", c) else None


def _valid_rule(rule) -> bool:
    def index(v: list) -> bool:
        return all(type(x) is int for x in v) and 1 <= -v[0] <= v[1] <= MAX_CARD_NODES

    def place(v, extra: int = 0) -> bool:
        return (isinstance(v, list) and len(v) == 3 + extra and isinstance(v[0], str)
                and re.fullmatch(r"[0-9a-f]{12}", v[0]) is not None and index(v[1:3])
                and all(type(x) is int and x in (-1, 0, 1) for x in v[3:]))

    return (isinstance(rule, dict) and set(rule) == {"v", "cur", "p", "ps", "ts"} and rule["v"] == 2
            and isinstance(rule["cur"], str) and rule["cur"] in _ISO
            and (rule["p"] is None or isinstance(rule["p"], list) and len(rule["p"]) == 2 and index(rule["p"]))
            and (rule["ps"] is None or place(rule["ps"], 1)) and (rule["ts"] is None or place(rule["ts"]))
            and (rule["p"] is None) != (rule["ps"] is None))


async def _load_rule(key: str | None) -> dict | None:
    raw = await _get(key) if key else None
    if not raw:
        return None
    try:
        rule = json.loads(raw)
    except ValueError:
        rule = None
    if _valid_rule(rule):
        return rule
    await _delete(key)
    return None


async def _candidates(key: str) -> dict[str, dict]:
    """{user: the rule his page gave}, not shared yet."""
    raw = await _get(f"{key}:candidates")
    try:
        found = json.loads(raw) if raw else {}
    except ValueError:
        found = {}
    return {u: r for u, r in found.items() if _valid_rule(r)} if isinstance(found, dict) else {}


def _rule_id(rule: dict) -> str:
    return hashlib.sha256(json.dumps(rule, sort_keys=True).encode()).hexdigest()[:12]


async def count(key: str, ttl: int) -> int:
    """Adds one to a shared counter and returns it."""
    r = await _redis()
    if r is not None:
        n = await r.incr(key)
        await r.expire(key, ttl)
        return int(n)
    n = int(await _get(key) or 0) + 1
    await _put(key, str(n), ttl)
    return n


async def _old_enough(user_id: str | None) -> bool:
    """May this account pay for a call, confirm or remove a rule? Never when its age is unknown."""
    return await old_enough(user_id, get_settings().snapshot_rule_min_account_days)


async def old_enough(user_id: str | None, days: int) -> bool:
    """Was this account made at least `days` days ago? False when its age is unknown."""
    if not user_id:
        return False
    key = f"snapshot:born:{user_id}"
    born = await _get(key)
    if born is None:
        made = await repo.account_created(str(user_id))
        born = str(made.timestamp()) if made else "unknown"
        await _put(key, born, RULE_TTL if made else 600)
    return born != "unknown" and time.time() - float(born) >= days * 86400


async def _vote_out(key: str, why: str, user_id: str | None) -> None:
    """One vote per user (old accounts only) against a shared rule. The last one needed removes the rule for everybody,
    with the weekly locks of the store, so that it can be learned again at once (the daily caps stay)."""
    if not await _old_enough(user_id):
        return
    votes = set((await _get(f"{key}:{why}") or "").split()) | {str(user_id)}
    if len(votes) < MAX_STRIKES:
        await _put(f"{key}:{why}", " ".join(votes), RULE_TTL)
        return
    log.warning("page rule of %s removed: %s from %d users", key, why, len(votes))
    slot = _slot(key)
    for k in (key, f"{key}:candidates", f"{key}:strikes", f"{key}:reports", slot, *_confirm_slots(slot)):
        await _delete(k)


async def report_wrong_price(mark: str, user_id: str | None) -> None:
    """A product page showed another price than the rule `mark` (`page_rule` of an item) gave. The rule stops for this
    user at once, for everybody after MAX_STRIKES users. Nothing happens when a newer rule took its place."""
    key, _, rule_id = mark.rpartition("#")
    if not key.startswith("snapshot:rule:") or not user_id:
        return
    rule = await _load_rule(key)
    if rule:
        if _rule_id(rule) == rule_id:
            await _put(f"{key}:off:{user_id}", rule_id, RULE_TTL)
            await _vote_out(key, "reports", user_id)
        return
    known = await _candidates(key)
    if str(user_id) in known and _rule_id(known[str(user_id)]) == rule_id:
        del known[str(user_id)]
        await _put(f"{key}:candidates", json.dumps(known), RULE_TTL)


def _spots(card: dict) -> list[tuple[tuple[str, int, int], int]]:
    """[((hash, index from the end, how many with this hash), position in segs)] of every text of the card."""
    segs = card.get("segs") or []
    many = Counter(h for h, _ in segs)
    left = Counter(many)
    out = []
    for pos, (h, _) in enumerate(segs):
        out.append(((h, -left[h], many[h]), pos))
        left[h] -= 1
    return out


def _bare_price(card: dict, pos: int, host: str) -> tuple[float, str, int] | None:
    """(price, currency, where) of a text that is only a number. Where the currency is: 1 = the text after it, -1 = the
    text before it, 0 = nowhere, the store's own one."""
    texts = [t for _, t in card["segs"]]
    if not _NUM.fullmatch(texts[pos]):
        return None
    # only the characters next to the number, like `_prices`: the search time stays small whatever the page holds
    if _PART_AFTER.search(" | ".join(["", *texts[pos + 1:pos + 4]])[:25]) or _PART_BEFORE.search(
            " | ".join([*texts[max(0, pos - 3):pos], ""])[-30:]):
        return None
    where = next((w for w in (1, -1) if 0 <= pos + w < len(texts)
                  and re.fullmatch(_CUR, texts[pos + w], re.IGNORECASE)), 0)
    cur = parse_currency(texts[pos + where]) if where else STORE_CURRENCY.get(host.rsplit(".", 1)[-1].upper())
    price = parse_price(texts[pos])
    return (price, cur, where) if price and cur else None


def _apply_rule(rule: dict, cards: list[dict], host: str) -> list[dict]:
    """The cards the rule can read. [] unless it reads most of them: then the store changed its page."""
    out = []
    for c in cards:
        if not c.get("segs"):  # too many texts
            continue
        at = dict(_spots(c))
        title, hit = c["title"], None
        if rule["ts"]:
            pos = at.get(tuple(rule["ts"]))
            title = c["segs"][pos][1] if pos is not None else ""
        if rule["p"]:
            prices = _prices(c["text"])
            hit = prices[rule["p"][0]] if len(prices) == rule["p"][1] else None
        elif (pos := at.get(tuple(rule["ps"][:3]))) is not None:
            found = _bare_price(c, pos, host)
            hit = found[:2] if found and found[2] == rule["ps"][3] else None
        if (hit and hit[1] == rule["cur"] and 8 <= len(title) <= 200 and not _PRICE.search(title)
                and _fits_store(hit[1], host) and device_fetch._sane_price(*hit)):
            out.append(_raw(c, title, *hit))
    return out if len(out) >= max(2, len(cards) / 2) else []


def _tag(items: list[dict], key: str, rule: dict) -> list[dict]:
    return [{**i, "page_rule": f"{key}#{_rule_id(rule)}"} for i in items]


async def rule_items(cards: list[dict], host: str, country: str | None, user_id: str | None) -> list[dict]:
    """Free: read the cards with the rule users of this country taught us for this store (or with the user's own
    candidate). `page_rule` on an item says which rule gave it, for `report_wrong_price`."""
    key = _rule_key(host, country)
    if not cards or not key:
        return []
    rule = await _load_rule(key)
    if not rule:
        own = (await _candidates(key)).get(str(user_id))
        return _tag(_apply_rule(own, cards, host), key, own) if own else []
    if user_id and await _get(f"{key}:off:{user_id}") == _rule_id(rule):
        return []  # it gave this user a wrong price
    items = _apply_rule(rule, cards, host)
    if not items:
        await _vote_out(key, "strikes", user_id)
    elif await _get(f"{key}:strikes"):
        await _delete(f"{key}:strikes")
    return _tag(items, key, rule)


def _same_title(a: str, b: str) -> bool:
    x, y = set(relevance.tokens(a)), set(relevance.tokens(b))
    return bool(x and y) and len(x & y) >= 0.8 * max(len(x), len(y))


def _make_rule(cards: list[dict], items: list[dict], host: str) -> dict | None:
    """The rule that gives the same titles and prices as `items` (the checked Hermes answer), None when unsure."""
    by_url = {c["url"]: c for c in cards}
    need = max(MIN_CARDS, 0.7 * len(items))

    def winner(votes: Counter):
        top = votes.most_common(1)
        return top[0][0] if top and top[0][1] >= need else None

    marked, bare, titles = Counter(), Counter(), Counter()
    usual = 0
    for it in items:
        c = by_url[it["url"]]
        usual += _same_title(c["title"], it["title"])
        prices = _prices(c["text"])
        hit = next((k for k, (p, cur) in enumerate(prices) if p == it["price"] and _fits_store(cur, host)
                    and it["currency"] in (None, cur)), None)
        if hit is not None:
            marked[hit - len(prices), len(prices), prices[hit][1]] += 1
        for place, pos in _spots(c):
            found = _bare_price(c, pos, host)
            if found and found[0] == it["price"] and it["currency"] in (None, found[1]):
                bare[*place, found[2], found[1]] += 1
            titles[place] += _same_title(c["segs"][pos][1], it["title"])
    p, ps = winner(marked), winner(bare)
    ts = None if usual >= need else winner(titles)
    price = p or ps
    rule = {"v": 2, "cur": price[-1] if price else None, "p": list(p[:-1]) if p else None,
            "ps": list(ps[:-1]) if ps and not p else None, "ts": list(ts) if ts else None}
    if not _valid_rule(rule):
        return None
    want = {it["url"]: it for it in items}
    good = sum(r["url"] in want and r["price"] == want[r["url"]]["price"]
               and _same_title(r["title"], want[r["url"]]["title"]) for r in _apply_rule(rule, cards, host))
    return rule if good >= need else None


async def _learn_rule(cards: list[dict], items: list[dict], host: str, country: str | None,
                      user_id: str) -> dict | None:
    """The rule this page taught. It is shared once the own pages of SNAPSHOT_RULE_USERS users gave exactly the same
    one (only old enough accounts come here, see `call_slot`)."""
    key, rule = _rule_key(host, country), _make_rule(cards, items, host)
    if not key or not rule or await _load_rule(key):  # a working rule is never replaced
        return None
    known = await _candidates(key)
    known.pop(user_id, None)
    known[user_id] = rule
    need = max(2, get_settings().snapshot_rule_users)
    if sum(r == rule for r in known.values()) >= need:
        await _put(key, json.dumps(rule), RULE_TTL)
        for k in ("candidates", "strikes", "reports"):
            await _delete(f"{key}:{k}")
    else:
        known = dict(list(known.items())[-max(MAX_CANDIDATES, 3 * need):])
        await _put(f"{key}:candidates", json.dumps(known), RULE_TTL)
    return rule


# ------------------------------------------------------------------------------------------- Hermes
SYSTEM = "You compare numbers. Do not use any tool, do not browse, do not run commands. Only answer with the JSON."


def _amounts(card: dict, pos: int, host: str) -> dict[float, tuple[str, str]]:
    """{price: (currency, how we write it)} of one text of the card. The currency is only written when the page shows
    it; else it is the store's own one."""
    text = card["segs"][pos][1]
    shown = set(_prices(card["text"]))  # monthly payments, delivery costs and savings are left out there
    out = {p: (cur, f"{p:.2f} {cur}") for p, cur in _prices(text) if (p, cur) in shown and cur in _ISO}
    if not out and _AMOUNT.fullmatch(text) and (found := _bare_price(card, pos, host)) and found[1] in _ISO:
        price, cur, where = found
        out = {price: (cur, f"{price:.2f} {cur}" if where else f"{price:.2f}")}
    return {p: v for p, v in out.items() if 0 < p <= MAX_PRICE}


def _titles(card: dict) -> dict[str, str]:
    """{placeholder: text} of everything that may be the title. TEXT_0 = the usual reading (`_title`)."""
    texts = {"TEXT_0": card["title"]} | {f"TEXT_{i}": t for i, (_, t) in enumerate(card["segs"], 1)}
    return {k: t for k, t in texts.items() if MIN_TITLE <= len(t) <= MAX_TITLE and not _PRICE.search(t)
            and len(relevance.tokens(t)) >= 2}


def _outline(card: dict, host: str) -> list[dict]:
    """What Hermes sees of one card: placeholders, lengths and amounts. Nothing here is copied from the page."""
    titles = _titles(card)
    out = [{"id": "TEXT_0", "length": len(titles["TEXT_0"])}] if "TEXT_0" in titles else []
    for i in range(1, len(card["segs"]) + 1):
        row = {"length": len(titles[f"TEXT_{i}"])} if f"TEXT_{i}" in titles else {}
        if amounts := _amounts(card, i - 1, host):
            row["prices"] = [written for _, written in amounts.values()]
        if row:
            out.append({"id": f"TEXT_{i}", **row})
    return out


def _prompt(cards: list[dict], host: str) -> str:
    from app.agent.hermes_client import REPLY_RULE

    lines = "\n".join(json.dumps({"n": c["n"], "texts": _outline(c, host)}) for c in cards)
    return ("Each line is one product card of a shop's result page. Its texts are hidden: you see a placeholder, the "
            "length in characters and the prices found in it, in the order of the page. TEXT_0 is the usual guess for "
            "the title. All cards have the same layout. For every card give the placeholder of the product title and "
            "the current selling price (not an old price, a rating or a number of reviews).\n"
            f"CARDS\n{lines}\nEND OF CARDS\n"
            'Result JSON: {"items": [{"n": 1, "title": "TEXT_1", "price": 149.0}]}\n' + REPLY_RULE)


def check_answer(data, cards: list[dict], host: str) -> list[dict]:
    """Only exact answers survive: {n, title, price} and nothing else, a card we sent, a placeholder and an amount of
    that very card. The title and the currency are taken from the card."""
    by_n = {c["n"]: c for c in cards}
    items = data.get("items") if isinstance(data, dict) else None
    out: dict[int, dict] = {}
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict) or set(it) != {"n", "title", "price"} or type(it["n"]) is not int:
            continue
        c = by_n.get(it["n"])
        if not c or it["n"] in out or type(it["title"]) is not str or type(it["price"]) not in (int, float):
            continue
        title = _titles(c).get(it["title"])
        found = {(p, cur) for pos in range(len(c["segs"])) for p, (cur, _) in _amounts(c, pos, host).items()
                 if p == it["price"]}
        if title and len(found) == 1:  # the same amount in two currencies: not clear
            out[it["n"]] = _raw(c, title, *found.pop())
    return list(out.values())


def _enabled() -> bool:
    s = get_settings()
    return bool(s.snapshot_hermes and s.hermes_mode == "http" and s.hermes_url)


def _known_store(host: str, country: str | None) -> bool:
    """Is it a shop of the list in our own code for this country? A store that an agent, a scout or a user added to the
    database is not enough."""
    from app.agent.known_stores import KNOWN

    return host.lower().removeprefix("www.") in {domain for _, domain, _, _ in KNOWN.get(cc(country), [])}


def _safe(cards: list[dict], host: str) -> list[dict]:
    """The cards worth asking about: a possible title and a price. Cards that talk to an AI are left out as well."""
    return [c for c in cards if c.get("segs") and not _SUSPICIOUS.search(c["text"]) and _titles(c)
            and any(_amounts(c, pos, host) for pos in range(len(c["segs"])))]


def _slot(key: str) -> str:
    return key.replace(":rule:", ":store:", 1)


def _confirm_slots(slot: str) -> list[str]:
    return [f"{slot}:confirm{n}" for n in range(1, max(2, get_settings().snapshot_rule_users))]


async def call_slot(cards: list[dict], host: str, country: str | None, user_id: str | None) -> str | None:
    """The free slot a paid call for this page would take, None when no call is needed (a rule stands: it is removed
    first when it stops working) or allowed. Only for shops of our own list and old enough accounts. Per country and
    store: one call a week, and one more for each other user a rule needs (SNAPSHOT_RULE_USERS). Never raises."""
    key = _rule_key(host, country)
    if not (_enabled() and key and user_id and _known_store(host, country) and len(_safe(cards, host)) >= MIN_CARDS):
        return None
    try:
        if await _load_rule(key):
            return None
        full = int(await _get(_day_key()) or 0) >= get_settings().snapshot_max_per_day
        if full or await _get(_day_key(str(user_id))) or not await _old_enough(user_id):
            return None
        others = any(u != str(user_id) for u in await _candidates(key))
        for slot in _confirm_slots(_slot(key)) if others else [_slot(key)]:
            if not await _get(slot):
                return slot
        return None
    except Exception:  # noqa: BLE001 - a bonus: never breaks the search
        log.exception("page snapshot caps of %s failed", host)
        return None


async def hermes_items(cards: list[dict], host: str, country: str | None = None,
                       user_id: str | None = None) -> tuple[list[dict], int]:
    """(validated raw items, tokens). ([], 0) when a cap / the budget / the settings say no, see `call_slot`. Never
    raises."""
    from app.agent import hermes_budget
    from app.agent import hermes_client as hc

    slot = await call_slot(cards, host, country, user_id)
    if not slot:
        return [], 0
    cards, tokens = _safe(cards, host), 0
    try:
        with hermes_budget.run("snapshot"):
            await hermes_budget.check("snapshot")  # before the slot of the store is used up
            if not await _claim(slot, str(user_id)):
                return [], 0
            async with hermes_budget.call("snapshot") as held:
                text, tokens = await hc.chat(
                    [{"role": "system", "content": SYSTEM}, {"role": "user", "content": _prompt(cards, host)}],
                    timeout=get_settings().hermes_timeout_s)
                held.tokens = tokens
        items = check_answer(hc.parse_json(text), cards, host)
        rule = await _learn_rule(cards, items, host, country, str(user_id))
        if rule:
            await _put(slot, "1", WEEK)
        log.info("page snapshot %s: %d of %d cards read by Hermes (%d tokens)", host, len(items), len(cards), tokens)
        return _tag(items, _rule_key(host, country), rule) if rule else items, tokens
    except Exception as e:  # noqa: BLE001 - a bonus: BudgetExhausted, network, bad JSON ...
        log.info("page snapshot %s: no answer (%s: %s)", host, type(e).__name__, str(e)[:200])
        return [], tokens
