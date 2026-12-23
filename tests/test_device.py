"""Smart browsing: device endpoints, job building per store / country, result validation, search orchestration."""

import asyncio
import shutil
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jwt
import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.core import device_fetch as df
from app.db import postgrest, repo
from tests.fake_db import FakeDB

SECRET = "test-secret-that-is-long-enough-for-hs256-signing"
USER = "00000000-0000-0000-0000-0000000000aa"
OTHER = "00000000-0000-0000-0000-0000000000bb"

PROVIDERS = [
    {"id": "amazon_de", "name": "Amazon.de", "domain": "amazon.de", "country": "DE", "priority": 10,
     "is_enabled": True},
    {"id": "amazon_com", "name": "Amazon.com", "domain": "amazon.com", "country": "US", "priority": 10,
     "is_enabled": True},
    {"id": "aliexpress", "name": "AliExpress", "domain": "aliexpress.com", "country": None, "priority": 60,
     "is_enabled": True, "setup_status": "blocked"},
    {"id": "ebay", "name": "eBay", "domain": "ebay.com", "country": None, "priority": 30, "is_enabled": True},
    {"id": "google_shopping", "name": "Google Shopping", "domain": "google.com", "country": None, "priority": 5,
     "is_enabled": True},
    {"id": "walmart", "name": "Walmart", "domain": "walmart.com", "country": "US", "priority": 25,
     "is_enabled": True, "setup_status": "blocked"},
    {"id": "bestbuy", "name": "Best Buy", "domain": "bestbuy.com", "country": "US", "priority": 20,
     "is_enabled": True},
    {"id": "mediamarkt_de", "name": "MediaMarkt", "domain": "mediamarkt.de", "country": "DE", "priority": 20,
     "is_enabled": True, "setup_status": "blocked"},
    {"id": "otto_de", "name": "OTTO", "domain": "otto.de", "country": "DE", "priority": 40, "is_enabled": True},
]
BY_ID = {p["id"]: p for p in PROVIDERS}


def _now(**delta) -> str:
    return (datetime.now(UTC) + timedelta(**delta)).isoformat()


def _profile(country, currency, **kw) -> dict:
    return {"id": USER, "country": country, "currency": currency, "locale": "en", "device_fetch_enabled": True,
            "device_fetch_wifi_only": True, "device_seen_at": _now(), **kw}


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setenv("HERMES_MODE", "mock")
    monkeypatch.setenv("API_ANYTHING_URL", "")
    monkeypatch.setenv("LLM_BASE_URL", "")
    monkeypatch.setenv("REDIS_URL", "")
    monkeypatch.setenv("DEVICE_FETCH_WAIT_S", "1.5")
    monkeypatch.setenv("DEVICE_FETCH_POLL_S", "0.02")
    monkeypatch.setenv("DEVICE_FETCH_PRODUCT_TOP", "0")
    get_settings.cache_clear()
    monkeypatch.setattr(repo, "_providers_cache", None)
    df._mem.clear()
    f = FakeDB()
    for name in ("select", "select_one", "insert", "update", "delete", "rpc"):
        monkeypatch.setattr(postgrest.db, name, getattr(f, name))
    f.t("providers").extend(dict(p) for p in PROVIDERS)
    f.t("profiles").append(_profile("DE", "EUR"))
    yield f
    get_settings.cache_clear()


@pytest.fixture
def client(fake, monkeypatch):
    monkeypatch.setenv("SUPABASE_JWT_SECRET", SECRET)
    monkeypatch.setenv("INLINE_WORKER", "false")
    get_settings.cache_clear()
    from app.main import app

    with TestClient(app) as c:
        yield c


def _auth(sub: str = USER) -> dict:
    tok = jwt.encode({"sub": sub, "role": "authenticated", "aud": "authenticated", "exp": int(time.time()) + 600},
                     SECRET, algorithm="HS256")
    return {"Authorization": f"Bearer {tok}"}


async def _job(f: FakeDB, provider="amazon_de", **kw) -> dict:
    job = df.build_job(BY_ID[provider], _profile("DE", "EUR"), "search", query="wireless earbuds")
    row = {**job, "user_id": USER, "search_id": None, "status": "queued", "expires_at": _now(seconds=60), **kw}
    return (await f.insert("device_fetch_jobs", row))[0]


def _amz(n: int, **kw) -> dict:
    return {"title": f"Earbuds model {n}", "url": f"https://www.amazon.de/dp/B0TEST{n:04d}", "price": 19.99 + n,
            "currency": "EUR", "image": f"https://m.media-amazon.com/images/I/img{n}.jpg", "rating": 4.4,
            "review_count": 120, **kw}


