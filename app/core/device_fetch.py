"""Smart browsing: the user's own phone loads store pages for THAT user's searches (opt-in, disclosed).

Contract with the app: `docs/smart-browsing.md` in the Expo repo; DB: `device_fetch_jobs` +
`profiles.device_fetch_*` / `device_seen_at` (migration 20261218000000_device_fetch.sql).

  - `device_available(profile)`: feature on for the user and a heartbeat within `device_fetch_online_s`.
  - `build_job(provider, profile, kind, query=/url=)`: the page localized for the user (marketplace domain,
    language, canonical store currency - never the user's) + locale cookies + request headers (`Accept-Language`)
    + the extractor id inside
    `app/device/extractor.js`. None when the store has no device support or isn't meant for the user's country
    (Walmart / Best Buy: US only, ...).
  - `plan_search(...)`: which stores a search uses when the phone is online (server-blocked stores become usable)
    and one job per store page (stores that resolve to the same marketplace page are loaded once).
  - `validate_result(job, body)`: everything the phone posts is checked (host of the store family, https images,
    sane prices, <= 60 items, html fallback parsed server-side) before it touches the shared catalog.
    Currency chain for a price the page did not label: page-level currency -> host-native currency of the store
    site (`currency_source` host) -> the canonical currency the job REQUESTED (`requested`; deterministic per
    store, never the user's). Only when all fail the listing is kept with `price: null`.
    `page_currency` is what the store really served and only ever comes from page signals.
  - `retry_values(job, values, ttl_s)`: a job the app could not finish (`interrupted`: backgrounded mid-load) or
    that timed out goes back to `queued` with a fresh `expires_at` (up to `device_fetch_max_attempts` claims),
    instead of failing right away; after that the search falls back to the server executors.
  - results travel from the API process (POST /v1/device/jobs/{id}/result) to the worker (the search run) through
    Redis when REDIS_URL is set, else in memory (inline mode: API and searches share one process). The worker
    notices finished jobs by polling `device_fetch_jobs` (`JobWaiter`, one query per search every 0.5 s).

Per-store URL / cookie rules (best effort, not verified against every live store; the app's "Test smart browsing"
screen shows what each store really served):
  - Amazon family: the site comes from regions.amazon_host (store tiers: own marketplace, else the GLOBAL
    amazon.com for the `amazon_com` store and the nearest AFFINITY family's site for a regional store: Morocco
    gets amazon.com AND amazon.fr, a German user amazon.de only). Search
    `https://www.<host>/s?k=<q>&language=<ll_CC>`, product `https://www.<host>/dp/<ASIN>?language=<ll_CC>`.
    Cookies on `.<host>`: `i18n-prefs=<CUR>` (Amazon Currency Converter display currency) and `lc-<site>=<ll_CC>`.
    `language` falls back to the marketplace's own language when it doesn't offer the user's.
  - AliExpress: `https://www.aliexpress.com/w/wholesale-<q-dashed>.html?SearchText=<q>`, cookies on
    `.aliexpress.com`: `aep_usuc_f=site=<site>&c_tp=<CUR>&region=<CC>&b_locale=<ll_CC>`, `intl_locale=<ll_CC>`.
  - eBay: regions.ebay_host: the country's own site (US ebay.com, DE ebay.de, AT ebay.at, ...), else the GLOBAL
    ebay.com (Morocco), a regional store (`ebay_fr`, provider country set) the affinity family's site.
    `/sch/i.html?_nkw=<q>`; prices in the site currency (eBay converts foreign listings itself).
  - Google Shopping: `https://www.google.com/search?tbm=shop&q=<q>&hl=<ll>&gl=<cc>`.
  - Walmart / Best Buy: US users only (`intl=nosplash` + `intl_splash=false` cookie skip Best Buy's country page).
  - MediaMarkt: DE -> mediamarkt.de, AT -> mediamarkt.at. OTTO: DE only.
  - Nike (`nike.com/<cc>/w?q=`), Steam (`cc=` + `l=` params), Craigslist (US / CA): generic / own extractors.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, quote, quote_plus, urljoin, urlparse

from app.agent.safe_text import safe_url
from app.config import get_settings
from app.core import fx, relevance
from app.core.executors.page_images import _meta_images, ld_json_blocks, meta_values, normalize
from app.core.links import _ALI_ID, _ASIN
from app.core.local_query import localize
from app.core.regions import (
    EUROZONE,
    STORE_CURRENCY,
    amazon_host,
    amazon_hosts,
    cc,
    ebay_host,
    pick_providers,
    shopping_region,
    store_currency,
    store_home,
)
from app.core.schemas import clean_images, clean_title, parse_count, parse_currency, parse_price, parse_rating
from app.db import repo
from app.db.postgrest import db, in_

log = logging.getLogger(__name__)

MAX_HTML = 1_500_000
TERMINAL = ("done", "failed", "expired")

# ----------------------------------------------------------------------------------------------- language
COUNTRY_LANG = {
    "MA": "fr", "DZ": "fr", "TN": "fr", "FR": "fr", "BE": "fr", "LU": "fr", "MC": "fr", "SN": "fr", "CI": "fr",
    "DE": "de", "AT": "de", "CH": "de", "LI": "de",
    "ES": "es", "MX": "es", "AR": "es", "CO": "es", "CL": "es", "PE": "es",
    "IT": "it", "PT": "pt", "BR": "pt", "NL": "nl", "PL": "pl", "SE": "sv", "TR": "tr", "JP": "ja", "KR": "ko",
    "CN": "zh", "RU": "ru",
    "AE": "ar", "SA": "ar", "EG": "ar", "QA": "ar", "KW": "ar", "BH": "ar", "OM": "ar", "JO": "ar", "LB": "ar",
    "US": "en", "GB": "en", "IE": "en", "CA": "en", "AU": "en", "NZ": "en", "IN": "en", "SG": "en", "ZA": "en",
}
LOCALE_TAG = {"en": "en_US", "fr": "fr_FR", "de": "de_DE", "es": "es_ES", "it": "it_IT", "pt": "pt_PT",
              "nl": "nl_NL", "pl": "pl_PL", "sv": "sv_SE", "tr": "tr_TR", "ja": "ja_JP", "ko": "ko_KR",
              "zh": "zh_CN", "ru": "ru_RU", "ar": "ar_AE"}
EXTRA_CURRENCY = {"DZ": "DZD", "TN": "TND", "EG": "EGP", "QA": "QAR", "KW": "KWD", "NZ": "NZD", "SG": "SGD",
                  "ZA": "ZAR", "KR": "KRW", "CN": "CNY", "NO": "NOK", "DK": "DKK"}


def user_language(profile: dict) -> str:
    """profiles.locale when the user set one (the column defaults to 'en'), else the country's main language."""
    loc = str(profile.get("locale") or "").strip().lower().replace("-", "_")[:2]
    if loc and loc != "en":
        return loc
    return COUNTRY_LANG.get(cc(profile.get("country")), "en")


def user_country(profile: dict) -> str | None:
    return shopping_region(profile.get("country"), profile.get("currency")) or None


def country_currency(country: str | None) -> str | None:
    c = cc(country)
    return STORE_CURRENCY.get(c) or EXTRA_CURRENCY.get(c) or ("EUR" if c in EUROZONE else None)


def device_available(profile: dict | None) -> bool:
    s = get_settings()
    if not s.device_fetch or not profile or not profile.get("device_fetch_enabled"):
        return False
    seen = repo._parse_ts(profile.get("device_seen_at"))
    return bool(seen and (datetime.now(UTC) - seen).total_seconds() <= s.device_fetch_online_s)


