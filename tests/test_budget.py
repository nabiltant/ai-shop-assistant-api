"""Price limits: "under" is a maximum, "over" a minimum, and every text says it the same way."""
import pytest

from app.core import budget, followup, local_query, ranking, world_core, writer
from app.core import intent as intent_mod
from app.core.context import ConversationContext, ResultItem
from app.core.schemas import Intent
from app.workers import jobs


@pytest.mark.parametrize("text,low,high,rest", [
    ("gaming pc over $500", 500, None, "gaming pc"),
    ("gaming pc above 500 dollars", 500, None, "gaming pc"),
    ("gaming pc more than 500$", 500, None, "gaming pc"),
    ("gaming pc at least 500 usd", 500, None, "gaming pc"),
    ("gaming pc from 500 to 900", 500, 900, "gaming pc"),
    ("gaming pc between $500 and $900", 500, 900, "gaming pc"),
    ("gaming pc under $290", None, 290, "gaming pc"),
    ("gaming pc no more than $290", None, 290, "gaming pc"),
    ("gaming pc up to 290$", None, 290, "gaming pc"),
    ("pc gamer plus de 5000 dh", 5000, None, "pc gamer"),
    ("pc gamer moins de 5000 dh", None, 5000, "pc gamer"),
    ("pc gamer entre 500 et 900 euros", 500, 900, "pc gamer"),
    ("pc gamer más de 500 euros", 500, None, "pc gamer"),
    ("gaming pc über 500 euro", 500, None, "gaming pc"),
])
def test_direction(text, low, high, rest):
    assert intent_mod._limits(text)[:2] == (low, high)
    assert " ".join(intent_mod._strip_budget(text).split()) == rest


@pytest.mark.parametrize("text", ["phone from samsung", "iphone 15", "24 to 27 inch monitor", "tv over 50 inch",
                                  "ssd at least 500 gb", "laptop with more than 16gb ram"])
def test_sizes_are_not_prices(text):
    assert intent_mod._limits(text)[:2] == (None, None)


def test_arabic():
    assert intent_mod._limits("حاسوب أكثر من 500 دولار")[:2] == (500, None)
    assert intent_mod._limits("حاسوب أقل من 500 دولار")[:2] == (None, 500)


def test_texts_say_the_right_direction():
    def offer(**k):
        return writer.research_offer(Intent(query="gaming pc", currency="USD", **k), "en")

    text, meta = offer(budget_min=500)
    assert "over $500" in text and "under" not in text and meta["offer"]["budget_min"] == 500
    text, meta = offer(budget_max=290)
    assert "under $290" in text and "up to" not in text and meta["offer"]["budget_max"] == 290
    assert "between $500 and $900" in offer(budget_min=500, budget_max=900)[0]
    refined = Intent(query="gaming pc", currency="USD", budget_min=500)
    assert "over **$500**" in followup.refine_text(refined, "gaming pc")


def test_merge_through_follow_ups():
    assert budget.merge((500, None), (None, 900)) == (500, 900)
    assert budget.merge((None, 290), (500, None)) == (500, None)
    assert budget.merge((500, None), (None, 300)) == (None, 300)


def test_the_users_words_win_over_the_model():
    i = Intent(query="gaming pc", currency="USD", budget_max=500)
    assert jobs._fix_limits(i, "gaming pc over $500") and (i.budget_min, i.budget_max) == (500, None)
    i = Intent(query="gaming pc", currency="USD", budget_max=290)
    assert not jobs._fix_limits(i, "gaming pc under $290") and i.budget_max == 290


def _rank(prices, **limits):
    names = {"a": "Asus Alpha", "b": "Dell Bravo", "c": "Lenovo Cobra", "d": "Acer Delta"}
    products = [{"id": k, "title": f"Gaming PC {names[k]}"} for k in prices]
    offers = {k: [{"id": k, "product_id": k, "provider_id": shop, "price": p, "currency": "USD"}]
              for k, (shop, p) in prices.items()}
    shops = {"ebay": {"id": "ebay", "name": "eBay", "country": "US", "kind": "marketplace"},
             "ultrapc_ma": {"id": "ultrapc_ma", "name": "UltraPC", "country": "MA", "kind": "store"}}
    rows = ranking.rank(products, offers, shops, Intent(query="gaming pc", currency="USD", **limits), "USD", "MA")
    return [r.product["id"] for r in rows]


def test_results_keep_the_limits_and_local_shops_lead():
    prices = {"a": ("ebay", 250), "b": ("ebay", 600), "c": ("ultrapc_ma", 800), "d": ("ebay", 1200)}
    assert _rank(prices)[0] == "c"
    assert _rank(prices, budget_min=500, budget_max=900) == ["c", "b"]
    assert _rank(prices, budget_max=290) == ["a"]


def test_local_shops_survive_bad_counts():
    def shop(i, host):
        return {"id": i, "name": i, "country": "MA", "is_enabled": True, "kind": "store", "website_url": f"https://{host}",
                "search_url_template": f"https://{host}/recherche?s={{query}}"}

    def row(i, ok, bad, err=None):
        return {"provider_id": i, "country": "MA", "kind": "local", "device_ok_count": ok, "device_fail_count": bad,
                "last_error": err}
    shops = [shop("ultrapc_ma", "www.ultrapc.ma"), shop("jumia_ma", "www.jumia.ma"), shop("dead_ma", "www.dead.ma")]
    rows = [row("ultrapc_ma", 3, 11), row("jumia_ma", 4, 25), row("dead_ma", 0, 5, "name_not_resolved")]
    got = [p["id"] for p, _ in world_core.local_shops(shops, rows, {"MA"}, None)]
    assert sorted(got) == ["jumia_ma", "ultrapc_ma"]


def test_gaming_pc_is_not_a_laptop():
    assert local_query.localize("gaming pc", "fr") == "pc gamer"


def test_cheaper_is_a_bit_under_the_cheapest_shown():
    rows = [ResultItem(rank=i, product_id=str(i), title="PC", price=p, currency="USD", user_currency="USD")
            for i, p in enumerate((874.0, 990.0, 1300.0), 1)]
    ctx = ConversationContext(search={"id": "s1", "query": "gaming pc"}, results=rows)
    assert 750 <= followup.cheaper_budget(ctx, Intent(query="gaming pc", currency="USD")) < 874


def test_no_result_in_the_price_range_says_so():
    text = writer.no_match_text("gaming pc", {"off_budget": {"limits": " under $290",
                                                             "nearest": "the cheapest one costs $874"}})
    assert "none under $290" in text and "$874" in text
