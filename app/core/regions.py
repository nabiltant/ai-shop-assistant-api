"""Which stores a user gets: the profile country (ISO-2) is the source of truth; without it, the currency decides.

STORE TIERS (every country, same rule; README "Store tiers and the affinity map"):
  1. LOCAL    stores of the user's own country (providers.country == user country, plus LOCAL_ALIASES: Austria
              shops at the German stores, Ireland at the British ones ...);
  2. GLOBAL   international `.com` marketplaces (providers.country is null: AliExpress, eBay, Google Shopping, ...
              plus amazon.com for countries without an Amazon site of their own);
  3. AFFINITY stores of the "store families" close to the country: AFFINITY maps country -> ordered families
              (Morocco -> FR only: the French sites are focused on France but serve francophone countries; never
              German / Spanish / Italian data for a Moroccan, never classifieds, see LOCAL_ONLY / local_allowed).
  `preferences()` returns [own, *aliases, "*", *affinity] (+ the LAST_RESORT tail); `classify()` says which tier
  a store belongs to for a user; `amazon_host()` / `ebay_host()` pick the site a user's job loads.

REGION_PREFERENCES (legacy, explicit rows) lists, per country, the store regions in order of preference.
"*" = global stores (providers.country is null: AliExpress, eBay, ...), "EU" = any euro-area store.
Stores of regions that are not
listed are skipped (a Moroccan user never gets amazon.de results). Blocked / failed stores are always skipped.
A country that is not in the table gets [its own country, "*", "US"] (euro-area countries: [own, "*", "DE", "FR"]).
"ANY" = every other store (not used by the North Africa rows any more: a Moroccan user must never get amazon.in
rupees or amazon.ca dollars). Countries without a store of their own (MA, DZ, TN, EG, ...) list nearby regions
(global, FR, ES, DE, IT, NL, ...); the regions after LAST_RESORT (AE, GB) are only added when fewer than 3
stores qualified before it. Far stores (IN, CA, US, AU, ...) are only used when nothing else exists (the
"never one store" rule), always after the nearer ones. Their links are localized to the user's marketplace
by ASIN (links.localize_url) and offers keep the store's own currency (STORE_CURRENCY).
pick_providers also reserves slots so one region cannot take all of
`limit`.
Keep this table in sync with the README ("Stores per user").
"""

import re
from urllib.parse import urlparse

GLOBAL = "*"
ANY = "ANY"
EURO = "EU"
LAST_RESORT = "~"  # regions listed after it are only used when fewer than MIN_NEAR stores qualified before it
MIN_NEAR = 3
FAR_REGIONS = {"IN", "CA", "US", "AU", "JP", "BR", "MX", "SG"}  # useless (currency / shipping) for North Africa

EUROZONE = {"DE", "AT", "FR", "IT", "ES", "NL", "BE", "IE", "PT", "FI", "LU", "GR", "SK", "SI", "EE", "LV", "LT",
            "HR", "CY", "MT"}

# Explicit rows are only kept where the generic rule [own, aliases, *, affinity] is not enough: the LAST_RESORT
# tail (only used when fewer than MIN_NEAR stores qualified before it).
REGION_PREFERENCES: dict[str, list[str]] = {
    "MA": [LAST_RESORT, "AE", "GB"],
    "DZ": [LAST_RESORT, "AE", "GB"],
    "TN": [LAST_RESORT, "AE", "GB"],
    "EG": [LAST_RESORT, "GB"],
}

# Countries whose shoppers use another country's stores as their OWN (same Amazon / eBay / language / delivery
# zone): these count as the LOCAL tier. {country: [other country, ...]}
LOCAL_ALIASES: dict[str, list[str]] = {
    "AT": ["DE"], "LI": ["DE"], "IE": ["GB"], "MC": ["FR"], "LU": ["FR", "DE"],
}

_FR_AFRICA = ["SN", "CI", "CM", "ML", "BF", "NE", "TG", "BJ", "GN", "MG", "CD", "CG", "GA", "DJ", "MR", "TD", "CF",
              "KM", "BI", "RW", "HT"]
_LATAM = ["AR", "CL", "CO", "PE", "UY", "PY", "BO", "EC", "VE", "CR", "PA", "GT", "HN", "SV", "NI", "DO", "CU"]
_GULF = ["KW", "QA", "BH", "OM"]
_LEVANT = ["JO", "LB", "IQ", "SY", "PS", "YE", "LY", "SD"]
_ANGLO_AFRICA = ["NG", "GH", "KE", "UG", "TZ", "ZM", "ZW", "ET", "NA", "BW", "MU"]
_SEA = ["MY", "ID", "TH", "VN", "PH", "BN", "KH", "LA", "MM"]
_SOUTH_ASIA = ["PK", "BD", "LK", "NP", "BT", "MV"]
_EAST_EU = ["CZ", "SK", "HU", "RO", "BG", "HR", "SI", "RS", "BA", "MK", "AL", "ME", "XK"]