# ----------------------------------------------------------------------------------------------- store families
FAMILY_BY_ID = {
    "amazon_de": "amazon", "amazon_com": "amazon", "amazon_ca": "amazon", "amazon_in": "amazon",
    "aliexpress": "aliexpress", "ebay": "ebay", "google_shopping": "google", "walmart": "walmart",
    "bestbuy": "bestbuy", "mediamarkt_de": "mediamarkt", "otto_de": "otto", "nike": "nike",
    "store_steampowered": "steam", "craigslist_org": "craigslist",
}
FAMILY_HOST = {  # host pattern per family (final URL / item URL checks)
    "amazon": re.compile(r"(^|\.)amazon\.(com|ca|de|fr|es|it|nl|pl|se|in|ae|sa|eg|sg|co\.uk|co\.jp|com\.(be|mx|br|"
                         r"tr|au))$"),
    "aliexpress": re.compile(r"(^|\.)aliexpress\.(com|us|ru)$"),
    "ebay": re.compile(r"(^|\.)ebay\.(com|de|fr|es|it|nl|at|ch|ie|pl|ca|be|co\.uk|com\.au|com\.sg|com\.hk|"
                       r"com\.my|ph)$"),
    "google": re.compile(r"(^|\.)google\.(com|[a-z]{2}|co\.[a-z]{2}|com\.[a-z]{2})$"),
    "walmart": re.compile(r"(^|\.)walmart\.com$"),
    "bestbuy": re.compile(r"(^|\.)bestbuy\.com$"),
    "mediamarkt": re.compile(r"(^|\.)mediamarkt\.(de|at)$"),
    "otto": re.compile(r"(^|\.)otto\.de$"),
    "nike": re.compile(r"(^|\.)nike\.com$"),
    "steam": re.compile(r"(^|\.)steampowered\.com$"),
    "craigslist": re.compile(r"(^|\.)craigslist\.org$"),
}
# extractor ids in app/device/extractor.js (anything else -> generic / generic product)
SEARCH_EXTRACTOR = {"amazon": "amazon_search", "aliexpress": "aliexpress_search", "ebay": "ebay_search",
                    "google": "google_shopping", "walmart": "walmart_search", "bestbuy": "bestbuy_search",
                    "mediamarkt": "mediamarkt_search", "otto": "otto_search", "nike": "generic",
                    "steam": "steam_search", "craigslist": "generic", "generic": "generic"}


# Store families whose search page has a dedicated extractor in app/device/extractor.js (family -> extractor id).
# Stores of the onboarding are `generic` jobs; the host picks the best extractor for them (`extractor_for_host`),
# and the generic extractor itself recognises Magento / PrestaShop / WooCommerce / Shopify / Jumia markup anyway.
STORE_EXTRACTORS = {"jumia": "jumia_search", "avito": "avito_search", "decathlon": "decathlon_search",
                    "sephora": "sephora_search", "zara": "zara_search", "magento": "magento_search",
                    "noon": "noon_search", "prestashop": "prestashop_search", "shopify": "shopify_search",
                    "woocommerce": "woocommerce_search"}
STORE_HOSTS: tuple[tuple[str, re.Pattern], ...] = (
    ("jumia", re.compile(r"(^|\.)jumia\.[a-z.]+$")),
    ("avito", re.compile(r"(^|\.)avito\.ma$")),
    ("noon", re.compile(r"(^|\.)noon\.com$")),
    ("decathlon", re.compile(r"(^|\.)decathlon\.[a-z.]+$")),
    ("sephora", re.compile(r"(^|\.)sephora\.[a-z.]+$")),
    ("zara", re.compile(r"(^|\.)zara\.com$")),
    ("magento", re.compile(r"(^|\.)(electroplanet\.ma|kitea\.com|bricoma\.ma|marjane\.ma|hmall\.ma|jarir\.com|"
                           r"xcite\.com|2b\.com\.eg|mytek\.tn|incredible\.co\.za|harveynorman\.ie)$")),
    ("prestashop", re.compile(r"(^|\.)(tunisianet\.com\.tn|ultrapc\.ma)$")),
)


def store_family(host: str | None) -> str | None:
    """The platform / store family of a host with a dedicated phone extractor (jumia, magento, avito ...), else None."""
    h = _bare(host)
    return next((fam for fam, rx in STORE_HOSTS if rx.search(h)), None)


def extractor_for_host(host: str | None) -> str:
    """Extractor id for a store host: its family extractor, else the generic one (which detects platforms itself)."""
    return STORE_EXTRACTORS.get(store_family(host) or "", "generic")


def family_of(provider: dict | None) -> str | None:
    p = provider or {}
    fam = FAMILY_BY_ID.get(str(p.get("id") or ""))
    if fam:
        return fam
    dom = str(p.get("domain") or "").lower().removeprefix("www.")
    # stores found by the country onboarding have no dedicated extractor: the generic one reads their search page
    return family_of_host(dom) or ("generic" if p.get("search_url_template") else None)


def family_of_host(host: str | None) -> str | None:
    h = (host or "").lower().strip(".")
    for fam, rx in FAMILY_HOST.items():
        if rx.search(h):
            return fam
    return None


def host_matches(host: str | None, allowed_host: str) -> bool:
    """`host` is `allowed_host` (or a subdomain of it) or a site of the same store family."""
    h = (host or "").lower().strip(".")
    a = (allowed_host or "").lower().strip(".").removeprefix("www.")
    if not h or not a:
        return False
    if h == a or h.endswith("." + a):
        return True
    fam = family_of_host(a)
    return fam is not None and family_of_host(h) == fam


def supported(provider: dict) -> bool:
    return family_of(provider) is not None


def server_blocked(provider: dict) -> bool:
    return provider.get("setup_status") in ("blocked", "failed")


# ----------------------------------------------------------------------------------------------- URL builders
AMAZON_LANGS = {  # first = the marketplace's own language
    "amazon.com": ["en_US", "es_US", "de_DE", "pt_BR", "zh_CN", "ko_KR", "he_IL", "ar_AE"],
    "amazon.ca": ["en_CA", "fr_CA"],
    "amazon.co.uk": ["en_GB"],
    "amazon.de": ["de_DE", "en_GB", "nl_NL", "pl_PL", "tr_TR", "cs_CZ", "da_DK"],
    "amazon.fr": ["fr_FR", "en_GB"],
    "amazon.es": ["es_ES", "pt_PT", "en_GB"],
    "amazon.it": ["it_IT", "en_GB"],
    "amazon.nl": ["nl_NL", "en_GB"],
    "amazon.com.be": ["fr_BE", "nl_BE", "en_GB"],
    "amazon.pl": ["pl_PL"],
    "amazon.se": ["sv_SE", "en_GB"],
    "amazon.com.tr": ["tr_TR"],
    "amazon.in": ["en_IN", "hi_IN", "ta_IN", "te_IN", "kn_IN", "ml_IN", "bn_IN", "mr_IN"],
    "amazon.ae": ["en_AE", "ar_AE"],
    "amazon.sa": ["ar_AE", "en_AE"],
    "amazon.eg": ["ar_AE", "en_AE"],
    "amazon.co.jp": ["ja_JP", "en_US", "zh_CN"],
    "amazon.com.mx": ["es_MX"],
    "amazon.com.br": ["pt_BR"],
    "amazon.com.au": ["en_AU"],
    "amazon.sg": ["en_SG"],
}
AMAZON_LANG_COOKIE = {"amazon.com": "lc-main", "amazon.co.uk": "lc-acbuk", "amazon.de": "lc-acbde",
                      "amazon.fr": "lc-acbfr", "amazon.es": "lc-acbes", "amazon.it": "lc-acbit",
                      "amazon.ca": "lc-acbca", "amazon.in": "lc-acbin", "amazon.ae": "lc-acbae",
                      "amazon.sa": "lc-acbsa", "amazon.eg": "lc-acbeg", "amazon.nl": "lc-acbnl",
                      "amazon.com.be": "lc-acbbe", "amazon.co.jp": "lc-acbjp"}
ALI_SITE = {"en": "glo", "fr": "fra", "de": "deu", "es": "esp", "it": "ita", "pt": "bra", "ru": "rus", "nl": "nld",
            "ar": "ara", "tr": "tur", "ja": "jpn", "ko": "kor", "pl": "pol", "he": "isr"}
ALI_LOCALE = {"en": "en_US", "fr": "fr_FR", "de": "de_DE", "es": "es_ES", "it": "it_IT", "pt": "pt_BR",
              "ru": "ru_RU", "nl": "nl_NL", "ar": "ar_MA", "tr": "tr_TR", "ja": "ja_JP", "ko": "ko_KR",
              "pl": "pl_PL", "he": "he_IL"}
EBAY_LOCALE = {"ebay.com": ("en", "USD"), "ebay.co.uk": ("en", "GBP"), "ebay.ie": ("en", "EUR"),
               "ebay.de": ("de", "EUR"), "ebay.at": ("de", "EUR"), "ebay.ch": ("de", "CHF"),
               "ebay.fr": ("fr", "EUR"), "ebay.es": ("es", "EUR"), "ebay.it": ("it", "EUR"),
               "ebay.nl": ("nl", "EUR"), "ebay.pl": ("pl", "PLN"), "ebay.ca": ("en", "CAD"),
               "ebay.com.au": ("en", "AUD"), "ebay.com.sg": ("en", "SGD"), "ebay.be": ("fr", "EUR")}
