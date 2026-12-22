"""Conversational quality (rules + LLM agent), product photos, country-correct stores and links."""

import json

import pytest

from app.config import get_settings
from app.core import intent as intent_mod
from app.core import lang, links, regions, writer
from app.core.executors import page_images
from tests.test_pipeline import USER, _turn, fake  # noqa: F401 - fake is a fixture


async def _say(f, conv_id: str, text: str) -> dict:
    from app.workers.jobs import process_chat_turn

    await f.insert("messages", {"conversation_id": conv_id, "user_id": USER, "role": "user", "content": text})
    msg = (await f.insert("messages", {"conversation_id": conv_id, "user_id": USER, "role": "assistant",
                                       "status": "pending"}))[0]
    await process_chat_turn({}, conversation_id=conv_id, user_id=USER, message=text, assistant_message_id=msg["id"])
    return await f.select_one("messages", filters={"id": f"eq.{msg['id']}"})


# ------------------------------------------------------------------ the production transcript (rules, no LLM)
async def test_transcript_no_more_robotic_repeats(fake):  # noqa: F811
    conv = (await fake.insert("conversations", {"user_id": USER, "title": "t"}))[0]["id"]
    meta = await _say(fake, conv, "Why you repeat messages?")
    assert meta["metadata"]["type"] == "chat"
    assert "sorry" in meta["content"].lower() and "argan oil" in meta["content"].lower()

    a = await _say(fake, conv, "Argan oil")
    assert a["metadata"]["type"] == "research_offer" and a["metadata"]["state"] == "pending"
    assert a["metadata"]["offer"]["query"] == "argan oil" and "**argan oil**" in a["content"]

    b = await _say(fake, conv, "I want argan oil")
    assert b["metadata"]["type"] == "research_offer" and b["metadata"]["offer"]["query"] == "argan oil"
    assert b["content"] != a["content"]  # same product twice: a different sentence

    replies = [m["content"] for m in sorted(fake.t("messages"), key=lambda m: m["created_at"])
               if m["role"] == "assistant"]
    assert all(x != y for x, y in zip(replies, replies[1:], strict=False))
    assert not fake.t("searches")  # offers only


@pytest.mark.parametrize("text", ["Argan oil", "I want argan oil", "need a gift for my mom", "olive oil 1L",
                                  "something for dry skin", "argan oil", "huile d'argan", "hydration bladder",
                                  "je cherche de l'huile d'argan", "ich suche eine Kaffeemaschine"])
def test_noun_phrases_are_research(text):
    i = intent_mod.rule_based(text)
    assert i.kind == "research", text
    assert i.query and "want" not in i.query and "need" not in i.query


@pytest.mark.parametrize(("text", "topic"), [
    ("Why you repeat messages?", "meta"), ("why do you repeat", "meta"), ("you are not smart", "meta"),
    ("you keep sending the same message", "meta"), ("?", "confused"), ("are you a bot", "bot"),
    ("pourquoi tu répètes ?", "meta"),
])
def test_meta_messages_are_chat(text, topic):
    assert intent_mod.chat_topic(text) == topic
    assert intent_mod.rule_based(text).kind == "chat"


@pytest.mark.parametrize("text", ["I am bored", "test", "ok", "not now", "what is the capital of france",
                                  "I want to talk", "thanks for the gift", "same thing but in black"])
def test_small_talk_is_not_research(text):
    assert intent_mod.rule_based(text).kind == "chat"


async def test_fallback_never_repeats_in_a_row(fake):  # noqa: F811
    conv = (await fake.insert("conversations", {"user_id": USER, "title": "t"}))[0]["id"]
    texts = []
    for msg in ("I am bored", "I am bored", "I am bored", "I am bored", "I am bored"):
        texts.append((await _say(fake, conv, msg))["content"])
    assert all(x != y for x, y in zip(texts, texts[1:], strict=False))
    assert len(set(texts)) >= 3