# AFFINITY: country -> store families (a family = the home country of a store group: "FR" = amazon.fr, ebay.fr,
# cdiscount, fnac ...) that serve this country AFTER its local stores and the global ones, closest first.
#
# CONSERVATIVE RULES (the owner does not want a Moroccan shopper to get German data):
#   * only the SAME-LANGUAGE / close-trade partner of a country, never "whatever ships nearby";
#   * EU / EEA members may use the big EU neighbours (single market: same VAT, delivery zone and currency), a
#     non-EU country only its same-language partner (Maghreb / francophone Africa -> FR only, Gulf -> AE / SA ...);
#   * only SHIPPING retailers (amazon.fr, cdiscount, fnac, ebay.fr ...) and only when they ship to the user's
#     country (`ships_to_country` / `offers.ships_to`); unknown shipping = filler of last resort (select_markets);
#   * never classifieds / used-goods / local-pickup sites (avito, leboncoin, kleinanzeigen, olx ...): they are
#     home-country only, see `LOCAL_ONLY` and `local_allowed`.
# Countries with big local stores of their own (US, DE, FR, GB, ES, IT, CA, AU, IN, JP, BR, MX, TR, AE, SA ...)
# have an empty / tiny list: local stores dominate there. Keep in sync with the README.
AFFINITY: dict[str, list[str]] = {
    # North Africa / francophone world -> the French family ONLY (no DE / ES / IT for Morocco, Algeria, Tunisia)
    "MA": ["FR"], "DZ": ["FR"], "TN": ["FR"],
    **dict.fromkeys(_FR_AFRICA, ["FR"]),
    "BE": ["FR", "NL"], "CH": ["DE"],
    # DACH / Benelux / Nordics / Baltics / Central + Eastern Europe (EU members: the big EU neighbour)
    "DE": [], "AT": [], "LI": [], "NL": ["BE"], "FR": [], "LU": [],
    "SE": [], "NO": ["SE", "DK"], "DK": ["SE", "NO"], "FI": ["SE"], "IS": ["DK", "GB"],
    "EE": ["FI", "DE"], "LV": ["DE", "PL"], "LT": ["DE", "PL"], "PL": ["DE"],
    **dict.fromkeys(["CZ", "SK", "HU", "RO", "BG", "HR", "SI"], ["DE", "PL"]),
    # non-EU Balkans: no neighbouring family is "their" family: local + global stores only
    **dict.fromkeys(["RS", "BA", "MK", "AL", "ME", "XK"], []),
    "UA": ["PL"], "GR": ["DE"], "CY": ["GR", "GB"],
    "MT": ["IT", "GB"], "SM": ["IT"], "VA": ["IT"],
    # UK / Ireland
    "GB": [], "IE": [],
    # Iberia / Latin America
    "ES": [], "PT": ["ES"], "AD": ["ES", "FR"], "MX": ["US"], "BR": [],
    **dict.fromkeys(_LATAM, ["US", "ES"]),
    # Italy
    "IT": [],
    # North America
    "US": [], "CA": ["US"], "PR": ["US"],
    # Gulf / Middle East
    "AE": [], "SA": ["AE"], **dict.fromkeys(_GULF, ["AE", "SA"]), "EG": ["AE", "SA"],
    **dict.fromkeys(_LEVANT, ["AE", "SA"]), "TR": [], "IL": ["US"],
    # South / South-East / East Asia, Oceania
    "IN": [], **dict.fromkeys(_SOUTH_ASIA, ["IN"]), "SG": [], **dict.fromkeys(_SEA, ["SG"]),
    "HK": ["SG"], "TW": ["JP"], "JP": [], "KR": ["JP"], "AU": [], "NZ": ["AU"], "FJ": ["AU"],
    "PG": ["AU"],
    # Sub-Saharan Africa (anglophone) / CIS
    "ZA": ["GB"], **dict.fromkeys(_ANGLO_AFRICA, ["GB"]), "KZ": ["TR"], "UZ": ["TR"],
    "RU": [],
}
# Language-dependent affinity (Switzerland, Belgium): the user's language reorders / replaces the list.
AFFINITY_BY_LANG: dict[str, dict[str, list[str]]] = {
    "CH": {"fr": ["FR"], "it": ["IT"]},
    "BE": {"nl": ["NL", "FR"], "de": ["DE", "FR"]},
}
# countries with large local e-commerce of their own: affinity stores are only a filler there
BIG_LOCAL = {"US", "CA", "MX", "BR", "GB", "DE", "FR", "ES", "IT", "NL", "PL", "SE", "TR", "EG", "AE", "SA", "IN",
             "JP", "AU", "SG", "RU", "KR"}


