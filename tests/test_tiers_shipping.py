"""Store tiers (local -> global -> affinity), per-country Amazon / eBay sites, shipping verification, store docs."""

import random
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.agent import onboard
from app.config import get_settings
from app.core import device_fetch as df
from app.core import links, matching, provider_docs, ranking, regions
from app.core.markets import select_markets
from app.core.schemas import DiscoverItem
from app.db import postgrest, repo
from tests.fake_db import FakeDB

USER = "00000000-0000-0000-0000-0000000000aa"
POOL = [
    {"id": "amazon_de", "name": "Amazon.de", "domain": "amazon.de", "country": "DE", "priority": 10},
    {"id": "amazon_com", "name": "Amazon.com", "domain": "amazon.com", "country": "US", "priority": 10},
    {"id": "amazon_fr", "name": "Amazon.fr", "domain": "amazon.fr", "country": "FR", "priority": 12},
    {"id": "cdiscount", "name": "Cdiscount", "domain": "cdiscount.com", "country": "FR", "priority": 30},
    {"id": "ebay", "name": "eBay", "domain": "ebay.com", "country": None, "priority": 30},
    {"id": "aliexpress", "name": "AliExpress", "domain": "aliexpress.com", "country": None, "priority": 60},
    {"id": "bestbuy", "name": "Best Buy", "domain": "bestbuy.com", "country": "US", "priority": 20},
]
BY = {p["id"]: p for p in POOL}


def profile(country, currency="USD"):
    return {"id": USER, "country": country, "currency": currency, "locale": "en", "device_fetch_enabled": True,
            "device_seen_at": datetime.now(UTC).isoformat()}


# ------------------------------------------------------------------------------------------------ affinity map
def test_affinity_table_covers_many_countries_and_is_ordered():
    assert regions.affinity("MA") == ["FR"] and regions.affinity("DZ") == regions.affinity("TN") == ["FR"]
    assert regions.affinity("ma") == regions.affinity("MA")
    assert regions.affinity("SN") == ["FR"] and regions.affinity("CI") == ["FR"]
    assert "DE" not in regions.affinity("MA") + regions.affinity("DZ") + regions.affinity("TN")
    assert regions.affinity("BE") == ["FR", "NL"] and regions.affinity("BE", "de")[0] == "DE"
    assert regions.affinity("CH") == ["DE"] and regions.affinity("CH", "fr")[0] == "FR"
    assert regions.affinity("BE", "nl")[0] == "NL"
    assert regions.affinity("KW") == ["AE", "SA"] and regions.affinity("CA") == ["US"]
    assert regions.affinity("US") == regions.affinity("DE") == [] and regions.affinity("ZZ") == []
    assert len(regions.AFFINITY) >= 60
    # big local markets keep local stores dominant
    assert all(len(regions.AFFINITY[c]) <= 1 for c in ("US", "DE", "FR", "GB", "ES", "IT", "JP", "AU", "BR", "TR"))


@pytest.mark.parametrize(("country", "amazon", "ebay"), [
    ("US", "amazon.com", "ebay.com"), ("CA", "amazon.ca", "ebay.ca"), ("GB", "amazon.co.uk", "ebay.co.uk"),
    ("DE", "amazon.de", "ebay.de"), ("FR", "amazon.fr", "ebay.fr"), ("ES", "amazon.es", "ebay.es"),
    ("IT", "amazon.it", "ebay.it"), ("AU", "amazon.com.au", "ebay.com.au"), ("IN", "amazon.in", "ebay.com"),
    ("JP", "amazon.co.jp", "ebay.com"), ("BR", "amazon.com.br", "ebay.com"), ("TR", "amazon.com.tr", "ebay.com"),
    ("AE", "amazon.ae", "ebay.com"), ("SA", "amazon.sa", "ebay.com"), ("EG", "amazon.eg", "ebay.com"),
    ("AT", "amazon.de", "ebay.at"), ("MA", "amazon.com", "ebay.com"), ("DZ", "amazon.com", "ebay.com"),
    ("KE", "amazon.com", "ebay.com"),
])
def test_global_stores_load_the_users_own_site_else_the_global_com(country, amazon, ebay):
    p = profile(country)
    assert df.build_job(BY["amazon_com"], p, query="tv")["allowed_host"] == amazon
    assert df.build_job(BY["ebay"], p, query="tv")["allowed_host"] == ebay


