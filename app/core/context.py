"""Conversation memory: what the assistant needs to understand follow-ups.

Loaded once per chat turn: the recent history, the conversation's latest research (intent + ranked results with
the best offer of each product) and the latest research offer that wasn't accepted (so "under 50 then" after an
offer updates that offer). Everything here is white-label: no store / provider names are loaded.
"""

import logging
import re
import statistics
from dataclasses import dataclass, field

from pydantic import ValidationError

from app.core import fx, ranking, store_names
from app.core.photo_search import FAILED as PHOTO_FAILED
from app.core.schemas import Intent, clean_images, clean_title
from app.db import repo
from app.db.postgrest import db, eq, in_

log = logging.getLogger(__name__)

MAX_RESULTS = 10  # a search never writes more than 10 result rows (app/core/ranking.MAX_RESULTS)
_SPEC_LIMIT = 8
_TITLE_CUT = re.compile(r"\s*(?:,|\s[-–—|/]\s|\s\(|\s\[|:\s)")


def short_title(title: str | None, cap: int = 60) -> str:
    """'Hydration Bladder 2L, BPA free, for hiking - Black' -> 'Hydration Bladder 2L' (cut at the first comma /
    spaced dash / bracket, capped at ~60 chars on a word boundary)."""
    t = " ".join((title or "").split())
    m = _TITLE_CUT.search(t, 8)
    if m:
        t = t[: m.start()]
    t = t.strip(" ,-–—|/:")
    if len(t) > cap:
        t = t[:cap].rsplit(" ", 1)[0].rstrip(" ,-–—|/:") + "…"
    return t or (title or "Product")[:cap]


@dataclass
class ResultItem:
    rank: int
    product_id: str
    title: str
    brand: str | None = None
    price: float | None = None
    currency: str | None = None
    original_price: float | None = None
    in_stock: bool | None = None
    delivery_eta: str | None = None
    rating: float | None = None
    review_count: int | None = None
    specs: dict[str, str] = field(default_factory=dict)
    badge: str | None = None
    reason: str = ""
    images: list[str] = field(default_factory=list)
    user_currency: str | None = None  # the user's currency: every text / compare value is shown in it

    @property
    def short(self) -> str:
        return short_title(self.title)

    @property
    def eur(self) -> float | None:
        """Price in EUR-equivalent (for comparing offers priced in different currencies)."""
        return fx.to_eur(self.price, self.currency)

    @property
    def currency_user(self) -> str | None:
        return (self.user_currency or self.currency or None)

    @property
    def price_user(self) -> float | None:
        """Price converted to the user's currency (unchanged when there is no user currency)."""
        return fx.convert(self.price, self.currency, self.user_currency) if self.user_currency else self.price

    @property
    def original_price_user(self) -> float | None:
        if self.original_price is None or not self.user_currency:
            return self.original_price
        return fx.convert(self.original_price, self.currency, self.user_currency)

    @property
    def price_text(self) -> str:
        return ranking.money(self.price_user, self.currency_user) if self.price is not None else "price n/a"

    def compact(self) -> dict:
        """One row of the results table given to the LLM."""
        return {"rank": self.rank, "title": self.title, "brand": self.brand, "price": self.price_user,
                "currency": self.currency_user, "original_price": self.original_price_user, "in_stock": self.in_stock,
                "delivery": self.delivery_eta, "rating": self.rating, "reviews": self.review_count,
                "badge": self.badge, "specs": dict(list(self.specs.items())[:_SPEC_LIMIT])}


