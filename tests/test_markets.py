"""Self-learning store markets: data-driven selection, health transitions, exploration, country onboarding.
Hermes and the network are never called: `_ask`, the probes and the queue are mocked."""

import random
from datetime import UTC, datetime, timedelta

import pytest

from app.agent import onboard
from app.agent import setup as agent_setup
from app.config import get_settings
from app.core import device_fetch, markets, regions
from app.core.markets import apply_result, select_markets
from app.db import postgrest, repo
from app.db.postgrest import DBError
from tests.fake_db import FakeDB

USER = "00000000-0000-0000-0000-0000000000aa"


def prov(pid, country, priority=50, **kw):
    return {"id": pid, "name": pid, "domain": f"{pid}.example", "country": country, "priority": priority,
            "is_enabled": True, **kw}


PROVIDERS = [
    prov("amazon_de", "DE", 10), prov("amazon_com", "US", 10), prov("ebay", None, 30),
    prov("aliexpress", None, 60, setup_status="blocked"), prov("google_shopping", None, 5),
    prov("walmart", "US", 25, setup_status="blocked"), prov("bestbuy", "US", 20),
    prov("mediamarkt_de", "DE", 20), prov("otto_de", "DE", 40),
]


def mk(pid, country, status="active", via="server", priority=None, **kw):
    p = next((x for x in PROVIDERS if x["id"] == pid), None)
    return {"provider_id": pid, "country": country, "kind": "global" if country == "*" else "local",
            "priority": priority if priority is not None else (p["priority"] if p else 100), "status": status,
            "via": via, "ships_to_country": None, "success_count": 0, "fail_count": 0, "consecutive_fails": 0,
            "last_checked_at": None, "next_check_at": None, "avg_relevance": None, "avg_items": None,
            "search_url_template": None, **kw}


ROWS = [
    mk("amazon_de", "DE"), mk("mediamarkt_de", "DE"), mk("otto_de", "DE"),
    mk("amazon_com", "US"), mk("bestbuy", "US"), mk("walmart", "US", "blocked", "device"),
    mk("ebay", "*"), mk("google_shopping", "*"), mk("aliexpress", "*", "blocked", "device"),
]


def ids(sel):
    return [p["id"] for p in sel.providers]


def sel(country, currency, device=False, limit=5, rows=ROWS, providers=PROVIDERS):
    return select_markets(providers, rows, country, currency, device, limit, rng=random.Random(1))


# ------------------------------------------------------------------------------------------------ selection
@pytest.mark.parametrize("device", [False, True])
def test_us_user_gets_us_and_global_never_other_countries(device):
    s = sel("US", "USD", device=device, limit=8)
    got = ids(s)
    assert s.source == "markets"
    assert got[0] in ("amazon_com", "bestbuy")  # local first
    assert {"amazon_com", "bestbuy", "ebay"} <= set(got)
    assert not {"amazon_de", "mediamarkt_de", "otto_de"} & set(got)
    assert ("walmart" in got) is device  # blocked for the server, loadable by the phone
    assert ("aliexpress" in got) is device


def test_local_and_global_get_a_slot_each():
    s = sel("US", "USD", limit=2)
    assert ids(s) == ["bestbuy", "ebay"] or ids(s) == ["amazon_com", "google_shopping"] or (
        len(s.providers) == 2 and any(p["country"] for p in s.providers) and any(
            not p["country"] for p in s.providers))


def test_morocco_without_local_markets_global_first_then_affinity():
    got = ids(sel("MA", "MAD", limit=6))
    assert "bestbuy" not in got and "walmart" not in got  # US-only stores never
    assert "amazon_com" in got  # the .com Amazon store is GLOBAL for Morocco
    assert "amazon_de" in got  # the Amazon store loaded as amazon.fr (affinity family FR)
    assert {"ebay", "google_shopping"} <= set(got)
    assert got.index("amazon_de") > got.index("ebay")  # local -> global -> affinity


def test_morocco_with_local_market_keeps_one_nearby_store():
    providers = [*PROVIDERS, prov("jumia_ma", "MA"), prov("avito_ma", "MA")]
    rows = [*ROWS, mk("jumia_ma", "MA", priority=50), mk("avito_ma", "MA", priority=60)]
    got = ids(sel("MA", "MAD", limit=7, rows=rows, providers=providers))
    assert got[:2] == ["jumia_ma", "avito_ma"]
    assert "amazon_de" in got and "ebay" in got  # carrier (amazon.fr) comes last, after local + global


def test_missing_rows_fall_back_to_regions():
    for rows in (None, []):
        s = sel("MA", "MAD", rows=rows)
        assert s.source == "regions" and ids(s) == [p["id"] for p in regions.pick_providers(PROVIDERS, "MA", "MAD", 5)]
    only_foreign = [mk("amazon_de", "DE")]  # the user's country has no rows at all
    assert sel("US", "USD", rows=only_foreign).source == "regions"


def test_ships_false_and_dead_are_skipped_degraded_only_fills():
    rows = [mk("amazon_com", "US", ships_to_country=False), mk("bestbuy", "US"), mk("ebay", "*"),
            mk("google_shopping", "*"), mk("walmart", "US", "dead", "device"),
            mk("otto_de", "US", "degraded")]
    got = ids(sel("US", "USD", device=False, rows=rows))
    assert "amazon_com" not in got and "walmart" not in got
    assert got[:3] == ["bestbuy", "google_shopping", "ebay"] and "otto_de" not in got  # 3 main stores: no filler
    us = [*PROVIDERS, prov("shop_us1", "US"), prov("shop_us2", "US")]
    only_one = [mk("bestbuy", "US"), mk("shop_us1", "US", "degraded"), mk("shop_us2", "US", "degraded")]
    assert set(ids(sel("US", "USD", rows=only_one, providers=us))) == {"bestbuy", "shop_us1", "shop_us2"}


