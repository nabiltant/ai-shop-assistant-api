"""Dialogue manager (rule-based path): clarifying questions, resolving the user's answers, gift flow, memory."""
# ruff: noqa: E501

import pytest

from app.core import agent, ambiguity, dialogue
from app.core.context import ConversationContext
from tests.test_assistant import _llm_returns, _say, llm_on  # noqa: F401 - llm_on is a fixture
from tests.test_pipeline import USER, fake  # noqa: F401 - fake is a fixture


async def _conv(f) -> str:
    return (await f.insert("conversations", {"user_id": USER, "title": "t"}))[0]["id"]


def _clarify(m: dict) -> dict:
    assert m["metadata"]["type"] == "chat" and m["metadata"]["guidance"] == "clarify", m["content"]
    return m["metadata"]["clarify"]


def _offer(m: dict) -> dict:
    assert m["metadata"]["type"] == "research_offer" and m["metadata"]["state"] == "pending", m["content"]
    return m["metadata"]["offer"]


# ------------------------------------------------------------------ oil
async def test_oil_asks_which_kind_and_never_searches(fake):  # noqa: F811
    conv = await _conv(fake)
    m = await _say(fake, conv, "oil")
    c = _clarify(m)
    assert c["term"] == "oil" and c["step"] == 1 and c["kind"] == "options" and c["max_steps"] == 2
    queries = {o["query"] for o in c["options"]}
    assert {"engine oil", "olive oil", "argan oil", "hair oil", "massage oil"} <= queries
    quick = m["metadata"]["quick_replies"]
    assert quick[-1] == "Just search" and "Engine oil" in quick and "Hair oil" in quick
    assert c["skip"] == {"label": "Just search", "query": "oil"}
    assert "oil" in m["content"].lower() and "?" in m["content"]
    assert not fake.t("searches")


@pytest.mark.parametrize("reply", ["engine oil", "Engine oil", "car engine", "motor oil", "huile moteur",
                                   "zit dyal tomobil", "engine"])
async def test_oil_answers_resolve_to_engine_oil(fake, reply):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, "oil")
    m = await _say(fake, conv, reply)
    offer = _offer(m)
    assert offer["query"] == "engine oil" and "**engine oil**" in m["content"]


async def test_tapping_a_quick_reply_resolves(fake):  # noqa: F811
    conv = await _conv(fake)
    first = await _say(fake, conv, "oil")
    for label in first["metadata"]["quick_replies"][:-1]:
        c2 = await _conv(fake)
        await _say(fake, c2, "oil")
        m = await _say(fake, c2, label)
        assert _offer(m)["query"], label
    c3 = await _conv(fake)
    await _say(fake, c3, "oil")
    assert _offer(await _say(fake, c3, "Argan oil"))["query"] == "argan oil"


async def test_free_text_refinement_is_combined(fake):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, "oil")
    m = await _say(fake, conv, "for my toyota diesel")
    offer = _offer(m)
    assert offer["query"].startswith("engine oil") and "toyota" in offer["query"] and "diesel" in offer["query"]


async def test_unhinted_modifier_is_combined_with_the_term(fake):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, "oil")
    assert _offer(await _say(fake, conv, "castor"))["query"] == "castor oil"


@pytest.mark.parametrize("reply", ["whatever", "any", "just search", "Just search", "anything", "I don't care"])
async def test_whatever_is_a_broad_offer(fake, reply):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, "oil")
    m = await _say(fake, conv, reply)
    offer = _offer(m)
    assert offer["query"] == "oil" and "{what}" not in m["content"]
    assert offer["clarified"] == "skip"


async def test_why_is_explained_then_asked_again_with_other_words(fake):  # noqa: F811
    conv = await _conv(fake)
    first = await _say(fake, conv, "oil")
    why = await _say(fake, conv, "why do you ask?")
    c = _clarify(why)
    assert c["step"] == 1 and c["repeats"] == 1 and why["content"] != first["content"]
    assert "cooking, car, hair or body" in why["content"]
    assert why["metadata"]["quick_replies"] == first["metadata"]["quick_replies"]
    m = await _say(fake, conv, "hair oil")
    assert _offer(m)["query"] == "hair oil"


