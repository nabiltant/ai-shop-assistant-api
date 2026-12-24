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
    for other in (EVGA, MSI):  # "GTX 1060" is another product than "GTX 1060 Ti": no similar products for a named model
        v = relevance.judge(other, query)
        assert not v.ok and v.tier == 0, (other, v)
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
    assert not relevance.judge("Apple iPhone 15 Plus 256GB", "iphone 15 pro").ok  # another product: no close tier
    assert not relevance.judge("Apple iPhone 14 Pro 256GB", "iphone 15 pro").ok
    assert not relevance.judge("MSI RTX 4070 Ti 12GB", "rtx 4070 super").ok


def test_query_variants_and_suggestions():
    assert relevance.query_variants("gtx 1060 ti gpu")[0] == "gtx 1060 ti"
    assert "gtx 1060ti" in relevance.query_variants("gtx 1060 ti")
    assert relevance.query_variants("gtx 1060 ti") != []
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


def test_named_model_shows_only_the_exact_product_and_says_so_when_there_is_none():
    shop = "https://www.ebay.fr/itm/"
    rows = _rank([(EVGA, shop + "1"), (STUFFED, shop + "2"), (REAL_TI, shop + "3"), (MSI, shop + "4"),
                  (SET_OF_6, shop + "5")], "gtx 1060 ti", ["Nvidia"])
    assert [r.product["title"] for r in rows] == [REAL_TI] and rows[0].tier == 1
    only_close = _rank([(EVGA, shop + "1"), (MSI, shop + "4"), (STUFFED, shop + "2")], "only gtx 1060 ti gpu")
    assert only_close == []  # no padding with similar products
    text = writer.template_answer("only gtx 1060 ti gpu", only_close, tried={"listings": 3, "stores": 1})
    assert "I couldn't find **GTX 1060 Ti**" in text and "I'd rather show nothing than a different product" in text
    assert "closest" not in text.lower() and "sticker" not in text.lower()


def test_media_item_is_dropped_by_url_in_ranking():
    rows = _rank([("American Pie Presents: Girls Power", "https://www.amazon.com/gp/video/detail/B0X/"),
                  ("Girls Hair Clips 20 pack", "https://www.amazon.com/dp/B0Y")], "girls")
    assert [r.product["title"] for r in rows] == ["Girls Hair Clips 20 pack"]


def test_nothing_matched_text_and_quick_replies():
    # a named model: the honest "not found" text, no neighbouring model suggested
    text = writer.template_answer("gtx 1060 ti", [], tried={"listings": 30, "stores": 2,
                                                              "suggestions": ["graphics card"]})
    assert "I couldn't find **GTX 1060 Ti**" in text and "30 listings from 2 trusted stores" in text
    assert "“gtx 1060”" not in text
    assert writer.no_match_quick_replies("gtx 1060 ti") == ["Search broader: graphics card", "Try another product"]
    assert relevance.suggest_queries("gtx 1060 ti") == ["graphics card"]
    # a category: concrete alternatives, as before
    text = writer.template_answer("wireless headphones", [], tried={"listings": 30, "stores": 2,
                                                                      "suggestions": ["headphones", "earbuds"]})
    assert "30 listings from 2 trusted stores" in text and "“headphones”" in text and "“earbuds”" in text
    assert writer.no_match_quick_replies("wireless headphones") == ["Find headphones"] or \
        writer.no_match_quick_replies("wireless headphones")[0].startswith("Find ")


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


# ------------------------------------------------------------------ same product only (real production failure)
KEYCHRON = "Do research about  Keychron C2 Pro 8K Wired Mechanical Keyboard"
KEYCHRON_TITLE = "Keychron C2 Pro 8K Wired Mechanical Keyboard"


def test_wrappers_are_stripped_and_the_store_query_keeps_brand_and_model():
    from app.core import product_lexicon as lex
    from app.workers import jobs

    intent = intent_mod.rule_based(KEYCHRON)
    assert intent.kind == "research" and intent.mode == "specific"
    assert intent.query == KEYCHRON_TITLE.lower()
    assert "research" not in intent.query and "about" not in intent.query
    title, what, _ = jobs._offer_parts(intent, KEYCHRON, "en", [])
    assert title == KEYCHRON_TITLE and "esearch" not in what
    q = relevance.store_query(intent.query, intent.brands, [])
    assert "keychron" in q and "c2 pro" in q and "research" not in q  # was "research c2 keyboard"
    assert lex.extract_product(KEYCHRON).brands == ["Keychron"]
    # the shortener never takes a wrapper word for the brand, even when one slips through
    assert "keychron" in relevance.shorten_query("research about keychron c2 pro 8k wired mechanical keyboard")
    assert relevance.shorten_query("keychron c2 pro 8k wired mechanical keyboard") == "keychron c2 pro 8k keyboard"


