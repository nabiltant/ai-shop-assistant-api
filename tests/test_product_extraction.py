"""Smart product extraction: the owner's phone transcript (rules, no LLM) + the lexicon rules."""

import pytest

from app.core import agent
from app.core import intent as intent_mod
from app.core import product_lexicon as lex
from app.core.context import ConversationContext
from tests.test_assistant import _say
from tests.test_pipeline import USER, fake  # noqa: F401 - fake is a fixture


async def _conv(f) -> str:
    return (await f.insert("conversations", {"user_id": USER, "title": "t"}))[0]["id"]


async def _done_search(f, conv: str, query: str, *, results: int = 3, **intent) -> dict:
    s = (await f.insert("searches", {"user_id": USER, "conversation_id": conv, "query": query,
                                     "status": "completed", "intent": {"query": query, **intent}}))[0]
    for i in range(results):
        if not any(p["id"] == f"p{i}" for p in f.t("products")):
            f.t("products").append({"id": f"p{i}", "title": "x", "images": ["https://shop.example/a.jpg"]})
        await f.insert("search_results", {"search_id": s["id"], "product_id": f"p{i}", "rank": i + 1})
    return s


# ------------------------------------------------------------------ the transcript
async def test_discovery_request_asks_for_a_category(fake):  # noqa: F811
    conv = await _conv(fake)
    m = await _say(fake, conv, "What is latest and best products in Morocco")
    assert m["metadata"]["type"] == "chat" and m["metadata"]["guidance"] == "discovery"
    assert "not sure I got that" not in m["content"]
    assert {"Phones", "Laptops", "Headphones", "Shoes"} <= set(m["metadata"]["quick_replies"])
    assert not fake.t("searches")


async def test_looking_for_girls_is_never_researched(fake):  # noqa: F811
    conv = await _conv(fake)
    m = await _say(fake, conv, "Looking for girls")
    assert m["metadata"]["type"] == "chat" and m["metadata"]["guidance"] == "not_a_product"
    assert "**Girls** isn't a product" in m["content"] and "gift" in m["content"]
    quick = m["metadata"]["quick_replies"]
    assert quick == ["Gift for a girl", "Girls' shoes", "Girls' clothes", "Toys for girls"]
    for q in quick:  # every suggestion is itself a valid request: an offer, or (gifts) the dialogue's next question
        reply = await _say(fake, conv, q)
        if q.startswith("Gift for"):
            assert reply["metadata"]["guidance"] == "clarify" and reply["metadata"]["clarify"]["term"] == "gift", q
        else:
            assert reply["metadata"]["type"] == "research_offer", q


async def test_only_the_product_phrase_is_extracted(fake):  # noqa: F811
    conv = await _conv(fake)
    m = await _say(fake, conv, "I want only gtx 1060 ti GPU")
    offer = m["metadata"]["offer"]
    assert m["metadata"]["type"] == "research_offer"
    assert offer["query"] == "gtx 1060 ti gpu" and offer["title"] == "GTX 1060 Ti"
    assert "only" not in offer["query"].split() and "**GTX 1060 Ti**" in m["content"]
    assert "corrected_from" not in offer


async def test_same_product_again_reuses_the_finished_research(fake):  # noqa: F811
    conv = await _conv(fake)
    old = await _done_search(fake, conv, "gtx 1060 ti gpu")
    m = await _say(fake, conv, "gtx 1060 ti")
    assert m["metadata"]["type"] == "search_answer" and m["metadata"]["reused"] is True
    assert m["search_id"] == old["id"] and m["status"] == "complete"
    assert m["metadata"]["quick_replies"] == ["Refresh results", "Cheaper options", "Compare top 2", "Which is best?"]
    assert "already looked at **GTX 1060 Ti**" in m["content"]
    assert len(fake.t("searches")) == 1
    assert not [x for x in fake.t("messages") if (x.get("metadata") or {}).get("type") == "research_offer"]

    r = await _say(fake, conv, "Refresh results")  # bypasses the dedupe
    assert r["metadata"]["type"] == "research_offer" and r["metadata"]["offer"]["force"] is True
    assert r["metadata"]["offer"]["query"] == "gtx 1060 ti gpu"