def test_blocked_with_device_path_needs_the_device_online():
    rows = [mk("bestbuy", "US"), mk("ebay", "*"), mk("aliexpress", "*", "blocked", "both")]
    assert "aliexpress" not in ids(sel("US", "USD", device=False, rows=rows))
    assert "aliexpress" in ids(sel("US", "USD", device=True, rows=rows))
    server_only = [mk("bestbuy", "US"), mk("ebay", "*"), mk("aliexpress", "*", "blocked", "server")]
    assert "aliexpress" not in ids(sel("US", "USD", device=True, rows=server_only))


def test_exploration_picks_one_least_recently_checked_due_candidate():
    now = datetime.now(UTC)
    providers = [*PROVIDERS, prov("shop_a", "US"), prov("shop_b", "US"), prov("shop_c", "US"), prov("shop_d", "US")]
    tpl = "https://shop.example/s?q={q}"
    rows = [*ROWS,
            mk("shop_a", "US", "candidate", "none", last_checked_at=(now - timedelta(hours=1)).isoformat(),
               search_url_template=tpl),
            mk("shop_b", "US", "testing", "none", last_checked_at=(now - timedelta(hours=5)).isoformat(),
               search_url_template=tpl),
            mk("shop_c", "US", "candidate", "none", next_check_at=(now + timedelta(hours=1)).isoformat(),
               search_url_template=tpl),  # not due
            mk("shop_d", "US", "candidate", "none")]  # no template, no device: cannot be probed
    s = sel("US", "USD", rows=rows, providers=providers)
    assert s.explore["id"] == "shop_b" and s.explore_row["status"] == "testing"
    assert "shop_b" not in ids(s)  # never part of the real result list
    never_checked = [mk("shop_a", "US", "candidate", "none", search_url_template=tpl),
                     mk("shop_b", "US", "candidate", "none", last_checked_at=now.isoformat(),
                        search_url_template=tpl)]
    assert sel("US", "USD", rows=[*ROWS, *never_checked], providers=providers).explore["id"] == "shop_a"


def test_generic_device_job_for_onboarded_store():
    p = prov("jumia_ma", "MA", search_url_template="https://www.jumia.ma/catalog/?q={q}", domain="jumia.ma")
    job = device_fetch.build_job(p, {"country": "MA", "currency": "MAD", "locale": "fr"}, "search", query="phone x")
    assert job["extractor"] == "jumia_search" and job["allowed_host"] == "jumia.ma"  # the Jumia family extractor
    assert job["url"] == "https://www.jumia.ma/catalog/?q=t%C3%A9l%C3%A9phone+x"  # French shop, French words
    assert device_fetch.supported(p) and not device_fetch.supported(prov("x", "MA"))


# ------------------------------------------------------------------------------------------------ transitions
def step(row, outcome, **kw):
    return {**row, **apply_result(row, outcome, **kw)}


def test_promotion_candidate_to_active():
    row = mk("shop", "US", "candidate", "none")
    row = step(row, "ok", items=8, relevance_score=0.9, via="device")
    assert row["status"] == "testing" and row["via"] == "device" and row["success_count"] == 1
    row = step(row, "ok", items=8, relevance_score=0.9, via="server")
    assert row["status"] == "testing" and row["via"] == "both"
    row = step(row, "ok", items=8, relevance_score=0.9)
    assert row["status"] == "active" and row["success_count"] == 3 and row["consecutive_fails"] == 0


def test_low_relevance_blocks_promotion():
    row = mk("shop", "US", "testing", "server", success_count=2, avg_relevance=0.3)
    assert step(row, "ok", items=5, relevance_score=0.3)["status"] == "testing"


def test_neutral_changes_no_status_or_counters():
    row = mk("shop", "US", "active", consecutive_fails=2)
    new = step(row, "neutral", items=5, relevance_score=0.0)
    assert new["status"] == "active" and new["consecutive_fails"] == 2 and new["fail_count"] == 0


def test_demotion_backoff_and_recovery():
    now = datetime(2026, 12, 18, tzinfo=UTC)
    row = mk("shop", "US", "active")
    waits = []
    for i in range(1, 7):
        row = step(row, "fail", error="timeout", now=now)
        waits.append(repo._parse_ts(row["next_check_at"]) - now)
        assert row["consecutive_fails"] == i
        assert row["status"] == ("active" if i < 3 else "degraded" if i < 6 else "blocked")
    assert waits[0] == timedelta(minutes=15) and waits[1] == timedelta(minutes=30)
    assert waits[5] == timedelta(minutes=15 * 32)
    for _ in range(14):  # keep failing: capped at 7 days, then dead after 20
        row = step(row, "fail", now=now)
    assert row["status"] == "dead" and repo._parse_ts(row["next_check_at"]) - now == timedelta(days=7)
    row = step(row, "ok", items=4, relevance_score=0.8, now=now)  # recovery: probation, then active
    assert row["status"] == "degraded" and row["consecutive_fails"] == 0
    assert step(row, "ok", items=4, relevance_score=0.8, now=now)["status"] == "active"


def test_candidates_that_keep_failing_get_blocked():
    row = mk("shop", "US", "candidate", "none")
    for _ in range(4):
        row = step(row, "fail")
    assert row["status"] == "blocked"


# ------------------------------------------------------------------------------------------------ database
@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setenv("HERMES_MODE", "mock")
    monkeypatch.setenv("API_ANYTHING_URL", "")
    monkeypatch.setenv("LLM_BASE_URL", "")
    monkeypatch.setenv("REDIS_URL", "")
    get_settings.cache_clear()
    monkeypatch.setattr(repo, "_providers_cache", None)
    f = FakeDB()
    for name in ("select", "select_one", "insert", "update", "delete", "rpc"):
        monkeypatch.setattr(postgrest.db, name, getattr(f, name))
    f.t("providers").extend(dict(p) for p in PROVIDERS)
    yield f
    get_settings.cache_clear()


