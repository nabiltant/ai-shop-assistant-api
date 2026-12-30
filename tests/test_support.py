"""POST /v1/support: contact messages and reported answers."""

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

from app.api import push, support
from app.config import get_settings
from app.core import body_limit, rate_limit
from app.db.postgrest import DBError
from app.deps import CurrentUser
from tests.fake_db import FakeDB

ANSWER, QUESTION, FOREIGN = (str(uuid.uuid4()) for _ in range(3))
REPORT = {"kind": "report", "reason": "wrong", "message": " bad price ", "message_id": ANSWER}


@pytest.fixture
def fake(monkeypatch):
    fake = FakeDB()
    fake.tables["messages"] = [
        {"id": ANSWER, "user_id": "u1", "role": "assistant", "content": "x" * 9000},
        {"id": QUESTION, "user_id": "u1", "role": "user", "content": "my question"},
        {"id": FOREIGN, "user_id": "u2", "role": "assistant", "content": "private"},
    ]
    monkeypatch.setattr(support, "db", fake)
    monkeypatch.setattr(rate_limit.time, "time", lambda: 1_800_000_000.0)
    rate_limit.reset()
    yield fake
    rate_limit.reset()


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


def sign_in(client):
    client.app.dependency_overrides[push.optional_user] = lambda: CurrentUser(id="u1", email="login@example.com")


def test_guest_contact(client, fake):
    # reason and message_id mean nothing here
    body = {"kind": "contact", "message": " hel\x00lo ", "email": " a@example.com ", "reason": "wrong",
            "message_id": FOREIGN}
    assert client.post("/v1/support", json=body).status_code == 204
    [row] = fake.t("support_messages")
    assert (row["kind"], row["user_id"], row["email"], row["body"]) == ("contact", None, "a@example.com", "hello")
    assert not {"reason", "message_id", "reported_content"} & row.keys()


@pytest.mark.parametrize("email", [None, "", "  "])
def test_contact_email_is_needed_only_from_guests(client, fake, email):
    body = {"kind": "contact", "message": "hello", "email": email}
    assert client.post("/v1/support", json=body).status_code == 422
    assert not fake.t("support_messages")
    sign_in(client)
    assert client.post("/v1/support", json=body).status_code == 204
    [row] = fake.t("support_messages")
    assert (row["user_id"], row["email"]) == ("u1", "login@example.com")


def test_report_keeps_a_short_copy(client, fake):
    sign_in(client)
    assert client.post("/v1/support", json=REPORT).status_code == 204
    [row] = fake.t("support_messages")
    assert (row["user_id"], row["reason"], row["message_id"], row["body"]) == ("u1", "wrong", ANSWER, "bad price")
    assert row["reported_content"] == "x" * support.REPORTED_MAX


@pytest.mark.parametrize("message_id", [QUESTION, FOREIGN, str(uuid.uuid4())])
def test_report_only_own_answers(client, fake, message_id):
    sign_in(client)
    r = client.post("/v1/support", json={**REPORT, "message_id": message_id})
    assert r.status_code == 404 and "private" not in r.text
    assert not fake.t("support_messages")


def test_login(client, fake):
    assert client.post("/v1/support", json=REPORT).status_code == 401
    contact = {"kind": "contact", "message": "hello", "email": "a@example.com"}
    bad = client.post("/v1/support", json=contact, headers={"Authorization": "Bearer nonsense"})
    assert bad.status_code == 401
    assert not fake.t("support_messages")


@pytest.mark.parametrize("change", [{"reason": None}, {"reason": "spam"}, {"message_id": None}, {"message_id": "1"},
                                    {"kind": "other"}, {"message": "x" * 2001}, {"email": "nobody"},
                                    {"email": "a@" + "b" * 250 + ".com"}, {"kind": "contact", "message": "  "}])
def test_bad_input(client, fake, change):
    sign_in(client)
    assert client.post("/v1/support", json={**REPORT, **change}).status_code == 422
    assert not fake.t("support_messages")


def test_own_strict_limit(client, fake):
    sign_in(client)  # a guest reaches the daily limit first
    body = {"kind": "contact", "message": "hello", "email": "a@example.com"}
    codes = [client.post("/v1/support", json=body).status_code for _ in range(rate_limit.SUPPORT_PER_MINUTE + 1)]
    assert codes == [204] * rate_limit.SUPPORT_PER_MINUTE + [429]
    # the other public endpoints have their own counter
    assert client.post("/v1/push/register", json={"token": "x", "platform": "ios"}).status_code == 422