# ------------------------------------------------------------------------------------------------ endpoints
def test_heartbeat_marks_device_online(client, fake):
    fake.t("profiles")[0]["device_seen_at"] = None
    r = client.post("/v1/device/heartbeat", json={"platform": "android", "network": "wifi", "app_version": "1.0"},
                    headers=_auth())
    assert r.status_code == 200 and r.json()["ok"] is True and r.json()["active"] is True
    assert len(r.json()["extractor_version"]) == 12
    assert df.device_available(fake.t("profiles")[0])
    # Wi-Fi only + cellular: never available
    r = client.post("/v1/device/heartbeat", json={"platform": "android", "network": "cellular"}, headers=_auth())
    assert r.json()["active"] is False and fake.t("profiles")[0]["device_seen_at"] is None
    assert client.post("/v1/device/heartbeat", json={}).status_code == 401


def test_device_available_needs_opt_in_and_recent_heartbeat():
    assert df.device_available(_profile("MA", "MAD"))
    assert not df.device_available(_profile("MA", "MAD", device_fetch_enabled=False))
    assert not df.device_available(_profile("MA", "MAD", device_seen_at=_now(seconds=-120)))
    assert not df.device_available(_profile("MA", "MAD", device_seen_at=None))


async def test_claim(client, fake):
    job = await _job(fake)
    assert client.post(f"/v1/device/jobs/{job['id']}/claim", headers=_auth(OTHER)).status_code == 404
    r = client.post(f"/v1/device/jobs/{job['id']}/claim", headers=_auth())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["job"]["status"] == "claimed" and body["status"] == "claimed" and body["url"] == job["url"]
    assert body["job"]["attempts"] == 1 and body["job"]["claimed_at"]
    assert client.post(f"/v1/device/jobs/{job['id']}/claim", headers=_auth()).status_code == 409
    old = await _job(fake, expires_at=_now(seconds=-5))
    assert client.post(f"/v1/device/jobs/{old['id']}/claim", headers=_auth()).status_code == 409
    assert fake.t("device_fetch_jobs")[1]["status"] == "expired"


async def test_result_validation(client, fake):
    job = await _job(fake)
    url = f"/v1/device/jobs/{job['id']}/result"
    good = {"ok": True, "final_url": "https://www.amazon.de/s?k=wireless+earbuds", "items": [_amz(1)],
            "page_language": "de", "page_currency": "EUR", "duration_ms": 4200, "bytes": 1000}
    assert client.post(url, json=good, headers=_auth()).status_code == 409  # not claimed yet
    client.post(f"/v1/device/jobs/{job['id']}/claim", headers=_auth())
    assert client.post(url, json=good, headers=_auth(OTHER)).status_code == 404

    items = [_amz(i) for i in range(70)]
    items += [_amz(900, price=-5), _amz(901, price=1e12), _amz(902, price="abc"),
              _amz(903, url="https://evil.example.com/dp/B0EVIL0001"), {"title": "x", "url": "https://www.amazon.de/x"},
              _amz(904, image="http://insecure.example.com/a.jpg")]
    r = client.post(url, json={**good, "items": items[60:] + items[:60]}, headers=_auth())
    assert r.status_code == 200, r.text
    assert r.json()["accepted"] == 60
    row = fake.t("device_fetch_jobs")[0]
    assert row["status"] == "done" and row["item_count"] == 60 and row["page_language"] == "de"
    assert row["page_currency"] == "EUR" and row["duration_ms"] == 4200
    stored = (await df.take_result(job["id"]))["items"]
    urls = {i["url"] for i in stored}
    assert "https://evil.example.com/dp/B0EVIL0001" not in urls
    assert not any(u.endswith(("0900", "0901", "0902")) for u in urls)  # bad prices dropped
    insecure = next((i for i in stored if i["url"].endswith("0904")), None)
    assert insecure is None or insecure["images"] == []
    assert all(i["price"] > 0 for i in stored)
    # done: no second result
    assert client.post(url, json=good, headers=_auth()).status_code == 409


async def test_result_host_mismatch_and_expiry(client, fake):
    job = await _job(fake)
    client.post(f"/v1/device/jobs/{job['id']}/claim", headers=_auth())
    r = client.post(f"/v1/device/jobs/{job['id']}/result",
                    json={"ok": True, "final_url": "https://phishing.example.com/", "items": [_amz(1)]},
                    headers=_auth())
    assert r.status_code == 422
    assert fake.t("device_fetch_jobs")[0]["status"] == "failed"

    # another Amazon marketplace is the same store family: accepted
    job2 = await _job(fake)
    client.post(f"/v1/device/jobs/{job2['id']}/claim", headers=_auth())
    r = client.post(f"/v1/device/jobs/{job2['id']}/result",
                    json={"ok": True, "final_url": "https://www.amazon.fr/s?k=x",
                          "items": [{**_amz(1), "url": "https://www.amazon.fr/dp/B0TEST0001"}]}, headers=_auth())
    assert r.status_code == 200 and r.json()["accepted"] == 1

    job3 = await _job(fake)
    client.post(f"/v1/device/jobs/{job3['id']}/claim", headers=_auth())
    fake.t("device_fetch_jobs")[2]["expires_at"] = _now(seconds=-1)
    r = client.post(f"/v1/device/jobs/{job3['id']}/result", json={"ok": True, "items": []}, headers=_auth())
    assert r.status_code == 409 and fake.t("device_fetch_jobs")[2]["status"] == "expired"


