"""Buttons about the current product, misspelled shops, and shops on no list tried on the user's phone."""

import pytest

from app.core import device_fetch, orchestrator, store_names, suggest, world_stores, writer
from app.core.executors import hermes
from app.core.schemas import Intent
from tests.test_assistant import _llm_returns, _say, llm_on  # noqa: F401
from tests.test_named_stores import _conv, _offer
from tests.test_photos_and_new_stores import lure, phone  # noqa: F401
from tests.test_pipeline import USER, _accept, fake  # noqa: F401
from tests.test_store_families import page, run

GENERAL = set(writer.quick_replies("EUR"))


def _quick(m: dict) -> list[str]:
    return m["metadata"]["quick_replies"]


# ------------------------------------------------------------------ misspelled shops
@pytest.mark.parametrize("text, rest, store", [
    ("okay on temo give me give me fishing lures", "fishing lures", "Temu"),
    ("fishing lures on temo", "fishing lures", "Temu"), ("on temo", "", "Temu"), ("on timo", "", "Temu"),
    ("fishing lures from ali express", "fishing lures", "AliExpress"),
    ("robot cleaner on amazone", "robot cleaner", "Amazon"),
])
def test_misspelled_shops(text, rest, store):
    ask = store_names.read(text, [])
    assert (ask.text, ask.stores) == (rest, [store])


def test_a_shop_name_alone_and_words_that_are_no_shop():
    assert store_names.read("temo store", [], bare=True).stores == ["Temu"]
    for text in ("a bike for my son timo", "ebony table", "wall mounted lamp", "best amazonite ring"):
        assert not store_names.read(text, []).stores, text


async def test_a_misspelled_shop_alone_is_for_the_current_product(fake):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, "fishing lures")
    for text in ("on temo", "temo store"):
        m = await _say(fake, conv, text)
        assert _offer(m)["stores"] == ["Temu"] and _offer(m)["query"] == "fishing lures"
    m = await _say(fake, await _conv(fake), "okay on temo give me give me fishing lures")
    assert _offer(m)["stores"] == ["Temu"] and _offer(m)["query"] == "fishing lures"


# ------------------------------------------------------------------ sign-in walls and search pages
def test_sign_in_shown_over_the_search_page(tmp_path):
    url = "https://www.temu.com/search_result.html?search_key=lures"
    for body, title in (('<div role="dialog"><button>Continue with Google</button></div>', "Temu"),
                        ('<form><input type="password"></form>', "Temu"), ("<p>x</p>", "Temu | Connexion")):
        r = run(tmp_path, "generic", url, page(body, "", title))
        assert r["error"] == "login_required" and not r["items"], body
    cards = "".join(f'<div><a href="/lure-g-60109951{i}.html"><img src="https://img.example/{i}.jpg"></a>'
                    f'<p>Fishing lure model {i}</p><span>$ 4.5{i}</span></div>' for i in range(4))
    r = run(tmp_path, "generic", url, page(cards + "<button>Continue with Google</button>", "", "Temu"))
    assert len(r["items"]) == 4 and not r["error"]  # products are there: no wall


def test_a_search_page_is_never_a_product(tmp_path):
    url = "https://www.temu.com/search_result.html?search_key=lures"
    head = '<meta property="og:title" content="Fishing lures"><meta property="og:image" content="https://i.example/a.jpg">'
    assert run(tmp_path, "generic_product", url, page("<p>x</p>", head, "Lures"))["items"] == []
    body = {"ok": True, "final_url": url, "items": [{"title": "Fishing lures", "url": url, "price": 5}]}
    job = {"url": url, "kind": "product", "allowed_host": "temu.com"}
    assert device_fetch.validate_result(job, body)[1] == []
    temu = world_stores.on_demand(world_stores.catalog()["temu"])
    assert device_fetch.build_job(temu, {"country": "MA"}, "product", url=url) is None


async def test_a_page_without_products_is_said_plainly(fake, phone, monkeypatch):  # noqa: F811
    out = await _accept(fake, await _say(fake, await _conv(fake), "fishing lures on temo"), monkeypatch)
    meta = out["msg"]["metadata"]
    assert "I opened **Temu**" in out["msg"]["content"] and "sign in" in out["msg"]["content"]
    assert meta["tried"]["trouble"] == "unreadable" and "Search all stores" in _quick(out["msg"])


