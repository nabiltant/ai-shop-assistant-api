"""Small talk + user memory (rules and LLM prompt), photos for every result, MA store mix."""


import pytest

from app.core import smalltalk
from app.core.executors import page_images
from tests.test_assistant import _llm_returns, _products_without_photos, _run, llm_on  # noqa: F401
from tests.test_followup import _say
from tests.test_pipeline import USER, fake  # noqa: F401 - fake is a fixture


# ------------------------------------------------------------------ extraction
@pytest.mark.parametrize(("text", "name"), [
    ("My name is nabil", "Nabil"), ("my name is nabil and you?", "Nabil"), ("I'm Nabil", "Nabil"),
    ("i am nabil", "Nabil"), ("call me Nabil", "Nabil"), ("Je m'appelle Sara", "Sara"), ("ana Nabil", "Nabil"),
    ("smiti Nabil", "Nabil"), ("Ich heiße Jonas", "Jonas"), ("me llamo Carlos", "Carlos"), ("اسمي نبيل", "نبيل"),
    ("hello, my name is Nabil Amrani", "Nabil Amrani"),
    ("i'm looking for a laptop", None), ("I am bored", None), ("i'm happy", None), ("ana bghit chi telephone", None),
    ("i'm searching for shoes", None), ("what is your name", None), ("my name", None),
])
def test_extract_name(text, name):
    assert smalltalk.extract_name(text) == name


def test_extract_facts_and_merge():
    f = smalltalk.extract_facts("I'm Nabil, I live in Morocco and I love argan oil.")
    assert f == {"name": "Nabil", "country": "Morocco", "likes": ["argan oil"]}
    m = smalltalk.merge_memory({"name": "Old", "likes": ["tea"]}, f)
    assert m["name"] == "Nabil" and m["likes"] == ["argan oil", "tea"] and m["country"] == "Morocco"
    hist = [{"role": "user", "content": "my name is Sara"}, {"role": "assistant", "content": "Hi"}]
    assert smalltalk.known_facts({}, hist)["name"] == "Sara"
    assert smalltalk.known_facts({"name": "Nabil"}, hist)["name"] == "Nabil"  # stored memory wins


# ------------------------------------------------------------------ the production transcript (no LLM)
async def test_transcript_converses_remembers_and_steers(fake):  # noqa: F811
    conv = (await fake.insert("conversations", {"user_id": USER, "title": "t"}))[0]["id"]
    hello = await _say(fake, conv, "Hello bro")
    assert hello["content"] == "Hi! I'm your AI Shop Assistant. What product are you looking for today?"

    a = await _say(fake, conv, "My name is nabil and you?")
    assert a["metadata"]["type"] == "chat" and a["metadata"]["quick_replies"]
    assert a["content"].startswith("Nice to meet you, Nabil!") and "AI Shop Assistant" in a["content"]
    assert a["content"].endswith("?") and "catch that" not in a["content"]

    b = await _say(fake, conv, "My name is nabil")
    assert b["content"] != a["content"]
    assert b["content"] == "Nice to meet you, Nabil! What product are you looking for today?" or \
        b["content"].startswith("Great to meet you, Nabil!")
    assert "not sure I understood" not in b["content"]

    c = await _say(fake, conv, "what is my name?")
    assert c["content"].startswith("Your name is Nabil.") and c["content"].endswith("?")

    d = await _say(fake, conv, "how are you")
    assert d["content"].endswith("?") and "Nabil" not in d["content"].split(".")[0] or d["content"].endswith("?")

    texts = [m["content"] for m in sorted(fake.t("messages"), key=lambda m: m["created_at"])
             if m["role"] == "assistant"]
    assert all(x != y for x, y in zip(texts, texts[1:], strict=False))
    assert not fake.t("searches")


async def test_exact_examples_in_a_fresh_conversation(fake):  # noqa: F811
    conv = (await fake.insert("conversations", {"user_id": USER, "title": "t"}))[0]["id"]
    m = await _say(fake, conv, "my name is Nabil")
    assert m["content"] == "Nice to meet you, Nabil! What product are you looking for today?"
    m = await _say(fake, conv, "what is my name?")
    assert m["content"] == "Your name is Nabil. What can I help you find?"
    # saved in profiles.memory (tolerated when the column is missing: the history still answers)
    assert fake.t("profiles")[0].get("memory", {}).get("name") == "Nabil"