def test_pick_variant_rotates():
    opts = ["a", "b", "c"]
    assert writer.pick_variant(opts, []) == "a"
    assert writer.pick_variant(opts, [{"role": "assistant", "content": "a"}]) == "b"
    hist = [{"role": "assistant", "content": x} for x in ("b", "a", "c")]
    assert writer.pick_variant(opts, hist) == "b"  # all used: the least recent


@pytest.mark.parametrize(("text", "code"), [
    ("مرحبا", "ar"), ("بغيت زيت الأركان", "ar"), ("bonjour", "fr"), ("je cherche une huile", "fr"),
    ("hallo, ich suche Kopfhörer", "de"), ("hola, quiero comprar", "es"), ("Argan oil", "en"), ("hello", "en"),
])
def test_language_detection(text, code):
    assert lang.detect(text) == code


async def test_replies_in_the_users_language(fake):  # noqa: F811
    _, ar = await _turn(fake, "مرحبا")
    assert ar["metadata"]["type"] == "chat" and lang.detect(ar["content"]) == "ar"
    _, fr = await _turn(fake, "bonjour")
    assert fr["content"].startswith("Bonjour")
    _, fr_offer = await _turn(fake, "je cherche de l'huile d'argan")
    assert fr_offer["metadata"]["type"] == "research_offer" and "recherche" in fr_offer["content"]


# ------------------------------------------------------------------ LLM agent path
@pytest.fixture
def llm_on(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "https://api.anthropic.com/v1/")
    monkeypatch.setenv("LLM_MODEL", "claude-haiku-5-5")
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _llm_returns(monkeypatch, payloads: list):
    from app.core import llm

    calls = []

    async def fake_complete(msgs, **kw):
        calls.append(msgs)
        p = payloads[min(len(calls) - 1, len(payloads) - 1)]
        if isinstance(p, Exception):
            raise p
        return p if isinstance(p, str) else json.dumps(p)

    monkeypatch.setattr(llm, "complete", fake_complete)
    return calls


async def test_agent_research_offer_uses_llm_text(fake, llm_on, monkeypatch):  # noqa: F811
    calls = _llm_returns(monkeypatch, [{
        "kind": "research", "language": "en",
        "reply": "Pure **argan oil** is great for hair and skin. Want me to compare cold-pressed options from "
                 "trusted stores on Amazon.de?",
        "intent": {"query": "argan oil", "title": "Argan oil", "category": "beauty", "budget_max": 20,
                   "currency": "EUR", "must_have": ["cold-pressed"], "brands": [], "exclude_brands": []},
        "followup": None, "quick_replies": ["Yes, research it"],
    }])
    _, msg = await _turn(fake, "I want argan oil")
    meta = msg["metadata"]
    assert meta["type"] == "research_offer" and meta["state"] == "pending"
    assert meta["offer"]["query"] == "argan oil" and meta["offer"]["budget_max"] == 20
    assert meta["offer"]["must_have"] == ["cold-pressed"] and meta["offer"]["intent"]["language"] == "en"
    assert msg["content"].startswith("Pure **argan oil**") and "amazon" not in msg["content"].lower()
    system = calls[0][1]["content"]
    assert "Germany" in system and "No research in this conversation yet" in system


async def test_agent_chat_and_fallback_to_rules(fake, llm_on, monkeypatch):  # noqa: F811
    _llm_returns(monkeypatch, [{"kind": "chat", "reply": "Sorry for repeating myself! What are you shopping for?",
                                "quick_replies": ["Argan oil", "Headphones"]}])
    _, msg = await _turn(fake, "Why you repeat messages?")
    assert msg["metadata"] == {"type": "chat", "quick_replies": ["Argan oil", "Headphones"]}
    assert msg["content"].startswith("Sorry for repeating")

    from app.core import llm

    _llm_returns(monkeypatch, [llm.LLMError("LLM 500")])
    _, msg = await _turn(fake, "Argan oil")
    assert msg["metadata"]["type"] == "research_offer" and msg["metadata"]["offer"]["query"] == "argan oil"

    _llm_returns(monkeypatch, ["not json at all"])
    _, msg = await _turn(fake, "hello")
    assert msg["content"].startswith("Hi!")