@pytest.mark.parametrize(("country", "affinity_amazon"), [
    ("MA", "amazon.fr"), ("DZ", "amazon.fr"), ("TN", "amazon.fr"), ("SN", "amazon.fr"), ("CI", "amazon.fr"),
    ("KW", "amazon.ae"), ("PT", "amazon.es"), ("NZ", "amazon.com.au"), ("PK", "amazon.in"),
    ("KE", "amazon.co.uk"), ("MY", "amazon.sg"),
])
def test_regional_store_loads_the_affinity_family_site(country, affinity_amazon):
    job = df.build_job(BY["amazon_de"], profile(country), query="tv")
    assert job["allowed_host"] == affinity_amazon


def test_morocco_gets_global_then_french_family_and_dedupes_for_a_local_user():
    ma = profile("MA", "MAD")
    provs, jobs = df.plan_search(POOL, ma, "MAD", 7, "oil")
    hosts = sorted(j["allowed_host"] for j in jobs.values())
    assert "amazon.com" in hosts and "amazon.fr" in hosts and "ebay.com" in hosts and "ebay.fr" not in hosts
    de = profile("DE", "EUR")
    _, jobs = df.plan_search(POOL, de, "EUR", 7, "oil")
    assert sorted(j["allowed_host"] for j in jobs.values() if "amazon" in j["allowed_host"]) == ["amazon.de"]


def test_classify_tiers():
    c = lambda pid, country: regions.classify(BY[pid], country, None, None, POOL)  # noqa: E731
    assert [c(p, "MA") for p in ("ebay", "amazon_com", "amazon_de", "cdiscount", "amazon_fr", "bestbuy")] == [
        "global", "global", None, "affinity", "affinity", None]  # amazon_de would only duplicate amazon_fr
    assert c("amazon_com", "US") == "local" and c("bestbuy", "US") == "local" and c("ebay", "US") == "global"
    assert c("amazon_de", "AT") == "local" and c("amazon_de", "DE") == "local" and c("amazon_com", "DE") is None


def test_local_stores_dominate_big_markets_and_affinity_stays_minimal():
    got = [p["id"] for p in regions.pick_providers(POOL, "DE", "EUR", 5)]
    assert got == ["amazon_de", "ebay", "aliexpress"]
    got = [p["id"] for p in regions.pick_providers(POOL, "US", "USD", 5)]
    assert got[0] in ("amazon_com", "bestbuy") and not {"amazon_de", "cdiscount"} & set(got)


# ------------------------------------------------------------------------------------------------ links
@pytest.mark.parametrize(("url", "country", "expected"), [
    ("https://www.amazon.com/dp/B0ABCDEF12", "MA", "https://www.amazon.com/dp/B0ABCDEF12"),
    ("https://www.amazon.fr/dp/B0ABCDEF12?tag=x", "MA", "https://www.amazon.fr/dp/B0ABCDEF12"),
    ("https://www.amazon.de/dp/B0ABCDEF12", "MA", "https://www.amazon.fr/dp/B0ABCDEF12"),
    ("https://www.amazon.com/dp/B0ABCDEF12", "FR", "https://www.amazon.fr/dp/B0ABCDEF12"),
    ("https://www.amazon.co.uk/dp/B0ABCDEF12", "KE", "https://www.amazon.co.uk/dp/B0ABCDEF12"),  # KE: GB family
    ("https://www.amazon.de/dp/B0ABCDEF12", "KE", "https://www.amazon.com/dp/B0ABCDEF12"),
])
def test_links_keep_the_site_the_search_loaded(url, country, expected):
    assert links.localize_url(url, country) == expected


# ------------------------------------------------------------------------------------------------ market selection
def prov(pid, country, priority=50, **kw):
    return {"id": pid, "name": pid, "domain": f"{pid}.example", "country": country, "priority": priority,
            "is_enabled": True, **kw}


def mk(pid, country, status="active", via="server", kind=None, priority=50, **kw):
    return {"provider_id": pid, "country": country, "kind": kind or ("global" if country == "*" else "local"),
            "priority": priority, "status": status, "via": via, "ships_to_country": None, "success_count": 0,
            "fail_count": 0, "consecutive_fails": 0, "last_checked_at": None, "next_check_at": None,
            "avg_relevance": None, "avg_items": None, "search_url_template": None, **kw}