async def test_recall_from_profile_memory_in_a_new_conversation(fake):  # noqa: F811
    fake.t("profiles")[0]["memory"] = {"name": "Nabil"}
    conv = (await fake.insert("conversations", {"user_id": USER, "title": "new"}))[0]["id"]
    m = await _say(fake, conv, "do you know my name?")
    assert "Nabil" in m["content"] and m["content"].endswith("?")
    hi = await _say(fake, conv, "hello")
    assert "Nabil" in hi["content"] and hi["content"].endswith("?")  # name known: personal greeting


async def test_recall_unknown_name_asks_gently(fake):  # noqa: F811
    conv = (await fake.insert("conversations", {"user_id": USER, "title": "t"}))[0]["id"]
    m = await _say(fake, conv, "what's my name")
    assert "told me your name" in m["content"] and m["content"].endswith("?")


async def test_memory_save_failure_is_tolerated(fake, monkeypatch):  # noqa: F811
    async def boom(*a, **k):
        raise RuntimeError('column "memory" of relation "profiles" does not exist')

    from app.db import postgrest, repo

    real = postgrest.db.update
    monkeypatch.setattr(repo, "_memory_retry_at", 0.0)

    async def update(table, values, filters, **kw):
        if table == "profiles":
            await boom()
        return await real(table, values, filters, **kw)

    monkeypatch.setattr(postgrest.db, "update", update)
    conv = (await fake.insert("conversations", {"user_id": USER, "title": "t"}))[0]["id"]
    await _say(fake, conv, "my name is Nabil")
    m = await _say(fake, conv, "what is my name?")  # history fallback
    assert m["content"].startswith("Your name is Nabil.")
    monkeypatch.setattr(repo, "_memory_retry_at", 0.0)


@pytest.mark.parametrize(("text", "needle"), [
    ("how are you", None), ("thanks bro", None), ("are you a robot?", "AI"), ("are you human", "AI"),
    ("who made you", None), ("where are you from", None), ("you are smart", None), ("tell me a joke", None),
    ("what can you do", None), ("what's your name", "AI Shop Assistant"), ("bye", None), ("cool", None),
    ("i love you", None), ("hello my name is Sara, how are you?", "Sara"),
    ("comment ça va ?", None), ("je m'appelle Sara", "Sara"), ("wie geht's", None), ("cómo estás", None),
    ("salam, ana smiti Nabil", "Nabil"),
])
async def test_small_talk_topics_end_with_a_shopping_question(fake, text, needle):  # noqa: F811
    conv = (await fake.insert("conversations", {"user_id": USER, "title": "t"}))[0]["id"]
    m = await _say(fake, conv, text)
    assert m["metadata"]["type"] == "chat" and m["status"] == "complete"
    assert m["content"].rstrip().endswith(("?", "؟")), m["content"]
    if needle:
        assert needle in m["content"]
    assert not fake.t("searches")


async def test_replies_vary_and_unknown_text_is_friendly(fake):  # noqa: F811
    conv = (await fake.insert("conversations", {"user_id": USER, "title": "t"}))[0]["id"]
    seen = []
    for text in ["how are you"] * 4 + ["I am bored"] * 5 + ["ok"] * 3:
        seen.append((await _say(fake, conv, text))["content"])
    assert all(len(set(seen[i:i + 5])) == 5 for i in range(len(seen) - 4))  # no repeats within 5 replies
    bored = [t for t in seen[4:9]]
    assert any("not sure" in t or "missed" in t or "catch" in t or "over my head" in t or "Interesting" in t
               for t in bored)
    assert all(t.rstrip().endswith("?") or t.rstrip().endswith(".") for t in bored)