@dataclass
class ConversationContext:
    history: list[dict] = field(default_factory=list)  # [{role, content}] oldest first, current message excluded
    search: dict | None = None  # {id, query, status, created_at}
    search_intent: Intent | None = None
    results: list[ResultItem] = field(default_factory=list)
    offer: dict | None = None  # latest research_offer NOT accepted and newer than the search: {message_id, state, ...}
    offer_intent: Intent | None = None
    last_compare: dict | None = None  # metadata.compare of the latest assistant answer (when it was a comparison)
    last_answer: str | None = None  # text of the latest completed assistant message
    # words that came from a photo or a shop page can be in this conversation (a photo was sent, or an old search with
    # such words is asked again)
    untrusted_words: bool = False
    price_checked: bool = False  # a scheduled price check wrote a shop title here (app/workers/price_check.py)
    store_limit: dict = field(default_factory=dict)  # {stores, store_ids} of the search when the user named stores
    loaded: bool = True  # False = loading failed half-way: what the history holds is not known

    @property
    def base_intent(self) -> Intent | None:
        """The product the conversation is currently about: a newer pending/declined offer, else the last search."""
        return self.offer_intent or self.search_intent

    @property
    def has_results(self) -> bool:
        return bool(self.results)

    @property
    def has_shop_text(self) -> bool:
        """Text of shop pages (titles, brands, specs ...) may be in this conversation: a search was run in it, so its
        results, comparisons and every later answer can hold some. The same goes for a price check and for words read
        from a photo. Never sent to Hermes (Settings.llm_is_hermes)."""
        return bool(not self.loaded or self.untrusted_words or self.price_checked or self.search or self.results
                    or self.last_compare
                    or any(h.get("type") == "search_answer" or h.get("search_id") for h in self.history))

    def prices(self) -> list[float]:
        """Result prices in the user's currency (budgets are in it too)."""
        return [r.price_user for r in self.results if r.price_user is not None]

    def median_price(self) -> float | None:
        p = self.prices()
        return statistics.median(p) if p else None

    def by_rank(self, n: int) -> ResultItem | None:
        return next((r for r in self.results if r.rank == n), None) or (
            self.results[n - 1] if 0 < n <= len(self.results) else None)

    def llm_block(self) -> str:
        """Compact text block for LLM prompts (intent + results table). Empty when there is nothing."""
        import json

        base = self.base_intent
        if not base:
            return ""
        lines = ["Previous research intent (JSON): " + json.dumps(base.model_dump(mode="json"), ensure_ascii=False)]
        if self.offer and self.offer_intent:
            lines.append(f"(This is a research OFFER the user has not accepted yet: state={self.offer.get('state')})")
        if self.results:
            lines.append("Ranked results of that research (JSON lines, rank 1 = best):")
            lines += [json.dumps(r.compact(), ensure_ascii=False) for r in self.results]
        if self.last_compare:
            c = self.last_compare
            lines.append("Your latest answer was this comparison (JSON): " + json.dumps(
                {"products": [{"title": p.get("title"), "price": p.get("price_user", p.get("price")),
                  "currency": p.get("currency_user", p.get("currency")),
                  **{k: p.get(k) for k in ("rating", "review_count", "in_stock", "delivery_eta")}}
                 for p in c.get("products", [])],
                 "rows": c.get("rows"), "verdict": c.get("verdict"), "winner_index": c.get("winner_index")},
                ensure_ascii=False))
        if self.results:
            lines.append("If the user criticises or questions your answer ('not logical', 'why do you recommend "
                         "...', 'that's wrong'), that is NOT a product query: use kind=answer with "
                         "followup.type=feedback, explain from this data how you chose, admit valid points "
                         "(e.g. a pick without ratings or reviews) and give the corrected pick.")
        return "\n".join(lines)


def _history_item(m: dict) -> dict:
    """{role, content} (+ `clarify` when the assistant message was a clarifying question: the dialogue manager
    resolves the user's next message against it, see app/core/dialogue.py)."""
    item = {"role": m["role"], "content": m["content"]}
    clarify = (m.get("metadata") or {}).get("clarify") if m["role"] == "assistant" else None
    if isinstance(clarify, dict):
        item["clarify"] = clarify
    meta = m.get("metadata") or {}
    if m["role"] == "assistant" and meta.get("type"):
        item["type"] = meta["type"]
        # what the conversation state needs (app/core/convo.py): which message, its state, what it asked for
        item["id"] = m.get("id")
        if meta.get("state"):
            item["state"] = meta["state"]
        if meta.get("guidance"):
            item["guidance"] = meta["guidance"]
        if isinstance(meta.get("location"), dict):
            item["location"] = meta["location"]
        if meta["type"] == "research_offer" and isinstance(meta.get("offer"), dict):
            item["offer"] = {k: meta["offer"].get(k) for k in ("query", "refines", "constraints")}
        if m.get("search_id"):
            item["search_id"] = m["search_id"]
    return item


def _intent(data: dict | None, query: str | None = None) -> Intent | None:
    if not data and not query:
        return None
    try:
        payload = {**(data or {}), "kind": "research"}
        if query and not payload.get("query"):
            payload["query"] = query
        return Intent.model_validate(payload)
    except ValidationError:
        return None


async def _results(search_id: str, currency: str | None = None, named_store: bool = False) -> list[ResultItem]:
    """`named_store`: the user limited the search to a store, so another store's offer is never shown instead."""
    rows = await db.select("search_results", columns="product_id,best_offer_id,rank,badge,reason",
                           filters={"search_id": eq(search_id)}, order="rank.asc", limit=MAX_RESULTS)
    if not rows:
        return []
    products, offers = await repo.products_with_offers([r["product_id"] for r in rows])
    by_id = {p["id"]: p for p in products}
    out: list[ResultItem] = []
    for r in rows:
        p = by_id.get(r["product_id"])
        images = clean_images(p.get("images")) if p else []
        if not images:  # a product without a photo is never shown, compared or counted
            continue
        prod_offers = offers.get(p["id"], [])
        best = next((o for o in prod_offers if o["id"] == r.get("best_offer_id")), None) or \
            (None if named_store else ranking.best_offer(prod_offers)) or {}
        specs = {str(k): str(v) for k, v in (p.get("specs") or {}).items()}
        out.append(ResultItem(
            rank=int(r.get("rank") or len(out) + 1), product_id=p["id"], title=clean_title(p.get("title")) or "Product",
            brand=p.get("brand"),
            price=float(best["price"]) if best.get("price") is not None else None,
            currency=best.get("currency"),
            original_price=float(best["original_price"]) if best.get("original_price") is not None else None,
            in_stock=best.get("in_stock"), delivery_eta=best.get("delivery_eta"),
            rating=float(p["rating"]) if p.get("rating") is not None else None,
            review_count=p.get("review_count"), specs=specs, badge=r.get("badge"), reason=r.get("reason") or "",
            images=images, user_currency=currency,
        ))
    out.sort(key=lambda x: x.rank)
    return out