async def test_tables_missing_fall_back_once(fake, monkeypatch, caplog):
    calls = []

    async def boom(table, **kw):
        calls.append(table)
        raise DBError(404, '{"code":"PGRST205","message":"Could not find the table provider_markets"}', "select")

    monkeypatch.setattr(postgrest.db, "select", boom)
    assert await markets.load("US") is None and await markets.load("US") is None
    assert calls == ["provider_markets"]  # asked once, then left alone
    assert caplog.text.count("provider_markets unavailable") == 1
    assert await markets.record_market_result("ebay", "*", "ok") is None
    assert await onboard.request_onboarding("US") is False


async def test_record_market_result_persists(fake):
    fake.t("provider_markets").append({"id": "m1", **mk("shop", "US", "candidate", "none")})
    row = await markets.record_market_result("shop", "US", "ok", items=6, relevance=0.8, via="server")
    assert row["status"] == "testing"
    stored = fake.t("provider_markets")[0]
    assert stored["status"] == "testing" and stored["via"] == "server" and stored["success_count"] == 1
    assert stored["next_check_at"] and stored["avg_relevance"] == 0.8
    assert await markets.record_market_result("nope", "US", "ok") is None


async def test_load_returns_country_and_global_rows(fake):
    fake.t("provider_markets").extend(dict(r) for r in ROWS)
    got = await markets.load("US")
    assert {r["country"] for r in got} == {"US", "*"}
    assert await markets.load("MA") and {r["country"] for r in await markets.load("MA")} == {"*"}


# ------------------------------------------------------------------------------------------------ exploration
def _search_run(fake, country="US", currency="USD"):
    from app.core.orchestrator import SearchRun

    search = {"id": "s1", "user_id": USER, "query": "wireless headphones",
              "intent": {"query": "wireless headphones"}}
    return SearchRun(search, {"id": USER, "country": country, "currency": currency}, fake.t("providers"), None)


@pytest.mark.parametrize(("status", "shown"), [("candidate", False), ("testing", False), ("active", True)])
async def test_exploration_results_shown_only_for_active_and_relevant(fake, monkeypatch, status, shown):
    p = prov("newshop", "US", domain="newshop.example")
    fake.t("providers").append(p)
    fake.t("provider_markets").append({"id": "m1", **mk("newshop", "US", status, "none")})
    run = _search_run(fake)

    async def fetch(provider, query):
        return ([{"title": "Wireless headphones Pro", "url": "https://newshop.example/p/1", "price": 49.0,
                  "currency": "USD"},
                 {"title": "Garden hose 10m", "url": "https://newshop.example/p/2", "price": 9.0,
                  "currency": "USD"}], "server", None)

    monkeypatch.setattr(run, "_explore_fetch", fetch)
    await run._explore(p, fake.t("provider_markets")[0], "wireless headphones")
    titles = [x["title"] for x in fake.t("products")]
    assert bool(titles) is shown
    if shown:
        assert titles == ["Wireless headphones Pro"]  # the irrelevant one never appears
    stats = fake.t("provider_markets")[0]
    assert stats["success_count"] == 1 and stats["avg_relevance"] == 0.5 and stats["avg_items"] == 2.0
    assert stats["via"] == "server"


async def test_exploration_failure_counts_and_never_raises(fake, monkeypatch):
    p = prov("newshop", "US", domain="newshop.example")
    fake.t("provider_markets").append({"id": "m1", **mk("newshop", "US", "candidate", "none")})
    run = _search_run(fake)

    async def fetch(provider, query):
        raise RuntimeError("boom")

    monkeypatch.setattr(run, "_explore_fetch", fetch)
    await run._explore(p, fake.t("provider_markets")[0], "wireless headphones")
    row = fake.t("provider_markets")[0]
    assert row["fail_count"] == 1 and row["consecutive_fails"] == 1 and fake.t("products") == []


async def test_search_uses_markets_and_records_results(fake, monkeypatch):
    """discover(): stores come from the market rows; every store's outcome lands back in its row."""
    monkeypatch.setenv("MAX_PROVIDERS_PER_SEARCH", "3")
    monkeypatch.setenv("WIDEN_BUDGET_S", "0")  # this test is about the first wave's store choice
    get_settings.cache_clear()
    fake.t("providers").clear()
    fake.t("providers").extend(dict(p) for p in PROVIDERS)
    fake.t("provider_markets").extend({"id": f"m{i}", **r} for i, r in enumerate(ROWS))
    fake.t("profiles").append({"id": USER, "country": "US", "currency": "USD", "timezone": "UTC", "plan": "free"})
    seen = []
    from app.core import orchestrator

    async def fake_execute(spec):
        if spec.task_type != "discover":
            return None
        seen.append(spec.provider["id"])
        if spec.provider["id"] == "google_shopping":
            return None  # this store returns nothing
        return {"items": [{"title": "Wireless headphones X", "url": f"https://{spec.provider['id']}.example/p",
                           "price": 20.0, "currency": "USD"}]}

    monkeypatch.setattr(orchestrator, "execute", fake_execute)
    search = (await fake.insert("searches", {"user_id": USER, "query": "wireless headphones",
                                             "intent": {"query": "wireless headphones"}}))[0]
    await orchestrator.run_search(search["id"])
    assert set(seen) == {"ebay", "amazon_com", "google_shopping", "bestbuy"}  # the core + the local store's own place
    by = {r["provider_id"]: r for r in fake.t("provider_markets")}
    assert by["google_shopping"]["fail_count"] == 1 and by["google_shopping"]["status"] == "active"
    ok_ids = [i for i in seen if i != "google_shopping"]
    assert all(by[i]["success_count"] == 1 for i in ok_ids)


