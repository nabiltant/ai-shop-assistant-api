"""Exchange rates: live fetch with fallback, static table, formatting, budgets and tracker in the user's currency."""

import httpx
import pytest

from app.core import fx, ranking
from app.core.schemas import Intent
from app.workers import jobs

PAYLOAD = {"date": "2026-12-18", "eur": {"mad": 11.0, "usd": 1.25, "gbp": 0.85, "jpy": 160.0, "inr": 90.0,
                                          "cad": 1.5, "aud": 1.6, "chf": 0.95, "pln": 4.3, "sek": 11.0,
                                          "aed": 4.6, "sar": 4.7, "try": 35.0, "brl": 6.0, "mxn": 20.0, "eur": 1}}


def _use(monkeypatch, handler) -> list[str]:
    calls: list[str] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return handler(request)

    monkeypatch.setattr(fx, "_transport", httpx.MockTransport(wrapped))
    fx.reset()
    return calls


async def test_primary_ok(monkeypatch):
    calls = _use(monkeypatch, lambda r: httpx.Response(200, json=PAYLOAD))
    rates = await fx.get_rates()
    assert rates["MAD"] == 11.0 and rates["EUR"] == 1.0 and fx.rates_date() == "2026-12-18"
    assert len(calls) == 1 and calls[0].startswith("https://cdn.jsdelivr.net/")
    await fx.get_rates()
    assert len(calls) == 1  # cached
    assert fx.convert(110, "MAD", "EUR") == pytest.approx(10.0)
    assert fx.to_eur(1.25, "USD") == pytest.approx(1.0)
    assert fx.convert(10, "EUR", "MAD") == pytest.approx(110.0)
    assert fx.convert(125, "USD", "MAD") == pytest.approx(1100.0)


async def test_primary_fails_uses_fallback(monkeypatch):
    def handler(r: httpx.Request) -> httpx.Response:
        return httpx.Response(500) if "jsdelivr" in str(r.url) else httpx.Response(200, json=PAYLOAD)

    calls = _use(monkeypatch, handler)
    await fx.ensure_fresh()
    assert fx.rates_date() == "2026-12-18" and calls[-1].startswith("https://latest.currency-api.pages.dev/")
    assert fx.current_rates()["USD"] == 1.25


async def test_both_fail_uses_static(monkeypatch):
    def handler(r: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("down")

    _use(monkeypatch, handler)
    rates = await fx.get_rates()  # never raises
    assert fx.rates_date() == "static" and rates["MAD"] == pytest.approx(1 / 0.093)
    assert fx.to_eur(100, "MAD") == pytest.approx(9.3)
    for code in ("MAD", "DZD", "TND", "EGP", "AED", "SAR", "INR", "JPY", "CAD", "TRY", "CHF", "AUD", "BRL", "MXN",
                 "PLN", "SEK"):
        assert code in rates


async def test_bad_payload_keeps_static(monkeypatch):
    _use(monkeypatch, lambda r: httpx.Response(200, json={"oops": 1}))
    await fx.get_rates()
    assert fx.rates_date() == "static"


def test_fmt_money():
    assert fx.fmt_money(4.19, "EUR") == "€4.19"
    assert fx.fmt_money(12.5, "USD") == "$12.50"
    assert fx.fmt_money(45, "MAD") == "45.00 MAD"
    assert fx.fmt_money(1249, "JPY") == "1,249 JPY"
    assert fx.fmt_money(3, "GBP") == "£3.00" and fx.fmt_money(650, "INR") == "₹650.00"
    assert fx.fmt_money(35, "EUR", trim=True) == "€35" and fx.fmt_money(None, "EUR") == "n/a"


def test_budget_is_applied_in_the_budget_currency(monkeypatch):
    """Budget 500 MAD (~46 EUR): a 40 EUR offer fits, a 60 EUR offer is penalised."""
    _use(monkeypatch, lambda r: httpx.Response(200, json=PAYLOAD))
    fx._rates.update({"MAD": 11.0})  # 1 EUR = 11 MAD
    products = [{"id": "a", "title": "A", "rating": 4.5, "review_count": 500},
                {"id": "b", "title": "B", "rating": 4.5, "review_count": 500}]
    offers = {"a": [{"id": "oa", "provider_id": "x", "price": 40.0, "currency": "EUR"}],
              "b": [{"id": "ob", "provider_id": "x", "price": 60.0, "currency": "EUR"}]}
    intent = Intent(query="x", budget_max=500, currency="MAD")
    rows = {r.product["id"]: r for r in ranking.rank(products, offers, {}, intent, "MAD")}
    assert rows["a"].parts["price"] == 1.0 and rows["b"].parts["price"] == 0.0  # b: over budget
    intent_big = Intent(query="x", budget_max=1000, currency="MAD")  # ~91 EUR: both fit
    rows = {r.product["id"]: r for r in ranking.rank(products, offers, {}, intent_big, "MAD")}
    assert rows["b"].parts["price"] == 0.0  # lowest-priced is 1.0, the other the worst of two but not penalised
    assert "MAD" in rows["a"].reason and "€" not in rows["a"].reason


def _tracked(**kw) -> dict:
    return {"id": "t1", "user_id": "u1", "product_id": "p1", "currency": "MAD", "target_price": 500.0,
            "last_seen_price": None, "lowest_seen_price": None, "notify_any_drop": True,
            "notify_back_in_stock": False, "last_notified_at": None, "last_checked_at": None, **kw}


@pytest.fixture
def alerts(monkeypatch):
    sent: list[tuple] = []

    async def notify(user_id, kind, title, body, **kw):
        sent.append((kind, body))

    updates: list[dict] = []

    async def update(table, values, filters):
        updates.append(values)

    monkeypatch.setattr(jobs, "notify_and_push", notify)
    monkeypatch.setattr(jobs.db, "update", update)
    return sent, updates


async def test_tracker_compares_in_the_tracked_currency(monkeypatch, alerts):
    sent, updates = alerts
    _use(monkeypatch, lambda r: httpx.Response(200, json=PAYLOAD))
    await fx.get_rates()  # 1 EUR = 11 MAD
    product = {"id": "p1", "title": "Argan oil"}
    # 40 EUR = 440 MAD <= target 500 MAD -> alert (a raw comparison 40 <= 500 would also pass: use 60 EUR)
    offer = {"id": "o", "provider_id": "x", "price": 40.0, "currency": "EUR", "shipping_cost": 0, "in_stock": True}
    assert await jobs._evaluate_alert(_tracked(), product, [offer]) == 1
    assert sent[0][0] == "target_reached" and "440.00 MAD" in sent[0][1] and updates[-1]["last_seen_price"] == 440.0
    # 50 EUR = 550 MAD > target 500 MAD: no alert although 50 < 500 numerically
    sent.clear()
    assert await jobs._evaluate_alert(_tracked(), product, [{**offer, "price": 50.0}]) == 0 and not sent
    # offer in USD: 10 USD = 88 MAD
    assert await jobs._evaluate_alert(_tracked(), product, [{**offer, "price": 10.0, "currency": "USD"}]) == 1
    assert "88.00 MAD" in sent[-1][1]
    # price drop is worded in the tracked currency too
    sent.clear()
    assert await jobs._evaluate_alert(_tracked(target_price=None, last_seen_price=800.0), product, [offer]) == 1
    assert sent[0][0] == "price_drop" and "440.00 MAD" in sent[0][1]
