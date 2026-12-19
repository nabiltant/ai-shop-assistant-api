"""Local stores for the user's own country: the phone re-probes server-blocked markets, the location constraint
("in Morocco"), and the accessory compatibility judge ("phone case for pixel 9 pro")."""

import random
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.agent import onboard
from app.config import get_settings
from app.core import markets, ranking, regions, relevance
from app.core.markets import apply_result, select_markets
from app.db import postgrest, repo
from tests.fake_db import FakeDB

USER = "00000000-0000-0000-0000-0000000000aa"
LONG_AGO = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
PAST = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()


def prov(pid, country, domain=None, priority=50, **kw):
    return {"id": pid, "name": pid, "domain": domain or f"{pid}.example", "country": country, "priority": priority,
            "is_enabled": True, **kw}


def mrow(pid, country="MA", status="blocked", via="none", **kw):
    return {"provider_id": pid, "country": country, "kind": "global" if country == "*" else "local", "priority": 50,
            "status": status, "via": via, "ships_to_country": None, "success_count": 0, "fail_count": 0,
            "consecutive_fails": 0, "last_checked_at": None, "next_check_at": None, "avg_relevance": None,
            "avg_items": None, "notes": "onboarding MA [local]: marketplace, electronics, fashion",
            "search_url_template": None, "device_ok_count": 0, "device_fail_count": 0, "server_ok_count": 0,
            "server_fail_count": 0, **kw}


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setenv("HERMES_MODE", "mock")
    monkeypatch.setenv("API_ANYTHING_URL", "")
    monkeypatch.setenv("LLM_BASE_URL", "")
    monkeypatch.setenv("REDIS_URL", "")
    get_settings.cache_clear()
    monkeypatch.setattr(repo, "_providers_cache", None)
    markets.reset()
    f = FakeDB()
    for name in ("select", "select_one", "insert", "update", "delete", "rpc"):
        monkeypatch.setattr(postgrest.db, name, getattr(f, name))
    f.t("providers").extend([
        prov("jumia_ma", "MA", "jumia.ma", setup_status="blocked"), prov("avito_ma", "MA", "avito.ma"),
        prov("ebay", None, "ebay.com", 30), prov("aliexpress", None, "aliexpress.com", 60)])
    yield f
    get_settings.cache_clear()


def phone(country="MA", **kw):
    return {"id": USER, "country": country, "currency": "MAD", "locale": "fr", "device_fetch_enabled": True,
            "device_seen_at": datetime.now(UTC).isoformat(), **kw}


def good_items(query, n=4):
    base = "Smartphone Samsung Galaxy" if "smart" in query else "Ordinateur portable HP"
    return [{"title": f"{base} {i}", "url": f"https://www.jumia.ma/p-{query[:3]}-{i}.html", "price": 1000.0 + i,
             "currency": "MAD"} for i in range(n)]


def blocked_market(fake, **kw):
    fake.t("provider_markets").append({"id": "m1", **mrow("jumia_ma", "MA", "blocked", "none", next_check_at=PAST,
                                                          search_url_template="https://www.jumia.ma/catalog/?q={q}",
                                                          last_error="HTTP 403", **kw)})


# ------------------------------------------------------------------------------------------------ device re-probe
async def test_blocked_market_is_reprobed_on_a_phone_of_the_country_and_promoted(fake, monkeypatch):
    blocked_market(fake)
    asked = []

    async def state(provider, profile, query):
        asked.append((provider["id"], profile["country"], query))
        return good_items(query), "ok", None

    monkeypatch.setattr(onboard, "device_search_state", state)
    res = await markets.reprobe_via_device("MA", profile=phone())
    assert res == {"country": "MA", "probed": 1, "ok": 1, "skipped": 0}
    assert [a[0] for a in asked] == ["jumia_ma", "jumia_ma"] and {a[1] for a in asked} == {"MA"}  # two canned queries
    row = fake.t("provider_markets")[0]
    # 403 on the server, real priced products on the phone: via=device, blocked -> testing, per-path counters move
    assert row["status"] == "testing" and row["via"] == "device"
    assert row["success_count"] == 2 and row["device_ok_count"] == 2 and row["server_ok_count"] == 0
    row["next_check_at"] = PAST
    row["last_checked_at"] = LONG_AGO
    await markets.reprobe_via_device("MA", profile=phone())  # promotion from device evidence alone
    row = fake.t("provider_markets")[0]
    assert row["status"] == "active" and row["via"] == "device" and row["success_count"] == 4


