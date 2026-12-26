"""World shops are part of every search; other shops are a bonus; the Shopify catalog is one more, untrusted source."""

import asyncio
import json
import time
from datetime import UTC, datetime

import httpx
import pytest

from app.config import get_settings
from app.core import device_fetch, http, orchestrator, world_core
from app.core.executors import shopify_catalog
from app.core.executors.base import TaskSpec
from tests.test_pipeline import USER, _search, fake  # noqa: F401 - fake is a fixture


def prov(pid, country=None, domain=None, **kw):
    return {"id": pid, "name": pid, "domain": domain or f"{pid}.com", "country": country, "priority": 50,
            "is_enabled": True, "needs_proxy": True, "setup_status": "blocked", "api_anything_site": None, **kw}


def row(pid, country="*", status="blocked", via="none", **kw):
    return {"provider_id": pid, "country": country, "status": status, "via": via, "priority": 50,
            "kind": "global" if country == "*" else "local", "ships_to_country": None, "search_url_template": None,
            "notes": "", **kw}


WORLD = [prov("ebay"), prov("amazon_com", "US", "amazon.com"), prov("amazon_de", "DE", "amazon.de"),
         prov("amazon_fr", None, "amazon.fr"), prov("aliexpress"), prov("google_shopping", None, "google.com"),
         prov("etsy")]
LOCAL = [prov("jumia_ma", "MA", "jumia.ma"), prov("shop_ma", "MA", "shop.ma"), prov("third_ma", "MA", "third.ma"),
         prov("banggood")]
ROWS = [row(p["id"]) for p in WORLD if p["id"] not in ("amazon_com", "amazon_de")] + [
    *(row(p["id"], "MA", "active", "device", search_url_template=f"https://{p['domain']}/s?q={{q}}")
      for p in LOCAL[:3]),
    row("banggood", via="device", search_url_template="https://www.banggood.com/search/{q}.html",
        device_ok_count=2, device_fail_count=14)]
CORE = {"ebay", "aliexpress", "google_shopping", "etsy"}


def run_for(country="MA", currency="MAD", online=True, providers=None, rows=ROWS, query="phone case", **intent):
    profile = {"id": USER, "country": country, "currency": currency, "device_fetch_enabled": online,
               "device_seen_at": datetime.now(UTC).isoformat()}
    return orchestrator.SearchRun({"id": "s", "user_id": USER, "query": query, "intent": intent}, profile,
                                  [dict(p) for p in providers or WORLD + LOCAL], None, market_rows=rows)


def plan(run, limit=5):
    provs, jobs = device_fetch.plan_search(run.providers, run.profile, run.currency, limit, "phone case",
                                           picker=run._pick)
    return [p["id"] for p in provs], jobs


@pytest.mark.parametrize(("country", "currency", "amazon", "host"), [
    ("US", "USD", "amazon_com", "amazon.com"), ("DE", "EUR", "amazon_de", "amazon.de"),
    ("FR", "EUR", "amazon_fr", "amazon.fr"), ("MA", "MAD", "amazon_com", "amazon.com"),
    ("JP", "JPY", "amazon_com", "amazon.co.jp"), ("KE", "KES", "amazon_com", "amazon.com")])
@pytest.mark.parametrize("rows", [ROWS, []])
def test_every_country_gets_the_world_shops_first(country, currency, amazon, host, rows):
    ids, jobs = plan(run_for(country, currency, rows=rows))
    assert set(ids[:5]) == CORE | {amazon}  # the server is refused everywhere: the phone loads them all the same
    assert set(ids[:5]) <= set(jobs) and jobs[amazon]["allowed_host"] == host
    assert "banggood" not in ids and len([i for i in ids if i.startswith("amazon")]) == 1


def test_local_shops_are_a_bonus_after_the_core():
    run = run_for()
    ids, _ = plan(run)
    assert len(ids) == 8 and set(ids[5:]) == {"jumia_ma", "shop_ma", "third_ma"} and run._bonus_ids == set(ids[5:])
    assert set(run.selection.rows) == set(ids) - {"amazon_com"}  # the health machine still learns from every shop
    run = run_for(location={"country": "Morocco", "text": "in Morocco"})
    ids, _ = plan(run)  # "... in Morocco": the shops of that place lead and are waited for
    assert set(ids[:3]) == {"jumia_ma", "shop_ma", "third_ma"} and not run._bonus_ids
    assert set(ids[3:]) == CORE | {"amazon_com"}