# Profile country is often empty: the profile currency points to a region instead.
CURRENCY_REGION = {"EUR": "DE", "USD": "US", "GBP": "GB", "INR": "IN", "CAD": "CA", "AUD": "AU", "JPY": "JP",
                   "CHF": "CH", "PLN": "PL", "SEK": "SE", "MXN": "MX", "BRL": "BR", "MAD": "MA", "DZD": "DZ",
                   "TND": "TN", "AED": "AE", "SAR": "SA"}
_ALIAS = {"UK": "GB"}

# Currency a store's prices come in when the store's data doesn't say (DE store -> EUR, even for a MAD user)
STORE_CURRENCY = {"DE": "EUR", "AT": "EUR", "FR": "EUR", "ES": "EUR", "IT": "EUR", "NL": "EUR", "BE": "EUR",
                  "IE": "EUR", "PT": "EUR", "FI": "EUR", "LU": "EUR", "GR": "EUR", "US": "USD", "GB": "GBP",
                  "UK": "GBP", "IN": "INR", "CA": "CAD", "AU": "AUD", "JP": "JPY", "CH": "CHF", "PL": "PLN",
                  "SE": "SEK", "MX": "MXN", "BR": "BRL", "AE": "AED", "SA": "SAR", "MA": "MAD", "TR": "TRY"}


def store_currency(provider: dict | None) -> str | None:
    """The currency of a country-specific store (None for global stores: they price in the user's currency)."""
    return STORE_CURRENCY.get(cc((provider or {}).get("country")))


def cc(code: str | None) -> str:
    c = (code or "").strip().upper()
    return _ALIAS.get(c, c)


# ----------------------------------------------------------------------------------------------- store home country
# Where a store lives. A LOCAL market row of country X is only legal for a store whose HOME country is X (or one of
# X's LOCAL_ALIASES): a Moroccan shopper must never get a German classifieds site as a "local" store (production bug:
# kleinanzeigen_de was registered local for MA). Home comes from (in order) the scout's `home_country`, the
# provider's `country`, the LOCAL_ONLY table, the domain's country TLD (`.ma`, `.de`, `.com.br`); `.com`-style
# domains have no home (global).
_SECOND_LEVEL = {"co.uk": "GB", "org.uk": "GB", "com.br": "BR", "com.au": "AU", "com.mx": "MX", "com.tr": "TR",
                 "com.eg": "EG", "com.ng": "NG", "co.za": "ZA", "co.in": "IN", "com.pk": "PK", "com.bd": "BD",
                 "com.my": "MY", "com.ph": "PH", "com.sg": "SG", "com.hk": "HK", "com.tw": "TW", "co.jp": "JP",
                 "co.kr": "KR", "com.ar": "AR", "com.co": "CO", "com.pe": "PE", "com.tn": "TN", "com.dz": "DZ",
                 "co.ke": "KE", "com.gh": "GH", "co.nz": "NZ", "com.ua": "UA", "com.sa": "SA", "com.ve": "VE",
                 "com.ec": "EC", "com.uy": "UY", "com.vn": "VN", "co.id": "ID", "co.th": "TH", "co.il": "IL",
                 "com.cn": "CN", "com.ru": "RU", "co.ve": "VE", "com.lb": "LB", "com.jo": "JO", "com.qa": "QA",
                 "com.kw": "KW", "com.bh": "BH", "com.om": "OM", "com.cy": "CY", "com.gr": "GR", "com.pt": "PT"}
# country-code TLDs that are used as generic ones (no home country)
_GENERIC_CCTLD = {"co", "io", "tv", "me", "ai", "cc", "to", "ly", "fm", "gg", "ws", "vc", "gl", "sh", "so", "ac",
                  "ms", "nu", "tk", "ml", "cf", "ga", "gq", "la", "pw", "xyz", "im", "ag", "bz"}
_NOT_CC = {"eu", "com", "net", "org", "info", "biz", "shop", "store", "online", "site", "app", "dev", "tech",
           "club", "top", "live", "link", "edu", "gov", "mil", "int", "asia", "mobi", "name", "pro"}


def _labels(domain: str | None) -> list[str]:
    d = (domain or "").lower().strip().strip(".")
    if "://" in d:
        d = urlparse(d).hostname or ""
    d = d.split("/")[0].removeprefix("www.")
    return [x for x in d.split(".") if x]


