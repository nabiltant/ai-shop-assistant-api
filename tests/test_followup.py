"""Conversation memory: message ordering, context loading and follow-ups about the previous research."""

from datetime import datetime

import pytest

from app.core import context as context_mod
from app.core import followup
from app.core.context import ConversationContext, ResultItem
from app.core.schemas import Intent
from tests.test_pipeline import USER, _accept, _search, _turn, fake  # noqa: F401 - fake is a fixture


async def _say(f, conv_id: str, text: str) -> dict:
    """One more user turn in an existing conversation (like POST /v1/chat + the worker job)."""
    from app.workers.jobs import process_chat_turn

    await f.insert("messages", {"conversation_id": conv_id, "user_id": USER, "role": "user", "content": text})
    msg = (await f.insert("messages", {"conversation_id": conv_id, "user_id": USER, "role": "assistant",
                                       "status": "pending"}))[0]
    await process_chat_turn({}, conversation_id=conv_id, user_id=USER, message=text, assistant_message_id=msg["id"])
    return await f.select_one("messages", filters={"id": f"eq.{msg['id']}"})


@pytest.fixture
async def researched(fake, monkeypatch):  # noqa: F811
    """A conversation that researched hydration bladders (mock agents) and has ranked results."""
    answer = await _search(fake, "hydration bladder under 40 euro", monkeypatch)
    conv_id = answer["conversation_id"]
    ctx = await context_mod.load(conv_id)
    return fake, conv_id, ctx


# ------------------------------------------------------------------ bug 1: ordering
def _ts(v: str) -> datetime:
    return datetime.fromisoformat(v)


async def test_assistant_row_sorts_after_user_row(fake, monkeypatch):  # noqa: F811
    """Postgres gives every row of one statement the same now(): the reply must still sort below the message."""
    from app.api import chat as chat_mod
    from app.core.schemas import ChatRequest
    from app.deps import CurrentUser
    from tests import fake_db

    monkeypatch.setattr(fake_db, "_now", lambda: "2026-12-17T10:00:00+00:00")  # same now() for every row

    async def no_enqueue(job, **kw):
        return None

    monkeypatch.setattr(chat_mod, "enqueue", no_enqueue)
    res = await chat_mod.chat(ChatRequest(message="hello"), user=CurrentUser(id=USER))
    user_row = await fake.select_one("messages", filters={"id": f"eq.{res.user_message_id}"})
    bot_row = await fake.select_one("messages", filters={"id": f"eq.{res.assistant_message_id}"})
    assert _ts(bot_row["created_at"]) > _ts(user_row["created_at"])
    rows = await fake.select("messages", filters={"conversation_id": f"eq.{res.conversation_id}"},
                             order="created_at.asc")
    assert [r["role"] for r in rows] == ["user", "assistant"]


async def test_schedule_run_assistant_row_after_system_row(fake, monkeypatch):  # noqa: F811
    from app.workers.jobs import run_schedule
    from tests import fake_db

    monkeypatch.setattr(fake_db, "_now", lambda: "2026-12-17T10:00:00+00:00")
    sched = (await fake.insert("schedules", {"user_id": USER, "title": "XM5", "prompt": "sony wh-1000xm5 price",
                                             "frequency": "daily", "time_of_day": "09:00", "days_of_week": [],
                                             "timezone": "UTC", "is_active": True}))[0]
    await run_schedule({}, schedule_id=sched["id"], manual=True)
    system = next(m for m in fake.t("messages") if m["role"] == "system")
    bot = next(m for m in fake.t("messages") if m["role"] == "assistant")
    assert _ts(bot["created_at"]) > _ts(system["created_at"])


# ------------------------------------------------------------------ bug 2: memory
async def test_context_loads_history_search_and_results(researched):
    _, _, ctx = researched
    assert ctx.search_intent and ctx.search_intent.query == "hydration bladder"
    assert ctx.search_intent.budget_max == 40
    assert ctx.offer is None  # the offer was accepted -> the search is the subject
    assert len(ctx.results) >= 2 and [r.rank for r in ctx.results] == sorted(r.rank for r in ctx.results)
    top = ctx.results[0]
    assert top.title and top.price is not None and top.currency == "EUR" and top.badge == "best_overall"
    assert top.rating is not None and top.product_id
    assert any(m["role"] == "user" and "hydration bladder" in m["content"] for m in ctx.history)
    assert "Ranked results" in ctx.llm_block()