@pytest.mark.parametrize("rows", [ROWS, []])
def test_three_local_places_also_without_a_phone(rows):
    provs = [{**p, "setup_status": "active"} for p in WORLD + LOCAL]
    rows = [{**r, "status": "active", "via": "server"} for r in rows]
    run = run_for(online=False, providers=provs, rows=rows)
    ids = [p["id"] for p in run.pick_providers()]
    assert len(ids) == 8 and set(ids[:5]) == CORE | {"amazon_com"} and all(i.endswith("_ma") for i in ids[5:])
    assert run._bonus_ids == set(ids[5:])


def test_a_named_place_without_a_phone_there_leads_with_its_shops():
    provs = [{**p, "setup_status": "active"} for p in WORLD + LOCAL]
    rows = [{**r, "status": "active", "via": "server"} for r in ROWS]
    run = run_for("DE", "EUR", providers=provs, rows=rows, location={"country": "Morocco", "text": "in Morocco"})
    ids = [p["id"] for p in run.pick_providers()]
    assert not run.device and all(i.endswith("_ma") for i in ids[:3]) and set(ids[3:8]) == CORE | {"amazon_com"}


def test_a_disabled_or_not_shipping_shop_and_a_named_shop():
    provs = [{**p, "is_enabled": p["id"] != "etsy"} for p in WORLD]
    rows = [r for r in ROWS if r["provider_id"] != "aliexpress"] + [row("aliexpress", "MA", ships_to_country=False)]
    ids, _ = plan(run_for(providers=provs, rows=rows))
    assert not {"etsy", "aliexpress"} & set(ids) and "ebay" in ids
    ids, _ = plan(run_for(query="phone case from etsy"))
    assert ids == ["etsy"]


def test_without_a_phone_only_shops_the_server_reaches():
    provs = [{**p, "setup_status": "active" if p["id"] in ("aliexpress", "shop_ma") else "blocked"}
             for p in WORLD + LOCAL]
    rows = [*(r for r in ROWS if r["provider_id"] != "aliexpress"), row("aliexpress", status="active", via="server")]
    ids = [p["id"] for p in run_for(online=False, providers=provs, rows=rows).pick_providers()]
    assert ids == ["aliexpress", "shop_ma"]


def test_the_wider_search_does_not_ask_a_core_shop_again():
    run = run_for("DE", "EUR")
    run._used_ids = {"amazon_de", "ebay"}
    ids = [p["id"] for p in run._more_providers()]
    assert not [i for i in ids if i.startswith(("amazon", "ebay", "banggood"))]


# ------------------------------------------------------------------ waiting
def _item(n, shop="ebay"):
    return {"title": f"Phone case model {n}", "url": f"https://www.{shop}.com/itm/{n}", "price": 5 + n,
            "currency": "EUR"}


async def _timed(monkeypatch, fake, delays, bonus, grace="0.3"):  # noqa: F811
    monkeypatch.setenv("DISCOVER_GRACE_S", grace)
    get_settings.cache_clear()
    provs = [prov(p, setup_status="active") for p in delays]
    run = run_for(online=False, providers=provs, rows=None)

    async def execute(spec):
        wait, items = delays[spec.provider["id"]]
        await asyncio.sleep(wait)
        if items == "crash":
            raise RuntimeError("broken shop")
        return {"items": items}

    def pick():
        run._bonus_ids = set(bonus)
        return provs

    monkeypatch.setattr(orchestrator, "execute", execute)
    monkeypatch.setattr(run, "pick_providers", pick)
    monkeypatch.setattr(run, "_start_enrich", lambda *a: None)
    t0 = time.monotonic()
    await run.discover()
    took = time.monotonic() - t0
    found = len(run.product_ids)
    for t in run._discover_tasks:
        t.cancel()
    return found, took


async def test_a_slow_local_shop_does_not_hold_up_the_answer(fake, monkeypatch):  # noqa: F811
    found, took = await _timed(monkeypatch, fake, {"ebay": (0.05, [_item(1)]), "local": (5, [])}, ["local"], "4")
    assert found == 1 and took < 2


async def test_a_shop_that_breaks_first_does_not_end_the_wait(fake, monkeypatch):  # noqa: F811
    found, took = await _timed(monkeypatch, fake, {"aliexpress": (0, "crash"), "local": (0, []),
                                                   "ebay": (1.0, [_item(1)])}, ["local"], "0.1")
    assert found == 1 and took < 3  # before: 0.1 s after the first failure the search went on with nothing


