"""Limits of scheduled runs, "run now", and a scheduler that one bad row can not stop."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException

from app.api import messages
from app.api import schedules as api
from app.core.schedule_time import RUN_NOW_COOLDOWN_S, RUNS_PER_DAY, validate_schedule
from app.core.schemas import ScheduleCreate, ScheduleUpdate
from app.db import postgrest, repo
from app.db.postgrest import DBError
from app.deps import CurrentUser
from app.workers import jobs
from tests.test_pipeline import USER, fake  # noqa: F401 - fake is a fixture

ME = CurrentUser(id=USER)


async def _schedule(fake, **kw) -> dict:  # noqa: F811
    return (await fake.insert("schedules", {
        "user_id": USER, "title": "t", "prompt": "sony wh-1000xm5", "is_active": True, "frequency": "daily",
        "time_of_day": "09:00", "timezone": "UTC", "next_run_at": None, "last_run_at": None, **kw}))[0]


@pytest.fixture
def ran(fake, monkeypatch):  # noqa: F811
    """Ids of the schedules that really ran, and the jobs "run now" queued."""
    ids: list[str] = []

    async def one(schedule, profile):
        ids.append(schedule["id"])

    async def enqueue(job, **kw):
        ids.append(kw["schedule_id"])

    monkeypatch.setattr(jobs, "_run_schedule", one)
    monkeypatch.setattr(api, "enqueue", enqueue)
    return ids


def _used(fake) -> int:  # noqa: F811
    return fake.t("user_daily_usage")[0]["schedule_runs"]


async def _refused(call) -> HTTPException:
    with pytest.raises(HTTPException) as e:
        await call
    return e.value


# ------------------------------------------------------------------ runs per day
@pytest.mark.parametrize("migrated", [True, False])
async def test_daily_limit_stops_cron_and_run_now(fake, ran, monkeypatch, migrated):  # noqa: F811
    if not migrated:
        async def missing(fn, args=None):
            raise DBError(404, '{"code":"PGRST202"}', f"rpc {fn}")
        monkeypatch.setattr(postgrest.db, "rpc", missing)
    s = await _schedule(fake)
    await jobs.run_schedule({}, schedule_id=s["id"])
    assert ran == [s["id"]] and _used(fake) == 1
    fake.t("user_daily_usage")[0]["schedule_runs"] = RUNS_PER_DAY - 1
    await jobs.run_schedule({}, schedule_id=s["id"], manual=True)
    fake.t("schedules")[0]["next_run_at"] = None
    await jobs.run_schedule({}, schedule_id=s["id"])
    assert len(ran) == 2 and _used(fake) == RUNS_PER_DAY
    assert fake.t("schedules")[0]["next_run_at"]  # it goes on tomorrow
    e = await _refused(api.run_now(s["id"], user=ME))
    assert e.status_code == 429 and 0 < int(e.headers["Retry-After"]) <= 86400


@pytest.mark.parametrize("plan", ["free", "pro"])
async def test_ten_runs_a_day_on_every_plan(fake, ran, monkeypatch, plan):  # noqa: F811
    pushed = []

    async def push(*a, **kw):
        pushed.append(a)

    monkeypatch.setattr(jobs, "notify_and_push", push)
    fake.t("profiles")[0]["plan"] = plan
    schedules = [await _schedule(fake, frequency="custom", cron_expression="0 * * * *") for _ in range(4)]
    for n in range(14):
        fake.t("schedules")[n % 4]["next_run_at"] = None
        await jobs.run_schedule({}, schedule_id=schedules[n % 4]["id"])
    assert len(ran) == 10 == _used(fake)
    # the 4 skipped runs: nothing written, nobody disturbed, and the next one is planned
    assert not pushed and not fake.t("schedule_runs") and not fake.t("messages")
    assert all(s["next_run_at"] and s["is_active"] for s in fake.t("schedules"))
    e = await _refused(api.run_now(schedules[0]["id"], user=ME))
    assert e.status_code == 429 and e.detail == "You have used all 10 checks for today. Try again tomorrow."


async def test_a_finished_search_keeps_the_counted_runs(fake):  # noqa: F811
    assert await repo.claim_schedule_run(USER, 5)
    await repo.bump_usage(USER, searches=1)
    assert _used(fake) == 1 and fake.t("user_daily_usage")[0]["searches"] == 1


# ------------------------------------------------------------------ run now
async def test_run_now_cooldown(fake, ran):  # noqa: F811
    s = await _schedule(fake)
    got = await asyncio.gather(*(api.run_now(s["id"], user=ME) for _ in range(5)), return_exceptions=True)
    assert [g for g in got if g == {"queued": True}] == [{"queued": True}] and ran == [s["id"]]
    refused = [g for g in got if isinstance(g, HTTPException)]
    assert len(refused) == 4 and {g.status_code for g in refused} == {429}
    assert refused[0].headers["Retry-After"] == str(RUN_NOW_COOLDOWN_S)
    fake.t("schedules")[0]["last_run_at"] = (datetime.now(UTC) - timedelta(seconds=RUN_NOW_COOLDOWN_S + 5)).isoformat()
    assert await api.run_now(s["id"], user=ME) == {"queued": True}


async def test_run_now_while_running(fake, ran):  # noqa: F811
    s = await _schedule(fake)
    await fake.insert("schedule_runs", {"schedule_id": s["id"], "user_id": USER, "status": "running"})
    e = await _refused(api.run_now(s["id"], user=ME))
    assert e.status_code == 429 and e.headers["Retry-After"] == "60" and not ran
    # a run that died with its worker does not block for ever
    fake.t("schedule_runs")[0]["created_at"] = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    assert await api.run_now(s["id"], user=ME) == {"queued": True}


# ------------------------------------------------------------------ the rules of the API
FULL = "You can have 4 scheduled checks. Delete or pause one first."


@pytest.mark.parametrize("plan", ["free", "pro"])
async def test_four_active_schedules_on_every_plan(fake, monkeypatch, plan):  # noqa: F811
    monkeypatch.setenv("FREE_MAX_SCHEDULES", "3")  # an old value in the environment changes nothing
    api_new = ScheduleCreate(title="t", prompt="sony xm5")
    fake.t("profiles")[0]["plan"] = plan
    for _ in range(4):
        await api.create_schedule(api_new, user=ME)
    e = await _refused(api.create_schedule(api_new, user=ME))
    assert (e.status_code, e.detail) == (402, FULL)
    paused = await api.create_schedule(ScheduleCreate(title="t", prompt="sony xm5", is_active=False), user=ME)
    e = await _refused(api.update_schedule(paused["id"], ScheduleUpdate(is_active=True), user=ME))
    assert (e.status_code, e.detail) == (402, FULL)
    active = fake.t("schedules")[0]["id"]  # changing an active one is always possible
    assert (await api.update_schedule(active, ScheduleUpdate(title="new", is_active=True), user=ME))["title"] == "new"
    await api.update_schedule(active, ScheduleUpdate(is_active=False), user=ME)  # room for one again
    assert (await api.update_schedule(paused["id"], ScheduleUpdate(is_active=True), user=ME))["is_active"]


async def test_a_user_with_more_than_four_can_still_pause(fake):  # noqa: F811
    rows = [await _schedule(fake) for _ in range(6)]
    got = await api.update_schedule(rows[0]["id"], ScheduleUpdate(is_active=False), user=ME)
    assert got["is_active"] is False


async def test_chat_confirmation_says_why(fake):  # noqa: F811
    for _ in range(4):
        await _schedule(fake)
    msg = (await fake.insert("messages", {"user_id": USER, "role": "assistant", "conversation_id": "c", "metadata": {
        "type": "schedule_confirm", "state": "pending", "schedule": {"title": "t", "prompt": "sony xm5"}}}))[0]
    e = await _refused(messages.schedule_decision(msg["id"], messages.Decision(accept=True), user=ME))
    assert (e.status_code, e.detail) == (402, FULL)
    assert fake.t("messages")[0]["metadata"]["state"] == "pending"  # it can be accepted later


async def test_the_database_limit_is_the_same_answer(fake, monkeypatch):  # noqa: F811
    async def refuse(*a, **kw):
        raise DBError(402, '{"code":"PT402","message":"You can have 4 scheduled checks."}', "write schedules")

    paused = await _schedule(fake, is_active=False)
    monkeypatch.setattr(postgrest.db, "insert", refuse)
    monkeypatch.setattr(postgrest.db, "update", refuse)
    for call in (api.create_schedule(ScheduleCreate(title="t", prompt="sony xm5"), user=ME),
                 api.update_schedule(paused["id"], ScheduleUpdate(is_active=True), user=ME)):
        e = await _refused(call)
        assert (e.status_code, e.detail) == (402, FULL)


@pytest.mark.parametrize("cron", ["*/30 * * * *", "0,1 0,5 * * *", "0-1 9 * * *", "* * * * * *", "0 9 * * * *",
                                  "@hourly", "R * * * *", "0 0 31 2 *", ""])
def test_custom_schedules_run_at_most_once_per_hour(cron):
    with pytest.raises(ValueError):
        validate_schedule("custom", [], cron, "UTC")


def test_hourly_is_allowed():
    validate_schedule("custom", [], "0 * * * *", "UTC")


# ------------------------------------------------------------------ the scheduler
async def test_one_bad_row_does_not_stop_the_scheduler(fake, ran, monkeypatch):  # noqa: F811
    bad = await _schedule(fake, timezone="x")
    stuck = await _schedule(fake, frequency="custom", cron_expression="nonsense", last_run_at="2020-01-01T00:00:00Z")
    good = await _schedule(fake)
    due = await _schedule(fake, timezone="x")
    rpc = fake.rpc

    async def claim(fn, args=None):
        return [due, good] if fn == "claim_due_schedules" else await rpc(fn, args)

    monkeypatch.setattr(postgrest.db, "rpc", claim)
    assert await jobs.scheduler_tick({}) == 2
    rows = {r["id"]: r for r in fake.t("schedules")}
    assert good["id"] in ran and rows[good["id"]]["next_run_at"] and rows[good["id"]]["is_active"]
    for s in (bad, stuck, due):
        assert rows[s["id"]]["is_active"] is False and rows[s["id"]]["next_run_at"] is None


async def test_a_row_that_turns_bad_during_its_run_is_switched_off(fake, ran):  # noqa: F811
    s = await _schedule(fake, timezone="x")
    await jobs.run_schedule({}, schedule_id=s["id"])
    assert ran == [s["id"]] and fake.t("schedules")[0]["is_active"] is False


async def test_a_database_error_switches_nothing_off(fake, ran, monkeypatch):  # noqa: F811
    first, second = await _schedule(fake), await _schedule(fake)
    update = fake.update

    async def flaky(table, values, filters, **kw):
        if filters.get("id") == f"eq.{first['id']}":
            raise DBError(503, "down", "update")
        return await update(table, values, filters, **kw)

    monkeypatch.setattr(postgrest.db, "update", flaky)
    await jobs.scheduler_tick({})
    rows = fake.t("schedules")
    assert rows[0]["is_active"] and rows[1]["id"] == second["id"] and rows[1]["next_run_at"]
