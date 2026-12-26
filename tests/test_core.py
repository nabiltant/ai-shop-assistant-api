from datetime import UTC, datetime

import pytest

from app.core import intent as intent_mod
from app.core.executors import api_anything
from app.core.matching import fingerprint
from app.core.ranking import delivery_days, rank
from app.core.schedule_time import next_occurrence, validate_schedule
from app.core.schemas import (
    DiscoverItem,
    DiscoverResult,
    ImagesResult,
    Intent,
    PriceResult,
    clean_images,
    parse_price,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("€1.299,00", 1299.0), ("$1,299.99", 1299.99), ("249", 249.0), ("249,9", 249.9), ("1.299", 1299.0),
     ("12.50 €", 12.5), (None, None), ("", None), ("free", None), (99, 99.0)],
)
def test_parse_price(raw, expected):
    assert parse_price(raw) == expected


def test_rule_based_search_with_budget():
    i = intent_mod.rule_based("Best noise-cancelling headphones under €300")
    assert i.kind == "research"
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


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("hello", "chat"), ("Hello!", "chat"), ("hey there", "chat"), ("thanks", "chat"),
        ("thank you so much!", "chat"), ("what can you do", "chat"), ("who are you?", "chat"), ("help", "chat"),
        ("how are you?", "chat"), ("ok", "chat"), ("what is the capital of france", "chat"),
        ("I want to talk", "chat"), ("I want to watch a movie", "chat"), ("thanks for the gift", "chat"),
        ("under 200 euro", "chat"),
        ("iphone 15 pro", "research"), ("best headphones under 200 euro", "research"),
        ("i need running shoes", "research"), ("rtx 4070", "research"), ("sony wh-1000xm5", "research"),
        ("i need a new watch", "research"), ("hi, I need a laptop", "research"), ("gaming laptop 1000€", "research"),
        ("what's the best phone for photos?", "research"), ("can you help me find a vacuum", "research"),
        ("samsung galaxy s24 vs pixel 8", "research"), ("coffee machine under 300", "research"),
        ("every morning check the XM5 price", "schedule"),
        ("every friday at 8pm check if the PS5 is under 400 euros", "schedule"),
    ],
)
def test_classifier(text, kind):
    assert intent_mod.rule_based(text).kind == kind


def test_classifier_extracts_product_details():
    i = intent_mod.rule_based("best headphones under 200 euro", "USD")
    assert (i.query, i.budget_max, i.currency, i.category) == ("headphones", 200, "EUR", "electronics")
    i = intent_mod.rule_based("iphone 15 pro")
    assert i.brands == ["Apple"] and intent_mod.offer_title(i.query) == "iPhone 15 Pro"
    s = intent_mod.rule_based("every morning check the XM5 price")
    assert s.schedule.frequency == "daily" and s.schedule.time_of_day == "09:00" and "xm5" in s.query
    assert intent_mod.rule_based("nike air max 90").budget_max is None
    assert intent_mod.chat_topic("hello") == "greeting" and intent_mod.chat_topic("what can you do") == "about"


def test_old_search_kind_still_parses():
    assert Intent.model_validate({"kind": "search", "query": "x"}).kind == "research"


def test_clean_images():
    imgs = clean_images([
        "//m.media-amazon.com/images/I/71abc._AC_US40_.jpg", "https://m.media-amazon.com/images/I/71abc._SX679_.jpg",
        "http://cdn.shop.example/p/nike-logo-tshirt.jpg", "https://cdn.shop.example/img/logo.png",
        "https://cdn.shop.example/sprite.png", "https://cdn.shop.example/a.svg", "https://cdn.shop.example/40x40/a.jpg",
        "https://cdn.shop.example/a.jpg?w=50", {"url": "https://cdn.shop.example/z.webp"}, "/relative.jpg",
    ])
    assert imgs == ["https://m.media-amazon.com/images/I/71abc.jpg", "https://cdn.shop.example/p/nike-logo-tshirt.jpg",
                    "https://cdn.shop.example/z.webp"]
    assert ImagesResult.model_validate({"images": ["https://a.b/1.jpg", "https://a.b/1.jpg"]}).images == \
        ["https://a.b/1.jpg"]


def test_discover_keeps_every_image():
    d = api_anything.normalize("discover", [{"title": "Thing", "url": "/p/1", "image": "/img/main.jpg",
                                             "images": ["/img/main.jpg", "//cdn.x.de/2.jpg", {"src": "/img/3.jpg"}]}],
                               "shop.example")
    item = DiscoverResult.model_validate(d).items[0]
    assert item.image == "https://www.shop.example/img/main.jpg"
    assert item.images == ["https://www.shop.example/img/main.jpg", "https://cdn.x.de/2.jpg",
                           "https://www.shop.example/img/3.jpg"]


def test_pick_providers_uses_currency_when_country_missing():
    from app.core.orchestrator import pick_providers

    provs = [
        {"id": "amazon_in", "country": "IN"}, {"id": "amazon_ca", "country": "CA"},
        {"id": "amazon_de", "country": "DE"}, {"id": "ebay", "country": None},
        {"id": "otto_de", "country": "DE", "setup_status": "blocked"}, {"id": "amazon_fr", "country": "FR"},
        {"id": "amazon_com", "country": "US"}, {"id": "amazon_uk", "country": "UK"},
    ]
    ids = [p["id"] for p in pick_providers(provs, None, "EUR", 10)]
    assert ids == ["amazon_de", "ebay", "amazon_fr"]
    assert [p["id"] for p in pick_providers(provs, None, "USD", 10)] == ["amazon_com", "ebay"]
    assert [p["id"] for p in pick_providers(provs, None, "GBP", 10)] == ["amazon_uk", "ebay"]
    assert [p["id"] for p in pick_providers(provs, "IN", "EUR", 10)] == ["amazon_in", "ebay"]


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
    assert "c" not in [r.product["id"] for r in ranked]  # above the maximum: not shown
    assert ranked[0].badge == "best_overall"
    badges = {r.product["id"]: r.badge for r in ranked}
    assert "best_price" in badges.values()
    assert all(r.reason for r in ranked)
    assert not any("Store" in r.reason for r in ranked)  # white-label: no store names


def test_answer_is_white_label():
    from app.core import writer

    products = [{"id": "a", "title": "Sony WH-1000XM5 Wireless Headphones", "rating": 4.7, "review_count": 900,
                 "specs": {}}]
    offers = {"a": [
        {"id": "o1", "provider_id": "amazon_de", "price": 279, "currency": "EUR", "shipping_cost": 0},
        {"id": "o2", "provider_id": "mediamarkt_de", "price": 299, "currency": "EUR"},
    ]}
    provs = {"amazon_de": {"name": "Amazon.de", "domain": "amazon.de", "priority": 10},
             "mediamarkt_de": {"name": "MediaMarkt", "domain": "mediamarkt.de", "priority": 20}}
    ranked = rank(products, offers, provs, Intent(query="headphones"))
    text = writer.template_answer("headphones", ranked, provs)
    assert "2 offers from 2 trusted stores" in text
    for p in provs.values():
        assert p["name"].lower() not in text.lower() and p["domain"] not in text.lower()
        assert p["name"].lower() not in ranked[0].reason.lower()
    assert "lowest of 2 stores" in ranked[0].reason
    assert writer.scrub_stores("Get it at Amazon.de or on mediamarkt.de", provs) == \
        "Get it at a trusted store or on a trusted store"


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
