"""Relevance gate v2: junk / media filter, exact vs close tiers, clean store queries (real failures from the phone)."""

import pytest

from app.core import device_fetch, ranking, relevance, writer
from app.core import intent as intent_mod
from app.core.schemas import Intent

STUFFED = "Nvidia GEFORCE GTX 1650 1060 1080 1080 ti 1070 1660 super Sticker Decal QTY 1"
DISC = "EVGA Nvidia Driver Installation Disc GTX 1080 Ti 1070 1060 1050 Series Untested"
EXTENDER = "New 1060 1070 1080 TI GTX NVIDIA Video Graphics Card Extender Latch Bracket"
SET_OF_6 = "Set of 6 Nvidia GeForce GTX Graphics Cards 1060 1050 Ti 660 650 Ti 570 Untested"
EVGA = "EVGA GeForce GTX 1060 GAMING 6GB"
MSI = "MSI GeForce GTX 1060 6G OCV1 Graphics Card"
ASUS_1050 = "Asus GTX 1050 Ti 4GB"
REAL_TI = "ZOTAC GeForce GTX 1060 Ti 6GB"


@pytest.mark.parametrize("query", ["gtx 1060 ti", "only gtx 1060 ti gpu", "i want only GTX 1060 Ti GPU"])
def test_gtx_1060_ti_gate(query):
    for junk in (STUFFED, DISC, EXTENDER, SET_OF_6, ASUS_1050):
        assert not relevance.judge(junk, query).ok, junk
    for close in (EVGA, MSI):
        v = relevance.judge(close, query)
        assert v.ok and v.close and v.tier == relevance.TIER_CLOSE, (close, v)
    v = relevance.judge(REAL_TI, query)
    assert v.ok and v.tier == relevance.TIER_EXACT and not v.close
    assert relevance.judge("Gigabyte GTX 1060ti OC 6GB", query).tier == relevance.TIER_EXACT  # glued spelling


def test_only_is_never_a_core_term_and_same_gate_result():
    assert "only" not in [t for t, _ in relevance.core_terms("only gtx 1060 ti gpu")]
    for title in (EVGA, MSI, REAL_TI, ASUS_1050, STUFFED):
        a, b = relevance.judge(title, "gtx 1060 ti"), relevance.judge(title, "only gtx 1060 ti gpu")
        assert (a.ok, a.tier) == (b.ok, b.tier), title


def test_store_query_has_no_filler_and_no_inferred_brand():
    q = relevance.store_query("only gtx 1060 ti gpu", ["Nvidia"], [], "MA")
    assert q == "gtx 1060 ti gpu" and "only" not in q.split() and "nvidia" not in q.lower()
    assert relevance.store_query("Facia Logan in Morocco", [], []) == "facia logan"
    assert relevance.clean_search_text("i want only the latest gtx 1060 ti please") == "gtx 1060 ti"
    assert relevance.clean_search_text("vitamin a") == "vitamin a"
    assert relevance.clean_search_text("new balance 574") == "new balance 574"
    # a category search keeps its refinements (brand from a follow-up)
    assert relevance.store_query("wireless headphones", ["Sony"], []) == "Sony wireless headphones"


def test_typed_brand_only_counts_for_relevance():
    assert relevance.typed_brands("gtx 1060 ti", ["Nvidia"]) == []
    assert relevance.typed_brands("nvidia gtx 1060", ["Nvidia"]) == ["Nvidia"]
    # an inferred brand must not drop an EVGA card
    v = relevance.judge(EVGA, "gtx 1060 ti", brands=["Nvidia"], product_brand="EVGA")
    assert v.brand_mismatch  # judge itself honours the brands it is given...
    intent = Intent(query="gtx 1060 ti", brands=["Nvidia"])
    assert ranking.judge_brands(intent) == []  # ...ranking only passes the typed ones


def test_media_by_url_and_title():
    girls = "American Pie Presents: Girls Power"
    url = "https://www.amazon.com/gp/video/detail/B0ABCDEF/ref=atv_dp"
    v = relevance.judge(girls, "girls", urls=[url])
    assert not v.ok and v.media
    assert relevance.judge("Girls Hair Clips Set", "girls", urls=["https://www.amazon.com/dp/B000000001"]).ok
    for title in ("Breaking Bad Season 2 (Prime Video)", "Dune [Blu-ray]", "The Matrix DVD",
                  "Harry Potter Kindle Edition", "Hans Zimmer Inception Soundtrack",
                  "Stranger Things S01E03 Rent or Buy"):
        assert not relevance.judge(title, "girls").ok, title
    # hardware that mentions the format is fine, and the query opt-out works
    assert relevance.judge("Sony DVD Player with HDMI", "dvd player").ok
    assert relevance.judge("LG Blu-ray Disc Player", "disc player").ok
    assert relevance.judge("The Matrix DVD", "matrix dvd").ok
    assert relevance.judge("Sony TV 55 inch", "tv", urls=["https://www.amazon.com/dp/B0TV"]).ok
    assert relevance.is_media_url("https://www.primevideo.com/detail/0X") and not relevance.is_media_url(None)
    assert device_fetch.clean_item({"title": "Some movie", "url": url, "price": 3.0, "currency": "USD"},
                                   base="https://www.amazon.com/s?k=girls", allowed_host="amazon.com",
                                   page_currency="USD") is None


@pytest.mark.parametrize("title", [
    "Nvidia GTX 1060 Sticker Decal", "GTX 1060 Fan Only", "Thermal Pad 1060 Heatsink Cooling", "Autocollant GTX 1060",
    "GTX 1060 6GB Untested For Parts", "GTX 1060 Backplate Bracket", "Lot of 5 Video Cards GTX 1060",
])
def test_junk_listings_are_dropped_for_a_named_model(title):
    assert not relevance.judge(title, "gtx 1060").ok, title