async def test_agent_answers_about_results(fake, llm_on, monkeypatch):  # noqa: F811
    from tests.test_pipeline import _search

    monkeypatch.setenv("LLM_BASE_URL", "")
    get_settings.cache_clear()
    answer = await _search(fake, "hydration bladder under 40 euro", monkeypatch)  # rules + templates
    monkeypatch.setenv("LLM_BASE_URL", "https://api.anthropic.com/v1/")
    get_settings.cache_clear()
    calls = _llm_returns(monkeypatch, [{"kind": "answer", "reply": "Go for **#1**: best value.",
                                        "followup": {"type": "track", "refs": [1]}}])
    msg = await _say(fake, answer["conversation_id"], "track the first one")
    assert msg["content"] == "Go for **#1**: best value."
    assert msg["metadata"]["type"] == "chat" and msg["metadata"]["action"]["kind"] == "track"
    assert "Ranked results" in calls[0][1]["content"]


def test_llm_body_is_portable(llm_on, monkeypatch):
    from app.core import llm

    b = llm.body([{"role": "user", "content": "hi"}], temperature=0.3, max_tokens=100)
    assert "temperature" not in b and "response_format" not in b and b["model"] == "claude-haiku-5-5"
    monkeypatch.setenv("LLM_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("LLM_MODEL", "gpt-4.1-mini")
    monkeypatch.setenv("LLM_EXTRA_BODY", '{"top_k": 5}')
    get_settings.cache_clear()
    b = llm.body([{"role": "user", "content": "hi"}], temperature=0.3, max_tokens=100)
    assert b["temperature"] == 0.3 and b["top_k"] == 5


async def test_health_shows_model_not_key(llm_on):
    from app.api.health import health

    out = await health()
    assert out["llm"] is True and out["llm_model"] == "claude-haiku-5-5" and "test-key" not in json.dumps(out)


# ------------------------------------------------------------------ photos
ALI_HTML = """<html><head>
<meta property="og:image" content="https://ae01.alicdn.com/kf/Smain.jpg_350x350.jpg">
<script>window.runParams = {"data":{"imageModule":{"imagePathList":["https://ae01.alicdn.com/kf/Smain.jpg",
"https:\\/\\/ae01.alicdn.com\\/kf\\/S2.jpg_50x50.jpg","//ae01.alicdn.com/kf/S3.png_220x220q75.png_.webp"]}}};
</script></head><body></body></html>"""

AMZ_HTML = """<html><head><meta name="twitter:image" content="https://m.media-amazon.com/images/I/71main._AC_SX300_.jpg">
</head><body><script>var data = {'colorImages': { 'initial': [{"hiRes":"https://m.media-amazon.com/images/I/71a.jpg",
"thumb":"https://m.media-amazon.com/images/I/71a._AC_US40_.jpg","large":"https://m.media-amazon.com/images/I/71a.jpg"},
{"hiRes":"https://m.media-amazon.com/images/I/81b.jpg"}]}};</script>
<img src="/icons/logo.svg"></body></html>"""

LD_HTML = """<html><head><script type="application/ld+json">
{"@context":"https://schema.org","@type":"Product","name":"Argan oil 100ml",
 "image":["/media/argan-1.jpg","https://cdn.shop.example/argan-2.jpg?w=1200"],
 "offers":{"price":"12.90"}}</script>
<link rel="image_src" href="https://cdn.shop.example/argan-1-og.jpg"></head></html>"""


def test_extract_images_aliexpress():
    imgs = page_images.extract_images(ALI_HTML, "https://www.aliexpress.com/item/1005001.html")
    assert imgs == ["https://ae01.alicdn.com/kf/Smain.jpg", "https://ae01.alicdn.com/kf/S2.jpg",
                    "https://ae01.alicdn.com/kf/S3.png"]


def test_extract_images_amazon_and_jsonld():
    imgs = page_images.extract_images(AMZ_HTML, "https://www.amazon.de/dp/B000000001")
    assert imgs == ["https://m.media-amazon.com/images/I/71main.jpg", "https://m.media-amazon.com/images/I/71a.jpg",
                    "https://m.media-amazon.com/images/I/81b.jpg"]
    imgs = page_images.extract_images(LD_HTML, "https://shop.example/p/argan")
    assert imgs == ["https://cdn.shop.example/argan-1-og.jpg", "https://shop.example/media/argan-1.jpg",
                    "https://cdn.shop.example/argan-2.jpg?w=1200"]
    assert page_images.extract_images("<html>captcha</html>", "https://x.example") == []


async def _products_without_photos(f, n: int = 3) -> list[str]:
    f.t("providers").append({"id": "aliexpress", "name": "AliExpress", "domain": "aliexpress.com", "country": None,
                             "priority": 5, "is_enabled": True})
    ids = []
    for i in range(n):
        p = (await f.insert("products", {"fingerprint": f"t:argan {i}", "title": f"Argan oil {i}",
                                         "images": []}))[0]
        await f.insert("offers", {"product_id": p["id"], "provider_id": "aliexpress", "price": 10 + i,
                                  "url": f"https://www.aliexpress.com/item/10050{i}.html"})
        ids.append(p["id"])
    return ids


def _run(f):
    from app.core.orchestrator import SearchRun

    search = {"id": "s1", "user_id": USER, "query": "argan oil", "intent": {"query": "argan oil"}}
    return SearchRun(search, {"country": "MA", "currency": "MAD"}, f.t("providers"), None)


async def test_fill_images_direct_fetch_merges_gallery(fake, monkeypatch):  # noqa: F811
    ids = await _products_without_photos(fake)
    monkeypatch.setattr(page_images, "enabled", lambda: True)
    fetched = []

    async def fake_fetch(url, **kw):
        fetched.append(url)
        return [f"https://ae01.alicdn.com/kf/{url[-11:-5]}-{k}.jpg" for k in range(20)]

    monkeypatch.setattr(page_images, "fetch_images", fake_fetch)
    run = _run(fake)
    run.product_ids = ids
    await run.fill_images(ids)
    assert len(fetched) == 3
    for p in fake.t("products"):
        assert len(p["images"]) == 12 and len(set(p["images"])) == 12  # gallery capped at 12
    assert not fake.t("agent_tasks")  # no agent tokens spent


async def test_fill_images_falls_back_to_agent_only_when_needed(fake, monkeypatch):  # noqa: F811
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "images_hermes_below", 1)  # Hermes photo search is off by default
    ids = await _products_without_photos(fake, n=8)
    monkeypatch.setattr(page_images, "enabled", lambda: True)

    async def nothing(url, **kw):
        return []

    monkeypatch.setattr(page_images, "fetch_images", nothing)
    run = _run(fake)
    run.product_ids = ids
    await run.fill_images(ids)
    tasks = fake.t("agent_tasks")
    assert len(tasks) == get_settings().images_fill_top == 6  # capped to the top 6 products
    assert all(t["task_type"] == "images" and t["executor"] == "hermes" for t in tasks)  # mock agent
    with_photos = [p for p in fake.t("products") if p["images"]]
    assert len(with_photos) == 6


