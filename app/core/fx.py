"""Live exchange rates (free, no key: fawazahmed0/exchange-api) with an in-process cache and a static fallback.

Everything the backend compares or writes into user-visible text goes through here:
  - `await ensure_fresh()` at worker / API startup and at the start of each search / chat turn (cheap when fresh)
  - `to_eur()` / `convert()` / `fmt_money()` are plain sync helpers working on the last loaded snapshot
Never raises: a timeout, a bad payload or no network just means the previous rates (or the static table) stay.
"""

import asyncio
import logging
import time
from datetime import date

import httpx

log = logging.getLogger(__name__)

URLS = (
    "https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@latest/v1/currencies/eur.json",
    "https://latest.currency-api.pages.dev/v1/currencies/eur.json",
)
TTL_S = 6 * 3600  # live rates are good for 6 hours
RETRY_S = 600  # after a total failure, try again after 10 minutes
TIMEOUT_S = 5.0

# Approximate value of 1 unit in EUR; used only when no live rates could be loaded (and for codes the API lacks).
STATIC_EUR_PER_UNIT: dict[str, float] = {
    "EUR": 1.0, "USD": 0.92, "GBP": 1.17, "MAD": 0.093, "DZD": 0.0069, "TND": 0.30, "EGP": 0.019,
    "INR": 0.011, "CAD": 0.67, "AUD": 0.60, "JPY": 0.0062, "CHF": 1.05, "AED": 0.25, "SAR": 0.245,
    "PLN": 0.23, "SEK": 0.088, "TRY": 0.027, "MXN": 0.05, "BRL": 0.17, "KRW": 0.00069, "CNY": 0.13,
    "NOK": 0.086, "DKK": 0.134, "CZK": 0.040, "HUF": 0.0025, "RON": 0.20, "ZAR": 0.05, "NZD": 0.55,
    "SGD": 0.69, "HKD": 0.118, "ILS": 0.25, "QAR": 0.25, "KWD": 3.0, "NGN": 0.0006, "RUB": 0.010,
    "THB": 0.026, "IDR": 0.000057, "MYR": 0.20, "PHP": 0.016,
}
# units per 1 EUR, same orientation as the API
STATIC_RATES: dict[str, float] = {c: 1.0 / v for c, v in STATIC_EUR_PER_UNIT.items()}

_SYMBOL = {"EUR": "€", "USD": "$", "GBP": "£", "INR": "₹"}
_ZERO_DECIMALS = {"JPY", "KRW"}

_rates: dict[str, float] = dict(STATIC_RATES)
_date: str = "static"
_next_refresh: float = 0.0  # time.monotonic() after which the snapshot is stale
_lock: asyncio.Lock | None = None
_transport: httpx.AsyncBaseTransport | None = None  # tests inject httpx.MockTransport


def reset() -> None:
    """Back to the static table (tests)."""
    global _rates, _date, _next_refresh
    _rates, _date, _next_refresh = dict(STATIC_RATES), "static", 0.0


def rates_date() -> str:
    """Date of the rates in use ("YYYY-MM-DD"), or "static"."""
    return _date


def current_rates() -> dict[str, float]:
    return _rates


async def _fetch(url: str) -> tuple[str, dict[str, float]] | None:
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=_transport, follow_redirects=True) as c:
            r = await c.get(url)
        r.raise_for_status()
        data = r.json()
        raw = data["eur"]
        rates = {str(k).upper(): float(v) for k, v in raw.items() if isinstance(v, (int, float)) and v > 0}
        if len(rates) < 10 or "USD" not in rates:
            return None
        return str(data.get("date") or date.today().isoformat()), rates
    except Exception as e:  # noqa: BLE001 - never raise
        log.info("fx: %s failed: %s", url, type(e).__name__)
        return None


async def get_rates() -> dict[str, float]:
    """Units per 1 EUR (upper-case codes). Cached for 6 h; primary URL, then fallback URL, then the last good /
    static table. Never raises."""
    global _rates, _date, _next_refresh
    if time.monotonic() < _next_refresh:
        return _rates
    for url in URLS:
        got = await _fetch(url)
        if got:
            day, live = got
            _rates = {**STATIC_RATES, **live, "EUR": 1.0}  # codes the API lacks keep their static value
            _date, _next_refresh = day, time.monotonic() + TTL_S
            return _rates
    log.warning("fx: live rates unavailable, using %s rates", "last known" if _date != "static" else "static")
    _next_refresh = time.monotonic() + RETRY_S
    return _rates


async def ensure_fresh() -> None:
    """Refresh the module snapshot when it is older than the TTL (one fetch even with concurrent callers)."""
    global _lock
    if time.monotonic() < _next_refresh:
        return
    if _lock is None:
        _lock = asyncio.Lock()
    try:
        async with _lock:
            await get_rates()
    except Exception:  # noqa: BLE001
        log.exception("fx refresh failed")


def convert(amount: float | None, frm: str | None, to: str | None,
            rates: dict[str, float] | None = None) -> float | None:
    """`amount` of currency `frm` expressed in `to`. Unknown currency on either side: amount unchanged."""
    if amount is None:
        return None
    a, b = (frm or "").upper(), (to or "").upper()
    if not a or not b or a == b:
        return float(amount)
    r = rates if rates is not None else _rates
    if a not in r or b not in r:
        return float(amount)
    return float(amount) / r[a] * r[b]


def to_eur(amount: float | None, currency: str | None) -> float | None:
    """Value in EUR for comparisons, with the last loaded rates (unknown currency: unchanged)."""
    return convert(amount, currency, "EUR")


def fmt_money(amount: float | None, currency: str | None, *, trim: bool = False) -> str:
    """"€4.19", "$12.50", "£3.00", "₹650.00", "45.00 MAD", "1,249 JPY". trim=True drops ".00" of symbol prices
    ("€35")."""
    if amount is None:
        return "n/a"
    cur = (currency or "").upper()
    if cur in _ZERO_DECIMALS:
        return f"{amount:,.0f} {cur}"
    sym = _SYMBOL.get(cur)
    if sym:
        s = f"{sym}{amount:,.2f}"
        return s[:-3] if trim and s.endswith(".00") else s
    return f"{amount:,.2f} {cur}".strip()