async def test_specific_oils_are_offered_without_a_question(fake):  # noqa: F811
    for text, query in [("olive oil", "olive oil"), ("argan oil", "argan oil"), ("engine oil 5w30", "engine oil 5w30"),
                        ("I want olive oil", "olive oil"), ("oil for my toyota", "engine oil toyota")]:
        conv = await _conv(fake)
        m = await _say(fake, conv, text)
        assert _offer(m)["query"] == query, text


@pytest.mark.parametrize("text", ["huile", "zit", "Oil please", "I need oil", "cheap oil in Morocco", "bghit zit"])
async def test_vague_oil_in_other_phrasings_asks(fake, text):  # noqa: F811
    m = await _say(fake, await _conv(fake), text)
    assert _clarify(m)["term"] == "oil"


async def test_french_question_and_options(fake):  # noqa: F811
    conv = await _conv(fake)
    m = await _say(fake, conv, "huile")
    c = _clarify(m)
    assert c["lang"] == "fr" and "Huile moteur" in m["metadata"]["quick_replies"]
    assert "Quel type" in c["question"]
    tapped = await _say(fake, conv, "Huile moteur")
    assert _offer(tapped)["query"] == "engine oil" and "Je lance" in tapped["content"] or "recherche" in tapped["content"]


async def test_darija_question_and_answer(fake):  # noqa: F811
    conv = await _conv(fake)
    m = await _say(fake, conv, "bghit zit")
    c = _clarify(m)
    assert c["lang"] == "ary" and "Zit dyal tomobil" in m["metadata"]["quick_replies"]
    assert _offer(await _say(fake, conv, "Zit dyal tomobil"))["query"] == "engine oil"


async def test_a_new_product_while_a_question_is_pending_is_not_an_answer(fake):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, "oil")
    m = await _say(fake, conv, "iphone 15 pro")
    assert _offer(m)["query"] == "iphone 15 pro"


# ------------------------------------------------------------------ other vague words
@pytest.mark.parametrize(("text", "term", "expect"), [
    ("charger", "charger", {"phone charger", "laptop charger", "car phone charger", "wireless charger"}),
    ("case", "case", {"phone case", "laptop case", "pillowcase"}),
    ("cable", "cable", {"usb-c cable", "hdmi cable", "lightning cable", "ethernet cable"}),
    ("battery", "battery", {"car battery", "phone battery"}),
    ("mouse", "mouse", {"wireless mouse", "gaming mouse"}),
    ("filter", "filter", {"water filter", "coffee filter"}),
    ("watch", "watch", {"smartwatch", "men's watch"}),
    ("cream", "cream", {"face cream", "sunscreen"}),
    ("bike", "bike", {"mountain bike", "kids bike"}),
    ("lamp", "lamp", {"desk lamp", "led bulbs"}),
    ("bag", "bag", {"backpack", "handbag"}),
    ("chaise", "chair", {"office chair", "gaming chair"}),
    ("chargeur", "charger", {"phone charger"}),
])
async def test_vague_terms_ask_with_real_product_options(fake, text, term, expect):  # noqa: F811
    m = await _say(fake, await _conv(fake), text)
    c = _clarify(m)
    assert c["term"] == term and 4 <= len(c["options"]) <= 8
    assert expect <= {o["query"] for o in c["options"]}
    assert not fake.t("searches")


async def test_charger_then_answer(fake):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, "charger")
    assert _offer(await _say(fake, conv, "for my laptop"))["query"] == "laptop charger"


async def test_specific_phrases_are_not_asked(fake):  # noqa: F811
    for text in ["phone case", "usb c cable", "samsung charger", "wireless mouse", "iphone 15 pro", "gtx 1060 ti",
                 "wireless headphones", "argan oil"]:
        m = await _say(fake, await _conv(fake), text)
        assert m["metadata"]["type"] == "research_offer", text


