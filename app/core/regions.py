"""Which stores a user gets: the profile country (ISO-2) is the source of truth; without it, the currency decides.

STORE TIERS (every country, same rule; README "Store tiers and the affinity map"):
  1. LOCAL    stores of the user's own country (providers.country == user country, plus LOCAL_ALIASES: Austria
              shops at the German stores, Ireland at the British ones ...);
  2. GLOBAL   international `.com` marketplaces (providers.country is null: AliExpress, eBay, Google Shopping, ...
              plus amazon.com for countries without an Amazon site of their own);
  3. AFFINITY stores of the "store families" close to the country: AFFINITY maps country -> ordered families
              (Morocco -> FR, ES, DE, IT: the French sites are focused on France but serve francophone countries).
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
# Countries with big local stores of their own (US, DE, FR, GB, ES, IT, CA, AU, IN, JP, BR, MX, TR, AE, SA ...)
# have an empty / tiny list: local stores dominate there. Keep in sync with the README.
AFFINITY: dict[str, list[str]] = {
    # North Africa / francophone world -> the French family
    "MA": ["FR", "ES", "DE", "IT"], "DZ": ["FR", "ES", "DE"], "TN": ["FR", "IT", "DE"],
    **dict.fromkeys(_FR_AFRICA, ["FR"]),
    "BE": ["FR", "NL", "DE"], "CH": ["DE", "FR", "IT"],
    # DACH / Benelux / Nordics / Baltics / Central + Eastern Europe
    "DE": [], "AT": [], "LI": [], "NL": ["DE", "BE"], "FR": [], "LU": [],
    "SE": ["DE"], "NO": ["SE", "DE"], "DK": ["DE", "SE"], "FI": ["SE", "DE"], "IS": ["DE", "GB"],
    "EE": ["DE", "PL"], "LV": ["DE", "PL"], "LT": ["DE", "PL"], "PL": ["DE"],
    **dict.fromkeys(_EAST_EU, ["DE", "PL"]), "UA": ["PL", "DE"], "GR": ["DE", "IT"], "CY": ["GR", "GB", "DE"],
    "MT": ["IT", "GB"], "SM": ["IT"], "VA": ["IT"],
    # UK / Ireland
    "GB": [], "IE": [],
    # Iberia / Latin America
    "ES": [], "PT": ["ES"], "AD": ["ES", "FR"], "MX": ["US", "ES"], "BR": [],
    **dict.fromkeys(_LATAM, ["ES", "US"]),
    # Italy
    "IT": [],
    # North America
    "US": [], "CA": ["US"], "PR": ["US"],
    # Gulf / Middle East
    "AE": [], "SA": ["AE"], **dict.fromkeys(_GULF, ["AE", "SA"]), "EG": ["AE", "SA"],
    **dict.fromkeys(_LEVANT, ["AE", "SA"]), "TR": [], "IL": ["US", "GB"],
    # South / South-East / East Asia, Oceania
    "IN": [], **dict.fromkeys(_SOUTH_ASIA, ["IN", "AE"]), "SG": [], **dict.fromkeys(_SEA, ["SG"]),
    "HK": ["SG", "JP"], "TW": ["JP", "SG"], "JP": [], "KR": ["JP"], "AU": [], "NZ": ["AU"], "FJ": ["AU"],
    "PG": ["AU"],
    # Sub-Saharan Africa (anglophone) / CIS
    "ZA": ["GB"], **dict.fromkeys(_ANGLO_AFRICA, ["GB", "AE"]), "KZ": ["TR", "AE"], "UZ": ["TR", "AE"],
    "RU": [],
}
# Language-dependent affinity (Switzerland, Belgium): the user's language reorders / replaces the list.
AFFINITY_BY_LANG: dict[str, dict[str, list[str]]] = {
    "CH": {"fr": ["FR", "DE", "IT"], "it": ["IT", "DE", "FR"]},
    "BE": {"nl": ["NL", "FR", "DE"], "de": ["DE", "NL", "FR"]},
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


def _tier(provider: dict, prefs: list[str], region: str = "", pool: list[dict] | None = None) -> int | None:
    """Index of the first preference this store satisfies (the `.com` Amazon store is global for countries
    without an Amazon store of their own: a Moroccan user gets amazon.com in the global tier, amazon.fr in the
    affinity tier)."""
    pc = cc(provider.get("country"))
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
    t = _tier(provider, prefs, region, pool)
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
    tiers = {id(p): _tier(p, prefs, region, pool) for p in pool}
    cut = prefs.index(LAST_RESORT) if LAST_RESORT in prefs else len(prefs)
    eligible = sorted((p for p in pool if tiers[id(p)] is not None and tiers[id(p)] < cut),
                      key=lambda p: tiers[id(p)])
    if len(eligible) < MIN_NEAR:  # AE / GB ...: only when the near regions gave fewer than 3 stores
        eligible += sorted((p for p in pool if tiers[id(p)] is not None and tiers[id(p)] > cut),
                           key=lambda p: tiers[id(p)])
    if len(eligible) < min(2, len(pool)):  # one store (or none) for the region: add the rest, nearest first
        rest = [p for p in pool if p not in eligible]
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
