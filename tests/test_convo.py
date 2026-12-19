"""Whole-conversation understanding: a place is a constraint (never a product), typed yes / no answer the pending
offer, qualifiers refine the current product. Transcript-driven (rules path, no LLM)."""
# ruff: noqa: E501

import pytest

from app.core import convo
from app.core import intent as intent_mod
from app.core import product_lexicon as lex
from app.workers import queue as queue_mod
from tests.test_assistant import _llm_returns, _say, llm_on  # noqa: F401 - llm_on is a fixture
from tests.test_pipeline import USER, _accept, fake  # noqa: F401 - fake is a fixture

PHONE = "I want a phone case for my new pixel 9 pro"


async def _conv(f) -> str:
    return (await f.insert("conversations", {"user_id": USER, "title": "t"}))[0]["id"]


def _offer(m: dict) -> dict:
    assert m["metadata"]["type"] == "research_offer" and m["metadata"]["state"] == "pending", m["content"]
    return m["metadata"]["offer"]


@pytest.fixture
def queued(monkeypatch):
    jobs: list = []

    async def fake_enqueue(job, **kw):
        jobs.append((job, kw))

    monkeypatch.setattr(queue_mod, "enqueue", fake_enqueue)
    return jobs


# ------------------------------------------------------------------ places are constraints
@pytest.mark.parametrize("text", ["In Morocco", "in morocco", "from Morocco", "available in Morocco", "Morocco",
                                  "do you ship to Morocco?", "near Casablanca", "in Casablanca", "pour le Maroc",
                                  "au Maroc", "fi lmaghrib", "f lmaghrib", "في المغرب", "sold in Morocco",
                                  "delivered to Morocco", "what about Morocco then?", "I'm in Morocco"])
def test_location_only_has_no_product(text):
    loc = lex.is_location_only(text)
    assert loc and loc["country"] == "MA", text
    ex = lex.extract_product(text)
    assert ex.verdict == "empty" and not ex.phrase, text


@pytest.mark.parametrize("text", ["phone case", "iphone 15 case in Morocco", "black", "cheaper", "safi", "us"])
def test_a_product_is_not_a_location_only_message(text):
    assert lex.is_location_only(text) is None


def test_location_details():
    assert lex.is_location_only("near Casablanca") == {"country": "MA", "city": "Casablanca", "text": "Casablanca"}
    assert lex.extract_location("iphone 15 case in Morocco")["country"] == "MA"
    assert lex.strip_location("iphone 15 case in Morocco") == "iphone 15 case"
    assert lex.extract_location("phone case for pixel 9 pro under 200 MAD") is None


@pytest.mark.parametrize("text", ["In Morocco", "from Morocco", "pour le Maroc", "available in Casablanca"])
def test_rules_never_turn_a_place_into_the_product(text):
    i = intent_mod.rule_based(text)
    assert i.kind == "chat", (text, i.query)
    assert "morocco" not in i.query.lower() or i.kind == "chat"


async def test_transcript_in_morocco_after_the_phone_case(fake, monkeypatch):  # noqa: F811
    conv = await _conv(fake)
    first = await _say(fake, conv, PHONE)
    offer = _offer(first)
    assert offer["query"] == "phone case for pixel 9 pro"
    out = await _accept(fake, first, monkeypatch)
    assert out["msg"]["metadata"]["type"] == "search_answer"
    n_searches = len(fake.t("searches"))

    m = await _say(fake, conv, "In Morocco")
    o = _offer(m)  # a refined offer for the SAME product, never a research of "in morocco"
    assert o["query"] == "phone case for pixel 9 pro" and "morocco" not in o["query"].lower()
    assert o["refines"] == "location"
    assert o["location"] == {"country": "MA", "city": None, "text": "Morocco"}
    assert o["intent"]["location"]["country"] == "MA"
    assert o["constraints"]["location"]["text"] == "Morocco"
    low = m["content"].lower()
    assert "morocco" in low and "pixel 9 pro" in low and "shopping for" not in low
    assert len(fake.t("searches")) == n_searches  # nothing started by itself

    out2 = await _accept(fake, m, monkeypatch)  # accepting it researches the same product with the place recorded
    search = [s for s in fake.t("searches") if s["id"] == str(out2["res"].search_id)][0]
    assert search["query"] == "phone case for pixel 9 pro" and search["intent"]["location"]["country"] == "MA"


@pytest.mark.parametrize("text", ["from Morocco", "available in Morocco", "do you ship to Morocco", "near Casablanca",
                                  "in Casablanca", "pour le Maroc", "fi lmaghrib"])
async def test_location_variants_refine_the_same_product(fake, text):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, PHONE)
    m = await _say(fake, conv, text)
    o = _offer(m)
    assert o["query"] == "phone case for pixel 9 pro" and o["refines"] == "location", text
    assert o["location"]["country"] == "MA"
    assert "pixel 9 pro" in m["content"].lower()
    assert not fake.t("searches")


