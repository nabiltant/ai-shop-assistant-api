"""Scheduled checks: a product is read again (never searched), a saved text is searched as it was written."""

import pytest

from app.core import context as context_mod
from app.core import device_fetch, intent, provenance
from app.workers import jobs, price_check
from tests.test_pipeline import USER, fake  # noqa: F401 - fake is a fixture

TITLE = "Salmon Fishing Lures Kit, 120 pcs with Tackle Box - for Bass and Trout"
SHORT = "Salmon Fishing Lures Kit"


@pytest.fixture
async def env(fake, monkeypatch):  # noqa: F811
    """One product with one USD offer (32.99) and its daily check, for a user who pays in MAD."""
    class Env:
        db = fake
        page: dict = {}  # offer id -> what the store's page says now (None / missing = it can not be read)
        specs: list = []
        pushed: list = []

        async def offer(self, provider="amazon_de", price=32.99, **kw):
            return (await fake.insert("offers", {
                "product_id": self.product["id"], "provider_id": provider, "url": f"https://www.{provider}.x/dp/1",
                "price": price, "currency": "USD", "in_stock": True, **kw}))[0]

        async def run(self, soon=False, **page):
            """The next check when the main offer's page shows `page` (nothing = it can not be read). `soon`: right
            after the last one, else what our server read is a day old."""
            for o in [] if soon else fake.t("offers"):
                if provenance.server_read_at(o.get("meta")):
                    o["meta"]["source"]["price_at"] = "2026-12-28T08:00:00+00:00"
            self.page[self.main["id"]] = {"currency": "USD", "in_stock": True, **page} if page else None
            before = len(self.pushed)
            await jobs.run_schedule({}, schedule_id=self.schedule["id"], manual=True)
            last = fake.t("schedule_runs")[-1]
            assert last["status"] == "completed", last
            assert not fake.t("searches")
            return fake.t("messages")[-1], last["result"], self.pushed[before:]

    e = Env()
    e.page, e.specs, e.pushed = {}, [], []

    async def execute(spec):
        e.specs.append(spec)
        data = e.page.get(spec.offer_id)
        return dict(data) if data else None

    async def push(user_id, type_, title, body, **kw):
        e.pushed.append({"type": type_, "title": title, "body": body, **kw})

    monkeypatch.setattr(price_check, "execute", execute)
    monkeypatch.setattr(jobs, "notify_and_push", push)
    fake.t("profiles")[0]["currency"] = "MAD"
    e.product = (await fake.insert("products", {"title": TITLE}))[0]
    e.main = await e.offer(last_checked_at="2026-12-28T08:00:00+00:00")
    e.schedule = (await fake.insert("schedules", {
        "user_id": USER, "title": f"Daily check: {TITLE[:47]}…", "product_id": e.product["id"],
        "prompt": f"Check the price of {TITLE} and tell me if it drops", "is_active": True, "frequency": "daily",
        "time_of_day": "09:00", "timezone": "UTC"}))[0]
    return e


async def test_price_drop(env):
    msg, result, pushed = await env.run(price=26.39)
    assert msg["role"] == "assistant" and msg["status"] == "complete"
    assert msg["content"] == (f"**{SHORT}** costs about 261 MAD (26.39 USD) now. The price is down 20% since the last "
                              "check (it was about 326 MAD (32.99 USD)).")
    assert msg["metadata"] == {"type": "price_check", "product_id": env.product["id"]}
    assert result["price"] == 26.39 and result["change_pct"] == -20.0
    assert [p["type"] for p in pushed] == ["price_drop"]
    assert pushed[0]["body"] == f"{SHORT} is now about 261 MAD (26.39 USD) (-20%)"
    assert pushed[0]["product_id"] == env.product["id"]
    assert env.db.t("offers")[0]["price"] == 26.39  # the product page shows the same price
    system = env.db.t("messages")[0]
    assert system["role"] == "system" and system["content"] == f"Daily price check: {SHORT}"
    assert "amazon" not in (msg["content"] + pushed[0]["body"]).lower()
    # the link is all the ladder gets: no shop title
    assert all(TITLE not in repr(s) and s.task_type == "price" and s.query is None for s in env.specs)


async def test_rise_unchanged_and_small_drop_are_silent(env):
    msg, result, pushed = await env.run(price=36.29)
    assert "up 10% since the last check" in msg["content"] and not pushed and result["change_pct"] == 10.0
    msg, result, pushed = await env.run(price=36.29)
    assert "The price has not changed since the last check." in msg["content"] and not pushed
    msg, _, pushed = await env.run(price=35.5)
    assert "down 2.2%" in msg["content"] and not pushed