async def test_cheaper_options_is_a_refined_offer(researched):
    f, conv_id, ctx = researched
    msg = await _say(f, conv_id, "Cheaper options")
    meta = msg["metadata"]
    assert meta["type"] == "research_offer" and meta["state"] == "pending"
    offer = meta["offer"]
    assert offer["query"] == "hydration bladder" and offer["title"] == "Hydration bladder"
    assert offer["refines"] == "cheaper"
    assert offer["budget_max"] < 40 and offer["budget_max"] < ctx.median_price()
    assert offer["intent"]["budget_max"] == offer["budget_max"]
    assert msg["content"].startswith("Want me to look for cheaper **hydration bladders** under **€")
    assert len(f.t("searches")) == 1  # only offered


async def test_cheaper_offer_can_be_accepted(researched, monkeypatch):
    f, conv_id, _ = researched
    msg = await _say(f, conv_id, "something cheaper please")
    out = await _accept(f, msg, monkeypatch)
    second = f.t("searches")[-1]
    assert second["id"] == str(out["res"].search_id) and second["query"] == "hydration bladder"
    assert second["intent"]["budget_max"] < 40 and second["status"] == "completed"


async def test_compare_top_2(researched):
    f, conv_id, ctx = researched
    msg = await _say(f, conv_id, "compare top 2")
    assert msg["metadata"]["type"] == "chat"
    cmp = msg["metadata"]["compare"]  # structured data: the app renders a table with images
    assert [p["product_id"] for p in cmp["products"]] == [ctx.results[0].product_id, ctx.results[1].product_id]
    assert cmp["winner_index"] in (0, 1) and cmp["verdict"] and cmp["rows"][0]["label"] == "Price"
    assert cmp["products"][0]["image"] and cmp["products"][0]["images"]
    assert "head-to-head" in msg["content"]
    assert ctx.results[0].title not in msg["content"]  # no bullet list of full titles in the text
    msg = await _say(f, conv_id, "Compare the first two")
    assert len(msg["metadata"]["compare"]["products"]) == 2


async def test_which_one_is_best(researched):
    f, conv_id, ctx = researched
    for text in ("which one is best", "Which is best?", "what do you recommend?"):
        msg = await _say(f, conv_id, text)
        assert msg["metadata"]["type"] == "chat", text
        assert msg["content"].startswith(f"I'd go for **{ctx.results[0].title}**"), (text, msg["content"])


async def test_tell_me_more_about_the_second_one(researched):
    f, conv_id, ctx = researched
    for text in ("tell me more about the second one", "#2"):
        msg = await _say(f, conv_id, text)
        assert msg["metadata"]["type"] == "chat"
        assert msg["content"].startswith(f"#2 **{ctx.results[1].title}**"), (text, msg["content"])


async def test_unknown_feature_offers_research(researched):
    f, conv_id, ctx = researched
    msg = await _say(f, conv_id, "is it waterproof?")
    assert "don't have that detail" in msg["content"] and ctx.results[0].title in msg["content"]
    assert msg["metadata"]["type"] == "research_offer"
    assert msg["metadata"]["offer"]["query"] == "hydration bladder"
    assert "waterproof" in msg["metadata"]["offer"]["must_have"]


async def test_known_feature_is_answered_from_specs(researched):
    f, conv_id, ctx = researched
    msg = await _say(f, conv_id, "what's the warranty?")
    top = ctx.results[0]
    if "Warranty" in top.specs:  # mock specs carry a Warranty row once the product was enriched
        assert msg["content"] == f"**{top.title}**: Warranty: **{top.specs['Warranty']}**."
        assert msg["metadata"]["type"] == "chat"
    else:
        assert msg["metadata"]["type"] == "research_offer"


