"""A store the user names limits everything: the offer, the search, the results shown and the follow-ups."""

import pytest

from tests.test_assistant import _llm_returns, _say, llm_on  # noqa: F401 - llm_on is a fixture
from tests.test_pipeline import USER, _accept, fake  # noqa: F401 - fake is a fixture

PHONE = "the phone with the best camera in Amazon"


async def _conv(f) -> str:
    return (await f.insert("conversations", {"user_id": USER, "title": "t"}))[0]["id"]


def _offer(m: dict) -> dict:
    assert m["metadata"]["type"] == "research_offer", m
    return m["metadata"]["offer"]


def _research(**kw) -> dict:
    return {"kind": "research", "language": "en", "reply": "Shall I look for it across trusted stores?",
            "intent": {"product": True, "query": "camera phone", "title": "Camera phone", "currency": "EUR", **kw}}


async def _offers_of(f, out: dict) -> set[str]:
    rows = [r for r in f.t("search_results") if r["search_id"] == str(out["res"].search_id)]
    by_id = {o["id"]: o for o in f.t("offers")}
    return {by_id[r["best_offer_id"]]["provider_id"] for r in rows if r["best_offer_id"]}


async def test_the_model_loses_the_store_and_the_message_keeps_it(fake, llm_on, monkeypatch):  # noqa: F811
    """The reported bug: the chat model answers with the product phrase only."""
    calls = _llm_returns(monkeypatch, [_research()])
    conv = await _conv(fake)
    m = await _say(fake, conv, PHONE)
    assert _offer(m)["stores"] == ["Amazon"] and _offer(m)["query"] == "camera phone"
    assert "only on **Amazon**" in m["content"] and "trusted stores" not in m["content"]
    assert calls[0][-1]["content"] == "the phone with the best camera"

    out = await _accept(fake, m, monkeypatch)
    search = next(s for s in fake.t("searches") if s["id"] == str(out["res"].search_id))
    assert search["providers"] == ["amazon_de"] and search["intent"]["stores"] == ["Amazon"]
    assert {t["provider_id"] for t in fake.t("agent_tasks") if t["search_id"] == search["id"]} == {"amazon_de"}
    assert await _offers_of(fake, out) == {"amazon_de"}
    assert out["msg"]["metadata"]["stores"] == ["Amazon"]
    assert out["msg"]["metadata"]["store_ids"] == search["intent"]["store_ids"] == ["amazon_de"]


async def test_rules_path_and_offers_of_other_stores_in_the_catalog(fake, monkeypatch):  # noqa: F811
    conv = await _conv(fake)
    first = await _accept(fake, await _say(fake, conv, "argan oil on otto"), monkeypatch)
    assert await _offers_of(fake, first) == {"otto_de"}
    # every product now also has a much cheaper offer at another store, from somebody's older search
    for pid in {o["product_id"] for o in fake.t("offers")}:
        await fake.insert("offers", {"product_id": pid, "provider_id": "mediamarkt_de", "price": 1.0,
                                     "currency": "EUR", "url": f"https://www.mediamarkt.de/{pid}"})
    again = await _say(fake, conv, "refresh results")
    assert _offer(again)["stores"] == ["OTTO"]
    second = await _accept(fake, again, monkeypatch)
    assert await _offers_of(fake, second) == {"otto_de"}
    assert "**€1.00**" not in second["msg"]["content"] and "€1" not in second["msg"]["content"].split("•")[1][:80]


async def test_follow_ups_keep_change_and_clear_the_store(fake, monkeypatch):  # noqa: F811
    conv = await _conv(fake)
    await _accept(fake, await _say(fake, conv, "argan oil from amazon"), monkeypatch)

    m = await _say(fake, conv, "cheaper options")
    assert _offer(m)["stores"] == ["Amazon"] and _offer(m)["refines"] == "cheaper" and "Amazon" in m["content"]
    m = await _say(fake, conv, "under 30 euro")
    assert _offer(m)["stores"] == ["Amazon"] and _offer(m)["budget_max"] == 30
    m = await _say(fake, conv, "what about otto?")
    assert _offer(m)["stores"] == ["OTTO"] and _offer(m)["query"] == "argan oil" and _offer(m)["budget_max"] == 30
    m = await _say(fake, conv, "Search all stores")
    assert "stores" not in _offer(m) and _offer(m)["intent"]["stores"] == [] and "all stores" in m["content"]
    m = await _say(fake, conv, "only on amazon")
    assert _offer(m)["stores"] == ["Amazon"] and _offer(m)["query"] == "argan oil"
    m = await _say(fake, conv, "is it cheaper on otto?")  # the stored results are from Amazon
    assert _offer(m)["stores"] == ["OTTO"]
    m = await _say(fake, conv, "running shoes for men")  # another product is a new request
    assert "stores" not in _offer(m)


