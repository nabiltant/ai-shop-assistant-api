"""Problems found by the chat audit of 28/12/2026."""

import pytest

from app.core import dialogue, followup, suggest
from app.core.context import ConversationContext, ResultItem
from app.core.schemas import Intent
from tests.test_assistant import _say
from tests.test_pipeline import USER, _search, fake  # noqa: F401


@pytest.mark.parametrize("text, english", [
    ("chno a7sen wahed?", "which is best?"), ("achmen howa hsen", "which is best?"), ("أيهم أفضل؟", "which is best?"),
    ("lequel est le meilleur ?", "which is best?"), ("bghit rkhes", "cheaper"), ("moins cher", "cheaper"),
    ("أرخص", "cheaper"), ("Rkhes", "cheaper"), ("قارن", "compare top 2"),
    ("bghit chi telephone rkhes", "bghit chi telephone rkhes"),  # a new product is left alone
])
def test_follow_ups_in_other_languages(text, english):
    assert followup.in_english(text) == english


def test_translated_cheaper_buttons_are_understood():
    assert {followup.in_english(x) for x in suggest.CHEAPER.values()} - {"Cheaper options"} == {"cheaper"}


async def test_darija_question_about_results_is_not_a_new_product(fake, monkeypatch):  # noqa: F811
    answer = await _search(fake, "wireless headphones", monkeypatch)
    m = await _say(fake, answer["conversation_id"], "chno a7sen wahed?")
    assert m["metadata"]["type"] == "chat" and "a7sen" not in m["content"].lower()


def test_one_just_search_button_and_few_choices():
    options = [{"label": f"Option {n}", "query": "iphone"} for n in range(8)]
    _, quick = dialogue.clarify_from_llm({"term": "iphone", "question": "Which?",
                                          "options": [{"label": "Just search"}, *options]})
    assert quick.count("Just search") == 1 and len(quick) == dialogue.MAX_OPTIONS + 1


def test_most_reviews_is_not_best_rated():
    ctx = ConversationContext(search_intent=Intent(query="headphones"), results=[
        ResultItem(rank=1, product_id="a", title="Small", price=5, currency="EUR", rating=4.9, review_count=10),
        ResultItem(rank=2, product_id="b", title="Big", price=9, currency="EUR", rating=4.2, review_count=9000)])
    for text in ("which has more reviews?", "which has the most reviews?"):
        content, _ = followup.answer(followup.detect(text, ctx), ctx, "EUR")
        assert content.startswith("**Big** has the most reviews: 9,000"), content
