from app.core import store_names
from tests.test_local_stores import fake  # noqa: F401,F811  (fixture)

P = [{"id": "amazon_com", "name": "Amazon.com", "country": "US"},
     {"id": "amazon_de", "name": "Amazon.de", "country": "DE"},
     {"id": "jumia_ma", "name": "Jumia Maroc", "country": "MA"},
     {"id": "ebay", "name": "eBay", "country": None},
     {"id": "avito_ma", "name": "Avito", "country": "MA"},
     {"id": "off", "name": "Offshop", "country": None, "is_enabled": False}]


def test_named_store_leaves_the_query_and_becomes_the_source():
    assert store_names.detect("hybrid book from amazon", P, "MA") == ("hybrid book", ["amazon_com"])
    assert store_names.detect("phone case on jumia please", P, "MA") == ("phone case", ["jumia_ma"])
    assert store_names.detect("chaussures sur avito seulement", P, "MA") == ("chaussures", ["avito_ma"])
    assert store_names.detect("اريد كتاب في امازون", P, "MA") == ("اريد كتاب", ["amazon_com"])


def test_several_stores_and_exact_family_member():
    assert store_names.detect("shoes from ebay and jumia", P, "MA") == ("shoes", ["ebay", "jumia_ma"])
    assert store_names.detect("laptop from amazon.de", P, "MA") == ("laptop", ["amazon_de"])


def test_a_brand_in_the_product_phrase_is_not_a_store_request():
    assert store_names.detect("amazon echo dot", P, "MA") == ("amazon echo dot", [])
    assert store_names.detect("gift from", P, "MA") == ("gift from", [])
    assert store_names.detect("hybrid book", P, "MA") == ("hybrid book", [])


async def test_search_run_only_uses_the_named_store(fake):  # noqa: F811
    from app.core.orchestrator import SearchRun
    from tests.test_local_stores import mrow

    rows = [mrow("jumia_ma", "MA", "active", "server"), mrow("ebay", "*", "active", "server", kind="global")]
    search = {"id": "s1", "user_id": "u1", "query": "hybrid book from jumia",
              "intent": {"query": "hybrid book from jumia"}}
    run = SearchRun(search, {"id": "u1", "country": "MA", "currency": "MAD"}, fake.t("providers"), None,
                    market_rows=rows)
    assert run.intent.query == "hybrid book"
    assert [p["id"] for p in run.pick_providers()] == ["jumia_ma"]
    assert run._more_providers() == []