def domain_country(domain: str | None) -> str | None:
    """The country a domain's TLD says (`avito.ma` -> MA, `kleinanzeigen.de` -> DE, `x.com.br` -> BR, `.uk` -> GB);
    None for `.com` / `.net` / ... and the TLDs people use as generic ones (`.io`, `.co`)."""
    labels = _labels(domain)
    if len(labels) < 2:
        return None
    if ".".join(labels[-2:]) in _SECOND_LEVEL:
        return _SECOND_LEVEL[".".join(labels[-2:])]
    tld = labels[-1]
    if tld in _NOT_CC or tld in _GENERIC_CCTLD or len(tld) != 2 or not tld.isalpha():
        return None
    return _ALIAS.get(tld.upper(), tld.upper())


# Classifieds / used-goods / local-pickup sites: HOME COUNTRY ONLY. Never a local row of another country and never an
# affinity store (a Moroccan shopper does not want Kleinanzeigen or Leboncoin ads). root label -> home country (None =
# the TLD / the scout decides). `local_only_domain` also catches them by category words in the notes.
LOCAL_ONLY: dict[str, str | None] = {
    "avito": "MA", "leboncoin": "FR", "kleinanzeigen": "DE", "ebay-kleinanzeigen": "DE", "olx": None,
    "wallapop": "ES", "milanuncios": "ES", "segundamano": "ES", "subito": "IT", "marktplaats": "NL",
    "2dehands": "BE", "2ememain": "BE", "gumtree": None, "craigslist": "US", "kijiji": "CA", "ouedkniss": "DZ",
    "tayara": "TN", "willhaben": "AT", "blocket": "SE", "finn": "NO", "dba": "DK", "donedeal": "IE",
    "dubizzle": "AE", "opensooq": None, "mudah": "MY", "carousell": None, "sahibinden": "TR", "letgo": None,
    "expat-dakar": "SN", "coinafrique": None, "jiji": None, "ricardo": "CH", "tutti": "CH", "anibis": "CH",
    "bazos": None, "vivastreet": None, "preloved": "GB", "shpock": None, "bolha": "SI", "njuskalo": "HR",
    "avito-ru": "RU", "lalafo": None, "tradera": "SE", "allegrolokalnie": "PL", "ebay-classifieds": None,
    "facebook": None, "marktplaats-nl": "NL", "trademe": "NZ",
}
_CLASSIFIED_WORDS = re.compile(
    r"\b(classifieds?|second[- ]?hand|used goods|pre[- ]?owned|local pickup|petites annonces)\b", re.IGNORECASE)


def local_only_home(domain: str | None) -> tuple[bool, str | None]:
    """(is it a classifieds / used-goods site, its home country when known)."""
    labels = _labels(domain)
    for label in labels[:-1]:
        if label in LOCAL_ONLY:
            return True, LOCAL_ONLY[label] or domain_country(domain)
    return False, None


def is_local_only(domain: str | None, categories: str | None = None) -> bool:
    """Classifieds / used-goods / local-pickup site: strictly home-country only."""
    return local_only_home(domain)[0] or bool(_CLASSIFIED_WORDS.search(categories or ""))


def store_home(domain: str | None, provider_country: str | None = None, hint: str | None = None) -> str | None:
    """The store's home country: the scout's hint, the provider's country, the LOCAL_ONLY table, the TLD; None =
    a global `.com`-style store."""
    for c in (hint, provider_country):
        if cc(c):
            return cc(c)
    return local_only_home(domain)[1] or domain_country(domain)


def home_countries(country: str | None) -> set[str]:
    """The countries whose stores are LOCAL for a user of `country`: itself + LOCAL_ALIASES."""
    c = cc(country)
    return {c, *LOCAL_ALIASES.get(c, [])} if c else set()


def local_violation(country: str | None, domain: str | None, provider_country: str | None = None, *,
                    home: str | None = None, categories: str | None = None) -> str | None:
    """Why a store may NOT be a LOCAL store of `country` (None = allowed). Every home indicator that is known
    (scout hint, provider country, LOCAL_ONLY table, domain TLD) must be the user's country or one of its aliases."""
    homes = home_countries(country)
    seen = {"scout": cc(home), "provider": cc(provider_country), "tld": domain_country(domain),
            "classifieds table": local_only_home(domain)[1]}
    for src, h in seen.items():
        if h and h not in homes:
            kind = "classifieds " if is_local_only(domain, categories) else ""
            return f"{kind}store of {h} ({src}) registered as a local store of {cc(country)}"
    return None


def local_allowed(country: str | None, domain: str | None, provider_country: str | None = None, *,
                  home: str | None = None, categories: str | None = None) -> bool:
    return local_violation(country, domain, provider_country, home=home, categories=categories) is None