async def test_no_reuse_when_the_old_search_found_nothing_or_is_another_product(fake):  # noqa: F811
    conv = await _conv(fake)
    await _done_search(fake, conv, "gtx 1060 ti gpu", results=0)
    assert (await _say(fake, conv, "gtx 1060 ti"))["metadata"]["type"] == "research_offer"
    await _done_search(fake, conv, "gtx 1060 ti gpu")
    assert (await _say(fake, conv, "gtx 1060"))["metadata"]["type"] == "research_offer"  # a different card
    assert (await _say(fake, conv, "gtx 1060 ti under 200€"))["metadata"]["type"] == "research_offer"  # new budget


async def test_typo_and_country_words_are_fixed(fake):  # noqa: F811
    conv = await _conv(fake)
    m = await _say(fake, conv, "Facia Logan in Morocco")
    offer = m["metadata"]["offer"]
    assert m["metadata"]["type"] == "research_offer"
    assert offer["query"] == "dacia logan" and offer["title"] == "Dacia Logan" and offer["corrected_from"] == "Facia"
    assert "morocco" not in offer["query"] and "**Dacia Logan**" in m["content"]
    assert "I assumed you meant" in m["content"]


@pytest.mark.parametrize(("text", "query"), [
    ("girls shoes", "girls shoes"), ("kids bike", "kids bike"), ("wireless headphones", "wireless headphones"),
    ("iphone 15 pro", "iphone 15 pro"), ("argan oil", "argan oil"), ("oil argan", "oil argan"),
    ("best laptops in Morocco", "laptops"), ("Find me a dacia sandero in Casablanca", "dacia sandero"),
    ("iphon 15", "iphone 15"), ("samsng s24", "samsung s24"), ("labtop", "laptop"), ("hedphones", "headphones"),
])
async def test_products_stay_offers(fake, text, query):  # noqa: F811
    conv = await _conv(fake)
    m = await _say(fake, conv, text)
    assert m["metadata"]["type"] == "research_offer", text
    assert m["metadata"]["offer"]["query"] == query


@pytest.mark.parametrize("text", ["girls", "movies", "apartment in Casablanca", "I want a villa",
                                  "looking for women", "friends", "looking for music"])
async def test_non_products_never_start_an_offer(fake, text):  # noqa: F811
    conv = await _conv(fake)
    m = await _say(fake, conv, text)
    assert m["metadata"]["type"] == "chat" and m["metadata"].get("guidance") == "not_a_product", text
    assert m["metadata"]["quick_replies"]
    assert not fake.t("searches")


async def test_unknown_single_word_is_asked_not_researched(fake):  # noqa: F811
    conv = await _conv(fake)
    m = await _say(fake, conv, "blorptex")
    assert m["metadata"]["type"] == "chat" and m["metadata"]["guidance"] == "unclear"
    again = await _say(fake, conv, m["metadata"]["quick_replies"][0])  # "Search for blorptex"
    assert again["metadata"]["type"] == "research_offer"


# ------------------------------------------------------------------ the lexicon
@pytest.mark.parametrize(("text", "phrase", "title"), [
    ("I want only gtx 1060 ti GPU", "gtx 1060 ti gpu", "GTX 1060 Ti"),
    ("do you have rtx 4070 in stock", "rtx 4070", "RTX 4070"),
    ("how much is the sony wh-1000xm5 in Morocco", "sony wh-1000xm5", "Sony WH-1000XM5"),
    ("please find me cheap running shoes near me", "running shoes", "Running shoes"),
    ("looking for toyota yaris for sale in rabat", "toyota yaris", "Toyota Yaris"),
    ("Facia Logan in Morocco", "dacia logan", "Dacia Logan"),
    ("renaut clio", "renault clio", "Renault Clio"),
])
def test_extract_product(text, phrase, title):
    ex = lex.extract_product(text)
    assert (ex.phrase, ex.title, ex.verdict) == (phrase, title, "yes"), ex