async def test_cheapest_and_track(researched):
    f, conv_id, ctx = researched
    msg = await _say(f, conv_id, "what's the cheapest?")
    cheapest = min((r for r in ctx.results if r.price is not None), key=lambda r: r.price)
    assert f"The cheapest is **{cheapest.title}**" in msg["content"]
    msg = await _say(f, conv_id, "Track price")
    assert msg["metadata"]["type"] == "chat"
    assert msg["metadata"]["action"] == {"kind": "track", "product_id": ctx.results[0].product_id}
    assert msg["content"].startswith("Tap **Track** on")


async def test_new_product_after_search_is_a_fresh_offer(researched):
    f, conv_id, _ = researched
    msg = await _say(f, conv_id, "I need a laptop")
    meta = msg["metadata"]
    assert meta["type"] == "research_offer" and meta["offer"]["query"] == "laptop"
    assert "refines" not in meta["offer"] and meta["offer"]["budget_max"] is None
    assert msg["content"].startswith("Looks like you're shopping for **laptop**")


async def test_hello_after_search_is_still_a_greeting(researched):
    f, conv_id, _ = researched
    msg = await _say(f, conv_id, "hello")
    assert msg["metadata"]["type"] == "chat"
    assert msg["content"] == "Hi! I'm your AI Shop Assistant. What product are you looking for today?"


async def test_unclear_message_after_search_mentions_the_product(researched):
    f, conv_id, _ = researched
    msg = await _say(f, conv_id, "hmm let me think about it")
    assert msg["metadata"]["type"] == "chat" and "**hydration bladders**" in msg["content"]
    assert "Compare top 2" in msg["metadata"]["quick_replies"]


async def test_followup_to_pending_offer(fake):  # noqa: F811
    conv, offer = await _turn(fake, "wireless earbuds under 80€")
    assert offer["metadata"]["type"] == "research_offer"
    msg = await _say(fake, conv["id"], "under 50 then")
    assert msg["metadata"]["type"] == "research_offer"
    assert msg["metadata"]["offer"]["query"] == "wireless earbuds" and msg["metadata"]["offer"]["budget_max"] == 50
    assert msg["content"].startswith("Want me to look for **wireless earbuds** under **€50**?")


async def test_search_answer_quick_replies_are_followups(researched):
    f, _, _ = researched
    answer = next(m for m in f.t("messages") if (m.get("metadata") or {}).get("type") == "search_answer")
    assert answer["metadata"]["quick_replies"] == ["Which is best?", "Compare top 2", "Cheaper options",
                                                   "Track price", "Try on Amazon"]


# ------------------------------------------------------------------ rule-based detection (no DB)
def _ctx() -> ConversationContext:
    results = [
        ResultItem(rank=1, product_id="p1", title="Sony Hydration Bladder 2L", brand="Sony", price=39.0,
                   currency="EUR", rating=4.6, review_count=1200, specs={"Capacity": "2 L", "Material": "TPU"},
                   badge="best_overall", delivery_eta="1-2 days", in_stock=True),
        ResultItem(rank=2, product_id="p2", title="Bose Hydration Bladder 3L", brand="Bose", price=29.0,
                   currency="EUR", rating=4.2, review_count=300, specs={"Capacity": "3 L"}, badge="best_price",
                   delivery_eta="3-5 days", in_stock=False),
        ResultItem(rank=3, product_id="p3", title="JBL Hydration Bladder", brand="JBL", price=45.0, currency="EUR",
                   rating=4.8, review_count=90),
    ]
    return ConversationContext(search={"id": "s1", "query": "hydration bladder"},
                               search_intent=Intent(query="hydration bladder", budget_max=50), results=results)