def affinity_allowed(country: str | None, domain: str | None, provider_country: str | None = None, *,
                     home: str | None = None, categories: str | None = None, language: str | None = None) -> bool:
    """May this store be an AFFINITY store of `country`? Never classifieds; its home must be one of the country's
    affinity families (a store with no home, a `.com` marketplace, is global instead)."""
    if is_local_only(domain, categories):
        return False
    h = store_home(domain, provider_country, home)
    return bool(h) and h in affinity(country, language)


def shopping_region(country: str | None, currency: str | None) -> str | None:
    """The user's country, or the one their currency points to (EUR -> DE, USD -> US, MAD -> MA, ...)."""
    return cc(country) or CURRENCY_REGION.get((currency or "").upper())


def affinity(country: str | None, language: str | None = None) -> list[str]:
    """Ordered store families of the user's country AFTER local + global stores (see AFFINITY). Unknown country
    -> []."""
    c = cc(country)
    by_lang = AFFINITY_BY_LANG.get(c, {}).get((language or "").lower()[:2])
    return list(by_lang if by_lang is not None else AFFINITY.get(c, []))


# Site of a store group per family: "FR" -> amazon.fr / ebay.fr. AMAZON_OWN / EBAY_OWN: the site a country is
# served by directly (its own, or the one it is part of: AT -> amazon.de). Countries not listed there have
# none: they get the GLOBAL site (amazon.com / ebay.com), then their affinity families' sites.
AMAZON_FAMILY = {"US": "amazon.com", "CA": "amazon.ca", "MX": "amazon.com.mx", "BR": "amazon.com.br",
                 "GB": "amazon.co.uk", "DE": "amazon.de", "FR": "amazon.fr", "ES": "amazon.es", "IT": "amazon.it",
                 "NL": "amazon.nl", "PL": "amazon.pl", "SE": "amazon.se", "TR": "amazon.com.tr", "EG": "amazon.eg",
                 "AE": "amazon.ae", "SA": "amazon.sa", "IN": "amazon.in", "JP": "amazon.co.jp",
                 "AU": "amazon.com.au", "SG": "amazon.sg", "BE": "amazon.com.be"}
AMAZON_OWN = {**AMAZON_FAMILY, "UK": "amazon.co.uk", "IE": "amazon.co.uk", "AT": "amazon.de", "CH": "amazon.de",
              "LI": "amazon.de", "MC": "amazon.fr", "LU": "amazon.fr", "PT": "amazon.es"}
EBAY_FAMILY = {"US": "ebay.com", "GB": "ebay.co.uk", "IE": "ebay.ie", "DE": "ebay.de", "AT": "ebay.at",
               "CH": "ebay.ch", "FR": "ebay.fr", "ES": "ebay.es", "IT": "ebay.it", "NL": "ebay.nl",
               "PL": "ebay.pl", "CA": "ebay.ca", "AU": "ebay.com.au", "SG": "ebay.com.sg"}
EBAY_OWN = {**EBAY_FAMILY, "UK": "ebay.co.uk", "BE": "ebay.fr", "LU": "ebay.fr", "MC": "ebay.fr", "PT": "ebay.es",
            "LI": "ebay.de"}
GLOBAL_AMAZON, GLOBAL_EBAY = "amazon.com", "ebay.com"


def _provider_region(provider_country: str | None) -> str:
    return cc(provider_country)


def _site(own: dict[str, str], family: dict[str, str], glob: str, country: str | None,
          provider_country: str | None, language: str | None) -> str:
    c = cc(country)
    if c in own:
        return own[c]
    pc = _provider_region(provider_country)
    if pc in ("", "US"):  # global role (a store without country, or the .com store)
        return glob
    for fam in affinity(c, language):  # regional role: the nearest family that has such a site
        if fam in family:
            return family[fam]
    return glob


def amazon_host(country: str | None, provider_country: str | None = None, language: str | None = None) -> str:
    """The Amazon site a user's job loads. Own marketplace (US amazon.com, DE amazon.de, AT amazon.de ...) first;
    countries without one (MA, KE ...) get the GLOBAL amazon.com for the global store (amazon_com) and the nearest
    AFFINITY family's site (MA -> amazon.fr) for a regional store (amazon_de, amazon_fr ...)."""
    return _site(AMAZON_OWN, AMAZON_FAMILY, GLOBAL_AMAZON, country, provider_country, language)


def ebay_host(country: str | None, provider_country: str | None = None, language: str | None = None) -> str:
    """Same rule for eBay: own site, else the global ebay.com (the `ebay` store has no country), else a regional
    store (provider country set, e.g. `ebay_fr`) gets the affinity family's site."""
    return _site(EBAY_OWN, EBAY_FAMILY, GLOBAL_EBAY, country, provider_country, language)


