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


async def _accept(f: FakeDB, offer_msg: dict, monkeypatch, accept: bool = True) -> dict:
    """POST /v1/messages/{id}/research, then run the queued job like the worker would."""
    from app.api import messages as messages_mod
    from app.deps import CurrentUser
    from app.workers.jobs import JOBS

    queued = []

    async def fake_enqueue(job, **kw):
        queued.append((job, kw))

    monkeypatch.setattr(messages_mod, "enqueue", fake_enqueue)
    res = await messages_mod.research_decision(offer_msg["id"], messages_mod.Decision(accept=accept),
                                               user=CurrentUser(id=USER))
    for job, kw in queued:
        await JOBS[job]({}, **kw)
    return {"res": res, "queued": queued,
            "msg": await f.select_one("messages", filters={"id": f"eq.{res.assistant_message_id}"}),
            "offer": await f.select_one("messages", filters={"id": f"eq.{offer_msg['id']}"})}


async def _search(f: FakeDB, text: str, monkeypatch) -> dict:
    _, offer = await _turn(f, text)
    assert offer["metadata"]["type"] == "research_offer", offer
    return (await _accept(f, offer, monkeypatch))["msg"]


async def test_product_message_offers_research_instead_of_searching(fake):
    _, msg = await _turn(fake, "best wireless headphones under 300€")
    assert not fake.t("searches")  # nothing starts before the user accepts
    assert msg["status"] == "complete" and msg["search_id"] is None
    meta = msg["metadata"]
    assert meta["type"] == "research_offer" and meta["state"] == "pending"
    offer = meta["offer"]
    assert offer["query"] == "wireless headphones" and offer["title"] == "Wireless headphones"
    assert offer["budget_max"] == 300 and offer["currency"] == "EUR" and offer["category"] == "electronics"
    assert offer["must_have"] == [] and offer["brands"] == [] and offer["intent"]["kind"] == "research"
    assert "**wireless headphones** under €300" in msg["content"] and "deep research" in msg["content"]


async def test_research_offer_decline(fake, monkeypatch):
    _, offer = await _turn(fake, "iphone 15 pro")
    out = await _accept(fake, offer, monkeypatch, accept=False)
    assert out["res"].search_id is None and not out["queued"] and not fake.t("searches")
    assert out["offer"]["metadata"]["state"] == "declined"
    assert out["msg"]["status"] == "complete" and out["msg"]["metadata"]["type"] == "chat"
    assert out["msg"]["content"].startswith("No problem!")
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as e:  # answered offers can't be answered again
        await _accept(fake, offer, monkeypatch)
    assert e.value.status_code == 409


async def test_research_offer_limit_and_ownership(fake, monkeypatch):
    from fastapi import HTTPException

    _, offer = await _turn(fake, "iphone 15 pro")
    await fake.insert("user_daily_usage", {"user_id": USER, "day": __import__("datetime").date.today().isoformat(),
                                           "searches": 999})
    with pytest.raises(HTTPException) as e:
        await _accept(fake, offer, monkeypatch)
    assert e.value.status_code == 429
    _, chat = await _turn(fake, "hello")  # chatting is never limited
    assert chat["status"] == "complete"
    with pytest.raises(HTTPException) as e:  # a chat message is not a research offer
        await _accept(fake, chat, monkeypatch)
    assert e.value.status_code == 404