async def test_the_same_product_at_another_store_is_searched_again(fake, monkeypatch):  # noqa: F811
    conv = await _conv(fake)
    await _accept(fake, await _say(fake, conv, "argan oil"), monkeypatch)
    m = await _say(fake, conv, "argan oil from amazon")
    assert _offer(m)["stores"] == ["Amazon"]  # not "you already looked at it"


async def test_a_clarifying_question_does_not_lose_the_store(fake):  # noqa: F811
    conv = await _conv(fake)
    q = await _say(fake, conv, "oil from amazon")
    assert q["metadata"].get("clarify")
    assert _offer(await _say(fake, conv, "argan oil"))["stores"] == ["Amazon"]

    conv = await _conv(fake)
    await _say(fake, conv, "oil on the Kilishop website")  # also a store on no list
    assert (await _say(fake, conv, "argan oil"))["metadata"]["offer"]["stores"] == ["Kilishop"]

    conv = await _conv(fake)
    await _say(fake, conv, "oil")
    q = await _say(fake, conv, "only on amazon")
    assert q["metadata"].get("clarify") and "Amazon" in q["content"]
    assert _offer(await _say(fake, conv, "argan oil"))["stores"] == ["Amazon"]


async def test_store_before_any_product(fake):  # noqa: F811
    conv = await _conv(fake)
    m = await _say(fake, conv, "search on amazon")
    assert m["metadata"]["guidance"] == "need_product" and "Amazon" in m["content"]
    assert _offer(await _say(fake, conv, "argan oil"))["stores"] == ["Amazon"]


@pytest.mark.parametrize("text, store, words", [
    ("argan oil on the Kili Corner website", "Kili Corner", "can't search **Kili Corner**"),
    ("argan oil from Micro Center", "Micro Center", "can't search **Micro Center**"),
    ("je cherche une huile d'argan sur Rue du Commerce", "Rue du Commerce",
     "Je ne peux pas encore chercher sur **Rue du Commerce**"),
])
async def test_a_store_we_can_not_search_is_said_plainly(fake, text, store, words):  # noqa: F811
    conv = await _conv(fake)
    m = await _say(fake, conv, text)
    assert m["metadata"]["type"] == "chat", m
    assert m["metadata"]["stores"] == [store] and words in m["content"]
    m = await _say(fake, conv, m["metadata"]["quick_replies"][0])  # the button: all stores
    assert _offer(m)["intent"]["stores"] == [] and _offer(m)["query"]
    assert not fake.t("searches")


async def test_arabic_store_with_the_model(fake, llm_on, monkeypatch):  # noqa: F811
    _llm_returns(monkeypatch, [_research(query="argan oil") | {"language": "ar"}])
    m = await _say(fake, await _conv(fake), "أريد شراء زيت الأركان من نون")
    assert _offer(m)["stores"] == ["Noon"] and "فقط على **Noon**" in m["content"]  # added when it is searched
    m = await _say(fake, await _conv(fake), "أريد شراء زيت الأركان من أمازون")
    assert _offer(m)["stores"] == ["Amazon"] and "فقط على **Amazon**" in m["content"]


async def test_yes_searches_all_stores_and_refining_stays_at_the_store(fake):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, "argan oil from Micro Center")
    m = await _say(fake, conv, "under 20 euro")
    assert m["metadata"]["guidance"] == "store_unavailable" and "Micro Center" in m["content"]
    m = await _say(fake, conv, "yes")
    assert _offer(m)["query"] == "argan oil" and _offer(m)["budget_max"] == 20 and "stores" not in _offer(m)


async def test_known_and_unknown_store_together(fake):  # noqa: F811
    m = await _say(fake, await _conv(fake), "argan oil from amazon and Micro Center")
    assert _offer(m)["stores"] == ["Amazon"] and "can't search **Micro Center**" in m["content"]