# ------------------------------------------------------------------------------------------------ onboarding
@pytest.fixture
def hermes_http(monkeypatch, fake):
    monkeypatch.setenv("HERMES_MODE", "http")
    monkeypatch.setenv("ONBOARD_MAX_STORES_PER_RUN", "2")
    get_settings.cache_clear()
    queued = []

    async def enqueue(job, **kw):
        queued.append((job, kw))

    monkeypatch.setattr("app.workers.queue.enqueue", enqueue)
    return queued


async def test_onboarding_enqueues_once_per_country(fake, hermes_http):
    queued = hermes_http
    assert await onboard.request_onboarding("MA", USER) is True
    onboard._asked.clear()  # another process / worker asks too: the DB row is the lock
    assert await onboard.request_onboarding("ma", USER) is False
    assert await onboard.request_onboarding("MA", USER) is False  # (and the in-process cache)
    assert [j for j, _ in queued] == ["onboard_country"] and queued[0][1]["_job_id"] == "onboard:MA"
    assert fake.t("country_onboarding")[0]["status"] == "pending"
    # done: never again by itself, even with an old refresh date. Failed with a retry date passed: once again.
    row = fake.t("country_onboarding")[0]
    row.update(status="done", next_refresh_at=(datetime.now(UTC) + timedelta(days=10)).isoformat())
    onboard._asked.clear()
    assert await onboard.request_onboarding("MA") is False
    row["next_refresh_at"] = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    onboard._asked.clear()
    assert await onboard.request_onboarding("MA") is False
    row["status"] = "failed"
    onboard._asked.clear()
    assert await onboard.request_onboarding("MA") is True and len(queued) == 2
    onboard._asked.clear()
    assert await onboard.request_onboarding("MA") is False  # pending now
    # a pending job that never ran (worker died) is picked up again after 30 minutes
    row["requested_at"] = (datetime.now(UTC) - timedelta(minutes=45)).isoformat()
    onboard._asked.clear()
    assert await onboard.request_onboarding("MA") is True and len(queued) == 3


async def test_onboarding_not_requested_without_http_hermes_or_for_bad_country(fake, monkeypatch):
    assert await onboard.request_onboarding("MA") is False  # mock mode: nothing to discover with
    monkeypatch.setenv("HERMES_MODE", "http")
    get_settings.cache_clear()
    assert await onboard.request_onboarding(None) is False and await onboard.request_onboarding("MAR") is False


def test_parse_stores_validates_everything():
    data = {"stores": [
        {"name": "Jumia", "domain": "https://www.jumia.ma/", "kind": "local", "ships_to_country": True,
         "search_url": "https://www.jumia.ma/catalog/?q={q}", "categories": ["electronics", 3]},
        {"name": "Evil", "domain": "evil.example", "kind": "global", "search_url": "https://other.test/?q={q}"},
        {"name": "Local", "domain": "localhost"}, {"name": "IP", "domain": "10.0.0.1"},
        {"name": "Dup", "domain": "jumia.ma"}, "garbage", {"domain": "bad domain.com"},
    ]}
    out = onboard.parse_stores(data, "MA", 10)
    assert [s["domain"] for s in out] == ["jumia.ma", "evil.example"]
    assert out[0]["template"] == "https://www.jumia.ma/catalog/?q={q}" and out[0]["ships"] is True
    assert out[1]["template"] is None and out[1]["kind"] == "global"
    assert onboard.parse_stores(None, "MA", 5) == [] and len(onboard.parse_stores(data, "MA", 1)) == 1


STORES = {"stores": [
    {"name": "Jumia", "domain": "jumia.ma", "kind": "local", "ships_to_country": True,
     "search_url": "https://www.jumia.ma/catalog/?q={q}"},
    {"name": "Avito", "domain": "avito.ma", "kind": "local", "ships_to_country": True,
     "search_url": "https://www.avito.ma/?q={q}"},
    {"name": "Electroplanet", "domain": "electroplanet.ma", "kind": "local",
     "search_url": "https://www.electroplanet.ma/s?q={q}"},
    {"name": "Deadshop", "domain": "deadshop.ma", "kind": "local", "search_url": "https://deadshop.ma/s?q={q}"},
    {"name": "eBay", "domain": "ebay.com", "kind": "global", "ships_to_country": True,
     "search_url": "https://www.ebay.com/sch/i.html?_nkw={q}"},
]}


@pytest.fixture
def onboarding_env(fake, hermes_http, monkeypatch):
    fake.t("providers").append(prov("ebay", None, 30, domain="ebay.com"))  # providers is already seeded
    fake.t("providers")[:] = [p for p in fake.t("providers") if p["id"] != "ebay"] + [
        prov("ebay", None, 30, domain="ebay.com")]
    asked, learned = [], []

    async def ask(prompt, *, timeout, session=None, on_text=None):
        asked.append(prompt)
        return STORES, 1000, "text"

    async def install():
        return {"cli_command": "api-anything"}

    async def setup_provider(provider, inst, *, query=None, emit=None):
        learned.append(provider["id"])
        return "active"

    async def probe_server(provider, query, country, timeout_s=8.0):
        if provider["id"] == "deadshop_ma":
            return markets.Probe(state="blocked", error="bot check")
        return markets.Probe(items=[{"title": "Smartphone Samsung Galaxy phone", "url": f"https://x.example/{n}",
                                     "price": 100.0 + n} for n in range(3)], state="ok")

    monkeypatch.setattr(agent_setup, "_ask", ask)
    monkeypatch.setattr(agent_setup, "latest_install", install)
    monkeypatch.setattr(agent_setup, "setup_provider", setup_provider)
    monkeypatch.setattr(markets, "probe_server", probe_server)
    return fake, asked, learned