# ------------------------------------------------------------------ Shopify
def product(**kw):
    variant = {"id": "gid://shopify/ProductVariant/1", "url": "https://shop.example/products/a?variant=1&_gsid=x",
               "price": {"amount": 4599, "currency": "EUR"}, "availability": {"available": True}, "source": "shopify",
               "media": [{"url": "https://cdn.shopify.com/a.jpg"}], "seller": {"name": "Shop"}}
    return {"id": "p", "title": "Acme wireless headphones", "variants": [variant | kw.pop("variant", {})], **kw}


def answer(*products):
    return {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"products": list(products)}}}


@pytest.fixture
def shopify(monkeypatch):
    monkeypatch.setenv("SHOPIFY_CATALOG", "true")
    get_settings.cache_clear()
    shopify_catalog.reset()
    state = {"calls": [], "reply": lambda req: httpx.Response(200, json=answer(product()))}

    async def handler(req):
        state["calls"].append(json.loads(req.content))
        out = state["reply"](req)
        return await out if asyncio.iscoroutine(out) else out

    monkeypatch.setitem(http._clients, "shopify", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    yield state
    shopify_catalog.reset()
    get_settings.cache_clear()


async def test_shopify_request_and_cache(shopify):
    got = await shopify_catalog.search("wireless\nheadphones", "DE", "EUR", "de")
    assert got[0]["price"] == 45.99 and got[0]["currency"] == "EUR" and got[0]["ships_to_user"] is True
    assert got[0]["url"].endswith("?variant=1&_gsid=x")  # the link stays as Shopify gave it
    params = shopify["calls"][0]["params"]
    assert params["name"] == "search_catalog"
    cat = params["arguments"]["catalog"]
    assert cat["query"] == "wireless headphones" and cat["filters"] == {"ships_to": {"country": "DE"}}
    assert cat["context"] == {"address_country": "DE", "currency": "EUR", "language": "de"}
    assert await shopify_catalog.search("Wireless headphones", "DE", "EUR", "de") == got
    assert len(shopify["calls"]) == 1
    await shopify_catalog.search("wireless headphones", "FR", "EUR", "fr")
    assert len(shopify["calls"]) == 2


async def test_shopify_is_off_by_default(shopify, monkeypatch):
    monkeypatch.delenv("SHOPIFY_CATALOG")
    get_settings.cache_clear()
    assert await shopify_catalog.search("headphones", "DE", "EUR") == [] and not shopify["calls"]


@pytest.mark.parametrize(("value", "want"), [
    ({"amount": 4599, "currency": "eur"}, (45.99, "EUR")), ({"amount": 5999, "currency": "JPY"}, (5999, "JPY")),
    ({"amount": 12345, "currency": "KWD"}, (12.345, "KWD")), ({"amount": "4599", "currency": "EUR"}, (None, None)),
    ({"amount": True, "currency": "EUR"}, (None, None)), ({"amount": -5, "currency": "EUR"}, (None, None)),
    ({"amount": 5, "currency": "E\nR"}, (None, None)), ({"amount": 5}, (None, None)), ("5", (None, None))])
def test_shopify_money(value, want):
    assert shopify_catalog.money(value) == want


@pytest.mark.parametrize("url", ["http://shop.example/a", "javascript:alert(1)", "https://127.0.0.1/a", "https://[::1]/a",
                                 "https://localhost/a", "https://u:p@shop.example/a", "https://shop.example:8443/a",
                                 "https://shop.example/a\nid", "https://shop.example\\@evil.example/", None, 5])
def test_shopify_refuses_strange_links(url):
    assert shopify_catalog.parse(answer(product(variant={"url": url})), "DE") == []


def test_shopify_cleans_texts_and_leaves_broken_products_out():
    bad = [None, "x", {}, {"title": "no variants"}, product(title=5), product(title="\u202e\n"),
           product(variants=None), product(variant={"availability": {"available": False}}),
           product(variant={"source": "external"}), product(variant={"price": None})]
    ok = product(title="Acme\nheadphones\u202e" + "x" * 500, rating={"value": 9, "scale_max": 10, "count": 7}, variant={
        "media": [{"url": "https://evil.example/a.jpg"}, {"url": "https://cdn.shopify.com/b.jpg"}, "x"]})
    items = shopify_catalog.parse(answer(*bad, ok), "DE")
    assert len(items) == 1 and items[0]["images"] == ["https://cdn.shopify.com/b.jpg"]
    assert items[0]["title"].startswith("Acme headphones x") and len(items[0]["title"]) == 200
    assert items[0]["rating"] == 4.5 and items[0]["review_count"] == 7


@pytest.mark.parametrize("reply", [
    lambda r: httpx.Response(429, headers={"retry-after": "120"}), lambda r: httpx.Response(500),
    lambda r: httpx.Response(302, headers={"location": "https://evil.example"}),
    lambda r: httpx.Response(200, text="<html>"), lambda r: httpx.Response(200, json=[1]),
    lambda r: httpx.Response(200, json={"error": {"message": "Rate limit exceeded"}}),
    lambda r: httpx.Response(200, content=b" " * (shopify_catalog.MAX_BYTES + 1))])
async def test_shopify_failures_give_nothing_and_a_pause(shopify, reply):
    shopify["reply"] = reply
    assert await shopify_catalog.search("headphones", "DE", "EUR") == []
    assert await shopify_catalog.search("speakers", "DE", "EUR") == [] and len(shopify["calls"]) == 1


async def test_shopify_timeout(shopify, monkeypatch):
    monkeypatch.setenv("SHOPIFY_CATALOG_TIMEOUT_S", "0.05")
    get_settings.cache_clear()
    shopify["reply"] = lambda r: asyncio.sleep(5)
    t0 = time.monotonic()
    assert await shopify_catalog.search("headphones", "DE", "EUR") == [] and time.monotonic() - t0 < 2


async def test_shopify_products_in_a_search_never_reach_hermes_or_a_page_load(fake, shopify, monkeypatch):  # noqa: F811
    from app.core.executors import hermes, page_images

    shopify["reply"] = lambda r: httpx.Response(200, json=answer(product(
        title="Sony wireless headphones Zeta", variant={"media": []})))
    seen = []

    async def spy(spec):
        seen.append(spec.provider["id"])
        raise orchestrator.Unavailable("test")

    async def fetch(url, **kw):
        seen.append(url)
        return []

    monkeypatch.setattr(hermes, "run", spy)
    monkeypatch.setattr(page_images, "enabled", lambda: True)
    monkeypatch.setattr(page_images, "fetch_images", fetch)
    msg = await _search(fake, "wireless headphones", monkeypatch)  # every store page fails, the catalog still answers
    offers = [o for o in fake.t("offers") if o["provider_id"] == shopify_catalog.PROVIDER_ID]
    assert len(offers) == 1 and offers[0]["price"] == 45.99
    assert not fake.t("search_results")  # no photo: never shown
    assert msg["status"] == "complete" and "could not load their photos" in msg["content"]
    assert seen and not [x for x in seen if "shop" in x]
    saved = [p for p in fake.t("providers") if p["id"] == shopify_catalog.PROVIDER_ID]
    assert len(saved) == 1 and saved[0]["is_enabled"] is False  # so no search, onboarding or tracker picks it up
    assert await orchestrator.execute(TaskSpec("price", saved[0], url=offers[0]["url"])) is None


@pytest.mark.parametrize(("amount", "currency"), [(1, "EUR"), (9_999_999, "EUR"), (10 ** 15, "USD"), (5, "JPY")])
def test_shopify_skips_absurd_prices(amount, currency):
    bad = product(variant={"price": {"amount": amount, "currency": currency}})
    assert shopify_catalog.parse(answer(bad), "DE") == []


async def test_shopify_does_not_end_the_wait_for_the_stores(fake, shopify, monkeypatch):  # noqa: F811
    shopify["reply"] = lambda r: httpx.Response(200, json=answer(product(title="Phone case Zeta")))
    found, took = await _timed(monkeypatch, fake, {"ebay": (1.0, [_item(1)])}, [], "0.1")
    assert found == 2 and took >= 0.9


async def test_shopify_alone_still_answers_when_every_store_fails(fake, shopify, monkeypatch):  # noqa: F811
    async def slow(req):
        await asyncio.sleep(0.3)
        return httpx.Response(200, json=answer(product(title="Phone case Zeta")))

    shopify["reply"] = slow
    found, _ = await _timed(monkeypatch, fake, {"ebay": (0, "crash")}, [], "0.1")
    assert found == 1


async def test_shopify_is_skipped_when_the_user_named_a_shop(fake, shopify, monkeypatch):  # noqa: F811
    await _search(fake, "wireless headphones from otto", monkeypatch)
    assert not shopify["calls"]


def test_poor_phone_record():
    assert world_core.poor_on_phone({"device_ok_count": 2, "device_fail_count": 14})
    assert not world_core.poor_on_phone({"device_ok_count": 1, "device_fail_count": 3})
    assert not world_core.poor_on_phone(None)
