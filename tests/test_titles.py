"""Unreadable (brand-only) titles, over-strict core terms and long pasted queries: the real production failures."""

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from app.config import get_settings
from app.core import relevance, writer
from tests.test_device import USER, _search, fake  # noqa: F401

NODE = shutil.which("node")
EXTRACTOR = Path(__file__).resolve().parent.parent / "app" / "device" / "extractor.js"

STEAMER = "beautural steamer for clothes handheld garment fabric wrinkle remover 1200w"


# ------------------------------------------------------------------------------------------------ relevance
def test_men_running_shoes_keeps_real_titles_and_drops_brand_only():
    q = "men running shoes"
    for t in ("Men Road Running Shoes", "Chaussures Running Homme", "Men's Running Shoes Trainers"):
        assert relevance.judge(t, q).ok, t
    assert not relevance.judge("adidas", q).ok  # brand only: recovered by the pipeline, never judged as a product


def test_adjectives_and_audience_words_are_soft():
    q = "comfortable running shoes for beginners"
    terms = dict(relevance.core_terms(q))
    assert terms["comfortable"] < 1 and terms["beginners"] < 1 and terms["running"] >= 1
    for t in ("Men Road Running Shoes", "Chaussures de running confortables", "Laufschuhe Damen"):
        v = relevance.judge(t, q)
        assert v.ok and v.tier == relevance.TIER_EXACT, t
    assert not relevance.judge("Hiking Boots", q).ok


def test_long_pasted_title_keeps_close_steamers():
    assert relevance.query_mode(STEAMER) == "broad"  # a spec value is not a model id
    exact = relevance.judge("BEAUTURAL Garment Steamer Handheld 1200W", STEAMER)
    assert exact.ok and exact.tier == relevance.TIER_EXACT
    for t in ("BEAUTURAL Lisseur Vapeur 1500W 260ml Pliable", "Philips défroisseur à main 3000 Steam&Go Plus 1000W",
              "Rolipo Défroisseur de Vêtements 1640W"):
        v = relevance.judge(t, STEAMER)
        assert v.ok and v.tier == relevance.TIER_CLOSE, (t, v.reason)
    assert "wattage" in relevance.judge("Rolipo Défroisseur de Vêtements 1640W", STEAMER).reason
    assert not relevance.judge("Planche à repasser housse", STEAMER).ok


def test_store_query_is_shortened_for_long_titles_but_not_for_models():
    q = relevance.store_query(STEAMER)
    words = q.split()
    assert 2 <= len(words) <= 5 and "beautural steamer" in q
    assert "1200w" not in words and "for" not in words and "handheld" not in words
    assert relevance.store_query("only gtx 1060 ti gpu") == "gtx 1060 ti gpu"
    assert relevance.store_query("wireless headphones") == "wireless headphones"


def test_spec_values_are_soft_a_named_model_keeps_its_capacity_variants():
    # same model, other capacity: a labelled VARIANT of the same product (tier 1), never "close"
    v = relevance.judge("Samsung Galaxy S24 128GB", "samsung galaxy s24 256gb", mode="specific")
    assert v.ok and v.tier == relevance.TIER_EXACT and "capacity" in (v.variant or "")
    v = relevance.judge("Samsung Galaxy S24", "samsung galaxy s24 256gb", mode="specific")
    assert v.ok and v.tier == relevance.TIER_EXACT
    assert not relevance.judge("Samsung Galaxy S23 256GB", "samsung galaxy s24 256gb", mode="specific").ok


def test_cross_language_head_nouns():
    for t in ("Chaussures de course homme", "Laufschuhe Herren", "Zapatillas running hombre"):
        assert relevance.judge(t, "men running shoes").ok, t
    assert relevance.judge("Dampfglätter Kleider 1500W", "garment steamer").ok
    assert not relevance.judge("Women's Running Shoes", "men running shoes").tier == relevance.TIER_EXACT


def test_short_title_detector():
    assert relevance.is_short_title("adidas") and relevance.is_short_title("PUMA Suede")
    assert not relevance.is_short_title("Men Road Running Shoes")


def test_unreadable_titles_message_does_not_blame_the_product():
    text = writer.no_match_text("men running shoes", {"listings": 4, "stores": 1, "unreadable": 4})
    assert "couldn't read the listings properly" in text and "none of them was really" not in text
    text = writer.no_match_text("men running shoes", {"listings": 10, "stores": 2, "unreadable": 1})
    assert "none of them was really that product" in text


# ------------------------------------------------------------------------------------------------ recovery (phone)
async def test_brand_only_titles_are_recovered_through_product_jobs(fake, monkeypatch):  # noqa: F811
    from app.api import device as api
    from app.core.orchestrator import run_search
    from app.deps import CurrentUser

    monkeypatch.setenv("DEVICE_FETCH_PRODUCT_TOP", "0")
    monkeypatch.setenv("ENRICH_PER_STORE", "0")
    monkeypatch.setenv("WIDEN_BUDGET_S", "0")
    get_settings.cache_clear()
    user = CurrentUser(id=USER)
    stop = asyncio.Event()
    real = {"B0RUN00001": "adidas Men's Duramo SL Running Shoes", "B0RUN00002": "PUMA Men Running Shoes Softride",
            "B0RUN00003": "Feethit Men Road Running Shoes Lightweight"}

    async def phone() -> None:
        while not stop.is_set():
            for j in [j for j in fake.t("device_fetch_jobs") if j["status"] == "queued"]:
                await api.claim(j["id"], user=user)
                host = j["allowed_host"]
                if j["kind"] == "product":
                    asin = j["url"].rstrip("/").split("/")[-1].split("?")[0]
                    items = [{"title": real[asin], "url": j["url"], "price": 59.9, "currency": "EUR",
                              "images": [f"https://img.example.com/{asin}/{k}.jpg" for k in range(3)]}]
                else:
                    items = [{"title": brand, "url": f"https://www.{host}/dp/{asin}", "price": 59.9, "currency": "EUR"}
                             for brand, asin in zip(("adidas", "PUMA", "Feethit"), real, strict=True)]
                await api.result(j["id"], api.DeviceResult(ok=True, final_url=j["url"], items=items,
                                                           page_currency="EUR"), user=user)
            await asyncio.sleep(0.01)

    search = await _search(fake, "men running shoes")
    task = asyncio.create_task(phone())
    try:
        await run_search(search["id"])
    finally:
        stop.set()
        await task
    titles = {p["title"] for p in fake.t("products")}
    assert "adidas Men's Duramo SL Running Shoes" in titles and "Feethit Men Road Running Shoes Lightweight" in titles
    assert "adidas" not in titles and fake.t("search_results")
    assert any(j["kind"] == "product" and j["status"] == "done" for j in fake.t("device_fetch_jobs"))


