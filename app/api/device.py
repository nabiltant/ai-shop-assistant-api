"""Smart browsing endpoints (contract: docs/smart-browsing.md in the Expo repo).

The app only ever READS its own device_fetch_jobs rows (RLS); claiming and posting results go through here, where
every job is checked against the JWT user. Nothing here works for another user's jobs (404).
"""

import asyncio
import hashlib
import logging
from datetime import UTC, datetime, timedelta
from functools import lru_cache, partial
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field, ValidationError, field_validator

from app.config import get_settings
from app.core import device_fetch, markets
from app.db import repo
from app.db.postgrest import db, eq, is_
from app.deps import CurrentUser, current_user

log = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/device", tags=["smart browsing"])

EXTRACTOR_PATH = Path(__file__).resolve().parent.parent / "device" / "extractor.js"
CLAIM_GRACE_S = 30  # a claimed job stays valid at least this long (the phone's own timeout is 20 s)
TEST_QUERY = "wireless earbuds"
MAX_BODY = 8_000_000  # bytes of one posted result: MAX_HTML characters as UTF-8 JSON, plus the items
MAX_ITEM_CHARS = 60_000


@lru_cache(maxsize=4)
def _extractor(mtime: float) -> tuple[str, str]:
    raw = EXTRACTOR_PATH.read_bytes()
    return raw.decode("utf-8"), hashlib.sha1(raw).hexdigest()[:12]


def extractor() -> tuple[str, str]:
    """(script, version): the version is the short sha1 of the file, so an edited script is picked up at once."""
    return _extractor(EXTRACTOR_PATH.stat().st_mtime)


def extractor_version() -> str:
    try:
        return extractor()[1]
    except OSError:
        return ""


class Heartbeat(BaseModel):
    platform: Literal["android", "ios", "web", "unknown"] = "unknown"
    network: Literal["wifi", "cellular", "unknown"] = "unknown"
    app_version: str | None = Field(default=None, max_length=40)


class DeviceResult(BaseModel):
    ok: bool = False
    final_url: str | None = Field(default=None, max_length=4000)
    blocked: bool = False
    items: list[Any] = Field(default_factory=list, max_length=500)
    page_language: str | None = Field(default=None, max_length=200)
    page_currency: str | None = Field(default=None, max_length=200)
    # 'page' | 'meta' | 'symbol' | 'unknown': where the extractor read the page currency (never the requested one)
    page_currency_source: str | None = Field(default=None, max_length=16)
    duration_ms: float | None = None
    bytes: float | None = None
    error: str | None = Field(default=None, max_length=20_000)
    html: str | None = None

    @field_validator("items")
    @classmethod
    def _small_items(cls, items: list[Any]) -> list[Any]:
        """An item far bigger than any product card / page is dropped, the others still count."""
        return [i for i in items if len(str(i)) <= MAX_ITEM_CHARS]


async def result_body(request: Request, user: CurrentUser = Depends(current_user)) -> DeviceResult:
    """The posted result, read at most MAX_BODY bytes (413 above): the page HTML makes it big, not endless."""
    too_big = HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "result is too large")
    length = request.headers.get("content-length") or ""
    if length.isdigit() and int(length) > MAX_BODY:
        raise too_big
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY:
            raise too_big
    try:
        return await asyncio.to_thread(DeviceResult.model_validate_json, bytes(raw))
    except ValidationError as e:
        raise RequestValidationError(e.errors(include_context=False, include_input=False)) from e


class TestRequest(BaseModel):
    provider_ids: list[str] | None = Field(default=None, max_length=30)
    query: str | None = Field(default=None, max_length=200)


def _now() -> datetime:
    return datetime.now(UTC)


async def _own_job(job_id: str, user: CurrentUser) -> dict:
    try:
        job = await db.select_one("device_fetch_jobs", filters={"id": eq(job_id)})
    except Exception as e:  # noqa: BLE001 - a malformed uuid is a 404, not a 502
        log.info("device job lookup %s failed: %s", job_id, e)
        job = None
    if not job or str(job.get("user_id")) != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    return job


