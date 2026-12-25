"""No product without a photo, clean photos and titles, shops added when the user names them, no unasked country."""

import json
import subprocess
from pathlib import Path

import pytest

from app.config import get_settings
from app.core import convo, device_fetch, orchestrator, relevance, store_names, world_stores
from app.core.context import ConversationContext
from app.core.schemas import clean_images, clean_title
from tests.test_assistant import _llm_returns, _say, llm_on  # noqa: F401
from tests.test_named_stores import _conv, _offer, _research
from tests.test_pipeline import USER, _accept, fake  # noqa: F401
from tests.test_store_families import page, run

ALI_LOGO = "https://ae-pic-a1.aliexpress-media.com/kf/HTB18eCBQXXXXXXfXXXX760XFXXXa.png"
ALI = "https://ae-pic-a1.aliexpress-media.com/kf/"
AMZ = "https://m.media-amazon.com/images/I/"
PHONE = {"id": USER, "country": "MA", "currency": "MAD", "locale": "en", "device_fetch_enabled": True}


# ------------------------------------------------------------------ photos and titles
def test_logos_and_blank_pictures_are_not_photos():
    assert clean_images([
        ALI_LOGO, ALI + "Sbd1efe80605e4673a2ecb3cf4320df13C.png", ALI + "S1a/48x48.png", ALI + "S1a/372x82.png",
        "https://gw.alicdn.com/tfs/TB1QZN-200-200.png", "https://x.example/img/site-logo.png",
        "https://x.example/no-image.jpg", "https://x.example/pixel.png", "https://x.example/transparent-pixel.png",
        ALI + "S5.jpg_960x960q75.jpg_.webp", ALI + "S5.jpg_220x220.jpg", "https://x.example/pixel-9-pro.jpg",
        AMZ + "81x7KpLm3pL._AC_UL320_.jpg",
    ]) == [ALI + "S5.jpg", "https://x.example/pixel-9-pro.jpg", AMZ + "81x7KpLm3pL.jpg"]