NIKE_PATH = {"US": ("", "en", "USD"), "GB": ("gb", "en", "GBP"), "FR": ("fr", "fr", "EUR"),
             "DE": ("de", "de", "EUR"), "AT": ("at", "de", "EUR"), "ES": ("es", "es", "EUR"),
             "IT": ("it", "it", "EUR"), "NL": ("nl", "nl", "EUR"), "BE": ("be", "fr", "EUR"),
             "CA": ("ca", "en", "CAD"), "AU": ("au", "en", "AUD"), "IN": ("in", "en", "INR"),
             "AE": ("ae", "en", "AED"), "SA": ("sa", "en", "SAR"), "MA": ("ma", "fr", "MAD"),
             "EG": ("eg", "en", "EGP"), "JP": ("jp", "ja", "JPY")}
STEAM_LANG = {"fr": "french", "de": "german", "es": "spanish", "it": "italian", "pt": "portuguese",
              "ar": "arabic", "en": "english", "nl": "dutch", "pl": "polish", "tr": "turkish", "ja": "japanese",
              "ko": "koreana", "ru": "russian", "sv": "swedish", "zh": "schinese"}
STEAM_CURRENCY = {"US": "USD", "GB": "GBP", "CA": "CAD", "AU": "AUD", "IN": "INR", "JP": "JPY", "PL": "PLN",
                  "AE": "AED", "SA": "SAR", "BR": "BRL", "MX": "MXN", "CH": "CHF", "NO": "NOK", "KR": "KRW"}


# Canonical (deterministic) currency per store: what a job ASKS the store for and what its prices are read as when
# the page says nothing. NEVER the user's currency (MAD / DZD / ... are exotic for these stores and come back as
# unreadable text); the user's currency is applied afterwards by fx, for display, ranking and budgets.
AMAZON_NATIVE = {"amazon.com": "USD", "amazon.co.uk": "GBP", "amazon.de": "EUR", "amazon.fr": "EUR",
                 "amazon.it": "EUR", "amazon.es": "EUR", "amazon.nl": "EUR", "amazon.com.be": "EUR",
                 "amazon.ca": "CAD", "amazon.in": "INR", "amazon.ae": "AED", "amazon.sa": "SAR",
                 "amazon.eg": "EGP", "amazon.com.tr": "TRY", "amazon.co.jp": "JPY", "amazon.com.au": "AUD",
                 "amazon.com.mx": "MXN", "amazon.com.br": "BRL", "amazon.sg": "SGD", "amazon.pl": "PLN",
                 "amazon.se": "SEK"}
ALI_CURRENCY = "USD"  # AliExpress honours `c_tp`; USD is readable everywhere and in the static fx table
# families whose job currency is a certain native currency (a single-currency site), so it is a safe fallback for a
# price the page did not label. NOT amazon / ebay / aliexpress: they may ignore the currency cookie (Amazon i18n-prefs,
# AliExpress c_tp serve a Moroccan phone DH / MAD whatever we ask), so "the currency we requested" would label a MAD
# number USD (production: 41.76 MAD shown as 37.49 USD = 385 MAD). amazon / ebay keep the HOST-native fallback
# (amazon.fr -> EUR), AliExpress none at all (STRICT_CURRENCY_FAMILIES). Google Shopping and the generic extractor
# only EXPECT a currency: no guessing for them either.
REQUESTED_FALLBACK = {"walmart", "bestbuy", "mediamarkt", "otto", "nike", "steam", "craigslist"}
# multi-currency marketplaces that serve the visitor's own currency whatever the job asked: a price without a
# readable currency of its own is kept UNPRICED (the product page is read for it instead), never guessed
STRICT_CURRENCY_FAMILIES = {"aliexpress"}


def _bare(host: str | None) -> str:
    return (host or "").lower().strip(".").removeprefix("www.")


def host_currency(host: str | None) -> str | None:
    """The one currency a single-currency store site prices in (amazon.fr -> EUR, ebay.co.uk -> GBP ...);
    None for hosts that serve several currencies (aliexpress, google, generic stores)."""
    h = _bare(host)
    fam = family_of_host(h)
    if fam == "amazon":
        for k, cur in AMAZON_NATIVE.items():
            if h == k or h.endswith("." + k):
                return cur
    if fam == "ebay":
        for k, (_, cur) in EBAY_LOCALE.items():
            if h == k or h.endswith("." + k):
                return cur
    if fam in ("walmart", "bestbuy"):
        return "USD"
    if fam in ("mediamarkt", "otto"):
        return "EUR"
    return None


def canonical_currency(fam: str, host: str | None, provider: dict | None, country: str | None) -> str:
    """The currency a job for this store asks for / expects (see the table above). Never the user's."""
    if fam == "aliexpress":
        return ALI_CURRENCY
    if fam in ("amazon", "ebay", "walmart", "bestbuy", "mediamarkt", "otto"):
        return host_currency(host) or "USD"
    if fam == "nike":
        return NIKE_PATH.get(cc(country), ("", "en", "USD"))[2]
    if fam == "steam":
        c = cc(country) or "US"
        return STEAM_CURRENCY.get(c) or ("EUR" if c in EUROZONE else "USD")
    if fam == "craigslist":
        return "CAD" if cc(country) == "CA" else "USD"
    if fam == "google":
        c = cc(country) or "US"
        return "EUR" if c in GOOGLE_FOREIGN_CURRENCY else (country_currency(country) or "USD")
    return store_currency(provider) or country_currency(country) or "USD"


# AliExpress site codes per country (the `site` part of aep_usuc_f). Countries without their own AliExpress site
# (Morocco, Algeria, Tunisia, ...) use the global site with `region=<CC>` + `b_locale` + `c_tp` - claiming
# `site=fra` for a Moroccan shopper is what makes AliExpress serve French prices instead of local ones.
ALI_SITE_BY_COUNTRY = {"FR": "fra", "ES": "esp", "IT": "ita", "DE": "deu", "AT": "deu", "NL": "nld", "PL": "pol",
                       "BR": "bra", "RU": "rus", "US": "usa", "IL": "isr", "TR": "tur", "JP": "jpn", "KR": "kor"}
# Amazon's "deliver to" country cookie (value `"<token>:<CC>"`); the token is opaque, only the country matters.
AMAZON_CDN_COOKIE = "sp-cdn"
# Google Shopping only serves some countries' own currency; for these it answers in EUR / USD whatever we ask
# (confirmed for MA: requested MAD -> page EUR). Their store stays usable (fx converts), but goes last.
GOOGLE_FOREIGN_CURRENCY = {"MA", "DZ", "TN", "EG", "SN", "CI", "NG", "KE", "GH", "LB", "JO"}


def _cookie(name: str, value: str, domain: str) -> dict:
    return {"name": name, "value": value, "domain": domain, "path": "/"}


def accept_language(lang: str | None, country: str | None) -> str:
    """A real local shopper's `Accept-Language`: the user's language for their country first, then the country's
    other common language, then English ("fr-FR,fr;q=0.9,ar;q=0.8,en;q=0.7" for Morocco)."""
    la = (lang or "en").lower()[:2]
    cu = cc(country)
    tags = [LOCALE_TAG.get(la, f"{la}_{cu or la.upper()}").replace("_", "-"), la]
    second = COUNTRY_LANG.get(cu)
    for extra in ([second] if second and second != la else []) + (["ar"] if cu in ("MA", "DZ", "TN") else []):
        if extra and extra not in tags:
            tags.append(extra)
    if "en" not in tags:
        tags.append("en")
    qs = (1.0, 0.9, 0.8, 0.7, 0.6)
    return ",".join(t if i == 0 else f"{t};q={qs[min(i, len(qs) - 1)]:.1f}" for i, t in enumerate(tags[:5]))


def _amazon_lang(host: str, lang: str) -> str:
    tags = AMAZON_LANGS.get(host, ["en_US"])
    return next((t for t in tags if t.startswith(lang + "_")), tags[0])