async def test_full_search_pipeline(fake, monkeypatch):
    _, offer_msg = await _turn(fake, "best wireless headphones under 300€")
    out = await _accept(fake, offer_msg, monkeypatch)
    msg = out["msg"]
    assert out["queued"][0][0] == "run_research_offer"
    assert out["offer"]["metadata"]["state"] == "accepted"
    assert out["offer"]["metadata"]["search_id"] == str(out["res"].search_id)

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
    shown = [p for p in fake.t("products") if p["id"] in {r["product_id"] for r in results}]
    top = next(p for p in shown if p["specs"])
    assert len(top["images"]) >= 2  # the first products of each store

    assert msg["status"] == "complete" and msg["search_id"] == search["id"]
    assert "top picks" in msg["content"] and "trusted stores" in msg["content"]
    assert msg["metadata"]["type"] == "search_answer"

    # white-label: no store name or domain in any assistant text or ranking reason
    texts = [m["content"] for m in fake.t("messages") if m["role"] == "assistant"]
    texts += [r["reason"] for r in results]
    texts += [v["content"] for t, v in fake.updates if t == "messages" and "content" in v]
    for p in fake.t("providers"):
        for t in texts:
            assert p["name"].lower() not in t.lower() and p["domain"] not in t.lower(), (p["name"], t)

    # images: every discovered image is kept, the gallery is merged in (never replaced)
    assert all(len(p["images"]) >= 2 for p in fake.t("products"))
    assert len(top["images"]) >= 5 and len(set(top["images"])) == len(top["images"])

    # streaming wrote the message several times (realtime updates)
    assert sum(1 for table, v in fake.updates if table == "messages" and "content" in v) >= 3
    assert fake.t("user_daily_usage")[0]["searches"] == 1


async def test_second_identical_search_uses_cache(fake, monkeypatch):
    await _search(fake, "best wireless headphones under 300€", monkeypatch)
    await _search(fake, "best wireless headphones under 300 €", monkeypatch)
    first, second = fake.t("searches")
    assert second["status"] == "completed" and second["from_cache"] is True
    assert not [t for t in fake.t("agent_tasks") if t["search_id"] == second["id"] and t["task_type"] == "discover"]
    # fresh data -> enrich tasks were answered by the cache executor
    enrich = [t for t in fake.t("agent_tasks") if t["search_id"] == second["id"]]
    cached = [t for t in enrich if t["executor"] == "cache"]
    # details already fetched by the first search come from cache; only missing ones call the agent
    assert enrich and len(cached) >= 0.5 * len(enrich)


async def test_chat_and_schedule_intents(fake, monkeypatch):
    _, chat_msg = await _turn(fake, "hello")
    assert chat_msg["status"] == "complete"
    assert chat_msg["content"] == "Hi! I'm your AI Shop Assistant. What product are you looking for today?"
    assert chat_msg["metadata"]["type"] == "chat" and 2 <= len(chat_msg["metadata"]["quick_replies"]) <= 4
    for text in ("thanks", "what can you do", "how are you?"):
        _, m = await _turn(fake, text)
        assert m["metadata"]["type"] == "chat" and "Oria" not in m["content"]
    assert not fake.t("searches")

    _, sched_msg = await _turn(fake, "every monday at 9 check the price of the iPhone 16 under 800 euros")
    assert sched_msg["metadata"]["type"] == "schedule_confirm"
    assert sched_msg["metadata"]["schedule"]["days_of_week"] == [1]
    assert sched_msg["metadata"]["schedule"]["timezone"] == "Europe/Berlin"
    assert sched_msg["metadata"]["state"] == "pending"

    from app.api import messages as messages_mod
    from app.deps import CurrentUser

    res = await messages_mod.schedule_decision(sched_msg["id"], messages_mod.Decision(accept=True),
                                               user=CurrentUser(id=USER))
    sched = fake.t("schedules")[0]
    assert str(res.schedule_id) == sched["id"] and sched["next_run_at"] and sched["days_of_week"] == [1]
    assert sched["timezone"] == "Europe/Berlin" and sched["time_of_day"] == "09:00"
    after = await fake.select_one("messages", filters={"id": f"eq.{sched_msg['id']}"})
    assert after["metadata"]["state"] == "accepted" and after["metadata"]["schedule_id"] == sched["id"]

    _, other = await _turn(fake, "every morning check the XM5 price")
    res = await messages_mod.schedule_decision(other["id"], messages_mod.Decision(accept=False),
                                               user=CurrentUser(id=USER))
    assert res.schedule_id is None and len(fake.t("schedules")) == 1
    after = await fake.select_one("messages", filters={"id": f"eq.{other['id']}"})
    assert after["metadata"]["state"] == "declined"
