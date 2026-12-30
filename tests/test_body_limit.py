"""The size limit on every endpoint that can get a body. /v1/support and /v1/push/register: also test_support.py."""

import json
import uuid

import httpx
import pytest

from app.api import account, admin, device, schedules
from app.config import get_settings
from app.core import body_limit
from app.main import app
from tests.fake_db import FakeDB
from tests.test_api import SECRET, _token

LOGIN = {"Authorization": f"Bearer {_token(exp=4_102_444_800)}", "Content-Type": "application/json"}
CHUNK = 100_000
RESULT = "/v1/device/jobs/{job_id}/result"
ROUTES = [(method.upper(), path) for path, item in app.openapi()["paths"].items() for method in item if method != "get"]
WIDEST = "\U0001f600"  # 12 bytes as JSON escapes


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    for key, value in {"SUPABASE_JWT_SECRET": SECRET, "INLINE_WORKER": "false", "REDIS_URL": "",
                       "ADMIN_API_KEY": "admin-key"}.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    yield
    app.dependency_overrides.clear()
    get_settings.cache_clear()


async def _send(method, path, **kw) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        return await c.request(method, path, **kw)


async def _flood(method, path, headers=None) -> tuple[int, int]:
    """(status, bytes the API read) for a 20 MB body without Content-Length."""
    read = 0

    async def body():
        nonlocal read
        for _ in range(200):
            read += CHUNK
            yield b" " * CHUNK

    r = await _send(method, path, content=body(), headers=headers)
    return r.status_code, read


def test_the_route_list_is_complete():
    assert {("POST", "/v1/chat"), ("POST", RESULT), ("PATCH", "/v1/schedules/{schedule_id}"),
            ("DELETE", "/v1/account"), ("POST", "/v1/admin/setup")} <= set(ROUTES) and len(ROUTES) >= 18


@pytest.mark.parametrize("end", ["", "/", "%0A", "/%0A", "//"])
@pytest.mark.parametrize("method, path", ROUTES)
async def test_no_endpoint_reads_a_huge_body_without_a_login(method, path, end):
    url = path.replace("{", "").replace("}", "") + end
    status, read = await _flood(method, url)
    if path == "/v1/chat":  # nothing is read
        assert status == 401 and read == 0
    elif path == RESULT:  # read and thrown away, up to its own limit
        assert status in (401, 307, 404) and read <= device.MAX_BODY + CHUNK
    else:
        assert status == 413 and read == CHUNK
        r = await _send(method, url, content=b"{}", headers={"Content-Length": str(body_limit.MAX_SMALL_BODY + 1)})
        assert r.status_code == 413 and r.json() == {"detail": "the request is too large"}


@pytest.mark.parametrize("method, path", [
    ("POST", "/v1/new"), ("PUT", "/v1/chat"), ("PATCH", "/v1/device/jobs/1/result"), ("POST", "//v1/chat"),
    ("POST", "/V1/chat"), ("POST", "/v1/device/jobs/1/2/result"), ("POST", "/v1/device/jobs//result"),
    ("POST", "/v1/device/jobs/1/result/x"), ("POST", "/v1/device/jobs/1%2F2/result"), ("PURGE", "/v1/chat")])
async def test_unknown_methods_and_paths_get_the_small_limit(method, path):
    assert await _flood(method, path, LOGIN) == (413, CHUNK)


async def test_big_endpoints_stop_at_their_own_limit():
    for path, limit in (("/v1/chat", body_limit.MAX_BODY), ("/v1/device/jobs/1/result", device.MAX_BODY)):
        for end in ("", "%0A"):
            status, read = await _flood("POST", path + end, LOGIN)
            assert status == 413 and limit < read <= limit + CHUNK


async def test_result_without_a_login_closes_the_connection():
    url = "/v1/device/jobs/1/result"
    for headers in ({}, {"Authorization": "Bearer nonsense"}):
        # the length says it is too big: not one byte is read
        r = await _send("POST", url, content=b"{}", headers={**headers, "Content-Length": str(device.MAX_BODY + 1)})
        assert (r.status_code, r.headers["connection"]) == (401, "close")
        # a normal page with an expired login: a clean 401 on a connection that stays open
        r = await _send("POST", url, content=b"x" * 2_000_000, headers=headers)
        assert r.status_code == 401 and "connection" not in r.headers
    r = await _send("POST", url, headers={})
    assert r.status_code == 401 and "connection" not in r.headers


async def test_a_big_device_result_still_arrives(monkeypatch):
    fake = FakeDB()
    monkeypatch.setattr(device, "db", fake)
    body = json.dumps({"ok": True, "html": "x" * 7_900_000})
    r = await _send("POST", f"/v1/device/jobs/{uuid.uuid4()}/result", content=body, headers=LOGIN)
    assert (r.status_code, r.json()) == (404, {"detail": "job not found"})  # read and parsed, then no such job


async def test_the_biggest_valid_requests_fit(monkeypatch):
    fake, codes, picked = FakeDB(), [], []

    async def profile(_):
        return {"plan": "pro"}

    async def revoke(code):
        codes.append(code)

    async def deleted(_):
        return True

    async def enqueue(_, **kw):
        picked.append(kw)

    monkeypatch.setattr(schedules, "db", fake)
    monkeypatch.setattr(schedules.repo, "get_profile", profile)
    monkeypatch.setattr(account.apple, "revoke", revoke)
    monkeypatch.setattr(account.repo, "delete_account", deleted)
    monkeypatch.setattr(admin, "enqueue", enqueue)

    schedule = {"title": WIDEST * 120, "prompt": WIDEST * 2000, "frequency": "custom", "time_of_day": "09:00",
                "days_of_week": list(range(7)), "timezone": "America/Argentina/ComodRivadavia", "is_active": True,
                "cron_expression": f"0 {','.join(map(str, range(24)))} {','.join(map(str, range(1, 32)))} * *",
                "product_id": str(uuid.uuid4())}
    r = await _send("POST", "/v1/schedules", content=json.dumps(schedule), headers=LOGIN)
    assert r.status_code == 201, r.text
    r = await _send("PATCH", f"/v1/schedules/{r.json()['id']}", content=json.dumps(schedule), headers=LOGIN)
    assert r.status_code == 200, r.text
    r = await _send("DELETE", "/v1/account", content=json.dumps({"apple_code": WIDEST * 2000}), headers=LOGIN)
    assert r.status_code == 204 and codes == [WIDEST * 2000]
    r = await _send("POST", "/v1/admin/setup", json={"only": [f"provider_number_{i:04}" for i in range(1000)]},
                    headers={"X-Admin-Key": "admin-key"})
    assert r.status_code == 202 and picked


async def test_no_body_still_works():
    r = await _send("POST", "/v1/device/heartbeat")
    assert r.status_code == 401
    assert (await _send("GET", "/health")).status_code == 200
