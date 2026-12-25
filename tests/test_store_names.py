import pytest

from app.core import convo, store_names
from tests.test_local_stores import fake  # noqa: F401,F811  (fixture)

P = [{"id": "amazon_com", "name": "Amazon.com", "country": "US", "domain": "amazon.com"},
     {"id": "amazon_de", "name": "Amazon.de", "country": "DE", "domain": "amazon.de"},
     {"id": "jumia_ma", "name": "Jumia Maroc", "country": "MA", "domain": "jumia.ma"},
     {"id": "ebay", "name": "eBay", "country": None, "domain": "ebay.com"},
     {"id": "avito_ma", "name": "Avito", "country": "MA", "domain": "avito.ma"},
     {"id": "google_shopping", "name": "Google Shopping", "country": None, "domain": "google.com"},
     {"id": "off", "name": "Offshop", "country": None, "is_enabled": False}]


@pytest.mark.parametrize("text, rest, stores", [
    ("the phone with the best camera in Amazon", "the phone with the best camera", ["Amazon"]),
    ("hybrid book from amazon", "hybrid book", ["Amazon"]),
    ("phone case on jumia please", "phone case", ["Jumia"]),
    ("best phone on amazon with a good camera", "best phone with a good camera", ["Amazon"]),
    ("iphone 15 from amazon under 500", "iphone 15 under 500", ["Amazon"]),
    ("search amazon for wireless headphones", "for wireless headphones", ["Amazon"]),
    ("shoes, amazon only", "shoes", ["Amazon"]),
    ("shoes from ebay and jumia", "shoes", ["eBay", "Jumia"]),
    ("laptop from amazon.de", "laptop", ["Amazon.de"]),
    ("laptop on the Amazon website", "laptop", ["Amazon"]),
    ("chaussures sur avito seulement", "chaussures", ["Avito"]),
    ("un téléphone sur amazon à moins de 300 euros", "un téléphone à moins de 300 euros", ["Amazon"]),
    ("اريد كتاب في امازون", "اريد كتاب", ["Amazon"]),
    ("هاتف من أمازون بأقل من 500", "هاتف بأقل من 500", ["Amazon"]),
    ("bghit telephone f amazon", "bghit telephone", ["Amazon"]),
    # stores that are not on our list
    ("a tv from Best Buy", "a tv", ["Best Buy"]),
    ("a tv from bestbuy under 500", "a tv under 500", ["Best Buy"]),
    ("headphones on noon.com", "headphones", ["Noon"]),
    ("headphones on noon", "headphones", ["Noon"]),
    ("a lamp from walmart", "a lamp", ["Walmart"]),
    ("a lamp from foobar.com", "a lamp", ["foobar.com"]),
    ("a lamp on subito.it", "a lamp", ["Subito"]),
    ("a lamp on the lamps4you website", "a lamp", ["lamps4you"]),
    ("a cheap phone on the Kilishop website", "a cheap phone", ["Kilishop"]),
    ("iphone 15 jumia", "iphone 15", ["Jumia"]),
    ("the best camera phone Amazon?", "the best camera phone", ["Amazon"]),
    ("find me on amazon the phone with the best camera", "find me the phone with the best camera", ["Amazon"]),
    ("get me from amazon the best phone", "get me the best phone", ["Amazon"]),
    ("on amazon what is the best camera phone", "what is the best camera phone", ["Amazon"]),
    ("i want the best camera phone, amazon", "i want the best camera phone", ["Amazon"]),
    ("amazon phone with the best camera", "phone with the best camera", ["Amazon"]),
    ("trouve moi sur amazon le meilleur téléphone", "trouve moi le meilleur téléphone", ["Amazon"]),
    ("a phone on the Amazon app", "a phone", ["Amazon"]),
])
def test_named_store(text, rest, stores):
    ask = store_names.read(text, P)
    assert (ask.text, ask.stores, ask.clear, ask.alone) == (rest, stores, False, False)