@pytest.mark.parametrize("message, product", [
    ("Do research about Keychron C2 Pro", "keychron c2 pro"),
    ("can you research on sony wh-1000xm5 please", "sony wh-1000xm5"),
    ("I want to buy Keychron Q1", "keychron q1"),
    ("what do you think of iPhone 15 Pro?", "iphone 15 pro"),
    ("what do you think about the Dyson V15", "dyson v15"),
    ("Keychron C2 Pro price in Morocco?", "keychron c2 pro"),
    ("tell me about Samsung Galaxy S24 Ultra", "samsung galaxy s24 ultra"),
    ("reviews of Logitech MX Master 3S", "logitech mx master 3s"),
    ("how much is the Flywoo Naked GoPro V2 Pro", "flywoo naked gopro v2 pro"),
    ("recherche sur Keychron K8 Pro", "keychron k8 pro"),
    ("renseigne-moi sur iPhone 15 Pro", "iphone 15 pro"),
    ("ach7al taman dyal Keychron Q1 Pro", "keychron q1 pro"),
    ("Find information about Razer BlackWidow V4", "razer blackwidow v4"),
])
def test_message_wrappers_never_end_up_in_the_product(message, product):
    from app.core import product_lexicon as lex

    ex = lex.extract_product(message)
    assert ex.verdict == "yes" and ex.phrase == product, ex
    assert lex.analyze(message).action == "research"
    i = intent_mod.rule_based(message)
    assert i.kind == "research" and i.query == product


def test_a_message_without_product_words_stays_chat():
    for m in ("hello", "how are you", "thanks a lot", "what can you do?", "do research"):
        assert intent_mod.rule_based(m).kind == "chat", m


def test_keychron_c2_pro_exact_only_variants_kept_everything_else_dropped():
    q = KEYCHRON_TITLE.lower()
    keep = ["Keychron C2 Pro QMK/VIA Wireless Mechanical Keyboard (Red Switch)",
            "Keychron C2 Pro Wired Mechanical Keyboard 8K Polling, Brown Switch, RGB",
            "Clavier mécanique Keychron C2 Pro - Layout ISO FR"]
    for t in keep:
        v = relevance.judge(t, q)
        assert v.ok and v.tier == relevance.TIER_EXACT, (t, v.reason)
    drop = ["Keychron C2 Mechanical Keyboard",  # another model
            "Keychron C1 Pro Mechanical Keyboard", "Keychron C2 Max Wireless Keyboard",
            "PrehKeyTec MC 147 Spok USB Keyboard C2A06E1I2", "Membrane Keypad Keyboard for KUKA KR C2 KCP2",
            "For KR C2 KCP2 Membrane keyboard", "Keychron C2 Pro Keycap Set", "Keycap Set for Keychron C2 Pro",
            "Keychron Q1 Pro Mechanical Keyboard", "Logitech MX Keys Wireless Keyboard",
            "Résultats de recherche pour: 'keychron c2 pro' | Electroplanet", "Search results for keychron c2 pro",
            "Suchergebnisse für keychron c2 pro", "Resultados de búsqueda: keychron", "نتائج البحث عن keychron"]
    for t in drop:
        v = relevance.judge(t, q)
        assert not v.ok and v.tier == 0, (t, v.reason)
    # the store's own search page is dropped for every mode, by title or by URL
    for url in ("https://www.electroplanet.ma/catalogsearch/result/?q=keychron", "https://shop.example/search?q=keychron",
                "https://shop.example/en/s?SearchText=keychron"):
        v = relevance.judge("Keychron C2 Pro Keyboard", q, urls=[url])
        assert not v.ok and v.junk and "search page" in v.reason, url
        assert not relevance.judge("Wireless headphones", "wireless headphones", urls=[url]).ok
    assert relevance.judge("Keychron C2 Pro Keyboard", q, urls=["https://www.amazon.com/dp/B0ABC?keywords=x&k=1"]).ok


def test_iphone_15_pro_256gb_same_product_only():
    q = "iphone 15 pro 256gb"
    assert relevance.judge("Apple iPhone 15 Pro 256GB Black Titanium", q).tier == relevance.TIER_EXACT
    v = relevance.judge("Apple iPhone 15 Pro 128GB", q)  # other capacity = labelled variant of the same product
    assert v.ok and v.tier == relevance.TIER_EXACT and "capacity" in (v.variant or "")
    for t in ("Apple iPhone 15 Pro Max 256GB", "Apple iPhone 15 256GB", "Apple iPhone 15 Plus 256GB",
              "iPhone 15 Pro Silicone Case", "Coque iPhone 15 Pro 256GB", "Apple iPhone 14 Pro 256GB",
              "Tempered Glass Screen Protector for iPhone 15 Pro"):
        assert not relevance.judge(t, q).ok, t