async def test_progress_mentions_country_generically(fake, monkeypatch):  # noqa: F811
    from tests.test_pipeline import _search

    fake.t("profiles")[0]["country"] = "MA"
    fake.t("providers").append({"id": "aliexpress", "name": "AliExpress", "domain": "aliexpress.com",
                                "country": None, "priority": 5, "is_enabled": True})
    msg = await _search(fake, "argan oil", monkeypatch)
    provs = fake.t("searches")[0]["providers"]
    assert provs[0] == "aliexpress" and "amazon_de" in provs  # never AliExpress alone: Amazon DE is next
    progress = [v["content"] for t, v in fake.updates if t == "messages" and "Scanning" in str(v.get("content"))]
    assert progress and "in Morocco" in progress[0]
    assert "in Morocco" in msg["content"] and "aliexpress" not in msg["content"].lower()


# ------------------------------------------------------------------ regions
PROVS = [
    {"id": "amazon_de", "country": "DE"}, {"id": "amazon_fr", "country": "FR"}, {"id": "amazon_es", "country": "ES"},
    {"id": "aliexpress", "country": None}, {"id": "ebay", "country": None}, {"id": "amazon_com", "country": "US"},
    {"id": "amazon_ae", "country": "AE"}, {"id": "amazon_uk", "country": "GB"}, {"id": "cdiscount", "country": "FR"},
]