@pytest.mark.parametrize("raw, title", [
    ("SponsoredFishing Lures Kit", "Fishing Lures Kit"), ("Sponsored Ad - Fishing Lures", "Fishing Lures"),
    ("Sponsored Fishing Lures", "Fishing Lures"), ("SponsoriséLeurre de pêche", "Leurre de pêche"),
    ("Rod 7&quot; &amp;#39;Pro&amp;#39;", "Rod 7\" 'Pro'"), ("Sponsorship plaque", "Sponsorship plaque"),
])
def test_clean_title(raw, title):
    assert clean_title(raw) == title
    js = Path(__file__).parents[1] / "app" / "device" / "extractor.js"
    out = subprocess.run(["node", "-e", f"console.log(require({json.dumps(str(js))}).cleanTitleCandidate("
                          f"{json.dumps(raw)}))"], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert out.stdout.strip() == title


def test_fishing_kits_are_products_and_device_kits_are_not():
    def ok(title, query):
        return relevance.judge_local(title, query, mode="broad", brands=[]).ok

    assert ok("Fishing Lures - Tackle Box with Tackle Included, Fishing Kit for Bass Trout", "fishing lures")
    assert not ok("Brush Kit for Roomba Robot Vacuum", "robot vacuum")


# ------------------------------------------------------------------ the extractor
def test_amazon_cards_with_lazy_photo_and_split_price(tmp_path):
    def card(i, img, price):
        return (f'<div data-asin="B0ABCDEFG{i}" class="s-result-item" data-component-type="s-search-result">'
                f'<a class="a-link-normal s-no-outline" href="/dp/B0ABCDEFG{i}">{img}</a>'
                f'<h2><span>Sponsored</span><span>Fishing Lures Kit number {i} for Bass</span></h2>{price}</div>')

    split = ('<span class="a-price"><span class="a-price-symbol">$</span><span class="a-price-whole">11.</span>'
             '<span class="a-price-fraction">99</span></span>')
    body = "".join([
        card(1, f'<img class="s-image" src="data:image/gif;base64,R0" data-src="{AMZ}71aaa._AC_UL320_.jpg">', split),
        card(2, f'<img class="s-image" src="https://m.media-amazon.com/images/G/01/x/grey-pixel.gif" '
                f'data-a-dynamic-image=\'{{"{AMZ}81x7bbb.jpg":[500,500]}}\'>', split),
        '<div>' + card(4, "", split).replace("<span>Fishing", "<span>HP</span><span>Fishing")
        + f'<a href="/x/dp/B0ABCDEFG4/ref=1"><img src="{AMZ}71ddd.jpg"></a></div>',  # the photo is beside the card
        card(3, f'<img class="other" src="{AMZ}71ccc.jpg">',
             '<span class="a-price"><span class="a-offscreen">$30.99</span></span>'),
    ])
    r = run(tmp_path, "amazon_search", "https://www.amazon.com/s?k=fishing+lures", page(body))
    assert [i["price"] for i in r["items"]] == [11.99, 11.99, 11.99, 30.99]
    assert [i["image"].split("/")[-1].split(".")[0] for i in r["items"]] == ["71aaa", "81x7bbb", "71ddd", "71ccc"]
    assert r["items"][2]["title"] == "HP Fishing Lures Kit number 4 for Bass"
    assert all("Sponsored" not in i["title"] and i["currency"] == "USD" for i in r["items"])


def test_aliexpress_phone_product_page_has_no_logo(tmp_path):
    head = f'<meta property="og:image" content="{ALI_LOGO}"><meta property="og:title" content="AliExpress">'
    body = (f'<div class="index_module_logo__x"><img src="{ALI}Sbd1efe80605e4673a2ecb3cf4320df13C.png"></div>'
            f'<div class="mediaSlide--a"><img class="mainImage--b" src="{ALI}S1.jpg_960x960.jpg"></div>'
            f'<div class="mediaSlide--a"><img class="mainImage--b" src="{ALI}S2.jpg_960x960q75.jpg_.webp"></div>'
            '<div class="priceWrap--c">DH222.2550% offDH444.50</div>'
            '<div class="titleText--d">Fishing lure set 100 pieces</div>')
    r = run(tmp_path, "aliexpress_product", "https://www.aliexpress.com/item/1005001234567.html", page(body, head))
    it = r["items"][0]
    assert it["images"] == [ALI + "S1.jpg", ALI + "S2.jpg"]
    assert (it["title"], it["price"], it["currency"]) == ("Fishing lure set 100 pieces", 222.25, "MAD")


def test_noon_cards(tmp_path):
    body = "".join(
        f'<div><a class="productBoxLink_x" href="/uae-en/lure-{i}/N1234567{i}V/p/?o=1">'
        f'<img src="https://f.nooncdn.com/p/pzsku/Z{i}.jpg?width=320" alt="Lure {i} - view 1">'
        f'<h2 data-qa="plp-product-box-name">Fishing lure model {i}</h2>'
        '<div data-qa="plp-product-box-price">27.6039.9930% Off</div></a></div>' for i in range(5))
    r = run(tmp_path, "noon_search", "https://www.noon.com/uae-en/search/?q=fishing+lures", page(body))
    assert len(r["items"]) == 5 and all(i["image"] for i in r["items"])
    assert {(i["price"], i["original_price"], i["currency"]) for i in r["items"]} == {(27.6, 39.99, "AED")}


def test_generic_reads_photo_and_price_from_the_cards_of_a_names_only_list(tmp_path):
    names = [{"@type": "ListItem", "name": f"Fishing lure model {i}", "url": f"https://shop.example/x-g-60109951{i}.html"}
             for i in range(4)]
    head = f'<script type="application/ld+json">{json.dumps({"@type": "ItemList", "itemListElement": names})}</script>'
    body = "".join(f'<div><a href="/x-g-60109951{i}.html?top=1"><img data-src="https://img.example/{i}.jpg"></a>'
                   f'<p>Fishing lure model {i}</p><span>$ 4.5{i}</span></div>' for i in range(4))
    r = run(tmp_path, "generic", "https://shop.example/search_result.html?search_key=lures", page(body, head))
    assert [(i["image"], i["price"]) for i in r["items"]] == [
        (f"https://img.example/{i}.jpg", 4.5 + i / 100) for i in range(4)]


def test_share_card_and_login_page_are_not_products(tmp_path):
    head = '<meta property="og:title" content="Temu"><meta property="og:image" content="https://aimg.kwcdn.com/a.png">'
    job = {"url": "https://www.temu.com/search_result.html?search_key=fishing%20lures"}
    r = run(tmp_path, "generic", job["url"], page("<p>Loading</p>", head, "Temu"))
    assert r["items"] == []
    r = run(tmp_path, "generic", "https://www.temu.com/login.html?login_scene=2", page("<p>Sign in</p>", head, "Temu"))
    assert r["items"] == [] and r["error"] == "login_required" and not r["ok"] and not r["blocked"]
    body = {"ok": True, "final_url": job["url"], "items": [
        {"title": "Temu", "url": "https://www.temu.com/x.html", "image": "https://aimg.kwcdn.com/a.jpg"}]}
    assert device_fetch.validate_result({**job, "kind": "search", "allowed_host": "temu.com"}, body)[1] == []


# ------------------------------------------------------------------ shops added when they are named
def test_catalog_shops_have_fixed_https_addresses():
    for p in world_stores.catalog().values():
        assert p["search_url_template"].startswith("https://") and "{q}" in p["search_url_template"], p
    assert store_names.resolve(["Temu", "Offshop"], [], "MA") == (["temu"], ["Offshop"])
    assert store_names.resolve(["Noon"], [], "SA")[0] == ["noon_sa"]


@pytest.mark.parametrize("pid, host", [("temu", "temu.com"), ("walmart", "walmart.com"), ("bestbuy", "bestbuy.com")])
def test_a_named_shop_is_loaded_from_any_country(pid, host):
    shop = world_stores.catalog()[pid]
    job = device_fetch.build_job(world_stores.on_demand(shop), PHONE, "search", query="fishing lures")
    assert job["allowed_host"] == host and job["url"].startswith("https://www." + host)
    if pid != "temu":  # nobody asked for it: a US shop stays in the US
        assert device_fetch.build_job(shop, PHONE, "search", query="fishing lures") is None


@pytest.fixture
def phone(fake, monkeypatch):  # noqa: F811
    """The user's phone is online; `answers` = what it gives per job kind."""
    from app.db import repo

    fake.t("profiles")[0].update(country="MA", currency="MAD", device_fetch_enabled=True, device_seen_at=repo.now_iso())
    monkeypatch.setenv("DEVICE_FETCH_WAIT_S", "1")
    monkeypatch.setenv("DEVICE_FETCH_WAIT_SLOW_S", "2")
    monkeypatch.setenv("WIDEN_BUDGET_S", "0")
    get_settings.cache_clear()
    answers = {"search": ([], None), "product": ([], None)}
    jobs: list[dict] = []
    real = device_fetch.create_jobs

    async def create(user_id, search_id, plans, ttl_s):
        rows = await real(user_id, search_id, plans, ttl_s)
        for r in rows:
            jobs.append(r)
            items, error = answers[r["kind"]]
            got = [i for i in items if r["kind"] == "search" or i["url"] == r["url"]]
            await device_fetch.put_result(r["id"], {"items": got})
            await fake.update("device_fetch_jobs", {"status": "failed" if error else "done", "error": error},
                              {"id": f"eq.{r['id']}"})
        return rows

    monkeypatch.setattr(device_fetch, "create_jobs", create)
    return answers, jobs


def lure(i: int, **kw) -> dict:
    return {"title": f"Fishing lure model Z{i} set", "url": f"https://www.temu.com/lure-g-60109951{i}.html",
            "price": 10.0 + i, "currency": "MAD", "currency_source": "symbol", **kw}


async def test_temu_is_added_and_searched_when_the_user_names_it(fake, phone, monkeypatch):  # noqa: F811
    answers, jobs = phone
    # two cards without a photo: one page gives it, the other has none
    answers["search"] = ([lure(i, image=f"https://img.kwcdn.com/{i}.jpg") for i in range(3)] + [lure(3), lure(4)], None)
    answers["product"] = ([lure(3, images=["https://img.kwcdn.com/3.jpg"]), lure(4)], None)
    offer = await _say(fake, await _conv(fake), "fishing lures on Temu")
    assert _offer(offer)["stores"] == ["Temu"] and not [p for p in fake.t("providers") if p["id"] == "temu"]
    out = await _accept(fake, offer, monkeypatch)
    assert [p["domain"] for p in fake.t("providers") if p["id"] == "temu"] == ["temu.com"]
    assert jobs[0]["url"] == "https://www.temu.com/search_result.html?search_key=fishing+lures"
    msg, search_id = out["msg"], str(out["res"].search_id)
    rows = [r for r in fake.t("search_results") if r["search_id"] == search_id]
    shown = [p for p in fake.t("products") if p["id"] in {r["product_id"] for r in rows}]
    assert len(rows) == 4 == msg["metadata"]["result_count"] and all(p["images"] for p in shown)
    assert "4 products" in msg["content"] and "Z4" not in msg["content"] and "Morocco" not in msg["content"]
    assert any("Loading **Temu** on your phone" in str(v.get("content")) for t, v in fake.updates if t == "messages")


@pytest.mark.parametrize("items, error, words", [
    ([], "login_required", "asks you to sign in"), ([], "blocked", "robot check"),
    ([lure(1), lure(2)], None, "could not load their photos"),
])
async def test_why_the_named_shop_gave_nothing(fake, phone, monkeypatch, items, error, words):  # noqa: F811
    phone[0]["search"] = (items, error)
    monkeypatch.setattr(orchestrator, "PHOTO_WAIT_S", 0.1)
    out = await _accept(fake, await _say(fake, await _conv(fake), "fishing lures on Temu"), monkeypatch)
    assert words in out["msg"]["content"] and out["msg"]["metadata"]["result_count"] == 0
    assert out["msg"]["metadata"]["quick_replies"][0] == "Search all stores"
    assert not fake.t("search_results")


async def test_a_shop_an_admin_switched_off_stays_off(fake, phone, monkeypatch):  # noqa: F811
    fake.t("providers").append({"id": "temu", "name": "Temu", "domain": "temu.com", "is_enabled": False})
    out = await _accept(fake, await _say(fake, await _conv(fake), "fishing lures on Temu"), monkeypatch)
    assert "can't search **Temu**" in out["msg"]["content"] and not phone[1]


# ------------------------------------------------------------------ the country is only said when the user said it
def test_without_place():
    for said in ("Fishing lures in **Morocco** 🇲🇦, only on Temu", "Fishing lures for you in Morocco, only on Temu",
                 "Fishing lures (Morocco), only on Temu"):
        assert convo.without_place(said, "MA").replace(" ,", ",") == "Fishing lures, only on Temu"
    assert convo.without_place("Leurres au Maroc ?", "MA") == "Leurres ?"
    assert convo.without_place("Moroccan argan oil in Spain", "MA") == "Moroccan argan oil in Spain"
    ctx = ConversationContext(history=[{"role": "user", "content": "phone case in Morocco"}])
    assert convo.named_a_place("cheaper", ctx) and not convo.named_a_place("fishing lures", ConversationContext())


async def test_the_model_adds_the_country_by_itself(fake, llm_on, monkeypatch):  # noqa: F811
    fake.t("profiles")[0]["country"] = "MA"
    place = {"country": "MA", "text": "Morocco"}
    turn = _research(query="fishing lures", title="Fishing lures", location=place) | {
        "reply": "I'll look for **fishing lures in Morocco** 🇲🇦. Shall I start?"}
    _llm_returns(monkeypatch, [turn, turn])
    m = await _say(fake, await _conv(fake), "fishing lures")
    assert "Morocco" not in m["content"] and "location" not in _offer(m)
    m = await _say(fake, await _conv(fake), "fishing lures in Morocco")
    assert "Morocco" in m["content"] and _offer(m)["location"]["country"] == "MA"
