"""Push: saving a phone (guest or signed in), dead tokens, the daily deal."""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from app.api import push
from app.config import get_settings
from app.core import rate_limit
from app.deps import CurrentUser
from app.workers import deals, notifier
from tests.fake_db import FakeDB

TOKEN = "ExponentPushToken[abc123]"


@pytest.fixture
def fake(monkeypatch):
    fake = FakeDB()
    for module in (push, notifier, deals):
        monkeypatch.setattr(module, "db", fake)
    rate_limit.reset()
    return fake


@pytest.fixture
def client(fake, monkeypatch):
    monkeypatch.setenv("INLINE_WORKER", "false")
    monkeypatch.setenv("REDIS_URL", "")
    get_settings.cache_clear()
    from app.main import app

    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
    get_settings.cache_clear()


def test_guest_then_account_keeps_one_row(client, fake):
    body = {"token": TOKEN, "platform": "android", "country": "ma", "timezone": "Africa/Casablanca", "deals": True}
    assert client.post("/v1/push/register", json=body).status_code == 204
    assert fake.t("push_tokens")[0]["user_id"] is None

    client.app.dependency_overrides[push.optional_user] = lambda: CurrentUser(id="u1")
    assert client.post("/v1/push/register", json={**body, "timezone": "Nowhere/City"}).status_code == 204
    [row] = fake.t("push_tokens")
    assert (row["user_id"], row["country"], row["timezone"]) == ("u1", "MA", "UTC")


def test_bad_token_is_refused(client, fake):
    assert client.post("/v1/push/register", json={"token": "x", "platform": "ios"}).status_code == 422
    assert not fake.t("push_tokens")


async def test_dead_tokens_are_removed(fake, monkeypatch):
    queued = []

    async def post(url, body):
        if url == notifier.EXPO_PUSH_URL:
            return {"data": [{"status": "error", "details": {"error": "DeviceNotRegistered"}},
                             {"status": "ok", "id": "t2"}]}
        return {"data": {"t2": {"status": "error", "details": {"error": "DeviceNotRegistered"}}}}

    async def enqueue(job, **kw):
        queued.append(kw["tickets"])

    monkeypatch.setattr(notifier, "_post", post)
    monkeypatch.setattr(notifier.queue, "enqueue", enqueue)
    fake.tables["push_tokens"] = [{"token": "a"}, {"token": "b"}, {"token": "c"}]
    await notifier.send([{"to": "a"}, {"to": "b"}])
    assert [r["token"] for r in fake.t("push_tokens")] == ["b", "c"]
    await notifier.check_receipts(queued[0])
    assert [r["token"] for r in fake.t("push_tokens")] == ["c"]


async def test_deal_once_at_local_noon(fake, monkeypatch):
    sent = []

    async def cards(country, q, page):
        return [{"id": "p1", "title": "Phone", "price": 10.0, "currency": "EUR", "badge": "deal"}], False

    async def send(messages):
        sent.extend(messages)

    monkeypatch.setattr(deals.storefront, "cards", cards)
    monkeypatch.setattr(deals.notifier, "send", send)
    on = {"country": "MA", "timezone": "UTC", "deals": True, "last_deal_on": None}
    fake.tables["push_tokens"] = [{**on, "id": "1", "token": "a"}, {**on, "id": "2", "token": "b", "deals": False}]
    morning, noon = datetime(2026, 12, 27, 9, tzinfo=UTC), datetime(2026, 12, 27, 12, tzinfo=UTC)
    assert await deals.send_daily_deals(morning) == 0
    assert await deals.send_daily_deals(noon) == 1
    assert await deals.send_daily_deals(noon) == 0
    assert [m["to"] for m in sent] == ["a"] and sent[0]["data"] == {"route": "/product", "id": "p1"}