@pytest.mark.parametrize(("country", "currency", "expected"), [
    # MA: no local store -> GLOBAL (AliExpress, eBay, the .com Amazon) first, then the FR family ONLY (no ES / DE)
    ("MA", "MAD", ["aliexpress", "ebay", "amazon_com", "amazon_fr", "cdiscount"]),
    (None, "MAD", ["aliexpress", "ebay", "amazon_com", "amazon_fr", "cdiscount"]),
    ("DZ", "EUR", ["aliexpress", "ebay", "amazon_com", "amazon_fr", "cdiscount"]),
    ("TN", None, ["aliexpress", "ebay", "amazon_com", "amazon_fr", "cdiscount"]),
    ("EG", "EGP", ["aliexpress", "ebay", "amazon_com", "amazon_ae"]),
    ("DE", "EUR", ["amazon_de", "aliexpress", "ebay"]),
    ("AT", "EUR", ["amazon_de", "aliexpress", "ebay"]),
    ("BE", "EUR", ["aliexpress", "ebay", "amazon_com", "amazon_fr", "cdiscount"]),
    ("GB", "GBP", ["amazon_uk", "aliexpress", "ebay"]),
    ("SA", "SAR", ["aliexpress", "ebay", "amazon_com", "amazon_ae"]),  # Gulf: AE family = affinity
    ("JP", "JPY", ["aliexpress", "ebay", "amazon_com"]),
])
def test_region_map(country, currency, expected):
    assert [p["id"] for p in regions.pick_providers(PROVS, country, currency, 10)] == expected


def test_morocco_mixes_stores_within_the_limit():
    """AliExpress (global) must not take every slot: one store per region first, Amazon DE included."""
    provs = [{"id": "aliexpress", "country": None}, {"id": "ebay", "country": None},
             {"id": "temu", "country": None}, {"id": "amazon_de", "country": "DE"},
             {"id": "amazon_in", "country": "IN", "setup_status": "partial"}]
    ids = [p["id"] for p in regions.pick_providers(provs, "MA", "MAD", 3)]
    assert ids == ["aliexpress", "ebay", "amazon_de"] or ids[0] == "aliexpress" and "amazon_de" in ids
    assert "amazon_de" in ids and len(ids) == 3
    ids2 = [p["id"] for p in regions.pick_providers(provs, "MA", "MAD", 2)]
    assert ids2 == ["aliexpress", "amazon_de"]


FAR = [{"id": "amazon_in", "country": "IN"}, {"id": "amazon_ca", "country": "CA"},
       {"id": "amazon_com", "country": "US"}]


def test_north_africa_never_gets_far_stores_when_near_ones_exist():
    provs = [*FAR, {"id": "aliexpress", "country": None}, {"id": "amazon_fr", "country": "FR"}]
    ids = [p["id"] for p in regions.pick_providers(provs, "MA", "MAD", 10)]
    # the .com Amazon store is GLOBAL for Morocco (tier 2), amazon.fr is AFFINITY (tier 3); IN / CA never
    assert ids == ["amazon_com", "aliexpress", "amazon_fr"]
    # three near stores already: AE / GB (the last-resort tail) stay out
    provs += [{"id": "amazon_uk", "country": "GB"}, {"id": "amazon_ae", "country": "AE"}]
    ids = [p["id"] for p in regions.pick_providers(provs, "MA", "MAD", 10)]
    assert ids == ["amazon_com", "aliexpress", "amazon_fr"]
    assert not {"amazon_in", "amazon_ca"} & set(ids)