def _amazon_cookies(host: str, tag: str, cur: str, country: str | None) -> list[dict]:
    """Display language (`lc-<site>`), display currency (`i18n-prefs`, Amazon Currency Converter) and the
    "deliver to" country (`sp-cdn`, so prices / stock / delivery are the ones a local shopper sees)."""
    cookies = [_cookie("i18n-prefs", cur, "." + host)]
    if host in AMAZON_LANG_COOKIE:
        cookies.append(_cookie(AMAZON_LANG_COOKIE[host], tag, "." + host))
    if country:
        cookies.append(_cookie(AMAZON_CDN_COOKIE, f'"L5Z9:{cc(country)}"', "." + host))
    return cookies


def _ali_cookies(tag: str, lang: str, cur: str, country: str | None) -> list[dict]:
    c = cc(country)
    site = ALI_SITE_BY_COUNTRY.get(c) or ("glo" if c else ALI_SITE.get(lang, "glo"))
    region = c or "US"
    return [_cookie("aep_usuc_f", f"site={site}&c_tp={cur}&region={region}&b_locale={tag}", ".aliexpress.com"),
            _cookie("intl_locale", tag, ".aliexpress.com"),
            _cookie("aep_common_f", f"site={site}&region={region}&b_locale={tag}", ".aliexpress.com")]


def _job(provider: dict, kind: str, url: str, host: str, extractor: str, country: str | None, currency: str | None,
         language: str | None, cookies: list[dict] | None = None) -> dict:
    """One device_fetch_jobs row. `headers` / `user_agent` are optional columns (migration
    20261218000100_device_fetch_resident.sql): `create_jobs` drops them when the DB doesn't have them yet."""
    job = {"provider_id": provider.get("id"), "kind": kind, "url": url, "allowed_host": host,
           "extractor": extractor, "country": country, "currency": currency, "language": language,
           "cookies": cookies or [], "headers": {"Accept-Language": accept_language(language, country)},
           # the site that is REALLY loaded (amazon.fr for a Moroccan user of the `amazon_de` store): logs / docs
           # label the market by it, never by the provider's registered country
           "site_used": host}
    ua = (get_settings().device_fetch_user_agent or "").strip()
    if ua:  # empty by default: the app's own WebView UA is a real phone UA, a wrong one changes the page layout
        job["user_agent"] = ua
    return job


# Result page N of a search URL, per store family (the widening wave asks for page 2 of stores that returned many
# raw items but few relevant ones). Best effort like the rest of the URL rules.
_PAGE_PARAM = {"amazon": "page", "aliexpress": "page", "ebay": "_pgn", "walmart": "page", "bestbuy": "cp",
               "mediamarkt": "page", "steam": "page", "generic": "page"}
PAGE_SIZE_GOOGLE = 10


def paged_url(fam: str | None, url: str, page: int) -> str:
    """`url` for result page `page` (1 = unchanged). Families without a known paging parameter stay on page 1."""
    if page <= 1 or not fam:
        return url
    if fam == "google":
        return re.sub(r"[&?]start=\d+", "", url) + f"&start={(page - 1) * PAGE_SIZE_GOOGLE}"
    param = _PAGE_PARAM.get(fam)
    if not param:
        return url
    url = re.sub(rf"([&?]){param}=\d+&?", r"\1", url).rstrip("?&")
    return f"{url}{'&' if '?' in url else '?'}{param}={page}"


def site_language(provider: dict, fam: str | None, country: str | None, lang: str) -> str:
    """The language the store's own search engine understands: local shops the language of their country, Amazon /
    eBay the one of the site that is loaded. AliExpress keeps English (its search translates by itself)."""
    if fam == "amazon":
        return _amazon_lang(amazon_host(country, provider.get("country"), lang), lang)[:2]
    if fam == "ebay":
        return EBAY_LOCALE.get(ebay_host(country, provider.get("country"), lang), ("en", "USD"))[0]
    if fam in ("google", "nike"):
        return lang
    if fam == "generic":
        home = store_home(provider.get("domain"), provider.get("country")) or cc(country)
        return COUNTRY_LANG.get(home, "en")
    return "en"


def supports_paging(provider: dict | None) -> bool:
    fam = family_of(provider)
    return bool(fam and (fam == "google" or fam in _PAGE_PARAM))


def build_job(provider: dict, profile: dict, kind: str = "search", *, query: str | None = None,
              url: str | None = None, page: int = 1) -> dict | None:
    """A device_fetch_jobs row (without user / search ids) for this store, localized for the user. None when the
    store has no device support, isn't meant for the user's country, or the product URL can't be localized.
    `page` > 1 = the next result page of a search job (stores without a paging rule return None for it)."""
    if page > 1:
        if kind == "product" or not supports_paging(provider):
            return None
        job = _build_job(provider, profile, kind, query=query, url=url)
        if job:
            job["url"] = paged_url(family_of(provider), job["url"], page)
        return job
    return _build_job(provider, profile, kind, query=query, url=url)


def _build_job(provider: dict, profile: dict, kind: str = "search", *, query: str | None = None,
               url: str | None = None) -> dict | None:
    fam = family_of(provider)
    if not fam:
        return None
    if kind == "product":
        return _product_job(fam, provider, profile, url)
    q = (query or "").strip()[:200]
    if not q:
        return None
    country = user_country(profile)
    lang = user_language(profile)
    asked = bool(provider.get("on_demand"))  # the user named this store: its home site is loaded from any country
    kind = "test" if kind == "test" else "search"
    ext = SEARCH_EXTRACTOR[fam]
    q = localize(q, site_language(provider, fam, country, lang))  # "running shoes" finds nothing on a French shop

    if fam == "amazon":
        host = amazon_host(country, provider.get("country"), lang)
        tag = _amazon_lang(host, lang)
        cur = canonical_currency(fam, host, provider, country)
        return _job(provider, kind, f"https://www.{host}/s?k={quote_plus(q)}&language={tag}", host, ext, country,
                    cur, tag[:2], _amazon_cookies(host, tag, cur, country))
    if fam == "aliexpress":
        tag = ALI_LOCALE.get(lang, "en_US")
        slug = re.sub(r"[^\w]+", "-", q.lower(), flags=re.UNICODE).strip("-") or "search"
        return _job(provider, kind, f"https://www.aliexpress.com/w/wholesale-{quote(slug)}.html?SearchText="
                    f"{quote_plus(q)}", "aliexpress.com", ext, country, ALI_CURRENCY, tag[:2],
                    _ali_cookies(tag, lang, ALI_CURRENCY, country))
    if fam == "ebay":
        host = ebay_host(country, provider.get("country"), lang)
        site_lang, site_cur = EBAY_LOCALE.get(host, ("en", "USD"))
        return _job(provider, kind, f"https://www.{host}/sch/i.html?_nkw={quote_plus(q)}", host, ext, country,
                    site_cur, site_lang)
    if fam == "google":
        c = cc(country) or "US"
        # gl + hl + cr: country of the results, interface language, country restriction. Google still prices in
        # EUR / USD for the countries in GOOGLE_FOREIGN_CURRENCY (the page currency is reported as it is).
        exp_cur = canonical_currency(fam, None, provider, country)
        return _job(provider, kind, f"https://www.google.com/search?tbm=shop&q={quote_plus(q)}&hl={lang}"
                    f"&gl={c.lower()}&cr=country{c}", "google.com", ext, country, exp_cur, lang)
    if fam == "walmart":
        if country != "US" and not asked:
            return None
        return _job(provider, kind, f"https://www.walmart.com/search?q={quote_plus(q)}", "walmart.com", ext,
                    country, "USD", "en")
    if fam == "bestbuy":
        if country != "US" and not asked:
            return None
        return _job(provider, kind, f"https://www.bestbuy.com/site/searchpage.jsp?st={quote_plus(q)}&intl=nosplash",
                    "bestbuy.com", ext, country, "USD", "en", [_cookie("intl_splash", "false", ".bestbuy.com")])
    if fam == "mediamarkt":
        if country not in ("DE", "AT") and not asked:
            return None
        host = "mediamarkt.at" if country == "AT" else "mediamarkt.de"
        return _job(provider, kind, f"https://www.{host}/de/search.html?query={quote_plus(q)}", host, ext, country,
                    "EUR", "de")
    if fam == "otto":
        if country != "DE" and not asked:
            return None
        return _job(provider, kind, f"https://www.otto.de/suche/{quote(q)}/", "otto.de", ext, country, "EUR", "de")
    if fam == "nike":
        if country not in NIKE_PATH and not asked:
            return None
        path, nlang, ncur = NIKE_PATH.get(country) or NIKE_PATH["US"]
        prefix = f"/{path}" if path else ""
        return _job(provider, kind, f"https://www.nike.com{prefix}/w?q={quote_plus(q)}&vst={quote_plus(q)}",
                    "nike.com", ext, country, ncur, nlang)
    if fam == "steam":
        c = country or "US"
        scur = canonical_currency(fam, None, provider, c)
        return _job(provider, kind, f"https://store.steampowered.com/search/?term={quote_plus(q)}&cc={c.lower()}"
                    f"&l={STEAM_LANG.get(lang, 'english')}", "store.steampowered.com", ext, c, scur, lang)
    if fam == "generic":
        from app.core.markets import search_url  # local import: markets imports this module

        url = search_url(provider.get("search_url_template"), q)
        host = (urlparse(url).hostname or "").lower().removeprefix("www.") if url else ""
        if not url or not host:
            return None
        return _job(provider, kind, url, host, extractor_for_host(host), country,
                    canonical_currency(fam, host, provider, country), lang)
    if fam == "craigslist":
        if country not in ("US", "CA"):
            return None
        return _job(provider, kind, f"https://www.craigslist.org/search/sss?query={quote_plus(q)}", "craigslist.org",
                    ext, country, "CAD" if country == "CA" else "USD", "en")
    return None