def test_languages_and_darija():
    assert smalltalk.reply_language("salam labas") == "ary"
    assert smalltalk.reply_language("je m'appelle Sara") == "fr"
    r = smalltalk.respond("je m'appelle Sara et toi ?", [])
    assert r and r.text.startswith("Enchanté, Sara") and "Quel produit" in r.text or "Que" in r.text
    r = smalltalk.respond("اسمي نبيل", [])
    assert r and "نبيل" in r.text


async def test_product_messages_are_still_research(fake):  # noqa: F811
    conv = (await fake.insert("conversations", {"user_id": USER, "title": "t"}))[0]["id"]
    m = await _say(fake, conv, "I'm Nabil and I want argan oil")
    assert m["metadata"]["type"] == "research_offer" and m["metadata"]["offer"]["query"] == "argan oil"
    assert fake.t("profiles")[0]["memory"]["name"] == "Nabil"  # remembered anyway


# ------------------------------------------------------------------ LLM path memory
async def test_llm_prompt_has_known_facts_and_full_history(fake, llm_on, monkeypatch):  # noqa: F811
    calls = _llm_returns(monkeypatch, [{"kind": "chat", "reply": "Nice to meet you, Nabil! What are you shopping for?",
                                        "memory": {"name": "Nabil", "country": None, "likes": []}}])
    conv = (await fake.insert("conversations", {"user_id": USER, "title": "t"}))[0]["id"]
    await _say(fake, conv, "my name is Nabil")
    system = calls[0][1]["content"]
    assert "Known facts about the user: name: Nabil" in system
    assert fake.t("profiles")[0]["memory"]["name"] == "Nabil"

    _llm_returns(monkeypatch, [{"kind": "chat", "reply": "Your name is Nabil. What can I help you find?"}])
    calls = _llm_returns(monkeypatch, [{"kind": "chat", "reply": "Your name is Nabil. What can I help you find?"}])
    m = await _say(fake, conv, "what is my name?")
    assert m["content"].startswith("Your name is Nabil")
    msgs = calls[0]
    assert "Known facts about the user: name: Nabil" in msgs[1]["content"]
    assert any(x["role"] == "user" and x["content"] == "my name is Nabil" for x in msgs)  # history is included
    assert "ALWAYS end a chat reply" in msgs[0]["content"]


# ------------------------------------------------------------------ photos
ALI_MOBILE = ('<html><script>{"imageModule":{"imagePathList":[]},'
              '"items":[{"imageUrl":"//ae01.alicdn.com/kf/Sabc.jpg_220x220.jpg"},'
              '{"imageUrl":"https:\\/\\/ae01.alicdn.com\\/kf\\/Sdef.jpg"}]}</script></html>')
BOT_PAGE = '<html><head><meta property="og:image" content="https://img.alicdn.com/logo.png"></head>_____tmd_____</html>'


def test_candidate_urls_and_image_parsing():
    c = page_images.candidate_urls("https://fr.aliexpress.com/item/1005006123456789.html?spm=a2g0o")
    assert c[0] == "https://www.aliexpress.com/item/1005006123456789.html"
    assert c[1] == "https://m.aliexpress.com/item/1005006123456789.html" and len(c) == 3
    assert page_images.candidate_urls("https://www.amazon.de/dp/B0ABCDEF12") == ["https://www.amazon.de/dp/B0ABCDEF12"]
    assert page_images.extract_images(ALI_MOBILE, "https://m.aliexpress.com/item/1.html") == [
        "https://ae01.alicdn.com/kf/Sabc.jpg", "https://ae01.alicdn.com/kf/Sdef.jpg"]
    assert page_images.bot_check(BOT_PAGE) == "_____tmd_____"
    assert page_images.bot_check("<html>fine</html>") is None