def test_morocco_orders_local_then_global_then_affinity_and_mixes_every_tier():
    providers = [prov("jumia_ma", "MA"), prov("avito_ma", "MA"), prov("ebay", None), prov("aliexpress", None),
                 prov("amazon_com", "US"), prov("amazon_de", "DE"), prov("cdiscount", "FR")]
    rows = [mk("jumia_ma", "MA", priority=40), mk("avito_ma", "MA", priority=50), mk("ebay", "*"),
            mk("aliexpress", "*"),
            mk("amazon_de", "MA", kind="global"), mk("cdiscount", "MA", kind="global")]
    s = select_markets(providers, rows, "MA", "MAD", False, 6, rng=random.Random(1))
    got = [p["id"] for p in s.providers]
    assert got[:2] == ["jumia_ma", "avito_ma"]
    kinds = [regions.classify(p, "MA", "MAD", None, providers) for p in s.providers]
    assert kinds == sorted(kinds, key=("local", "global", "affinity").index)  # never affinity before global
    assert "ebay" in got and ("amazon_de" in got or "cdiscount" in got)
    assert len(got) == 6 or len(got) == len(set(got))
    # a limit of 3 still mixes: at least one local and one global
    got3 = [p["id"] for p in select_markets(providers, rows, "MA", "MAD", False, 3, rng=random.Random(1)).providers]
    assert got3[0] in ("jumia_ma", "avito_ma") and any(p in got3 for p in ("ebay", "aliexpress", "amazon_com"))


def test_affinity_only_fills_after_local_and_global_and_unshippable_markets_are_skipped():
    providers = [prov("ebay", None), prov("aliexpress", None), prov("amazon_com", "US"), prov("amazon_de", "DE"),
                 prov("cdiscount", "FR")]
    rows = [mk("ebay", "*"), mk("aliexpress", "*", ships_to_country=False), mk("amazon_de", "MA", kind="global"),
            mk("cdiscount", "MA", kind="global", ships_to_country=False)]
    got = [p["id"] for p in select_markets(providers, rows, "MA", "MAD", False, 5, rng=random.Random(1)).providers]
    assert "aliexpress" not in got and "cdiscount" not in got
    assert got.index("ebay") < got.index("amazon_de")
    assert "amazon_com" in got and got.index("amazon_com") < got.index("amazon_de")


# ------------------------------------------------------------------------------------------------ shipping: server side
def test_clean_item_keeps_shipping_fields_and_decodes_google_urls():
    kw = {"base": "https://www.ebay.com/sch/i.html?_nkw=x", "allowed_host": "ebay.com", "page_currency": "USD"}
    it = df.clean_item({"title": "Argan oil", "url": "https://www.ebay.com/itm/123456789012", "price": 12.5,
                        "ships_to_user": False, "shipping_text": "Does not ship to Morocco"}, **kw)
    assert it["ships_to_user"] is False and it["shipping_text"] == "Does not ship to Morocco"
    it = df.clean_item({"title": "Argan oil", "url": "https://www.ebay.com/itm/123456789012", "ships_to_user": "yes"},
                       **kw)
    assert it["ships_to_user"] is None and it["shipping_text"] is None
    g = df.clean_item({"title": "Phone", "price": "$399.00",
                       "url": "https://www.google.com/url?q=https%3A%2F%2Fshop.example.com%2Fp%2F1&sa=U"},
                      base="https://www.google.com/search?tbm=shop", allowed_host="google.com", page_currency="USD")
    assert g["merchant_url"] == "https://shop.example.com/p/1" and g["price"] == 399.0
    assert df.merchant_url("https://www.google.com/goto?url=https%3A%2F%2Fm.example%2Fa") == "https://m.example/a"
    assert df.merchant_url("https://www.amazon.com/dp/B0ABCDEFGH") is None


