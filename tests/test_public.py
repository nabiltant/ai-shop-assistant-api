"""Public products (no login): what is shown, in which order, privacy, limits."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.agent.known_stores import is_known_host
from app.config import get_settings
from app.core import rate_limit, storefront
from app.db import repo
from tests.fake_db import FakeDB

PROVIDERS = [("jumia_ma", "Jumia", "jumia.ma", "MA"), ("ebay", "eBay", "ebay.com", None),
             ("amazon_com", "Amazon.com", "amazon.com", "US"), ("amazon_de", "Amazon.de", "amazon.de", "DE"),
             ("bestbuy", "Best Buy", "bestbuy.com", "US"), ("shady", "Shady", "shady-shop.xyz", "MA"),
             ("avito_ma", "Avito", "avito.ma", "MA"), ("kleinanzeigen_de", "Kleinanzeigen", "kleinanzeigen.de", "MA")]


GLOBAL_SHOPS = storefront._GLOBAL_SHOPS
ALL_SHOPS = GLOBAL_SHOPS | {"jumia.ma", "bestbuy.com", "avito.ma", "kleinanzeigen.de", "decathlon.ma"}


@pytest.fixture
def fake(monkeypatch):
    fake = FakeDB()
    fake.tables["providers"] = [{"id": i, "name": n, "domain": d, "country": c, "is_enabled": True, "priority": 1}
                                for i, n, d, c in PROVIDERS]
    monkeypatch.setattr(storefront, "db", fake)
    monkeypatch.setattr(repo, "db", fake)
    monkeypatch.setattr(repo, "_providers_cache", None)
    # the other tests check the feed rules with any known shop; the global-only rule has its own test below
    monkeypatch.setattr(storefront, "_GLOBAL_SHOPS", ALL_SHOPS)
    storefront.reset()
    rate_limit.reset()
    yield fake
    storefront.reset()
    rate_limit.reset()


@pytest.fixture
def client(fake, monkeypatch):
    monkeypatch.setenv("INLINE_WORKER", "false")
    monkeypatch.setenv("REDIS_URL", "")
    get_settings.cache_clear()
    from app.main import app

    with TestClient(app) as c:
        yield c
    get_settings.cache_clear()


_n = [0]


def add(fake, title, *offers, **product):
    """offers: (provider id, url, price, extra columns)."""
    _n[0] += 1
    pid = f"00000000-0000-4000-8000-{_n[0]:012d}"
    now = datetime.now(UTC).isoformat()
    fake.t("products").append({"id": pid, "title": title, "brand": None, "model": None,
                               "images": ["https://i.ebayimg.com/images/g/x/s-l500.jpg"], "rating": None,
                               "review_count": None, "description": None, **product})
    for i, (provider, url, price, extra) in enumerate(offers):
        fake.t("offers").append({"id": f"{pid}-{i}", "product_id": pid, "provider_id": provider, "url": url,
                                 "price": price, "original_price": None, "currency": "USD", "shipping_cost": None,
                                 "in_stock": None, "ships_to": {}, "last_checked_at": now, **extra})
    return pid


def jumia(n=1, price=100.0, **kw):
    return "jumia_ma", f"https://www.jumia.ma/item-{n}.html", price, {"currency": "MAD", **kw}


def ebay(n=1, price=10.0, **kw):
    return "ebay", f"https://www.ebay.com/itm/{n}", price, kw


def titles(r):
    assert r.status_code == 200, r.text
    return [i["title"] for i in r.json()["items"]]


def feed(client, **params):
    return client.get("/v1/public/products", params={"country": "MA", **params})


def test_feed_shows_special_products_only(client, fake):
    add(fake, "Plain lamp", jumia(1))
    add(fake, "Tiny discount lamp", jumia(2, 100, original_price=104))
    add(fake, "Fake old price lamp", jumia(3, 10, original_price=900))
    add(fake, "Deal blender", jumia(4, 80, original_price=100))
    add(fake, "Loved kettle", jumia(5), rating=4.6, review_count=900)
    add(fake, "Few reviews kettle", jumia(6), rating=5.0, review_count=3)
    add(fake, "Two shops drill", jumia(7, 50), ebay(7, 9))
    add(fake, "Cheaper abroad drill bit", jumia(8, 5000), ebay(8, 9))
    items = {i["title"]: i for i in feed(client).json()["items"]}
    assert {t: i["badge"] for t, i in items.items()} == {
        "Deal blender": "deal", "Loved kettle": "top_rated", "Two shops drill": "best_price"}
    assert items["Deal blender"]["original_price"] == 100 and items["Deal blender"]["price"] == 80
    fake_deal = next(i for i in feed(client, q="old price").json()["items"])
    assert fake_deal["badge"] is None and fake_deal["original_price"] is None


def test_card_and_detail_have_only_the_contract_fields(client, fake):
    pid = add(fake, "Deal blender", jumia(1, 80, original_price=100, seller="Bob", meta={"x": 1}, ships_to={
        "MA": {"ok": True, "text": "Deliver to Fatima, Casablanca", "at": "2026-12-22"}}), fingerprint="t:secret",
        ai_summary="for user 42", images=[
            "https://track.example.com/a.jpg", "javascript:alert(1)", "https://www.jumia.ma/customer/logout",
            "http://i.ebayimg.com/images/g/abc/s-l1600.jpg?set_id=8&w=400&uid=u1#x"])
    r = feed(client)
    page = r.json()
    assert set(page) == {"items", "page", "page_size", "has_more"} and page["page_size"] == 12
    assert set(page["items"][0]) == {"id", "title", "image", "price", "currency", "original_price", "badge", "rating",
                                     "review_count", "local", "url"}
    assert page["items"][0]["image"] == "https://i.ebayimg.com/images/g/abc/s-l1600.jpg?w=400"
    d = client.get(f"/v1/public/products/{pid}?country=MA")
    assert set(d.json()) == {"id", "title", "brand", "description", "images", "rating", "review_count", "offers"}
    assert set(d.json()["offers"][0]) == {"store", "price", "currency", "original_price", "url", "local", "checked_at"}
    assert d.json()["description"] is None and len(d.json()["images"]) == 1
    assert d.json()["offers"][0]["checked_at"].endswith("T00:00:00+00:00")
    for secret in ("Fatima", "secret", "user 42", "Bob", "ships_to"):
        assert secret not in r.text + d.text


def test_not_showable_offers(client, fake):
    old = (datetime.now(UTC) - timedelta(days=60)).isoformat()
    ids = [add(fake, f"Radio {n}", o) for n, o in enumerate([
        jumia(1, None), jumia(2, 0), jumia(3, in_stock=False), jumia(4, last_checked_at=old), jumia(5, currency=None),
        ("shady", "https://shady-shop.xyz/p/1", 5, {}),
        ("jumia_ma", "https://evil.example.com/p/1", 5, {}),  # a known store row with a link to somewhere else
        ("jumia_ma", "https://jumia.ma.evil.com/p/1", 5, {}), ("jumia_ma", "https://a:b@www.jumia.ma/p.html", 5, {}),
        ("jumia_ma", "javascript:alert(1)//jumia.ma", 5, {}),
        ("jumia_ma", "https://www.jumia.ma/catalog/?q=radio", 5, {}),
        ("gone_store", "https://www.jumia.ma/p.html", 5, {}),
        ("amazon_com", "https://www.amazon.com/sspa/click?url=/dp/B000000001", 5, {}),
        jumia(6, ships_to={"MA": {"ok": False}}),
        ("kleinanzeigen_de", "https://www.kleinanzeigen.de/s-anzeige/radio/1", 5, {})])]
    add(fake, "Radio ad", ("avito_ma", "https://www.avito.ma/fr/casablanca/radio_1.htm", 5, {}))  # classifieds
    good = add(fake, "Radio good", jumia(99))
    assert titles(feed(client, q="radio")) == ["Radio good"]
    for pid in ids:
        assert client.get(f"/v1/public/products/{pid}?country=MA").status_code == 404, pid
    assert client.get(f"/v1/public/products/{good}?country=MA").status_code == 200
    assert client.get("/v1/public/products/nope?country=MA").status_code == 404


def test_nearest_shops_first(client, fake):
    add(fake, "Camera far", ("bestbuy", "https://www.bestbuy.com/site/1.p?skuId=77&irclickid=abc", 1, {}))
    add(fake, "Camera world", ebay(1, 2))
    add(fake, "Camera ships", ebay(2, 3, ships_to={"MA": {"ok": True}}))
    add(fake, "Camera home", jumia(1, 9000))
    r = feed(client, q="camera")
    assert titles(r) == ["Camera home", "Camera ships", "Camera world", "Camera far"]
    assert [i["local"] for i in r.json()["items"]] == [True, True, False, False]
    assert r.json()["items"][3]["url"] == "https://www.bestbuy.com/site/1.p?skuId=77"  # no tracking
    us = titles(client.get("/v1/public/products?country=us&q=camera"))
    assert set(us[:3]) == {"Camera far", "Camera world", "Camera ships"} and us[3] == "Camera home"


def test_detail_offers(client, fake):
    pid = add(fake, "Drill", ebay(1, 10), jumia(1, 900), ebay(2, 5, ships_to={"MA": {"ok": False}}),
              ("amazon_de", "https://www.amazon.fr/dp/B0ABCDEFGH?tag=user-21", 20, {"currency": "EUR"}))
    offers = client.get(f"/v1/public/products/{pid}?country=MA").json()["offers"]
    assert [(o["store"], o["local"]) for o in offers] == [("Jumia", True), ("eBay", False), ("Amazon.fr", False)]
    assert offers[2]["url"] == "https://www.amazon.fr/dp/B0ABCDEFGH"
    fr = client.get(f"/v1/public/products/{pid}?country=FR").json()["offers"]
    assert fr[0]["store"] == "Amazon.fr" and fr[0]["local"] is True


def test_search_words(client, fake):
    add(fake, "Écouteurs Bluetooth sans fil", jumia(1), brand="Sony")
    add(fake, "Sony smart TV", jumia(2))
    add(fake, "Leather case for iPhone 15", jumia(3))
    add(fake, "Apple iPhone 15", jumia(4))
    assert titles(feed(client, q="SONY ecouteur")) == ["Écouteurs Bluetooth sans fil"]
    assert titles(feed(client, q="art")) == []  # the start of a word, not the middle of "smart"
    assert titles(feed(client, q="iphone 15")) == ["Apple iPhone 15"]
    assert titles(feed(client, q="iphone case")) == ["Leather case for iPhone 15"]
    for nasty in ("*", "%", "%%%", "_", "(),.", "title.ilike.*", "sony),or=(id.gt.0", "\\", "sony*"):
        found = titles(feed(client, q=nasty))
        assert len(found) <= 2, nasty
    assert titles(feed(client, q="   ")) == []  # blank = no search


def test_pages_and_shop_turns(client, fake):
    for n in range(20):
        add(fake, f"Watch jumia{n}", jumia(n, 50, original_price=100))
    add(fake, "Watch zz", ("jumia_ma", "https://www.decathlon.ma/p/1.html", 80, {"original_price": 100}))
    p1, p2, p3 = (feed(client, page=n) for n in (1, 2, 3))
    assert "Watch zz" in titles(p1)[:2]  # the smaller deal of the other shop is not hidden behind 20 jumia ones
    assert (len(titles(p1)), p1.json()["has_more"]) == (12, True)
    assert (len(titles(p2)), p2.json()["has_more"]) == (9, False)
    assert titles(p3) == [] and p3.json()["has_more"] is False
    assert len(set(titles(p1) + titles(p2))) == 21


@pytest.mark.parametrize("qs", ["", "country=", "country=M", "country=MAR", "country=1A", "country=MA&page=0",
                                "country=MA&page=51", "country=MA&page=x", "country=MA&q=" + "a" * 81])
def test_bad_input(client, qs):
    assert client.get(f"/v1/public/products?{qs}").status_code == 422


def test_database_is_read_once_and_a_failure_keeps_the_old_list(client, fake, monkeypatch):
    add(fake, "Deal blender", jumia(1, 80, original_price=100))
    calls = []
    real = fake.select

    async def counted(table, **kw):
        calls.append(table)
        return await real(table, **kw)

    monkeypatch.setattr(fake, "select", counted)
    for q in ("", "blender", "x", "y"):
        assert feed(client, q=q).status_code == 200
    assert calls.count("offers") == 1

    async def broken(table, **kw):
        raise storefront.DBError(500, "secret details", "select")

    monkeypatch.setattr(fake, "select", broken)
    storefront._state.loaded -= storefront.SNAPSHOT_S + 1
    assert titles(feed(client)) == ["Deal blender"]
    storefront._state.loaded -= storefront.SNAPSHOT_OLD_S
    r = feed(client)
    assert r.status_code == 502 and "secret" not in r.text


def test_rate_limit_per_address(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "public_rate_per_minute", 3)
    monkeypatch.setattr(rate_limit.time, "time", lambda: 1_800_000_000.0)

    def hit(**headers):
        sent = {k.replace("_", "-"): v for k, v in headers.items()}
        return client.get("/v1/public/products?country=MA", headers=sent)

    # the client writes a new address in front every time: only the last entry (Traefik's) counts
    codes = [hit(x_forwarded_for=f"9.9.9.{n}, 203.0.114.7").status_code for n in range(4)]
    assert codes == [200, 200, 200, 429]
    blocked = hit(x_forwarded_for="203.0.114.7", cf_connecting_ip="8.8.4.4")  # not from Cloudflare: header ignored
    assert blocked.status_code == 429 and int(blocked.headers["retry-after"]) > 0
    assert client.get("/v1/public/products/x?country=MA", headers={"x-forwarded-for": "203.0.114.7"}).status_code == 429
    assert hit(x_forwarded_for="203.0.114.8").status_code == 200
    # through Cloudflare: the visitor's address counts, not the address of the Cloudflare server
    assert [hit(x_forwarded_for="172.70.1.1", cf_connecting_ip="8.8.8.8").status_code for _ in range(4)][-1] == 429
    assert hit(x_forwarded_for="172.70.1.1", cf_connecting_ip="8.8.8.9").status_code == 200
    # one IPv6 customer = one /64
    assert [hit(x_forwarded_for=f"2001:4860:1:1::{n}").status_code for n in range(1, 5)][-1] == 429


def test_public_peer_cannot_forge_its_address():
    from starlette.requests import Request

    req = Request({"type": "http", "client": ("198.41.0.4", 1), "headers": [(b"x-forwarded-for", b"1.1.1.1"),
                                                                             (b"cf-connecting-ip", b"2.2.2.2")]})
    assert rate_limit.client_key(req) == "198.41.0.4"


def test_known_hosts():
    assert all(map(is_known_host, ("www.jumia.ma", "amazon.fr", "ebay.co.uk", "fr.aliexpress.com", "etsy.com")))
    assert not any(map(is_known_host, ("google.com", "notjumia.ma", "jumia.ma.evil.com", "amazon.evil.com", "", None)))


def test_short_and_long_searches(client, fake):
    add(fake, "Vitamin a b c d e f g h i cream", jumia(1))
    assert titles(feed(client, q="v")) == []
    assert titles(feed(client, q="vi")) == ["Vitamin a b c d e f g h i cream"]
    assert len(titles(feed(client, q="vitamin a b c d e f g zzz"))) == 1  # words after the 8th do not count


def test_lists_are_kept_and_bounded(client, fake, monkeypatch):
    add(fake, "Deal blender", jumia(1, 80, original_price=100))
    made = []
    real = storefront._find
    monkeypatch.setattr(storefront, "_find", lambda *a: made.append(a[2:]) or real(*a))
    monkeypatch.setattr(storefront, "MAX_LISTS", 3)
    monkeypatch.setattr(storefront, "MAX_COUNTRIES", 2)
    for q in ("deal blender", "BLENDER deal", "blender  deal deal"):
        assert titles(feed(client, q=q)) == ["Deal blender"]
    assert made == [("MA", ("blender", "deal"))]  # the same words: worked out once
    for c in ("US", "FR", "DE", "ES", "IT"):
        assert client.get(f"/v1/public/products?country={c}").status_code == 200
    assert len(storefront._state.lists) == 3 and len(storefront._state.picks) == 2


def test_noise_is_judged_once_per_snapshot(client, fake, monkeypatch):
    add(fake, "Leather case for iPhone 15", jumia(1))
    calls = []
    real = storefront._is_noise
    monkeypatch.setattr(storefront, "_is_noise", lambda *a: calls.append(a) or real(*a))
    for q in ("iphone", "leather", "case", "iphone 15", "leather case"):
        feed(client, q=q)
    assert len(calls) == 1


def test_absurd_prices_are_hidden(client, fake):
    pid = add(fake, "Phone X", jumia(1, 1000), jumia(2, 1100), jumia(3, 20))
    offers = client.get(f"/v1/public/products/{pid}?country=MA").json()["offers"]
    assert [o["price"] for o in offers] == [1000, 1100]
    assert feed(client, q="phone").json()["items"][0]["price"] == 1000
    # a phone's dear price can not push out the price our server read
    server = {"meta": {"source": {"by": "server", "trusted": True}}}
    pid = add(fake, "Phone Y", jumia(4, 100, **server), jumia(5, 9000))
    assert client.get(f"/v1/public/products/{pid}?country=MA").json()["offers"][0]["price"] == 100


def test_adult_products_are_never_public(client, fake):
    ids = [add(fake, t, jumia(n, 50, original_price=100)) for n, t in enumerate((
        "Silicone Vibrator rechargeable", "Sex toy for couples", "Préservatifs x12", "Butt-Plug set",
        "Lingerie ÉROTIQUE"))]
    ok = {"Unisex running shoes", "Adult bike helmet", "Nude lipstick", "Essex sofa"}
    for n, t in enumerate(ok, 50):
        add(fake, t, jumia(n, 50, original_price=100))
    assert set(titles(feed(client))) == ok
    assert titles(feed(client, q="vibrator")) == [] and titles(feed(client, q="sex toy")) == []
    assert all(client.get(f"/v1/public/products/{i}?country=MA").status_code == 404 for i in ids)


def test_feed_has_global_shops_only_but_search_finds_local_ones(client, fake, monkeypatch):
    monkeypatch.setattr(storefront, "_GLOBAL_SHOPS", GLOBAL_SHOPS)
    add(fake, "Local blender", jumia(1, 80, original_price=100))
    add(fake, "World blender", ebay(2, 8, original_price=10))
    add(fake, "Both shops blender", jumia(3, 50, original_price=100), ebay(3, 9, original_price=12))
    items = {i["title"]: i for i in feed(client).json()["items"]}
    assert set(items) == {"World blender", "Both shops blender"}
    assert items["Both shops blender"]["url"].startswith("https://www.ebay.com/")
    assert "Local blender" in titles(feed(client, q="blender"))