async def test_phone_blocked_too_stays_blocked_with_backoff(fake, monkeypatch):
    blocked_market(fake, consecutive_fails=2)

    async def state(provider, profile, query):
        return None, "blocked", "blocked"

    monkeypatch.setattr(onboard, "device_search_state", state)
    res = await markets.reprobe_via_device("MA", profile=phone())
    row = fake.t("provider_markets")[0]
    assert res["probed"] == 1 and res["ok"] == 0
    assert row["status"] == "blocked" and row["via"] == "none" and row["device_fail_count"] == 1
    assert row["consecutive_fails"] == 3 and row["next_check_at"] > PAST
    assert datetime.fromisoformat(row["next_check_at"]) > datetime.now(UTC) + timedelta(minutes=30)  # backoff


async def test_phone_that_never_answers_records_nothing(fake, monkeypatch):
    blocked_market(fake)

    async def state(provider, profile, query):
        return None, "timeout", None

    monkeypatch.setattr(onboard, "device_search_state", state)
    res = await markets.reprobe_via_device("MA", profile=phone())
    row = fake.t("provider_markets")[0]
    assert res == {"country": "MA", "probed": 0, "ok": 0, "skipped": 1}
    assert row["fail_count"] == 0 and row["status"] == "blocked"


async def test_never_probes_from_a_phone_of_another_country(fake, monkeypatch):
    blocked_market(fake)
    calls = []

    async def state(provider, profile, query):
        calls.append(1)
        return good_items(query), "ok", None

    monkeypatch.setattr(onboard, "device_search_state", state)
    res = await markets.reprobe_via_device("MA", profile=phone("DE"))
    assert res["probed"] == 0 and not calls
    assert fake.t("provider_markets")[0]["status"] == "blocked"


async def test_thin_phone_result_does_not_unblock(fake, monkeypatch):
    blocked_market(fake)

    async def state(provider, profile, query):  # the extractor only found the page itself (item_count 1)
        return good_items(query, 1), "ok", None

    monkeypatch.setattr(onboard, "device_search_state", state)
    await markets.reprobe_via_device("MA", profile=phone())
    row = fake.t("provider_markets")[0]
    assert row["status"] == "blocked" and "needs_extractor" in row["notes"] and "priced product" in row["last_error"]


def test_apply_result_blocked_to_testing_only_with_device_proof():
    row = mrow("jumia_ma", status="blocked")
    dev = apply_result(row, "ok", items=4, relevance_score=1.0, via="device", products=4)
    assert dev["status"] == "testing" and dev["via"] == "device"
    assert apply_result(row, "ok", items=2, relevance_score=1.0, via="device", products=2)["status"] == "blocked"
    assert apply_result(row, "ok", items=4, relevance_score=1.0, via="server", products=4)["status"] == "degraded"


def test_targets_are_local_due_and_worth_a_phone_try():
    provs = {p["id"]: p for p in [prov("a", "MA"), prov("b", "MA"), prov("c", "MA"), prov("d", "MA"), prov("e", "MA")]}
    for p in provs.values():
        p["search_url_template"] = "https://x.example/s?q={q}"
    rows = [mrow("a"), mrow("b", device_fail_count=1), mrow("c", status="active", via="server"),
            mrow("d", status="testing", via="device", device_ok_count=2),
            mrow("e", next_check_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat()),
            mrow("a", "*", kind="global")]
    got = markets.device_reprobe_targets(rows, provs, "MA", datetime.now(UTC))
    # untried first (a server backoff in the future does NOT block a phone try); active / global rows excluded;
    # a testing market proven only on a phone keeps being probed (that is how it reaches `active`)
    assert [p["id"] for p, _ in got] == ["a", "e", "b", "d"]
    only = markets.device_reprobe_targets(rows, provs, "MA", datetime.now(UTC), only_untried=True)
    assert [p["id"] for p, _ in only] == ["a", "e"]


async def test_markets_tick_reprobes_blocked_markets_when_a_phone_is_online(fake, monkeypatch):
    blocked_market(fake)
    fake.t("profiles").append(phone())
    fake.t("profiles").append({"id": "u2", "country": "DE", "currency": "EUR", "device_fetch_enabled": True,
                               "device_seen_at": datetime.now(UTC).isoformat()})

    async def state(provider, profile, query):
        return good_items(query), "ok", None

    monkeypatch.setattr(onboard, "device_search_state", state)
    out = await onboard.markets_tick()
    assert out["device_probed"] == 1 and out["device_ok"] == 1
    assert fake.t("provider_markets")[0]["status"] in ("testing", "active")


