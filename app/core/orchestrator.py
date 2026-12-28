"""The research pipeline: parallel discover wave -> dedupe -> parallel enrich wave -> rank -> stream answer.

Every finished sub-task writes to Supabase immediately, so the app (subscribed via Realtime to
searches / agent_tasks / search_results / offers / messages) fills in live.
"""

import asyncio
import logging
import math
import time
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial

from pydantic import ValidationError

from app.config import get_settings
from app.core import (
    budget,
    categories,
    convo,
    device_fetch,
    fx,
    matching,
    page_cards,
    provenance,
    ranking,
    relevance,
    store_names,
    suggest,
    world_core,
    world_stores,
    writer,
)
from app.core import intent as intent_mod
from app.core import markets as markets_mod
from app.core.executors import api_anything, cache, hermes, page_images, shopify_catalog
from app.core.executors.base import Blocked, TaskSpec, Unavailable
from app.core.lang import country_name
from app.core.local_query import localize
from app.core.provenance import SERVER
from app.core.regions import (
    CURRENCY_REGION,
    EUROZONE,
    cc,
    home_countries,
    intent_location,
    pick_providers,
    shopping_region,
    store_currency,
)
from app.core.schemas import DiscoverResult, Intent, clean_images, clean_title, result_model
from app.db import repo
from app.db.postgrest import db, eq, gte

log = logging.getLogger(__name__)

UNPRICED_READ_MAX = 6  # listings without a price that get a phone product job (first answer stays fast)
UNPRICED_MIN_ITEMS = 3  # relevant items without a single price -> the market counts a failure
LOCAL_WAIT_S = 8  # how long the first answer waits for the user's local shops after the world shops
BONUS_EXTRA_WAIT_S = 10  # the phone loads the bonus shops after the core ones: they may answer this much later
LOCAL_DEVICE_PROBES = 2  # never-tried local stores probed on the user's phone at the start of a search

# What the phone says when it DID load the store and there is simply nothing to read / nothing found: a full Hermes
# browse of the same page (55-80k tokens, cut off after 20 s anyway) would not find more.
PHOTO_WAIT_BELOW = 5  # fewer cards than this, and matches without a photo: wait for their photos before the answer
PHOTO_WAIT_S = 12.0
SETTLED_ERRORS = ("no_results", "search_redirected_home", "name_not_resolved", "login_required")

# Store choice per user lives in app/core/regions.py (re-exported here for older imports).
__all__ = ["CURRENCY_REGION", "EUROZONE", "pick_providers", "shopping_region"]

_global_sem: asyncio.Semaphore | None = None
_provider_sems: dict[str, asyncio.Semaphore] = defaultdict(lambda: asyncio.Semaphore(
    get_settings().per_provider_concurrency))


def _gsem() -> asyncio.Semaphore:
    global _global_sem
    if _global_sem is None:
        _global_sem = asyncio.Semaphore(get_settings().global_concurrency)
    return _global_sem


# --------------------------------------------------------------------------- single task
async def execute(spec: TaskSpec) -> dict | None:
    """Run one task through the executor ladder (cache -> api-anything -> Hermes). Returns validated data."""
    if spec.provider["id"] == shopify_catalog.PROVIDER_ID or world_stores.is_typed(spec.provider["id"]):
        return None  # unknown shops, untrusted links: no Hermes, no page loads from our server
    s = get_settings()
    timeout = s.discover_timeout_s if spec.task_type == "discover" else s.enrich_timeout_s
    t0 = time.monotonic()
    if spec.agent_task_id:
        await db.update("agent_tasks", {"status": "running", "started_at": repo.now_iso()},
                        {"id": eq(spec.agent_task_id)})

    ladder = [
        ("cache", lambda: cache.run(spec), 2.0),
        # images: a plain page fetch (og:image / JSON-LD / gallery arrays) before any agent (0 tokens)
        ("page", lambda: page_images.run(spec), page_images.TIMEOUT_S + 1),
        ("api_anything", lambda: api_anything.run(spec, timeout=timeout), timeout + 1),
        ("hermes", lambda: hermes.run(spec), s.hermes_timeout_s + 2),
    ]
    if spec.task_type == "discover" and spec.context.get("shop_text"):
        ladder.pop()  # the search words hold a shop's title: Hermes has tools and must not read them
    errors: list[str] = []
    blocked = False
    async with _gsem(), _provider_sems[spec.provider["id"]]:
        for name, call, limit in ladder:
            try:
                res = await asyncio.wait_for(call(), timeout=limit)
                model = result_model(spec.task_type, spec.context.get("full", False))
                data = model.model_validate(res.data).model_dump(mode="json")
            except Unavailable as e:
                errors.append(f"{name}: {e}")
                continue
            except Blocked as e:
                blocked = True
                errors.append(f"{name}: blocked ({e})")
                continue
            except TimeoutError:
                errors.append(f"{name}: timeout")
                continue
            except ValidationError as e:
                errors.append(f"{name}: invalid data ({e.error_count()} errors)")
                continue
            except Exception as e:  # noqa: BLE001 - one executor failing must not kill the search
                log.exception("executor %s crashed", name)
                errors.append(f"{name}: {type(e).__name__}")
                continue

            if spec.agent_task_id:
                await db.update("agent_tasks", {
                    "status": "completed", "executor": res.executor, "tier": res.tier,
                    "used_proxy": res.used_proxy, "tokens_used": res.tokens,
                    "duration_ms": int((time.monotonic() - t0) * 1000), "result": data,
                    "finished_at": repo.now_iso(),
                }, {"id": eq(spec.agent_task_id)})
            spec.context["read_by"] = None if name == "cache" else SERVER  # cached data keeps its first source
            return data

    if spec.agent_task_id:
        await db.update("agent_tasks", {
            "status": "failed", "error": ("blocked" if blocked else "; ".join(errors))[:1000],
            "duration_ms": int((time.monotonic() - t0) * 1000), "finished_at": repo.now_iso(),
        }, {"id": eq(spec.agent_task_id)})
    return None


# --------------------------------------------------------------------------- search run
@dataclass
class WaveItem:
    """One request of the widening wave: kind = "page" (next result page of a store), "store" (a store the first
    wave did not use) or "variant" (the same store asked with a different spelling of the query)."""

    kind: str
    provider: dict
    query: str
    page: int = 1


