"""Hermes streaming client + setup process (install / learn / test / blocked) against fakes."""

import asyncio
import json

import httpx
import pytest

from app.agent import hermes_client as hc
from app.agent import setup
from app.config import get_settings
from app.core import http as http_mod
from app.core.executors import hermes
from app.core.executors.base import TaskSpec
from app.db import postgrest
from tests.fake_db import FakeDB

INSTALL = {"ok": True, "repo_path": "/root/ai-shop-assistant/api-anything",
           "cli_command": "node /root/ai-shop-assistant/api-anything/dist/cli.js"}


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("HERMES_MODE", "http")
    monkeypatch.setenv("HERMES_URL", "https://hermes.test")
    monkeypatch.setenv("HERMES_API_KEY", "k")
    get_settings.cache_clear()
    f = FakeDB()
    for name in ("select", "select_one", "insert", "update", "delete", "rpc"):
        monkeypatch.setattr(postgrest.db, name, getattr(f, name))
    f.t("providers").extend([
        {"id": "amazon_de", "name": "Amazon.de", "domain": "amazon.de", "country": "DE", "priority": 10,
         "is_enabled": True, "api_anything_site": "amazon", "setup_status": "pending"},
        {"id": "otto_de", "name": "OTTO", "domain": "otto.de", "country": "DE", "priority": 40,
         "is_enabled": True, "api_anything_site": None, "setup_status": "pending"},
    ])
    hermes._cache.clear()
    yield f
    http_mod._clients.pop("hermes", None)
    get_settings.cache_clear()


def _sse(text: str, tokens: int = 42) -> bytes:
    lines = [": keepalive", ""]
    for i in range(0, len(text), 20):
        lines += [f"data: {json.dumps({'choices': [{'delta': {'content': text[i:i + 20]}}]})}", ""]
    lines += [f"data: {json.dumps({'choices': [], 'usage': {'total_tokens': tokens}})}", "", "data: [DONE]", ""]
    return "\n".join(lines).encode()


def _mock_hermes(handler):
    http_mod._clients["hermes"] = httpx.AsyncClient(base_url="https://hermes.test",
                                                    transport=httpx.MockTransport(handler))


def _wrap(obj) -> str:
    return f"Working on it… ran some tools {{noise}}\n{hc.JSON_START}\n{json.dumps(obj)}\n{hc.JSON_END}"


# ------------------------------------------------------------------ client
def test_parse_json_prefers_markers():
    assert hc.parse_json('progress {"a": 1}\n<<<JSON\n{"ok": true}\nJSON>>>') == {"ok": True}
    assert hc.parse_json('```json\n{"x": 2}\n```') == {"x": 2}


async def test_chat_streams_and_collects_usage(env):
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["auth"] = req.headers["authorization"]
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, content=_sse(_wrap({"ok": True})), headers={"content-type": "text/event-stream"})

    _mock_hermes(handler)
    text, tokens = await hc.chat([{"role": "user", "content": "hi"}], timeout=10)
    assert hc.parse_json(text) == {"ok": True} and tokens == 42
    assert seen["auth"] == "Bearer k" and seen["body"]["stream"] is True


async def test_chat_maps_auth_error(env):
    _mock_hermes(lambda req: httpx.Response(401, json={"error": {}}))
    with pytest.raises(hc.HermesAuthError):
        await hc.chat([{"role": "user", "content": "hi"}], timeout=10)


# ------------------------------------------------------------------ setup
def test_op_name_keeps_custom_args():
    assert setup._op_name({"operation": "search", "arg": "query"}, "discover") == "search"
    assert setup._op_name({"operation": "search", "arg": "keywords"}, "discover") == "search:keywords"
    assert setup._op_name({"operation": "product", "arg": "url"}, "price") == "product"


