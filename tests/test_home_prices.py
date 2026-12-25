"""Home-country stores (no German / French classifieds as local stores of Morocco), search pages are not products,
and price verification (AliExpress 37.49 USD card vs DH41.76 page)."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from app.agent import known_stores, onboard
from app.config import get_settings
from app.core import device_fetch as df
from app.core import fx, markets, matching, regions
from app.core.markets import apply_result, select_markets
from app.core.schemas import parse_currency, parse_price
from app.db import postgrest, repo
from tests.fake_db import FakeDB

NODE = shutil.which("node")
EXTRACTOR = Path(__file__).resolve().parent.parent / "app" / "device" / "extractor.js"


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setenv("HERMES_MODE", "mock")
    get_settings.cache_clear()
    monkeypatch.setattr(repo, "_providers_cache", None)
    f = FakeDB()
    for name in ("select", "select_one", "insert", "update", "delete", "rpc"):
        monkeypatch.setattr(postgrest.db, name, getattr(f, name))
    yield f
    get_settings.cache_clear()


def prov(pid, country, domain=None, **kw):
    return {"id": pid, "name": pid, "domain": domain or f"{pid}.example", "country": country, "priority": 50,
            "is_enabled": True, **kw}


def row(pid, country, kind="local", status="active", **kw):
    return {"provider_id": pid, "country": country, "kind": kind, "priority": 50, "status": status, "via": "server",
            "ships_to_country": None, "success_count": 0, "fail_count": 0, "consecutive_fails": 0, "notes": "",
            "search_url_template": None, "avg_relevance": None, "avg_items": None, "last_checked_at": None,
            "next_check_at": None, **kw}


# ------------------------------------------------------------------------------------------------ home country
def test_local_rule_needs_the_home_country():
    assert regions.local_allowed("MA", "avito.ma") and regions.local_allowed("MA", "jumia.ma")
    assert regions.local_allowed("MA", "kitea.com")  # .com: no home -> the scout's country decides
    assert not regions.local_allowed("MA", "kleinanzeigen.de")
    assert not regions.local_allowed("MA", "leboncoin.fr")
    assert not regions.local_allowed("MA", "x.example", "DE")  # provider country
    assert regions.local_allowed("AT", "otto.de") and regions.local_allowed("IE", "argos.co.uk")  # aliases
    assert regions.domain_country("jumia.com.eg") == "EG" and regions.domain_country("ebay.com") is None
    assert regions.domain_country("mercadolibre.com.mx") == "MX" and regions.domain_country("x.io") is None


def test_classifieds_are_home_country_only_and_never_affinity():
    for dom in ("avito.ma", "leboncoin.fr", "kleinanzeigen.de", "olx.pl", "wallapop.com", "craigslist.org"):
        assert regions.is_local_only(dom)
    assert regions.is_local_only("somesite.com", "classifieds, used")
    assert not regions.is_local_only("jumia.ma") and not regions.is_local_only("amazon.fr")
    assert not regions.affinity_allowed("MA", "leboncoin.fr")  # FR is MA's affinity family, still classifieds
    assert regions.affinity_allowed("MA", "cdiscount.com", home="FR")
    assert not regions.affinity_allowed("MA", "amazon.de")  # DE is not an affinity family of Morocco


def test_every_known_store_is_a_store_of_its_own_country():
    for country, entries in known_stores.KNOWN.items():
        got = known_stores.known_stores(country, 99)
        assert len(got) == len(entries), (country, [e[1] for e in entries if not regions.local_allowed(country, e[1])])
    ma = {s["domain"]: s for s in known_stores.known_stores("MA")}
    assert ma["avito.ma"]["local_only"] is True and ma["jumia.ma"]["local_only"] is False


def test_affinity_table_is_conservative():
    for c in ("MA", "DZ", "TN"):
        assert regions.affinity(c) == ["FR"]
    assert "DE" not in regions.affinity("MA", "fr") and "IT" not in regions.affinity("TN")
    # only the same-language partner for non-EU countries; never classifieds (checked above)
    assert regions.affinity("SA") == ["AE"] and regions.affinity("ZA") == ["GB"]


def test_placement_never_registers_foreign_stores_as_local():
    def st(domain, tier="local", **kw):
        return {"name": domain, "domain": domain, "kind": "local" if tier == "local" else "global", "tier": tier,
                "home": None, "ships": None, "template": None, "categories": "", **kw}

    p = onboard.placement
    assert p("MA", st("kleinanzeigen.de")) is None and p("MA", st("leboncoin.fr")) is None
    assert p("MA", st("avito.ma"))["kind"] == "local"
    assert p("MA", st("fnac.fr"))["tier"] == "affinity" and p("MA", st("fnac.fr"))["mcountry"] == "MA"
    assert p("MA", st("otto.de")) is None  # a German retailer: not affinity for Morocco either
    assert p("MA", st("cdiscount.com", "affinity", home="FR"))["tier"] == "affinity"
    assert p("MA", st("leboncoin.fr", "affinity", home="FR")) is None  # classifieds are never affinity
    assert p("MA", st("aliexpress.com", "global"))["mcountry"] == "*"
    assert p("MA", st("cdiscount.com", "affinity", home="FR", ships=False)) is None


async def test_register_stores_drops_the_foreign_scout_answers(fake):
    stores = [{"name": n, "domain": d, "kind": "local", "tier": "local", "home": None, "ships": None,
               "template": f"https://{d}/s?q={{q}}", "categories": c}
              for n, d, c in (("Kleinanzeigen", "kleinanzeigen.de", "classifieds"), ("Leboncoin", "leboncoin.fr", ""),
                              ("Avito", "avito.ma", "classifieds"), ("Jumia", "jumia.ma", "marketplace"))]
    await onboard.register_stores("MA", stores)
    rows = {r["provider_id"]: r for r in fake.t("provider_markets")}
    assert set(rows) == {"avito_ma", "jumia_ma"} and all(r["kind"] == "local" and r["country"] == "MA"
                                                          for r in rows.values())
    assert not any("kleinanzeigen" in p["domain"] or "leboncoin" in p["domain"] for p in fake.t("providers"))


async def test_audit_removes_foreign_locals_and_demotes_affinity(fake):
    fake.t("providers").extend([
        prov("kleinanzeigen_de", "MA", "kleinanzeigen.de"), prov("leboncoin_fr", "FR", "leboncoin.fr"),
        prov("fnac_fr", "MA", "fnac.fr"), prov("avito_ma", "MA", "avito.ma"), prov("jumia_ma", "MA", "jumia.ma"),
        prov("otto_de", "DE", "otto.de")])
    fake.t("provider_markets").extend([
        row("kleinanzeigen_de", "MA"), row("leboncoin_fr", "MA"), row("fnac_fr", "MA"), row("avito_ma", "MA"),
        row("jumia_ma", "MA"), row("otto_de", "MA"), row("otto_de", "DE"), row("otto_de", "AT")])
    found = await markets.audit_foreign_locals(fix=False)
    assert {(v["provider_id"], v["country"]): v["action"] for v in found} == {
        ("kleinanzeigen_de", "MA"): "delete", ("leboncoin_fr", "MA"): "delete", ("fnac_fr", "MA"): "demote",
        ("otto_de", "MA"): "delete"}
    assert len(fake.t("provider_markets")) == 8  # read only
    await markets.audit_foreign_locals(fix=True)
    left = {(r["provider_id"], r["country"]): r for r in fake.t("provider_markets")}
    assert ("kleinanzeigen_de", "MA") not in left and ("leboncoin_fr", "MA") not in left
    assert left[("fnac_fr", "MA")]["kind"] == "global" and "[affinity]" in left[("fnac_fr", "MA")]["notes"]
    assert ("avito_ma", "MA") in left and ("otto_de", "AT") in left and ("otto_de", "DE") in left
    assert {p["id"]: p["country"] for p in fake.t("providers")}["kleinanzeigen_de"] == "DE"
    assert await markets.audit_foreign_locals() == []  # idempotent


async def test_markets_tick_runs_the_audit(fake):
    fake.t("providers").append(prov("kleinanzeigen_de", "DE", "kleinanzeigen.de"))
    fake.t("provider_markets").append(row("kleinanzeigen_de", "MA"))
    out = await onboard.markets_tick()
    assert out["foreign_locals"] == 1 and fake.t("provider_markets") == []


def test_select_markets_ignores_a_foreign_local_row():
    providers = [prov("jumia_ma", "MA", "jumia.ma"), prov("kleinanzeigen_de", "MA", "kleinanzeigen.de"),
                 prov("aliexpress", None, "aliexpress.com")]
    rows = [row("jumia_ma", "MA"), row("kleinanzeigen_de", "MA"), row("aliexpress", "*", "global")]
    got = [p["id"] for p in select_markets(providers, rows, "MA", "MAD", False, 6).providers]
    assert "kleinanzeigen_de" not in got and "jumia_ma" in got


def test_unconfirmed_affinity_is_a_filler_of_last_resort():
    providers = [prov("jumia_ma", "MA", "jumia.ma"), prov("ebay", None, "ebay.com"), prov("cdiscount", "FR",
                 "cdiscount.com"), prov("fnac_fr", "FR", "fnac.fr")]
    rows = [row("jumia_ma", "MA"), row("ebay", "*", "global"),
            row("cdiscount", "MA", "global", ships_to_country=True), row("fnac_fr", "MA", "global")]
    got = [p["id"] for p in select_markets(providers, rows, "MA", "MAD", False, 3).providers]
    assert got == ["jumia_ma", "ebay", "cdiscount"]  # the confirmed shipper got the reserved slot, fnac is cut


# ------------------------------------------------------------------------------------------------ search pages
SEARCH_TITLES = ["Résultats de recherche pour « go pro camera » | Bricoma",
                 "Résultats de recherche pour : 'go pro camera'",
                 "Résultats de recherche pour: 'research c2 keyboard' | Electroplanet", "Search results for tv",
                 "Suchergebnisse für Handy", "\u0646\u062a\u0627\u0626\u062c \u0627\u0644\u0628\u062d\u062b"]


def test_search_page_titles_and_urls_are_detected():
    assert all(df.looks_like_search_title(t) for t in SEARCH_TITLES)
    assert not df.looks_like_search_title("GoPro HERO12 Black action camera")
    for u in ("https://www.electroplanet.ma/catalogsearch/result/?q=go+pro", "https://x.ma/search?q=a",
              "https://x.ma/recherche?controller=search&s=a", "https://x.de/suche/handy", "https://x.ma/s"):
        assert df.is_search_url(u), u
    assert not df.is_search_url("https://x.ma/gopro-hero-12.html")
    assert not df.is_search_url("https://www.google.com/shopping/product/1?q=tv")


def test_clean_item_drops_the_search_page_itself():
    page = "https://www.bricoma.ma/catalogsearch/result/?q=go+pro+camera"
    kw = {"base": page, "allowed_host": "bricoma.ma", "page_currency": "MAD", "search_url": page}
    for t in SEARCH_TITLES[:3]:
        assert df.clean_item({"title": t, "url": "https://www.bricoma.ma/x.html", "price": 10}, **kw) is None
    assert df.clean_item({"title": "GoPro HERO12 Black", "url": page, "price": 10}, **kw) is None  # the page itself
    assert df.clean_item({"title": "GoPro HERO12 Black", "url": "https://www.bricoma.ma/catalogsearch/result/?q=x",
                          "price": 10}, **kw) is None
    ok = df.clean_item({"title": "GoPro HERO12 Black", "url": "https://www.bricoma.ma/gopro-hero12.html",
                        "price": 3999}, **kw)
    assert ok and ok["price"] == 3999 and ok["currency"] == "MAD"
    # a product job's item IS the page
    prod = "https://www.bricoma.ma/gopro-hero12.html"
    assert df.clean_item({"title": "GoPro HERO12 Black", "url": prod, "price": 5}, base=prod,
                         allowed_host="bricoma.ma", page_currency="MAD")


def test_html_fallback_never_turns_a_search_page_into_a_product():
    page = "https://www.electroplanet.ma/catalogsearch/result/?q=research+c2+keyboard"
    html = ('<html><head><meta property="og:title" content="Résultats de recherche pour: \'research c2 keyboard\' | '
            'Electroplanet"><meta property="product:price:amount" content="10"></head></html>')
    assert df.parse_html(html, page, search_url=page) == []
    assert df.parse_html(html.replace("Résultats de recherche pour: 'research c2 keyboard' | Electroplanet",
                                      "Clavier Keychron C2 Pro"), "https://x.ma/clavier-c2.html",
                         search_url=page)[0]["title"] == "Clavier Keychron C2 Pro"
    job = {"url": page, "allowed_host": "electroplanet.ma", "kind": "search", "currency": "MAD"}
    values, items = df.validate_result(job, {"ok": True, "final_url": page, "html": html})
    assert items == [] and values["item_count"] == 0


def test_market_is_not_promoted_by_thin_results():
    r = {"status": "testing", "success_count": 2, "avg_relevance": 0.9, "via": "device", "notes": ""}
    assert apply_result(r, "ok", items=1, relevance_score=0.9, via="device", products=1)["status"] == "testing"
    assert apply_result(r, "ok", items=5, relevance_score=0.9, via="device", products=3)["status"] == "active"
    assert apply_result(r, "ok", items=5, relevance_score=0.9, via="device")["status"] == "active"  # unknown


# ------------------------------------------------------------------------------------------------ price parsing
PRICE_STRINGS = {"DH41.76": (41.76, "MAD"), "41.76DH": (41.76, "MAD"), "Dhs41": (41.0, "MAD"),
                 "MAD41.76": (41.76, "MAD"), "US $37.49": (37.49, "USD"), "US$37.49": (37.49, "USD"),
                 "$37.49": (37.49, "USD"), "\u20ac37,49": (37.49, "EUR")}


def test_python_parses_attached_currencies():
    for text, (value, cur) in PRICE_STRINGS.items():
        assert parse_price(text) == value and parse_currency(text) == cur, text


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_extractor_parses_attached_currencies_and_search_pages():
    code = ("const m=require(" + json.dumps(str(EXTRACTOR)) + ");const c=" + json.dumps(list(PRICE_STRINGS)) +
            ";console.log(JSON.stringify(c.map(k=>{const p=m.parsePrice(k);return [p.value,p.currency]})));"
            "console.log(JSON.stringify([" + ",".join(json.dumps(t) for t in SEARCH_TITLES)
            + "].map(m.looksLikeSearchTitle)));"
            "console.log(JSON.stringify([m.isSearchUrl('https://x.ma/catalogsearch/result/?q=a'),"
            "m.isSearchUrl('https://x.ma/gopro.html')]));"
            "const href='https://x.ma/search?q=go';"
            "console.log(JSON.stringify([m.keepListingItem({title:'GoPro HERO12 Black',url:href,price:5},href,true),"
            "m.keepListingItem({title:'GoPro HERO12',url:'https://x.ma/gopro.html',price:5},href,true),"
            "m.keepListingItem({title:'GoPro',url:'https://x.ma/gopro.html',price:null},href,true),"
            "m.keepListingItem({title:'Résultats de recherche pour go',url:'https://x.ma/a.html',price:5},href,true),"
            "m.keepListingItem({title:'GoPro HERO12 Black camera',url:'https://x.ma/b.html',price:null},href,true)]));"
            "console.log(JSON.stringify([m.aliPriceCurrency('DH41.76','USD'),m.aliPriceCurrency('37.49','USD'),"
            "m.aliPriceCurrency('37.49',null)]));")
    out = subprocess.run([NODE, "-e", code], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    prices, titles, urls, keep, ali = (json.loads(x) for x in out.stdout.splitlines())
    assert [tuple(p) for p in prices] == list(PRICE_STRINGS.values())
    assert all(titles) and urls == [True, False]
    assert keep == [False, True, False, False, True]
    assert ali[0] == {"currency": "MAD", "source": "symbol"} and ali[1] == {"currency": "USD", "source": "page"}
    assert ali[2]["currency"] is None


# ------------------------------------------------------------------------------------------------ AliExpress price
def test_aliexpress_unreadable_currency_is_never_guessed():
    job = {"url": "https://www.aliexpress.com/w/wholesale-x.html", "allowed_host": "aliexpress.com", "kind": "search",
           "currency": "USD"}
    body = {"ok": True, "final_url": job["url"], "items": [
        {"title": "Mini mechanical keyboard kit", "url": "https://www.aliexpress.com/item/1005006569223632.html",
         "price": 41.76}]}
    _, items = df.validate_result(job, body)
    assert items[0]["price"] is None and items[0]["currency"] is None  # unpriced, not "41.76 USD"
    body["items"][0] |= {"currency": "MAD", "currency_source": "symbol"}
    _, items = df.validate_result(job, body)
    assert items[0]["price"] == 41.76 and items[0]["currency"] == "MAD"


def test_clean_item_keeps_the_sku_range():
    it = df.clean_item({"title": "Mini mechanical keyboard kit", "url": "https://www.aliexpress.com/item/1.html",
                        "price": 41.76, "currency": "MAD", "currency_source": "symbol", "price_min": 31.2,
                        "price_max": 58.9}, base="https://www.aliexpress.com/item/1.html",
                       allowed_host="aliexpress.com", page_currency=None)
    assert it["price_min"] == 31.2 and it["price_max"] == 58.9


ALI = prov("aliexpress", None, "aliexpress.com")


async def _offer(fake, price=37.49, currency="USD", **kw):
    from app.core.schemas import DiscoverItem

    item = DiscoverItem(title="Mini mechanical keyboard kit", url="https://www.aliexpress.com/item/1005006569223632.html",
                        price=price, currency=currency, currency_source="symbol", **kw)
    _, offer = await matching.upsert_item(item, ALI, "MAD", "MA")
    return offer


async def test_verified_page_price_replaces_a_listing_price_off_by_9x(fake):
    offer = await _offer(fake)
    page = {"price": 41.76, "currency": "MAD", "currency_source": "symbol", "price_min": 31.2, "price_max": 58.9}
    res = await matching.apply_verified_price(offer, page, country="MA")
    assert res["action"] == "overwritten" and res["diff"] > 0.8
    row = fake.t("offers")[0]
    assert row["price"] == 41.76 and row["currency"] == "MAD"  # labelled with the page's own currency
    meta = row["meta"]
    assert meta["price_listing"]["price"] == 37.49 and meta["price_listing"]["currency"] == "USD"
    assert meta["verify"] == "overwritten" and meta["price_verified_at"]
    assert meta["price_min"] == 31.2 and meta["price_max"] == 58.9 and meta["price_range_currency"] == "MAD"
    # a MAD user sees ~41.76, a USD user ~4.1 (static fx: 1 MAD = 0.093 EUR, 1 USD = 0.92 EUR)
    assert fx.convert(row["price"], row["currency"], "MAD") == pytest.approx(41.76)
    assert fx.convert(row["price"], row["currency"], "USD") == pytest.approx(41.76 * 0.093 / 0.92, rel=1e-6)
    assert 4.0 < fx.convert(row["price"], row["currency"], "USD") < 4.4


async def test_small_difference_keeps_the_listing_price(fake):
    offer = await _offer(fake, price=40.0, currency="MAD")
    res = await matching.apply_verified_price(offer, {"price": 41.76, "currency": "MAD", "currency_source": "symbol"})
    assert res["action"] == "kept" and res["diff"] < 0.25
    row = fake.t("offers")[0]
    assert row["price"] == 40.0 and row["currency"] == "MAD" and row["meta"]["verify"] == "kept"
    assert row["meta"]["price_page"]["price"] == 41.76 and "price_listing" not in row["meta"]
    # a conversion-sized difference (USD card vs the same price in MAD) is also kept
    other = await _offer(fake, price=4.5, currency="USD", )
    res = await matching.apply_verified_price(other, {"price": 41.76, "currency": "MAD", "currency_source": "symbol"})
    assert res["action"] == "kept"


async def test_a_page_price_without_a_real_currency_is_ignored(fake):
    offer = await _offer(fake)
    for src in ("requested", "unknown", None):
        res = await matching.apply_verified_price(offer, {"price": 41.76, "currency": "USD", "currency_source": src})
        assert res["action"] == "skipped"
    assert (await matching.apply_verified_price(offer, {"price": None, "currency": "MAD",
                                                        "currency_source": "symbol"}))["action"] == "skipped"
    assert fake.t("offers")[0]["price"] == 37.49


async def test_a_later_search_does_not_write_the_card_price_over_a_verified_one(fake):
    offer = await _offer(fake)
    await matching.apply_verified_price(offer, {"price": 41.76, "currency": "MAD", "currency_source": "symbol"})
    again = await _offer(fake)  # the same listing is found again: card says 37.49 USD
    assert again["price"] == 41.76 and again["currency"] == "MAD"
    assert fake.t("offers")[0]["price"] == 41.76


def test_price_verify_store_list_and_marketplaces():
    assert all(matching.is_price_verify_store(p) for p in (
        prov("aliexpress", None, "aliexpress.com"), prov("temu_com", None, "temu.com"),
        prov("shein_com", None, "shein.com"), prov("alibaba", None, "alibaba.com"),
        prov("banggood", None, "banggood.com")))
    assert not matching.is_price_verify_store(prov("amazon_com", "US", "amazon.com"), "marketplace")
    assert not matching.is_price_verify_store(prov("ebay", None, "ebay.com"), "marketplace")
    assert not matching.is_price_verify_store(prov("jumia_ma", "MA", "jumia.ma"))
    assert matching.is_price_verify_store(prov("jumia_ma", "MA", "jumia.ma"), "onboarding MA [local]: marketplace")


def test_jobs_name_the_site_really_loaded():
    p = {"id": "amazon_de", "domain": "amazon.de", "country": "DE"}
    job = df.build_job(p, {"country": "MA", "currency": "MAD", "locale": "en"}, "search", query="tv")
    assert job["site_used"] == "amazon.fr" and job["allowed_host"] == "amazon.fr"


# ------------------------------------------------------------------------------------------------ orchestrator
async def test_verify_prices_reads_the_pages_of_marketplace_results(fake, monkeypatch):
    """Top results from PRICE_VERIFY_STORES get a phone `product` job (<= 3 at a time); the page price wins."""
    import asyncio
    from types import SimpleNamespace

    from app.core import orchestrator, ranking

    monkeypatch.setenv("PRICE_VERIFY_PARALLEL", "2")
    get_settings.cache_clear()
    amz = prov("amazon_com", "US", "amazon.com")
    fake.t("providers").extend([ALI, amz])
    offer = await _offer(fake)  # 37.49 USD
    product = fake.t("products")[0]
    other = await matching.upsert_item(
        __import__("app.core.schemas", fromlist=["DiscoverItem"]).DiscoverItem(
            title="Mini mechanical keyboard kit", url="https://www.amazon.com/dp/B0ABCDEFGH", price=50, currency="USD"),
        amz, "MAD", "MA")
    assert other[0]["id"] == product["id"]
    running, peak, created = 0, 0, []

    async def create_jobs(user_id, search_id, jobs, ttl):
        created.extend(j["url"] for j in jobs)
        return [{"id": f"job{len(created)}"} for _ in jobs]

    class Waiter:
        def __init__(self, ids, timeout, poll):
            self.ids = ids

        async def run(self):
            return None

        async def wait(self, job_id):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.01)
            running -= 1
            return {"status": "done"}

    async def take(job_id):
        return {"items": [{"title": "Mini mechanical keyboard kit", "price": 41.76, "currency": "MAD",
                           "currency_source": "symbol", "price_min": 31.2, "price_max": 58.9}]}

    monkeypatch.setattr(df, "create_jobs", create_jobs)
    monkeypatch.setattr(df, "JobWaiter", Waiter)
    monkeypatch.setattr(df, "take_result", take)
    run = SimpleNamespace(device=True, phone_wait_s=1.0, settings=get_settings(), product_ids=[product["id"]], profile={
        "country": "MA", "currency": "MAD", "locale": "fr"}, user_id="u", search_id="s", country="MA",
        providers_by_id={"aliexpress": ALI, "amazon_com": amz}, selection=None, _verify_planned=set(),
        _verify_jobs=0, _price_changed=False, ranked_calls=0, _rule_offers={})
    run._market_notes = lambda p: ""
    run._products_with_offers = lambda ids: orchestrator.repo.products_with_offers(ids)
    run._schedule_rank = lambda: None
    run._check_rule_price = lambda o, i: orchestrator.SearchRun._check_rule_price(run, o, i)
    run._apply_verified = lambda o, i: orchestrator.SearchRun._apply_verified(run, o, i)
    ranked = [ranking.Ranked(product=product, best_offer=offer, score=1.0, rank=1)]
    n = await orchestrator.SearchRun.verify_prices(run, ranked)
    assert n == 1 and len(created) == 1 and "aliexpress.com/item/1005006569223632" in created[0]  # amazon: not verified
    assert run._price_changed is True and peak <= 2
    ali_offer = next(o for o in fake.t("offers") if o["provider_id"] == "aliexpress")
    assert ali_offer["price"] == 41.76 and ali_offer["currency"] == "MAD"
    assert next(o for o in fake.t("offers") if o["provider_id"] == "amazon_com")["price"] == 50
    assert await orchestrator.SearchRun.verify_prices(run, ranked) == 0  # already verified: no second job