def test_ship_state_and_ranking_drop_the_unshippable_and_penalise_the_unknown():
    local = {"id": "jumia", "country": "MA"}
    glob = {"id": "ebay", "country": None}
    ok = {"id": "o1", "provider_id": "ebay", "ships_to": {"MA": {"ok": True, "at": "x"}}}
    no = {"id": "o2", "provider_id": "ebay", "ships_to": {"MA": {"ok": False}}}
    unknown = {"id": "o3", "provider_id": "ebay", "ships_to": {"US": {"ok": False}}}
    mine = {"id": "o4", "provider_id": "jumia", "ships_to": {}}
    assert ranking.ship_state(ok, "MA", glob) is True and ranking.ship_state(no, "ma", glob) is False
    assert ranking.ship_state(unknown, "MA", glob) is None and ranking.ship_state(mine, "MA", local) is True
    assert ranking.ship_state(no, None, glob) is None
    prods = [{"id": "p1"}, {"id": "p2"}, {"id": "p3"}]
    offers = {"p1": [no], "p2": [no, ok], "p3": [unknown]}
    kept_p, kept_o = ranking.drop_unshippable(prods, offers, {"ebay": glob}, "MA")
    assert [p["id"] for p in kept_p] == ["p2", "p3"] and kept_o["p2"] == [ok] and kept_o["p3"] == [unknown]
    assert ranking.drop_unshippable(prods, offers, {}, None)[0] == prods  # no country: nothing is hidden


async def test_upsert_item_stores_shipping_per_country_and_merges(monkeypatch):
    f = FakeDB()
    for name in ("select", "select_one", "insert", "update", "delete", "rpc"):
        monkeypatch.setattr(postgrest.db, name, getattr(f, name))
    monkeypatch.setattr(matching, "_missing_cols", set())
    p = {"id": "ebay", "country": None}
    item = DiscoverItem(title="Argan oil 100ml", url="https://www.ebay.com/itm/123456789012", price=9.0,
                        currency="USD", ships_to_user=False, shipping_text="Does not ship to Morocco")
    _, offer = await matching.upsert_item(item, p, "MAD", "MA")
    assert offer["ships_to"]["MA"]["ok"] is False and "Morocco" in offer["ships_to"]["MA"]["text"]
    item2 = item.model_copy(update={"ships_to_user": True, "shipping_text": "Free delivery"})
    _, offer2 = await matching.upsert_item(item2, p, "USD", "US")
    assert offer2["ships_to"]["MA"]["ok"] is False and offer2["ships_to"]["US"]["ok"] is True  # merged
    plain = DiscoverItem(title="Argan oil 100ml", url="https://www.ebay.com/itm/123456789012", price=9.0,
                         currency="USD")
    _, offer3 = await matching.upsert_item(plain, p, "MAD", "MA")  # no signal: the stored answers stay
    assert offer3["ships_to"]["MA"]["ok"] is False
    await matching.record_shipping(offer3["id"], "MA", True, "Ships to Morocco")
    assert f.t("offers")[0]["ships_to"]["MA"]["ok"] is True


async def test_missing_ships_to_column_is_tolerated(monkeypatch):
    f = FakeDB()
    for name in ("select", "select_one", "insert", "update", "delete", "rpc"):
        monkeypatch.setattr(postgrest.db, name, getattr(f, name))
    monkeypatch.setattr(matching, "_missing_cols", set())
    real = f.insert

    async def insert(table, rows, **kw):
        if table == "offers" and "ships_to" in rows:
            raise postgrest.DBError(400, "PGRST204: Could not find the 'ships_to' column of 'offers'", "insert")
        return await real(table, rows, **kw)

    async def select_one(table, **kw):
        if table == "offers" and "ships_to" in str(kw.get("columns")):
            raise postgrest.DBError(400, "column offers.ships_to does not exist", "select")
        return await FakeDB.select_one(f, table, **kw)

    monkeypatch.setattr(postgrest.db, "insert", insert)
    monkeypatch.setattr(postgrest.db, "select_one", select_one)
    item = DiscoverItem(title="Argan oil 100ml", url="https://www.ebay.com/itm/123456789012", price=9.0,
                        currency="USD", ships_to_user=True)
    _, offer = await matching.upsert_item(item, {"id": "ebay", "country": None}, "MAD", "MA")
    assert offer and "ships_to" in matching._missing_cols
    _, offer = await matching.upsert_item(item, {"id": "ebay", "country": None}, "MAD", "MA")  # not asked again
    assert offer


# ------------------------------------------------------------------------------------------------ shipping: extractor
NODE = shutil.which("node")
EXTRACTOR = Path(__file__).resolve().parent.parent / "app" / "device" / "extractor.js"