def _product_job(fam: str, provider: dict, profile: dict, url: str | None) -> dict | None:
    if not url:
        return None
    try:
        u = urlparse(url.strip())
    except ValueError:
        return None
    if u.scheme not in ("http", "https") or not u.hostname or is_search_url(url):
        return None
    if fam == "generic":
        dom = str(provider.get("domain") or "").lower().removeprefix("www.")
        if not dom or not host_matches(u.hostname, dom):
            return None
    elif family_of_host(u.hostname) != fam:
        return None
    country = user_country(profile)
    lang = user_language(profile)
    ext = f"{fam}_product"
    if fam == "amazon":
        m = _ASIN.search(u.path)
        if not m:
            return None
        host = u.hostname.lower().removeprefix("www.")
        if host not in amazon_hosts(country, lang):  # the offer's own site when the search loaded it for this user
            host = amazon_host(country, provider.get("country"), lang)
        tag = _amazon_lang(host, lang)
        cur = canonical_currency(fam, host, provider, country)
        return _job(provider, "product", f"https://www.{host}/dp/{m.group(1).upper()}?language={tag}", host, ext,
                    country, cur, tag[:2], _amazon_cookies(host, tag, cur, country))
    if fam == "aliexpress":
        m = _ALI_ID.search(u.path)
        if not m:
            return None
        tag = ALI_LOCALE.get(lang, "en_US")
        return _job(provider, "product", f"https://www.aliexpress.com/item/{m.group(1)}.html", "aliexpress.com",
                    ext, country, ALI_CURRENCY, tag[:2], _ali_cookies(tag, lang, ALI_CURRENCY, country))
    host = u.hostname.lower().removeprefix("www.")
    if fam == "ebay":
        lang_ = EBAY_LOCALE.get(host, (lang, "USD"))[0]
        return _job(provider, "product", u.geturl(), host, ext, country,
                    canonical_currency(fam, host, provider, country), lang_)
    return _job(provider, "product", u.geturl(), host, ext, country,
                canonical_currency(fam, host, provider, country), lang)


# ----------------------------------------------------------------------------------------------- planning
def plan_search(providers: list[dict], profile: dict, currency: str, limit: int,
                query: str, picker=None) -> tuple[list[dict], dict[str, dict]]:
    """Stores for a search while the phone is online: regions.pick_providers with server-blocked stores allowed when
    the phone can load them. Returns (stores, {provider_id: job}); stores without a job use the server executors
    (server-blocked ones without a job are dropped). Stores whose page is the same as an earlier one (amazon_de and
    amazon_com both -> amazon.fr for a Moroccan user) are loaded once."""
    pool = [{**p, "setup_status": None} if supported(p) and server_blocked(p) else p for p in providers]
    by_id = {p["id"]: p for p in providers}
    lang = user_language(profile)
    pick = picker or (lambda pl, c, cur, n: pick_providers(pl, c, cur, n, language=lang))  # markets selection
    chosen = [by_id[p["id"]] for p in pick(pool, profile.get("country"), currency, limit)]
    # stores that can't serve this country's currency go last (Google Shopping answers a Moroccan shopper in EUR)
    # (a `picker` has put the stores in order itself)
    low = {"google_shopping"} if not picker and cc(profile.get("country")) in GOOGLE_FOREIGN_CURRENCY else set()
    chosen.sort(key=lambda p: p["id"] in low)
    jobs: dict[str, dict] = {}
    seen: set[str] = set()
    out: list[dict] = []
    for p in chosen:
        job = build_job(p, profile, "search", query=query)
        if job:
            if job["url"] in seen:
                continue
            seen.add(job["url"])
            jobs[p["id"]] = job
        elif server_blocked(p):
            continue
        out.append(p)
    return out, jobs


# Columns added by 20261218000100_device_fetch_resident.sql (+ site_used: 20261224000000_price_verification.sql).
# Until that migration is applied the API still works:
# the first insert / update that PostgREST rejects drops them and they are not sent again.
OPTIONAL_COLUMNS = ("headers", "user_agent", "page_currency_source", "site_used")
_no_optional = False


def _strip_optional(row: dict) -> dict:
    return {k: v for k, v in row.items() if k not in OPTIONAL_COLUMNS}


def _missing_column(e: Exception) -> bool:
    msg = str(e)
    return any(c in msg for c in OPTIONAL_COLUMNS) and ("column" in msg.lower() or "PGRST204" in msg)


async def create_jobs(user_id: str, search_id: str | None, jobs: list[dict], ttl_s: float) -> list[dict]:
    global _no_optional
    if not jobs:
        return []
    exp = (datetime.now(UTC) + timedelta(seconds=ttl_s)).isoformat()
    rows = [{**j, "user_id": user_id, "search_id": search_id, "status": "queued", "expires_at": exp} for j in jobs]
    if _no_optional:
        rows = [_strip_optional(r) for r in rows]
    try:
        return await db.insert("device_fetch_jobs", rows)
    except Exception as e:  # noqa: BLE001 - an older DB (no `headers` / `user_agent` column) must still work
        if _no_optional or not _missing_column(e):
            raise
        log.warning("device_fetch_jobs: optional columns missing (%s); continuing without them", type(e).__name__)
        _no_optional = True
        return await db.insert("device_fetch_jobs", [_strip_optional(r) for r in rows])


async def update_job(job_id: str, values: dict, filters: dict, *, returning: bool = True) -> list[dict]:
    """device_fetch_jobs update that tolerates the optional columns not existing yet."""
    global _no_optional
    vals = _strip_optional(values) if _no_optional else values
    try:
        return await db.update("device_fetch_jobs", vals, filters, returning=returning) or []
    except Exception as e:  # noqa: BLE001
        if _no_optional or not _missing_column(e):
            raise
        _no_optional = True
        return await db.update("device_fetch_jobs", _strip_optional(values), filters, returning=returning) or []


async def expire(job_ids: list[str]) -> None:
    if job_ids:
        await db.update("device_fetch_jobs", {"status": "expired", "finished_at": repo.now_iso()},
                        {"id": in_(job_ids), "status": in_(["queued", "claimed"])})


def retryable(error: str | None) -> bool:
    """The phone could not finish the page through no fault of the store: the app was backgrounded / killed
    mid-load, the WebView was torn down, or the load timed out. Worth one more try on the same phone."""
    e = (error or "").lower()
    return any(k in e for k in ("interrupt", "timeout", "timed out", "background", "inactive", "cancel", "aborted",
                                "webview", "network"))


def retry_values(job: dict, values: dict, ttl_s: float, max_attempts: int) -> dict | None:
    """Job values that put a failed/interrupted job back in the queue (fresh `expires_at`), or None when it must
    stay failed (blocked / real error, too many attempts, or the result was fine)."""
    if values.get("status") != "failed" or job.get("kind") == "test":
        return None
    if int(job.get("attempts") or 0) >= max(1, max_attempts) or not retryable(values.get("error")):
        return None
    return {**values, "status": "queued", "finished_at": None, "claimed_at": None,
            "expires_at": (datetime.now(UTC) + timedelta(seconds=ttl_s)).isoformat()}