async def load(conversation_id: str, *, current: str | None = None, history_limit: int = 12,
               currency: str | None = None) -> ConversationContext:
    """Everything a follow-up can refer to. `current` is the user message being answered (left out of the
    history). Never raises: a broken context just means no memory."""
    ctx = ConversationContext(loaded=False)
    try:
        msgs = await db.select("messages", columns="id,role,content,metadata,status,created_at,search_id",
                               filters={"conversation_id": eq(conversation_id)}, order="created_at.desc",
                               limit=40)
        # a photo that gave no product (or failed) left no words from it: the chat model can go on
        photos = sum(1 for m in msgs if (m.get("metadata") or {}).get("image"))
        empty = sum(1 for m in msgs if m.get("role") == "assistant"
                    and ((m.get("metadata") or {}).get("guidance") == "no_product"
                         or (m.get("status") == "error" and m.get("content") == PHOTO_FAILED)))
        ctx.untrusted_words = photos > empty
        if not ctx.untrusted_words and len(msgs) >= 40:  # an older one
            ctx.untrusted_words = bool(await db.select("messages", columns="id", limit=1, filters={
                "conversation_id": eq(conversation_id), "metadata->>image": eq(True)}))
        ctx.price_checked = any((m.get("metadata") or {}).get("type") == "price_check" for m in msgs)
        if not ctx.price_checked and len(msgs) >= 40:
            ctx.price_checked = bool(await db.select("messages", columns="id", limit=1, filters={
                "conversation_id": eq(conversation_id), "metadata->>type": eq("price_check")}))
        complete = [m for m in msgs if m.get("status") == "complete" and m.get("content")]
        hist = list(reversed(complete[:history_limit]))
        if current is not None:  # the message being answered right now
            idx = next((i for i in range(len(hist) - 1, -1, -1)
                        if hist[i]["role"] == "user" and hist[i]["content"] == current), None)
            if idx is not None:
                hist = hist[:idx] + hist[idx + 1:]
        ctx.history = [_history_item(m) for m in hist]

        searches = await db.select("searches", columns="id,query,intent,status,created_at",
                                   filters={"conversation_id": eq(conversation_id),
                                            "status": in_(["completed", "partial", "running"])},
                                   order="created_at.desc", limit=1)
        if searches:
            s = searches[0]
            ctx.search = {k: s.get(k) for k in ("id", "query", "status", "created_at")}
            ctx.search_intent = _intent(s.get("intent"), s.get("query"))
            if ctx.search_intent:
                ctx.search_intent.query = s.get("query") or ctx.search_intent.query
            ctx.store_limit = store_names.saved_limit(s.get("intent"))
            ctx.results = await _results(s["id"], currency,
                                         bool(ctx.search_intent and ctx.search_intent.stores))

        last = next((m for m in msgs if m.get("role") == "assistant" and m.get("status") == "complete"
                     and m.get("content")), None)
        if last:
            ctx.last_answer = last["content"]
            cmp = (last.get("metadata") or {}).get("compare")
            ctx.last_compare = cmp if isinstance(cmp, dict) else None

        offer_msg = next((m for m in msgs if m.get("role") == "assistant"
                          and (m.get("metadata") or {}).get("type") == "research_offer"), None)
        if offer_msg:
            meta = offer_msg["metadata"]
            newer = not ctx.search or str(offer_msg.get("created_at") or "") > str(ctx.search.get("created_at") or "")
            if meta.get("state", "pending") != "accepted" and newer:
                offer = meta.get("offer") or {}
                ctx.offer = {"message_id": offer_msg["id"], "state": meta.get("state", "pending"), **offer}
                ctx.offer_intent = _intent(offer.get("intent") or {k: offer.get(k) for k in (
                    "query", "budget_max", "budget_min", "currency", "category", "must_have",
                    "brands") if offer.get(k) is not None})
        # "I can't search that store": the product waits for the user's answer ("yes, all stores", "under 50 then")
        if last and (last.get("metadata") or {}).get("guidance") == "store_unavailable":
            ctx.offer_intent = _intent(last["metadata"].get("draft")) or ctx.offer_intent
        ctx.loaded = True
    except Exception:  # noqa: BLE001 - memory is best effort
        log.exception("loading conversation context failed")
    return ctx
