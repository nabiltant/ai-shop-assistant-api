"""Progressive widening: a second background wave keeps filling the SAME search until 10 relevant products exist."""

import asyncio

import pytest

from app.config import get_settings
from app.core import device_fetch, orchestrator
from tests.test_pipeline import USER, fake  # noqa: F401

BRANDS = ["EVGA", "MSI", "ZOTAC", "Gigabyte", "Asus", "Palit", "PNY", "Sapphire", "XFX", "Inno3D", "Gainward",
          "KFA2", "Galax", "Colorful", "Manli", "Leadtek", "Zephyr", "Aorus", "Sparkle", "Biostar"]


def real(i: int, tag: str) -> dict:
    brand = BRANDS[i % len(BRANDS)]
    return {"title": f"{brand} GeForce GTX 1060 Ti {tag}{i} 6GB Graphics Card",
            "url": f"https://shop.example/p/{tag}-{i}", "price": 150.0 + i, "currency": "EUR",
            "image": f"https://shop.example/i/{tag}-{i}.jpg"}


def junk(i: int) -> dict:
    return {"title": f"Nvidia GTX 1060 Sticker Decal QTY {i}", "url": f"https://shop.example/j/{i}", "price": 3.0,
            "currency": "EUR"}


@pytest.fixture
def wide(fake, monkeypatch):  # noqa: F811
    monkeypatch.setenv("MAX_PROVIDERS_PER_SEARCH", "1")
    monkeypatch.setattr(orchestrator.world_core, "BONUS_MIN", 0)  # one store in the first wave
    monkeypatch.setenv("WIDEN_BUDGET_S", "10")
    monkeypatch.setenv("DISCOVER_GRACE_S", "0.1")
    get_settings.cache_clear()
    return fake


async def _run(f, query: str):
    search = (await f.insert("searches", {"user_id": USER, "query": query, "intent": {"query": query}}))[0]
    msg = (await f.insert("messages", {"user_id": USER, "role": "assistant", "status": "pending"}))[0]
    await orchestrator.run_search(search["id"], msg["id"])
    return (await f.select_one("searches", filters={"id": f"eq.{search['id']}"}),
            await f.select_one("messages", filters={"id": f"eq.{msg['id']}"}))


async def test_second_wave_adds_pages_stores_and_variants_until_ten(wide, monkeypatch):
    calls: list[tuple] = []

    async def fake_execute(spec):
        if spec.task_type != "discover":
            return None
        pid, page, q = spec.provider["id"], spec.context.get("page", 1), spec.query
        calls.append((pid, page, q))
        if pid == "amazon_de" and page == 1 and q == "gtx 1060 ti gpu":  # first wave: 3 relevant of 30 raw
            return {"items": [real(i, "a") for i in range(3)] + [junk(i) for i in range(27)]}
        if page == 2:
            return {"items": [real(i, "b") for i in range(2)] + [junk(100 + i) for i in range(5)]}
        if q != "gtx 1060 ti gpu":  # the query variant
            return {"items": [real(i, "v") for i in range(3)]}
        return {"items": [real(i, "s" + pid[:2]) for i in range(2)]}  # more stores

    monkeypatch.setattr(orchestrator, "execute", fake_execute)
    search, msg = await _run(wide, "only gtx 1060 ti gpu")
    assert calls[0] == ("amazon_de", 1, "gtx 1060 ti gpu")  # no "only", no "Nvidia"
    assert any(c[1] == 2 for c in calls) and any(c[0] != "amazon_de" for c in calls)
    # the query variant: the same store, without the trailing category noun
    assert any(c[2] == "gtx 1060 ti" and c[0] == "amazon_de" for c in calls)
    assert not any("only" in c[2].split() or "nvidia" in c[2].lower() for c in calls)

    rows = wide.t("search_results")
    assert len(rows) == 10 == len({r["product_id"] for r in rows})  # never more than 10, no duplicates
    assert sorted(r["rank"] for r in rows) == list(range(1, 11))
    assert search["status"] == "completed" and search["progress"] == 100
    meta = msg["metadata"]
    assert meta["result_count"] == 10 and meta["widened"] is True and meta["close_count"] == 0
    assert "10 products" in msg["content"] and "closest" not in msg["content"]
    progress = [v["progress"] for t, v in wide.updates if t == "searches" and "progress" in v]
    assert progress == sorted(progress)  # the progress bar never goes backwards
    done = [v for t, v in wide.updates if t == "searches" and v.get("status") == "completed"]
    assert len(done) == 1  # completes exactly once