class SearchRun:
    def __init__(self, search: dict, profile: dict, providers: list[dict], assistant_message_id: str | None,
                 market_rows: list[dict] | None = None):
        self.search = search
        self.search_id: str = search["id"]
        self.user_id: str = search["user_id"]
        self.profile = profile
        self.providers = world_core.with_search_url(providers)
        self.providers_by_id = {p["id"]: p for p in self.providers}
        self.message_id = assistant_message_id
        self.intent = Intent.model_validate({**(search.get("intent") or {}), "query": search["query"]})
        # stores the user named: only these are searched and shown. The chat turn puts them in the intent; the query is
        # read too (searches stored before that, scheduled ones), but never one that comes from a photo or a shop page
        self.stores: list[str] = list(self.intent.stores)
        if not self.stores and not self.intent.shop_text:
            ask = store_names.read(self.intent.query, providers, unlisted=False)
            if ask.stores and ask.text:
                self.stores, self.intent.query = ask.stores, ask.text
        # 'specific' (one named product, compared across stores) | 'broad' (a variety of products). Recomputed
        # here so searches stored before the field existed get it too.
        intent_mod.set_mode(self.intent)
        self.currency = profile.get("currency") or self.intent.currency or "EUR"
        self.country = shopping_region(profile.get("country"), self.currency)
        # location constraint ("in Morocco", "in Casablanca"; Intent.location, may be absent): the shopping country of
        # THIS search - store selection, shipping checks and ranking use it; a city only shows in texts
        self.location = intent_location(self.intent, search.get("intent"))
        self.profile_country = self.country
        self.foreign_location = bool(self.location and self.location["country"] != cc(self.country))
        if self.location:
            self.country = self.location["country"]
        # provider ids of `stores`; empty while `stores` is not = we can not search them, and nothing else is searched
        saved = store_names.saved_limit(search.get("intent"))  # what the app was told when the search was accepted
        self.named_stores = saved["store_ids"] if saved else store_names.resolve(
            self.stores, providers, self._store_country(), typed=bool(self.intent.stores))[0]
        self._trouble: str | None = None  # known before any page was loaded, see `trouble`
        self._new_stores: list[str] = []  # named shops without a `providers` row yet (added in `run`)
        if self.stores:
            known = {p["id"] for p in providers}
            shops = {i: p for i in self.named_stores if i not in known and (p := world_stores.by_id(i))}
            for p in shops.values():
                if p.get("typed"):
                    p["private_to"] = self.user_id
            self._new_stores = list(shops)
            self.providers = [world_stores.on_demand(p) if p["id"] in self.named_stores else p for p in
                              [*self.providers, *shops.values()]]
            self.providers_by_id = {p["id"]: p for p in self.providers}
        self.product_ids: list[str] = []
        self._rank_lock = asyncio.Lock()
        self._rank_scheduled = False
        self._d_planned = self._d_done = self._e_planned = self._e_done = 0
        self._enriching: set[str] = set()
        self._images_planned: set[str] = set()  # products with an images task already running
        # said in texts only when the user named the place; the profile country just drives the search
        self.where = country_name(self.country) if self.location else None
        self._discover_tasks: set[asyncio.Task] = set()
        self._enrich_tasks: set[asyncio.Task] = set()
        self._bg: set[asyncio.Task] = set()
        self.settings = get_settings()
        # how long to wait for the phone: a store the user named is worth waiting for (nothing else is searched)
        self.phone_wait_s = max(self.settings.device_fetch_wait_s, self.settings.device_fetch_wait_slow_s) \
            if self.stores else self.settings.device_fetch_wait_s
        self._dirty: dict[str, dict] = {}  # product id -> cleaned title / photos to save
        self._off_budget: dict = {}  # products were found, all outside the price limits
        self._no_photo = 0  # good matches held back because they have no photo
        # smart browsing: the user's phone loads the pages (not for a place the phone is not in: it would be localized
        # for the wrong country)
        self.device = device_fetch.device_available(profile) and not self.foreign_location
        # data-driven stores (app/core/markets.py); None until run() loaded them (or the table is missing)
        self.market_rows: list[dict] | None = None
        self.selection: markets_mod.Selection | None = None
        self._store_stats: dict[str, dict] = {}  # provider_id -> {"items": n, "ok": relevant n} of this search
        # raw / relevant item counts per store (all stores, also when the markets table is not used): they tell the
        # widening wave which stores returned many items but few relevant ones, and feed "what was tried"
        self._store_counts: dict[str, dict] = {}
        self._raw_total = 0
        self._terms: str | None = None  # the exact keywords the stores were asked (relevance.store_query)
        self._used_ids: set[str] = set()  # stores of the first wave
        self._store_hit = False  # a store page (not the Shopify catalog) brought a product
        self._shop_text = bool((search.get("intent") or {}).get("shop_text"))  # set by jobs.run_schedule
        self._local_ids: set[str] = set()  # the bonus shops of the user's own country
        self._bonus_ids: set[str] = set()  # shops outside the world core: they never hold up the answer
        self._fetched: set[tuple[str, int]] = set()  # (store, page) already asked by the widening wave
        self._widen_tasks: set[asyncio.Task] = set()
        # what the store must sell to be asked (app/core/categories.py); () = not known, every store may be asked
        self.accepts = categories.product_accepts(self.intent.query, self.intent.category)
        self._device_errors: dict[str, str] = {}  # provider_id -> why the phone brought nothing
        self._settled: set[str] = set()  # stores whose page the phone loaded: no Hermes browsing for them
        self._snapshot_tasks: set[asyncio.Task] = set()
        self._rule_offers: dict[str, tuple] = {}  # offer id -> (which reading rule, its price, currency)
        self._snapshot_used = False  # one paid page reading per search
        self._snapshot_pending: set[str] = set()  # stores whose page is being read: no verdict on them yet
        self._record_later: dict[str, tuple[TaskSpec, str]] = {}
        self._setup_asked = False
        self._widened = False
        self._widen_info: dict = {}
        self._answered_ids: set[str] | None = None
        # short-title recovery: listings whose title is just a brand ("adidas") wait here for a phone `product`
        # job to read the real title; (spec, item, on_item) triples. Counters feed the "couldn't read" wording.
        self._short_queue: list[tuple[TaskSpec, object, object]] = []
        self._recover_used = 0
        self._unreadable = 0
        self._recovered = 0
        self._max_pct = 0
        # price verification (matching.apply_verified_price): offers whose product page was read / is being read
        self._verify_planned: set[str] = set()
        self._verify_jobs = 0
        self._price_changed = False
        self._qwords = set(relevance.content_tokens(self.intent.query)) | {
            relevance.normalize(m) for m in self.intent.must_have}
        if market_rows:
            self._set_markets(market_rows)

    def _set_markets(self, rows: list[dict] | None) -> None:
        self.market_rows = rows or None
        if self.market_rows:
            self.providers = world_core.with_search_url(
                markets_mod.overlay(self.providers, self.market_rows, self.country))
            self.providers_by_id = {p["id"]: p for p in self.providers}

    async def _load_markets(self) -> None:
        if self.market_rows is None and markets_mod.enabled():
            self._set_markets(await markets_mod.load(self.country))
        try:  # first search from a new country: the research agent discovers its stores in the background
            from app.agent import onboard

            await onboard.request_onboarding(self.country, self.user_id)
        except Exception:  # noqa: BLE001 - never blocks a search
            log.exception("country onboarding request failed")

    # ---- helpers
    async def _set_search(self, **values) -> None:
        await db.update("searches", values, {"id": eq(self.search_id)})

    async def _cancelled(self) -> bool:
        row = await db.select_one("searches", columns="status", filters={"id": eq(self.search_id)})
        return bool(row and row["status"] == "cancelled")

    def _spec(self, task_type: str, provider: dict, **kw) -> TaskSpec:
        return TaskSpec(task_type=task_type, provider=provider, country=self.country,
                        currency=store_currency(provider) or self.currency,
                        session_key=f"{self.search_id}:{provider['id']}",
                        context={"budget_max": self.intent.budget_max, "shop_text": self._shop_text}, **kw)

    async def _create_task_rows(self, specs: list[TaskSpec]) -> None:
        if not specs:
            return
        rows = await db.insert("agent_tasks", [
            {"search_id": self.search_id, "user_id": self.user_id, "provider_id": sp.provider["id"],
             "task_type": sp.task_type, "status": "queued"} for sp in specs
        ])
        for sp, row in zip(specs, rows, strict=True):
            sp.agent_task_id = row["id"]

    def _pick(self, providers: list[dict], country: str | None, currency: str, limit: int) -> list[dict]:
        """Stores for this search: the world core (app/core/world_core.py) first, then a few other shops as a bonus,
        from the market rows of the user's country when there are any, else from regions.py."""
        lang = device_fetch.user_language(self.profile)  # CH / BE: the language picks the affinity order
        if self.stores:  # the user chose the store(s): never another one, also when none can be used
            return [self.providers_by_id[i] for i in self.named_stores if i in self.providers_by_id][:limit]
        if self.location:
            country = self.location["country"]  # the place the user asked for, not the profile country
        core = world_core.pick(providers, self.market_rows, country, currency, self.device, lang)
        places = max(limit - len(core), world_core.BONUS_MIN)
        room = limit + len(core)  # the list below holds core shops too: ask for enough to fill the other places
        if self.market_rows:
            sel = markets_mod.select_markets(providers, self.market_rows, country, currency, self.device, room,
                                             language=lang, accepts=self.accepts)
        else:
            sel = markets_mod.Selection(pick_providers(categories.keep_fitting(providers, self.accepts), country,
                                                       currency, room, language=lang))
        bonus = [p for p in sel.providers if not world_core.family(p)
                 and not (self.device and world_core.poor_on_phone(sel.rows.get(p["id"])))]
        homes = home_countries(country)
        local = [p for p in bonus if cc(p.get("country")) in homes
                 or (sel.rows.get(p["id"]) or {}).get("kind") == "local"]
        if self.device and self.market_rows:  # always asked, also when earlier loads mostly failed: best ones first
            more = [(p, r) for p, r in world_core.local_shops(providers, self.market_rows, homes, self.accepts)
                    if p not in local]
            more = more[:max(0, world_core.BONUS_MIN - len(local))]
            local += [p for p, _ in more]
            sel.rows = {**{p["id"]: r for p, r in more}, **sel.rows}
        bonus = (local + [p for p in bonus if p not in local])[:places]
        self._local_ids = {p["id"] for p in local}
        chosen = [p for p, _ in core] + bonus
        self._bonus_ids = {p["id"] for p in bonus} if core else set()
        if self.location:  # "... in Morocco": the shops of that place lead and are waited for, then the world shops
            local = local[:limit]
            chosen = local + [p for p, _ in core] + [p for p in bonus if p not in local]
            self._bonus_ids -= {p["id"] for p in local}
        if not chosen:
            chosen = sel.providers
        if self.market_rows:
            rows = {**sel.rows, **{p["id"]: r for p, r in core if r}}
            sel.providers = chosen
            sel.rows = {p["id"]: rows[p["id"]] for p in chosen if p["id"] in rows}
            if sel.explore and sel.explore["id"] in {p["id"] for p in chosen}:
                sel.explore = sel.explore_row = None
            self.selection = sel
        return chosen

    def _store_country(self) -> str | None:
        """The country whose stores this search uses: the asked location, else the profile country."""
        return self.location["country"] if self.location else self.profile.get("country")

    def pick_providers(self) -> list[dict]:
        return self._pick(self.providers, self._store_country(), self.currency,
                          self.settings.max_providers_per_search)

    # ---- ranking / results
    async def _products_with_offers(self, product_ids: list[str]) -> tuple[list[dict], dict[str, list[dict]]]:
        """Like repo.products_with_offers. The catalog is shared: a product found at the named store can also have
        offers of other stores from older searches, so only the offers of the named stores are kept."""
        products, offers = await repo.products_with_offers(product_ids)
        if self.stores:
            offers = {pid: mine for pid, all_ in offers.items()
                      if (mine := [o for o in all_ if o.get("provider_id") in self.named_stores])}
            products = [p for p in products if p["id"] in offers]
        return products, offers

    async def _without_photo(self) -> list[ranking.Ranked]:
        """The matching products that are held back because no photo of them is known yet, best first."""
        products, offers = await self._products_with_offers(self.product_ids)
        return ranking.rank([p for p in products if not clean_images(p.get("images"))], offers, self.providers_by_id,
                            self.intent, self.currency, self.country, location=self.location)

    async def _repair(self, ranked: list[ranking.Ranked]) -> None:
        """The app reads the cards from the products table: titles and photos saved by older versions ("SponsoredFishing
        Lures", an AliExpress logo as the first photo) are cleaned there too."""
        for r in ranked:
            fix = self._dirty.pop(r.product["id"], None)
            if fix:
                try:
                    await db.update("products", fix, {"id": eq(r.product["id"])})
                except Exception:  # noqa: BLE001 - cosmetic
                    log.exception("cleaning product %s failed", r.product["id"])

    def _clean(self, products: list[dict]) -> list[dict]:
        """The products that can be shown: with at least one real photo. Title and photos are cleaned."""
        out = []
        for p in products:
            images, title = clean_images(p.get("images")), clean_title(p.get("title")) or p.get("title")
            if not images:
                continue
            fix = {k: v for k, v in (("images", images), ("title", title)) if v != p.get(k)}
            if fix:
                self._dirty[p["id"]] = fix
            out.append({**p, **fix})
        return out

    def _outside_budget(self, products: list[dict], offers: dict[str, list[dict]]) -> dict:
        """For the text when only the price limits hid all: {limits: " under $290", nearest: "the cheapest one"}."""
        i = self.intent
        if not (i.budget_max or i.budget_min):
            return {}
        free = ranking.rank(products, offers, self.providers_by_id,
                            i.model_copy(update={"budget_max": None, "budget_min": None}), self.currency, self.country,
                            location=self.location)
        prices = [v for r in free if r.best_offer and r.best_offer.get("price") is not None
                  and (v := fx.convert(r.best_offer["price"], r.best_offer.get("currency"), i.currency)) is not None]
        if not prices:
            return {}
        low = bool(i.budget_max and min(prices) > i.budget_max)
        price = ranking.money(min(prices) if low else max(prices), i.currency)
        return {"limits": budget.phrase(i.budget_min, i.budget_max, lambda v: ranking.money(v, i.currency)),
                "nearest": f"the {'cheapest' if low else 'most expensive'} one costs {price}",
                **({"retry": f"Under {math.ceil(min(prices) / 5) * 5} {i.currency}"} if low else {})}

    async def write_results(self) -> list[ranking.Ranked]:
        """Rank what we have and write the result rows. Irrelevant products are dropped by the relevance gate
        (app/core/relevance.py) and never written; at most `ranking.result_cap()` (<= 10) rows exist per search,
        so a product that an earlier, thinner wave put in the top 10 is removed again when better ones arrive."""
        async with self._rank_lock:
            products, offers = await self._products_with_offers(self.product_ids)
            shown = self._clean(products)  # no photo = no card, not counted, not in the text
            self._no_photo = len(products) - len(shown)
            ranked = ranking.rank(shown, offers, self.providers_by_id, self.intent, self.currency, self.country,
                                  location=self.location)
            ranked = ranked[: ranking.result_cap()]  # belt and braces: never more than 10 cards
            await self._repair(ranked)
            self._off_budget = {} if ranked else self._outside_budget(shown, offers)
            if ranked:
                await db.insert("search_results", [
                    {"search_id": self.search_id, "user_id": self.user_id, "product_id": r.product["id"],
                     "best_offer_id": r.best_offer["id"] if r.best_offer else None, "rank": r.rank,
                     "score": r.score, "badge": r.badge, "reason": r.reason}
                    for r in ranked
                ], upsert=True, on_conflict="search_id,product_id", returning=False)
            await self._drop_stale_results({r.product["id"] for r in ranked})
            return ranked

    async def _drop_stale_results(self, keep: set[str]) -> None:
        """Remove result rows of products that are no longer in the top `result_cap()` (filtered out or pushed
        out by better matches). Without this an early wave could leave more than 10 rows behind."""
        try:
            rows = await db.select("search_results", columns="product_id",
                                  filters={"search_id": eq(self.search_id)})
            stale = [r["product_id"] for r in rows if r["product_id"] not in keep]
            for pid in stale:
                await db.delete("search_results", {"search_id": eq(self.search_id), "product_id": eq(pid)})
        except Exception:  # noqa: BLE001 - a stale card is better than a failed search
            log.exception("dropping stale search results failed")

    # ---- live updates
    def _track(self, t: asyncio.Task, bucket: set) -> asyncio.Task:
        bucket.add(t)
        t.add_done_callback(bucket.discard)
        return t

    def _schedule_rank(self) -> None:
        """Debounced re-rank: products arriving close together cause one search_results write per ~300 ms."""
        if self._rank_scheduled:
            return
        self._rank_scheduled = True

        async def later() -> None:
            await asyncio.sleep(0.3)
            self._rank_scheduled = False
            try:
                await self.write_results()
            except Exception:
                log.exception("re-rank failed")

        self._track(asyncio.create_task(later()), self._bg)

    async def _progress(self) -> None:
        d_total, e_total = max(self._d_planned, 1), max(self._e_planned, 1)
        pct = 5 + int(45 * self._d_done / d_total) + (int(45 * self._e_done / e_total) if self._e_planned else 0)
        self._max_pct = max(self._max_pct, min(pct, 99))  # never goes backwards when a later wave adds tasks
        await self._set_search(progress=self._max_pct)

    # ---- enrichment: started per product the moment a store returns it
    def _start_enrich(self, product: dict, offer: dict, provider: dict) -> None:
        """One small task per field (price / images / specs / reviews), all in parallel. Fields that are already
        fresh (e.g. price + rating straight from the search result) are answered by the cache in ~10 ms."""
        if (product["id"] in self._enriching or provider["id"] == shopify_catalog.PROVIDER_ID
                or world_stores.is_typed(provider["id"])):
            return
        self._enriching.add(product["id"])
        if self.settings.enrich_mode == "combined" and not self.settings.api_anything_enabled:
            specs = [self._spec("price", provider, url=offer["url"], product_id=product["id"], offer_id=offer["id"])]
            specs[0].context["full"] = True
        else:
            kinds = ("price", "images", "specs", "reviews")
            if self.device and self.settings.device_fetch_images_first:
                # resident-proxy mode: the gallery comes from the phone's product page (0 tokens, real local page);
                # the server's own image fetch stays as the fallback for whatever the phone misses
                kinds = ("price", "specs", "reviews")
            specs = [self._spec(t, provider, url=offer["url"], product_id=product["id"], offer_id=offer["id"])
                     for t in kinds]
        for sp in specs:
            sp.context["last_price"] = offer.get("price")
        self._e_planned += len(specs)

        async def go() -> None:
            todo = specs
            if not self.settings.api_anything_enabled and self.settings.hermes_mode == "http":
                # Agent mode: only enrich through fast learned ops (tier 1-2, plain HTTP). Tier-3 (full browser)
                # pages take 30-70 s and ~80k tokens per field; such cards keep their search-result data.
                ops = {o["task_type"]: o for o in await hermes._ops(provider["id"])}
                todo = [sp for sp in specs if (ops.get(sp.task_type) or {}).get("max_tier", 3) <= 2]
                self._e_planned -= len(specs) - len(todo)
            if not todo:
                return
            if any(sp.task_type == "images" or sp.context.get("full") for sp in todo):
                self._images_planned.add(product["id"])
            await self._create_task_rows(todo)
            await asyncio.gather(*(self._enrich_one(sp) for sp in todo))

        self._track(asyncio.create_task(go()), self._enrich_tasks)

    async def _enrich_one(self, spec: TaskSpec) -> None:
        try:
            data = await execute(spec)
            if data:
                kinds = ("price", "images", "specs", "reviews") if spec.context.get("full") else (spec.task_type,)
                for kind in kinds:
                    await matching.apply_enrichment(kind, data, product_id=spec.product_id, offer_id=spec.offer_id,
                                                    writer=spec.context.get("read_by", SERVER))
                if spec.task_type == "price":
                    self._schedule_rank()  # a new price can change the ranking / badges
        except Exception:
            log.exception("enrich task failed")
        finally:
            self._e_done += 1
            await self._progress()

    # ---- market health
    def _verdict(self, title: str | None, brand: str | None = None,
                 url: str | None = None) -> relevance.RelevanceVerdict:
        i = self.intent
        return relevance.judge_local(title or "", i.query, mode=ranking.intent_mode(i),
                                     brands=ranking.judge_brands(i), must_have=i.must_have, product_brand=brand,
                                     urls=[url] if url else None)

    def _relevant(self, title: str | None, brand: str | None = None, url: str | None = None) -> bool:
        """The same gate the ranking applies (typed brands only, URL included), so what is stored is what shows."""
        return self._verdict(title, brand, url).ok

    def _recover_cap(self) -> int:
        return int(getattr(self.settings, "short_title_recover_max", 6))

    def _can_recover(self, item, provider: dict, verdict: relevance.RelevanceVerdict) -> bool:
        """A listing titled just "adidas" is not judged on that title: a phone `product` job reads the real one
        (only for stores the phone can load, a few per search so the first answer is not slowed)."""
        return bool(self.device and item.url and relevance.is_short_title(item.title)
                    and not (verdict.media or verdict.accessory or verdict.junk or verdict.wrong_category)
                    and device_fetch.supported(provider)
                    and self._recover_used < self._recover_cap())

    async def recover_titles(self) -> int:
        """Read the real title (+ price / photos) of the queued short-title listings through the phone, then judge
        and store them like any other item. A listing the phone can't read stays judged on its short title (so it
        stays out). Returns how many were recovered."""
        batch, self._short_queue = self._short_queue[:], []
        if not batch:
            return 0
        s = self.settings
        built = [(e, device_fetch.build_job(e[0].provider, self.profile, "product", url=e[1].url)) for e in batch]
        live = [(e, j) for e, j in built if j]
        rows: list[dict] = []
        if live:
            try:
                rows = await device_fetch.create_jobs(self.user_id, self.search_id, [j for _, j in live],
                                                      s.device_fetch_job_ttl_s)
            except Exception:  # noqa: BLE001
                log.exception("creating title recovery jobs failed")
        read: dict[int, dict] = {}
        waiter = None
        runner = None
        if rows and len(rows) == len(live):
            wait_s = min(self.phone_wait_s, float(getattr(s, "short_title_recover_wait_s", 12.0)))
            waiter = device_fetch.JobWaiter([r["id"] for r in rows], wait_s, s.device_fetch_poll_s)
            runner = asyncio.create_task(waiter.run())

            async def one(idx: int, job_id: str) -> None:
                row = await waiter.wait(job_id)
                payload = await device_fetch.take_result(job_id) if row and row.get("status") == "done" else None
                got = ((payload or {}).get("items") or [None])[0]
                if got and got.get("title"):
                    read[idx] = got

            try:
                await asyncio.gather(*(one(batch.index(e), r["id"]) for (e, _), r in zip(live, rows, strict=True)),
                                     return_exceptions=True)
            finally:
                if not runner.done():
                    runner.cancel()
                await asyncio.gather(runner, return_exceptions=True)
                try:
                    await device_fetch.expire([r["id"] for r in rows])
                except Exception:  # noqa: BLE001
                    log.exception("expiring title recovery jobs failed")
        done = 0
        for idx, (_spec, item, on_item) in enumerate(batch):
            got = read.get(idx)
            new = item
            if got:
                upd = {k: got[k] for k in ("title", "price", "currency", "currency_source", "image", "images",
                                           "rating", "review_count", "brand", "model", "gtin", "ships_to_user",
                                           "shipping_text") if got.get(k) is not None}
                if item.price is not None and got.get("currency") != item.currency:
                    upd.pop("price", None)
                    upd.pop("currency", None)
                    upd.pop("currency_source", None)
                try:
                    new = type(item).model_validate({**item.model_dump(mode="json"), **upd})
                    done += 1
                except ValidationError:
                    new = item
            try:
                await (on_item(new, _recovered=True, phone=True) if got else on_item(new, _recovered=True))
            except Exception:  # noqa: BLE001
                log.exception("judging a recovered listing failed")
        self._recovered += done
        return done

    def store_terms(self) -> str:
        """What the stores are asked: the cleaned query only (no filler / country words, no inferred brand)."""
        i = self.intent
        return relevance.store_query(i.query, i.brands, i.must_have, getattr(i, "country", None),
                                     followup=bool(getattr(i, "followup", None)))

    async def _record_market(self, spec: TaskSpec, via: str) -> None:
        """Feed this search's result of one store back into its market row (counters, status, backoff)."""
        row = self.selection.rows.get(spec.provider["id"]) if self.selection else None
        if not row:
            return
        if spec.provider["id"] in self._snapshot_pending:  # its page is still being read: judged when that ends
            self._record_later[spec.provider["id"]] = (spec, via)
            return
        st = self._store_stats.get(spec.provider["id"]) or {"items": 0, "ok": 0}
        n, ok = st["items"], st["ok"]
        outcome = "ok" if ok else ("fail" if not n else "neutral")  # irrelevant products: no verdict on the store
        error = "no products" if not n else None
        hint = None
        if not n and spec.provider["id"] in self._device_errors:  # the phone knows better than "no products"
            error = self._device_errors[spec.provider["id"]]
            if error == "timeout":
                return  # the phone never answered: nothing is learned about the store
            if error == "no_results":
                outcome = "neutral"  # the shop works, it just does not have this product
            via = "device"
            hint = "dead" if markets_mod.is_dns_error(error) else "blocked" if error == "blocked" else None
        products = len(st.get("urls") or ())  # distinct priced product urls (search pages never get this far)
        if ok >= UNPRICED_MIN_ITEMS and not st.get("priced"):
            # relevant products but not one price (Google Shopping in a country where its cards carry none):
            # useless for a price comparison, so the market is demoted like any other failing one, per country
            outcome = "fail"
        await markets_mod.record_market_result(
            spec.provider["id"], row["country"], outcome, items=n, relevance=(ok / n if n else None),
            error=("no priced products" if outcome == "fail" and n else error), via=via, hint=hint,
            products=products if outcome == "ok" else None)

    async def _explore(self, provider: dict, row: dict, query: str) -> None:
        """Exploration slot: probe ONE candidate / testing store of the user's country in parallel with the real
        search. Its products are shown only when the market is already 'active' AND they pass the relevance gate;
        otherwise they only feed the market's health stats (and promote it after PROMOTE_SUCCESSES good results)."""
        items, via, error = [], None, None
        try:
            items, via, error = await self._explore_fetch(provider, query)
            clean = DiscoverResult.model_validate({"items": items}).items
        except Exception as e:  # noqa: BLE001 - exploration never touches the search
            log.info("exploration of %s failed: %s", provider["id"], type(e).__name__)
            clean, error = [], error or type(e).__name__
        good = [i for i in clean if self._relevant(i.title, i.brand)]
        if row.get("status") == markets_mod.ACTIVE and good:
            spec = self._spec("discover", provider, query=query)
            on_item = self._on_item(spec)
            for it in good:
                await on_item(it, phone=via == "device")
        if via == "device" and not clean and error == "timeout":
            return  # the phone never answered: nothing is learned about the store
        outcome = "ok" if good else ("neutral" if clean or error == "no_results" else "fail")
        await markets_mod.record_market_result(
            provider["id"], row["country"], outcome, items=len(clean),
            relevance=(len(good) / len(clean) if clean else None), error=error or "no products", via=via,
            hint=("blocked" if error == "blocked" else "dead" if markets_mod.is_dns_error(error) else None)
            if outcome == "fail" else None,
            products=len({i.url for i in good if i.price is not None and i.url}) if good else None)

    def _local_probe_targets(self) -> list[tuple[dict, dict]]:
        """Up to LOCAL_DEVICE_PROBES local markets of the user's own country that were never tried on a phone
        (blocked / dead / unproven on the server) and are due: the user's phone is a real local IP, the server's is
        not. Never from a phone of another country (a foreign location disables the phone path)."""
        if self.stores or not (self.device and not self.foreign_location and self.market_rows
                                     and self.settings.markets_explore):
            return []
        skip = set(self._used_ids)
        if self.selection and self.selection.explore:
            skip.add(self.selection.explore["id"])
        return markets_mod.device_reprobe_targets(self.market_rows, self.providers_by_id, self.country,
                                                  datetime.now(UTC), only_untried=True, exclude=skip,
                                                  limit=LOCAL_DEVICE_PROBES, accepts=self.accepts)

    async def _explore_fetch(self, provider: dict, query: str) -> tuple[list[dict], str | None, str | None]:
        s = self.settings
        if self.device and device_fetch.supported(provider):
            job = device_fetch.build_job(provider, self.profile, "search", query=query)
            if job:
                rows = await device_fetch.create_jobs(self.user_id, self.search_id, [job], s.device_fetch_job_ttl_s)
                waiter = device_fetch.JobWaiter([rows[0]["id"]], self.phone_wait_s, s.device_fetch_poll_s)
                runner = asyncio.create_task(waiter.run())
                try:
                    done = await waiter.wait(rows[0]["id"])
                    payload = await device_fetch.take_result(rows[0]["id"]) if done and done.get("status") == "done" \
                        else None
                finally:
                    await runner
                failed = not done or done.get("status") != "done"
                items, cards = (payload or {}).get("items") or [], (payload or {}).get("cards") or []
                if not items and cards and await self._may_read_snapshot(job, cards) and not self._snapshot_used:
                    self._snapshot_used = True
                    raw, _ = await page_cards.hermes_items(cards, job["allowed_host"], job["country"],
                                                            self.user_id)
                    items = device_fetch.snapshot_items(raw, job, job["url"])
                return items, "device", (
                    (done or {}).get("error") or ("timeout" if failed else None))
        if s.api_anything_enabled and provider.get("setup_status") in ("active", "partial"):
            data = await api_anything.run(self._spec("discover", provider, query=query), timeout=s.discover_timeout_s)
            return (data.data or {}).get("items") or [], "server", None
        probe = await markets_mod.probe_server(provider, query, self.country, s.discover_timeout_s)
        return probe.items, "server", probe.error

    # ---- discover: every store in parallel, every product written the moment it arrives
    def _on_item(self, spec: TaskSpec):
        per_store = self.settings.enrich_per_store
        store_seen: list[str] = []

        async def on_item(item, _recovered: bool = False, phone: bool = False) -> None:
            """`phone`: the user's phone read this item (else our server did), see app/core/provenance.py."""
            pid = spec.provider["id"]
            # the same gate the ranking uses: junk (stickers, "untested" lots, movies...) is counted, never stored
            verdict = self._verdict(item.title, item.brand, item.url)
            relevant = verdict.ok
            if not relevant and not _recovered and self._can_recover(item, spec.provider, verdict):
                self._recover_used += 1  # title unknown: judged after the phone read the product page
                self._short_queue.append((spec, item, partial(on_item, phone=phone)))
                return
            if (not relevant and item.url and relevance.is_short_title(item.title)
                    and not (verdict.media or verdict.accessory or verdict.junk or verdict.wrong_category)):
                self._unreadable += 1
            counts = self._store_counts.setdefault(pid, {"items": 0, "ok": 0})
            counts["items"] += 1
            counts["ok"] += int(relevant)
            self._raw_total += 1
            if self.selection and pid in self.selection.rows:  # market health bookkeeping
                st = self._store_stats.setdefault(pid, {"items": 0, "ok": 0, "priced": 0, "urls": set()})
                st["items"] += 1
                st["ok"] += int(relevant)
                st["priced"] = st.get("priced", 0) + int(relevant and item.price is not None)
                if relevant and item.price is not None and item.url:
                    st.setdefault("urls", set()).add(item.url)
            if not relevant:
                return
            try:
                read_by = await provenance.phone_writer(self.user_id) if phone else SERVER
                product, offer = await matching.upsert_item(item, spec.provider, self.currency, self.country,
                                                            writer=read_by)
            except Exception as e:  # noqa: BLE001
                log.warning("upsert failed for %s: %s", item.url, e)
                return
            if offer and item.page_rule and item.price is not None:
                self._rule_offers[offer["id"]] = (item.page_rule, item.price, item.currency)
            self._store_hit = self._store_hit or pid != shopify_catalog.PROVIDER_ID
            if product["id"] not in self.product_ids:
                self.product_ids.append(product["id"])
            if product["id"] not in store_seen:
                store_seen.append(product["id"])
                # the store's best matches come first: start their details right away
                if offer and len(store_seen) <= per_store:
                    self._start_enrich(product, offer, spec.provider)
            self._schedule_rank()  # the card appears in the app

        return on_item

    def _api_ready(self, provider: dict) -> bool:
        """A store of the user's own country that Hermes set up in api-anything: its API answers in ~1 s, for free and
        without the phone. (Foreign / global stores show the server another country's prices: the phone loads those.)"""
        return bool(self.settings.api_anything_enabled and provider.get("api_anything_site")
                    and provider.get("setup_status") in ("active", "partial")
                    and cc(provider.get("country")) and cc(provider.get("country")) == cc(self.country))

    async def _api_discover(self, spec: TaskSpec, on_item) -> bool:
        """True when the store's own API operation delivered products."""
        t0 = time.monotonic()
        try:
            res = await api_anything.run(spec, timeout=self.settings.discover_timeout_s)
            items = DiscoverResult.model_validate(res.data).items
        except (Unavailable, Blocked, ValidationError) as e:
            log.info("api-anything %s: %s", spec.provider["id"], e)
            return False
        if not items:
            return False
        if spec.agent_task_id:
            await db.update("agent_tasks", {
                "status": "completed", "executor": "api_anything", "tier": res.tier, "used_proxy": res.used_proxy,
                "tokens_used": 0, "duration_ms": int((time.monotonic() - t0) * 1000), "finished_at": repo.now_iso(),
                "result": {"items": [i.model_dump(mode="json") for i in items]}}, {"id": eq(spec.agent_task_id)})
        for item in items:
            await on_item(item)
        return True

    def _local_spec(self, spec: TaskSpec) -> TaskSpec:
        """The spec with its query in the store's language (the phone jobs do the same in device_fetch)."""
        fam = device_fetch.family_of(spec.provider)
        lang = device_fetch.site_language(spec.provider, fam, self.country, device_fetch.user_language(self.profile))
        return replace(spec, query=localize(spec.query or "", lang))

    async def _phone_now(self, spec: TaskSpec, terms: str, on_item) -> bool:
        """The API operation of a local store gave nothing: load its page on the phone after all."""
        s = self.settings
        job = device_fetch.build_job(spec.provider, self.profile, "search", query=terms) if self.device else None
        if not job:
            return False
        rows = await device_fetch.create_jobs(self.user_id, self.search_id, [job], s.device_fetch_job_ttl_s)
        waiter = device_fetch.JobWaiter([rows[0]["id"]], self.phone_wait_s, s.device_fetch_poll_s)
        runner = asyncio.create_task(waiter.run())
        try:
            return await self._device_discover(spec, rows[0]["id"], waiter, on_item)
        finally:
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)

    async def _other_search_pages(self, spec: TaskSpec, terms: str, on_item) -> bool:
        """A shop on no list whose usual search address gave no fitting product: the other usual ones, together."""
        pid = spec.provider["id"]
        more = spec.provider.get("more_search_urls") or []
        first = self._device_errors.get(pid, "")
        stop = any(k in first.lower() for k in ("login", "block", "captcha", "timeout", "name_not_resolved"))
        if (self._store_counts.get(pid) or {}).get("ok") or stop or device_fetch.family_of(spec.provider) != "generic":
            return False
        specs = [replace(spec, provider={**spec.provider, "search_url_template": url}) for url in more]
        got = [g is True for g in await asyncio.gather(*(self._phone_now(sp, terms, on_item) for sp in specs),
                                                       return_exceptions=True)]
        if any(got):
            self._device_errors.pop(pid, None)
        elif first == "no items":  # that page did open: more useful to know than "404" of the others
            self._device_errors[pid] = first
        return any(got)

    async def _request_setup(self, provs: list[dict]) -> None:
        """Ask for the ONE-TIME Hermes / api-anything setup of a local store this search uses (one per search, in the
        background; app/agent/onboard.py decides whether it is possible and affordable)."""
        if self._setup_asked:
            return
        self._setup_asked = True
        try:
            from app.agent import onboard

            for p in provs:
                if cc(p.get("country")) == cc(self.country) and await onboard.request_store_setup(p, self.country):
                    return
        except Exception:  # noqa: BLE001 - never blocks a search
            log.exception("store setup request failed")

    async def _may_read_snapshot(self, job: dict, cards: list[dict]) -> bool:
        """Would a paid page reading really happen? If not (a rule stands, a cap), the one of this search stays free.
        Check `_snapshot_used` AFTER this await."""
        return bool(await page_cards.call_slot(cards, job["allowed_host"], job["country"], self.user_id))

    async def _snapshot(self, spec: TaskSpec, cards: list[dict]) -> None:
        """`_read_snapshot`, then the store's market result that waited for it."""
        pid = spec.provider["id"]
        try:
            await self._read_snapshot(spec, cards)
        except Exception:  # noqa: BLE001 - a bonus: never breaks the search
            log.exception("page snapshot of %s failed", pid)
        finally:
            self._snapshot_pending.discard(pid)
        later = self._record_later.pop(pid, None)
        if later:
            await self._record_market(*later)

    async def _read_snapshot(self, spec: TaskSpec, cards: list[dict]) -> None:
        """Hermes reads the page the phone already loaded (card texts only, one small call): see page_cards.py."""
        t0 = time.monotonic()
        job = device_fetch.build_job(spec.provider, self.profile, "search", query=spec.query)
        if not job:
            return
        raw, tokens = await page_cards.hermes_items(cards, job["allowed_host"], job["country"], self.user_id)
        items = DiscoverResult.model_validate(
            {"items": device_fetch.snapshot_items(raw, job, job["url"])}).items if raw else []
        if spec.agent_task_id and tokens:
            await db.update("agent_tasks", {
                "status": "completed" if items else "failed", "executor": "hermes", "tokens_used": tokens,
                "error": None if items else "page snapshot: nothing readable",
                "result": {"items": [i.model_dump(mode="json") for i in items], "device": True, "snapshot": True},
                "duration_ms": int((time.monotonic() - t0) * 1000), "finished_at": repo.now_iso(),
            }, {"id": eq(spec.agent_task_id)})
        on_item = self._on_item(spec)
        for item in items:
            await on_item(item, phone=True)

    def _no_browse(self, provider: dict) -> bool:
        """After the phone tried this store: is a full Hermes browse pointless? Yes when the phone loaded the page, when
        the server is refused, or when the store has no learned operation yet (`pending`)."""
        return (provider["id"] in self._settled or device_fetch.server_blocked(provider)
                or provider.get("setup_status") == "pending")

    async def _shopify(self, terms: str) -> None:
        """Products of Shopify shops that ship to this user, beside the store pages. A bonus: never raises."""
        try:
            items = await shopify_catalog.search(terms, cc(self.country) or None, self.currency,
                                                 device_fetch.user_language(self.profile))
            if not items:
                return
            prov = await shopify_catalog.provider()
            self.providers_by_id[prov["id"]] = prov
            on_item = self._on_item(self._spec("discover", prov, query=terms))
            for item in DiscoverResult.model_validate({"items": items}).items:
                await on_item(item)
        except Exception:  # noqa: BLE001
            log.exception("shopify catalog failed")

    async def _create_jobs(self, plans: list[dict], wait_s: float) -> tuple[dict, "device_fetch.JobWaiter | None"]:
        """Phone jobs for these pages -> ({provider_id: job id}, who waits for them)."""
        if not plans:
            return {}, None
        try:
            rows = await device_fetch.create_jobs(self.user_id, self.search_id, plans,
                                                  self.settings.device_fetch_job_ttl_s)
        except Exception:  # noqa: BLE001 - no device jobs: every store goes through the server
            log.exception("creating device jobs failed")
            return {}, None
        jobs = {r["provider_id"]: r["id"] for r in rows}
        if not jobs:
            return {}, None
        waiter = device_fetch.JobWaiter(list(jobs.values()), wait_s, self.settings.device_fetch_poll_s)
        self._track(asyncio.create_task(waiter.run()), self._discover_tasks)
        return jobs, waiter

    async def discover(self) -> None:
        terms = self.store_terms()  # the user's words only: no filler, no country, no inferred brand
        self._terms = terms
        device_plan: dict[str, dict] = {}
        if self.device:
            provs, device_plan = device_fetch.plan_search(
                self.providers, self.profile, self.currency,
                self.settings.device_fetch_search_stores or self.settings.max_providers_per_search, terms,
                picker=self._pick)
        else:
            provs = self.pick_providers()
        await self._set_search(providers=[p["id"] for p in provs])
        self._used_ids = {p["id"] for p in provs}
        if not self.stores:
            await self._request_setup(provs)
        for p in provs:
            if self._api_ready(p):
                device_plan.pop(p["id"], None)  # its own API first; the phone only when that gives nothing
        specs = [self._spec("discover", p, query=terms) for p in provs]
        await self._create_task_rows(specs)
        self._d_planned = len(specs)
        if self.message_id:  # white-label: never name the stores
            n = len(provs)
            where = f" in {self.where}" if self.where else ""
            text = f"Scanning {n} trusted store{'s' if n != 1 else ''}{where}…"
            if self.stores and device_plan:  # the user named them, so the text may too
                text = f"Loading **{', '.join(self.stores)}** on your phone. This can take up to a minute…"
            await writer.set_message(self.message_id, status="streaming", content=text)

        # The phone takes jobs oldest first, a few at a time: the core is saved first, the bonus shops get more time
        phone_s = self.phone_wait_s
        jobs, core_waiter = await self._create_jobs(
            [j for pid, j in device_plan.items() if pid not in self._bonus_ids], phone_s)
        bonus_jobs, bonus_waiter = await self._create_jobs(
            [j for pid, j in device_plan.items() if pid in self._bonus_ids], phone_s + BONUS_EXTRA_WAIT_S)
        jobs |= bonus_jobs

        async def one(spec: TaskSpec) -> None:
            on_item = self._on_item(spec)
            spec.context["on_item"] = on_item  # streaming executors call it per product
            waiter = bonus_waiter if spec.provider["id"] in bonus_jobs else core_waiter
            extra_s = BONUS_EXTRA_WAIT_S if spec.provider["id"] in bonus_jobs else 0
            via = "server"
            timed_out = False
            row = self.selection.rows.get(spec.provider["id"]) if self.selection else None
            t_store = time.monotonic()
            try:
                # unproven / degraded stores get a short budget so they never hold the progress bar
                ready = self._api_ready(spec.provider)
                on_phone = self.device and (ready or spec.provider["id"] in jobs)
                budget = markets_mod.store_wait_budget(row, device=on_phone)
                if on_phone and self.stores:
                    budget = max(budget, self.phone_wait_s * (2 if spec.provider.get("typed") else 1) + 2)
                async with asyncio.timeout(budget + extra_s):
                    if ready:
                        if await self._api_discover(self._local_spec(spec), on_item):
                            return
                        if await self._phone_now(spec, terms, on_item):
                            via = "device"
                        return
                    job_id = jobs.get(spec.provider["id"])
                    if job_id and waiter:
                        got = await self._device_discover(spec, job_id, waiter, on_item)
                        got = await self._other_search_pages(spec, terms, on_item) or got
                        if got:
                            via = "device"
                            return
                    if job_id and self._no_browse(spec.provider):
                        return  # the server can't do better than the phone did
                    data = await execute(spec)
                    if data:  # non-streaming executors (or anything not streamed) arrive here
                        for item in DiscoverResult.model_validate(data).items:
                            await on_item(item)
            except TimeoutError:
                timed_out = True
                if row and spec.provider["id"] not in jobs:  # a phone that never answered says nothing about the store
                    await markets_mod.record_timeout(spec.provider["id"], row["country"],
                                                     time.monotonic() - t_store, via=via)
            except Exception:
                log.exception("discover task failed")
            finally:
                if not timed_out:  # a timeout was already recorded above: never count a store twice
                    await self._record_market(spec, via)
                self._d_done += 1
                await self._progress()

        hermes_only = not self.settings.api_anything_enabled
        wait_s = (self.settings.hermes_timeout_s if hermes_only and self.settings.hermes_mode == "http"
                  else self.settings.discover_timeout_s + 2)
        if jobs:  # the phone needs a few seconds per page: never answer before it had its chance
            typed = any(p.get("typed") for p in provs)
            wait_s = max(wait_s, self.phone_wait_s * (2 if typed else 1) + 2)
        tasks = [self._track(asyncio.create_task(one(sp)), self._discover_tasks) for sp in specs]
        sel = self.selection
        if sel and sel.explore and sel.explore_row and self.settings.markets_explore and not self.stores:
            # not part of `tasks`: the exploration probe never extends the wait window below
            prov = self.providers_by_id.get(sel.explore["id"], sel.explore)
            self._track(asyncio.create_task(self._explore(prov, sel.explore_row, terms)), self._bg)
        for prov, mrow in self._local_probe_targets():
            # local stores the server cannot load: probed on this user's phone in parallel (never awaited here, never
            # delays the answer; shown only when the market is active and the products pass the gate)
            self._track(asyncio.create_task(self._explore(self.providers_by_id.get(prov["id"], prov), mrow, terms)),
                        self._bg)
        core_tasks = {t for t, sp in zip(tasks, specs, strict=True) if sp.provider["id"] not in self._bonus_ids}
        shopify = None
        if shopify_catalog.enabled() and not self.stores:
            shopify = self._track(asyncio.create_task(self._shopify(terms)), self._discover_tasks)
        # Quorum: wait (up to wait_s) for the first store that brought a product - a store that failed fast does not
        # count - then give the other CORE stores a short grace period. Everybody else keeps running and keeps streaming
        # products into the app; they just don't hold up the answer.
        end_at = time.monotonic() + wait_s
        pending = set(tasks)
        while pending and not self._store_hit and (left := end_at - time.monotonic()) > 0:
            _, pending = await asyncio.wait(pending, timeout=left, return_when=asyncio.FIRST_COMPLETED)
        late = {t for t in core_tasks if not t.done()}
        if late and self._store_hit:
            await asyncio.wait(late, timeout=min(self.settings.discover_grace_s, max(0.0, end_at - time.monotonic())))
        local = {t for t, sp in zip(tasks, specs, strict=True) if sp.provider["id"] in self._local_ids and not t.done()}
        if local and self._store_hit:  # they lead the answer when they bring something
            await asyncio.wait(local, timeout=min(LOCAL_WAIT_S, max(0.0, end_at - time.monotonic())))
        if shopify and not self.product_ids:  # no store helped: the catalog is what is left
            await asyncio.wait({shopify}, timeout=max(0.0, end_at - time.monotonic()))

    # ---- progressive widening: a second wave keeps filling the SAME search until 10 relevant products exist
    def _more_providers(self) -> list[dict]:
        """Stores of the user's market list the first wave did not use, best first (same local / global rules)."""
        if self.stores:
            return []  # the user asked for these stores only
        limit = max(len(self.providers), 1)
        if self.market_rows:
            cand = markets_mod.select_markets(self.providers, self.market_rows, self._store_country(),
                                              self.currency, self.device, limit,
                                              language=device_fetch.user_language(self.profile),
                                              accepts=self.accepts).providers
        else:
            cand = pick_providers(categories.keep_fitting(self.providers, self.accepts), self._store_country(),
                                  self.currency, limit,
                                  language=device_fetch.user_language(self.profile))
        core = {f for f in (world_core.family(self.providers_by_id.get(i) or {}) for i in self._used_ids) if f}
        rows = {r["provider_id"]: r for r in self.market_rows or []}
        # another store of a core family (amazon_com beside amazon_de) mostly loads the same page again
        out = [p for p in cand if p["id"] not in self._used_ids and not (
            self.device and (world_core.family(p) in core or world_core.poor_on_phone(rows.get(p["id"]))))]
        if self.device:  # server-blocked stores only when the phone can load them
            return [p for p in out if not device_fetch.server_blocked(p) or device_fetch.supported(p)]
        return [p for p in out if not device_fetch.server_blocked(p)]

    def widen_plan(self, terms: str) -> list[WaveItem]:
        """What the second wave asks, in priority order: (a) the next result page of stores that returned many raw
        items but few relevant ones, (b) more stores of the market list, (c) one query-variant retry."""
        s = self.settings
        plan: list[WaveItem] = []
        many = [pid for pid, st in self._store_counts.items()
                if st["items"] >= s.widen_min_raw_items and st["ok"] <= max(2, int(0.34 * st["items"]))
                and pid in self.providers_by_id and pid != shopify_catalog.PROVIDER_ID
                and (pid, 2) not in self._fetched]
        if self.stores:  # nothing else is searched: the next page of the named store fills the list
            many += [pid for pid, st in self._store_counts.items() if st["items"] and pid not in many
                     and pid in self.named_stores and pid in self.providers_by_id and (pid, 2) not in self._fetched]
        pageable = [pid for pid in sorted(many, key=lambda x: -self._store_counts[x]["items"])
                    if not (self.device and device_fetch.supported(self.providers_by_id[pid])
                            and not device_fetch.supports_paging(self.providers_by_id[pid]))]  # phone: page 1 only
        for pid in pageable[: s.widen_page_stores]:
            plan.append(WaveItem("page", self.providers_by_id[pid], terms, 2))
        for prov in self._more_providers()[: s.widen_extra_stores]:
            plan.append(WaveItem("store", prov, terms))
        variants = relevance.query_variants(terms)
        if variants:
            ranked_ids = sorted((pid for pid in self._used_ids if pid in self.providers_by_id),
                                key=lambda x: (-(self._store_counts.get(x) or {}).get("ok", 0),
                                               -(self._store_counts.get(x) or {}).get("items", 0)))
            for pid in ranked_ids[: s.widen_variant_stores]:
                plan.append(WaveItem("variant", self.providers_by_id[pid], variants[0]))
        return plan

    def _start_widen(self, relevant: int) -> asyncio.Task | None:
        if (self.settings.widen_budget_s <= 0 or not self._terms or relevant >= ranking.result_cap()):
            return None
        return self._track(asyncio.create_task(self.widen()), self._widen_tasks)

    async def widen(self) -> int:
        """Run the second wave (bounded by `widen_budget_s`). Everything it finds is written into the same search
        by the normal `on_item` path; it stops as soon as `result_cap()` relevant products exist."""
        s = self.settings
        t0 = time.monotonic()
        try:
            plan = self.widen_plan(self._terms or "")
            if not plan:
                return 0
            self._widened = True
            self._widen_info = {"pages": sum(w.kind == "page" for w in plan),
                                "stores": sum(w.kind == "store" for w in plan),
                                "variants": sum(w.kind == "variant" for w in plan)}
            for w in plan:
                if w.page > 1:
                    self._fetched.add((w.provider["id"], w.page))
            budget = max(s.widen_budget_s, self.phone_wait_s) if self.stores else s.widen_budget_s
            found = await self._run_wave(plan, t0 + budget, ranking.result_cap())
            if self._short_queue:
                await self.recover_titles()
                found = len(await self.write_results())
            return found
        except Exception:  # noqa: BLE001 - widening is a bonus: it never fails the search
            log.exception("widening failed")
            return 0
        finally:
            self._widen_info["elapsed_s"] = round(time.monotonic() - t0, 2)

    async def _run_wave(self, items: list[WaveItem], end_at: float, cap: int) -> int:
        s = self.settings
        jobs: dict[int, str] = {}
        waiter: device_fetch.JobWaiter | None = None
        runner: asyncio.Task | None = None
        if self.device:
            built = [(i, device_fetch.build_job(w.provider, self.profile, "search", query=w.query, page=w.page))
                     for i, w in enumerate(items) if device_fetch.supported(w.provider)]
            built = [(i, j) for i, j in built if j]
            if built:
                try:
                    rows = await device_fetch.create_jobs(self.user_id, self.search_id, [j for _, j in built],
                                                          s.device_fetch_job_ttl_s)
                    jobs = {i: r["id"] for (i, _), r in zip(built, rows, strict=True)}
                except Exception:  # noqa: BLE001 - no device jobs: the server executors take over
                    log.exception("creating widening device jobs failed")
        if jobs:
            waiter = device_fetch.JobWaiter(list(jobs.values()), min(self.phone_wait_s,
                                                                      max(1.0, end_at - time.monotonic())),
                                            s.device_fetch_poll_s)
            runner = asyncio.create_task(waiter.run())
        tasks = [asyncio.create_task(self._wave_one(w, jobs.get(i), waiter)) for i, w in enumerate(items)
                 if not (self.device and i not in jobs and device_fetch.server_blocked(w.provider))]
        pending = set(tasks)
        ranked: list[ranking.Ranked] = []
        try:
            while pending:
                left = end_at - time.monotonic()
                if left <= 0:
                    break
                done, pending = await asyncio.wait(pending, timeout=min(1.0, left),
                                                   return_when=asyncio.FIRST_COMPLETED)
                if done:
                    ranked = await self.write_results()
                    if len(ranked) >= cap:  # 10 relevant products exist: stop asking
                        break
        finally:
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            if runner:
                if not runner.done():
                    runner.cancel()
                await asyncio.gather(runner, return_exceptions=True)
                try:
                    await device_fetch.expire(list(jobs.values()))  # only queued / claimed jobs are touched
                except Exception:  # noqa: BLE001
                    log.exception("expiring widening jobs failed")
        return len(ranked)

    async def _wave_one(self, w: WaveItem, job_id: str | None, waiter: "device_fetch.JobWaiter | None") -> None:
        spec = self._spec("discover", w.provider, query=w.query)
        spec.context["page"] = w.page
        on_item = self._on_item(spec)
        spec.context["on_item"] = on_item
        try:
            if job_id and waiter and await self._device_discover(spec, job_id, waiter, on_item):
                return
            if job_id and self._no_browse(w.provider):
                return
            data = await execute(spec)
            if data:
                for item in DiscoverResult.model_validate(data).items:
                    await on_item(item)
        except Exception:  # noqa: BLE001
            log.exception("widening task failed (%s %s)", w.kind, w.provider.get("id"))

    async def _device_discover(self, spec: TaskSpec, job_id: str, waiter: "device_fetch.JobWaiter",
                               on_item) -> bool:
        """Wait for the phone's result for this store. True when it delivered products (the agent task is then
        completed here); False -> the caller falls back to the server executors (or gives up on blocked stores)."""
        t0 = time.monotonic()
        if spec.agent_task_id:
            await db.update("agent_tasks", {"status": "running", "started_at": repo.now_iso()},
                            {"id": eq(spec.agent_task_id)})
        row = await waiter.wait(job_id)
        payload = await device_fetch.take_result(job_id) if row and row.get("status") == "done" else None
        items = DiscoverResult.model_validate({"items": (payload or {}).get("items") or []}).items
        if not items:
            reason = (row or {}).get("error") or ((row or {}).get("status") if row else "timeout")
            if not row or row.get("status") == "done":
                reason = "no items" if row else "timeout"
            log.info("device fetch %s for %s: %s", job_id, spec.provider["id"], reason)
            pid = spec.provider["id"]
            self._device_errors[pid] = "timeout" if reason in ("queued", "claimed", "expired") else str(reason)
            if (row or {}).get("status") == "done" or any(k in str(reason).lower() for k in SETTLED_ERRORS):
                self._settled.add(pid)
            cards = [] if world_stores.is_typed(pid) else (payload or {}).get("cards") or []  # they go to Hermes
            job = device_fetch.build_job(spec.provider, self.profile, "search", query=spec.query) if cards else None
            if job and await self._may_read_snapshot(job, cards) and not self._snapshot_used:
                self._snapshot_used = True
                self._snapshot_pending.add(pid)
                self._track(asyncio.create_task(self._snapshot(spec, cards)), self._snapshot_tasks)
            if spec.agent_task_id and self._no_browse(spec.provider):
                await db.update("agent_tasks", {
                    "status": "failed", "error": f"device: {reason}"[:1000], "used_proxy": False,
                    "duration_ms": int((time.monotonic() - t0) * 1000), "finished_at": repo.now_iso(),
                }, {"id": eq(spec.agent_task_id)})
            return False
        if spec.agent_task_id:
            # agent_tasks.executor only allows cache | api_anything | hermes: the phone is recorded as the 0-token
            # fast path; result.device tells them apart
            await db.update("agent_tasks", {
                "status": "completed", "executor": "api_anything", "tier": None, "used_proxy": False,
                "tokens_used": 0, "duration_ms": int((time.monotonic() - t0) * 1000), "finished_at": repo.now_iso(),
                "result": {"items": [i.model_dump(mode="json") for i in items], "device": True,
                           "device_job_id": job_id, "page_language": payload.get("page_language"),
                           "page_currency": payload.get("page_currency")},
            }, {"id": eq(spec.agent_task_id)})
        for item in items:
            await on_item(item, phone=True)
        return True

    # ---- product pages through the phone: photos / specs / price of the top products
    async def device_detail_plans(self) -> list[tuple[dict, dict, dict]]:
        """Resident-proxy mode: the phone is the DEFAULT source for the top `device_fetch_product_top` ranked
        products that lack photos (< 3) or specs. Any of the product's offers may be used (best offer first), so a
        product found at a store the phone can't load is still filled from another store's page. The products are
        reserved here (`_images_planned`) so the server photo fill leaves them alone until the phone failed."""
        s = self.settings
        try:
            ranked = await self.write_results()
            # good matches without a photo first: they can only be shown when their page gives one
            bare = (await self._without_photo())[: max(0, ranking.result_cap() - len(ranked))]
            ranked = bare + ranked
            n_top = max(s.device_fetch_product_top, len(bare))
            _, offers = await self._products_with_offers([r.product["id"] for r in ranked])
        except Exception:
            log.exception("device details: ranking failed")
            return []
        plans: list[tuple[dict, dict, dict]] = []  # (product, offer, job)
        price_reads = 0
        top = ranked[:n_top]
        # listings shown without a price get their product page read too (a few per search, ranked ones first)
        unpriced = [r for r in ranked if r.best_offer and r.best_offer.get("price") is None]
        for r in [*top, *(u for u in unpriced[:UNPRICED_READ_MAX] if u not in top)]:
            p = r.product
            needs_price = bool(r.best_offer) and r.best_offer.get("price") is None and price_reads < UNPRICED_READ_MAX
            if not needs_price and (r not in top or (len(p.get("images") or []) >= cache.MIN_IMAGES
                                                     and p.get("specs"))):
                continue
            best_id = (r.best_offer or {}).get("id")
            cands = sorted(offers.get(p["id"], []), key=lambda o: o.get("id") != best_id)
            for o in cands:
                prov = self.providers_by_id.get(o.get("provider_id"))
                job = device_fetch.build_job(prov, self.profile, "product", url=o.get("url")) if prov else None
                if job:
                    plans.append((p, o, job))
                    price_reads += int(needs_price)
                    self._images_planned.add(p["id"])
                    self._verify_planned.add(o["id"])  # this page is read now: no second verification job for it
                    break
        return plans

    async def device_details(self, plans: list[tuple[dict, dict, dict]]) -> None:
        """Run the plans from `device_detail_plans`: one `product` job per product, results merged into the
        catalog (photos up to 12, specs merged, price / rating / stock). Products the phone doesn't deliver fall
        back to the server's own photo fill."""
        s = self.settings
        if not plans:
            return
        try:
            rows = await device_fetch.create_jobs(self.user_id, self.search_id, [j for _, _, j in plans],
                                                  s.device_fetch_job_ttl_s)
        except Exception:  # noqa: BLE001
            log.exception("creating device product jobs failed")
            rows = []
        if len(rows) != len(plans):
            for p, _, _ in plans:
                self._images_planned.discard(p["id"])
            return
        waiter = device_fetch.JobWaiter([r["id"] for r in rows], self.phone_wait_s, s.device_fetch_poll_s)
        runner = asyncio.create_task(waiter.run())
        missed: list[str] = []

        async def one(product: dict, offer: dict, job_id: str) -> None:
            row = await waiter.wait(job_id)
            payload = await device_fetch.take_result(job_id) if row and row.get("status") == "done" else None
            item = ((payload or {}).get("items") or [None])[0]
            if not item:
                missed.append(product["id"])
                return
            prov = self.providers_by_id.get(offer.get("provider_id"))
            verify = bool(prov) and matching.is_price_verify_store(prov, self._market_notes(prov))
            read_by = await provenance.phone_writer(self.user_id)
            if verify:  # the page price (what the user sees) is checked against the listing price
                await self._apply_verified(offer, item)
            else:
                await self._check_rule_price(offer, item)
            await apply_device_product(item, product_id=product["id"], offer_id=offer["id"], country=self.country,
                                       skip_price=verify, writer=read_by)
            self._schedule_rank()
            if len(item.get("images") or []) < cache.MIN_IMAGES or not read_by.trusted:
                missed.append(product["id"])  # the page gave few photos: let the server fill (it re-checks)

        await asyncio.gather(*(one(p, o, r["id"]) for (p, o, _), r in zip(plans, rows, strict=True)),
                             return_exceptions=True)
        await runner
        if missed:
            for pid in missed:
                self._images_planned.discard(pid)
            await self.fill_images(missed)

    # ---- price verification: the page price (default SKU, what the user sees) beats a card price
    def _market_notes(self, provider: dict) -> str:
        row = self.selection.rows.get(provider["id"]) if self.selection else None
        return str((row or {}).get("notes") or "")

    async def _check_rule_price(self, offer: dict, page: dict) -> None:
        """The product page shows a clearly other price than the reading rule took from the search page: the rule
        stops for this user, for everybody when a second user reports it. Never raises."""
        mark, price, currency = self._rule_offers.get(offer.get("id"), (None, None, None))
        if not mark or page.get("currency_source") not in matching._CERTAIN_SOURCES:
            return
        verdict, diff = matching.judge_price((price, currency), (page.get("price"), page.get("currency")),
                                             self.settings.price_verify_tolerance)
        low, high = page.get("price_min"), page.get("price_max")
        in_range = low is not None and high is not None and page["currency"] == currency and low <= price <= high
        if verdict == "overwrite" and diff is not None and not in_range:
            try:
                await page_cards.report_wrong_price(mark, self.user_id)
            except Exception:  # noqa: BLE001 - a bonus
                log.exception("reporting the page rule %s failed", mark)

    async def _apply_verified(self, offer: dict, item: dict) -> dict:
        """Judge one page read against its offer (matching.apply_verified_price); remembers the offer as verified."""
        self._verify_planned.add(offer["id"])
        await self._check_rule_price(offer, item)
        try:
            res = await matching.apply_verified_price(
                offer, item, country=self.country, writer=await provenance.phone_writer(self.user_id))
        except Exception:  # noqa: BLE001 - verification is a bonus
            log.exception("price verification failed for offer %s", offer.get("id"))
            return {"action": "skipped"}
        if res.get("action") == "overwritten":
            self._price_changed = True
        return res

    async def verify_prices(self, ranked: list[ranking.Ranked] | None = None) -> int:
        """For the top results whose store is in PRICE_VERIFY_STORES (+ marketplaces), the phone reads the product page
        (same session / region the user will see) and the page price replaces a listing price that differs by more than
        PRICE_VERIFY_TOLERANCE after fx (matching.apply_verified_price). At most PRICE_VERIFY_MAX jobs per search,
        PRICE_VERIFY_PARALLEL at a time, PRICE_VERIFY_BUDGET_S in total; runs AFTER the first answer. Returns how many
        pages were read. Never raises."""
        s = self.settings
        if not (self.device and s.price_verify and self.product_ids):
            return 0
        t0 = time.monotonic()
        try:
            ranked = ranked or await self.write_results()
            _, offers = await self._products_with_offers([r.product["id"] for r in ranked])
        except Exception:  # noqa: BLE001
            log.exception("price verification: loading offers failed")
            return 0
        plans: list[tuple[dict, dict]] = []
        for r in ranked:
            best_id = (r.best_offer or {}).get("id")
            for o in sorted(offers.get(r.product["id"], []), key=lambda x: x.get("id") != best_id):
                prov = self.providers_by_id.get(o.get("provider_id"))
                if (not prov or not o.get("url") or o["id"] in self._verify_planned or matching.verified_recently(o)
                        or not matching.is_price_verify_store(prov, self._market_notes(prov))):
                    continue
                job = device_fetch.build_job(prov, self.profile, "product", url=o["url"])
                if job and self._verify_jobs + len(plans) < s.price_verify_max:
                    plans.append((o, job))
                    self._verify_planned.add(o["id"])
        if not plans:
            return 0
        self._verify_jobs += len(plans)
        sem = asyncio.Semaphore(max(1, s.price_verify_parallel))
        end_at = t0 + s.price_verify_budget_s
        read = 0

        async def one(offer: dict, job: dict) -> None:
            nonlocal read
            async with sem:
                left = end_at - time.monotonic()
                if left <= 1.0:
                    return
                try:
                    rows = await device_fetch.create_jobs(self.user_id, self.search_id, [job], s.device_fetch_job_ttl_s)
                except Exception:  # noqa: BLE001
                    log.exception("creating price verification job failed")
                    return
                job_id = rows[0]["id"]
                waiter = device_fetch.JobWaiter([job_id], min(self.phone_wait_s, left), s.device_fetch_poll_s)
                runner = asyncio.create_task(waiter.run())
                try:
                    row = await waiter.wait(job_id)
                    payload = await device_fetch.take_result(job_id) if row and row.get("status") == "done" else None
                finally:
                    await asyncio.gather(runner, return_exceptions=True)
                item = ((payload or {}).get("items") or [None])[0]
                if not item:
                    return
                read += 1
                res = await self._apply_verified(offer, item)
                if res.get("action") != "skipped":
                    self._schedule_rank()

        await asyncio.gather(*(one(o, j) for o, j in plans), return_exceptions=True)
        return read

    # ---- photos: every top product should end with a gallery (up to 12 images merged across its offers)
    async def fill_images(self, product_ids: list[str] | None = None) -> None:
        """Every ranked product with < 3 images (up to `images_direct_max`) gets its offer pages read directly
        (no agent, 0 tokens; concurrency capped by `images_direct_concurrency`). A product whose own offers give
        nothing is tried on the other offers of the same product (e.g. the same item at another store). Only for
        the top `images_fill_top` products, and only when that finds nothing and the product has fewer than
        `images_hermes_below` images, an images task goes to the agent (Hermes, ~50k tokens), a few at a time."""
        s = self.settings
        try:
            ranked = await self._without_photo() + await self.write_results()
            ids = [r.product["id"] for r in ranked] or list(product_ids or [])
            ids = ids[: max(s.images_direct_max, s.images_fill_top)]
            products, offers = await self._products_with_offers(ids)
        except Exception:
            log.exception("image fill: loading products failed")
            return
        by_id = {p["id"]: p for p in products}
        best = {r.product["id"]: (r.best_offer or {}).get("id") for r in ranked}
        top = set(ids[: s.images_fill_top])
        need = [by_id[i] for i in ids
                if i in by_id and i not in self._images_planned
                and len(by_id[i].get("images") or []) < cache.MIN_IMAGES]
        if not need:
            return
        hermes_sem = asyncio.Semaphore(max(1, s.images_hermes_concurrency))
        fetch_sem = asyncio.Semaphore(max(1, s.images_direct_concurrency))

        async def fetch(o: dict) -> list[str]:
            async with fetch_sem:
                return await page_images.fetch_images(o["url"], country=self.country,
                                                      session_key=f"{self.search_id}:{o['provider_id']}")

        async def one(product: dict) -> None:
            self._images_planned.add(product["id"])
            prod_offers = sorted(offers.get(product["id"], []), key=lambda o: o.get("id") != best.get(product["id"]))
            prod_offers = [o for o in prod_offers if o.get("url") and o.get("provider_id") in self.providers_by_id
                           and o["provider_id"] != shopify_catalog.PROVIDER_ID
                           and not world_stores.is_typed(o["provider_id"])]
            # a link of an unknown phone may show another product: its photos never join a product others know
            prod_offers = [o for o in prod_offers if provenance.was_public(o.get("meta"))] or prod_offers
            if page_images.enabled():
                found: list[str] = []
                for chunk in (prod_offers[:3], prod_offers[3:6]):  # then the product's remaining offers
                    pages = await asyncio.gather(*(fetch(o) for o in chunk), return_exceptions=True)
                    for imgs in pages:
                        if isinstance(imgs, list):
                            found += imgs
                    if found:
                        break
                if found:
                    await matching.apply_enrichment("images", {"images": found}, product_id=product["id"],
                                                    offer_id=None)
                    return
                log.info("image fill: no direct images for product %s (%d offers tried)", product["id"],
                         len(prod_offers[:6]))
            have = len(product.get("images") or [])
            if (product["id"] not in top or have >= s.images_hermes_below or s.hermes_mode == "off"
                    or not prod_offers):
                return
            o = prod_offers[0]
            spec = self._spec("images", self.providers_by_id[o["provider_id"]], url=o["url"],
                              product_id=product["id"], offer_id=o["id"])
            spec.context["skip_page"] = True  # just tried
            async with hermes_sem:
                await self._create_task_rows([spec])
                self._e_planned += 1
                await self._enrich_one(spec)

        await asyncio.gather(*(one(p) for p in need), return_exceptions=True)

    async def from_cache(self) -> bool:
        key = self.search.get("normalized_query")
        if not key or any(world_stores.is_typed(i) for i in self.named_stores):  # those results are one user's own
            return False
        since = (datetime.now(UTC) - timedelta(hours=self.settings.search_cache_hours)).isoformat()
        prev = await db.select_one("searches", columns="id", filters={
            "normalized_query": eq(key), "status": eq("completed"), "completed_at": gte(since),
            "id": f"neq.{self.search_id}"}, order="completed_at.desc")
        if not prev:
            return False
        rows = await db.select("search_results", columns="product_id",
                               filters={"search_id": eq(prev["id"])}, order="rank.asc")
        if not rows:
            return False
        self.product_ids = [r["product_id"] for r in rows]
        ranked = await self.write_results()
        if not ranked:
            return False  # nothing of the named store is left in it, or no photo: ask the stores again
        if self.stores and self.device and len(ranked) < 4 and self.intent.mode != "specific":
            return False  # a thin old answer of the one store the user wants
        await self._set_search(from_cache=True, progress=40)
        return True

    def trouble(self) -> str | None:
        """Why there is nothing to show, when we know it: "no_photo"; for a named store "login" | "blocked" | "slow" |
        "unreadable" (it opened, without products) | "unreachable" (it did not open) | "no_phone"."""
        if self._trouble:
            return self._trouble
        if self._no_photo:
            return "no_photo"
        errors = " ".join(self._device_errors.get(i, "") for i in self.named_stores).lower() if self.stores else ""
        return next((why for key, why in (("login", "login"), ("block", "blocked"), ("captcha", "blocked"),
                                          ("timeout", "slow"), ("no items", "unreadable"), ("redirected", "unreadable"),
                                          ("host", "unreachable"), ("name_not", "unreachable"), ("http", "unreachable"),
                                          ("load_error", "unreachable")) if key in errors), None)

    def _tried(self, ranked: list[ranking.Ranked]) -> dict:
        """What the search tried (never a store name): used by the "nothing matched" text and the metadata."""
        country = getattr(self.intent, "country", None)
        off = {} if ranked or not self._off_budget else {"off_budget": self._off_budget}
        trouble = {} if ranked or not (why := self.trouble()) else {"trouble": why}
        return {**trouble, **off, "query": self._terms or self.search["query"], "listings": self._raw_total,
                "stores": len([p for p, c in self._store_counts.items() if c["items"]]) or len(self._used_ids),
                "unreadable": self._unreadable, "recovered": self._recovered,
                "suggestions": [] if ranked else relevance.suggest_queries(self.search["query"], country)}

    async def _answer(self, ranked: list[ranking.Ranked]) -> None:
        if not self.message_id:
            return
        tried = self._tried(ranked)
        self._answered_ids = {r.product["id"] for r in ranked}
        await writer.stream_answer(self.message_id, self.search["query"], ranked, self.providers_by_id,
                                   where=self.where, language=self.intent.language, currency=self.currency,
                                   tried=tried, stores_named=self.stores,
                                   searchable=bool(self.named_stores or self._trouble))
        close = sum(1 for r in ranked if r.tier == 2)
        await writer.set_message(self.message_id, metadata={
            "type": "search_answer",
            "quick_replies": suggest.for_product(
                self.intent.model_copy(update={"stores": self.stores}), self.currency,
                has_results=True) if ranked else writer.over_budget_quick_replies(
                self._off_budget, self.search["query"], getattr(self.intent, "country", None)),
            # additive fields (older apps ignore them): how many cards there really are and how they were picked
            "result_count": len(ranked),
            "offer_count": sum(r.offer_count for r in ranked),
            "store_count": len(set().union(*(r.store_ids for r in ranked))) if ranked else 0,
            "exact_count": len(ranked) - close,
            "close_count": close,
            "widened": self._widened,
            "tried": tried,
            "mode": self.intent.mode,
            **({"stores": self.stores, "store_ids": self.named_stores} if self.stores else {}),
            **(convo.store_empty_metadata(self.intent.language, self.stores, self.search["query"])
               if self.stores and not ranked else {}),
        })

    async def _wait_for_photos(self, tasks: set[asyncio.Task]) -> list[ranking.Ranked]:
        """Until enough products have a photo, all photo readings ended, or the time is over."""
        end_at = time.monotonic() + (self.phone_wait_s if self.stores else PHOTO_WAIT_S)
        ranked: list[ranking.Ranked] = []
        while True:
            left = end_at - time.monotonic()
            pending = {t for t in tasks if not t.done()}
            if pending and left > 0:
                await asyncio.wait(pending, timeout=min(1.5, left))
            ranked = await self.write_results()
            if len(ranked) >= PHOTO_WAIT_BELOW or left <= 0 or not pending:
                return ranked

    # ---- main
    async def run(self) -> None:
        await fx.ensure_fresh()
        await self._set_search(status="running", started_at=repo.now_iso(), progress=2)
        if self.stores and not self.named_stores:  # said plainly, no other store is used instead
            await self._answer([])
            await self._set_search(status="completed", progress=100, completed_at=repo.now_iso())
            return
        for pid in self._new_stores:
            usable = True
            if world_stores.is_typed(pid):  # only the user's phone may open it
                if not self.device:
                    self._trouble, usable = "no_phone", False
                elif not await world_stores.public_address(self.providers_by_id[pid]["domain"]):
                    self._trouble, usable = "unreachable", False
            if not usable or not await world_stores.ensure(pid):
                self.named_stores = [i for i in self.named_stores if i != pid]
        if self.stores and not self.named_stores:
            await self._answer([])
            await self._set_search(status="completed", progress=100, completed_at=repo.now_iso())
            return
        await self._load_markets()
        if await self.from_cache():
            ranked = await self.write_results()
            for r in ranked[: self.settings.enrich_per_store + 1]:
                prov = self.providers_by_id.get(r.best_offer["provider_id"]) if r.best_offer else None
                if prov:
                    self._start_enrich(r.product, r.best_offer, prov)  # mostly instant cache hits
        else:
            await self.discover()
        if await self._cancelled():
            return
        photo_tasks: set[asyncio.Task] = set()
        if self.device and self.product_ids and self.settings.device_fetch_product_top > 0:
            # the products are reserved here, before the server photo fill picks its own
            plans = await self.device_detail_plans()
            if plans:
                photo_tasks.add(self._track(asyncio.create_task(self.device_details(plans)), self._enrich_tasks))
        # photos for the top cards that have none / only a thumbnail (e.g. search ops that return image: null)
        photo_tasks.add(self._track(asyncio.create_task(self.fill_images(list(self.product_ids))), self._enrich_tasks))
        if self.message_id and self.product_ids:
            prods, offers = await self._products_with_offers(self.product_ids)
            _, offers = ranking.drop_unshippable(prods, offers, self.providers_by_id, self.country)
            n = sum(len(v) for v in offers.values())  # offers that don't ship to the user are not counted
            await writer.set_message(self.message_id, content=f"Comparing {n} offer{'s' if n != 1 else ''}…")

        # Answer as soon as the discover wave is in; details keep arriving live on the cards.
        recover_task = None
        if self._short_queue:  # titles that were only a brand: read the real ones on the phone, then judge them
            recover_task = self._track(asyncio.create_task(self.recover_titles()), self._widen_tasks)
        ranked = await self.write_results()
        if len(ranked) < PHOTO_WAIT_BELOW and self._no_photo and photo_tasks:
            # good matches still lack a photo: their pages are being read now, a thin answer is worse than a short wait
            ranked = await self._wait_for_photos(photo_tasks)
        # fewer than 10 relevant products: a background wave (next pages, more stores, a query variant) keeps
        # writing into this same search for up to `widen_budget_s`
        widen_task = self._start_widen(len(ranked))
        waiting = {t for t in (widen_task, recover_task, *self._snapshot_tasks) if t}
        if waiting and not ranked:
            # nothing relevant yet: never announce "nothing matched" before the wider search had its chance
            if self.message_id:
                text = ("I couldn't read the listings properly, trying again…" if recover_task
                        else "Nothing great yet, looking a bit wider…")
                await writer.set_message(self.message_id, content=text)
            extra = self.phone_wait_s if recover_task else 5
            await asyncio.wait(waiting, timeout=self.settings.widen_budget_s + extra)
            ranked = await self.write_results()
        await self._answer(ranked)
        if self.device and self.settings.price_verify and ranked:  # never before the first answer
            self._track(asyncio.create_task(self.verify_prices(ranked)), self._enrich_tasks)

        pending = {t for t in (*self._enrich_tasks, *self._discover_tasks, *self._widen_tasks,
                              *self._snapshot_tasks) if not t.done()}
        if pending:
            await self._set_search(status="partial")
            await asyncio.wait(pending, timeout=self.settings.hermes_timeout_s + 10)
        if self._bg:
            await asyncio.wait(set(self._bg), timeout=2)
        for t in list(self._widen_tasks):
            t.cancel()
        if self._widen_tasks:
            await asyncio.gather(*self._widen_tasks, return_exceptions=True)
        if self._short_queue:  # listings queued by stragglers after the first recovery pass
            await self.recover_titles()
        if self.device and self.settings.price_verify:  # products the wider search added (bounded by the same cap)
            await self.verify_prices()
        final = await self.write_results()
        if {r.product["id"] for r in final} != self._answered_ids or self._price_changed:
            await self._answer(final)  # stragglers / the wider search changed the cards: counters and text follow

        tokens = await _tokens_used(self.search_id)
        await self._set_search(status="completed", progress=100, completed_at=repo.now_iso())
        await repo.bump_usage(self.user_id, searches=1, tokens=tokens)