async def test_onboard_country_discovers_probes_and_respects_stores_per_run(onboarding_env):
    fake, asked, learned = onboarding_env
    await fake.insert("country_onboarding", {"country": "MA", "status": "pending"})
    res = await onboard.onboard_country("MA")
    assert len(asked) == 1 and "Morocco" in asked[0]
    prov_ids = {p["id"] for p in fake.t("providers")}
    assert {"jumia_ma", "avito_ma", "electroplanet_ma", "deadshop_ma"} <= prov_ids
    jumia = next(p for p in fake.t("providers") if p["id"] == "jumia_ma")
    assert jumia["is_enabled"] and jumia["needs_proxy"] and jumia["setup_status"] == "pending"
    by = {r["provider_id"]: r for r in fake.t("provider_markets")}
    assert by["jumia_ma"]["country"] == "MA" and by["jumia_ma"]["search_url_template"].startswith("https://www.jumia")
    assert "ebay" not in by or by["ebay"]["country"] == "*"
    assert len(learned) == 2  # ONBOARD_MAX_STORES_PER_RUN=2: Hermes only for two stores
    assert sorted(by[i]["status"] for i in learned) == ["active", "active"]
    assert by["deadshop_ma"]["status"] == "blocked" and by["deadshop_ma"]["fail_count"] == 1  # 403: blocked, no Hermes
    assert "deadshop_ma" not in learned
    assert res["status"] == "pending"  # more stores left: resumes later
    ob = fake.t("country_onboarding")[0]
    assert ob["status"] == "pending" and ob["stores_found"] >= 4 and ob["next_refresh_at"]
    # resume: no second discovery (candidates are left), the remaining store gets set up
    await onboard.onboard_country("MA")
    assert len(asked) == 1 and len(learned) == 3
    by = {r["provider_id"]: r for r in fake.t("provider_markets")}
    assert sum(1 for r in by.values() if r["status"] == "active" and r["country"] == "MA") == 3


async def test_onboard_country_stops_at_daily_token_budget(onboarding_env, monkeypatch):
    fake, asked, learned = onboarding_env
    monkeypatch.setenv("ONBOARD_DAILY_TOKEN_BUDGET", "5000")
    get_settings.cache_clear()
    recent = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
    await fake.insert("country_onboarding", {"country": "US", "status": "done", "tokens_used": 5000,
                                              "finished_at": recent})
    await fake.insert("country_onboarding", {"country": "MA", "status": "pending"})
    res = await onboard.onboard_country("MA")
    assert asked == [] and learned == [] and res["status"] == "pending" and "budget" in res["error"]
    assert "used 5000 of 5000" in res["error"]
    # budget reached in the middle of a run: discovery paid, the learn step stops
    fake.t("country_onboarding")[:] = [r for r in fake.t("country_onboarding") if r["country"] == "MA"]
    from app.agent import hermes_budget

    hermes_budget.reset()  # (the first phase's history floor lived in the shared counter)
    monkeypatch.setenv("ONBOARD_DAILY_TOKEN_BUDGET", "1500")
    monkeypatch.setenv("ONBOARD_SCOUT_ESTIMATE_TOKENS", "1000")
    monkeypatch.setenv("ONBOARD_CALL_ESTIMATE_TOKENS", "1000")
    get_settings.cache_clear()
    await onboard.onboard_country("MA")
    assert len(asked) == 1 and learned == []
    assert fake.t("country_onboarding")[0]["status"] == "pending"
    assert any(r["status"] == "candidate" for r in fake.t("provider_markets"))


async def test_onboard_country_never_raises(onboarding_env, monkeypatch):
    fake, asked, _ = onboarding_env

    async def boom(*a, **k):
        raise RuntimeError("hermes down")

    monkeypatch.setattr(agent_setup, "_ask", boom)
    await fake.insert("country_onboarding", {"country": "MA", "status": "pending"})
    res = await onboard.onboard_country("MA")
    assert res["status"] == "failed"
    ob = fake.t("country_onboarding")[0]
    assert ob["status"] == "failed" and "hermes down" in ob["error"] and ob["next_refresh_at"]


async def test_markets_tick_rechecks_due_markets(fake, monkeypatch):
    fake.t("providers").append(prov("newshop", "US", domain="newshop.example"))
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    fake.t("provider_markets").extend([
        {"id": "m1", **mk("newshop", "US", "testing", "none", next_check_at=past,
                          search_url_template="https://newshop.example/s?q={q}")},
        {"id": "m2", **mk("bestbuy", "US", "active", "none", next_check_at=past)},  # no path: just pushed back
    ])

    async def probe_server(provider, query, country, timeout_s=8.0):
        return markets.Probe(items=[{"title": "Phone case and phone", "url": "https://newshop.example/p"}], state="ok")

    monkeypatch.setattr(markets, "probe_server", probe_server)
    out = await onboard.markets_tick()
    assert out["checked"] == 2 and out["ok"] == 1
    by = {r["provider_id"]: r for r in fake.t("provider_markets")}
    assert by["newshop"]["success_count"] == 1 and by["newshop"]["via"] == "server"
    assert by["bestbuy"]["next_check_at"] > past and by["bestbuy"]["success_count"] == 0