# ------------------------------------------------------------------ size
PATHS = ["/v1/support", "/v1/push/register"]


@pytest.mark.parametrize("path", [p + end for p in PATHS for end in ("", "/", "%0A", "/%0A")])
def test_big_body_is_refused_before_it_is_read(client, fake, path):
    sent = []

    def chunks():
        for _ in range(100):
            sent.append(1)
            yield b" " * 10_000

    r = client.post(path, content=chunks())  # no Content-Length, no token
    assert r.status_code == 413 and r.json() == {"detail": "the request is too large"}
    r = client.post(path, content=b"{}", headers={"Content-Length": str(body_limit.MAX_SMALL_BODY + 1)})
    assert r.status_code == 413
    # a wrong header does not help
    assert client.post(path, content=b" " * 40_000, headers={"Content-Length": "2"}).status_code == 413
    assert not rate_limit._counts


async def test_reading_stops_at_the_limit():
    reads, answers = [], []

    async def receive():
        reads.append(1)
        return {"type": "http.request", "body": b"x" * 10_000, "more_body": True}

    async def send(message):
        answers.append(message)

    async def app(*_):
        raise AssertionError("the request must not reach the app")

    scope = {"type": "http", "method": "POST", "path": "/v1/support", "headers": []}
    await body_limit.BodyLimit(app)(scope, receive, send)
    assert answers[0]["status"] == 413 and len(reads) == 4


def test_exact_size_limit(client):
    for size, code in ((body_limit.MAX_SMALL_BODY, 422), (body_limit.MAX_SMALL_BODY + 1, 413)):
        assert client.post("/v1/support", content=b"{}".ljust(size)).status_code == code


@pytest.mark.parametrize("letter", ["a", "\u0639", "\u4e2d", "\U0001f600", "\x01"])
def test_longest_message_of_any_script_fits(client, fake, letter):
    body = {"kind": "contact", "message": letter * 2000, "email": "\U0001f600" * 248 + "@a.com"}
    raw = json.dumps(body)  # not ASCII -> \u escapes
    assert client.post("/v1/support", content=raw, headers={"Content-Type": "application/json"}).status_code == 204
    assert fake.t("support_messages")[0]["body"] == letter * 2000


@pytest.mark.parametrize("path", [*PATHS, "/v1/chat", "/v1/chat\n"])
async def test_refusal_has_cors_headers(path):
    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    answers = []

    async def send(message):
        answers.append(message)

    app = CORSMiddleware(body_limit.BodyLimit(None), allow_origins=["https://web.example"])  # same order as main.py
    await app({"type": "http", "method": "POST", "path": path, "headers": [
        (b"origin", b"https://web.example"), (b"authorization", b"Bearer x"), (b"content-length", b"99999999")]},
        receive, send)
    assert answers[0]["status"] == 413
    assert (b"access-control-allow-origin", b"https://web.example") in answers[0]["headers"]


# ------------------------------------------------------------------ spam
GUEST = {"kind": "contact", "message": "hello", "email": "a@example.com"}


def saved(n, user_id, hours_ago=1.0):
    at = (datetime.now(UTC) - timedelta(hours=hours_ago)).isoformat()
    return [{"kind": "contact", "user_id": user_id, "created_at": at} for _ in range(n)]


def assert_refused(r, about_seconds):
    assert r.status_code == 429
    assert abs(int(r.headers["Retry-After"]) - about_seconds) < 60


def test_same_report_is_saved_once(client, fake):
    sign_in(client)
    assert [client.post("/v1/support", json=REPORT).status_code for _ in range(2)] == [204, 204]
    assert len(fake.t("support_messages")) == 1
    fake.t("support_messages").extend(saved(support.USER_PER_DAY, "u1"))
    assert client.post("/v1/support", json=REPORT).status_code == 204  # also when the day is full
    fake.t("messages")[0]["user_id"] = "u3"  # another user is not held back
    client.app.dependency_overrides[push.optional_user] = lambda: CurrentUser(id="u3")
    assert client.post("/v1/support", json=REPORT).status_code == 204
    assert [r["user_id"] for r in fake.t("support_messages") if r["kind"] == "report"] == ["u1", "u3"]


