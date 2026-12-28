import json
import os
from functools import lru_cache
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


def _address(url: str) -> tuple[str, int] | None:
    """(host, port) of a service URL, one spelling for every name of this machine. None = not readable."""
    try:
        u = urlsplit(url.strip())
        host, port = (u.hostname or "").rstrip("."), u.port or {"http": 80, "https": 443}[u.scheme]
    except (ValueError, KeyError):
        return None
    if host in ("localhost", "0.0.0.0", "::1", "::") or host.startswith(("127.", "::ffff:127.")):
        host = "localhost"
    return (host, port) if host else None


class Settings(BaseSettings):
    # APP_ENV_FILE="" disables .env loading (tests)
    model_config = SettingsConfigDict(env_file=os.environ.get("APP_ENV_FILE", ".env") or None,
                                      env_file_encoding="utf-8", extra="ignore")

    # App
    environment: Literal["development", "staging", "production"] = "development"
    cors_origins: Annotated[list[str], NoDecode] = Field(default_factory=list)
    inline_worker: bool = True

    # Supabase
    supabase_url: str = ""
    supabase_service_role_key: str = ""
    supabase_jwt_secret: str = ""
    supabase_jwt_audience: str = "authenticated"

    # Sign in with Apple, used to cancel the Apple login when an account is deleted. The key is a secret.
    apple_team_id: str = ""
    apple_key_id: str = ""
    apple_private_key: str = ""
    apple_client_id: str = "com.noblemanexpo.shopout"

    # Queue
    redis_url: str = ""

    # LLM (OpenAI-compatible)
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    # no LLM_* given: the chat brain is Hermes itself (its OpenAI-compatible /v1/chat/completions, the owner's
    # subscription behind it). LLM_VIA_HERMES=false turns that off.
    llm_via_hermes: bool = True
    llm_timeout_s: float = 20.0
    # None = auto: temperature is left out for Claude models / api.anthropic.com (they reject temperature < 1)
    llm_omit_temperature: bool | None = None
    # extra JSON merged into every request body / extra headers (e.g. {"anthropic-workspace-id": "..."},
    # OpenRouter's {"HTTP-Referer": "...", "X-Title": "..."})
    llm_extra_body: Annotated[dict, NoDecode] = Field(default_factory=dict)
    llm_extra_headers: Annotated[dict, NoDecode] = Field(default_factory=dict)

    # Hermes
    hermes_mode: Literal["off", "mock", "http"] = "mock"
    hermes_url: str = "http://127.0.0.1:8642"
    hermes_api_key: str = ""
    hermes_model: str = "hermes-agent"
    hermes_max_concurrency: int = 8
    hermes_timeout_s: float = 45.0
    # Photo search (app/core/photo_search.py): one Hermes call says which product a photo shows. A photo is untrusted
    # and Hermes has tools, so it only works with a second Hermes profile without tools: its own address and its own key
    image_search: bool = False
    image_search_allow_tools: bool = False  # photos may go to the main Hermes, which has tools
    hermes_vision_url: str = ""  # must be another address (host or port) than HERMES_URL
    hermes_vision_api_key: str = ""  # never HERMES_API_KEY
    hermes_vision_model: str = ""  # empty = HERMES_MODEL
    image_search_timeout_s: float = 60.0
    image_search_per_day: int = 20  # photos per user in 24 h (counted in the API process)
    image_search_total_per_day: int = 500  # photos of all users together in 24 h
    # One-time setup (see app/setup.py): where Hermes creates the project folder on its server
    agent_workspace_dir: str = "~/ai-shop-assistant"
    api_anything_repo: str = "https://github.com/goodnight000/api-anything"
    setup_timeout_s: float = 1200.0

    # api-anything
    api_anything_url: str = ""
    api_anything_token: str = ""

    # Proxy
    proxy_url_template: str = ""

    # Push
    expo_access_token: str = ""

    # Admin endpoints (/v1/admin/*) require header X-Admin-Key. Empty = admin endpoints disabled.
    admin_api_key: str = ""

    # Limits
    free_searches_per_day: int = 20
    free_max_schedules: int = 3
    # re-price tracked products every 15 min and send price alerts (may use Hermes tokens)
    price_tracking: bool = False

    # Public product feed (app/core/storefront.py, no login)
    public_rate_per_minute: int = 120  # per client address; phone networks put many users behind one address
    public_max_age_days: int = 14  # an offer whose price was read longer ago is not shown
    # what users' phones read is public only for accounts at least this old, and only so many offers per account
    public_min_account_days: int = 7
    public_max_offers_per_day: int = 300
    public_max_offers_per_account: int = 1000  # of the at most 5000 offers in the public list

    # Research tuning
    max_providers_per_search: int = 5
    # hard cap on the products one search returns (app/core/ranking.MAX_RESULTS caps it at 10)
    top_k_products: int = 10
    discover_timeout_s: float = 8.0
    enrich_timeout_s: float = 10.0
    search_deadline_s: float = 15.0
    discover_grace_s: float = 10.0  # after the first store answers, wait this long for the others
    enrich_per_store: int = 2  # details (photos/specs/reviews/price) start for each store's first N products
    # Progressive widening: after the first answer, a background second wave keeps filling the SAME search
    # (result pages 2 of stores that returned many raw items but few relevant ones, more stores of the country's
    # market list, one query-variant retry) until 10 relevant products exist or this budget (seconds after the
    # first answer) ends. 0 = off.
    widen_budget_s: float = 15.0
    widen_extra_stores: int = 4  # stores beyond max_providers_per_search the wave may add
    widen_page_stores: int = 4  # stores whose next result page is fetched
    widen_min_raw_items: int = 6  # a store "returned many" when it gave at least this many raw items
    widen_variant_stores: int = 2  # stores that retry with a query variant
    # Price verification: marketplaces with several prices per product (SKU / colour / bundle: AliExpress, Alibaba,
    # Temu, Shein, Banggood + any store whose market is a generic "marketplace") show one price on the search card and
    # another on the product page. After the first answer the phone reads the product page of the top results from
    # these stores (<= price_verify_max, price_verify_parallel at a time, price_verify_budget_s in total) and the price
    # the PAGE shows (what the user sees when opening it) replaces a listing price that differs by more than
    # price_verify_tolerance (after fx). The old value is kept in offers.meta.price_listing.
    price_verify: bool = True
    price_verify_stores: str = "aliexpress,alibaba,temu,shein,banggood"  # provider ids / domain roots
    price_verify_marketplaces: bool = True  # also every store whose market notes say "marketplace" (not Amazon / eBay)
    price_verify_max: int = 10
    price_verify_parallel: int = 3
    price_verify_tolerance: float = 0.25
    price_verify_budget_s: float = 30.0
    # split: one parallel agent task per field (fastest, more tokens) | combined: one task per product page
    enrich_mode: Literal["split", "combined"] = "split"
    global_concurrency: int = 64
    per_provider_concurrency: int = 6
    search_cache_hours: int = 6
    # Product photos: after discover, the top N products with < 3 images get their gallery from the offer pages
    # (cheap direct page fetch / phone only by default. `images_hermes_below` > 0 also lets Hermes look when a
    # product has fewer images than that, max `images_hermes_concurrency` at a time; ~50k tokens each)
    images_fill_top: int = 6  # Hermes (agent) images tasks only for the top N; the direct fetch covers every result
    images_direct_concurrency: int = 6
    images_direct_max: int = 40
    images_direct_fetch: bool = True
    images_hermes_below: int = 0
    images_hermes_concurrency: int = 2

    # Smart browsing (docs/smart-browsing.md in the Expo repo): the user's own phone loads store pages for the
    # user's own searches. Off globally with DEVICE_FETCH=false; per user it needs profiles.device_fetch_enabled.
    device_fetch: bool = True
    device_fetch_online_s: float = 45.0  # device counts as online when its last heartbeat is this recent
    # a store the user named may be slow (the app gives a page up to 28 s, plus the wait for a free place)
    device_fetch_wait_slow_s: float = 40.0
    device_fetch_wait_s: float = 20.0  # how long a search waits for the phone's results before falling back
    device_fetch_poll_s: float = 0.5  # DB polling interval while waiting (the result arrives in the API process)
    device_fetch_job_ttl_s: int = 60  # search / product jobs expire after this (test jobs: 3x)
    device_fetch_product_top: int = 6  # product-page jobs for the top N ranked products missing photos / specs
    device_fetch_max_items: int = 60
    # stores that get a search job (0 = max_providers_per_search)
    device_fetch_search_stores: int = 0
    # how many jobs the app may run at once (reported in the heartbeat response; the app caps itself too)
    device_fetch_max_concurrent: int = 3
    # claims per job: an `interrupted` / timed-out job goes back to the queue until this many, then the server
    device_fetch_max_attempts: int = 2
    # resident-proxy mode: photos / specs / price of the top products come from the phone, the server's own page
    # fetch (page_images / Hermes) is only the fallback for products the phone could not deliver
    device_fetch_images_first: bool = True
    # optional UA for the WebView (empty: the app keeps its own real phone UA - a wrong one changes the layout)
    device_fetch_user_agent: str = ""

    # Shopify Global Catalog (app/core/executors/shopify_catalog.py): products of many Shopify shops, one call per
    # search. Works without a key, but Shopify says calls without a key are not for production: off by default
    shopify_catalog: bool = False
    shopify_catalog_timeout_s: float = 6.0

    # Self-learning store markets (app/core/markets.py, app/agent/onboard.py, README "Self-learning store markets")
    markets_enabled: bool = True  # false = always use the static regions table
    markets_explore: bool = True  # one candidate store per search is probed (never shown) to learn its health
    onboard_countries: bool = True  # first search from a country queues a background onboarding run
    onboard_max_stores_per_run: int = 12  # Hermes learn/test runs per onboarding run (the rest resumes later)
    onboard_daily_token_budget: int = 300_000  # GLOBAL Hermes tokens per rolling 24 h (all countries, all runs)
    onboard_max_tokens_per_run: int = 150_000  # one onboarding run never spends more than this
    onboard_scout_estimate_tokens: int = 40_000  # reserved before a store-discovery (scout) call
    onboard_call_estimate_tokens: int = 60_000  # reserved before every learn / test call
    # page snapshot fallback (app/core/page_cards.py): the phone loaded a store page nobody can read -> one small Hermes
    # call, at most once per search, per user per day, per store per week (more to confirm a rule) and this often per
    # day. Only for the shops of app/agent/known_stores.py. Hermes has tools and the page is untrusted, so no word of
    # the page is sent: only placeholders, text lengths and prices. The free reading needs no call.
    snapshot_hermes: bool = False
    snapshot_max_per_day: int = 4
    # a learned reading rule is shared with a country only after the pages of this many different users gave the same
    # rule (at least 2). Accounts younger than this many days, or of unknown age, make no paid call and can not confirm
    # or remove a rule; the free reading and shared rules work for them as for everybody
    snapshot_rule_users: int = 3
    snapshot_rule_min_account_days: int = 7
    snapshot_estimate_tokens: int = 30_000
    onboard_probe_min_ok: int = 3  # relevant results (over canned queries) before a probed store is promoted
    onboard_dead_after_errors: int = 3  # ConnectError / DNS failures in a row before a store is `dead`
    store_wait_active_s: float = 20.0  # search: max wait for an active store (see markets.store_wait_budget)
    store_wait_unproven_s: float = 6.0  # search: max wait for a degraded / unproven store
    onboard_seed_fallback: bool = True  # Hermes failed / returned nothing: add the built-in known stores as candidates
    onboard_retry_hours: str = "1,6,24"  # retry delay after the 1st, 2nd, 3rd+ failed onboarding run
    onboard_concurrency: int = 2  # stores set up in parallel during onboarding (1-2)
    onboard_max_attempts: int = 3  # failed onboarding runs of a country before it is left alone
    onboard_max_stores_listed: int = 25  # stores Hermes is asked to list per country
    provider_docs_enabled: bool = True  # per-store docs for agents (app/core/provider_docs.py, table provider_docs)
    markets_tick_batch: int = 6  # due markets re-checked per markets_tick run

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_origins(cls, v: object) -> object:
        if isinstance(v, str):
            return [o.strip() for o in v.split(",") if o.strip()]
        return v

    @field_validator("llm_omit_temperature", mode="before")
    @classmethod
    def _empty_is_auto(cls, v: object) -> object:
        return None if isinstance(v, str) and not v.strip() else v

    @field_validator("llm_extra_body", "llm_extra_headers", mode="before")
    @classmethod
    def _json_dict(cls, v: object) -> object:
        if v is None or (isinstance(v, str) and not v.strip()):
            return {}
        return json.loads(v) if isinstance(v, str) else v

    @model_validator(mode="after")
    def _llm_from_hermes(self) -> "Settings":
        if (self.llm_via_hermes and not self.llm_base_url and self.hermes_mode == "http" and self.hermes_url
                and self.hermes_api_key):
            self.llm_base_url = self.hermes_url.rstrip("/") + "/v1"
            self.llm_api_key = self.llm_api_key or self.hermes_api_key
            self.llm_model = self.llm_model or self.hermes_model
        return self

    @property
    def llm_enabled(self) -> bool:
        return bool(self.llm_base_url and self.llm_model)

    @property
    def llm_is_hermes(self) -> bool:
        """The chat model is the Hermes agent (it has tools), set by the default above or by hand in LLM_BASE_URL.
        Text from shop pages or phones (titles, brands, specs, reviews ...) must then never be sent to it."""
        if not self.llm_enabled:
            return False
        return (_address(self.llm_base_url) in (None, _address(self.hermes_url))
                or bool(self.hermes_api_key and self.llm_api_key == self.hermes_api_key)
                or self.llm_model == self.hermes_model)

    @property
    def vision_endpoint(self) -> tuple[str, str, str]:
        """(url, key, model) of the Hermes that looks at photos."""
        if self.image_search_allow_tools and not self.hermes_vision_url:
            return self.hermes_url, self.hermes_api_key, self.hermes_vision_model or self.hermes_model
        return self.hermes_vision_url, self.hermes_vision_api_key, self.hermes_vision_model or self.hermes_model

    @property
    def image_search_enabled(self) -> bool:
        """On with a separate vision Hermes (the main one has tools, and its key is never sent anywhere else), or when
        the owner accepts in IMAGE_SEARCH_ALLOW_TOOLS that photos go to the main Hermes."""
        if self.image_search and self.image_search_allow_tools and not self.hermes_vision_url:
            return bool(self.hermes_url and self.hermes_api_key)
        address, key = _address(self.hermes_vision_url), self.hermes_vision_api_key
        return bool(self.image_search and address and address != _address(self.hermes_url)
                    and key and key != self.hermes_api_key)

    @property
    def api_anything_enabled(self) -> bool:
        return bool(self.api_anything_url)


@lru_cache
def get_settings() -> Settings:
    return Settings()
