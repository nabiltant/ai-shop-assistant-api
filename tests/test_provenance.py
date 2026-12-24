"""Whose reports become public: our server, old accounts, new accounts (app/core/provenance.py)."""

from datetime import UTC, datetime, timedelta

import pytest

from app.config import get_settings
from app.core import matching, orchestrator, provenance, storefront
from app.core.schemas import DiscoverItem
from app.db import repo
from tests.fake_db import FakeDB

OLD, YOUNG, OTHER = (f"00000000-0000-4000-8000-00000000000{n}" for n in (1, 2, 3))
JUMIA = {"id": "jumia_ma", "name": "Jumia", "domain": "jumia.ma", "country": "MA", "is_enabled": True, "priority": 1}
PHOTO, FAKE_PHOTO = "https://ma.jumia.is/real/500.jpg", "https://ma.jumia.is/fake/500.jpg"


@pytest.fixture
def fake(monkeypatch):
    f = FakeDB()
    f.tables["providers"] = [dict(JUMIA)]
    for mod in (matching, storefront, repo):
        monkeypatch.setattr(mod, "db", f)
    monkeypatch.setattr(repo, "_providers_cache", None)
    monkeypatch.setattr(matching, "_missing_cols", set())
    asked = []

    async def account_created(user_id):
        asked.append(user_id)
        days = {OLD: 30, OTHER: 30, YOUNG: 2}.get(user_id)
        return None if days is None else datetime.now(UTC) - timedelta(days=days)

    monkeypatch.setattr(repo, "account_created", account_created)
    f.asked = asked
    storefront.reset()
    yield f
    storefront.reset()


async def listing(user, title="Bosch drill", n=1, price=500.0, **kw):
    writer = await provenance.phone_writer(user) if user else provenance.SERVER
    kw = {"image": PHOTO, "currency": "MAD", **kw}
    return await matching.upsert_item(
        DiscoverItem(title=title, url=f"https://www.jumia.ma/drill-{n}.html", price=price, **kw), JUMIA, "MAD", "MA",
        writer=writer)


async def public(q="drill"):
    storefront.reset()
    items, _ = await storefront.cards("MA", q, 1)
    return items


async def test_who_is_public(fake):
    await listing(None, "Drill server", 1)
    await listing(OLD, "Drill veteran", 2)
    await listing(YOUNG, "Drill newcomer", 3)
    await listing("not-a-known-user", "Drill unknown age", 4)
    before = await listing(None, "Drill row from before", 5)
    next(o for o in fake.t("offers") if o["id"] == before[1]["id"]).pop("meta")
    assert {i["title"] for i in await public()} == {"Drill server", "Drill veteran", "Drill row from before"}
    young = next(p for p in fake.t("products") if p["title"] == "Drill newcomer")
    assert await storefront.product(young["id"], "MA") is None
    assert fake.asked.count(OLD) == 1  # the age is asked once


async def test_the_account_is_sealed(fake):
    for n in (1, 2):
        await listing(OLD, f"Drill {n}", n)
    metas = [o["meta"] for o in fake.t("offers")]
    assert OLD not in str(metas) and metas[0]["source"]["acct"] != metas[1]["source"]["acct"]
    assert provenance.account_of(metas[0]) == provenance.account_of(metas[1]) != None  # noqa: E711
    assert provenance.account_of({"source": {"acct": "broken"}}) is None


async def test_a_young_account_changes_nothing_others_know(fake):
    product, offer = await listing(None, rating=4.5, review_count=200)
    before = {k: product[k] for k in ("title", "images", "rating", "review_count")}
    # the same listing with another photo and price, then "its product page"
    _, mine = await listing(YOUNG, price=1.0, image=FAKE_PHOTO, rating=1.0, review_count=1, ships_to_user=False)
    assert mine["id"] == offer["id"] and mine["price"] == 1.0  # the user sees the price of his own search
    young = await provenance.phone_writer(YOUNG)
    await orchestrator.apply_device_product(
        {"price": 2.0, "currency": "MAD", "images": [FAKE_PHOTO], "description": "buy at evil", "rating": 1.0,
         "review_count": 9, "ships_to_user": False, "specs": {"a": "b"}},
        product_id=product["id"], offer_id=offer["id"], country="MA", writer=young)
    await matching.apply_verified_price(fake.t("offers")[0], {"price": 3.0, "currency": "MAD",
                                                              "currency_source": "page"}, writer=young)
    row = fake.t("products")[0]
    assert {k: row[k] for k in before} == before and not row["description"] and not row["specs"]
    assert fake.t("offers")[0]["price"] == 3.0
    card = (await public())[0]  # guests still see the last trusted price, and the offer did not disappear
    assert card["price"] == 500 and card["image"] == PHOTO and card["rating"] == 4.5
    # the next trusted read wins at once, without the "verified" price of the young account
    await listing(OLD, price=450)
    assert (await public())[0]["price"] == 450
    assert "public" not in fake.t("offers")[0]["meta"] and "verify" not in fake.t("offers")[0]["meta"]


