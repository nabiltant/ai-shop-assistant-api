import time

import jwt
import pytest
from fastapi.testclient import TestClient

from app.config import get_settings

SECRET = "test-secret-that-is-long-enough-for-hs256-signing"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("SUPABASE_JWT_SECRET", SECRET)
    monkeypatch.setenv("INLINE_WORKER", "false")
    monkeypatch.setenv("REDIS_URL", "")
    get_settings.cache_clear()
    from app.main import app

    with TestClient(app) as c:
        yield c
    get_settings.cache_clear()


def _token(**overrides) -> str:
    claims = {"sub": "00000000-0000-0000-0000-000000000001", "role": "authenticated", "aud": "authenticated",
              "exp": int(time.time()) + 600, "email": "t@example.com"} | overrides
    return jwt.encode(claims, SECRET, algorithm="HS256")


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["ok"] is True


def test_chat_requires_auth(client):
    assert client.post("/v1/chat", json={"message": "hi"}).status_code == 401


@pytest.mark.parametrize("bad", [
    {"exp": int(time.time()) - 10},
    {"aud": "something-else"},
    {"role": "anon"},
])
def test_chat_rejects_bad_tokens(client, bad):
    r = client.post("/v1/chat", json={"message": "hi"}, headers={"Authorization": f"Bearer {_token(**bad)}"})
    assert r.status_code in (401, 403)


def test_chat_rejects_forged_signature(client):
    forged = jwt.encode({"sub": "x", "role": "authenticated", "aud": "authenticated", "exp": int(time.time()) + 60},
                        "wrong-secret-wrong-secret-wrong-secret!", algorithm="HS256")
    assert client.post("/v1/chat", json={"message": "hi"},
                       headers={"Authorization": f"Bearer {forged}"}).status_code == 401


def test_valid_token_passes_auth(client, monkeypatch):
    """A valid token reaches the route; the DB layer is stubbed to prove the flow."""
    from app.api import chat as chat_mod

    calls = {}

    async def fake_insert(table, rows, **kw):
        calls.setdefault(table, []).append(rows)
        if table == "conversations":
            return [{"id": "11111111-1111-1111-1111-111111111111"}]
        n = len(calls["messages"])  # user row first, then the assistant row (separate inserts)
        return [{"id": "22222222-2222-2222-2222-222222222222" if n == 1 else "33333333-3333-3333-3333-333333333333",
                 "created_at": "2026-12-17T10:00:00.000000+00:00"}]

    async def fake_enqueue(job, **kw):
        calls["job"] = (job, kw)

    monkeypatch.setattr(chat_mod.db, "insert", fake_insert)
    monkeypatch.setattr(chat_mod, "enqueue", fake_enqueue)

    r = client.post("/v1/chat", json={"message": "best laptop under 1000"},
                    headers={"Authorization": f"Bearer {_token()}"})
    assert r.status_code == 202, r.text
    assert r.json()["assistant_message_id"] == "33333333-3333-3333-3333-333333333333"
    assert calls["job"][0] == "process_chat_turn"
    assert calls["messages"][0][0]["role"] == "user"
    # the assistant row is inserted after the user row with a strictly later created_at (+1 ms)
    assert calls["messages"][1][0]["role"] == "assistant"
    assert calls["messages"][1][0]["created_at"] == "2026-12-17T10:00:00.001000+00:00"


@pytest.mark.parametrize("path", ["/v1/messages/00000000-0000-0000-0000-000000000009/research",
                                  "/v1/messages/00000000-0000-0000-0000-000000000009/schedule"])
def test_decision_endpoints_require_auth(client, path):
    assert client.post(path, json={"accept": True}).status_code == 401


def test_research_decision_404_for_unknown_message(client, monkeypatch):
    from app.api import messages as messages_mod

    async def none(*a, **kw):
        return None

    monkeypatch.setattr(messages_mod.db, "select_one", none)
    r = client.post("/v1/messages/00000000-0000-0000-0000-000000000009/research", json={"accept": True},
                    headers={"Authorization": f"Bearer {_token()}"})
    assert r.status_code == 404