def test_judge_verdicts():
    good_items = [{"title": "Sony WH-1000XM5", "url": "https://amazon.de/dp/1", "price": "€279,00"}]
    assert setup.judge({"discover": {"ok": True, "items": good_items},
                        "product": {"ok": True, "data": {"price": 279}}})[0] == "active"
    assert setup.judge({"discover": {"ok": True, "items": good_items},
                        "product": {"ok": False, "class": "drift"}})[0] == "partial"
    assert setup.judge({"discover": {"ok": False, "class": "blocked"}, "product": None})[0] == "blocked"
    assert setup.judge({"discover": {"ok": True, "items": []}, "product": None})[0] == "failed"


async def test_setup_provider_active_then_blocked(env):
    f = env
    await f.insert("agent_setup_runs", {"step": "install", "status": "completed", "output": INSTALL,
                                        "finished_at": "2026-12-17T00:00:00+00:00"})
    learn_ok = {"status": "active", "site": "amazon", "operations": [
        {"task_type": "discover", "operation": "search", "arg": "query", "max_tier": 1, "status": "active"},
        {"task_type": "price", "operation": "product", "arg": "url", "max_tier": 2, "status": "active"}],
        "sample": {}, "error": None}
    test_ok = {"discover": {"ok": True, "tier": 1, "items": [
        {"title": "Sony WH-1000XM5", "url": "https://amazon.de/dp/1", "price": 279, "currency": "EUR"}]},
        "product": {"ok": True, "tier": 1, "data": {"price": 279, "currency": "EUR", "in_stock": True}}}
    learn_blocked = {"status": "blocked", "site": "otto", "operations": [], "sample": {},
                     "error": "Access denied page for this IP"}
    prompts_seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        prompt = json.loads(req.content)["messages"][-1]["content"]
        prompts_seen.append(prompt)
        if "OTTO" in prompt:
            reply = learn_blocked
        elif prompt.startswith("Verify"):
            reply = test_ok
        else:
            reply = learn_ok
        return httpx.Response(200, content=_sse(_wrap(reply)), headers={"content-type": "text/event-stream"})

    _mock_hermes(handler)
    results = await setup.run_providers(concurrency=2, emit=lambda m: None)
    assert results == {"amazon_de": "active", "otto_de": "blocked"}

    amazon = next(p for p in f.t("providers") if p["id"] == "amazon_de")
    otto = next(p for p in f.t("providers") if p["id"] == "otto_de")
    assert amazon["setup_status"] == "active" and amazon["setup_sample"]["search"][0]["price"] == 279
    assert otto["setup_status"] == "blocked" and "Access denied" in otto["setup_error"]

    ops = [o for o in f.t("provider_operations") if o["provider_id"] == "amazon_de"]
    assert {o["task_type"] for o in ops} == {"discover", "price", "images", "specs", "reviews"}
    assert all(o["status"] == "active" for o in ops)
    # the learn prompt points Hermes at the cloned repo and its CLI
    assert any(INSTALL["cli_command"] in p for p in prompts_seen)
    assert {r["step"] for r in f.t("agent_setup_runs")} >= {"install", "learn", "test"}


async def test_research_prompt_includes_fast_path(env):
    f = env
    await f.insert("agent_setup_runs", {"step": "install", "status": "completed", "output": INSTALL,
                                        "finished_at": "2026-12-17T00:00:00+00:00"})
    await f.insert("provider_operations", {"provider_id": "amazon_de", "task_type": "discover",
                                           "operation": "search", "max_tier": 1, "status": "active"})
    provider = f.t("providers")[0]
    spec = TaskSpec(task_type="discover", provider=provider, query="sony xm5")
    fp = await hermes.fast_path(spec)
    assert f'{INSTALL["cli_command"]} call amazon search query="sony xm5" --max-tier 1' in fp

    other = TaskSpec(task_type="discover", provider=f.t("providers")[1], query="x")
    assert "none learned" in await hermes.fast_path(other)