@pytest.mark.parametrize(("text", "change", "check"), [
    ("cheaper", "cheaper", lambda i: i.budget_max == 25),  # 70% of the median (39) -> 27.3 -> 25
    ("under 30 euro", "budget", lambda i: i.budget_max == 30),
    ("other brands", "exclude", lambda i: i.exclude_brands == ["Sony", "Bose", "JBL"] and not i.brands),
    ("not Sony", "exclude", lambda i: i.exclude_brands == ["Sony"]),
    ("any from Camelbak?", "brands", lambda i: i.brands == ["Camelbak"]),
    ("from Sony", "brands", lambda i: i.brands == ["Sony"]),
    ("and in black?", "must_have", lambda i: i.must_have == ["black"]),
    ("what about 2L?", "must_have", lambda i: i.must_have == ["2L"]),
    ("bigger", "must_have", lambda i: i.must_have == ["large"]),
    ("with a bite valve", "must_have", lambda i: i.must_have == ["bite valve"]),
    ("more options", "more", lambda i: i.budget_max == 50),
])
def test_refinements(text, change, check):
    i = followup.detect(text, _ctx())
    assert i is not None and i.kind == "research", text
    assert i.followup.type == "refine" and i.followup.change == change, (text, i.followup)
    assert i.query == "hydration bladder" and check(i), (text, i)


@pytest.mark.parametrize(("text", "ftype", "refs"), [
    ("which one is best?", "best", []),
    ("compare top 2", "compare", [1, 2]),
    ("compare the first and third", "compare", [1, 3]),
    ("what's the cheapest", "cheapest", []),
    ("best rated?", "top_rated", []),
    ("tell me more about the second one", "detail", [2]),
    ("#3", "detail", [3]),
    ("is it waterproof?", "feature", []),
    ("what size is it", "feature", []),
    ("how much is the second one?", "price", [2]),
    ("is it in stock?", "stock", []),
    ("delivery time?", "delivery", []),
    ("which one is fastest to deliver?", "fastest", []),
    ("track price", "track", []),
])
def test_questions_about_results(text, ftype, refs):
    i = followup.detect(text, _ctx())
    assert i is not None and i.kind == "answer", text
    assert i.followup.type == ftype and i.followup.refs == refs, (text, i.followup)


def test_answers_use_stored_data():
    ctx = _ctx()

    def ans(text):
        return followup.answer(followup.detect(text, ctx), ctx)

    assert "Capacity: **2 L**" in ans("what size is it")[0]
    text, meta = ans("is the second one in stock?")
    assert "out of stock" in text and "**Sony Hydration Bladder 2L** is available" in text
    assert "**€29**" in ans("how much is the second one?")[0]
    assert "**JBL Hydration Bladder**: 4.8★" in ans("best rated?")[0]
    text, meta = ans("does it have a bite valve?")
    assert meta["type"] == "research_offer" and "bite valve" in meta["offer"]["must_have"]


@pytest.mark.parametrize("text", ["hello", "thanks!", "I need a laptop", "best running shoes under 100",
                                  "every morning check the price of the XM5", "ok"])
def test_not_followups(text):
    assert followup.detect(text, _ctx()) is None


def test_plural():
    assert followup.plural("hydration bladder") == "hydration bladders"
    assert followup.plural("iPhone 15 Pro") == "iPhone 15 Pro"
    assert followup.plural("wireless headphones") == "wireless headphones"
    assert followup.plural("battery") == "batteries"


async def test_llm_path_gets_context_and_falls_back(monkeypatch):
    from app.config import get_settings
    from app.core import intent as intent_mod
    from app.core import llm

    monkeypatch.setenv("LLM_BASE_URL", "http://llm.test/v1")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    get_settings.cache_clear()
    seen = {}

    async def fake_complete(msgs, **kw):
        seen["msgs"] = msgs
        return '{"kind": "answer", "query": "", "followup": {"type": "compare", "refs": [1, 3]}}'

    monkeypatch.setattr(llm, "complete", fake_complete)
    try:
        ctx = _ctx()
        i = await intent_mod.parse("how do the first and last compare?", context=ctx)
        assert i.kind == "answer" and i.followup.type == "compare" and i.followup.refs == [1, 3]
        assert i.query == "hydration bladder"
        block = next(m["content"] for m in seen["msgs"] if m["content"].startswith("Conversation context"))
        assert "Sony Hydration Bladder 2L" in block and '"budget_max": 50' in block

        async def broken(msgs, **kw):
            raise llm.LLMError("down")

        monkeypatch.setattr(llm, "complete", broken)  # rules still understand the follow-up
        i = await intent_mod.parse("Cheaper options", context=ctx)
        assert i.kind == "research" and i.followup.change == "cheaper" and i.query == "hydration bladder"
    finally:
        get_settings.cache_clear()