# ------------------------------------------------------------------------------------------------ admin
async def test_admin_markets_endpoints(fake, hermes_http, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("ADMIN_API_KEY", "k")
    monkeypatch.setenv("INLINE_WORKER", "false")
    get_settings.cache_clear()
    fake.t("provider_markets").extend(dict(r) for r in ROWS)
    from app.main import app

    h = {"X-Admin-Key": "k"}
    with TestClient(app) as c:
        assert c.get("/v1/admin/markets").status_code == 403
        r = c.get("/v1/admin/markets", params={"country": "US"}, headers=h)
        assert r.status_code == 200 and r.json()["available"] is True
        assert {m["country"] for m in r.json()["markets"]} == {"US", "*"}
        assert r.json()["counts"]["active"] >= 3
        r = c.post("/v1/admin/markets/onboard", json={"country": "ma"}, headers=h)
        assert r.status_code == 202 and r.json() == {"queued": True, "country": "MA", "note": None}
        assert c.post("/v1/admin/markets/onboard", json={"country": "MA"}, headers=h).json()["queued"] is False
        assert c.post("/v1/admin/markets/onboard", json={"country": "MAR"}, headers=h).status_code == 422
        assert [o["country"] for o in c.get("/v1/admin/markets", headers=h).json()["onboarding"]] == ["MA"]


# ------------------------------------------------------------------------------------------------ regressions
async def test_old_setup_runs_do_not_block_onboarding(onboarding_env):
    """Production bug: 'daily token budget exhausted' with nothing spent by onboarding today. Old provider setup
    runs (earlier days, and runs today that are not onboarding) must not count against the onboarding budget."""
    fake, asked, learned = onboarding_env
    old = (datetime.now(UTC) - timedelta(days=3)).isoformat()
    for _ in range(5):
        await fake.insert("agent_setup_runs", {"step": "learn", "tokens_used": 500_000, "started_at": old})
    await fake.insert("country_onboarding", {"country": "US", "status": "done", "tokens_used": None,
                                              "finished_at": datetime.now(UTC).isoformat()})  # NULL counts as 0
    await fake.insert("country_onboarding", {"country": "DE", "status": "done", "tokens_used": 900_000,
                                              "finished_at": old})  # outside the 24h window
    await fake.insert("country_onboarding", {"country": "MA", "status": "pending",
                                              "error": "daily token budget exhausted; will retry"})
    st = await onboard.budget_state()
    assert st["used"] == 0 and st["remaining"] == st["budget"]
    await onboard.onboard_country("MA")
    assert len(asked) == 1 and learned  # it ran


async def test_ignore_budget_runs_anyway(onboarding_env, monkeypatch):
    fake, asked, _ = onboarding_env
    monkeypatch.setenv("ONBOARD_DAILY_TOKEN_BUDGET", "10")
    get_settings.cache_clear()
    await fake.insert("country_onboarding", {"country": "US", "status": "done", "tokens_used": 50,
                                              "finished_at": datetime.now(UTC).isoformat()})
    await fake.insert("country_onboarding", {"country": "MA", "status": "pending"})
    assert (await onboard.onboard_country("MA"))["status"] == "pending" and asked == []
    await onboard.onboard_country("MA", ignore_budget=True)
    assert len(asked) == 1


async def test_hermes_empty_seeds_known_stores_and_backs_off(onboarding_env, monkeypatch):
    fake, asked, _ = onboarding_env

    async def ask(prompt, *, timeout, session=None, on_text=None):
        asked.append(prompt)
        return {"stores": []}, 100, "text"

    monkeypatch.setattr(agent_setup, "_ask", ask)
    await fake.insert("country_onboarding", {"country": "MA", "status": "pending"})
    res = await onboard.onboard_country("MA")
    by = {r["provider_id"]: r for r in fake.t("provider_markets")}
    assert {"avito_ma", "jumia_ma", "electroplanet_ma"} <= set(by)
    assert all(r["status"] in ("candidate", "testing", "active") for r in by.values())
    ob = fake.t("country_onboarding")[0]
    assert res["status"] == "failed" and ob["status"] == "failed" and "no stores" in ob["error"]
    assert "(attempt 1)" in ob["error"] and ob["next_refresh_at"]
    # next failures wait longer: 1 h, 6 h, 24 h (max)
    assert [onboard.retry_delay(n) for n in (1, 2, 3, 9)] == [timedelta(hours=h) for h in (1, 6, 24, 24)]
    await onboard.onboard_country("MA")
    assert "(attempt 2)" in fake.t("country_onboarding")[0]["error"]
    assert len(asked) == 2  # Hermes is asked again (no 'resumes later' shortcut)
    await onboard.onboard_country("MA")  # third failure: no more automatic tries
    ob = fake.t("country_onboarding")[0]
    assert "(attempt 3)" in ob["error"] and ob["next_refresh_at"] is None


async def test_hermes_error_does_not_leave_country_pending_without_stores(onboarding_env, monkeypatch):
    fake, _, _ = onboarding_env

    async def boom(*a, **k):
        raise RuntimeError("hermes down")

    monkeypatch.setattr(agent_setup, "_ask", boom)
    monkeypatch.setattr(markets, "probe_server", lambda *a, **k: _none())
    await fake.insert("country_onboarding", {"country": "FR", "status": "pending"})
    res = await onboard.onboard_country("FR")
    assert res["status"] == "failed" and "hermes down" in res["error"]
    assert {"leboncoin_fr", "fnac"} <= {r["provider_id"] for r in fake.t("provider_markets")}


async def _none():
    return markets.Probe(state="error", error="x")


def test_known_stores_are_well_formed():
    from app.agent import known_stores

    for c, entries in known_stores.KNOWN.items():
        out = onboard.parse_stores({"stores": [{"name": n, "domain": d, "kind": "local", "search_url": t}
                                               for n, d, t, _ in entries]}, c, 99)
        assert len(out) == len(entries) and all(o["template"] for o in out), c


def test_scout_prompt_covers_local_classifieds_and_global():
    from app.agent import prompts

    p = prompts.market_scout_prompt("MA", "Morocco", ["amazon.com"], 25)
    for word in ("CLASSIFIEDS", "Avito", "GLOBAL", "confidence", "{q}", "at most 25"):
        assert word in p


# ------------------------------------------------------------------------------------------------ per-path health
def test_server_fail_with_working_device_keeps_market_active():
    row = mk("aliexpress", "*", "degraded", "server", fail_count=5, consecutive_fails=3,
             device_ok_count=0, device_fail_count=0, server_ok_count=0, server_fail_count=5)
    u = apply_result(row, "ok", items=20, relevance_score=0.9, via="device")
    assert u["status"] == "active" and u["via"] == "both" and u["device_ok_count"] == 1
    row = {**row, **u}
    u = apply_result(row, "fail", error="no products", via="server")
    assert u["status"] == "active" and u.get("consecutive_fails", 0) == 0
    assert u["server_fail_count"] == 6 and u["fail_count"] == row["fail_count"] + 1
    for _ in range(10):  # the server path keeps failing: still healthy, the phone delivers
        row = {**row, **apply_result(row, "fail", error="no products", via="server")}
    assert row["status"] == "active"


def test_all_paths_failing_degrades():
    row = mk("x", "US", "active", "both", device_ok_count=2, device_fail_count=0, server_ok_count=2,
             server_fail_count=0)
    for _ in range(3):  # a failure of every path (no single path reported)
        row = {**row, **apply_result(row, "fail", error="boom")}
    assert row["status"] == "degraded" and row["device_fail_count"] == 3 and row["server_fail_count"] == 3
    row = mk("y", "US", "active", "server", server_ok_count=5)  # server-only market: a server fail counts
    for _ in range(3):
        row = {**row, **apply_result(row, "fail", via="server")}
    assert row["status"] == "degraded"


def test_path_counters_optional_without_migration():
    row = mk("z", "US", "degraded", "device", success_count=4)  # no *_count columns in the row
    u = apply_result(row, "fail", via="server")  # via 'device' + successes: the phone path works
    assert "server_fail_count" not in u and u.get("status", "degraded") != "blocked"
    assert all(k not in u for k in ("device_ok_count", "server_ok_count"))


async def test_admin_markets_shows_budget(fake, hermes_http, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("ADMIN_API_KEY", "k")
    monkeypatch.setenv("INLINE_WORKER", "false")
    monkeypatch.setenv("ONBOARD_DAILY_TOKEN_BUDGET", "1000")
    get_settings.cache_clear()
    fake.t("country_onboarding").append({"country": "MA", "status": "done", "tokens_used": 300,
                                         "finished_at": datetime.now(UTC).isoformat(), "requested_at": None})
    from app.main import app

    h = {"X-Admin-Key": "k"}
    with TestClient(app) as c:
        b = c.get("/v1/admin/markets", params={"country": "MA"}, headers=h).json()["budget"]
        assert {k: b[k] for k in ("used", "budget", "remaining", "reserved", "window_hours")} == {
            "used": 300, "budget": 1000, "remaining": 700, "reserved": 0, "window_hours": 24}
        assert b["by_country"] == {"MA": 300}
        r = c.post("/v1/admin/markets/onboard", json={"country": "MA"}, headers=h)
        assert r.json()["queued"] is False  # cooldown (done, next refresh far away)
        r = c.post("/v1/admin/markets/onboard", json={"country": "MA", "force": True, "ignore_budget": True},
                   headers=h)
        assert r.json()["queued"] is True


# ------------------------------------------------------------------------------------------------ budget regression
async def test_hermes_budget_never_exceeds_cap_and_is_shared_between_concurrent_runs(fake, monkeypatch):
    """Production: 1.93 M tokens in 24 h against a 400 k budget (checked only at the start of a run). Now every Hermes
    call reserves an estimate first; three concurrent runs (MA, US, AT) share ONE counter."""
    import asyncio

    from app.agent import hermes_budget
    from app.agent import hermes_client as hc

    monkeypatch.setenv("ONBOARD_DAILY_TOKEN_BUDGET", "300000")
    monkeypatch.setenv("ONBOARD_CALL_ESTIMATE_TOKENS", "60000")
    monkeypatch.setenv("ONBOARD_MAX_TOKENS_PER_RUN", "1000000")
    get_settings.cache_clear()
    actual_calls = []

    async def chat(messages, *, timeout, session_key=None, idempotency_key=None, on_text=None):
        await asyncio.sleep(0)
        actual_calls.append(1)
        return '{"ok": true}', 90_000  # every call burns more than the 60k estimate

    monkeypatch.setattr(hc, "chat", chat)

    async def run_country(cc_):
        n = 0
        with hermes_budget.run(cc_):
            for _ in range(20):
                try:
                    await agent_setup._ask("x", timeout=5)
                except hermes_budget.BudgetExhausted:
                    break
                n += 1
        return n

    counts = await asyncio.gather(*(run_country(c) for c in ("MA", "US", "AT")))
    snap = await hermes_budget.state()
    assert sum(counts) == len(actual_calls)
    assert snap["used"] <= 300_000 + 30_000  # budget + ONE call's overshoot (90k actual - 60k estimate)
    assert snap["reserved"] == 0 and snap["remaining"] >= 0
    assert 1 < sum(counts) <= 4 and set(snap["by_country"]) <= {"MA", "US", "AT"}


async def test_per_run_cap_and_kill_switch(monkeypatch):
    from app.agent import hermes_budget

    monkeypatch.setenv("ONBOARD_MAX_TOKENS_PER_RUN", "100000")
    monkeypatch.setenv("ONBOARD_CALL_ESTIMATE_TOKENS", "60000")
    get_settings.cache_clear()
    with hermes_budget.run("MA") as r:
        async with hermes_budget.call("learn") as h:
            h.tokens = 70_000
        with pytest.raises(hermes_budget.BudgetExhausted):  # 70k spent + 60k estimate > 100k cap
            async with hermes_budget.call("learn"):
                pytest.fail("must not start")
        assert r.spent == 70_000 and "per-run" in (r.stopped or "")
    monkeypatch.setenv("ONBOARD_COUNTRIES", "false")
    get_settings.cache_clear()
    with hermes_budget.run("MA"), pytest.raises(hermes_budget.BudgetExhausted):
        await hermes_budget.check("scout")
    assert (await onboard.onboard_country("MA")).get("skipped")


async def test_only_one_onboarding_run_at_a_time_others_defer(onboarding_env):
    from app.agent import hermes_budget

    fake, asked, _ = onboarding_env
    await fake.insert("country_onboarding", {"country": "MA", "status": "pending"})
    async with hermes_budget.onboarding_lock() as got:
        assert got
        res = await onboard.onboard_country("MA")  # another run (US) holds the global lock
    assert "deferred" in res["skipped"] and asked == []
    row = fake.t("country_onboarding")[0]
    assert row["status"] == "pending" and row["next_refresh_at"]


# ------------------------------------------------------------------------------------------------ unproven stores
def test_unproven_stores_never_take_primary_slots():
    """Production: jumia_ma / marjane_ma (candidate), electroplanet_ma (testing, 403) filled 3 of 5 slots."""
    provs = PROVIDERS + [prov("jumia_ma", "MA", 50), prov("electroplanet_ma", "MA", 50, setup_status="active"),
                         prov("marjane_ma", "MA", 50), prov("amazon_ma_dummy", None, 90)]
    rows = [mk("jumia_ma", "MA", "candidate", "none"), mk("electroplanet_ma", "MA", "testing", "server"),
            mk("marjane_ma", "MA", "candidate", "none"), mk("ebay", "*"), mk("google_shopping", "*"),
            mk("aliexpress", "*", "active", "both"), mk("amazon_de", "MA", "active", "server", kind="global")]
    s = select_markets(provs, rows, "MA", "MAD", False, 5, rng=random.Random(1))
    got = ids(s)
    assert not {"jumia_ma", "electroplanet_ma", "marjane_ma"} & set(got)
    assert {"ebay", "google_shopping", "aliexpress"} <= set(got)
    assert s.explore is not None and s.explore["id"] in {"jumia_ma", "electroplanet_ma", "marjane_ma"}


def test_active_store_without_a_working_path_is_not_primary():
    rows = [mk("amazon_com", "US", "active", "none"), mk("bestbuy", "US", "active", "server"),
            mk("ebay", "*"), mk("google_shopping", "*"), mk("aliexpress", "*", "active", "both")]
    s = select_markets(PROVIDERS, rows, "US", "USD", False, 3, rng=random.Random(1))
    assert "bestbuy" in ids(s) and ids(s)[0] != "amazon_com"
    assert _viable_for(rows[0]) == "filler"


def _viable_for(row):
    return markets._viable(row, next(p for p in PROVIDERS if p["id"] == row["provider_id"]), False)


def test_store_wait_budget_is_short_for_unproven_markets():
    assert markets.store_wait_budget(None) == get_settings().store_wait_active_s
    assert markets.store_wait_budget(mk("ebay", "*")) == get_settings().store_wait_active_s
    assert markets.store_wait_budget(mk("x", "MA", "candidate", "none")) == 6.0
    assert markets.store_wait_budget(mk("x", "MA", "degraded", "server")) == 6.0
    assert markets.store_wait_budget(mk("x", "MA", "blocked", "device")) == get_settings().store_wait_active_s


# ------------------------------------------------------------------------------------------------ smart probing
def test_canned_queries_follow_the_store_category():
    assert markets.canned_queries("US", "electronics, home") == ["smartphone", "laptop"]
    assert markets.canned_queries("US", "fashion") == ["sneakers", "t-shirt"]
    assert markets.canned_queries("FR", "electronics")[1] == "ordinateur portable"
    assert len(markets.canned_queries("MA", None)) == 2
    notes = {"notes": "onboarding MA [local]: electronics, home"}
    assert markets.market_categories(notes).strip() == "electronics, home"


def test_probe_failures_are_classified():
    row = mk("x", "MA", "candidate", "none")
    blocked = apply_result(row, "fail", error="HTTP 403", hint="blocked")
    assert blocked["status"] == "blocked" and blocked["next_check_at"]
    r = row
    for i in range(3):
        u = apply_result(r, "fail", error="ConnectError", hint="dead")
        r = {**r, **u}
        assert u["status"] == ("dead" if i == 2 else "candidate")  # dead only after 3 tries
    ext = apply_result(row, "extractor", items=8, relevance_score=0.0)
    assert ext["notes" if "notes" in ext else "last_error"] and "needs_extractor" in ext["notes"]
    assert "status" not in ext and "consecutive_fails" not in ext  # never promoted, never penalised
    ok = apply_result({**row, "notes": "[needs_extractor]"}, "ok", items=5, relevance_score=0.9)
    assert "needs_extractor" not in ok["notes"] and ok["status"] == "testing"
    assert "needs_extractor" in markets.why_not_active({**row, **ext})


async def test_probe_queries_classifies_connect_errors_and_extractor_mismatch(monkeypatch):
    seen = []

    async def probe_server(provider, query, country, timeout_s=8.0):
        seen.append(query)
        if provider["id"] == "gone":
            return markets.Probe(state="error", error="ConnectError")
        return markets.Probe(items=[{"title": "Wooden spoon set", "url": "https://x.example/1"}], state="ok")

    monkeypatch.setattr(markets, "probe_server", probe_server)
    gone = await onboard.probe_queries({"id": "gone", "search_url_template": "https://g.example/?q={q}"}, "MA", None,
                                       ["smartphone", "laptop"])
    assert gone.kind == "dead" and seen == ["smartphone"]  # no point asking a second query
    seen.clear()
    mism = await onboard.probe_queries({"id": "m", "search_url_template": "https://m.example/?q={q}"}, "MA", None,
                                       ["smartphone", "laptop"])
    assert mism.kind == "extractor" and seen == ["smartphone", "laptop"] and not mism.ok