def amazon_hosts(country: str | None, language: str | None = None) -> list[str]:
    """Every Amazon site a search loads for this user: [own] or [amazon.com (global), the nearest affinity
    family's site] (MA -> [amazon.com, amazon.fr])."""
    c = cc(country)
    if c in AMAZON_OWN:
        return [AMAZON_OWN[c]]
    regional = amazon_host(c, "XX", language)
    return [GLOBAL_AMAZON] + ([regional] if regional != GLOBAL_AMAZON else [])


def has_own_amazon(country: str | None) -> bool:
    return cc(country) in AMAZON_OWN


def is_global_amazon(provider: dict | None) -> bool:
    """The `.com` Amazon store: LOCAL for the US, GLOBAL for countries without an Amazon site of their own."""
    p = provider or {}
    return p.get("id") == "amazon_com" or str(p.get("domain") or "").lower().removeprefix("www.") == "amazon.com"


def preferences(country: str | None, currency: str | None, language: str | None = None) -> list[str]:
    """Ordered store regions for this user: [own, *aliases, "*", *affinity] (+ the LAST_RESORT tail)."""
    region = shopping_region(country, currency)
    if not region:
        return [GLOBAL, "US"]
    if not cc(country) and (currency or "").upper() == "EUR":
        return ["DE", GLOBAL, EURO]  # pays in EUR, no country: German stores, global, then any euro-area store
    prefs = [region, *[a for a in LOCAL_ALIASES.get(region, []) if a != region], GLOBAL]
    if region in AFFINITY or region in AFFINITY_BY_LANG:
        aff = affinity(region, language)
    elif region in EUROZONE:
        aff = ["DE", "FR"]
    else:
        aff = ["US"]
    prefs += [a for a in aff if a not in prefs]
    return prefs + REGION_PREFERENCES.get(region, [])


def _amazon_is_global(provider: dict, region: str, pool: list[dict]) -> bool:
    """The `.com` Amazon store is GLOBAL for every user outside the US whose country (or its aliases) has no
    Amazon store of its own in the pool: it loads the user's own marketplace when there is one (JP -> amazon.co.jp),
    else amazon.com (MA, KE ...), see `amazon_host`."""
    if not region or region == "US" or not is_global_amazon(provider):
        return False
    home = {region, *LOCAL_ALIASES.get(region, [])}
    return not any(cc(q.get("country")) in home and q is not provider and "amazon" in
                   (str(q.get("id") or "") + str(q.get("domain") or "")).lower() for q in pool)


_SITE_FAMILY = {host: c for fam in (AMAZON_FAMILY, EBAY_FAMILY) for c, host in fam.items()}
_SITE_FAMILY.update({"amazon.co.uk": "GB", "ebay.co.uk": "GB"})


def site_family(host: str | None) -> str | None:
    """The store family (country) of an Amazon / eBay site: amazon.fr -> FR, ebay.co.uk -> GB, amazon.com -> US."""
    h = (host or "").lower().removeprefix("www.")
    return _SITE_FAMILY.get(h)


# European Amazon / eBay sites that serve a whole region from one account (amazon_de also loads amazon.fr): only
# these registered countries can act as the carrier of another family's site
CARRIER_COUNTRIES = EUROZONE | {"PL", "SE"}


def effective_country(provider: dict, region: str = "", language: str | None = None) -> str:
    """The country a store COUNTS for in the tier logic. A regional Amazon / eBay store (`amazon_de`, `ebay_fr`)
    is a carrier of the Amazon / eBay family: for a user without that country's site it is loaded as the site of
    the user's nearest AFFINITY family (Morocco: amazon_de -> amazon.fr, family FR), so that is the family it counts
    for ("FR"), not the DE it is registered under. "" = it would load the global .com site (the global store covers
    that: the carrier is skipped, returned as "-")."""
    pc = cc(provider.get("country"))
    pid = str(provider.get("id") or "")
    if not pc or not region or pc == region or pc in home_countries(region) or pc == "US":
        return pc
    kind = "amazon" if pid.startswith("amazon") else "ebay" if pid.startswith("ebay") else None
    if not kind or pc not in CARRIER_COUNTRIES:
        return pc
    if region in (AMAZON_OWN if kind == "amazon" else EBAY_OWN):
        return pc  # the user's own site is loaded for every carrier of the family: it counts as it is registered
    host = (amazon_host if kind == "amazon" else ebay_host)(region, pc, language)
    fam = site_family(host)
    if host in (GLOBAL_AMAZON, GLOBAL_EBAY) or not fam:
        return "-"  # same page as the global store
    return fam