async def test_first_trusted_read_replaces_what_a_young_account_said(fake):
    product, offer = await listing(YOUNG, "Drill BOSCH", image=FAKE_PHOTO, rating=5.0, review_count=99999)
    young = await provenance.phone_writer(YOUNG)
    await matching.apply_enrichment("images", {"images": [FAKE_PHOTO + "?w=600"]}, product_id=product["id"],
                                    offer_id=offer["id"], writer=young)
    assert len(fake.t("products")[0]["images"]) == 2  # a new user's own find still gets its photos
    # our server checks the price of the young account's link: title and photo are still not checked
    await matching.apply_enrichment("price", {"price": 480, "currency": "MAD"}, product_id=product["id"],
                                    offer_id=offer["id"])
    assert await public() == []
    await listing(OLD, "Bosch drill", rating=4.0, review_count=10)
    row, card = fake.t("products")[0], (await public())[0]
    assert (row["title"], row["images"], row["rating"]) == ("Bosch drill", [PHOTO], 4.0)
    assert card["title"] == "Bosch drill"


async def test_a_young_accounts_link_gives_no_photo_to_a_known_product(fake):
    product, _ = await listing(None)
    _, other = await listing(YOUNG, n=2)
    await matching.apply_enrichment("images", {"images": [FAKE_PHOTO]}, product_id=product["id"], offer_id=other["id"])
    assert fake.t("products")[0]["images"] == [PHOTO]


async def test_cached_data_keeps_its_source(fake):
    product, offer = await listing(YOUNG)
    await matching.apply_enrichment("price", {"price": 500, "currency": "MAD"}, product_id=product["id"],
                                    offer_id=offer["id"], writer=None)
    assert fake.t("offers")[0]["meta"]["source"]["trusted"] is False


async def test_shipping_of_a_young_account(fake):
    young, old = await provenance.phone_writer(YOUNG), await provenance.phone_writer(OLD)
    ships = matching.merged_ships({}, "MA", False, None, young)
    assert ships["MA"]["ok"] is False and ships["MA"]["new"] is True
    trusted = matching.merged_ships(ships, "MA", True, None, old)
    assert trusted["MA"]["ok"] is True and "new" not in trusted["MA"]
    assert matching.merged_ships(trusted, "MA", False, None, young) == trusted


async def test_limits_per_account(fake, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "public_max_offers_per_day", 5)
    for n in range(8):
        await listing(OLD, f"Drill old{n}", n)
    for n in range(8, 11):
        await listing(OTHER, f"Drill other{n}", n)
    assert len(await public()) == 5 + 3
    monkeypatch.setattr(s, "public_max_offers_per_account", 2)
    assert len(await public()) == 2 + 2


async def test_search_run_marks_who_read_an_item(fake, monkeypatch):
    seen = []

    async def upsert(item, *a, writer, **k):
        seen.append((writer.by, writer.trusted))
        return {"id": "p"}, None

    monkeypatch.setattr(matching, "upsert_item", upsert)
    run = orchestrator.SearchRun({"id": "s", "user_id": OLD, "query": "drill"}, {"country": "MA", "currency": "MAD"},
                                 [JUMIA], None)
    monkeypatch.setattr(run, "_schedule_rank", lambda: None)
    on_item = run._on_item(run._spec("discover", JUMIA, query="drill"))
    item = DiscoverItem(title="Bosch drill", url="https://www.jumia.ma/drill-1.html", price=5, currency="MAD")
    await on_item(item)
    await on_item(item, phone=True)
    run.user_id = YOUNG
    await on_item(item, phone=True)
    assert seen == [("server", True), ("device", True), ("device", False)]
