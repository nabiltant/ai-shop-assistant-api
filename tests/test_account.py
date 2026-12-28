"""Account deletion and the public pages."""

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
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