def test_same_report_at_the_same_moment(client, fake, monkeypatch):
    sign_in(client)
    assert client.post("/v1/support", json=REPORT).status_code == 204
    select_one = fake.select_one

    async def nothing_yet(table, **kw):
        return None if table == "support_messages" else await select_one(table, **kw)

    monkeypatch.setattr(fake, "select_one", nothing_yet)
    assert client.post("/v1/support", json=REPORT).status_code == 204  # the unique index said no
    assert len(fake.t("support_messages")) == 1

    async def other_conflict(*a, **kw):
        raise DBError(409, '{"code":"23503"}', "insert support_messages")

    monkeypatch.setattr(fake, "insert", other_conflict)
    assert client.post("/v1/support", json=REPORT).status_code == 502


def test_user_daily_limit(client, fake):
    sign_in(client)
    fake.tables["support_messages"] = [*saved(30, "u1", 25), *saved(30, "u2"), *saved(30, None),
                                       *saved(support.USER_PER_DAY - 1, "u1", 4)]
    body = {"kind": "contact", "message": "hello"}
    assert client.post("/v1/support", json=body).status_code == 204
    before = len(fake.t("support_messages"))
    assert_refused(client.post("/v1/support", json=body), 20 * 3600)
    assert_refused(client.post("/v1/support", json=REPORT), 20 * 3600)
    assert len(fake.t("support_messages")) == before


def test_all_guests_daily_limit(client, fake):
    fake.tables["support_messages"] = [*saved(50, None, 25), *saved(50, "u1"),
                                       *saved(support.GUESTS_PER_DAY, None, 4)]
    assert_refused(client.post("/v1/support", json=GUEST), 20 * 3600)
    assert not rate_limit._guest_sent.get("unknown")  # the address keeps its own messages
    fake.t("support_messages").pop()
    assert client.post("/v1/support", json=GUEST).status_code == 204
    assert client.post("/v1/support", json=GUEST).status_code == 429


def test_guest_address_daily_limit(client, fake, monkeypatch):
    now = [1_800_000_000.0]
    monkeypatch.setattr(rate_limit.time, "time", lambda: now[0])
    limit, insert = rate_limit.SUPPORT_GUEST_PER_DAY, fake.insert

    async def broken(*a, **kw):
        raise DBError(500, "down", "insert support_messages")

    # refused, invalid and failed requests cost nothing
    assert client.post("/v1/support", json={**GUEST, "email": None}).status_code == 422
    assert client.post("/v1/support", json={**GUEST, "message": ""}).status_code == 422
    assert client.post("/v1/support", json=REPORT).status_code == 401
    monkeypatch.setattr(fake, "insert", broken)
    assert client.post("/v1/support", json=GUEST).status_code == 502
    monkeypatch.setattr(fake, "insert", insert)

    for _ in range(limit):
        now[0] += 60
        assert client.post("/v1/support", json=GUEST).status_code == 204
    now[0] += 60
    assert_refused(client.post("/v1/support", json=GUEST), rate_limit.DAY - limit * 60)
    assert len(fake.t("support_messages")) == limit
    sign_in(client)  # a user on the same address has the limit of a user
    assert client.post("/v1/support", json=GUEST).status_code == 204
    client.app.dependency_overrides.clear()
    now[0] += rate_limit.DAY - limit * 60 + 1  # the first message is older than a day now
    assert [client.post("/v1/support", json=GUEST).status_code for _ in range(2)] == [204, 429]


def test_guest_addresses_are_bounded(monkeypatch):
    def send(host):
        with rate_limit.guest_support_day(Request({"type": "http", "headers": [], "client": (host, 1)})):
            pass

    rate_limit.reset()
    monkeypatch.setattr(rate_limit, "MAX_CLIENTS", 3)
    for i in range(3 + rate_limit.SUPPORT_GUEST_PER_DAY):
        send(f"8.8.8.{i}")
    assert len(rate_limit._guest_sent) == 4  # 3 addresses and "others"
    with pytest.raises(HTTPException):
        send("8.8.8.99")
    now = rate_limit.time.time()
    monkeypatch.setattr(rate_limit.time, "time", lambda: now + rate_limit.DAY + 1)
    send("8.8.8.99")
    assert list(rate_limit._guest_sent) == ["8.8.8.99"]
    rate_limit.reset()