# ------------------------------------------------------------------ shops on no list
@pytest.mark.parametrize("name, domain", [
    ("kilishop.com", "kilishop.com"), ("WWW.Kilishop.com", "kilishop.com"), ("Kilishop", "kilishop.com"),
    ("shop.kilishop.co.uk", "kilishop.co.uk"), ("my-lures.myshopify.com", "my-lures.myshopify.com"),
    ("192.168.1.1", None), ("127.0.0.1", None), ("router.local", None), ("localhost", "localhost.com"),
    ("printer.home", None), ("co.uk", None), ("10.0.0.1.nip.io", None), ("a.com/x?y=1", None), ("a.com:8080", None),
    ("user@a.com", None), ("Foo Bar", None), ("متجر", None), ("-a.com", None), ("x" * 99 + ".com", None),
])
def test_only_a_public_domain_is_used(name, domain):
    assert world_stores.typed_domain(name) == domain


async def test_private_addresses_are_refused(monkeypatch):
    import asyncio

    ips: list[str] = []

    async def look(self, *a, **kw):
        return [(0, 0, 0, "", (ip, 443)) for ip in ips]

    monkeypatch.setattr(type(asyncio.get_running_loop()), "getaddrinfo", look, raising=False)
    for ips[:], ok in ((["93.184.216.34"], True), (["93.184.216.34", "192.168.1.1"], False), (["127.0.0.1"], False),
                       (["::1"], False), ([], False)):
        assert await world_stores.public_address("a.com") is ok


@pytest.fixture
def web(phone, monkeypatch):  # noqa: F811
    """Every address is public; what the phone finds depends on the page."""
    async def public(domain):
        return True

    async def no_hermes(spec):
        raise AssertionError("Hermes must not get a shop on no list")

    monkeypatch.setattr(world_stores, "public_address", public)
    monkeypatch.setattr(hermes, "run", no_hermes)
    return phone


def item(i: int) -> dict:
    return lure(i, url=f"https://kilishop.com/products/lure-{i}", image=f"https://kilishop.com/{i}.jpg",
                gtin="4006381333931")


async def test_a_shop_on_no_list_is_tried_on_the_phone(fake, web, monkeypatch):  # noqa: F811
    answers, jobs = web
    answers["search"] = ([item(1)], None)
    offer = await _say(fake, await _conv(fake), "fishing lures on kilishop.com")
    assert _offer(offer)["stores"] == ["kilishop.com"]
    out = await _accept(fake, offer, monkeypatch)
    assert out["msg"]["metadata"]["result_count"] == 1
    searches = [j for j in jobs if j["kind"] == "search"]
    assert [j["url"] for j in searches] == ["https://kilishop.com/search?q=fishing+lures"]
    assert searches[0]["allowed_host"] == "kilishop.com"
    row = next(p for p in fake.t("providers") if p["id"] == "web_kilishop_com")
    assert row["is_enabled"] is False  # nobody else gets it: searches, home feed and tracker read enabled ones only
    product = next(p for p in fake.t("products") if "Z1" in p["title"])
    assert product["fingerprint"].startswith("u:") and "gtin" in product["fingerprint"]


async def test_all_usual_search_pages_are_tried_then_said_plainly(fake, web, monkeypatch):  # noqa: F811
    out = await _accept(fake, await _say(fake, await _conv(fake), "fishing lures on the Kilishop website"), monkeypatch)
    assert {j["url"].split("kilishop.com")[1] for j in web[1]} == {
        "/search?q=fishing+lures", "/?s=fishing+lures&post_type=product", "/catalogsearch/result/?q=fishing+lures"}
    assert "I opened **Kilishop** on your phone" in out["msg"]["content"]


async def test_a_blocked_shop_is_not_asked_again(fake, web, monkeypatch):  # noqa: F811
    web[0]["search"] = ([], "blocked")
    out = await _accept(fake, await _say(fake, await _conv(fake), "fishing lures on kilishop.com"), monkeypatch)
    assert len(web[1]) == 1 and "robot check" in out["msg"]["content"]