# ------------------------------------------------------------------ broad categories
async def test_laptop_asks_one_question_with_just_search(fake):  # noqa: F811
    conv = await _conv(fake)
    m = await _say(fake, conv, "laptop")
    c = _clarify(m)
    assert c["term"] == "laptop" and "Just search" in m["metadata"]["quick_replies"]
    assert {"gaming laptop", "student laptop", "office laptop", "video editing laptop"} <= {o["query"] for o in c["options"]}
    assert "gaming" in m["content"].lower()
    skip = await _say(fake, conv, "Just search")
    offer = _offer(skip)
    assert offer["query"] == "laptop" and offer["budget_max"] is None


async def test_gaming_then_budget_is_remembered_and_nothing_is_asked_twice(fake):  # noqa: F811
    conv = await _conv(fake)
    m1 = await _say(fake, conv, "laptop")
    m2 = await _say(fake, conv, "gaming")
    c2 = _clarify(m2)
    assert c2["kind"] == "budget" and c2["step"] == 2 and c2["collected"]["query"] == "gaming laptop"
    assert m2["content"] != m1["content"]
    assert len(m2["metadata"]["quick_replies"]) >= 4  # 3 budget chips + no limit
    m3 = await _say(fake, conv, "around 8000 MAD")
    offer = _offer(m3)
    assert offer["query"] == "gaming laptop" and offer["budget_max"] == 8000 and offer["currency"] == "MAD"
    assert "8,000 MAD" in m3["content"]


async def test_budget_chip_tap_and_features(fake):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, "laptop")
    m2 = await _say(fake, conv, "gaming")
    chip = m2["metadata"]["quick_replies"][0]
    offer = _offer(await _say(fake, conv, chip))
    assert offer["query"] == "gaming laptop" and offer["budget_max"] and offer["budget_max"] == m2["metadata"]["clarify"]["options"][0]["budget"]


async def test_answer_with_everything_at_once(fake):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, "laptop")
    m = await _say(fake, conv, "gaming with 16gb ram, around 8000 MAD")
    offer = _offer(m)
    assert offer["query"] == "gaming laptop" and offer["budget_max"] == 8000
    assert offer["must_have"] == ["16gb ram"]


async def test_budget_question_is_skipped_when_budget_already_given(fake):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, "laptop")
    m = await _say(fake, conv, "study, under 600 euros")
    offer = _offer(m)
    assert offer["query"] == "student laptop" and offer["budget_max"] == 600


async def test_no_budget_limit(fake):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, "headphones")
    await _say(fake, conv, "over-ear")
    offer = _offer(await _say(fake, conv, "No budget limit"))
    assert offer["query"] == "over ear headphones" and offer["budget_max"] is None


@pytest.mark.parametrize("text", ["shoes", "phone", "headphones", "tv", "laptop"])
async def test_broad_categories_ask_one_question(fake, text):  # noqa: F811
    m = await _say(fake, await _conv(fake), text)
    c = _clarify(m)
    assert c["step"] == 1 and m["metadata"]["quick_replies"][-1] == "Just search"


async def test_shoes_refinement_goes_straight_to_offer(fake):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, "shoes")
    offer = _offer(await _say(fake, conv, "women running"))
    assert offer["query"] == "women running shoes"


async def test_searching_sentences_with_modifiers_are_offered_directly(fake):  # noqa: F811
    for text in ["best laptop under 1000", "gaming laptop", "wireless headphones", "best phone", "running shoes"]:
        m = await _say(fake, await _conv(fake), text)
        assert m["metadata"]["type"] == "research_offer", text


async def test_best_laptops_invites_a_budget_in_the_offer(fake):  # noqa: F811
    m = await _say(fake, await _conv(fake), "best laptops for students")
    assert m["metadata"]["type"] == "research_offer"
    assert "budget" in m["content"].lower() and m["metadata"]["offer"]["budget_max"] is None