async def test_location_as_first_message_asks_for_the_product(fake):  # noqa: F811
    conv = await _conv(fake)
    m = await _say(fake, conv, "In Morocco")
    assert m["metadata"]["type"] == "chat" and m["metadata"]["guidance"] == "need_product"
    assert m["metadata"]["location"]["country"] == "MA" and "Morocco" in m["content"] and "?" in m["content"]
    assert m["metadata"]["quick_replies"] and not fake.t("searches")
    nxt = await _say(fake, conv, "iphone 15 case")  # the place given first is kept for the product
    o = _offer(nxt)
    assert o["query"] == "iphone 15 case" and o["location"]["country"] == "MA"


async def test_a_message_with_its_own_product_is_a_new_product_with_a_place(fake):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, PHONE)
    m = await _say(fake, conv, "iphone 15 case in Morocco")
    o = _offer(m)
    assert "iphone" in o["query"] and "pixel" not in o["query"] and "morocco" not in o["query"].lower()
    assert o["location"]["country"] == "MA" and o.get("refines") is None
    # and as the first message of a conversation
    m2 = await _say(fake, await _conv(fake), "iphone 15 case in Morocco")
    assert _offer(m2)["location"]["country"] == "MA"


# ------------------------------------------------------------------ refinements of the pending offer
async def test_qualifiers_replace_the_pending_offer(fake):  # noqa: F811
    conv = await _conv(fake)
    first = await _say(fake, conv, PHONE)
    black = await _say(fake, conv, "black")
    o = _offer(black)
    assert o["query"] == "phone case for pixel 9 pro" and "black" in o["must_have"]
    assert o["constraints"]["colour"] == "black"
    old = await fake.select_one("messages", filters={"id": f"eq.{first['id']}"})
    assert old["metadata"]["state"] == "superseded"
    under = await _say(fake, conv, "under 200 MAD")
    o2 = _offer(under)
    assert o2["budget_max"] == 200 and o2["currency"] == "MAD" and "black" in o2["must_have"]
    assert (await fake.select_one("messages", filters={"id": f"eq.{black['id']}"}))["metadata"]["state"] == "superseded"
    orig = await _say(fake, conv, "original")
    assert "original" in _offer(orig)["must_have"] and _offer(orig)["constraints"]["condition"] == "original"
    assert not fake.t("searches")


# ------------------------------------------------------------------ typed accept / decline
@pytest.mark.parametrize("word", ["yes", "Yeah", "yalla", "search now", "ok", "wakha", "oui", "d'accord", "go",
                                  "do it", "lance la recherche", "نعم", "واخا"])
async def test_typed_acceptance_starts_the_research_once(fake, queued, word):  # noqa: F811
    conv = await _conv(fake)
    offer = await _say(fake, conv, "iphone 15 pro")
    _offer(offer)
    m = await _say(fake, conv, word)
    assert m["status"] == "streaming" and m["metadata"]["type"] == "search_answer" and m["search_id"]
    assert [j for j, _ in queued] == ["run_research_offer"] and queued[0][1]["assistant_message_id"] == m["id"]
    assert len(fake.t("searches")) == 1 and fake.t("searches")[0]["query"] == "iphone 15 pro"
    after = await fake.select_one("messages", filters={"id": f"eq.{offer['id']}"})
    assert after["metadata"]["state"] == "accepted" and after["metadata"]["search_id"] == m["search_id"]
    again = await _say(fake, conv, word)  # never started twice
    assert len(fake.t("searches")) == 1 and len(queued) == 1
    assert again["metadata"]["type"] != "search_answer"


@pytest.mark.parametrize("word", ["no", "not now", "No thanks", "cancel", "non", "la", "ماشي", "nope"])
async def test_typed_decline(fake, queued, word):  # noqa: F811
    conv = await _conv(fake)
    offer = await _say(fake, conv, "iphone 15 pro")
    m = await _say(fake, conv, word)
    assert m["status"] == "complete" and m["content"].startswith("No problem!") and not queued and not fake.t("searches")
    assert (await fake.select_one("messages", filters={"id": f"eq.{offer['id']}"}))["metadata"]["state"] == "declined"


async def test_typed_yes_after_the_button_was_used_does_not_start_again(fake, queued, monkeypatch):  # noqa: F811
    conv = await _conv(fake)
    offer = await _say(fake, conv, "iphone 15 pro")
    await _accept(fake, offer, monkeypatch)
    n = len(fake.t("searches"))
    m = await _say(fake, conv, "yes")
    assert len(fake.t("searches")) == n and not queued and m["metadata"]["type"] != "search_answer"


async def test_yes_with_nothing_pending_is_friendly(fake, queued):  # noqa: F811
    conv = await _conv(fake)
    m = await _say(fake, conv, "yes")
    assert m["metadata"]["type"] == "chat" and "?" in m["content"] and not queued and not fake.t("searches")
    assert "look" in m["content"].lower() or "product" in m["content"].lower()