def _node(code: str) -> str:
    out = subprocess.run([NODE, "-e", f"const m=require({str(EXTRACTOR)!r});{code}"], capture_output=True, text=True,
                         timeout=30)
    assert out.returncode == 0, out.stdout + out.stderr
    return out.stdout.strip()


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_extractor_shipping_cues_in_every_language():
    cases = {
        False: ["Does not ship to Morocco", "Ne livre pas vers : Maroc", "Cannot ship to your address",
                "This item cannot be shipped to your selected delivery location.",
                "Cet article ne peut pas \u00eatre exp\u00e9di\u00e9 vers l'adresse s\u00e9lectionn\u00e9e",
                "Dieser Artikel kann nicht an Ihre Lieferadresse geliefert werden", "No se env\u00eda a Marruecos",
                "Non spedisce in Marocco",
                "\u0644\u0627 \u064a\u062a\u0645 \u0627\u0644\u0634\u062d\u0646 \u0625\u0644\u0649",
                "Not available in your country", "Ship to Morocco: Cannot ship"],
        True: ["Livraison gratuite", "+ EUR 12,50 de frais de livraison", "FREE delivery Tue, Dec 22",
               "US $25.00 shipping", "Ships to Morocco", "Lieferung bis Do, 24. Dez", "Env\u00edo gratis",
               "Spedizione gratuita",
               "\u0627\u0644\u0634\u062d\u0646 \u0625\u0644\u0649 \u0627\u0644\u0645\u063a\u0631\u0628",
               "Estimated delivery Jan 5"],
        None: ["Used - Good", "Brand new, 2 pack", ""],
    }
    import json

    out = json.loads(_node("const c=" + json.dumps(cases) + ";const r={};for(const k of Object.keys(c)){r[k]="
                           "c[k].map(s=>m.shippingSignal(s).ships)}console.log(JSON.stringify(r));"))
    assert all(v is False for v in out["false"]), out
    assert all(v is True for v in out["true"]), out
    assert all(v is None for v in out["null"]), out


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_extractor_google_prices_and_merchant_urls():
    out = _node("const t=['$549.00','549,00 \u20ac','MAD 1 299,00','1 299 Dhs','4.5 (120)','From US$19.99'];"
                "console.log(JSON.stringify(t.map(x=>m.googlePriceToken(x))).replace(/[^\\x00-\\x7f]/g,"
                "c=>'\\\\u'+c.charCodeAt(0).toString(16).padStart(4,'0')));"
                "console.log(m.googleMerchantUrl('https://www.google.com/url?q=https://shop.example.com/p/1&sa=U'));"
                "console.log(m.googleMerchantUrl('https://www.amazon.com/dp/X'));")
    first, second, third = out.splitlines()
    import json

    assert json.loads(first) == ["$549.00", "549,00 \u20ac", "MAD 1 299,00", "1 299 Dhs", None, "US$19.99"]
    assert second == "https://shop.example.com/p/1" and third == "null"


# ------------------------------------------------------------------------------------------------ onboarding / docs
def test_parse_stores_reads_tiers_and_home_country():
    data = {"stores": [
        {"name": "Jumia", "domain": "jumia.ma", "kind": "local", "tier": "local", "ships_to_country": True,
         "search_url": "https://www.jumia.ma/catalog/?q={q}"},
        {"name": "Cdiscount", "domain": "cdiscount.com", "kind": "global", "tier": "affinity", "home_country": "fr",
         "ships_to_country": True, "search_url": "https://www.cdiscount.com/search/10/{q}.html"},
        {"name": "eBay", "domain": "ebay.com", "kind": "global"},
    ]}
    out = onboard.parse_stores(data, "MA", 10)
    assert [(s["tier"], s["kind"], s["home"]) for s in out] == [("local", "local", None), ("affinity", "global", "FR"),
                                                                ("global", "global", None)]