def test_galaxy_s24_variants_are_different_products():
    q = "samsung galaxy s24"
    assert relevance.judge("Samsung Galaxy S24 5G 256GB Onyx Black", q).ok
    for t in ("Samsung Galaxy S24+ 256GB", "Samsung Galaxy S24 Plus", "Samsung Galaxy S24 Ultra 512GB",
              "Samsung Galaxy S23 128GB"):
        assert not relevance.judge(t, q).ok, t


def test_no_exact_product_means_no_cards_and_an_honest_text():
    shop = "https://www.ebay.fr/itm/"
    rows = _rank([("Keychron C2 Mechanical Keyboard", shop + "1"), ("Keychron C1 Pro Keyboard", shop + "2"),
                  ("Logitech K380 Keyboard", shop + "3")], KEYCHRON_TITLE.lower(), ["Keychron"])
    assert rows == []
    text = writer.template_answer(KEYCHRON_TITLE.lower(), rows, tried={"listings": 3, "stores": 1})
    assert "I couldn't find **Keychron C2 Pro** in the stores available for your location" in text
    assert "I'd rather show nothing than a different product" in text and "closest" not in text.lower()
    assert writer.no_match_quick_replies(KEYCHRON_TITLE.lower()) == ["Search broader: Keychron keyboards",
                                                                     "Try another product"]


def test_one_product_with_many_offers_is_a_valid_result():
    products = [{"id": "p1", "title": "Keychron C2 Pro Wireless Mechanical Keyboard", "brand": "Keychron",
                 "rating": None, "review_count": None, "specs": {}}]
    offers = {"p1": [{"id": f"o{i}", "provider_id": f"s{i}", "price": 80.0 + i, "currency": "EUR",
                      "url": f"https://x.example/{i}", "in_stock": True, "shipping_cost": None, "delivery_eta": None}
                     for i in range(5)]}
    intent = intent_mod.set_mode(Intent(query=KEYCHRON_TITLE.lower(), brands=["Keychron"]))
    rows = ranking.rank(products, offers, {f"s{i}": {"priority": 10} for i in range(5)}, intent, "EUR")
    assert len(rows) == 1 and rows[0].offer_count == 5 and rows[0].store_count == 5 and rows[0].tier == 1


def test_broad_queries_keep_their_close_tier():
    assert relevance.judge("Men Road Running Shoes", "men running shoes").tier == relevance.TIER_EXACT
    assert relevance.judge("Sony wireless headphones WH-CH520", "wireless headphones").ok
    v = relevance.judge("Rolipo Défroisseur de Vêtements 1640W", "beautural steamer for clothes handheld garment "
                        "fabric wrinkle remover 1200w")
    assert v.ok and v.tier == relevance.TIER_CLOSE
    assert relevance.judge("Résultats de recherche pour: 'running shoes'", "men running shoes").junk


def test_wireless_in_other_languages_counts_as_wireless():
    for title in ("Casque Bluetooth sans fil", "Kabellose Kopfhorer Bluetooth", "Auriculares inalambricos"):
        assert relevance.judge(title, "wireless headphones").score == 1.0, title
    assert relevance.judge("Casque filaire avec fil", "wireless headphones").score < 1.0


def test_one_store_takes_at_most_four_cards_when_others_have_matches():
    listings = [("ebay", f"Wireless Headphones model {i}") for i in range(10)]
    listings += [(store, f"{store} headphones over ear {i}") for store in ("aliexpress", "etsy") for i in range(4)]
    products, offers = [], {}
    for i, (store, title) in enumerate(listings):
        products.append({"id": f"p{i}", "title": title, "brand": None, "rating": None, "review_count": None,
                         "specs": {}})
        offers[f"p{i}"] = [{"id": f"o{i}", "provider_id": store, "price": 100.0 + i, "currency": "EUR",
                            "url": f"https://www.{store}.com/item/{i}", "in_stock": True, "shipping_cost": None,
                            "delivery_eta": None}]
    intent = intent_mod.set_mode(Intent(query="wireless headphones"))
    providers = {s: {"priority": 10} for s in ("ebay", "aliexpress", "etsy")}
    stores = [r.best_offer["provider_id"] for r in ranking.rank(products, offers, providers, intent, "EUR")]
    assert len(stores) == 10 and stores.count("ebay") == 4