async def test_lowest_price_is_the_lowest_of_the_own_checks(env):
    """price_history does not say who wrote a price: another user's phone could make a false "lowest"."""
    await env.db.insert("price_history", {"offer_id": env.main["id"], "product_id": env.product["id"], "price": 1,
                                          "currency": "USD"})
    await env.run(price=29.5)
    msg, result, _ = await env.run(price=32.99)
    assert "The lowest price of your checks is about 292 MAD (29.50 USD)." in msg["content"]
    assert result["lowest"] == {"price": 29.5, "currency": "USD"}


async def test_unreadable_page_keeps_the_last_price(env):
    msg, result, pushed = await env.run()
    assert msg["content"] == (f"I could not read the price of **{SHORT}** this time. The last known price was about "
                              "326 MAD (32.99 USD) (seen on 28 December 2026). I will try again at the next check.")
    assert result["status"] == "unreadable" and not pushed
    msg, *_ = await env.run(price=None, in_stock=None)  # a page without a price is no fresh read either
    assert "could not read" in msg["content"] and "28 December 2026" in msg["content"]
    msg, _, pushed = await env.run(price=26.39)  # compared with the last price that was really read
    assert "down 20%" in msg["content"] and len(pushed) == 1


async def test_a_shop_that_can_not_be_read_is_not_a_change(env):
    other = await env.offer("otto_de", 45)
    env.page[other["id"]] = {"price": 45, "currency": "USD", "in_stock": True}
    await env.run(price=32.99)
    msg, _, pushed = await env.run()
    assert "45 USD" in msg["content"] and "not changed" in msg["content"] and not pushed
    msg, _, pushed = await env.run(price=32.99)
    assert "32.99 USD" in msg["content"] and "not changed" in msg["content"] and not pushed


async def test_another_currency_is_no_drop(env):
    msg, _, pushed = await env.run(price=20, currency="EUR")
    assert "20 EUR" in msg["content"] and "no earlier price to compare" in msg["content"] and not pushed


async def test_out_of_stock_then_back(env):
    msg, result, pushed = await env.run(price=None, in_stock=False)
    assert msg["content"].startswith(f"**{SHORT}** is out of stock right now.") and not pushed
    assert result["status"] == "out_of_stock"
    msg, _, pushed = await env.run(price=32.99)
    assert "back in stock" in msg["content"] and [p["type"] for p in pushed] == ["back_in_stock"]


async def test_product_or_offers_gone(env):
    env.db.t("offers").clear()
    msg, result, pushed = await env.run()
    assert "no shop offer" in msg["content"] and result["status"] == "no_offers" and not pushed
    env.db.t("products").clear()
    env.db.t("schedules")[0]["product_id"] = None  # "on delete set null": only the prompt with the shop title is left
    msg, result, pushed = await env.run()
    assert "no longer available" in msg["content"] and result["status"] == "gone" and not pushed and not env.specs


async def test_a_failed_check_leaves_no_open_answer(env, monkeypatch):
    async def boom(*a, **kw):
        raise RuntimeError("x")

    monkeypatch.setattr(price_check, "_check", boom)
    await jobs.run_schedule({}, schedule_id=env.schedule["id"], manual=True)
    assert env.db.t("messages")[-1]["status"] == "error" and env.db.t("schedule_runs")[0]["status"] == "failed"


async def test_the_phone_reads_first_when_it_is_online(env, monkeypatch):
    env.main["url"] = env.db.t("offers")[0]["url"] = "https://www.amazon.de/dp/B0C9PYRD9T"
    monkeypatch.setattr(device_fetch, "device_available", lambda profile: True)

    async def take(job_id):
        return {"items": [{"price": 30.0, "currency": "USD", "currency_source": "symbol", "in_stock": True}]}

    create = device_fetch.create_jobs

    async def answered(*a, **kw):  # the phone answers at once
        rows = await create(*a, **kw)
        for job in env.db.t("device_fetch_jobs"):
            job["status"] = "done"
        return rows

    monkeypatch.setattr(device_fetch, "take_result", take)
    monkeypatch.setattr(device_fetch, "create_jobs", answered)
    msg, *_ = await env.run()
    assert "30 USD" in msg["content"] and not env.specs
    offer = env.db.t("offers")[0]  # shared by all users: what this phone read stays in this user's result
    assert offer["price"] == 32.99 and not offer.get("meta")
    assert not any(table == "offers" for table, _ in env.db.updates)