async def test_result_blocked_and_html_fallback(client, fake):
    job = await _job(fake)
    client.post(f"/v1/device/jobs/{job['id']}/claim", headers=_auth())
    r = client.post(f"/v1/device/jobs/{job['id']}/result", json={"ok": False, "blocked": True,
                                                                "final_url": "https://www.amazon.de/errors/x"},
                    headers=_auth())
    assert r.status_code == 200 and r.json()["accepted"] == 0
    row = fake.t("device_fetch_jobs")[0]
    assert row["status"] == "failed" and row["error"] == "blocked"

    job2 = await _job(fake)
    client.post(f"/v1/device/jobs/{job2['id']}/claim", headers=_auth())
    html = """<html><head><script type="application/ld+json">{"@type":"ItemList","itemListElement":[
      {"@type":"ListItem","item":{"@type":"Product","name":"Earbuds LD","url":"/dp/B0LDLD0001",
       "image":"https://m.media-amazon.com/images/I/ld.jpg",
       "offers":{"@type":"Offer","price":"29.90","priceCurrency":"EUR"}}}]}</script></head></html>"""
    r = client.post(f"/v1/device/jobs/{job2['id']}/result",
                    json={"ok": True, "final_url": "https://www.amazon.de/s?k=x", "items": [], "html": html},
                    headers=_auth())
    assert r.json()["accepted"] == 1
    item = (await df.take_result(job2["id"]))["items"][0]
    assert item["url"] == "https://www.amazon.de/dp/B0LDLD0001" and item["price"] == 29.9 and item["currency"] == "EUR"


async def test_result_is_taken_once_and_bounded(client, fake, monkeypatch):
    from app.api import device as api

    job = await _job(fake)
    url = f"/v1/device/jobs/{job['id']}/result"
    client.post(f"/v1/device/jobs/{job['id']}/claim", headers=_auth())
    limit = api.MAX_BODY
    monkeypatch.setattr(api, "MAX_BODY", 200)
    assert client.post(url, json={"ok": True, "html": "x" * 300}, headers=_auth()).status_code == 413
    monkeypatch.setattr(api, "MAX_BODY", limit)
    assert client.post(url, json={"ok": True, "items": [1] * 501}, headers=_auth()).status_code == 422
    assert client.post(url, json={"ok": True}).status_code == 401
    fake.t("device_fetch_jobs")[0]["finished_at"] = "2026-01-01T00:00:00+00:00"  # another post is being parsed
    r = client.post(url, json={"ok": True, "items": []}, headers=_auth())
    assert r.status_code == 409 and fake.t("device_fetch_jobs")[0]["status"] == "claimed"
    big = api.DeviceResult(items=[{"title": "x" * 70_000}, {"title": "ok"}])
    assert [i["title"] for i in big.items] == ["ok"]


def test_test_endpoint_creates_jobs_per_store(client, fake):
    r = client.post("/v1/device/test", json={}, headers=_auth())
    assert r.status_code == 200, r.text
    jobs = fake.t("device_fetch_jobs")
    assert len(r.json()["job_ids"]) == len(jobs) > 0
    assert all(j["kind"] == "test" and j["search_id"] is None for j in jobs)
    by = {j["provider_id"]: j for j in jobs}
    # a German user: the US-only stores are not tested, amazon.de is loaded once
    assert "walmart" not in by and "bestbuy" not in by
    assert {"mediamarkt_de", "otto_de", "ebay", "aliexpress", "google_shopping"} <= set(by)
    amazon = [j for j in jobs if "amazon" in j["allowed_host"]]
    assert len(amazon) == 1 and amazon[0]["url"].startswith("https://www.amazon.de/s?k=wireless")
    assert by["aliexpress"]["currency"] == "USD" and by["aliexpress"]["language"] == "de"
    r = client.post("/v1/device/test", json={"provider_ids": ["ebay"], "query": "lego"}, headers=_auth())
    assert len(r.json()["job_ids"]) == 1 and "lego" in fake.t("device_fetch_jobs")[-1]["url"]