async def test_no_phone_no_address_and_switched_off(fake, web, monkeypatch):  # noqa: F811
    async def unknown(domain):
        return False

    async def answer() -> str:
        out = await _accept(fake, await _say(fake, await _conv(fake), "fishing lures on kilishop.com"), monkeypatch)
        return out["msg"]["content"]

    fake.t("providers").append({"id": "kili", "name": "Other", "domain": "kilishop.com", "is_enabled": False})
    assert "can't search **kilishop.com**" in await answer()
    monkeypatch.setattr(world_stores, "public_address", unknown)
    assert "did not open" in await answer()
    fake.t("profiles")[0]["device_fetch_enabled"] = False
    assert "only through your phone" in await answer()
    assert not web[1]


async def test_another_user_does_not_get_these_results(fake, web, monkeypatch):  # noqa: F811
    search = {"id": "s", "user_id": USER, "query": "lures", "normalized_query": "k",
              "intent": Intent(query="lures", stores=["kilishop.com"]).model_dump(mode="json")}
    r = orchestrator.SearchRun(search, fake.t("profiles")[0], [], None)
    assert r.named_stores == ["web_kilishop_com"] and not await r.from_cache()
    # a web address that is only in the search words is no wish of the user
    plain = orchestrator.SearchRun({**search, "intent": {}, "query": "lures on kilishop.com"}, fake.t("profiles")[0],
                                   [], None)
    assert plain.named_stores == []


# ------------------------------------------------------------------ the buttons
async def test_buttons_are_about_the_product(fake, monkeypatch):  # noqa: F811
    conv = await _conv(fake)
    assert set(_quick(await _say(fake, conv, "hello"))) == GENERAL
    await _say(fake, conv, "fishing lures on temu")
    for text in ("no", "thanks", "hello", "how are you"):
        quick = _quick(await _say(fake, conv, text))
        assert quick == ["Cheaper options", "Search all stores", "Try on Amazon", "Show me soft baits",
                         "Show me fishing rods"], text


async def test_general_examples_of_the_model_are_dropped(fake, llm_on, monkeypatch):  # noqa: F811
    conv = await _conv(fake)
    _llm_returns(monkeypatch, [
        {"kind": "research", "language": "en", "reply": "Shall I?",
         "intent": {"product": True, "query": "fishing lures", "title": "Fishing lures", "currency": "EUR"}},
        {"kind": "chat", "language": "en", "reply": "Sure.",
         "quick_replies": ["Find wireless headphones", "Best laptop under $860", "What can you do?"]}])
    await _say(fake, conv, "fishing lures")
    assert not GENERAL & set(_quick(m := await _say(fake, conv, "hmm okay then"))) and "Try on Amazon" in _quick(m)


def _labels() -> list[str]:
    fixed = [x for d in (suggest.ALL_STORES, suggest.AMAZON, suggest.CHEAPER) for x in d.values()]
    return fixed + [x for _, labels in suggest.RELATED for x in labels]


@pytest.mark.parametrize("label", _labels())
async def test_every_button_is_understood(fake, label):  # noqa: F811
    conv = await _conv(fake)
    await _say(fake, conv, "car wax on temu")
    m = await _say(fake, conv, label)
    if label in suggest.ALL_STORES.values():
        assert _offer(m)["query"] == "car wax" and "stores" not in _offer(m)
    elif label in suggest.AMAZON.values():
        assert _offer(m)["query"] == "car wax" and _offer(m)["stores"] == ["Amazon"]
    elif label in suggest.CHEAPER.values():
        assert _offer(m)["query"] == "car wax" and _offer(m)["refines"] == "cheaper"
    else:
        assert _offer(m)["query"].rstrip("s") == label.removeprefix("Show me ").rstrip("s")


async def test_question_buttons_after_results(fake, monkeypatch):  # noqa: F811
    conv = await _conv(fake)
    out = await _accept(fake, await _say(fake, conv, "argan oil"), monkeypatch)
    assert _quick(out["msg"])[:3] == ["Which is best?", "Compare top 2", "Cheaper options"]
    for label in suggest.QUESTIONS:
        m = await _say(fake, conv, label)
        assert m["metadata"]["type"] == "chat" and m["status"] == "complete" and not GENERAL & set(_quick(m))