async def test_nothing_found_at_the_store(fake, monkeypatch):  # noqa: F811
    from app.core.executors import hermes
    from app.core.executors.base import Unavailable

    async def nothing(spec):
        raise Unavailable("nothing")

    conv = await _conv(fake)
    offer = await _say(fake, conv, "argan oil from amazon")
    monkeypatch.setattr(hermes, "run", nothing)
    out = await _accept(fake, offer, monkeypatch)
    msg = out["msg"]
    assert "only on **Amazon**" in msg["content"] and msg["metadata"]["quick_replies"][0] == "Search all stores"
    assert {t["provider_id"] for t in fake.t("agent_tasks")} == {"amazon_de"}
    m = await _say(fake, conv, "yes")
    assert _offer(m)["query"] == "argan oil" and "stores" not in _offer(m)


async def test_schedule_keeps_the_store(fake, monkeypatch):  # noqa: F811
    from app.workers import jobs

    m = await _say(fake, await _conv(fake), "every morning check the price of argan oil on amazon")
    assert m["metadata"]["type"] == "schedule_confirm"
    prompt = m["metadata"]["schedule"]["prompt"]
    assert "only on Amazon" in prompt

    async def no_push(*a, **kw):
        return None

    monkeypatch.setattr(jobs, "notify_and_push", no_push)
    s = (await fake.insert("schedules", {"user_id": USER, "title": "Oil", "prompt": prompt, "is_active": True,
                                         "frequency": "daily", "time_of_day": "09:00", "timezone": "UTC"}))[0]
    await jobs.run_schedule({}, schedule_id=s["id"], manual=True)
    search = fake.t("searches")[-1]
    assert search["intent"]["stores"] == ["Amazon"] and search["providers"] == ["amazon_de"]
    assert next(r for r in fake.t("messages") if r.get("search_id") == search["id"])["metadata"]["store_ids"] == [
        "amazon_de"]

    m = await _say(fake, await _conv(fake), "every morning check the price of argan oil on kilishop.com")
    assert m["metadata"]["guidance"] == "store_unavailable"


def test_cache_key_has_the_store():
    from app.core.intent import cache_key
    from app.core.schemas import Intent

    assert cache_key(Intent(query="x", stores=["Amazon"]), "DE") != cache_key(Intent(query="x"), "DE")


async def test_the_model_path_does_not_reuse_results_of_all_stores(fake, llm_on, monkeypatch):  # noqa: F811
    _llm_returns(monkeypatch, [_research(query="argan oil"), _research(query="argan oil")])
    conv = await _conv(fake)
    out = await _accept(fake, await _say(fake, conv, "argan oil"), monkeypatch)
    assert "store_ids" not in out["msg"]["metadata"]
    m = await _say(fake, conv, "argan oil in Amazon")
    assert _offer(m)["stores"] == ["Amazon"] and not m["metadata"].get("reused")


async def test_store_ids_are_there_before_the_results(fake):  # noqa: F811
    from app.core import offers

    async def no_worker(*a, **kw):
        return None

    for existing in (False, True):
        m = await _say(fake, await _conv(fake), "argan oil on otto")
        slot = (await fake.insert("messages", {"conversation_id": m["conversation_id"], "role": "assistant",
                                               "content": ""}))[0]["id"] if existing else None
        answer_id, _ = await offers.accept(m, USER, no_worker, **({"answer_message_id": slot} if slot else {}))
        row = next(r for r in fake.t("messages") if r["id"] == answer_id)
        assert row["metadata"] == {"type": "search_answer", "stores": ["OTTO"], "store_ids": ["otto_de"]}


async def test_compare_and_reused_answers_have_the_store_ids(fake, monkeypatch):  # noqa: F811
    conv = await _conv(fake)
    await _accept(fake, await _say(fake, conv, "argan oil on otto"), monkeypatch)
    m = await _say(fake, conv, "compare 1 and 2")
    assert m["metadata"]["compare"] and m["metadata"]["store_ids"] == ["otto_de"], m
    m = await _say(fake, conv, "argan oil on otto")
    assert m["metadata"]["reused"] and m["metadata"]["store_ids"] == ["otto_de"]