async def test_yes_but_with_a_detail_is_a_refinement_not_an_acceptance(fake, queued):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, PHONE)
    m = await _say(fake, conv, "yes but black")
    assert not queued and m["metadata"]["type"] == "research_offer"
    assert "black" in m["metadata"]["offer"]["must_have"]


async def test_daily_limit_on_typed_yes(fake, queued):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, "iphone 15 pro")
    await fake.insert("user_daily_usage", {"user_id": USER, "day": __import__("datetime").date.today().isoformat(),
                                           "searches": 999})
    m = await _say(fake, conv, "yes")
    assert "limit" in m["content"].lower() and not queued


# ------------------------------------------------------------------ guards / state
def test_empty_phrase_never_falls_back_to_the_message():
    for text in ("In Morocco", "from Casablanca", "available in Morocco", "pour le Maroc"):
        assert intent_mod.rule_based(text).kind == "chat"
        assert not lex.extract_product(text).phrase


def test_typed_reply_vocabulary():
    for w in ("yes", "yalla", "wakha", "search now", "oui", "d'accord", "نعم", "go ahead", "let's go"):
        assert convo.typed_reply(w) == "accept", w
    for w in ("no", "not now", "non merci", "la", "ماشي", "cancel", "never mind", "pas maintenant"):
        assert convo.typed_reply(w) == "decline", w
    for w in ("yes but black", "black", "phone case", "no iphone", "yes no"):
        assert convo.typed_reply(w) is None, w


def test_state_and_classification(fake):  # noqa: F811
    from app.core.context import ConversationContext
    from app.core.schemas import Intent

    ctx = ConversationContext()
    ctx.offer_intent = Intent(query="phone case for pixel 9 pro", budget_max=200, currency="MAD", must_have=["black"])
    st = convo.build_state(ctx, "MA")
    assert st.has_product and st.constraints["budget"]["max"] == 200 and st.constraints["colour"] == "black"
    assert convo.classify("In Morocco", st).role == "location"
    r = convo.classify("iphone 15 case in Morocco", st)
    assert r.role == "other" and r.new_product and r.location["country"] == "MA" and r.rest == "iphone 15 case"
    r = convo.classify("black one in Morocco", st)
    assert r.role == "other" and not r.new_product and r.location
    assert convo.classify("yes", st).role == "orphan_accept"
    assert "CURRENT PRODUCT" in convo.llm_line(st)


# ------------------------------------------------------------------ LLM path parity
async def test_llm_prompt_carries_the_conversation_state(fake, llm_on, monkeypatch):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, PHONE)  # rules answer (no LLM yet)
    calls = _llm_returns(monkeypatch, [{"kind": "chat", "reply": "Which phone case do you want?", "language": "en",
                                        "intent": {"product": False}}])
    await _say(fake, conv, "what colours exist?")
    system = "\n".join(m["content"] for m in calls[0] if m["role"] == "system")
    assert "CURRENT PRODUCT" in system and "phone case for pixel 9 pro" in system and "PENDING OFFER" in system
    assert "NEVER a product" in system


async def test_llm_that_researches_a_place_is_corrected(fake, llm_on, monkeypatch):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, PHONE)
    _llm_returns(monkeypatch, [{"kind": "research", "language": "en", "reply": "Looking for in morocco!",
                                "intent": {"product": True, "query": "in morocco", "currency": "EUR"}}])
    m = await _say(fake, conv, "what about Morocco then?")  # the rules intercept it; the model is never asked
    o = _offer(m)
    assert o["query"] == "phone case for pixel 9 pro" and o["location"]["country"] == "MA"
    # a place-only query from the model on a message the rules do not recognise as a place: same safety net
    m2 = await _say(fake, conv, "show me stuff you have there")
    assert "morocco" not in (m2["metadata"].get("offer") or {}).get("query", "").lower()


async def test_llm_location_in_intent_is_validated(fake, llm_on, monkeypatch):  # noqa: F811
    _llm_returns(monkeypatch, [{"kind": "research", "language": "en",
                                "reply": "A **gaming laptop** for Morocco: shall I start?",
                                "intent": {"product": True, "query": "gaming laptop", "currency": "EUR",
                                           "location": {"country": "ma", "text": "Morocco"}}}])
    m = await _say(fake, await _conv(fake), "gaming laptop in Morocco")
    o = _offer(m)
    assert o["query"] == "gaming laptop" and o["location"]["country"] == "MA"


async def test_llm_typed_yes_is_handled_before_the_model(fake, llm_on, queued, monkeypatch):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, "iphone 15 pro")
    calls = _llm_returns(monkeypatch, [RuntimeError("must not be called")])
    m = await _say(fake, conv, "yalla")
    assert m["metadata"]["type"] == "search_answer" and not calls and len(queued) == 1