async def requeue(job_ids: list[str], ttl_s: float, max_attempts: int) -> list[str]:
    """Jobs the phone never finished (still queued / claimed at the deadline): back to `queued` with a fresh
    expiry while they have attempts left, the rest `expired`. Returns the ids that were re-queued."""
    if not job_ids:
        return []
    rows = await db.select("device_fetch_jobs", columns="id,attempts,status,kind",
                           filters={"id": in_(sorted(job_ids))})
    # only jobs the phone really took (claimed) and never answered: a job still `queued` means no phone at all
    again = [r["id"] for r in rows if r.get("status") == "claimed" and r.get("kind") != "test"
             and int(r.get("attempts") or 0) < max(1, max_attempts)]
    if again:
        await db.update("device_fetch_jobs", {
            "status": "queued", "claimed_at": None, "finished_at": None, "error": "interrupted: re-queued",
            "expires_at": (datetime.now(UTC) + timedelta(seconds=ttl_s)).isoformat(),
        }, {"id": in_(sorted(again))})
    await expire([i for i in job_ids if i not in set(again)])
    return again


class JobWaiter:
    """Polls a search's device jobs (one query per `poll_s`) and resolves each job's future with its final row
    (None on timeout). Leftover jobs are marked expired at the deadline."""

    def __init__(self, job_ids: list[str], timeout_s: float, poll_s: float):
        loop = asyncio.get_running_loop()
        self.futures: dict[str, asyncio.Future] = {i: loop.create_future() for i in job_ids}
        self.timeout_s = timeout_s
        self.poll_s = max(0.01, poll_s)

    async def run(self) -> None:
        deadline = time.monotonic() + self.timeout_s
        pending = set(self.futures)
        try:
            while pending:
                try:
                    rows = await db.select("device_fetch_jobs", filters={"id": in_(sorted(pending))})
                except Exception:  # noqa: BLE001 - a DB hiccup must not end the wait
                    log.exception("device job poll failed")
                    rows = []
                for r in rows:
                    if r.get("status") in TERMINAL and r["id"] in pending:
                        pending.discard(r["id"])
                        self.futures[r["id"]].set_result(r)
                if not pending or time.monotonic() >= deadline:
                    break
                await asyncio.sleep(min(self.poll_s, max(0.0, deadline - time.monotonic())))
            if pending:
                try:
                    s = get_settings()
                    again = await requeue(sorted(pending), s.device_fetch_job_ttl_s, s.device_fetch_max_attempts)
                    if again:
                        log.info("device jobs re-queued after timeout: %s", ", ".join(again))
                except Exception:  # noqa: BLE001
                    log.exception("expiring device jobs failed")
        finally:
            for f in self.futures.values():
                if not f.done():
                    f.set_result(None)

    async def wait(self, job_id: str) -> dict | None:
        return await self.futures[job_id]


# ----------------------------------------------------------------------------------------------- result relay
_mem: dict[str, tuple[float, dict]] = {}
_MEM_TTL = 600


def _key(job_id: str) -> str:
    return f"device:result:{job_id}"


async def put_result(job_id: str, payload: dict) -> None:
    """API process -> search run: Redis (shared by API and worker) when configured, else this process's memory."""
    if get_settings().redis_url:
        from app.workers.queue import _arq_pool

        await (await _arq_pool()).set(_key(job_id), json.dumps(payload), ex=_MEM_TTL)
        return
    now = time.monotonic()
    for k in [k for k, (t, _) in _mem.items() if now - t > _MEM_TTL]:
        _mem.pop(k, None)
    _mem[job_id] = (now, payload)


async def take_result(job_id: str) -> dict | None:
    if get_settings().redis_url:
        from app.workers.queue import _arq_pool

        try:
            pool = await _arq_pool()
            raw = await pool.get(_key(job_id))
            if raw:
                await pool.delete(_key(job_id))
            return json.loads(raw) if raw else None
        except Exception:  # noqa: BLE001
            log.exception("reading device result %s failed", job_id)
            return None
    hit = _mem.pop(job_id, None)
    return hit[1] if hit else None


# ----------------------------------------------------------------------------------------------- validation
class ResultError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _host(url: str | None) -> str:
    try:
        return (urlparse(url or "").hostname or "").lower()
    except ValueError:
        return ""


# a backslash or control character makes a browser and urlparse see two different hosts
_BAD_URL = re.compile(r"[\\\x00-\x1f\x7f]")


def _plain_host(url: str) -> bool:
    """https://host/...: no `user:password@`, no unusual port."""
    try:
        p = urlparse(url)
        return bool(p.hostname) and "@" not in p.netloc and p.port in (None, 80, 443)
    except ValueError:
        return False


def _abs(url: Any, base: str) -> str | None:
    if not isinstance(url, str) or not url.strip():
        return None
    u = url.strip()
    if len(u) > 2000 or _BAD_URL.search(u):
        return None
    if u.startswith("//"):
        u = "https:" + u
    try:
        u = urljoin(base, u) if base else u
    except ValueError:
        return None
    if u.startswith("http://"):
        u = "https://" + u[len("http://"):]
    u = safe_url(u) or ""  # shell characters are percent-encoded: this link may end in a Hermes command
    return u if u.startswith("https://") and len(u) <= 2000 and _plain_host(u) else None


def _https_images(*vals: Any) -> list[str]:
    raw: list[str] = []
    for v in vals:
        for x in v if isinstance(v, list | tuple) else [v]:
            if isinstance(x, str) and x.strip().startswith(("https://", "//")):
                raw.append(x.strip())
    return clean_images(raw, limit=12)


def _num(v: Any) -> float | None:
    p = parse_price(v) if isinstance(v, str) else (float(v) if isinstance(v, int | float) and
                                                     not isinstance(v, bool) else None)
    return p


def _sane_price(p: float | None, currency: str | None) -> bool:
    if p is None:
        return True
    if not math.isfinite(p) or p <= 0 or p > 50_000_000:
        return False
    eur = fx.to_eur(p, currency) if currency else None
    return eur is None or eur <= 200_000


def _str(v: Any, n: int) -> str | None:
    if v is None or isinstance(v, dict | list):
        return None
    s = re.sub(r"\s+", " ", str(v)).strip()
    return s[:n] if s else None


CURRENCY_SOURCES = ("page", "meta", "symbol", "unknown")  # what the PHONE may report
PAGE_SOURCES = ("page", "meta", "symbol")  # real page signals
# + what the API fills in when the page said nothing (see `finish_currency`); 'host' / 'requested' are stored as
# 'unknown' in offers.currency_source until the DB check constraint allows them (matching.upsert_item)
FALLBACK_SOURCES = ("host", "requested")


def _currency_of(raw: dict, page_currency: str | None, page_source: str | None) -> tuple[str | None, str]:
    """(currency, currency_source) for one item from what the page said. No page signal at all ->
    (None, 'unknown'); `finish_currency` then applies the host / requested fallback chain."""
    src = str(raw.get("currency_source") or "").strip().lower()
    cur = parse_currency(raw.get("currency"))
    if cur and re.fullmatch(r"[A-Z]{3}", cur):
        return cur, src if src in CURRENCY_SOURCES and src != "unknown" else "page"
    if page_currency and re.fullmatch(r"[A-Z]{3}", page_currency):
        # the page's own currency (the extractor only reports it from page signals / the items' own codes)
        return page_currency, page_source if page_source in CURRENCY_SOURCES and page_source != "unknown" else "page"
    return None, "unknown"


_MEDIA_URL = relevance.MEDIA_URL


def merchant_url(url: str | None) -> str | None:
    """The real merchant URL inside a Google redirect (`google.com/url?q=...`, `/goto?url=...`, `&adurl=`), or None.
    Only https URLs on a different public host are returned; the redirect itself stays the item's `url`."""
    try:
        u = urlparse(url or "")
    except ValueError:
        return None
    if not u.hostname or family_of_host(u.hostname) != "google":
        return None
    for key in ("url", "q", "adurl", "dest"):
        for v in parse_qs(u.query).get(key, []):
            t = _abs(v, "")
            if t and family_of_host(_host(t)) != "google" and _host(t):
                return t
    return None


def _ships(raw: dict) -> bool | None:
    """`ships_to_user` as the phone read it from the page the user's own phone loaded (true / false / unknown)."""
    v = raw.get("ships_to_user")
    return v if isinstance(v, bool) else None


