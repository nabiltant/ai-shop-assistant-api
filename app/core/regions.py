"""Which stores a user gets: the profile country (ISO-2) is the source of truth; without it, the currency decides.

REGION_PREFERENCES lists, per country, the store regions in order of preference. "*" = global stores
(providers.country is null: AliExpress, eBay, ...), "EU" = any euro-area store. Stores of regions that are not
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

REGION_PREFERENCES: dict[str, list[str]] = {
    # North Africa: global stores ship there; French / Spanish stores next
    "MA": [GLOBAL, "FR", "ES", "DE", "IT", "NL", LAST_RESORT, "AE", "GB"],
    "DZ": [GLOBAL, "FR", "ES", "DE", "IT", "NL", LAST_RESORT, "AE", "GB"],
    "TN": [GLOBAL, "FR", "DE", "ES", "IT", "NL", LAST_RESORT, "AE", "GB"],
    "EG": [GLOBAL, "AE", "DE", "FR", "IT", "ES", "NL", LAST_RESORT, "GB"],
    # DACH
    "DE": ["DE", GLOBAL],
    "AT": ["AT", "DE", GLOBAL],
    "CH": ["CH", "DE", GLOBAL],
    # France / Benelux
    "FR": ["FR", GLOBAL],
    "BE": ["BE", "FR", GLOBAL],
    "LU": ["LU", "FR", "DE", GLOBAL],
    "NL": ["NL", "DE", GLOBAL],
    # others
    "ES": ["ES", GLOBAL],
    "IT": ["IT", GLOBAL],
    "GB": ["GB", GLOBAL],
    "IE": ["IE", "GB", GLOBAL],
    "US": ["US", GLOBAL],
    "CA": ["CA", GLOBAL],
    "IN": ["IN", GLOBAL],
    "AE": ["AE", GLOBAL],
    "SA": ["SA", "AE", GLOBAL],
}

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


def preferences(country: str | None, currency: str | None) -> list[str]:
    """Ordered store regions for this user."""
    region = shopping_region(country, currency)
    if not region:
        return [GLOBAL, "US"]
    if not cc(country) and (currency or "").upper() == "EUR":
        return ["DE", GLOBAL, EURO]  # pays in EUR, no country: German stores, global, then any euro-area store
    if region in REGION_PREFERENCES:
        return REGION_PREFERENCES[region]
    if region in EUROZONE:
        return [region, GLOBAL, "DE", "FR"]
    return [region, GLOBAL, "US"]


def _tier(provider_country: str | None, prefs: list[str]) -> int | None:
    pc = cc(provider_country)
    for i, pref in enumerate(prefs):
        if pref == LAST_RESORT:
            continue
        if pref == ANY or (pref == GLOBAL and not pc) or (pref == EURO and pc in EUROZONE) or (pc and pc == pref):
            return i
    return None


def pick_providers(providers: list[dict], country: str | None, currency: str | None, limit: int) -> list[dict]:
    """Stores for this user in REGION_PREFERENCES order (priority order inside a region). Stores of other regions
    are skipped (unless the table says ANY); blocked / failed stores are skipped too. Never a single store when
    other usable stores exist, and when more stores qualify than `limit`, every region keeps a slot (one
    AliExpress + one Amazon + ... before a second store of the same region)."""
    prefs = preferences(country, currency)
    usable_all = [p for p in providers if p.get("setup_status") not in ("blocked", "failed")]
    pool = usable_all or list(providers)
    tiers = {id(p): _tier(p.get("country"), prefs) for p in pool}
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
    chosen: list[dict] = []
    seen: set[str] = set()
    for p in eligible:
        region = cc(p.get("country")) or GLOBAL
        if region not in seen and len(chosen) < limit:
            seen.add(region)
            chosen.append(p)
    for p in eligible:
        if len(chosen) >= limit:
            break
        if p not in chosen:
            chosen.append(p)
    return sorted(chosen, key=eligible.index)