# ------------------------------------------------------------------ compare data
def _cmp_ctx() -> ConversationContext:
    imgs = ["https://img.example/a1.jpg", "https://img.example/a2.jpg"]
    results = [
        ResultItem(rank=1, product_id="p1", images=imgs, price=5.79, currency="EUR", rating=4.6, review_count=1200,
                   title="Sony WH-1000XM5 Wireless Headphones, Noise Cancelling, Over Ear - Black, Bluetooth, 30h",
                   specs={"Capacity": "2 L", "Material": "TPU"}, delivery_eta="1-2 days", in_stock=True),
        ResultItem(rank=2, product_id="p2", price=4.19, currency="EUR", rating=4.2, review_count=300,
                   title="Bose Bladder 3L", specs={"capacity": "3 L"}, delivery_eta="3-5 days", in_stock=True),
        ResultItem(rank=3, product_id="p3", price=60.0, currency="MAD", rating=None, title="JBL Bladder"),
    ]
    return ConversationContext(search={"id": "s1", "query": "bladder"}, search_intent=Intent(query="bladder"),
                               results=results)


def test_compare_shape_and_winners():
    ctx = _cmp_ctx()
    text, meta = followup.answer(Intent(kind="answer", query="x", followup=followup.FollowUp(type="compare",
                                                                                           refs=[1, 2])), ctx)
    c = meta["compare"]
    assert meta["type"] == "chat" and set(c) == {"products", "rows", "verdict", "winner_index"}
    p0, p1 = c["products"]
    assert p0["title"] == "Sony WH-1000XM5 Wireless Headphones" and len(p0["title"]) <= 60
    assert p0["image"] == "https://img.example/a1.jpg" and p0["images"] == ["https://img.example/a1.jpg",
                                                                              "https://img.example/a2.jpg"]
    assert p1["image"] is None and p1["images"] == []
    assert set(p0) == {"product_id", "title", "image", "images", "price", "currency", "original_price", "rating",
                       "review_count", "in_stock", "delivery_eta", "badge", "specs", "price_user", "currency_user"}
    rows = {r["label"]: r for r in c["rows"]}
    assert rows["Price"] == {"label": "Price", "values": ["€5.79", "€4.19"], "winner": 1}
    assert rows["Rating"]["values"] == ["4.6★", "4.2★"] and rows["Rating"]["winner"] == 0
    assert rows["Reviews"]["winner"] == 0 and rows["Delivery"]["winner"] == 0
    assert rows["Stock"]["values"] == ["In stock", "In stock"] and rows["Stock"]["winner"] is None
    assert rows["Capacity"]["values"] == ["2 L", "3 L"] and "Material" not in rows  # only specs both have
    assert c["winner_index"] == 0 and "#1" in c["verdict"] and c["verdict"] in text
    assert "head-to-head" in text and "Sony WH-1000XM5 Wireless Headphones, Noise" not in text


def test_compare_three_and_refs():
    ctx = _cmp_ctx()
    fu = followup.detect("compare top 3", ctx)
    assert fu.followup.type == "compare" and fu.followup.refs == [1, 2, 3]
    _, meta = followup.answer(fu, ctx)
    c = meta["compare"]
    assert len(c["products"]) == 3 and all(len(r["values"]) == 3 for r in c["rows"])
    assert c["rows"][0]["winner"] == 1  # 60 MAD (~5.6 EUR) vs 5.79 / 4.19 EUR: compared in EUR-equivalent
    fu = followup.detect("compare 1 and 3", ctx)
    assert fu.followup.refs == [1, 3]
    _, meta = followup.answer(fu, ctx, "EUR")
    assert [p["product_id"] for p in meta["compare"]["products"]] == ["p1", "p3"]
    assert meta["compare"]["rows"][0]["values"] == ["€5.79", "€5.58"]  # 60 MAD shown in the user's (EUR) currency