async def test_budget_end_keeps_what_was_found_and_counters_match(wide, monkeypatch):
    monkeypatch.setenv("WIDEN_BUDGET_S", "0.6")
    get_settings.cache_clear()

    async def fake_execute(spec):
        if spec.task_type != "discover":
            return None
        if spec.provider["id"] == "amazon_de" and not spec.context.get("page"):
            return {"items": [real(i, "a") for i in range(3)] + [junk(i) for i in range(10)]}
        await asyncio.sleep(5)  # the wider wave is too slow
        return {"items": [real(i, "late") for i in range(10)]}

    monkeypatch.setattr(orchestrator, "execute", fake_execute)
    t0 = asyncio.get_running_loop().time()
    search, msg = await _run(wide, "gtx 1060 ti")
    assert asyncio.get_running_loop().time() - t0 < 4
    rows = wide.t("search_results")
    assert len(rows) == 3 and msg["metadata"]["result_count"] == 3 and "3 products" in msg["content"]
    assert search["status"] == "completed" and search["progress"] == 100


async def test_nothing_in_first_wave_is_not_announced_before_the_wide_search(wide, monkeypatch):
    async def fake_execute(spec):
        if spec.task_type != "discover":
            return None
        if spec.context.get("page") or spec.provider["id"] != "amazon_de":
            return {"items": [real(i, "x" + spec.provider["id"][:3]) for i in range(5)]}
        return {"items": [junk(i) for i in range(8)]}

    monkeypatch.setattr(orchestrator, "execute", fake_execute)
    search, msg = await _run(wide, "gtx 1060 ti")
    assert len(wide.t("search_results")) >= 5 and "Nothing matched" not in msg["content"]
    assert msg["metadata"]["result_count"] == len(wide.t("search_results"))


async def test_no_widening_when_ten_exist_or_budget_is_zero(wide, monkeypatch):
    calls = []

    async def fake_execute(spec):
        if spec.task_type != "discover":
            return None
        calls.append((spec.provider["id"], spec.context.get("page", 1)))
        return {"items": [real(i, "a") for i in range(12)]}

    monkeypatch.setattr(orchestrator, "execute", fake_execute)
    search, msg = await _run(wide, "gtx 1060 ti")
    assert calls == [("amazon_de", 1)] and len(wide.t("search_results")) == 10 and msg["metadata"]["widened"] is False

    calls.clear()
    wide.t("search_results").clear()
    monkeypatch.setenv("WIDEN_BUDGET_S", "0")
    get_settings.cache_clear()

    async def few(spec):
        if spec.task_type != "discover":
            return None
        calls.append((spec.provider["id"], spec.context.get("page", 1)))
        return {"items": [real(0, "z")]}

    monkeypatch.setattr(orchestrator, "execute", few)
    await _run(wide, "gtx 1060 ti zz")
    assert calls == [("amazon_de", 1)]


async def test_nothing_matched_everywhere_says_what_was_tried(wide, monkeypatch):
    async def fake_execute(spec):
        if spec.task_type != "discover":
            return None
        return {"items": [junk(i) for i in range(6)]}

    monkeypatch.setattr(orchestrator, "execute", fake_execute)
    search, msg = await _run(wide, "gtx 1060 ti")
    assert not wide.t("search_results")
    meta = msg["metadata"]
    assert meta["result_count"] == 0 and meta["tried"]["listings"] >= 6
    assert meta["quick_replies"] == ["Search broader: graphics card", "Try another product"]  # no similar models
    assert "I couldn't find **GTX 1060 Ti**" in msg["content"] and "listings" in msg["content"]
    assert "different product" in msg["content"] and "closest" not in msg["content"]
    assert search["status"] == "completed"


def test_page_urls():
    from app.core.device_fetch import build_job

    profile = {"country": "MA", "currency": "MAD", "locale": "fr"}
    amazon = build_job({"id": "amazon_de", "domain": "amazon.de"}, profile, "search", query="gtx 1060 ti", page=2)
    assert amazon["url"].endswith("&page=2") and "gtx+1060+ti" in amazon["url"]
    ebay = build_job({"id": "ebay", "domain": "ebay.com"}, profile, "search", query="gtx 1060 ti", page=2)
    assert "_pgn=2" in ebay["url"]
    ali = build_job({"id": "aliexpress", "domain": "aliexpress.com"}, profile, "search", query="gtx", page=2)
    assert "page=2" in ali["url"]
    goog = build_job({"id": "google_shopping", "domain": "google.com"}, profile, "search", query="gtx", page=3)
    assert "start=20" in goog["url"]
    assert build_job({"id": "otto_de", "domain": "otto.de"}, {"country": "DE"}, "search", query="x", page=2) is None
    assert device_fetch.paged_url("amazon", "https://a/s?k=x", 1) == "https://a/s?k=x"