def _expired(job: dict) -> bool:
    exp = repo._parse_ts(job.get("expires_at"))
    return bool(exp and exp <= _now())


_bg_tasks: set[asyncio.Task] = set()


@router.post("/heartbeat")
async def heartbeat(body: Heartbeat | None = None, user: CurrentUser = Depends(current_user)) -> dict:
    """The app is open with smart browsing on: mark the device online (device_seen_at = now)."""
    body = body or Heartbeat()
    profile = await repo.get_profile(user.id)
    active = bool(profile.get("device_fetch_enabled"))
    if active and profile.get("device_fetch_wifi_only", True) and body.network == "cellular":
        active = False  # the user asked for Wi-Fi only: never treat a cellular phone as available
    await db.update("profiles", {"device_seen_at": _now().isoformat() if active else None}, {"id": eq(user.id)})
    if active and profile.get("country"):  # a phone of this country is online: try its due local stores now
        task = asyncio.create_task(markets.reprobe_on_heartbeat(
            {**profile, "device_seen_at": _now().isoformat()}))
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)
    s = get_settings()
    return {"ok": True, "active": active, "extractor_version": extractor_version(),
            "max_concurrent": s.device_fetch_max_concurrent, "job_timeout_s": s.device_fetch_job_ttl_s}


@router.post("/jobs/{job_id}/claim")
async def claim(job_id: str, user: CurrentUser = Depends(current_user)) -> dict:
    job = await _own_job(job_id, user)
    if job.get("status") != "queued":
        raise HTTPException(status.HTTP_409_CONFLICT, f"job is {job.get('status')}")
    if _expired(job):
        await device_fetch.expire([job_id])
        raise HTTPException(status.HTTP_409_CONFLICT, "job expired")
    now = _now()
    exp = max(repo._parse_ts(job.get("expires_at")) or now, now + timedelta(seconds=CLAIM_GRACE_S))
    rows = await db.update("device_fetch_jobs", {
        "status": "claimed", "claimed_at": now.isoformat(), "finished_at": None,
        "attempts": int(job.get("attempts") or 0) + 1, "expires_at": exp.isoformat(),
    }, {"id": eq(job_id), "user_id": eq(user.id), "status": eq("queued")}, returning=True)
    if not rows:  # someone (another app instance) claimed it in between
        raise HTTPException(status.HTTP_409_CONFLICT, "job already claimed")
    row = rows[0]
    return {**row, "job": row}