@pytest.mark.parametrize(("text", "kind"), [("girls", "person"), ("Girls'", "person"), ("movies", "media"),
                                            ("villa", "realestate"), ("weather", "abstract")])
def test_non_product_kinds(text, kind):
    ex = lex.extract_product(text)
    assert ex.verdict == "no" and ex.kind == kind


@pytest.mark.parametrize("text", ["girls shoes", "men watch", "kids bike", "women perfume", "baby stroller",
                                  "toys for girls", "Girls' clothes"])
def test_person_words_with_a_product_noun_are_fine(text):
    assert lex.extract_product(text).verdict == "yes"


@pytest.mark.parametrize("text", ["latest and best products", "what should I buy", "give me some ideas",
                                  "What's trending in Morocco", "best products in Morocco", "gift ideas"])
def test_discovery_requests(text):
    assert lex.analyze(text).action == "discover"


def test_no_false_typo_corrections_on_real_words():
    for text in ["hydration bladder", "yoga mat", "olive oil 1L", "something for dry skin", "huile d'argan",
                 "coffee grinder", "bluetooth speaker", "standing desk", "toothpaste"]:
        assert lex.extract_product(text).corrected_from is None, text


def test_typed_words_in_the_conversation_are_not_corrected():
    hist = [{"role": "user", "content": "I like blorptex things"}]
    assert lex.extract_product("blorptex", hist).corrected_from is None


@pytest.mark.parametrize(("a", "b", "same"), [
    ("gtx 1060 ti gpu", "GTX 1060 Ti", True), ("gtx 1060 ti", "gtx 1060", False), ("iphone 15", "iphone 15 pro", False),
    ("headphones", "casque", True), ("dacia logan", "Dacia  Logan", True), ("sony xm5", "sony xm4", False),
])
def test_same_product(a, b, same):
    assert lex.same_product(a, b) is same


def test_rule_based_intents():
    assert intent_mod.rule_based("Looking for girls").kind == "chat"
    assert intent_mod.rule_based("I want only gtx 1060 ti GPU").query == "gtx 1060 ti gpu"
    i = intent_mod.rule_based("Facia Logan in Morocco")
    assert i.kind == "research" and i.query == "dacia logan" and i.category == "vehicles" and "Dacia" in i.brands


# ------------------------------------------------------------------ LLM path safety net
def test_agent_product_false_is_chat():
    data = {"kind": "research", "reply": "Are you after a gift for a girl?", "intent": {"product": False,
            "query": "girls"}}
    assert agent.parse_turn(data, ConversationContext(), "MAD", "looking for girls").kind == "chat"


def test_agent_carries_the_typo_note():
    data = {"kind": "research", "reply": "Dacia Logan?", "intent": {"product": True, "query": "dacia logan",
            "corrected_from": "Facia Logan"}}
    t = agent.parse_turn(data, ConversationContext(), "MAD", "Facia Logan")
    assert t.kind == "research" and t.corrected_from == "Facia Logan"


async def test_llm_research_of_a_person_word_is_replaced_by_a_clarification(fake):  # noqa: F811
    from app.core.context import ConversationContext as Ctx
    from app.workers import jobs

    conv = await _conv(fake)
    msg = (await fake.insert("messages", {"conversation_id": conv, "user_id": USER, "role": "assistant",
                                          "status": "pending"}))[0]
    turn = agent.AgentTurn(kind="research", reply="Let me research girls!",
                           intent=intent_mod.Intent(kind="research", query="girls"))
    await jobs._write_agent_turn(turn, Ctx(), {"country": "MA", "currency": "MAD"}, "girls", msg["id"], conv)
    out = await fake.select_one("messages", filters={"id": f"eq.{msg['id']}"})
    assert out["metadata"]["type"] == "chat" and "isn't a product" in out["content"]