def test_short_titles_in_followups():
    from app.core.context import short_title

    assert short_title("Apple iPhone 15 Pro 256GB, Titanium, Unlocked") == "Apple iPhone 15 Pro 256GB"
    assert short_title("Sony WH-1000XM5 - Black") == "Sony WH-1000XM5"
    assert len(short_title("x" * 20 + " " + "word " * 30)) <= 61
    text, _ = followup.answer(Intent(kind="answer", query="x", followup=followup.FollowUp(type="best")), _cmp_ctx())
    assert "Sony WH-1000XM5 Wireless Headphones, Noise" not in text


# ------------------------------------------------------------------ compare trust logic (bug B)
def _trust_ctx() -> ConversationContext:
    results = [
        ResultItem(rank=1, product_id="p1", title="Garmin Hydration Pack 2L, Black", price=29.95, currency="EUR",
                   rating=4.4, review_count=20633, in_stock=True, delivery_eta="3-5 days",
                   user_currency="EUR"),
        ResultItem(rank=2, product_id="p2", title="Generic Water Bladder", price=650.0, currency="INR",
                   rating=None, review_count=None, in_stock=True, delivery_eta="3-5 days",
                   user_currency="EUR"),
    ]
    return ConversationContext(search={"id": "s1", "query": "hydration pack"},
                               search_intent=Intent(query="hydration pack"), results=results)


def test_unrated_cheaper_product_does_not_win_the_compare():
    ctx = _trust_ctx()
    text, c = followup.compare(ctx.results)
    assert c["winner_index"] == 0
    rows = {r["label"]: r for r in c["rows"]}
    assert rows["Price"]["values"] == ["€29.95", "€7.15"] and rows["Price"]["winner"] == 1
    assert rows["Rating"]["values"] == ["4.4★", "No reviews yet"] and rows["Rating"]["winner"] == 0
    assert rows["Reviews"]["values"] == ["20,633", "No reviews yet"] and rows["Reviews"]["winner"] == 0
    assert c["verdict"].startswith("I'd pick #1: it's well reviewed (4.4★, 20,633 reviews).")
    assert "#2 is cheaper (€7.15) but has no ratings, so it's a gamble" in c["verdict"]
    assert c["verdict"] in text and "lower price" not in c["verdict"]


def test_unrated_wins_only_when_much_cheaper_and_says_it_is_risky():
    ctx = _trust_ctx()
    solid = ctx.results[0]  # 4.0★ / 60 reviews, but absurdly priced and out of stock: the unrated one wins on score
    solid.price, solid.rating, solid.review_count, solid.in_stock = 2000.0, 4.0, 60, False
    _, c = followup.compare(ctx.results)
    assert c["winner_index"] == 1
    assert "no reviews, so it's riskier" in c["verdict"]


def test_best_answer_prefers_the_reviewed_product():
    ctx = _trust_ctx()
    ctx.results[0], ctx.results[1] = ctx.results[1], ctx.results[0]  # an old ranking put the unrated one first
    ctx.results[0].rank, ctx.results[1].rank = 1, 2
    text, _ = followup.answer(Intent(kind="answer", query="x", followup=followup.FollowUp(type="best")), ctx)
    assert text.startswith("I'd go for **Garmin Hydration Pack 2L**") and "no ratings yet" in text


def test_ranking_never_crowns_an_unrated_product_over_a_well_rated_one():
    from app.core import ranking

    products = [{"id": "a", "title": "Unrated cheap", "rating": None, "review_count": None},
                {"id": "b", "title": "Rated", "rating": 4.5, "review_count": 3000}]
    offers = {"a": [{"provider_id": "x", "price": 25.0, "currency": "EUR", "in_stock": True}],
              "b": [{"provider_id": "x", "price": 30.0, "currency": "EUR", "in_stock": True}]}
    rows = ranking.rank(products, offers, {"x": {"priority": 10}}, Intent(query="thing"))
    assert rows[0].product["id"] == "b" and rows[0].badge == "best_overall"
    offers["a"][0]["price"] = 1.0  # even much cheaper: an unrated product never gets best_overall
    rows = ranking.rank(products, offers, {"x": {"priority": 10}}, Intent(query="thing"))
    assert rows[0].product["id"] == "b" and rows[0].rank == 1