async def test_search_start_probes_up_to_two_never_tried_local_stores(fake, monkeypatch):
    from app.core.orchestrator import SearchRun

    fake.t("providers").extend([prov("moteur_ma", "MA", "moteur.ma"), prov("zara_ma", "MA", "zara.com")])
    for pid in ("jumia_ma", "avito_ma", "moteur_ma", "zara_ma"):
        fake.t("provider_markets").append({"id": pid, **mrow(pid, search_url_template=f"https://{pid}.example/s?q={{q}}")})
    fake.t("provider_markets").append({"id": "e", **mrow("ebay", "*", "active", "server", kind="global")})
    search = {"id": "s1", "user_id": USER, "query": "smartphone", "intent": {"query": "smartphone"}}
    run = SearchRun(search, phone(), fake.t("providers"), None, market_rows=fake.t("provider_markets"))
    assert run.device and not run.foreign_location
    got = run._local_probe_targets()
    assert len(got) == 2 and all(r["country"] == "MA" for _, r in got)
    run.device = False  # no phone online: nothing to try
    assert run._local_probe_targets() == []


# ------------------------------------------------------------------------------------------------ location constraint
def test_resolve_location_countries_and_cities():
    assert regions.resolve_location({"country": "Morocco"})["country"] == "MA"
    loc = regions.resolve_location({"city": "Casablanca", "text": "in Casablanca"})
    assert loc["country"] == "MA" and loc["city"] == "Casablanca"
    assert regions.resolve_location({"country": "ma", "city": "Rabat"})["city"] == "Rabat"
    assert regions.resolve_location({"text": "Maroc"})["country"] == "MA"
    assert regions.resolve_location({"text": "somewhere"}) is None and regions.resolve_location(None) is None
    assert regions.intent_location(SimpleNamespace(location={"country": "MA"}))["country"] == "MA"
    assert regions.intent_location(SimpleNamespace(), {"location": {"city": "Fes"}})["country"] == "MA"
    assert regions.intent_location(SimpleNamespace()) is None


def test_location_overrides_the_profile_country_for_store_selection():
    provs = [prov("amazon_de", "DE", "amazon.de", 10), prov("ebay", None, "ebay.com", 30),
             prov("jumia_ma", "MA", "jumia.ma", 40)]
    rows = [mrow("amazon_de", "DE", "active", "server"), mrow("ebay", "*", "active", "server"),
            mrow("jumia_ma", "MA", "active", "device")]
    german = select_markets(provs, rows, "DE", "EUR", True, 3, rng=random.Random(1))
    assert "jumia_ma" not in [p["id"] for p in german.providers]
    moroccan = select_markets(provs, rows, "MA", "EUR", True, 3, rng=random.Random(1))
    assert [p["id"] for p in moroccan.providers][0] == "jumia_ma"  # a local store takes the first slot


async def test_search_run_uses_the_location_country(fake):
    from app.core.orchestrator import SearchRun

    rows = [mrow("jumia_ma", "MA", "active", "device"), mrow("avito_ma", "MA", "active", "server"),
            mrow("ebay", "*", "active", "server", kind="global")]
    search = {"id": "s1", "user_id": USER, "query": "phone case for pixel 9 pro",
              "intent": {"query": "phone case for pixel 9 pro",
                         "location": {"country": "Morocco", "text": "in Morocco"}}}
    german = {"id": USER, "country": "DE", "currency": "EUR", "device_fetch_enabled": True,
              "device_seen_at": datetime.now(UTC).isoformat()}
    run = SearchRun(search, german, fake.t("providers"), None, market_rows=rows)
    assert run.country == "MA" and run.foreign_location and not run.device and run.where == "Morocco"
    chosen = [p["id"] for p in run.pick_providers()]
    # a German phone cannot load the Moroccan store the server is blocked on: the local store the server reaches leads
    assert chosen[0] == "avito_ma" and "jumia_ma" not in chosen
    plain = SearchRun({**search, "intent": {"query": "phone case"}}, german, fake.t("providers"), None,
                      market_rows=rows)
    assert plain.country == "DE" and not plain.location and plain.device  # without a location nothing changes


def _offer(pid, provider, price, ships=None, **kw):
    return {"id": f"o-{pid}-{provider}", "product_id": pid, "provider_id": provider, "price": price, "currency": "MAD",
            "url": f"https://{provider}.example/{pid}", "in_stock": True, "shipping_cost": None,
            "ships_to": ships, **kw}