async def test_a_price_from_another_phone_is_never_compared_with(env):
    offer = env.db.t("offers")[0]
    offer["meta"] = {"source": {"by": "device", "trusted": True, "acct": provenance._seal("somebody-else")}}
    msg, result, pushed = await env.run()
    assert "last known price" not in msg["content"] and result["offers"][offer["id"]]["price"] is None
    msg, _, pushed = await env.run(price=20)
    assert "no earlier price to compare" in msg["content"] and not pushed


async def test_the_own_phone_price_is_a_baseline(env):
    env.db.t("offers")[0]["meta"] = {"source": {"by": "device", "trusted": False, "acct": provenance._seal(USER)}}
    msg, *_ = await env.run(price=26.39)
    assert "down 20%" in msg["content"]


async def test_a_price_the_server_just_read_is_used_again(env):
    await env.run(price=30)
    assert len(env.specs) == 1
    msg, *_ = await env.run(soon=True, price=10)
    assert "30 USD" in msg["content"] and len(env.specs) == 1
    # a phone wrote the row in between: that is not what our server read
    writer = provenance.Writer("device", True, "somebody-else")
    await price_check.matching.apply_enrichment("price", {"price": 5, "currency": "USD"}, product_id=env.product["id"],
                                                offer_id=env.main["id"], writer=writer)
    msg, *_ = await env.run(soon=True, price=30)
    assert "30 USD" in msg["content"] and len(env.specs) == 2


async def test_only_the_best_offers_are_read(env):
    for n in range(8):
        await env.offer("otto_de", 40 + n, url=f"https://www.otto.de/p/{n}")
    await env.offer("otto_de", 1, url="https://www.otto.de/p/x", in_stock=False)
    await env.run(price=32.99)
    assert sorted(s.context["last_price"] for s in env.specs) == [32.99, 40, 41, 42, 43]


@pytest.mark.parametrize("marked", [True, False])
async def test_an_edited_check_of_a_deleted_product_is_never_a_search(env, marked):
    s = env.db.t("schedules")[0]
    if not marked:
        await env.run(price=30)  # without the column, an earlier check tells
    s |= {"product_id": None, "title": "My fish", "prompt": f"{TITLE} please", "made_from_product": marked}
    msg, result, _ = await env.run()  # `run` checks that nothing is searched
    assert result["status"] == "gone" and "no longer available" in msg["content"]


async def test_the_title_in_the_conversation_never_goes_to_hermes(env):
    await env.run(price=30)
    ctx = await context_mod.load(env.db.t("messages")[0]["conversation_id"])
    assert ctx.price_checked and ctx.has_shop_text


# ------------------------------------------------------------------ saved texts without a product
@pytest.mark.parametrize("prompt, query, budget", [
    ("Check the price of Salmon Fishing Lures Kit and tell me if it drops", "salmon fishing lures kit", None),
    ("Check the price of a salmon fishing rod and tell me if it drops below 50 euros", "salmon fishing rod", 50),
    ("Track nike pegasus 41 every day and notify me when it goes to $90", "nike pegasus 41", 90),
    ("Every morning check if the XM5 is under €300", "xm5", 300),
    ("tell me when the price of PS5 drops", "ps5", None),
    ("Find noise-cancelling headphones under 250 and tell me the best one", "noise-cancelling headphones", 250),
    ("watch strap leather", "watch strap leather", None),
])
async def test_saved_text_is_searched_as_written(prompt, query, budget):
    got = await intent.parse(intent.saved_request(prompt), use_llm=False, fix_typos=False)
    assert (got.query, got.budget_max) == (query, budget) and "Salomon" not in got.brands


async def test_live_chat_still_fixes_typos():
    assert (await intent.parse("facia logan", use_llm=False)).query == "dacia logan"


async def test_a_text_schedule_searches_the_product_words(fake, monkeypatch):  # noqa: F811
    async def no_push(*a, **kw):
        return None

    async def no_search(*a, **kw):
        return None

    monkeypatch.setattr(jobs, "notify_and_push", no_push)
    monkeypatch.setattr(jobs, "run_search", no_search)
    s = (await fake.insert("schedules", {
        "user_id": USER, "title": "Fishing", "is_active": True, "frequency": "daily", "time_of_day": "09:00",
        "prompt": "Check the price of salmon fishing lures and tell me if it drops", "timezone": "UTC"}))[0]
    await jobs.run_schedule({}, schedule_id=s["id"], manual=True)
    assert [x["query"] for x in fake.t("searches")] == ["salmon fishing lures"]