# ------------------------------------------------------------------ feedback about the previous answer (bug A)
COMPLAINT = "The compared you do it look not logical, why you recommend the one who have no rating and reviews"


@pytest.mark.parametrize("text", [
    COMPLAINT, "that's wrong", "this makes no sense", "you are wrong", "why do you recommend this one?",
    "why best choice?", "the second has no rating", "that doesn't make sense", "not logical",
    "why is the first one the best?", "pas logique", "pourquoi tu recommandes celui-là ?", "n'importe quoi",
    "machi m3qoul", "ghalat",
])
def test_feedback_is_detected_not_a_new_search(text):
    i = followup.detect(text, _trust_ctx())
    assert i is not None and i.kind == "answer" and i.followup.type == "feedback", text


@pytest.mark.parametrize("text", ["which one is best?", "I want argan oil", "cheaper options", "compare top 2",
                                  "find me a good laptop"])
def test_normal_messages_are_not_feedback(text):
    i = followup.detect(text, _trust_ctx())
    assert i is None or i.followup is None or i.followup.type != "feedback"


def test_feedback_answer_admits_and_corrects():
    ctx = _trust_ctx()
    ctx.results = [ctx.results[1], ctx.results[0]]  # the unrated one was ranked / crowned first
    ctx.results[0].rank, ctx.results[1].rank = 1, 2
    ctx.last_compare = {"products": [{"product_id": "p2"}, {"product_id": "p1"}], "winner_index": 0,
                        "rows": [{"label": "Price", "values": ["a", "b"], "winner": 0}]}
    text, meta = followup.answer(followup.detect(COMPLAINT, ctx), ctx)
    assert text.startswith("You're right: **Generic Water Bladder** (#1) has no ratings or reviews yet")
    assert "It only won on price." in text and "I'd pick #2 **Garmin Hydration Pack 2L**" in text
    assert "20,633 reviews" in text and "gamble" in text
    assert meta["type"] == "chat" and "Show only rated products" in meta["quick_replies"]
    assert "Cheaper options" in meta["quick_replies"] and "compare" not in meta


def test_feedback_explains_when_the_pick_was_reasonable():
    ctx = _ctx()
    text, meta = followup.answer(followup.detect("why do you recommend this one?", ctx), ctx)
    assert text.startswith("Here's how I chose **Sony Hydration Bladder 2L**") and meta["type"] == "chat"


def test_feedback_in_french_and_darija():
    ctx = _trust_ctx()
    ctx.results.reverse()
    ctx.results[0].rank, ctx.results[1].rank = 1, 2
    fr, _ = followup.answer(followup.detect("pas logique, pourquoi tu recommandes celui sans avis ?", ctx), ctx)
    assert fr.startswith("Vous avez raison") and "avis" in fr
    ary, _ = followup.answer(followup.detect("machi m3qoul, 3lach katnsa7 wa7ed bla avis", ctx), ctx)
    assert ary.startswith("3ndek l7a9")


def test_show_only_rated_products():
    ctx = _trust_ctx()
    i = followup.detect("Show only rated products", ctx)
    assert i.kind == "answer" and i.followup.type == "rated"
    text, _ = followup.answer(i, ctx)
    assert "Garmin" in text and "Generic" not in text and "1 without ratings" in text


async def test_complaint_after_compare_is_never_a_research_offer(researched):
    f, conv_id, ctx = researched
    cmp_msg = await _say(f, conv_id, "Compare top 2")
    assert cmp_msg["metadata"]["compare"]
    for text in (COMPLAINT, "that's wrong", "why do you recommend this one?", "this makes no sense"):
        msg = await _say(f, conv_id, text)
        assert msg["metadata"]["type"] == "chat", (text, msg["content"])
        assert "Looks like you're shopping" not in msg["content"] and "research_offer" != msg["metadata"]["type"]
    last = await _say(f, conv_id, COMPLAINT)
    assert last["metadata"]["quick_replies"][0] == "Show only rated products"