def _tier(provider: dict, prefs: list[str], region: str = "", pool: list[dict] | None = None,
          language: str | None = None) -> int | None:
    """Index of the first preference this store satisfies (the `.com` Amazon store is global for countries
    without an Amazon store of their own: a Moroccan user gets amazon.com in the global tier, amazon.fr in the
    affinity tier)."""
    pc = effective_country(provider, region, language)
    if pc == "-":
        return None
    if pc != cc(provider.get("country")) and pc and pool:  # a carrier (amazon_de loaded as amazon.fr)
        kind = "amazon" if str(provider.get("id") or "").startswith("amazon") else "ebay"
        same = [q for q in pool if str(q.get("id") or "").startswith(kind) and q is not provider
                and cc(q.get("country")) not in ("", "US")]
        if any(cc(q.get("country")) == pc for q in same):
            return None  # the store of that very family exists (amazon_fr): the carrier would be a duplicate page
        if any(effective_country(q, region, language) == pc and (q.get("priority") or 100, str(q.get("id")))
               < (provider.get("priority") or 100, str(provider.get("id"))) for q in same):
            return None  # one carrier is enough
    if pc == "US" and _amazon_is_global(provider, region, pool or [provider]):
        pc = ""
    for i, pref in enumerate(prefs):
        if pref == LAST_RESORT:
            continue
        if pref == ANY or (pref == GLOBAL and not pc) or (pref == EURO and pc in EUROZONE) or (pc and pc == pref):
            return i
    return None


def classify(provider: dict, country: str | None, currency: str | None, language: str | None = None,
             pool: list[dict] | None = None) -> str | None:
    """'local' | 'global' | 'affinity' | None (not meant for this user) for one store: the tier it is in."""
    prefs = preferences(country, currency, language)
    region = shopping_region(country, currency) or ""
    t = _tier(provider, prefs, region, pool, language)
    if t is None:
        return None
    cut = prefs.index(GLOBAL) if GLOBAL in prefs else len(prefs)
    if t == cut:
        return "global"
    return "local" if t < cut else "affinity"


def pick_providers(providers: list[dict], country: str | None, currency: str | None, limit: int,
                   language: str | None = None) -> list[dict]:
    """Stores for this user: local, then global, then affinity (priority order inside a tier). Stores of other
    regions are skipped (unless the table says ANY); blocked / failed stores are skipped too. Never a single store
    when other usable stores exist, and when more stores qualify than `limit`, every tier / region keeps a slot
    (one AliExpress + one Amazon + ... before a second store of the same region), affinity stores last."""
    prefs = preferences(country, currency, language)
    region = shopping_region(country, currency) or ""
    usable_all = [p for p in providers if p.get("setup_status") not in ("blocked", "failed")]
    pool = usable_all or list(providers)
    tiers = {id(p): _tier(p, prefs, region, pool, language) for p in pool}
    cut = prefs.index(LAST_RESORT) if LAST_RESORT in prefs else len(prefs)
    eligible = sorted((p for p in pool if tiers[id(p)] is not None and tiers[id(p)] < cut),
                      key=lambda p: tiers[id(p)])
    if len(eligible) < MIN_NEAR:  # AE / GB ...: only when the near regions gave fewer than 3 stores
        eligible += sorted((p for p in pool if tiers[id(p)] is not None and tiers[id(p)] > cut),
                           key=lambda p: tiers[id(p)])
    if len(eligible) < min(2, len(pool)):  # one store (or none) for the region: add the rest, nearest first
        rest = [p for p in pool if p not in eligible and not is_local_only(p.get("domain"))]  # never classifieds
        near = [p for p in rest if cc(p.get("country")) not in FAR_REGIONS]
        far = [p for p in rest if cc(p.get("country")) in FAR_REGIONS]
        eligible += near + far[: max(0, 2 - len(eligible) - len(near))]  # far stores: only to reach two
    if len(eligible) <= limit:
        return eligible
    # reserve slots: the best store of every region first (in preference order), then fill by preference
    def key(p: dict) -> str:
        t = tiers.get(id(p))
        return GLOBAL if t is not None and prefs[t] == GLOBAL else (cc(p.get("country")) or GLOBAL)

    chosen: list[dict] = []
    seen: set[str] = set()
    for p in eligible:
        region_key = key(p)
        if region_key not in seen and len(chosen) < limit:
            seen.add(region_key)
            chosen.append(p)
    for p in eligible:
        if len(chosen) >= limit:
            break
        if p not in chosen:
            chosen.append(p)
    return sorted(chosen, key=eligible.index)