async def test_register_affinity_store_gets_a_market_row_of_the_users_country(monkeypatch):
    f = FakeDB()
    for name in ("select", "select_one", "insert", "update", "delete", "rpc"):
        monkeypatch.setattr(postgrest.db, name, getattr(f, name))
    f.t("providers").append(prov("amazon_de", "DE", domain="amazon.de"))
    stores = [{"name": "Cdiscount", "domain": "cdiscount.com", "kind": "global", "tier": "affinity", "home": "FR",
               "ships": True, "template": "https://www.cdiscount.com/search/10/{q}.html", "categories": "general"},
              {"name": "Amazon DE", "domain": "amazon.de", "kind": "global", "tier": "affinity", "home": None,
               "ships": None, "template": None, "categories": ""},
              {"name": "AliExpress", "domain": "aliexpress.com", "kind": "global", "tier": "global", "home": None,
               "ships": True, "template": None, "categories": ""}]
    # amazon.de is a German store: never an affinity store of Morocco (the owner does not want German data)
    assert await onboard.register_stores("MA", stores) == 2
    rows = {(r["provider_id"], r["country"]): r for r in f.t("provider_markets")}
    assert ("cdiscount", "MA") in rows and rows[("cdiscount", "MA")]["kind"] == "global"
    assert "[affinity]" in rows[("cdiscount", "MA")]["notes"]
    assert ("amazon_de", "MA") not in rows and ("aliexpress", "*") in rows
    assert {p["id"]: p["country"] for p in f.t("providers")}["cdiscount"] == "FR"


def test_scout_prompt_classifies_tiers_and_asks_about_shipping():
    from app.agent import prompts

    text = prompts.market_scout_prompt("MA", "Morocco", ["amazon.com"], 20, "FR")
    for needle in ("LOCAL", "GLOBAL", "REGIONAL AFFINITY", "ships_to_country", '"tier"', "FR"):
        assert needle in text


async def test_provider_docs_build_endpoints_and_hermes_notes(monkeypatch):
    f = FakeDB()
    for name in ("select", "select_one", "insert", "update", "delete", "rpc"):
        monkeypatch.setattr(postgrest.db, name, getattr(f, name))
    monkeypatch.setattr(repo, "_providers_cache", None)
    monkeypatch.setenv("ADMIN_API_KEY", "k")
    monkeypatch.setenv("INLINE_WORKER", "false")
    get_settings.cache_clear()
    f.t("providers").append(prov("ebay", None, domain="ebay.com", name="eBay", setup_status="active"))
    f.t("provider_markets").extend([
        mk("ebay", "*", search_url_template="https://www.ebay.com/sch/i.html?_nkw={q}"),
        mk("ebay", "MA", "degraded", kind="global", last_error="timeout", ships_to_country=True)])
    f.t("device_fetch_jobs").append({"provider_id": "ebay", "country": "MA", "status": "done", "item_count": 12,
                                     "page_language": "fr", "page_currency": "USD", "created_at": "2026-12-20"})
    f.t("offers").append({"provider_id": "ebay", "ships_to": {"MA": {"ok": False}, "US": {"ok": True}}})
    from app.main import app

    h = {"X-Admin-Key": "k"}
    with TestClient(app) as c:
        assert c.get("/v1/admin/providers/docs").status_code == 403
        r = c.get("/v1/admin/providers/ebay/doc", headers=h)
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/markdown")
        md = r.text
        for needle in ("# eBay", "extractor `ebay_search`", "| MA | global | global | degraded", "languages {'fr': 1}",
                       "MA: 0 ship, 1 do not ship", "ebay.com/sch/i.html?_nkw={q}", "Does not ship to"):
            assert needle in md, needle
        j = c.get("/v1/admin/providers/ebay/doc", params={"format": "json"}, headers=h).json()
        assert j["data"]["family"] == "ebay" and j["data"]["shipping"]["MA"] == {"ships": 0, "does_not_ship": 1}
        assert c.get("/v1/admin/providers/nope/doc", headers=h).status_code == 404
        idx = c.get("/v1/admin/providers/docs", headers=h).json()["docs"]
        assert [d["id"] for d in idx] == ["ebay"]
    notes = await provider_docs.hermes_notes(["ebay"])
    assert "eBay" in notes and "problems MA:degraded" in notes


async def test_provider_docs_never_raise_without_the_tables(monkeypatch):
    async def boom(*a, **k):
        raise postgrest.DBError(404, "relation does not exist", "select")

    for name in ("select", "select_one", "insert", "update"):
        monkeypatch.setattr(postgrest.db, name, boom)
    assert await provider_docs.refresh("ebay", force=True) is None
    assert await provider_docs.hermes_notes() == "" and await provider_docs.index() == []
