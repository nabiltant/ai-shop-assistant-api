"""Currency never decides whether a search returns products: canonical job currencies, the fallback chain,
unpriced listings still ranked, budgets / displays converted through fx."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from app.core import device_fetch as df
from app.core import fx, matching, ranking
from app.core.schemas import DiscoverItem, Intent
from app.db import postgrest
from tests.fake_db import FakeDB
from tests.test_device import BY_ID, _profile

ALI = {"id": "aliexpress", "name": "AliExpress", "domain": "aliexpress.com", "country": None, "priority": 60}
AMZ = {"id": "amazon_de", "name": "Amazon.de", "domain": "amazon.de", "country": "DE", "priority": 10}
GOOG = {"id": "google_shopping", "name": "Google", "domain": "google.com", "country": None, "priority": 5}


# ------------------------------------------------------------------------------------------------ jobs
@pytest.mark.parametrize("country,cur", [("MA", "MAD"), ("DZ", "DZD"), ("US", "USD"), ("DE", "EUR"), ("FR", "EUR"),
                                         ("JP", "JPY")])
def test_jobs_never_request_the_users_currency(country, cur):
    p = _profile(country, cur)
    for pid in ("amazon_de", "amazon_com", "aliexpress", "ebay", "google_shopping"):
        for kind, kw in (("search", {"query": "earbuds"}),):
            job = df.build_job(BY_ID[pid], p, kind, **kw)
            assert job, pid
            if country in ("MA", "DZ"):
                assert job["currency"] != cur, (country, pid, job["currency"])
                assert cur not in json.dumps(job["cookies"]), (country, pid)
            assert job["currency"] in df.fx.STATIC_EUR_PER_UNIT
    ali = df.build_job(BY_ID["aliexpress"], p, query="x")
    assert ali["currency"] == "USD" and "c_tp=USD" in ali["cookies"][0]["value"]


def test_canonical_currency_table():
    p = _profile("MA", "MAD")
    fr = df.build_job(BY_ID["amazon_de"], p, query="x")  # Morocco -> amazon.fr
    assert fr["allowed_host"] == "amazon.fr" and fr["currency"] == "EUR"
    assert {"name": "i18n-prefs", "value": "EUR", "domain": ".amazon.fr", "path": "/"} in fr["cookies"]
    assert df.build_job(BY_ID["amazon_com"], p, query="x")["currency"] == "USD"
    for host, cur in {"amazon.co.uk": "GBP", "amazon.ca": "CAD", "amazon.in": "INR", "amazon.ae": "AED",
                      "amazon.sa": "SAR", "amazon.eg": "EGP", "amazon.com.tr": "TRY", "amazon.co.jp": "JPY",
                      "amazon.com.au": "AUD", "amazon.de": "EUR", "amazon.it": "EUR", "amazon.es": "EUR",
                      "amazon.nl": "EUR", "amazon.com": "USD", "ebay.fr": "EUR", "ebay.de": "EUR",
                      "ebay.com": "USD", "ebay.co.uk": "GBP"}.items():
        assert df.host_currency(host) == cur, host
    assert df.host_currency("aliexpress.com") is None and df.host_currency("jumia.ma") is None
    prod = df.build_job(BY_ID["aliexpress"], p, "product", url="https://fr.aliexpress.com/item/1005001234567.html")
    assert prod["currency"] == "USD" and "c_tp=USD" in prod["cookies"][0]["value"]


# ------------------------------------------------------------------------------------------------ chain
def _job(provider, host, cur):
    return {"provider_id": provider["id"], "url": f"https://www.{host}/s?k=x", "allowed_host": host, "currency": cur}


def _validate(job, items, page_currency=None, source=None):
    body = {"ok": True, "final_url": job["url"], "page_currency": page_currency, "page_currency_source": source,
            "items": items}
    return df.validate_result(job, body)[1]


def test_fallback_chain_page_then_host_then_requested():
    ali = _job(ALI, "aliexpress.com", "USD")
    items = _validate(ali, [{"title": f"Running shoes {i}", "url": f"https://www.aliexpress.com/item/100500{i:07d}.html",
                             "price": 20 + i} for i in range(20)])
    # AliExpress may ignore the currency cookie (a Moroccan phone is served DH): NEVER label an unreadable price with
    # the requested currency (production: 41.76 MAD stored as 37.49 USD = 385 MAD). The listing stays, unpriced.
    assert len(items) == 20 and all(i["price"] is None and i["currency"] is None for i in items)
    # a price that carries its own currency is kept as read
    items = _validate(ali, [{"title": "Running shoes", "url": "https://www.aliexpress.com/item/1005000000001.html",
                             "price": 41.76, "currency": "MAD", "currency_source": "symbol"}])
    assert items[0]["currency"] == "MAD" and items[0]["currency_source"] == "symbol" and items[0]["price"] == 41.76
    # amazon.fr: host-native EUR even when the request said otherwise
    amz = _job(AMZ, "amazon.fr", "USD")
    items = _validate(amz, [{"title": "Steamer", "url": "https://www.amazon.fr/dp/B0ABCDEFGH", "price": 30}])
    assert items[0]["currency"] == "EUR" and items[0]["currency_source"] == "host"
    # the filled-in currencies never become the job's page currency
    body = {"ok": True, "final_url": amz["url"], "items": [{"title": "Steamer", "price": 3,
                                                           "url": "https://www.amazon.fr/dp/B0ABCDEFGH"}]}
    assert df.validate_result(amz, body)[0]["page_currency"] is None


def test_unreadable_currency_keeps_the_listing_without_a_price():
    goog = _job(GOOG, "google.com", "EUR")
    items = _validate(goog, [{"title": "Steamer", "url": "https://www.google.com/shopping/product/1"},
                             {"title": "Steamer 2", "url": "https://www.google.com/shopping/product/2", "price": 5}])
    assert [i["price"] for i in items] == [None, None]  # no host / requested fallback for Google


# ------------------------------------------------------------------------------------------------ results
@pytest.fixture
def fake(monkeypatch):
    f = FakeDB()
    for name in ("select", "select_one", "insert", "update", "delete", "rpc"):
        monkeypatch.setattr(postgrest.db, name, getattr(f, name))
    return f


async def _offers(fake, provider, items, user_cur="MAD"):
    ids = []
    for it in items:
        product, _ = await matching.upsert_item(DiscoverItem(**it), provider, user_cur, "MA")
        ids.append(product["id"])
    rows = await fake.select("products")
    offers = {}
    for o in await fake.select("offers"):
        offers.setdefault(o["product_id"], []).append(o)
    return rows, offers


async def test_every_item_without_a_currency_still_ranks(fake):
    """Production MAD case: a store returns 20 raw items, none with a readable currency -> results anyway."""
    ali = _job(ALI, "aliexpress.com", "USD")
    raw = [{"title": f"Leather shoes model {i} men", "url": f"https://www.aliexpress.com/item/100500{i:07d}.html",
            "price": 15 + i, "currency": "USD", "currency_source": "symbol"} for i in range(20)]
    raw += [{"title": f"Leather shoes classic {i} men", "url": f"https://www.aliexpress.com/item/200500{i:07d}.html"}
            for i in range(3)]  # listings with no price at all
    items = _validate(ali, raw)
    products, offers = await _offers(fake, ALI, items)
    assert {o["currency"] for offs in offers.values() for o in offs if o["price"] is not None} == {"USD"}
    assert {o["currency_source"] for offs in offers.values() for o in offs} <= {"unknown", "symbol"}  # DB constraint
    ranked = ranking.rank(products, offers, {"aliexpress": ALI}, Intent(query="leather shoes men"), "MAD", "MA")
    assert 0 < len(ranked) <= 10
    flags = [ranking._has_price(r) for r in ranked]
    assert flags == sorted(flags, reverse=True)  # priced first
    # shown in the user's currency through fx (static table: 1 USD = 0.92 EUR = ~9.9 MAD)
    best = ranked[0].best_offer
    assert ranking.user_money(best["price"], best["currency"], "MAD").endswith("MAD")
    assert fx.convert(10, "USD", "MAD") == pytest.approx(10 * 0.92 / 0.093, rel=1e-6)


async def test_only_unpriced_listings_are_still_results(fake):
    goog = _job(GOOG, "google.com", "EUR")
    items = _validate(goog, [{"title": f"Garment steamer {i} 1800W", "url": f"https://www.google.com/shopping/product/{i}"}
                             for i in range(4)])
    products, offers = await _offers(fake, GOOG, items)
    ranked = ranking.rank(products, offers, {"google_shopping": GOOG}, Intent(query="garment steamer"), "MAD", "MA")
    assert len(ranked) == 4 and all(r.best_offer and r.best_offer["price"] is None for r in ranked)
    assert ranked[0].badge == "best_overall"


async def test_budget_in_mad_filters_eur_and_usd_offers_through_fx(fake):
    p1 = {"id": "p1", "title": "Sony WH-1000XM5 headphones"}
    p2 = {"id": "p2", "title": "Sony WH-CH520 headphones"}
    offers = {"p1": [{"id": "o1", "product_id": "p1", "provider_id": "amazon_de", "price": 300.0, "currency": "EUR"}],
              "p2": [{"id": "o2", "product_id": "p2", "provider_id": "amazon_de", "price": 60.0, "currency": "USD"}]}
    ranked = ranking.rank([p1, p2], offers, {"amazon_de": AMZ},
                          Intent(query="sony headphones", budget_max=1000, currency="MAD"), "MAD", "MA")
    assert [r.product["id"] for r in ranked][0] == "p2"  # 300 EUR ~ 3200 MAD is over the 1000 MAD budget


# ------------------------------------------------------------------------------------------------ extractor
NODE = shutil.which("node")
EXTRACTOR = Path(__file__).resolve().parent.parent / "app" / "device" / "extractor.js"


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_extractor_reads_every_price_format():
    cases = {
        "MAD 45,90": (45.9, "MAD"), "45,90 MAD": (45.9, "MAD"), "45,90 Dhs": (45.9, "MAD"), "Dhs 45": (45, "MAD"),
        "DH 45,90": (45.9, "MAD"), "45.90 DH": (45.9, "MAD"), "45,90 \u062f.\u0645.": (45.9, "MAD"),
        "\u062f.\u0645. 45": (45, "MAD"), "45 \u062f\u0631\u0647\u0645": (45, "MAD"),
        "\u0664\u0665\u066b\u0669\u0660 \u062f.\u0645.": (45.9, "MAD"),
        "US $12.34": (12.34, "USD"), "$12.34": (12.34, "USD"), "USD 5": (5, "USD"), "\u20ac12,34": (12.34, "EUR"),
        "12,34 \u20ac": (12.34, "EUR"), "EUR 3": (3, "EUR"), "\u00a39.99": (9.99, "GBP"), "GBP 3": (3, "GBP"),
        "CA$ 12": (12, "CAD"), "C $12": (12, "CAD"), "AU $12": (12, "AUD"), "A$12": (12, "AUD"),
        "\u20b91,299": (1299, "INR"), "Rs. 1,299": (1299, "INR"), "INR 5": (5, "INR"),
        "\u20ba1.234,56": (1234.56, "TRY"), "TRY 4": (4, "TRY"), "45 \u062f.\u0625": (45, "AED"),
        "AED 45": (45, "AED"), "45 \u0631.\u0633": (45, "SAR"), "SAR 4": (4, "SAR"),
        "\u062c.\u0645 100": (100, "EGP"), "EGP 5": (5, "EGP"), "1 200 \u062f.\u062c": (1200, "DZD"),
        "45 \u062f.\u062a": (45, "TND"), "\u00a51,980": (1980, "JPY"), "1980\u5186": (1980, "JPY"),
        "CHF 12.50": (12.5, "CHF"), "199 kr": (199, "SEK"), "299 z\u0142": (299, "PLN"),
        "R$ 99,90": (99.9, "BRL"), "MXN 100": (100, "MXN"), "ZAR 100": (100, "ZAR"),
        "\u20a65,000": (5000, "NGN"), "KES 100": (100, "KES"),
        "1.234,56": (1234.56, None), "1 234,56": (1234.56, None), "1,234.56": (1234.56, None),
    }
    code = ("const m=require(" + json.dumps(str(EXTRACTOR)) + ");const c=" + json.dumps(list(cases)) +
            ";console.log(JSON.stringify(c.map(k=>{const p=m.parsePrice(k);return [p.value,p.currency]})))")
    out = subprocess.run([NODE, "-e", code], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    bad = {k: (g, v) for (k, v), g in zip(cases.items(), got, strict=True) if tuple(g) != v}
    assert not bad, bad