# ------------------------------------------------------------------------------------- search pages are no products
# A store's own search page ("Résultats de recherche pour « go pro camera » | Bricoma") has JSON-LD / og tags like a
# product page; the generic extractors used to return it as ONE product and the junk was even promoted. Both the
# phone (extractor.js) and this API drop it: by title, by URL shape and by being the very page the job loaded.
SEARCH_TITLE = re.compile(
    r"r[ée]sultats? (?:de (?:la )?recherche|pour)|search results?|results? for\b|suchergebnis|ergebnisse (?:für|fuer)|"
    r"resultados? de (?:la )?b[úu]squeda|resultados para|risultati (?:della |di )?ricerca|zoekresultaten|"
    r"wyniki wyszukiwania|arama sonu[cç]lar|s[öo]k(?:resultat|ning)|you searched for|vous avez recherch[ée]|"
    r"nous avons trouv[ée] \d+|recherche\s*:|\u0646\u062a\u0627\u0626\u062c \u0627\u0644\u0628\u062d\u062b|"
    r"\u0627\u0644\u0628\u062d\u062b \u0639\u0646", re.IGNORECASE)
_SEARCH_SEGMENT = re.compile(r"(?:^|/)(?:catalogsearch/result|search|recherche|suche|buscar|cerca|zoeken|szukaj|"
                             r"arama|ara|sok|resultats|wholesale-[^/]*|search[-_]results?|pdsearch|"
                             r"results?)(?:/|$|\.html?$)", re.IGNORECASE)
_SEARCH_ROUTE = re.compile(r"route=product/search|controller=search|[?&]s=[^&]+&post_type=product", re.IGNORECASE)


def looks_like_search_title(title: str | None) -> bool:
    return bool(title and SEARCH_TITLE.search(title))


def _page_key(url: str | None) -> str:
    """host + path + query without fragment / www / trailing slash / tracking params (page identity)."""
    try:
        u = urlparse(url or "")
    except ValueError:
        return ""
    q = "&".join(sorted(p for p in u.query.split("&") if p and not p.lower().startswith(("utm_", "ref", "fbclid"))))
    return f"{(u.hostname or '').lower().removeprefix('www.')}{u.path.rstrip('/')}?{q}"


def same_page(url: str | None, other: str | None) -> bool:
    return bool(url and other and _page_key(url) == _page_key(other))


def is_search_url(url: str | None) -> bool:
    """A search / listing page URL by its shape (`/catalogsearch/result/`, `/search`, `/recherche`, `/suche`,
    `route=product/search` ...). Google Shopping product URLs carry `q=` and are not judged here."""
    try:
        u = urlparse(url or "")
    except ValueError:
        return False
    if family_of_host(u.hostname) == "google":
        return False
    return bool(_SEARCH_SEGMENT.search(u.path) or _SEARCH_ROUTE.search(u.query or "") or u.path.rstrip("/") == "/s")


def is_search_page_item(title: str | None, url: str | None, *, search_url: str | None = None) -> bool:
    """True when this "item" is really a search / listing page (so it must be dropped). `search_url` is the page a
    search / test job loaded (None for product jobs: their item IS the page)."""
    if looks_like_search_title(title):
        return True
    if search_url is None:
        return False
    return same_page(url, search_url) or is_search_url(url)


def finish_currency(it: dict, *, page_currency: str | None = None, page_source: str | None = None,
                    host_cur: str | None = None, requested: str | None = None, strict: bool = False) -> dict:
    """Currency fallback chain for an item whose price has no readable currency (in place, returns `it`):
    1. the page-level currency the page itself reported (`page_currency`, source page / meta / symbol),
    2. the HOST-native currency of a single-currency store site (amazon.fr -> EUR; source 'host'),
    3. the canonical currency REQUESTED in the job (source 'requested'; only for store families whose job asks
       for a deterministic currency, never the user's one),
    else the listing is kept and its price is dropped (`price: null`): a price in an unknown currency is worse
    than none. `strict` (AliExpress): no fallback at all, the price needs a currency of its own."""
    if it.get("currency") or it.get("price") is None:
        return it
    cur = src = None
    if strict:
        pass
    elif page_currency and re.fullmatch(r"[A-Z]{3}", page_currency):
        cur, src = page_currency, (page_source if page_source in PAGE_SOURCES else "page")
    elif host_cur:
        cur, src = host_cur, "host"
    elif requested and re.fullmatch(r"[A-Z]{3}", requested):
        cur, src = requested, "requested"
    if cur and _sane_price(it["price"], cur):
        it["currency"], it["currency_source"] = cur, src
        if it.get("original_price") is not None and not _sane_price(it["original_price"], cur):
            it["original_price"] = None
    else:
        log.info("device item without any usable currency: price dropped (%s)", str(it.get("url"))[:120])
        it["price"] = it["original_price"] = None
    return it


def _site_names(host: str) -> set[str]:
    bare = _bare(host)
    return {bare.split(".")[0], bare.replace(".", "")}


def clean_item(raw: Any, *, base: str, allowed_host: str, page_currency: str | None,
               page_currency_source: str | None = None, finalize: bool = True,
               requested_currency: str | None = None, search_url: str | None = None) -> dict | None:
    """One item from the phone -> a DiscoverItem-compatible dict, or None when it must be dropped.
    `finalize` applies the currency fallback chain (`finish_currency`); validate_result passes False and applies it
    after reading the page-level currency from all the items. `search_url` = the page a search / test job loaded:
    items that ARE that page (or any search page / a title like "Résultats de recherche pour ...") are dropped."""
    if not isinstance(raw, dict):
        return None
    title = _str(clean_title(raw.get("title")), 300)
    if not title or len(title) < 2:
        return None
    if re.sub(r"\W", "", title.lower()) in _site_names(allowed_host):
        return None  # "Temu": the page's own share card, not a product
    url = _abs(raw.get("url"), base)
    if not url or not host_matches(_host(url), allowed_host):
        return None
    if _MEDIA_URL.search(url):  # movies / series / e-books / audio: this app sells physical products only
        return None
    if is_search_page_item(title, url, search_url=search_url):
        return None  # the store's own search page is not a product
    currency, currency_source = _currency_of(raw, page_currency, page_currency_source)
    price = _num(raw.get("price"))
    if raw.get("price") not in (None, "") and price is None:
        return None
    if not _sane_price(price, currency):
        return None
    original = _num(raw.get("original_price"))
    if original is not None and (not _sane_price(original, currency) or price is None or original <= price):
        original = None
    images = _https_images(raw.get("image"), raw.get("images"))
    rating = parse_rating(raw.get("rating"))
    count = parse_count(raw.get("review_count"))
    in_stock = raw.get("in_stock") if isinstance(raw.get("in_stock"), bool) else None
    specs = {}
    if isinstance(raw.get("specs"), dict):
        for k, v in list(raw["specs"].items())[:40]:
            ks, vs = _str(k, 80), _str(v, 300)
            if ks and vs:
                specs[ks] = vs
    gtin = _str(raw.get("gtin"), 20)
    out = {
        "title": title, "url": url, "price": price, "currency": currency,
        "currency_source": currency_source, "original_price": original,
        "image": images[0] if images else None, "images": images, "rating": rating,
        "review_count": count if count is not None and count >= 0 else None, "in_stock": in_stock,
        "delivery_eta": _str(raw.get("delivery_eta"), 120), "ships_to_user": _ships(raw),
        "shipping_text": _str(raw.get("shipping_text"), 160),
        "merchant_url": _abs(raw.get("merchant_url"), base) or merchant_url(url), "brand": _str(raw.get("brand"), 120),
        "model": _str(raw.get("model"), 120), "gtin": gtin if gtin and re.fullmatch(r"\d{8,14}", gtin) else None,
        "specs": specs, "description": _str(raw.get("description"), 2000),
        # AliExpress product pages: the price range across SKUs (same currency as `price`), None elsewhere
        "price_min": _num(raw.get("price_min")), "price_max": _num(raw.get("price_max")),
    }
    for k in ("price_min", "price_max"):
        if out[k] is not None and not _sane_price(out[k], currency):
            out[k] = None
    if finalize:
        fam = family_of_host(allowed_host)
        finish_currency(out, page_currency=page_currency, page_source=page_currency_source,
                        host_cur=host_currency(_host(url)) or host_currency(allowed_host),
                        requested=requested_currency if fam in REQUESTED_FALLBACK else None,
                        strict=fam in STRICT_CURRENCY_FAMILIES)
    return out