async def test_fetch_images_tries_canonical_then_mobile_and_skips_bot_pages(monkeypatch):
    import httpx

    calls = []

    async def fake_get(url, *, country, session_key):
        calls.append(url)
        if "www.aliexpress.com" in url:  # canonical: redirected to a punish wall
            return httpx.Response(200, text=BOT_PAGE, request=httpx.Request("GET", "https://x/punish?x5secdata=1"))
        return httpx.Response(200, text=ALI_MOBILE, request=httpx.Request("GET", url))

    monkeypatch.setattr(page_images, "_get", fake_get)
    imgs = await page_images.fetch_images("https://www.aliexpress.com/item/1005006123456789.html")
    assert imgs == ["https://ae01.alicdn.com/kf/Sabc.jpg", "https://ae01.alicdn.com/kf/Sdef.jpg"]
    assert calls == ["https://www.aliexpress.com/item/1005006123456789.html",
                     "https://m.aliexpress.com/item/1005006123456789.html"]


async def test_fill_images_covers_all_results_but_hermes_only_top_6(fake, monkeypatch):  # noqa: F811
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "images_hermes_below", 1)  # Hermes photo search is off by default
    ids = await _products_without_photos(fake, n=9)
    monkeypatch.setattr(page_images, "enabled", lambda: True)
    got = []

    async def fetch(url, **kw):
        got.append(url)
        return [] if url.endswith(("100502.html", "100508.html")) else [f"https://ae01.alicdn.com/kf/{url[-8:-5]}.jpg"]

    monkeypatch.setattr(page_images, "fetch_images", fetch)
    run = _run(fake)
    run.product_ids = ids
    await run.fill_images(ids)
    assert len(got) == 9  # the direct fetch ran for ALL ranked results (not just 6)
    empty = [p for p in fake.t("products") if not p["images"]]
    assert len(empty) == 1 and empty[0]["title"] == "Argan oil 8"  # the failing one beyond the top 6: no agent
    tasks = fake.t("agent_tasks")
    assert len(tasks) == 1 and tasks[0]["task_type"] == "images"  # the failing one inside the top 6 -> Hermes


async def test_fill_images_falls_back_to_the_products_other_offers(fake, monkeypatch):  # noqa: F811
    ids = await _products_without_photos(fake, n=1)
    fake.t("providers").append({"id": "amazon_de", "name": "Amazon.de", "domain": "amazon.de", "country": "DE",
                                "priority": 10, "is_enabled": True})
    await fake.insert("offers", {"product_id": ids[0], "provider_id": "amazon_de", "price": 12,
                                 "url": "https://www.amazon.de/dp/B000000001"})
    monkeypatch.setattr(page_images, "enabled", lambda: True)

    async def fetch(url, **kw):
        return ["https://m.media-amazon.com/images/I/71a.jpg"] if "amazon" in url else []

    monkeypatch.setattr(page_images, "fetch_images", fetch)
    run = _run(fake)
    run.product_ids = ids
    await run.fill_images(ids)
    assert fake.t("products")[0]["images"] == ["https://m.media-amazon.com/images/I/71a.jpg"]
    assert not fake.t("agent_tasks")


# ------------------------------------------------------------------ currency of mixed stores
async def test_amazon_de_offers_are_labelled_eur_for_a_mad_user(fake):  # noqa: F811
    from app.core import matching, ranking
    from app.core.schemas import DiscoverItem

    prov = {"id": "amazon_de", "country": "DE"}
    item = DiscoverItem(title="Argan oil 100ml", url="https://www.amazon.de/dp/B000000001", price=4.19)
    _, offer = await matching.upsert_item(item, prov, "MAD")
    assert offer["currency"] == "EUR"
    _, offer2 = await matching.upsert_item(DiscoverItem(title="Argan oil 100ml", url="https://www.aliexpress.com/item/"
                                                        "1005006123456789.html", price=60), {"id": "aliexpress",
                                                                                           "country": None}, "MAD")
    assert offer2["currency"] == "MAD"
    assert ranking.money(4.19, "EUR") == "€4.19" and ranking.money(60, "MAD") == "60.00 MAD"
    # 60 MAD (~5.6 EUR) is dearer than 4.19 EUR even though 60 > 4.19 is trivially true: both directions compare
    assert ranking.best_offer([offer, offer2])["currency"] == "EUR"
    assert ranking.best_offer([{**offer2, "price": 20}, offer])["currency"] == "MAD"  # 20 MAD = ~1.9 EUR