# ----------------------------------------------------------------------------------------------- location constraint
# "in Morocco" / "in Casablanca" (Intent.location, added by the chat agent): the user wants stores of THAT place,
# whatever country their profile says. A city resolves to its country (stores / shipping / ranking use the country;
# the city only shows in texts).
COUNTRY_BY_NAME = {
    "morocco": "MA", "maroc": "MA", "marruecos": "MA", "marokko": "MA", "المغرب": "MA", "algeria": "DZ",
    "algerie": "DZ",
    "tunisia": "TN", "tunisie": "TN", "egypt": "EG", "egypte": "EG", "germany": "DE", "deutschland": "DE",
    "allemagne": "DE", "austria": "AT", "switzerland": "CH", "suisse": "CH", "france": "FR", "belgium": "BE",
    "belgique": "BE", "netherlands": "NL", "holland": "NL", "spain": "ES", "espagne": "ES", "espana": "ES",
    "portugal": "PT", "italy": "IT", "italie": "IT", "italia": "IT", "ireland": "IE", "uk": "GB",
    "united kingdom": "GB", "england": "GB", "britain": "GB", "usa": "US", "us": "US", "united states": "US",
    "america": "US", "canada": "CA", "mexico": "MX", "brazil": "BR", "brasil": "BR", "india": "IN",
    "uae": "AE", "emirates": "AE", "united arab emirates": "AE", "saudi arabia": "SA", "saudi": "SA", "turkey": "TR",
    "turkiye": "TR", "poland": "PL", "sweden": "SE", "japan": "JP", "australia": "AU", "singapore": "SG",
    "senegal": "SN", "nigeria": "NG", "kenya": "KE", "south africa": "ZA", "ghana": "GH", "qatar": "QA",
    "kuwait": "KW", "jordan": "JO", "lebanon": "LB", "pakistan": "PK", "china": "CN", "greece": "GR",
    "romania": "RO", "denmark": "DK", "norway": "NO", "ivory coast": "CI",
}
CITY_COUNTRY = {
    "casablanca": "MA", "rabat": "MA", "marrakech": "MA", "marrakesh": "MA", "fes": "MA", "fez": "MA", "tangier": "MA",
    "tanger": "MA", "agadir": "MA", "meknes": "MA", "oujda": "MA", "kenitra": "MA", "tetouan": "MA", "sale": "MA",
    "algiers": "DZ", "alger": "DZ", "oran": "DZ", "tunis": "TN", "sfax": "TN", "cairo": "EG", "alexandria": "EG",
    "berlin": "DE", "munich": "DE", "hamburg": "DE", "cologne": "DE", "frankfurt": "DE", "vienna": "AT",
    "zurich": "CH", "geneva": "CH", "paris": "FR", "lyon": "FR", "marseille": "FR", "toulouse": "FR",
    "brussels": "BE", "amsterdam": "NL", "madrid": "ES", "barcelona": "ES", "lisbon": "PT", "rome": "IT",
    "milan": "IT", "london": "GB", "manchester": "GB", "dublin": "IE", "new york": "US", "los angeles": "US",
    "chicago": "US", "toronto": "CA", "dubai": "AE", "abu dhabi": "AE", "riyadh": "SA", "jeddah": "SA",
    "istanbul": "TR", "ankara": "TR", "dakar": "SN", "lagos": "NG", "nairobi": "KE", "johannesburg": "ZA",
    "mumbai": "IN", "delhi": "IN", "tokyo": "JP", "sydney": "AU", "singapore city": "SG",
}


def _norm_place(text: str | None) -> str:
    import unicodedata

    t = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode() if text and re.search(
        r"[A-Za-z]", str(text)) else str(text or "")
    return re.sub(r"\s+", " ", t.strip().lower().strip(".,"))


def place_country(text: str | None) -> str | None:
    """ISO-2 country of a place name / code ("Morocco", "MA", "Casablanca", "maroc") or None."""
    t = _norm_place(text)
    if not t:
        return None
    if t in COUNTRY_BY_NAME:
        return COUNTRY_BY_NAME[t]
    if t in CITY_COUNTRY:
        return CITY_COUNTRY[t]
    return cc(t) if len(t) == 2 and t.isalpha() else None


def resolve_location(location) -> dict | None:
    """Intent.location ({country, city?, text}: a dict or an object, any part may be missing) ->
    {"country": ISO-2, "city": str | None, "text": str} or None when it names no known place."""
    if not location:
        return None
    get = location.get if isinstance(location, dict) else lambda k, d=None: getattr(location, k, d)
    country_raw, city, text = get("country"), get("city"), get("text")
    country = place_country(country_raw) or (place_country(city) if city else None) or place_country(text)
    if not country:
        return None
    city_s = str(city).strip() if city and _norm_place(city) not in COUNTRY_BY_NAME else None
    return {"country": country, "city": city_s or None, "text": str(text or country_raw or city or country)}


def intent_location(intent, raw_intent: dict | None = None) -> dict | None:
    """The resolved location of an intent. Read defensively: the field may not exist on the Intent model (older
    schema), then the raw stored intent dict is used."""
    loc = getattr(intent, "location", None)
    if not loc and isinstance(raw_intent, dict):
        loc = raw_intent.get("location")
    return resolve_location(loc)