async def apply_device_product(item: dict, *, product_id: str, offer_id: str | None,
                               country: str | None = None, skip_price: bool = False,
                               writer: provenance.Writer = SERVER) -> None:
    """A product page read by the phone (already validated) -> price / photos / specs / rating on the catalog.
    The item always has a currency when it has a price (page -> host-native -> canonical requested, see
    device_fetch.finish_currency); a price-less item leaves the offer as it is. `skip_price`: the price was already
    judged by `matching.apply_verified_price` (marketplaces with several SKU prices)."""
    if not skip_price and item.get("price") is not None and offer_id and item.get("currency"):
        await matching.apply_enrichment("price", {k: item.get(k) for k in (
            "price", "original_price", "currency", "currency_source", "in_stock", "delivery_eta")},
            product_id=product_id, offer_id=offer_id, writer=writer)
    if item.get("ships_to_user") is not None:  # the product page's shipping block is the most reliable signal
        await matching.record_shipping(offer_id, country, item["ships_to_user"], item.get("shipping_text"), writer)
    if item.get("images"):
        await matching.apply_enrichment("images", {"images": item["images"]}, product_id=product_id, offer_id=offer_id,
                                        writer=writer)
    specs = {k: item.get(k) for k in ("brand", "model", "gtin", "description", "specs") if item.get(k)}
    if specs:
        await matching.apply_enrichment("specs", specs, product_id=product_id, offer_id=offer_id, writer=writer)
    if item.get("rating") is not None:
        await matching.apply_enrichment("reviews", {"rating": item["rating"], "review_count": item.get("review_count")},
                                        product_id=product_id, offer_id=offer_id, writer=writer)


async def _tokens_used(search_id: str) -> int:
    rows = await db.select("agent_tasks", columns="tokens_used", filters={"search_id": eq(search_id)})
    return sum(r["tokens_used"] or 0 for r in rows)


async def run_search(search_id: str, assistant_message_id: str | None = None) -> None:
    search = await db.select_one("searches", filters={"id": eq(search_id)})
    if not search or search["status"] in ("completed", "cancelled"):
        return
    try:
        profile = await repo.get_profile(search["user_id"])
        providers = await repo.providers()
        await SearchRun(search, profile, providers, assistant_message_id).run()
    except Exception as e:
        log.exception("search %s failed", search_id)
        await db.update("searches", {"status": "failed", "error": str(e)[:1000], "completed_at": repo.now_iso()},
                        {"id": eq(search_id)})
        if assistant_message_id:
            await writer.set_message(assistant_message_id, status="error",
                                     content="Sorry, something went wrong while searching. Please try again.")
        raise