# ------------------------------------------------------------------ gifts
async def test_gift_flow_budget_interests_then_categories(fake):  # noqa: F811
    conv = await _conv(fake)
    m1 = await _say(fake, conv, "a present for my wife")
    c1 = _clarify(m1)
    assert c1["term"] == "gift" and c1["step"] == 1 and c1["group"] == "female"
    assert "your wife" in m1["content"] and "budget" in m1["content"].lower()
    labels = m1["metadata"]["quick_replies"]
    assert "Beauty & perfume" in labels and labels[-1] == "Show me popular ones"
    m2 = await _say(fake, conv, "Beauty & perfume, around 500 MAD")
    c2 = _clarify(m2)
    assert c2["step"] == 2 and c2["collected"]["budget"] == 500 and "500 MAD" in m2["content"]
    cats = {o["query"] for o in c2["options"]}
    assert {"perfume", "skincare gift set"} <= cats
    offer = _offer(await _say(fake, conv, "Perfume"))
    assert offer["query"] == "perfume" and offer["budget_max"] == 500 and offer["currency"] == "MAD"


async def test_gift_skip_and_direct_interest(fake):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, "something for my dad's birthday")
    skip = await _say(fake, conv, "Show me popular ones")
    assert _offer(skip)["query"] == "men watch"
    m = await _say(fake, await _conv(fake), "gift for my mom, she loves perfume")
    c = _clarify(m)  # the interest is named: straight to the concrete categories
    assert c["step"] == 2 and "perfume" in {o["query"] for o in c["options"]}


async def test_gift_ideas_alone_stays_a_discovery(fake):  # noqa: F811
    m = await _say(fake, await _conv(fake), "gift ideas")
    assert m["metadata"]["guidance"] == "discovery"


# ------------------------------------------------------------------ wording / steps
async def test_never_more_than_two_clarifying_turns(fake):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, "oil")
    m2 = await _say(fake, conv, "for my cat")  # unrecognised: asked once more
    assert _clarify(m2)["step"] == 2
    m3 = await _say(fake, conv, "hmm for my cat really")  # still unrecognised: proceeds
    assert m3["metadata"]["type"] == "research_offer"


async def test_no_duplicate_wording_in_one_conversation(fake):  # noqa: F811
    conv = await _conv(fake)
    for text in ["oil", "whatever", "oil", "charger", "why?", "for my phone", "case", "cable", "just search"]:
        await _say(fake, conv, text)
    replies = [m["content"] for m in sorted(fake.t("messages"), key=lambda m: m["created_at"]) if m["role"] == "assistant"]
    assert len(set(replies)) == len(replies), replies


async def test_repeating_the_bare_term_asks_again_in_other_words(fake):  # noqa: F811
    conv = await _conv(fake)
    first = await _say(fake, conv, "oil")
    await _say(fake, conv, "hair oil")
    again = await _say(fake, conv, "oil")
    assert _clarify(again)["term"] == "oil" and again["content"] != first["content"]


async def test_budget_from_another_product_is_not_carried_over(fake):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, "laptop")
    await _say(fake, conv, "gaming")
    await _say(fake, conv, "around 8000 MAD")
    m = await _say(fake, conv, "a present for my wife")
    assert "8,000" not in m["content"] and "budget" in m["content"].lower()


async def test_standalone_budget_is_remembered(fake):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, "my budget is 300 euros")
    m = await _say(fake, conv, "a present for my wife")
    assert "€300" in m["content"] and "interests" in m["content"]  # the budget is known: only interests are asked
    assert _clarify(m)["collected"]["budget"] == 300


async def test_another_vague_word_while_pending_is_a_new_request(fake):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, "charger")
    m = await _say(fake, conv, "case")
    assert _clarify(m)["term"] == "case"


async def test_name_is_used_in_the_first_question(fake):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, "my name is Nabil")
    m = await _say(fake, conv, "oil")
    assert m["content"].startswith("Nabil, ")


async def test_non_products_are_still_rejected(fake):  # noqa: F811
    m = await _say(fake, await _conv(fake), "Looking for girls")
    assert m["metadata"]["guidance"] == "not_a_product"


# ------------------------------------------------------------------ unit-level
def test_ambiguity_meaning():
    assert ambiguity.meaning("whatever") == "skip" and ambiguity.meaning("Just search") == "skip"
    assert ambiguity.meaning("you decide") == "choose" and ambiguity.meaning("cheapest") == "choose"
    assert ambiguity.meaning("why do you ask?") == "why" and ambiguity.meaning("I don't know") == "idk"
    assert ambiguity.meaning("engine oil") is None