async def test_context_keeps_the_last_compare(researched):
    f, conv_id, _ = researched
    await _say(f, conv_id, "Compare top 2")
    ctx = await context_mod.load(conv_id)
    assert ctx.last_compare and ctx.last_compare["verdict"]
    assert "latest answer was this comparison" in ctx.llm_block() and "followup.type=feedback" in ctx.llm_block()


def test_complaint_without_results_is_chat_not_a_research_offer():
    from app.core import intent as intent_mod

    for text in (COMPLAINT, "why you recommend the one who have no rating", "this is not logical at all"):
        assert intent_mod.rule_based(text).kind == "chat", text
    for text in ("I want argan oil", "recommend me argan oil", "can you recommend me a good argan oil please",
                 "argan oil", "something for dry skin"):
        assert intent_mod.rule_based(text).kind == "research", text


def test_llm_prompts_say_criticism_is_not_a_product_query():
    from app.core import agent
    from app.core import intent as intent_mod

    assert "NOT a product query" in agent.AGENT_SYSTEM and "feedback" in agent.AGENT_SYSTEM
    assert "NOT a product query" in intent_mod.SYSTEM_PROMPT


# ------------------------------------------------------------------ prices in the user's currency
def test_compare_price_row_in_user_currency_mad():
    from app.core import fx

    results = [
        ResultItem(rank=1, product_id="p1", title="A", price=10.0, currency="EUR", rating=4.5, review_count=100),
        ResultItem(rank=2, product_id="p2", title="B", price=10.0, currency="USD", rating=4.5, review_count=100),
    ]
    ctx = ConversationContext(search={"id": "s1", "query": "x"}, search_intent=Intent(query="x"), results=results)
    text, meta = followup.answer(Intent(kind="answer", query="x", followup=followup.FollowUp(type="compare",
                                                                                           refs=[1, 2])), ctx, "MAD")
    c = meta["compare"]
    eur_mad = fx.convert(10.0, "EUR", "MAD")
    usd_mad = fx.convert(10.0, "USD", "MAD")
    row = next(r for r in c["rows"] if r["label"] == "Price")
    assert row["values"] == [f"{eur_mad:,.2f} MAD", f"{usd_mad:,.2f} MAD"]
    assert "≈" not in " ".join(row["values"]) and row["winner"] == 1  # 10 USD < 10 EUR
    p0, p1 = c["products"]
    assert (p0["price"], p0["currency"]) == (10.0, "EUR") and (p1["price"], p1["currency"]) == (10.0, "USD")
    assert p0["currency_user"] == p1["currency_user"] == "MAD"
    assert p0["price_user"] == pytest.approx(eur_mad) and p1["price_user"] == pytest.approx(usd_mad)
    assert "MAD" in c["verdict"] or "€" not in text and "$" not in text


def test_followup_texts_use_user_currency():
    results = [ResultItem(rank=1, product_id="p1", title="Argan Oil", price=10.0, currency="EUR", rating=4.5,
                          review_count=100, original_price=12.0)]
    ctx = ConversationContext(search={"id": "s1", "query": "x"}, search_intent=Intent(query="x"), results=results)
    text, _ = followup.answer(Intent(kind="answer", query="x", followup=followup.FollowUp(type="price", refs=[1])),
                              ctx, "MAD")
    assert " MAD" in text and "€" not in text


def test_cheaper_budget_is_in_the_intent_currency():
    results = [ResultItem(rank=1, product_id="p1", title="A", price=100.0, currency="EUR", user_currency="MAD")]
    ctx = ConversationContext(search={"id": "s1", "query": "x"}, results=results)
    from app.core import fx

    mad = fx.convert(100.0, "EUR", "MAD")
    assert followup.cheaper_budget(ctx, Intent(query="x", currency="MAD")) == pytest.approx(
        followup._nice_floor(mad * 0.7), rel=0.01)
    eur = followup.cheaper_budget(ctx, Intent(query="x", currency="EUR"))
    assert 60 <= eur <= 70