async def test_unrecoverable_brand_only_titles_say_could_not_read(fake, monkeypatch):  # noqa: F811
    from app.core.orchestrator import run_search

    monkeypatch.setenv("DEVICE_FETCH_PRODUCT_TOP", "0")
    monkeypatch.setenv("ENRICH_PER_STORE", "0")
    monkeypatch.setenv("WIDEN_BUDGET_S", "0")
    monkeypatch.setenv("SHORT_TITLE_RECOVER_WAIT_S", "0.3")
    monkeypatch.setenv("DEVICE_FETCH_WAIT_S", "0.5")
    get_settings.cache_clear()
    from app.api import device as api
    from app.deps import CurrentUser

    user = CurrentUser(id=USER)
    stop = asyncio.Event()

    async def phone() -> None:  # answers the search with brand-only titles and never answers product jobs
        while not stop.is_set():
            for j in [j for j in fake.t("device_fetch_jobs") if j["status"] == "queued" and j["kind"] != "product"]:
                await api.claim(j["id"], user=user)
                items = [{"title": b, "url": f"https://www.{j['allowed_host']}/dp/B0X{n:07d}", "price": 20.0,
                          "currency": "EUR"} for n, b in enumerate(("adidas", "PUMA", "Feethit", "Nike"))]
                await api.result(j["id"], api.DeviceResult(ok=True, final_url=j["url"], items=items,
                                                           page_currency="EUR"), user=user)
            await asyncio.sleep(0.01)

    search = await _search(fake, "men running shoes")
    msg = (await fake.insert("messages", {"user_id": USER, "role": "assistant", "status": "pending"}))[0]
    task = asyncio.create_task(phone())
    try:
        await run_search(search["id"], msg["id"])
    finally:
        stop.set()
        await task
    final = await fake.select_one("messages", filters={"id": f"eq.{msg['id']}"})
    assert not fake.t("search_results")
    assert "couldn't read the listings properly" in final["content"]
    assert final["metadata"]["tried"]["unreadable"] >= 2


# ------------------------------------------------------------------------------------------------ extractor titles
def _node(code: str) -> str:
    out = subprocess.run([NODE, "-e", f"const m=require({str(EXTRACTOR)!r});{code}"], capture_output=True, text=True,
                         timeout=30)
    assert out.returncode == 0, out.stdout + out.stderr
    return out.stdout.strip()


FAKE_DOM = ("const node=(t,a)=>({textContent:t,getAttribute:n=>(a||{})[n]||null});"
            "const card=map=>({querySelectorAll:s=>map[s]||[],querySelector:s=>(map[s]||[])[0]||null});")


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_extractor_amazon_card_prefers_the_full_title_over_the_brand():
    out = _node(FAKE_DOM + "const c=card({'h2':[node('adidas')],'h2 span':[node('adidas')],"
                "'img.s-image':[node('x',{alt:\"adidas Men's Running Shoes Duramo SL\"})],"
                "'.a-size-base-plus':[node('4,5 sur 5 \u00e9toiles')],"
                "'.a-text-normal':[node('Livraison GRATUITE le lundi')]});"
                "console.log(m.amazonCardTitle(c));"
                "const d=card({'h2':[node('Feethit')],"
                "'[data-cy=\"title-recipe\"]':[node('Sponsored Feethit Mens Running Shoes')]});"
                "console.log(m.amazonCardTitle(d));"
                "const e=card({'h2':[node('PUMA')],'img.s-image':[node('x',{alt:'Men Softride Running Shoes'})]});"
                "console.log(m.amazonCardTitle(e));"
                "const f=card({'h2':[node('Sony WH-1000XM5 Wireless Headphones Black')]});"
                "console.log(m.amazonCardTitle(f));")
    assert out.splitlines() == ["adidas Men's Running Shoes Duramo SL", "Feethit Mens Running Shoes",
                                "PUMA Men Softride Running Shoes", "Sony WH-1000XM5 Wireless Headphones Black"]


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_extractor_title_chooser_strips_ads_and_junk():
    out = json.loads(_node("console.log(JSON.stringify(["
                           "m.chooseTitle(['Sponsored Ad \u2013 Feethit Mens Running Shoes','19,99 \u20ac'],'Feethit'),"
                           "m.chooseTitle(['PUMA'],'PUMA'),m.chooseTitle(['Free size running shoes 42'],''),"
                           "m.chooseTitle(['Sponsoris\u00e9 Chaussures running homme','Arrives tomorrow'],'')]))"))
    assert out == ["Feethit Mens Running Shoes", "PUMA", "Free size running shoes 42", "Chaussures running homme"]