def test_junk_opt_out_and_legit_titles():
    assert relevance.judge("GTX 1060 Sticker Decal", "gtx 1060 sticker").ok
    assert relevance.judge("Samsung Galaxy S23 Ultra 256GB with charger cable", "samsung galaxy s23 ultra 256gb").ok
    assert relevance.judge("Dell 27 inch monitor 1920 x 1080 144Hz 1ms", "dell 27 monitor").ok
    assert not relevance.judge("Thermal paste 4g", "thermal paste").junk
    assert relevance.stuffed_models("Ryzen 5 5600X 6-Core 3.7 GHz 16GB 3200 MHz 512GB") == 0


def test_variant_logic():
    assert relevance.query_variants_needed("gtx 1060 ti") == [("1060", "ti")]
    assert relevance.query_variants_needed("rtx 4070ti") == [("4070", "ti")]
    # iPhone 15 Plus is close, not exact, for "iphone 15 pro"
    assert relevance.judge("Apple iPhone 15 Pro 256GB", "iphone 15 pro").tier == relevance.TIER_EXACT
    assert relevance.judge("Apple iPhone 15 Plus 256GB", "iphone 15 pro").tier == relevance.TIER_CLOSE
    assert not relevance.judge("Apple iPhone 14 Pro 256GB", "iphone 15 pro").ok
    assert relevance.judge("MSI RTX 4070 Ti 12GB", "rtx 4070 super").tier == relevance.TIER_CLOSE


def test_query_variants_and_suggestions():
    assert relevance.query_variants("gtx 1060 ti gpu")[0] == "gtx 1060 ti"
    assert "gtx 1060ti" in relevance.query_variants("gtx 1060 ti")
    assert relevance.query_variants("gtx 1060 ti") != []
    assert relevance.suggest_queries("gtx 1060 ti") == ["gtx 1060", "graphics card"]
    assert relevance.query_label("gtx 1060 ti") == "GTX 1060 Ti"


# ------------------------------------------------------------------ ranking + writer
def _rank(titles, query, brands=None):
    products, offers = [], {}
    for i, (title, url) in enumerate(titles):
        pid = f"p{i}"
        products.append({"id": pid, "title": title, "brand": None, "rating": None, "review_count": None,
                         "specs": {}})
        offers[pid] = [{"id": f"o{i}", "provider_id": "ebay", "price": 100.0 + i, "currency": "EUR", "url": url,
                        "in_stock": True, "shipping_cost": None, "delivery_eta": None}]
    intent = intent_mod.set_mode(Intent(query=query, brands=brands or []))
    return ranking.rank(products, offers, {"ebay": {"priority": 10}}, intent, "EUR")


def test_exact_ranks_before_close_and_text_says_closest():
    shop = "https://www.ebay.fr/itm/"
    rows = _rank([(EVGA, shop + "1"), (STUFFED, shop + "2"), (REAL_TI, shop + "3"), (MSI, shop + "4"),
                  (SET_OF_6, shop + "5")], "gtx 1060 ti", ["Nvidia"])
    assert [r.product["title"] for r in rows][0] == REAL_TI and rows[0].tier == 1
    assert {r.product["title"] for r in rows} == {REAL_TI, EVGA, MSI} and all(r.tier == 2 for r in rows[1:])
    only_close = _rank([(EVGA, shop + "1"), (MSI, shop + "4"), (STUFFED, shop + "2")], "only gtx 1060 ti gpu")
    assert len(only_close) == 2
    text = writer.template_answer("only gtx 1060 ti gpu", only_close)
    assert "couldn't find an exact **GTX 1060 Ti**" in text and "closest matches" in text
    assert "2 products" in text and "1 trusted store" in text
    assert "sticker" not in text.lower()


def test_media_item_is_dropped_by_url_in_ranking():
    rows = _rank([("American Pie Presents: Girls Power", "https://www.amazon.com/gp/video/detail/B0X/"),
                  ("Girls Hair Clips 20 pack", "https://www.amazon.com/dp/B0Y")], "girls")
    assert [r.product["title"] for r in rows] == ["Girls Hair Clips 20 pack"]


def test_nothing_matched_text_and_quick_replies():
    text = writer.template_answer("gtx 1060 ti", [], tried={"listings": 30, "stores": 2,
                                                              "suggestions": ["gtx 1060", "graphics card"]})
    assert "30 listings from 2 trusted stores" in text and "“gtx 1060”" in text and "“graphics card”" in text
    assert writer.no_match_quick_replies("gtx 1060 ti") == ["Find gtx 1060", "Find graphics card"]


def test_broad_results_spread_over_stores():
    products, offers = [], {}
    for i in range(12):
        pid, store = f"p{i}", "ebay" if i < 8 else "amazon_de"
        products.append({"id": pid, "title": f"Wireless headphones model {i}", "brand": None, "rating": 4.5,
                         "review_count": 100, "specs": {}})
        offers[pid] = [{"id": f"o{i}", "provider_id": store, "price": 50.0, "currency": "EUR",
                        "url": f"https://x.example/{i}", "in_stock": True, "shipping_cost": None,
                        "delivery_eta": None}]
    rows = ranking.rank(products, offers, {"ebay": {"priority": 10}, "amazon_de": {"priority": 10}},
                        intent_mod.set_mode(Intent(query="wireless headphones")), "EUR")
    assert len(rows) == 10
    stores = [r.best_offer["provider_id"] for r in rows]
    assert stores.count("amazon_de") == 4  # all four of the second store made the top 10
