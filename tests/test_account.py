"""Account deletion and the public pages."""

from urllib.parse import parse_qsl

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from app.config import get_settings
from app.core import apple, http
from app.db import repo
from app.deps import CurrentUser, current_user


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("INLINE_WORKER", "false")
    monkeypatch.setenv("REDIS_URL", "")
    get_settings.cache_clear()
    from app.main import app

    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
    get_settings.cache_clear()


def test_delete_needs_login(client):
    assert client.delete("/v1/account").status_code == 401


@pytest.mark.parametrize(("removed", "status"), [(True, 204), (False, 502)])
def test_delete_only_the_signed_in_user(client, monkeypatch, removed, status):
    deleted = []

    async def delete(user_id):
        deleted.append(user_id)
        return removed

    monkeypatch.setattr(repo, "delete_account", delete)
    client.app.dependency_overrides[current_user] = lambda: CurrentUser(id="u1")
    assert client.delete("/v1/account").status_code == status
    assert deleted == ["u1"]


def test_pages(client):
    for path in ("/privacy", "/support"):
        assert "support@bestproductsforme.com" in client.get(path).text
    for name in ("confirmation", "recovery"):
        assert "{{ .Token }}" in client.get(f"/email/{name}.html").text
    assert client.get("/email/other.html").status_code == 422


@pytest.mark.parametrize("revoked", [True, False])
def test_delete_cancels_the_apple_login_first(client, monkeypatch, revoked):
    calls = []

    async def revoke(code):
        calls.append(("revoke", code))
        return revoked

    async def delete(user_id):
        calls.append(("delete", user_id))
        return True

    monkeypatch.setattr(apple, "revoke", revoke)
    monkeypatch.setattr(repo, "delete_account", delete)
    client.app.dependency_overrides[current_user] = lambda: CurrentUser(id="u1")
    assert client.request("DELETE", "/v1/account", json={"apple_code": "c1"}).status_code == 204
    assert calls == [("revoke", "c1"), ("delete", "u1")]


async def test_revoke_asks_apple(monkeypatch):
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    for name, value in (("TEAM_ID", "team"), ("KEY_ID", "kid"), ("PRIVATE_KEY", pem.replace("\n", "\\n"))):
        monkeypatch.setenv(f"APPLE_{name}", value)
    get_settings.cache_clear()
    seen = []

    def answer(request):
        seen.append((request.url.path, dict(parse_qsl(request.content.decode()))))
        return httpx.Response(200, json={"refresh_token": "r1"})

    monkeypatch.setitem(http._clients, "apple", httpx.AsyncClient(transport=httpx.MockTransport(answer)))
    assert await apple.revoke("c1") is True
    assert [path for path, _ in seen] == ["/auth/token", "/auth/revoke"]
    assert seen[0][1]["code"] == "c1"
    assert seen[1][1]["token"] == "r1"
    claims = jwt.decode(seen[0][1]["client_secret"], key.public_key(), algorithms=["ES256"],
                        audience="https://appleid.apple.com")
    assert (claims["iss"], claims["sub"]) == ("team", "com.noblemanexpo.shopout")
    get_settings.cache_clear()


async def test_revoke_does_nothing_without_a_key(monkeypatch):
    monkeypatch.setenv("APPLE_PRIVATE_KEY", "")
    get_settings.cache_clear()
    assert await apple.revoke("c1") is False
    get_settings.cache_clear()