def test_extractor_endpoint(client):
    r = client.get("/v1/device/extractor.js")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/javascript")
    v = r.headers["x-extractor-version"]
    assert len(v) == 12 and r.headers["etag"] == f'"{v}"' and "max-age" in r.headers["cache-control"]
    assert "window" in r.text and "__SA_EXTRACT" in r.text and len(r.text) < 120_000
    assert client.get("/v1/device/extractor.js", headers={"If-None-Match": f'"{v}"'}).status_code == 304


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_extractor_price_parsing_in_node():
    path = Path(__file__).resolve().parent.parent / "app" / "device" / "extractor.js"
    code = (f"const m=require({str(path)!r});"
            "const c=[['1.234,56 €',1234.56,'EUR'],['MAD 1,234.00',1234,'MAD'],['1 234,56 DH',1234.56,'MAD'],"
            "['$12',12,'USD'],['49,90 zł',49.9,'PLN'],['199,–',199,null]];"
            "for(const [s,v,cur] of c){const p=m.parsePrice(s);"
            "if(p.value!==v||p.currency!==cur){console.log('FAIL',s,JSON.stringify(p));process.exit(1)}}")
    out = subprocess.run(["node", "-e", code], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stdout + out.stderr


# ------------------------------------------------------------------------------------------------ job building
def test_language_and_country():
    assert df.user_language({"country": "MA", "locale": "en"}) == "fr"
    assert df.user_language({"country": "MA", "locale": "ar"}) == "ar"
    assert df.user_language({"country": "US", "locale": "en"}) == "en"
    assert df.user_language({"country": None, "currency": "EUR"}) == "en"
    assert df.user_country({"country": None, "currency": "MAD"}) == "MA"


def test_build_job_morocco():
    p = _profile("MA", "MAD")
    amz = df.build_job(BY_ID["amazon_de"], p, query="écouteurs sans fil")
    assert amz["url"] == "https://www.amazon.fr/s?k=%C3%A9couteurs+sans+fil&language=fr_FR"
    assert amz["allowed_host"] == "amazon.fr" and amz["extractor"] == "amazon_search"
    assert {"name": "i18n-prefs", "value": "EUR", "domain": ".amazon.fr", "path": "/"} in amz["cookies"]
    assert {"name": "lc-acbfr", "value": "fr_FR", "domain": ".amazon.fr", "path": "/"} in amz["cookies"]
    assert amz["currency"] == "EUR" and amz["language"] == "fr" and amz["country"] == "MA"
    ali = df.build_job(BY_ID["aliexpress"], p, query="wireless earbuds")
    assert ali["url"] == "https://www.aliexpress.com/w/wholesale-wireless-earbuds.html?SearchText=wireless+earbuds"
    # Morocco has no AliExpress site of its own: the global site with region=MA (not site=fra, which would make
    # AliExpress price the page like a French shopper's)
    assert ali["cookies"][0] == {"name": "aep_usuc_f", "value": "site=glo&c_tp=USD&region=MA&b_locale=fr_FR",
                                 "domain": ".aliexpress.com", "path": "/"}
    assert ali["cookies"][1]["name"] == "intl_locale" and ali["cookies"][1]["value"] == "fr_FR"
    assert {"name": "sp-cdn", "value": '"L5Z9:MA"', "domain": ".amazon.fr", "path": "/"} in amz["cookies"]
    assert amz["headers"]["Accept-Language"] == "fr-FR,fr;q=0.9,ar;q=0.8,en;q=0.7"
    ebay = df.build_job(BY_ID["ebay"], p, query="earbuds")
    # no eBay site of its own: the GLOBAL ebay.com (the French site is affinity: a regional `ebay_fr` store)
    assert ebay["url"] == "https://www.ebay.com/sch/i.html?_nkw=earbuds" and ebay["currency"] == "USD"
    ebay_fr = df.build_job({"id": "ebay_fr", "domain": "ebay.fr", "country": "FR"}, p, query="earbuds")
    assert ebay_fr["url"] == "https://www.ebay.fr/sch/i.html?_nkw=%C3%A9couteurs" and ebay_fr["currency"] == "EUR"
    amz_global = df.build_job(BY_ID["amazon_com"], p, query="earbuds")
    assert amz_global["url"] == "https://www.amazon.com/s?k=earbuds&language=en_US" and amz_global["currency"] == "USD"
    assert {"name": "sp-cdn", "value": '"L5Z9:MA"', "domain": ".amazon.com", "path": "/"} in amz_global["cookies"]
    g = df.build_job(BY_ID["google_shopping"], p, query="earbuds")
    # Google Shopping prices Morocco in EUR whatever we ask: the job says so instead of promising MAD
    assert g["url"] == "https://www.google.com/search?tbm=shop&q=%C3%A9couteurs&hl=fr&gl=ma&cr=countryMA"
    assert g["currency"] == "EUR"
    for pid in ("walmart", "bestbuy", "mediamarkt_de", "otto_de"):
        assert df.build_job(BY_ID[pid], p, query="earbuds") is None


def test_build_job_france_germany_us():
    fr = _profile("FR", "EUR")
    assert df.build_job(BY_ID["amazon_com"], fr, query="tv")["url"] == "https://www.amazon.fr/s?k=tv&language=fr_FR"
    assert "site=fra&c_tp=USD&region=FR&b_locale=fr_FR" in df.build_job(BY_ID["aliexpress"], fr, query="tv")[
        "cookies"][0]["value"]
    de = _profile("DE", "EUR")
    a = df.build_job(BY_ID["amazon_de"], de, query="tv")
    assert a["url"] == "https://www.amazon.de/s?k=tv&language=de_DE" and a["allowed_host"] == "amazon.de"
    mm = df.build_job(BY_ID["mediamarkt_de"], de, query="tv")
    assert mm["url"] == "https://www.mediamarkt.de/de/search.html?query=tv" and mm["extractor"] == "mediamarkt_search"
    assert df.build_job(BY_ID["otto_de"], de, query="smart tv")["url"] == "https://www.otto.de/suche/smart%20tv/"
    assert df.build_job(BY_ID["ebay"], de, query="tv")["allowed_host"] == "ebay.de"
    us = _profile("US", "USD")
    assert df.build_job(BY_ID["amazon_de"], us, query="tv")["url"] == "https://www.amazon.com/s?k=tv&language=en_US"
    w = df.build_job(BY_ID["walmart"], us, query="tv")
    assert w["url"] == "https://www.walmart.com/search?q=tv" and w["currency"] == "USD"
    b = df.build_job(BY_ID["bestbuy"], us, query="tv")
    assert "intl=nosplash" in b["url"] and b["cookies"][0]["name"] == "intl_splash"
    assert df.build_job(BY_ID["ebay"], us, query="tv")["allowed_host"] == "ebay.com"
    assert df.build_job(BY_ID["mediamarkt_de"], us, query="tv") is None


def test_build_product_jobs():
    p = _profile("MA", "MAD")
    j = df.build_job(BY_ID["amazon_de"], p, "product", url="https://www.amazon.de/Some-Thing/dp/B0ABCDEFGH?tag=x")
    assert j["url"] == "https://www.amazon.fr/dp/B0ABCDEFGH?language=fr_FR" and j["extractor"] == "amazon_product"
    j = df.build_job(BY_ID["aliexpress"], p, "product", url="https://fr.aliexpress.com/item/1005001234567.html?x=1")
    assert j["url"] == "https://www.aliexpress.com/item/1005001234567.html" and j["kind"] == "product"
    j = df.build_job(BY_ID["ebay"], p, "product", url="https://www.ebay.fr/itm/123456789012")
    assert j["allowed_host"] == "ebay.fr" and j["extractor"] == "ebay_product"
    assert df.build_job(BY_ID["ebay"], p, "product", url="https://evil.example.com/itm/1") is None


def test_host_matching():
    assert df.host_matches("www.amazon.fr", "amazon.de")
    assert df.host_matches("fr.aliexpress.com", "aliexpress.com")
    assert df.host_matches("www.aliexpress.us", "aliexpress.com")
    assert df.host_matches("www.ebay.co.uk", "ebay.fr")
    assert not df.host_matches("amazon.fr.evil.com", "amazon.fr")
    assert not df.host_matches("www.walmart.com", "bestbuy.com")


def test_plan_search_allows_blocked_stores_and_dedupes_amazon():
    provs, jobs = df.plan_search(PROVIDERS, _profile("MA", "MAD"), "MAD", 5, "earbuds")
    ids = [p["id"] for p in provs]
    assert "aliexpress" in ids and "aliexpress" in jobs  # server-blocked, reachable through the phone
    # Morocco: the GLOBAL amazon.com store and the FRENCH-affinity amazon.fr store, one job each (never twice a page)
    assert sorted(j["allowed_host"] for j in jobs.values() if "amazon" in j["allowed_host"]) in (
        ["amazon.com"], ["amazon.com", "amazon.fr"], ["amazon.fr"])
    assert "walmart" not in ids and "mediamarkt_de" not in ids


# ------------------------------------------------------------------------------------------------ orchestration
async def _search(f: FakeDB, query="wireless earbuds") -> dict:
    return (await f.insert("searches", {"user_id": USER, "query": query, "status": "queued",
                                        "intent": {"kind": "research", "query": query, "currency": "EUR"}}))[0]


async def _phone(f: FakeDB, *, stop: asyncio.Event) -> None:
    """Plays the app: claims every queued job and posts store-like items through the real endpoint code."""
    from app.api import device as api
    from app.deps import CurrentUser

    user = CurrentUser(id=USER)
    while not stop.is_set():
        for j in [j for j in f.t("device_fetch_jobs") if j["status"] == "queued"]:
            await api.claim(j["id"], user=user)
            host = j["allowed_host"]
            items = [{"title": f"Wireless Earbuds Pro {n} {host}", "url": f"https://www.{host}/dp/B0PHON{n:04d}",
                      "price": 30 + n, "currency": "EUR", "image": f"https://img.example.com/{host}/{n}.jpg"}
                     for n in range(3)]
            await api.result(j["id"], api.DeviceResult(ok=True, final_url=j["url"], items=items, page_language="de",
                                                       page_currency="EUR"), user=user)
        await asyncio.sleep(0.01)


async def test_search_uses_device_jobs(fake):
    from app.core.orchestrator import run_search

    search = await _search(fake)
    stop = asyncio.Event()
    phone = asyncio.create_task(_phone(fake, stop=stop))
    try:
        await run_search(search["id"])
    finally:
        stop.set()
        await phone
    jobs = fake.t("device_fetch_jobs")
    assert jobs and all(j["status"] == "done" and j["search_id"] == search["id"] for j in jobs)
    providers_with_jobs = {j["provider_id"] for j in jobs}
    assert "mediamarkt_de" in providers_with_jobs  # server-blocked, loaded by the phone
    tasks = {t["provider_id"]: t for t in fake.t("agent_tasks") if t["task_type"] == "discover"}
    for pid in providers_with_jobs:
        t = tasks[pid]
        assert t["status"] == "completed" and t["executor"] == "api_anything" and t["used_proxy"] is False
        assert t["result"]["device"] is True and len(t["result"]["items"]) == 3
    offers = fake.t("offers")
    assert any(o["url"].startswith("https://www.mediamarkt.de/") for o in offers)
    assert fake.t("searches")[0]["status"] == "completed"
    assert fake.t("search_results")


async def test_search_falls_back_when_phone_is_silent(fake):
    from app.core.orchestrator import run_search

    search = await _search(fake)
    await run_search(search["id"])
    jobs = fake.t("device_fetch_jobs")
    assert jobs and all(j["status"] == "expired" for j in jobs)
    tasks = {t["provider_id"]: t for t in fake.t("agent_tasks") if t["task_type"] == "discover"}
    assert tasks["mediamarkt_de"]["status"] == "failed" and "device" in tasks["mediamarkt_de"]["error"]
    # stores the server can reach fell back to the server executors (mock Hermes)
    assert tasks["amazon_de"]["status"] == "completed" and tasks["amazon_de"]["executor"] == "hermes"
    assert fake.t("searches")[0]["status"] == "completed" and fake.t("offers")


async def test_search_without_device_creates_no_jobs(fake):
    from app.core.orchestrator import run_search

    fake.t("profiles")[0]["device_fetch_enabled"] = False
    search = await _search(fake)
    await run_search(search["id"])
    assert not fake.t("device_fetch_jobs")
    assert "mediamarkt_de" not in fake.t("searches")[0]["providers"]  # blocked on the server, no phone


async def test_product_detail_jobs(fake, monkeypatch):
    from app.core.orchestrator import run_search

    monkeypatch.setenv("DEVICE_FETCH_PRODUCT_TOP", "3")
    monkeypatch.setenv("ENRICH_PER_STORE", "0")  # no server enrich wave: only the phone's product pages
    get_settings.cache_clear()
    from app.api import device as api
    from app.deps import CurrentUser

    user = CurrentUser(id=USER)
    stop = asyncio.Event()

    async def phone() -> None:
        while not stop.is_set():
            for j in [j for j in fake.t("device_fetch_jobs") if j["status"] == "queued"]:
                await api.claim(j["id"], user=user)
                host = j["allowed_host"]
                if j["kind"] == "product":
                    items = [{"title": "Wireless Earbuds Pro detail", "url": j["url"], "price": 25, "currency": "EUR",
                              "images": [f"https://img.example.com/p/{k}.jpg" for k in range(4)],
                              "specs": {"Bluetooth": "5.3"}, "rating": 4.6, "review_count": 50}]
                else:
                    items = [{"title": f"Wireless Earbuds Pro {n} {host}", "url": f"https://www.{host}/dp/B0PHON{n:04d}",
                              "price": 30 + n, "currency": "EUR"} for n in range(2)]
                await api.result(j["id"], api.DeviceResult(ok=True, final_url=j["url"], items=items), user=user)
            await asyncio.sleep(0.01)

    search = await _search(fake)
    task = asyncio.create_task(phone())
    try:
        await run_search(search["id"])
    finally:
        stop.set()
        await task
    product_jobs = [j for j in fake.t("device_fetch_jobs") if j["kind"] == "product"]
    assert product_jobs and all(j["status"] == "done" for j in product_jobs)
    enriched = [p for p in fake.t("products") if p.get("specs", {}).get("Bluetooth") == "5.3"]
    assert enriched and all(len(p["images"]) >= 3 for p in enriched)


# ------------------------------------------------------------------------------ currency honesty (never guessed)
def test_accept_language_per_country():
    assert df.accept_language("fr", "MA") == "fr-FR,fr;q=0.9,ar;q=0.8,en;q=0.7"
    assert df.accept_language("de", "DE") == "de-DE,de;q=0.9,en;q=0.8"
    assert df.accept_language("en", "US") == "en-US,en;q=0.9"


def test_clean_item_never_invents_a_currency():
    kw = {"base": "https://www.amazon.fr/s?k=x", "allowed_host": "amazon.fr"}
    # the page said nothing: the single-currency host's own currency (amazon.fr = EUR), never the user's
    it = df.clean_item({"title": "Argan oil", "url": "https://www.amazon.fr/dp/B0ABCDEFGH", "price": 45.9},
                       page_currency=None, **kw)
    assert it["price"] == 45.9 and it["currency"] == "EUR" and it["currency_source"] == "host"
    # AliExpress (may ignore the currency cookie): the requested currency is NOT a fallback, the price is dropped
    it = df.clean_item({"title": "Argan oil", "url": "https://www.aliexpress.com/item/1005001234567.html",
                        "price": 4.5}, base="https://www.aliexpress.com/w/x.html", allowed_host="aliexpress.com",
                       page_currency=None, requested_currency="USD")
    assert it["price"] is None and it["currency"] is None
    # Steam (the job asks a certain regional currency): the requested currency is a safe fallback
    it = df.clean_item({"title": "Argan oil", "url": "https://store.steampowered.com/app/1", "price": 4.5},
                       base="https://store.steampowered.com/search/?term=x", allowed_host="store.steampowered.com",
                       page_currency=None, requested_currency="USD")
    assert it["currency"] == "USD" and it["currency_source"] == "requested"
    # nothing at all (generic store, no request): the listing stays, the price goes
    it = df.clean_item({"title": "Argan oil", "url": "https://shop.example.com/p/1", "price": 4.5},
                       base="https://shop.example.com/s", allowed_host="shop.example.com", page_currency=None)
    assert it["price"] is None and it["currency"] is None and it["currency_source"] == "unknown"
    # a page signal: kept, with where it came from
    it = df.clean_item({"title": "Argan oil", "url": "https://www.amazon.fr/dp/B0ABCDEFGH", "price": 45.9,
                        "currency": "MAD", "currency_source": "symbol"}, page_currency=None, **kw)
    assert it["price"] == 45.9 and it["currency"] == "MAD" and it["currency_source"] == "symbol"
    # no item currency but the page has one: the page's
    it = df.clean_item({"title": "Argan oil", "url": "https://www.amazon.fr/dp/B0ABCDEFGH", "price": 45.9},
                       page_currency="EUR", page_currency_source="meta", **kw)
    assert it["currency"] == "EUR" and it["currency_source"] == "meta"


async def test_result_reports_the_page_currency_honestly(client, fake):
    """A store that ignores the requested currency (Google: MAD -> EUR) is reported, never overridden."""
    job = await _job(fake)
    client.post(f"/v1/device/jobs/{job['id']}/claim", headers=_auth())
    r = client.post(f"/v1/device/jobs/{job['id']}/result", json={
        "ok": True, "final_url": "https://www.amazon.de/s?k=x", "page_currency": "EUR",
        "page_currency_source": "meta",
        "items": [{**_amz(1), "currency": "EUR", "currency_source": "symbol"},
                  {**_amz(2), "currency": None, "currency_source": "unknown"}],
    }, headers=_auth())
    assert r.status_code == 200 and r.json()["page_currency"] == "EUR"
    assert r.json()["requested_currency"] == "EUR"
    row = fake.t("device_fetch_jobs")[0]
    assert row["page_currency"] == "EUR" and row["page_currency_source"] == "meta"
    stored = (await df.take_result(job["id"]))["items"]
    assert all(i["currency"] == "EUR" for i in stored)
    assert [i["currency_source"] for i in stored] == ["symbol", "meta"]


async def test_page_currency_from_items_when_the_page_is_silent(client, fake):
    job = await _job(fake)
    client.post(f"/v1/device/jobs/{job['id']}/claim", headers=_auth())
    r = client.post(f"/v1/device/jobs/{job['id']}/result", json={
        "ok": True, "final_url": "https://www.amazon.de/dp/B0TEST0001", "page_currency": None,
        "items": [{**_amz(1), "currency": "MAD", "currency_source": "symbol"}]}, headers=_auth())
    assert r.status_code == 200
    row = fake.t("device_fetch_jobs")[0]
    assert row["page_currency"] == "MAD" and row["page_currency_source"] == "symbol"


# ------------------------------------------------------------------------------ interrupted jobs are re-queued
async def test_interrupted_job_is_requeued_then_fails(client, fake):
    job = await _job(fake)
    body = {"ok": False, "error": "interrupted: app went background", "final_url": job["url"]}
    for attempt in (1, 2):
        assert client.post(f"/v1/device/jobs/{job['id']}/claim", headers=_auth()).status_code == 200
        r = client.post(f"/v1/device/jobs/{job['id']}/result", json=body, headers=_auth())
        assert r.status_code == 200, r.text
        row = fake.t("device_fetch_jobs")[0]
        assert row["attempts"] == attempt
        if attempt == 1:  # back in the queue for the same phone, with a fresh expiry
            assert r.json()["requeued"] is True and row["status"] == "queued" and row["finished_at"] is None
        else:  # attempts used up: the search falls back to the server
            assert r.json()["requeued"] is False and row["status"] == "failed"


async def test_blocked_job_is_not_requeued(client, fake):
    job = await _job(fake)
    client.post(f"/v1/device/jobs/{job['id']}/claim", headers=_auth())
    r = client.post(f"/v1/device/jobs/{job['id']}/result", json={"ok": False, "blocked": True}, headers=_auth())
    assert r.json()["requeued"] is False and fake.t("device_fetch_jobs")[0]["status"] == "failed"


async def test_requeue_only_touches_claimed_jobs(fake):
    queued = await _job(fake)
    claimed = await _job(fake, status="claimed", attempts=1)
    done = await _job(fake, status="done")
    again = await df.requeue([queued["id"], claimed["id"], done["id"]], 60, 2)
    assert again == [claimed["id"]]
    rows = {r["id"]: r for r in fake.t("device_fetch_jobs")}
    assert rows[claimed["id"]]["status"] == "queued" and rows[queued["id"]]["status"] == "expired"
    assert rows[done["id"]]["status"] == "done"


# ------------------------------------------------------------------------------ catalog writes
async def test_specs_are_merged_not_replaced(fake):
    from app.core import matching

    rows = await fake.insert("products", {"fingerprint": "t:x", "title": "T", "images": [],
                                          "specs": {"Bluetooth": "5.3", "Volume": "100 ml"}})
    pid = rows[0]["id"]
    await matching.apply_enrichment("specs", {"specs": {"Brand": "Argan", "Volume": "50 ml"}},
                                    product_id=pid, offer_id=None)
    specs = fake.t("products")[0]["specs"]
    assert specs == {"Bluetooth": "5.3", "Volume": "100 ml", "Brand": "Argan"}  # phone data survives


def test_images_are_stored_full_size():
    from app.core.schemas import clean_images

    out = clean_images([
        "https://ae01.alicdn.com/kf/abc.jpg_220x220q75.jpg_.webp",
        "https://ae01.alicdn.com/kf/def.jpg_50x50.jpg",
        "https://m.media-amazon.com/images/I/ghi._AC_UY218_.jpg",
    ])
    assert out == ["https://ae01.alicdn.com/kf/abc.jpg", "https://ae01.alicdn.com/kf/def.jpg",
                   "https://m.media-amazon.com/images/I/ghi.jpg"]


def test_test_endpoint_reports_what_each_store_was_asked_for(client, fake):
    fake.t("profiles")[0].update({"country": "MA", "currency": "MAD", "locale": "fr"})
    r = client.post("/v1/device/test", json={}, headers=_auth())
    assert r.status_code == 200, r.text
    by = {j["provider_id"]: j for j in r.json()["jobs"]}
    # the job asks each store for ITS canonical currency (never MAD); fx converts for the user
    assert by["amazon_de"]["requested_currency"] == "EUR" and by["amazon_de"]["user_currency"] == "MAD"
    assert by["aliexpress"]["requested_currency"] == "USD"
    assert by["amazon_de"]["user_language"] == "fr" and by["amazon_de"]["requested_language"] == "fr"
    assert by["ebay"]["requested_currency"] == "USD"
    assert by["google_shopping"]["requested_currency"] == "EUR"
    assert all(j["currency_honoured"] is None and j["user_currency"] == "MAD" for j in by.values())


# ------------------------------------------------------------------------------------------------ widening
async def test_widening_wave_asks_the_phone_for_page_two_and_more(fake, monkeypatch):
    """First wave: every store gives 12 raw items, 1 relevant. The second wave loads page 2 through the phone
    (and the unused store) until 10 relevant products exist; every job ends in a final state."""
    from app.api import device as api
    from app.core.orchestrator import run_search
    from app.deps import CurrentUser

    monkeypatch.setenv("WIDEN_BUDGET_S", "8")
    monkeypatch.setenv("DEVICE_FETCH_WAIT_S", "4")
    get_settings.cache_clear()
    user, counter = CurrentUser(id=USER), [0]

    def item(host: str, title: str) -> dict:
        counter[0] += 1
        return {"title": title, "url": f"https://www.{host}/dp/B0W{counter[0]:06d}", "price": 150 + counter[0],
                "currency": "EUR", "image": f"https://img.example.com/{counter[0]}.jpg"}

    async def phone(stop: asyncio.Event) -> None:
        while not stop.is_set():
            for j in [j for j in fake.t("device_fetch_jobs") if j["status"] == "queued"]:
                await api.claim(j["id"], user=user)
                host, page2 = j["allowed_host"], "page=2" in j["url"] or "_pgn=2" in j["url"] or "start=10" in j["url"]
                n = counter[0]
                items = ([item(host, f"MSI GeForce GTX 1060 Ti X{n}{k} 6GB Graphics Card") for k in range(4)] if page2
                         else [item(host, f"EVGA GeForce GTX 1060 Ti Y{n} 6GB")]
                         + [item(host, f"GTX 1060 Sticker Decal QTY {k}") for k in range(11)])
                await api.result(j["id"], api.DeviceResult(ok=True, final_url=j["url"], items=items,
                                                           page_language="en", page_currency="EUR"), user=user)
            await asyncio.sleep(0.01)

    search = await _search(fake, "gtx 1060 ti")
    stop = asyncio.Event()
    task = asyncio.create_task(phone(stop))
    try:
        await run_search(search["id"])
    finally:
        stop.set()
        await task
    jobs = fake.t("device_fetch_jobs")
    assert any("page=2" in j["url"] or "_pgn=2" in j["url"] for j in jobs)  # the next result pages were asked
    assert all(j["status"] in ("done", "expired") for j in jobs)  # nothing left queued or claimed
    rows = fake.t("search_results")
    assert len(rows) == 10 and len({r["product_id"] for r in rows}) == 10
    done = [v for t, v in fake.updates if t == "searches" and v.get("status") == "completed"]
    assert len(done) == 1 and fake.t("searches")[0]["progress"] == 100
