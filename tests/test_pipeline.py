"""End-to-end: chat turn -> intent -> parallel discover (mock Hermes) -> dedupe -> enrich -> rank -> streamed answer."""

import pytest

from app.config import get_settings
from app.db import postgrest, repo
from tests.fake_db import FakeDB

USER = "00000000-0000-0000-0000-0000000000aa"


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setenv("HERMES_MODE", "mock")
    monkeypatch.setenv("API_ANYTHING_URL", "")
    monkeypatch.setenv("LLM_BASE_URL", "")
    get_settings.cache_clear()
    monkeypatch.setattr(repo, "_providers_cache", None)

    f = FakeDB()
    for name in ("select", "select_one", "insert", "update", "delete", "rpc"):
        monkeypatch.setattr(postgrest.db, name, getattr(f, name))
    f.t("providers").extend([
        {"id": "amazon_de", "name": "Amazon.de", "domain": "amazon.de", "country": "DE", "priority": 10,
         "is_enabled": True, "needs_proxy": True, "api_anything_site": "amazon"},
        {"id": "mediamarkt_de", "name": "MediaMarkt", "domain": "mediamarkt.de", "country": "DE", "priority": 20,
         "is_enabled": True, "needs_proxy": True, "api_anything_site": None},
        {"id": "otto_de", "name": "OTTO", "domain": "otto.de", "country": "DE", "priority": 40,
         "is_enabled": True, "needs_proxy": True, "api_anything_site": None},
        {"id": "bestbuy", "name": "Best Buy", "domain": "bestbuy.com", "country": "US", "priority": 20,
         "is_enabled": True, "needs_proxy": True, "api_anything_site": None},
    ])
    f.t("profiles").append({"id": USER, "country": "DE", "currency": "EUR", "timezone": "Europe/Berlin",
                            "plan": "free"})
    yield f
    get_settings.cache_clear()


async def _turn(f: FakeDB, text: str) -> tuple[dict, dict]:
    from app.workers.jobs import process_chat_turn

    conv = (await f.insert("conversations", {"user_id": USER, "title": text}))[0]
    await f.insert("messages", {"conversation_id": conv["id"], "user_id": USER, "role": "user", "content": text})
    msg = (await f.insert("messages", {"conversation_id": conv["id"], "user_id": USER, "role": "assistant",
                                       "status": "pending"}))[0]
    await process_chat_turn({}, conversation_id=conv["id"], user_id=USER, message=text,
                            assistant_message_id=msg["id"])
    return conv, await f.select_one("messages", filters={"id": f"eq.{msg['id']}"})


async def test_full_search_pipeline(fake):
    _, msg = await _turn(fake, "best wireless headphones under 300€")

    search = fake.t("searches")[0]
    assert search["status"] == "completed", search.get("error")
    assert search["progress"] == 100
    assert search["intent"]["budget_max"] == 300
    assert set(search["providers"]) == {"amazon_de", "mediamarkt_de", "otto_de"}  # US store filtered out

    tasks = fake.t("agent_tasks")
    # per-field parallel enrichment, started per store for its first products
    assert {t["task_type"] for t in tasks} == {"discover", "price", "images", "specs", "reviews"}
    assert all(t["status"] == "completed" for t in tasks)
    assert all(t["executor"] == "hermes" for t in tasks if t["task_type"] in ("discover", "images", "specs"))
    # price + rating came fresh with the search result -> cache, no agent turn
    assert all(t["executor"] == "cache" for t in tasks if t["task_type"] in ("price", "reviews"))
    per_store = {}
    for t in tasks:
        if t["task_type"] == "images":
            per_store[t["provider_id"]] = per_store.get(t["provider_id"], 0) + 1
    assert per_store and max(per_store.values()) <= 2

    results = sorted(fake.t("search_results"), key=lambda r: r["rank"])
    assert results and results[0]["badge"] == "best_overall"
    assert all(r["user_id"] == USER and r["reason"] for r in results)

    # dedupe: at least one product is sold by several stores
    per_product: dict[str, set] = {}
    for o in fake.t("offers"):
        per_product.setdefault(o["product_id"], set()).add(o["provider_id"])
    assert max(len(v) for v in per_product.values()) >= 2

    # enrichment landed in the catalog
    top = next(p for p in fake.t("products") if p["id"] == results[0]["product_id"])
    assert top["specs"] and len(top["images"]) >= 2

    assert msg["status"] == "complete" and msg["search_id"] == search["id"]
    assert "top picks" in msg["content"]
    assert msg["metadata"]["type"] == "search_answer"

    # streaming wrote the message several times (realtime updates)
    assert sum(1 for table, v in fake.updates if table == "messages" and "content" in v) >= 3
    assert fake.t("user_daily_usage")[0]["searches"] == 1


async def test_second_identical_search_uses_cache(fake):
    await _turn(fake, "best wireless headphones under 300€")
    await _turn(fake, "best wireless headphones under 300 €")
    first, second = fake.t("searches")
    assert second["status"] == "completed" and second["from_cache"] is True
    assert not [t for t in fake.t("agent_tasks") if t["search_id"] == second["id"] and t["task_type"] == "discover"]
    # fresh data -> enrich tasks were answered by the cache executor
    enrich = [t for t in fake.t("agent_tasks") if t["search_id"] == second["id"]]
    cached = [t for t in enrich if t["executor"] == "cache"]
    # details already fetched by the first search come from cache; only missing ones call the agent
    assert enrich and len(cached) >= 0.5 * len(enrich)


async def test_chat_and_schedule_intents(fake):
    _, chat_msg = await _turn(fake, "hello")
    assert chat_msg["status"] == "complete" and "Oria" in chat_msg["content"]
    assert not fake.t("searches")

    _, sched_msg = await _turn(fake, "every monday at 9 check the price of the iPhone 16 under 800 euros")
    assert sched_msg["metadata"]["type"] == "schedule_confirm"
    assert sched_msg["metadata"]["schedule"]["days_of_week"] == [1]
    assert sched_msg["metadata"]["schedule"]["timezone"] == "Europe/Berlin"