def test_location_ranking_prefers_local_and_verified_stores():
    providers = {"jumia_ma": prov("jumia_ma", "MA", priority=50), "ebay": prov("ebay", None, priority=30),
                 "aliexpress": prov("aliexpress", None, priority=30)}
    products = [{"id": "p1", "title": "Pixel 9 Pro Case Clear Silicone", "brand": None},
                {"id": "p2", "title": "Pixel 9 Pro Case Rugged Armor", "brand": None},
                {"id": "p3", "title": "Pixel 9 Pro Case Magnetic Leather", "brand": None}]
    offers = {"p1": [_offer("p1", "ebay", 50.0)],  # cheapest, shipping unknown
              "p2": [_offer("p2", "aliexpress", 80.0, {"MA": {"ok": True}})],
              "p3": [_offer("p3", "jumia_ma", 120.0)]}
    intent = SimpleNamespace(query="case for pixel 9 pro", brands=[], must_have=[], exclude_brands=[], budget_max=None,
                             currency="MAD", mode="broad", followup=None, location={"country": "MA"})
    out = ranking.rank(products, offers, providers, intent, "MAD", "MA")
    assert [r.product["id"] for r in out] == ["p3", "p2", "p1"] and [r.loc for r in out] == [2, 1, 0]
    # no location: the pre-existing order (cheapest-first price weighting) is untouched
    intent.location = None
    plain = ranking.rank(products, offers, providers, intent, "MAD", "MA")
    assert plain[0].product["id"] != "p3" or all(r.loc == 0 for r in plain)
    assert all(r.loc == 0 for r in plain)


def test_location_picks_the_local_offer_of_a_product_sold_by_several_stores():
    providers = {"jumia_ma": prov("jumia_ma", "MA"), "ebay": prov("ebay", None)}
    products = [{"id": "p1", "title": "Pixel 9 Pro Case Clear", "brand": None}]
    offers = {"p1": [_offer("p1", "ebay", 40.0), _offer("p1", "jumia_ma", 99.0)]}
    intent = SimpleNamespace(query="case for pixel 9 pro", brands=[], must_have=[], exclude_brands=[], budget_max=None,
                             currency="MAD", mode="broad", followup=None, location={"city": "Casablanca"})
    best = ranking.rank(products, offers, providers, intent, "MAD", "MA")[0]
    assert best.best_offer["provider_id"] == "jumia_ma" and best.loc == 2


# ------------------------------------------------------------------------------------------------ compatibility judge
QUERY = "phone case for pixel 9 pro"
SPAM = [
    "Marble Silicone Phone Case Cover For Google Pixel 10 Pro XL 7 8 9 Pro XL 7A 8A",
    "Cute Farm Sheep Phone Case | Fits Pixel 11 Pro XL 10A 10 Pro XL 9A 10A 9 8A 6A 7 6 | OnePlus 15 13 8 | Huawei P30",
    "Striped Phone Case fits Google Pixel 10 9 Pro XL Magnetic Cover",
]
FITS = ["Spigen Ultra Hybrid Case for Google Pixel 9 Pro Clear", "Silicone Phone Case for Pixel 9 / 9 Pro Magnetic",
        "Rugged Phone Case Google Pixel 9 Pro (2024) with Kickstand", "Pixel 9 Pro Leather Wallet Case"]


@pytest.mark.parametrize("title", SPAM)
def test_real_spam_and_xl_titles_do_not_pass(title):
    v = relevance.judge(title, QUERY)
    assert not v.ok and v.compat == "misfit"


@pytest.mark.parametrize("title", FITS)
def test_titles_that_really_fit_pass_as_exact(title):
    v = relevance.judge(title, QUERY)
    assert v.ok and v.tier == 1 and v.compat == "fit"