def test_every_term_is_well_formed():
    for key, term in ambiguity.TERMS.items():
        assert 4 <= len(term.options) <= 8, key
        assert term.question and term.why or term.level == "gift", key
        assert len({o.label for o in term.options}) == len(term.options), key
        for o in term.options:  # every option resolves to itself
            hit = ambiguity.match_option(term, o.label)
            assert hit and hit[0].query == o.query, (key, o.label)
            hit = ambiguity.match_option(term, o.query)
            assert hit and hit[0].query == o.query, (key, o.query)


def test_llm_clarify_is_validated():
    ok = dialogue.clarify_from_llm({"term": "oil", "question": "Which oil?", "options": [
        {"label": "Engine oil", "query": "engine oil"}, "Hair oil"], "step": 1})
    assert ok and ok[0]["options"][1] == {"label": "Hair oil", "query": "Hair oil"}
    assert ok[1][-1] == "Just search"
    assert dialogue.clarify_from_llm({"term": "oil", "options": []}) is None
    assert dialogue.clarify_from_llm("x") is None


def test_agent_parses_clarify_and_prompt_mentions_it():
    ctx = ConversationContext()
    turn = agent.parse_turn({"kind": "chat", "reply": "Which kind of oil?", "clarify": {
        "term": "oil", "question": "Which kind of oil?", "options": [{"label": "Engine oil", "query": "engine oil"}]}},
        ctx, "EUR", "oil")
    assert turn.clarify and turn.clarify["term"] == "oil" and turn.quick_replies[-1] == "Just search"
    assert "clarify" in agent.AGENT_SYSTEM and "ONE clarifying question" in agent.AGENT_SYSTEM


# ------------------------------------------------------------------ LLM path parity
async def test_llm_clarify_becomes_the_same_message_shape(fake, llm_on, monkeypatch):  # noqa: F811
    calls = _llm_returns(monkeypatch, [{
        "kind": "chat", "language": "en", "reply": "Oil can mean a few things. Which kind do you need?",
        "clarify": {"term": "oil", "question": "Which kind of oil?", "step": 1, "options": [
            {"label": "Engine oil", "query": "engine oil"}, {"label": "Olive oil", "query": "olive oil"},
            {"label": "Hair oil", "query": "hair oil"}, {"label": "Massage oil", "query": "massage oil"}]},
        "quick_replies": []}])
    m = await _say(fake, await _conv(fake), "oil")
    c = _clarify(m)
    assert c["term"] == "oil" and [o["query"] for o in c["options"]][:2] == ["engine oil", "olive oil"]
    assert m["metadata"]["quick_replies"] == ["Engine oil", "Olive oil", "Hair oil", "Massage oil", "Just search"]
    assert "ONE clarifying question" in calls[0][0]["content"]


async def test_llm_research_of_a_bare_vague_word_is_caught_by_the_rules(fake, llm_on, monkeypatch):  # noqa: F811
    _llm_returns(monkeypatch, [{"kind": "research", "reply": "Want me to research oil?", "language": "en",
                                "intent": {"product": True, "query": "oil", "currency": "EUR"}}])
    m = await _say(fake, await _conv(fake), "oil")
    assert _clarify(m)["term"] == "oil" and m["content"] != "Want me to research oil?"


async def test_llm_sees_the_pending_clarification(fake, llm_on, monkeypatch):  # noqa: F811
    conv = await _conv(fake)
    from app.core import llm

    _llm_returns(monkeypatch, [llm.LLMError("down")])
    await _say(fake, conv, "oil")  # the LLM is down: the rules ask the question
    calls = _llm_returns(monkeypatch, [{"kind": "research", "reply": "Engine oil it is. Shall I start?",
                                        "language": "en", "intent": {"product": True, "query": "engine oil"}}])
    m = await _say(fake, conv, "engine oil")
    assert _offer(m)["query"] == "engine oil"
    context = calls[0][1]["content"]
    assert "Dialogue state" in context and "clarifying question" in context