def validate_result(job: dict, body: dict, *, max_items: int = 60) -> tuple[dict, list[dict]]:
    """(job column values, clean items). Raises ResultError(422) when the final URL left the store."""
    ok = bool(body.get("ok"))
    blocked = bool(body.get("blocked"))
    final_url = _str(body.get("final_url"), 2000) or ""
    if final_url and not host_matches(_host(final_url), job["allowed_host"]):
        raise ResultError(422, "final_url is not on the store's host")
    page_currency = parse_currency(body.get("page_currency"))
    if page_currency and not re.fullmatch(r"[A-Z]{3}", page_currency):
        page_currency = None
    page_source = str(body.get("page_currency_source") or "").strip().lower()
    page_source = page_source if page_source in CURRENCY_SOURCES else ""
    base = final_url or job["url"]
    raw_items = body.get("items") if isinstance(body.get("items"), list) else []
    html = body.get("html") if isinstance(body.get("html"), str) else None
    search_url = job.get("url") if job.get("kind") != "product" else None  # a search page is never a product
    if not search_url and (is_search_url(job.get("url")) or is_search_url(base)):
        raw_items, html = [], None  # a product job that landed on the shop's search page
    if ok and not blocked and not raw_items and html and len(html) <= MAX_HTML:
        raw_items = parse_html(html, base, search_url=search_url)
    items: list[dict] = []
    seen: set[str] = set()
    if ok and not blocked:
        for raw in raw_items[: max_items * 2]:
            it = clean_item(raw, base=base, allowed_host=job["allowed_host"], page_currency=page_currency,
                            page_currency_source=page_source or None, finalize=False, search_url=search_url)
            if it and it["url"] not in seen:
                seen.add(it["url"])
                items.append(it)
            if len(items) >= max_items:
                break
    if not page_currency and items:  # majority of the REAL page readings (search AND product jobs)
        curs = [i["currency"] for i in items if i["currency"] and i["currency_source"] in PAGE_SOURCES]
        if curs:
            page_currency = max(set(curs), key=curs.count)
            ranked = {"page": 3, "meta": 2, "symbol": 1}
            srcs = [i["currency_source"] for i in items if i["currency"] == page_currency]
            page_source = max(srcs, key=lambda s: ranked.get(s, 0)) if srcs else "unknown"
    # items the page priced without a readable currency: page currency -> host-native -> canonical requested
    fam = family_of_host(job["allowed_host"])
    requested = parse_currency(job.get("currency")) if fam in REQUESTED_FALLBACK else None
    for it in items:
        finish_currency(it, page_currency=page_currency, page_source=page_source or None,
                        host_cur=host_currency(_host(it["url"])) or host_currency(job["allowed_host"]),
                        requested=requested, strict=fam in STRICT_CURRENCY_FAMILIES)

    def _int(v: Any, hi: int) -> int | None:
        return max(0, min(int(v), hi)) if isinstance(v, int | float) and not isinstance(v, bool) else None

    status = "done" if ok and not blocked else "failed"
    error = "blocked" if blocked else (None if ok else (_str(body.get("error"), 500) or "failed"))
    lang = _str(body.get("page_language"), 16)
    values = {
        "status": status, "error": error, "page_language": lang.lower() if lang else None,
        "page_currency": page_currency, "page_currency_source": (page_source or None) if page_currency else None,
        "item_count": len(items),
        "bytes": _int(body.get("bytes"), 2_000_000_000), "duration_ms": _int(body.get("duration_ms"), 3_600_000),
        "finished_at": repo.now_iso(),
    }
    return values, items


# ----------------------------------------------------------------------------------------------- html fallback
def snapshot_items(raw: list[dict], job: dict, base: str) -> list[dict]:
    """Raw card readings (page_cards.py) through the same validation as every phone item (store host, sane price)."""
    out = []
    for r in raw:
        i = clean_item(r, base=base, allowed_host=job["allowed_host"], page_currency=None, search_url=job.get("url"))
        if i:
            out.append({**i, "page_rule": r["page_rule"]} if r.get("page_rule") else i)
    return out


async def read_snapshot(job: dict, body: dict) -> tuple[list[dict], list[dict]]:
    """(items read for free, cards left for the Hermes fallback) from the page HTML the app sent. Only for local shops
    (`generic` jobs and the store families); eBay / Amazon / Google have their own extractors."""
    from app.core import page_cards  # local import: page_cards imports this module

    if family_of_host(job["allowed_host"]):
        return [], []
    base = _str(body.get("final_url"), 2000) or job["url"]
    try:
        cards = await asyncio.to_thread(page_cards.read_cards, body["html"], base, job["allowed_host"], job["url"])
        raw = page_cards.free_items(cards) or await page_cards.rule_items(
            cards, job["allowed_host"], job.get("country"), job.get("user_id"))
    except Exception:  # noqa: BLE001 - an odd page must not fail the job
        log.exception("reading the page snapshot of %s failed", job["allowed_host"])
        return [], []
    items = snapshot_items(raw, job, base)
    return items, [] if items else cards


def _types(node: dict) -> set[str]:
    t = node.get("@type")
    return {str(x) for x in (t if isinstance(t, list) else [t]) if x}


def _ld_product(node: dict, base: str) -> dict | None:
    offers = node.get("offers")
    if isinstance(offers, list):
        offers = offers[0] if offers else None
    offers = offers if isinstance(offers, dict) else {}
    price = offers.get("price") if offers.get("price") is not None else offers.get("lowPrice")
    rating = node.get("aggregateRating") if isinstance(node.get("aggregateRating"), dict) else {}
    imgs = node.get("image")
    imgs = imgs if isinstance(imgs, list) else [imgs]
    imgs = [(x.get("url") or x.get("contentUrl")) if isinstance(x, dict) else x for x in imgs]
    brand = node.get("brand")
    avail = str(offers.get("availability") or "").lower()
    return {
        "title": node.get("name"), "url": _abs(node.get("url") or offers.get("url"), base) or base,
        "price": price, "currency": offers.get("priceCurrency"),
        "images": [n for x in imgs if (n := normalize(x, base))],
        "rating": rating.get("ratingValue"), "review_count": rating.get("reviewCount") or rating.get("ratingCount"),
        "brand": brand.get("name") if isinstance(brand, dict) else brand, "model": node.get("model"),
        "gtin": node.get("gtin13") or node.get("gtin12") or node.get("gtin") or node.get("gtin14"),
        "in_stock": ("instock" in avail) if avail else None, "description": node.get("description"),
    }


def _walk(node: Any, base: str, out: list[dict]) -> None:
    if isinstance(node, list):
        for x in node:
            _walk(x, base, out)
        return
    if not isinstance(node, dict):
        return
    types = _types(node)
    if "Product" in types:
        p = _ld_product(node, base)
        if p:
            out.append(p)
        return
    if "ListItem" in types and isinstance(node.get("item"), dict):
        _walk(node["item"], base, out)
        return
    if "ListItem" in types and node.get("url") and node.get("name"):
        out.append({"title": node["name"], "url": _abs(node["url"], base)})
        return
    for v in node.values():
        if isinstance(v, dict | list):
            _walk(v, base, out)


_PRICE_KEYS = ("product:price:amount", "og:price:amount", "price")
_CUR_KEYS = ("product:price:currency", "og:price:currency", "pricecurrency")


def parse_html(html: str, base_url: str, search_url: str | None = None) -> list[dict]:
    """Server-side fallback when the phone sent the page instead of items: JSON-LD Product / ItemList, then og:*
    meta for a single product page. `search_url` (the page a search job loaded): the og fallback is skipped for a
    search / listing page (its og:title is "Résultats de recherche pour ...", not a product)."""
    out: list[dict] = []
    for block in ld_json_blocks(html):
        try:
            _walk(json.loads(block.strip()), base_url, out)
        except (ValueError, RecursionError):
            continue
    if out:
        return out
    metas = meta_values(html)
    title = next((v for k, v in metas if k == "og:title"), None)
    if not title:
        return []
    import html as html_mod

    if search_url is not None and (same_page(base_url, search_url) or is_search_url(base_url)
                                   or looks_like_search_title(html_mod.unescape(title))):
        return []  # a search page, not a product

    images = [n for x in _meta_images(html) if (n := normalize(x, base_url))]
    return [{"title": html_mod.unescape(title), "url": base_url, "images": images,
             "price": next((v for k, v in metas if k in _PRICE_KEYS), None),
             "currency": next((v for k, v in metas if k in _CUR_KEYS), None)}]
