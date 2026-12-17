from datetime import UTC, datetime

import pytest

from app.core import intent as intent_mod
from app.core.executors import api_anything
from app.core.matching import fingerprint
from app.core.ranking import delivery_days, rank
from app.core.schedule_time import next_occurrence, validate_schedule
from app.core.schemas import DiscoverItem, DiscoverResult, Intent, PriceResult, parse_price


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("€1.299,00", 1299.0), ("$1,299.99", 1299.99), ("249", 249.0), ("249,9", 249.9), ("1.299", 1299.0),
     ("12.50 €", 12.5), (None, None), ("", None), ("free", None), (99, 99.0)],
)
def test_parse_price(raw, expected):
    assert parse_price(raw) == expected


def test_rule_based_search_with_budget():
    i = intent_mod.rule_based("Best noise-cancelling headphones under €300")
    assert i.kind == "search"
    assert i.budget_max == 300
    assert i.currency == "EUR"
    assert "headphones" in i.query and "300" not in i.query


def test_rule_based_chat_and_schedule():
    assert intent_mod.rule_based("hello!").kind == "chat"
    s = intent_mod.rule_based("every friday at 8pm check if the PS5 is under 400 euros")
    assert s.kind == "schedule"
    assert s.schedule.frequency == "weekly"
    assert s.schedule.days_of_week == [5]
    assert s.schedule.time_of_day == "20:00"
    assert s.budget_max == 400


def test_cache_key_is_stable():
    a = Intent(query="Best Sony headphones", budget_max=300)
    b = Intent(query="sony headphones!", budget_max=300.0)
    assert intent_mod.cache_key(a, "de") == intent_mod.cache_key(b, "DE")


def test_discover_result_drops_invalid_items():
    r = DiscoverResult.model_validate({"items": [
        {"title": "Good", "url": "https://x.de/p/1", "price": "€19,99"},
        {"title": "No url"},
        {"title": "Bad url", "url": "javascript:alert(1)"},
    ]})
    assert len(r.items) == 1 and r.items[0].price == 19.99


def test_fingerprint_priority():
    assert fingerprint(DiscoverItem(title="Xy", url="https://a.b/c", gtin="4548736132610")).startswith("gtin:")
    assert fingerprint(DiscoverItem(title="Xy", url="https://a.b/c", brand="Sony", model="WH-1000 XM5")) == \
        "bm:sony|wh1000xm5"
    t1 = fingerprint(DiscoverItem(title="Sony WH-1000XM5 Headphones (2025 edition)", url="https://a.b/c"))
    t2 = fingerprint(DiscoverItem(title="Headphones Sony WH-1000XM5", url="https://a.b/d"))
    assert t1 == t2


def test_api_anything_normalize_discover_and_price():
    d = api_anything.normalize("discover", {"results": [
        {"name": "Thing", "link": "https://s.com/1", "currentPrice": "€10,00", "thumbnail": "https://s.com/i.jpg"}]})
    item = DiscoverResult.model_validate(d).items[0]
    assert (item.title, item.price, item.image) == ("Thing", 10.0, "https://s.com/i.jpg")
    p = PriceResult.model_validate(api_anything.normalize("price", [{"price": "$5.50", "availability": "In stock"}]))
    assert p.price == 5.5 and p.in_stock is True


def test_delivery_days():
    assert delivery_days("1-2 days") == 1.5
    assert delivery_days("Tomorrow") == 1
    assert delivery_days("1 week") == 7
    assert delivery_days(None) is None


def test_ranking_badges_and_budget():
    products = [
        {"id": "a", "title": "Cheap", "rating": 4.0, "review_count": 100, "specs": {}},
        {"id": "b", "title": "Great", "rating": 4.8, "review_count": 20000, "specs": {}},
        {"id": "c", "title": "Over budget", "rating": 4.9, "review_count": 5000, "specs": {}},
    ]
    offers = {
        "a": [{"id": "oa", "provider_id": "p1", "price": 100, "shipping_cost": 0, "delivery_eta": "3-5 days"}],
        "b": [{"id": "ob", "provider_id": "p1", "price": 180, "shipping_cost": 0, "delivery_eta": "1 day"}],
        "c": [{"id": "oc", "provider_id": "p1", "price": 400, "shipping_cost": 0}],
    }
    ranked = rank(products, offers, {"p1": {"name": "Store", "priority": 10}}, Intent(query="x", budget_max=200))
    assert ranked[-1].product["id"] == "c"
    assert ranked[0].badge == "best_overall"
    badges = {r.product["id"]: r.badge for r in ranked}
    assert "best_price" in badges.values()
    assert all(r.reason for r in ranked)


def test_next_occurrence_daily_and_weekly():
    after = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)  # Wednesday
    d = next_occurrence("daily", "09:00", [], None, "UTC", after)
    assert d == datetime(2026, 12, 17, 9, 0, tzinfo=UTC)
    w = next_occurrence("weekly", "09:00", [5], None, "UTC", after)  # Friday
    assert w == datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    tz = next_occurrence("daily", "09:00", [], None, "Europe/Berlin", after)
    assert tz == datetime(2026, 12, 17, 8, 0, tzinfo=UTC)


def test_validate_schedule_rejects_bad_input():
    with pytest.raises(ValueError):
        validate_schedule("weekly", [], None, "UTC")
    with pytest.raises(ValueError):
        validate_schedule("custom", [], "* * * * *", "UTC")  # every minute is too often
    with pytest.raises(ValueError):
        validate_schedule("daily", [], None, "Mars/Olympus")
    validate_schedule("custom", [], "0 9 * * 1", "Europe/Paris")