def test_north_africa_far_stores_only_as_last_resort():
    provs = [*FAR, {"id": "aliexpress", "country": None}]
    ids = [p["id"] for p in regions.pick_providers(provs, "MA", "MAD", 10)]
    assert ids == ["amazon_com", "aliexpress"]  # amazon.com is global for Morocco: two stores already
    only_far = [p["id"] for p in regions.pick_providers(FAR, "MA", "MAD", 10)]
    assert len(only_far) == 2


def test_only_one_regional_store_adds_the_rest_and_skips_blocked():
    provs = [{"id": "aliexpress", "country": None}, {"id": "amazon_de", "country": "DE"},
             {"id": "otto", "country": "DE", "setup_status": "blocked"}]
    assert [p["id"] for p in regions.pick_providers(provs, "KE", "USD", 5)] == ["aliexpress", "amazon_de"]
    assert [p["id"] for p in regions.pick_providers(provs[:1] + provs[2:], "MA", "MAD", 5)] == ["aliexpress"]


def test_store_currency_labels_offers_in_the_store_currency():
    assert regions.store_currency({"country": "DE"}) == "EUR"
    assert regions.store_currency({"country": None}) is None
    assert regions.store_currency({"country": "UK"}) == "GBP"


# ------------------------------------------------------------------ links
@pytest.mark.parametrize(("url", "country", "expected"), [
    ("https://www.amazon.de/Some-Product/dp/B0ABCDEF12?tag=x&th=1", "FR", "https://www.amazon.fr/dp/B0ABCDEF12"),
    ("https://www.amazon.de/dp/B0ABCDEF12", "MA", "https://www.amazon.fr/dp/B0ABCDEF12"),
    ("https://www.amazon.de/gp/product/B0ABCDEF12/ref=x", "US", "https://www.amazon.com/dp/B0ABCDEF12"),
    ("https://amazon.co.uk/dp/b0abcdef12", "DE", "https://www.amazon.de/dp/B0ABCDEF12"),
    ("https://www.amazon.fr/dp/B0ABCDEF12", "BR", "https://www.amazon.com.br/dp/B0ABCDEF12"),
    ("https://www.amazon.de/dp/B0ABCDEF12", "KE", "https://www.amazon.com/dp/B0ABCDEF12"),
    ("https://www.amazon.de/dp/B0ABCDEF12", None, "https://www.amazon.com/dp/B0ABCDEF12"),
    ("https://www.amazon.de/s?k=argan", "FR", "https://www.amazon.de/s?k=argan"),
    ("https://fr.aliexpress.com/item/1005006123456789.html?spm=a2g0o", "MA",
     "https://www.aliexpress.com/item/1005006123456789.html"),
    ("https://www.aliexpress.us/item/3256805.html", "US", "https://www.aliexpress.com/item/3256805.html"),
    ("https://m.aliexpress.com/item/1005006.html", "FR", "https://www.aliexpress.com/item/1005006.html"),
    ("https://www.ebay.de/itm/1234", "MA", "https://www.ebay.de/itm/1234"),
    ("https://amazon.evil.example/dp/B0ABCDEF12", "FR", "https://amazon.evil.example/dp/B0ABCDEF12"),
    ("not a url", "FR", "not a url"),
])
def test_localize_url(url, country, expected):
    assert links.localize_url(url, country) == expected


async def test_go_endpoint_uses_profile_country(fake):  # noqa: F811
    from fastapi import HTTPException

    from app.api.links import go
    from app.deps import CurrentUser

    fake.t("profiles")[0]["country"] = "MA"
    out = await go("https://www.amazon.de/dp/B0ABCDEF12", user=CurrentUser(id=USER))
    assert out == {"url": "https://www.amazon.fr/dp/B0ABCDEF12", "country": "MA"}
    fake.t("profiles")[0]["country"] = None  # no country: the currency decides (EUR -> DE)
    out = await go("https://www.amazon.fr/dp/B0ABCDEF12", user=CurrentUser(id=USER))
    assert out["url"] == "https://www.amazon.de/dp/B0ABCDEF12"
    with pytest.raises(HTTPException):
        await go("javascript:alert(1)", user=CurrentUser(id=USER))