@router.post("/jobs/{job_id}/result")
async def result(job_id: str, body: DeviceResult = Depends(result_body),
                 user: CurrentUser = Depends(current_user)) -> dict:
    job = await _own_job(job_id, user)
    if job.get("status") != "claimed":
        raise HTTPException(status.HTTP_409_CONFLICT, f"job is {job.get('status')}")
    if _expired(job):
        await device_fetch.expire([job_id])
        raise HTTPException(status.HTTP_409_CONFLICT, "job expired")
    # one post per claim: `finished_at` is taken (atomically) BEFORE the page is parsed, so the same job can not be
    # posted many times in parallel. The status turns `done` only when the result can be read (the search waits for it)
    if not await db.update("device_fetch_jobs", {"finished_at": repo.now_iso()},
                           {"id": eq(job_id), "status": eq("claimed"), "finished_at": is_("null")}, returning=True):
        raise HTTPException(status.HTTP_409_CONFLICT, "result already received")
    s = get_settings()
    data = body.model_dump()
    if data.get("html") and len(data["html"]) > device_fetch.MAX_HTML:
        data["html"] = None
    try:
        check = partial(device_fetch.validate_result, job, data, max_items=s.device_fetch_max_items)
        values, items = await asyncio.to_thread(check) if data.get("html") else check()  # a page: CPU-bound
    except device_fetch.ResultError as e:
        await db.update("device_fetch_jobs", {"status": "failed", "error": e.detail,
                                              "finished_at": repo.now_iso()},
                        {"id": eq(job_id), "status": eq("claimed")})
        raise HTTPException(e.status, e.detail) from e
    cards: list[dict] = []
    if values["status"] == "done" and not items and data.get("html") and job.get("kind") == "search":
        items, cards = await device_fetch.read_snapshot(job, data)  # nothing extracted: look for product cards
        values["item_count"] = len(items)
    # the app was backgrounded / the WebView died mid-load: give the same phone another go instead of failing
    retry = device_fetch.retry_values(job, values, s.device_fetch_job_ttl_s, s.device_fetch_max_attempts)
    if job.get("kind") != "test" and values["status"] == "done":
        # the search run (worker) picks this up once it sees the row turn `done`
        await device_fetch.put_result(job_id, {"items": items, "page_language": values["page_language"],
                                               "page_currency": values["page_currency"],
                                               "page_currency_source": values.get("page_currency_source"),
                                               "final_url": data.get("final_url"), "cards": cards})
    rows = await device_fetch.update_job(job_id, retry or values, {"id": eq(job_id), "status": eq("claimed")})
    if not rows:
        raise HTTPException(status.HTTP_409_CONFLICT, "job is no longer claimed")
    return {"accepted": len(items) if values["status"] == "done" else 0, "requeued": bool(retry),
            "page_currency": values["page_currency"], "requested_currency": job.get("currency")}


@router.post("/test")
async def test(body: TestRequest | None = None, user: CurrentUser = Depends(current_user)) -> dict:
    """One `test` job per store (the stores the user's searches would use, or `provider_ids`); the app's test
    screen watches the rows (status, duration, items, page language / currency vs expected).

    The response also carries, per store, what the job ASKED the store for (`requested_currency` = the store's
    canonical currency, never the user's; `requested_language`) and the user's own `user_currency` for info,
    so the app can compare the page currency with what was requested."""
    body = body or TestRequest()
    profile = await repo.get_profile(user.id)
    providers = await repo.providers()
    if body.provider_ids:
        wanted = set(body.provider_ids)
        providers = [p for p in providers if p["id"] in wanted]
    query = (body.query or "").strip() or TEST_QUERY
    jobs, seen = [], set()
    for p in providers:
        job = device_fetch.build_job(p, profile, "test", query=query)
        if job and job["url"] not in seen:
            seen.add(job["url"])
            jobs.append(job)
    rows = await device_fetch.create_jobs(user.id, None, jobs, get_settings().device_fetch_job_ttl_s * 3)
    wanted_cur = str(profile.get("currency") or device_fetch.country_currency(profile.get("country")) or "").upper()
    wanted_lang = device_fetch.user_language(profile)
    report = [{
        "job_id": r["id"], "provider_id": r.get("provider_id"), "url": r.get("url"), "host": r.get("allowed_host"),
        "extractor": r.get("extractor"),
        # what this job asks the store for (the job row's own values) ...
        "requested_currency": r.get("currency"), "requested_language": r.get("language"),
        # ... and what the user wants to see: the job never asks a store for it (canonical store currency instead),
        # fx converts for display, so there is nothing to "honour" (kept for older app builds: always null)
        "user_currency": wanted_cur or None, "user_language": wanted_lang,
        "currency_honoured": None,
    } for r in rows]
    return {"job_ids": [r["id"] for r in rows], "jobs": report}


@router.get("/extractor.js")
async def extractor_js(request: Request) -> Response:
    """The extraction script the app injects into store pages (public: it holds no secrets)."""
    try:
        script, version = extractor()
    except OSError as e:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "extractor missing") from e
    headers = {"ETag": f'"{version}"', "X-Extractor-Version": version, "Cache-Control": "public, max-age=300"}
    if request.headers.get("if-none-match", "").strip('"') == version:
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    return Response(content=script, media_type="application/javascript", headers=headers)