def test_judge_real_amazon_report():
    """Regression: real api-anything output from amazon.de during setup (ASIN ids, '84,592', 'In stock', garbled €)."""
    report = {
        "discover": {"ok": True, "tier": 1, "class": "ok", "items": [
            {"url": None, "asin": "B0C3HCD34R", "image": "https://m.media-amazon.com/images/I/6196rZ67rvL.jpg",
             "price": "�29.99", "title": "soundcore by Anker Q20i Wireless Bluetooth Over-Ear Headphones",
             "rating": "4.6", "currency": "EUR (from � symbol)", "review_count": "84,592"}]},
        "product": {"ok": True, "tier": 1, "class": "ok", "data": {
            "price": "�29.99", "original_price": "�42.99", "currency": "EUR (from � symbol)",
            "in_stock": "In stock", "rating": "4.6", "review_count": "84,592"}},
    }
    status, sample, error = setup.judge(report, "amazon.de")
    assert status == "active", error
    item = sample["search"][0]
    assert item["url"] == "https://www.amazon.de/dp/B0C3HCD34R"
    assert (item["price"], item["currency"], item["review_count"], item["rating"]) == (29.99, "EUR", 84592, 4.6)
    assert sample["product"]["in_stock"] is True and sample["product"]["original_price"] == 42.99


def test_arg_value_from_url():
    from app.core.executors.api_anything import arg_value

    assert arg_value("asin", "https://www.amazon.de/dp/B0C3HCD34R?th=1") == "B0C3HCD34R"
    assert arg_value(None, "https://x.de/p/1") == "https://x.de/p/1"
    assert arg_value("id", "https://shop.example/item?id=42") == "42"


@pytest.mark.parametrize(("raw", "expected"), [("In stock", True), ("Derzeit nicht verfügbar.", False),
                                               ("Currently unavailable", False), ("Auf Lager", True), (None, None)])
def test_parse_stock(raw, expected):
    from app.core.schemas import parse_stock

    assert parse_stock(raw) is expected


def test_judge_aliexpress_ids_and_amazon_com_geo():
    ali = {"discover": {"ok": True, "items": [{"url": None, "price": 20.59, "currency": "EUR", "title": "Acer OHR205",
                                                "productId": "1005011692604260"}]},
           "product": {"ok": True, "data": {"price": "20,59€", "images": []}}}
    status, sample, _ = setup.judge(ali, "aliexpress.com")
    assert status == "active"
    assert sample["search"][0]["url"] == "https://www.aliexpress.com/item/1005011692604260.html"

    from app.core.executors.api_anything import arg_value
    assert arg_value("id", sample["search"][0]["url"]) == "1005011692604260"

    us = {"discover": {"ok": True, "items": [{"asin": "B0BS1QCFHX", "title": "Sony WH-CH720N", "price": None}]},
          "product": {"ok": True, "data": {"price": None, "availability": "This item cannot be shipped to your "
                                                                           "selected delivery location."}}}
    status, _, error = setup.judge(us, "amazon.com")
    assert status == "blocked" and "proxy" in error


async def test_line_streamer_emits_products_as_lines_complete():
    got = []

    async def on_item(item):
        got.append(item.title)

    st = hermes.LineStreamer(on_item, "amazon.de")
    st.feed('Running search…\nPRODUCT {"title": "Sony WH-1000XM5", "asin": "B0BXYCS74H", "price": "€279,00"}\nPROD')
    await asyncio.sleep(0)
    assert got == ["Sony WH-1000XM5"]  # first product is live before the reply is finished
    st.feed('UCT {"title": "Bose QC45", "url": "https://www.amazon.de/dp/B098FKXT8L", "price": 199}\n')
    st.feed('PRODUCT {"title": "Sony WH-1000XM5", "asin": "B0BXYCS74H"}\nnot json\n<<<JSON\n{"items": []}\nJSON>>>')
    await st.drain()
    assert got == ["Sony WH-1000XM5", "Bose QC45"]  # duplicates and junk ignored
    assert st.items[0]["url"] == "https://www.amazon.de/dp/B0BXYCS74H" and st.items[0]["price"] == "€279,00"