@pytest.mark.parametrize("text", [
    "amazon echo dot", "a case for amazon fire tablet", "alexa skills on amazon echo", "gift from", "hybrid book",
    "made in china", "a phone made in Germany", "case for iphone on sale", "a phone from Google", "shoes from Nike",
    "a charger that works on Android", "a jacket from Morocco", "delivery at noon", "jumia bag", "the next phone",
    "a phone from a good shop", "a phone from a local store", "Best Phone On Sale", "a laptop on Black Friday",
    "I want the best phone.It must be fast", "a phone cheaper than on amazon", "a phone but not from amazon",
    "I saw it on amazon, find it cheaper", "is this good https://www.amazon.com/dp/B0123", "boots in black",
    "running boots from leather", "gift for a birthday from me", "a bag from Louis Vuitton", "a car from Toyota",
    "a speaker that works with amazon", "I love amazon", "robe de zara rouge", "a cable from Amazon Basics",
    "amazon fire stick", "amazon tablet", "a hoodie from Stranger Things", "a phone that works on Verizon",
    "lego set from Star Wars", "something on Netflix", "a watch from Daniel Wellington", "something from Camelbak",
    "tent for camping in the Amazon", "a backpack I can carry everywhere", "a bag I can use anywhere",
    "something I can find anywhere", "sac à porter partout", "a tent for any site",
])
def test_not_a_store_request(text):
    ask = store_names.read(text, P)
    assert ask.stores == [] and ask.text == text and not ask.clear


@pytest.mark.parametrize("text", ["only on amazon", "Only from Amazon please", "search on amazon", "what about amazon?",
                                  "can you search amazon", "amazon only", "yes but only on amazon", "sur amazon svp",
                                  "فقط على أمازون", "show me results from amazon"])
def test_message_that_is_only_about_the_store(text):
    ask = store_names.read(text, P)
    assert ask.stores == ["Amazon"] and ask.alone


def test_bare_store_name_needs_a_product_to_be_about():
    assert store_names.read("Amazon", P).stores == []
    assert store_names.read("Amazon", P, bare=True) == store_names.Ask("", ["Amazon"], alone=True)


@pytest.mark.parametrize("text", ["search all stores", "Search in all stores", "any store is fine", "other stores",
                                  "chercher dans toutes les boutiques", "cherche partout", "search everywhere",
                                  "ابحث في كل المتاجر",
                                  "qelleb f ga3 les stores", "amazon or any other store"])
def test_all_stores_clears_the_limit(text):
    ask = store_names.read(text, P)
    assert ask.clear and ask.stores == []


@pytest.mark.parametrize("label", convo.ALL_STORES_QUICK.values())
def test_every_all_stores_button_works(label):
    ask = store_names.read(label, P)
    assert ask.clear and ask.alone and ask.stores == []


def test_resolve():
    assert store_names.resolve(["Amazon", "Jumia", "Best Buy"], P, "MA") == (
        ["amazon_com", "jumia_ma", "bestbuy"], [])  # Best Buy: from the catalog (world_stores.py)
    assert store_names.resolve(["Amazon"], P, "DE") == (["amazon_de"], [])
    assert store_names.resolve(["Amazon.de"], P, "MA") == (["amazon_de"], [])
    assert store_names.resolve(["Offshop"], P, "MA") == ([], ["Offshop"])
    for text in ("x on jumia.ma", "x on amazon.com", "x on Google Shopping", "x on ebay", "x on avito"):  # round trip
        assert store_names.resolve(store_names.read(text, P).stores, P, "MA")[1] == [], text


async def test_search_run_only_uses_the_named_store(fake):  # noqa: F811
    from app.core.orchestrator import SearchRun
    from tests.test_local_stores import mrow

    rows = [mrow("jumia_ma", "MA", "active", "server"), mrow("ebay", "*", "active", "server", kind="global")]
    profile = {"id": "u1", "country": "MA", "currency": "MAD"}

    def run(query, **intent):
        search = {"id": "s1", "user_id": "u1", "query": query, "intent": {"query": query, **intent}}
        return SearchRun(search, profile, fake.t("providers"), None, market_rows=rows)

    for r in (run("hybrid book from jumia"), run("hybrid book", stores=["Jumia"])):
        assert r.intent.query == "hybrid book"
        assert [p["id"] for p in r.pick_providers()] == ["jumia_ma"]
        assert r._more_providers() == []
    unknown = run("hybrid book", stores=["Offshop"])
    assert unknown.pick_providers() == [] and unknown._more_providers() == []
    # words read from a photo never choose the store
    assert run("hybrid book from jumia", shop_text=True).stores == []
