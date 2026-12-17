"""Which stores a user gets: the profile country (ISO-2) is the source of truth; without it, the currency decides.

REGION_PREFERENCES lists, per country, the store regions in order of preference. "*" = global stores
(providers.country is null: AliExpress, eBay, ...), "EU" = any euro-area store. Stores of regions that are not
listed are skipped (a Moroccan user never gets amazon.de results). Blocked / failed stores are always skipped.
A country that is not in the table gets [its own country, "*", "US"] (euro-area countries: [own, "*", "DE", "FR"]).
Keep this table in sync with the README ("Stores per user").
"""

GLOBAL = "*"
EURO = "EU"

EUROZONE = {"DE", "AT", "FR", "IT", "ES", "NL", "BE", "IE", "PT", "FI", "LU", "GR", "SK", "SI", "EE", "LV", "LT",
            "HR", "CY", "MT"}

REGION_PREFERENCES: dict[str, list[str]] = {
    # North Africa: global stores ship there; French / Spanish stores next
    "MA": [GLOBAL, "FR", "ES"],
    "DZ": [GLOBAL, "FR"],
    "TN": [GLOBAL, "FR"],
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
        if (pref == GLOBAL and not pc) or (pref == EURO and pc in EUROZONE) or (pc and pc == pref):
            return i
    return None


def pick_providers(providers: list[dict], country: str | None, currency: str | None, limit: int) -> list[dict]:
    """Stores for this user in REGION_PREFERENCES order (priority order inside a region). Stores of other regions
    are skipped; blocked / failed stores are skipped too. No store at all for the region -> all stores."""
    prefs = preferences(country, currency)
    tiers = {id(p): _tier(p.get("country"), prefs) for p in providers}
    eligible = sorted((p for p in providers if tiers[id(p)] is not None), key=lambda p: tiers[id(p)])
    if not eligible:  # no store for this region at all: better some results than none
        eligible = list(providers)
    usable = [p for p in eligible if p.get("setup_status") not in ("blocked", "failed")]
    eligible = usable or eligible
    return eligible[:limit]