def test_variant_rules():
    t = relevance.compat_target
    assert t("case for iphone 15") == relevance.DeviceModel("iphone", "15", frozenset())
    assert t("charger for macbook air m2") == relevance.DeviceModel("macbook", "m2", frozenset({"air"}))
    assert t("gift for dad") is None and t("screen protector for my pixel 9 pro").number == "9"
    check = relevance.compat_check
    p9pro = t(QUERY)
    assert check("Case Pixel 9 Pro XL", p9pro)[0] == "misfit" and check("Case Pixel 9", p9pro)[0] == "misfit"
    assert check("Case Pixel 9 Pro Fold", p9pro)[0] == "misfit"
    assert check("Case Pixel 9 & 9 Pro", p9pro)[0] == "fit" and check("Case Pixel 9 Pro / Pro XL", p9pro)[0] == "fit"
    assert check("Case Pixel 8 Pro", p9pro)[0] is None  # other number: left to the normal term matching
    assert check("Hülle iPhone 15 Pro Max", t("case for iphone 15"))[0] == "misfit"
    # universal spam that does list the model: only a CLOSE match
    uni = "Universal Phone Case Pixel 6 7 8 9 Pro 10 fits Samsung S24 iPhone 15 OnePlus 12"
    v = relevance.judge(uni, QUERY)
    assert v.ok and v.tier == relevance.TIER_CLOSE and v.compat == "spam"
    assert check("Case for Samsung S24 iPhone 15 Pixel 9 Pro", p9pro)[0] == "spam"  # 3 brands


def test_ranking_drops_spam_when_a_clean_listing_exists_else_keeps_it_last():
    providers = {"ebay": prov("ebay", None, priority=30)}
    uni = "Universal Phone Case Pixel 6 7 8 9 Pro 10 fits Samsung S24 iPhone 15 OnePlus 12"
    products = [{"id": "s", "title": uni, "brand": None},
                {"id": "ok1", "title": FITS[0], "brand": None},
                {"id": "xl", "title": "Case for Google Pixel 9 Pro XL", "brand": None}]
    offers = {"s": [_offer("s", "ebay", 3.0)], "ok1": [_offer("ok1", "ebay", 12.0)], "xl": [_offer("xl", "ebay", 5.0)]}
    intent = SimpleNamespace(query=QUERY, brands=[], must_have=[], exclude_brands=[], budget_max=None, currency="EUR",
                             mode="broad", followup=None, location=None)
    out = ranking.rank(products, offers, providers, intent, "EUR", "DE")
    assert [r.product["id"] for r in out] == ["ok1"]  # the XL case and the universal listing are gone
    out = ranking.rank(products[:1], offers, providers, intent, "EUR", "DE")
    assert [r.product["id"] for r in out] == ["s"] and out[0].tier == 2  # nothing cleaner: kept, as a close match


async def test_heartbeat_reprobes_due_local_markets_once_per_window(fake, monkeypatch):
    blocked_market(fake)
    calls = []

    async def state(provider, profile, query):
        calls.append(provider["id"])
        return good_items(query), "ok", None

    monkeypatch.setattr(onboard, "device_search_state", state)
    markets._hb_last.clear()
    res = await markets.reprobe_on_heartbeat(phone())
    assert res and res["ok"] == 1 and calls
    assert await markets.reprobe_on_heartbeat(phone()) is None  # rate limited: one run per country per window
    assert await markets.reprobe_on_heartbeat(phone("")) is None  # no country: nothing to probe


def test_canned_queries_follow_the_categories_of_the_notes_with_or_without_a_tag():
    cats = markets.market_categories
    assert cats({"notes": "onboarding MA: sports, fashion"}).strip() == "sports, fashion"
    assert cats({"notes": "onboarding MA [local]: electronics, home"}).strip() == "electronics, home"
    assert markets.canned_queries("MA", "sports") == ["ballon de football", "tapis de yoga"]
    assert markets.canned_queries("MA", cats({"notes": "x"})) == ["téléphone portable", "écouteurs"]


def test_a_brand_typed_as_two_words_keeps_its_first_word():
    from app.core import product_lexicon as lex

    assert lex.extract_product("Phone case for one plus p10 pro").phrase == "phone case for oneplus p10 pro"
    assert lex.extract_product("I want one plus 12 case").phrase == "oneplus 12 case"
    assert lex.extract_product("air pods case").phrase == "airpods case"
    assert lex.extract_product("buy one pillow").phrase  # "one" alone is still a filler word


def test_llm_defaults_to_hermes_when_no_llm_is_configured(monkeypatch):
    from app.config import Settings

    env = {"HERMES_MODE": "http", "HERMES_URL": "https://agent.example/", "HERMES_API_KEY": "k",
           "HERMES_MODEL": "hermes-agent", "LLM_BASE_URL": "", "LLM_MODEL": "", "LLM_API_KEY": ""}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    s = Settings(_env_file=None)
    assert s.llm_enabled and s.llm_base_url == "https://agent.example/v1" and s.llm_model == "hermes-agent"
    monkeypatch.setenv("LLM_VIA_HERMES", "false")
    assert not Settings(_env_file=None).llm_enabled
