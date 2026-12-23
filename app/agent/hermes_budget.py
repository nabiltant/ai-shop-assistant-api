"""Global, atomic Hermes token budget (the owner pays for these tokens).

Every Hermes call made on behalf of country onboarding / market repair goes through `call(kind)`:
  1. the kill switch (ONBOARD_COUNTRIES=false) and the per-run cap (ONBOARD_MAX_TOKENS_PER_RUN) are checked;
  2. an ESTIMATE (ONBOARD_SCOUT_ESTIMATE_TOKENS / ONBOARD_CALL_ESTIMATE_TOKENS) is RESERVED atomically in ONE shared
     counter (Redis Lua script when REDIS_URL is set - shared by every worker -, else process memory under a lock).
     The reservation is refused when spent(24h) + reserved + estimate > ONBOARD_DAILY_TOKEN_BUDGET;
  3. after the call the reservation is released and the ACTUAL tokens are added to the hourly spend buckets
     (a failed call is charged half of its estimate: the agent may have burned tokens before failing).
So the total can only exceed the budget by one call's overshoot (actual - estimate), never by a whole run, and
concurrent runs of different countries share the same counter. `onboarding_lock()` additionally lets only ONE
onboarding run work at a time across the whole system.
"""

import asyncio
import contextlib
import contextvars
import logging
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field

from app.config import get_settings

log = logging.getLogger(__name__)

HOUR = 3600
WINDOW_H = 24
_RESERVED_KEY = "hermes:budget:reserved"
_LOCK_KEY = "hermes:onboard:lock"
LOCK_TTL_S = 1800

_LUA_RESERVE = """
local est, budget = tonumber(ARGV[1]), tonumber(ARGV[2])
local used = tonumber(redis.call('GET', KEYS[1]) or '0')
for i = 2, #KEYS do
  for _, v in ipairs(redis.call('HVALS', KEYS[i])) do used = used + tonumber(v) end
end
if used + est > budget then return 0 end
redis.call('INCRBY', KEYS[1], est)
redis.call('EXPIRE', KEYS[1], 7200)
return 1
"""
_LUA_UNLOCK = "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end return 0"


class BudgetExhausted(Exception):
    """No Hermes call may start now (daily budget, per-run cap or kill switch). Never a failure of the store."""


# ------------------------------------------------------------------------------------------- storage
_mem_spent: dict[int, dict[str, int]] = defaultdict(dict)  # hour bucket -> country -> tokens
_mem_reserved = 0
_mem_guard: asyncio.Lock | None = None
_mem_onboard_lock: asyncio.Lock | None = None
_turn: asyncio.Semaphore | None = None  # Hermes calls take turns inside one process (see call())
_mem_onboard_owner: str | None = None


def reset() -> None:
    global _mem_reserved, _mem_guard, _mem_onboard_lock, _mem_onboard_owner, _turn
    _turn = None
    _mem_spent.clear()
    _mem_reserved = 0
    _mem_guard = _mem_onboard_lock = None
    _mem_onboard_owner = None


def _bucket(now: float | None = None) -> int:
    return int((now if now is not None else time.time()) // HOUR)


def _bkey(b: int) -> str:
    return f"hermes:budget:spent:{b}"


def _window(now: float | None = None) -> list[int]:
    cur = _bucket(now)
    return [cur - i for i in range(WINDOW_H)]


async def _redis():
    if not get_settings().redis_url:
        return None
    from app.workers.queue import _arq_pool

    return await _arq_pool()


def _guard() -> asyncio.Lock:
    global _mem_guard
    if _mem_guard is None:
        _mem_guard = asyncio.Lock()
    return _mem_guard


async def snapshot() -> dict:
    """{spent, reserved, by_country} over the rolling 24 h window (the shared counter, not the DB rows)."""
    r = await _redis()
    by: dict[str, int] = defaultdict(int)
    if r is not None:
        for b in _window():
            for k, v in (await r.hgetall(_bkey(b))).items():
                by[k.decode() if isinstance(k, bytes) else k] += int(v)
        reserved = int((await r.get(_RESERVED_KEY)) or 0)
    else:
        for b in _window():
            for k, v in _mem_spent.get(b, {}).items():
                by[k] += v
        reserved = _mem_reserved
    return {"spent": sum(by.values()), "reserved": max(reserved, 0), "by_country": dict(by)}


async def _reserve(est: int, budget: int) -> bool:
    global _mem_reserved
    r = await _redis()
    if r is not None:
        keys = [_RESERVED_KEY, *(_bkey(b) for b in _window())]
        return bool(await r.eval(_LUA_RESERVE, len(keys), *keys, est, budget))
    async with _guard():
        used = sum(sum(_mem_spent.get(b, {}).values()) for b in _window()) + _mem_reserved
        if used + est > budget:
            return False
        _mem_reserved += est
        return True


async def _settle(est: int, actual: int, country: str) -> None:
    global _mem_reserved
    r = await _redis()
    if r is not None:
        await r.decrby(_RESERVED_KEY, est)
        if actual > 0:
            b = _bkey(_bucket())
            await r.hincrby(b, country, actual)
            await r.expire(b, (WINDOW_H + 2) * HOUR)
        return
    async with _guard():
        _mem_reserved = max(_mem_reserved - est, 0)
        if actual > 0:
            d = _mem_spent[_bucket()]
            d[country] = d.get(country, 0) + actual


async def floor_to(tokens: int) -> None:
    """The counter never says less than the recorded history (Redis flushed / first deploy): top it up."""
    snap = await snapshot()
    if tokens > snap["spent"]:
        await _settle(0, tokens - snap["spent"], "history")


async def state() -> dict:
    """Budget view for the admin: {budget, used, reserved, remaining, by_country, window_hours}."""
    s, snap = get_settings(), await snapshot()
    budget = s.onboard_daily_token_budget
    return {"budget": budget, "used": snap["spent"], "reserved": snap["reserved"],
            "remaining": max(budget - snap["spent"] - snap["reserved"], 0), "by_country": snap["by_country"],
            "max_tokens_per_run": s.onboard_max_tokens_per_run, "window_hours": WINDOW_H,
            "kill_switch": kill_switch_on()}


# ------------------------------------------------------------------------------------------- runs
@dataclass
class Run:
    country: str
    max_tokens: int
    ignore_budget: bool = False
    spent: int = 0
    calls: int = 0
    stopped: str | None = field(default=None)  # why the run had to stop (shown in country_onboarding.error)


_current: contextvars.ContextVar[Run | None] = contextvars.ContextVar("hermes_run", default=None)


def current() -> Run | None:
    return _current.get()


@contextlib.contextmanager
def run(country: str, *, ignore_budget: bool = False, max_tokens: int | None = None):
    """Every Hermes call made inside (including asyncio tasks created inside) is metered against this run."""
    r = Run(country, max_tokens if max_tokens is not None else get_settings().onboard_max_tokens_per_run,
            ignore_budget)
    tok = _current.set(r)
    try:
        yield r
    finally:
        _current.reset(tok)


def estimate(kind: str) -> int:
    s = get_settings()
    if kind == "snapshot":
        return s.snapshot_estimate_tokens
    return s.onboard_scout_estimate_tokens if kind == "scout" else s.onboard_call_estimate_tokens


def kill_switch_on() -> bool:
    return not get_settings().onboard_countries


async def check(kind: str = "learn") -> int:
    """Raise BudgetExhausted unless a call of this kind could start now (no reservation). Returns the estimate."""
    s, r, est = get_settings(), current(), estimate(kind)
    if kill_switch_on():
        raise BudgetExhausted("ONBOARD_COUNTRIES=false (kill switch)")
    if r and not r.ignore_budget:
        if r.spent + est > r.max_tokens:
            r.stopped = f"per-run token cap reached ({r.spent} of {r.max_tokens})"
            raise BudgetExhausted(r.stopped)
        snap = await snapshot()
        if snap["spent"] + snap["reserved"] + est > s.onboard_daily_token_budget:
            r.stopped = (f"daily token budget reached (used {snap['spent']} + reserved {snap['reserved']} "
                         f"of {s.onboard_daily_token_budget})")
            raise BudgetExhausted(r.stopped)
    return est


_in_call: contextvars.ContextVar[bool] = contextvars.ContextVar("hermes_in_call", default=False)


@contextlib.asynccontextmanager
async def call(kind: str):
    """Wrap ONE Hermes call. Yields a holder; set `holder.tokens = actual` when the call returned. Outside a
    `run(...)` scope (CLI / admin setup) nothing is metered. Nested calls (a metered call inside one) count once.
    Metered calls take turns (one at a time per process): each one reserves against the REAL spend of the previous
    one, so the total exceeds the budget by at most ONE call's overshoot (actual - estimate), not by every
    in-flight call's."""
    global _turn
    r = current()
    holder = type("Held", (), {"tokens": None})()
    if r is None or _in_call.get():
        yield holder
        return
    if _turn is None:
        _turn = asyncio.Semaphore(1)
    async with _turn:
        est = await check(kind)
        s = get_settings()
        reserved = 0 if r.ignore_budget else est
        if reserved and not await _reserve(est, s.onboard_daily_token_budget):
            r.stopped = (f"daily token budget reached (limit {s.onboard_daily_token_budget}, "
                         f"estimate {est} does not fit)")
            raise BudgetExhausted(r.stopped)
        tok = _in_call.set(True)
        ok = False
        try:
            yield holder
            ok = True
        finally:
            _in_call.reset(tok)
            # 0 = the usage was not reported, never a free call
            actual = int(holder.tokens or 0) or (est if ok else est // 2)
            r.spent += actual
            r.calls += 1
            await _settle(reserved, actual, r.country)
            log.info("hermes call %s (%s): %d tokens (estimate %d); run %d of %d", kind, r.country, actual, est,
                     r.spent, r.max_tokens)


# ------------------------------------------------------------------------------------------- one run at a time
@contextlib.asynccontextmanager
async def onboarding_lock():
    """Only ONE onboarding run works at a time system-wide. Yields True when acquired, False when another run holds
    it (the caller defers itself). Redis lock expires after LOCK_TTL_S so a crashed worker never blocks forever."""
    global _mem_onboard_lock, _mem_onboard_owner
    token = uuid.uuid4().hex
    rd = await _redis()
    if rd is not None:
        got = bool(await rd.set(_LOCK_KEY, token, nx=True, ex=LOCK_TTL_S))
        try:
            yield got
        finally:
            if got:
                await rd.eval(_LUA_UNLOCK, 1, _LOCK_KEY, token)
        return
    if _mem_onboard_lock is None:
        _mem_onboard_lock = asyncio.Lock()
    if _mem_onboard_lock.locked():
        yield False
        return
    await _mem_onboard_lock.acquire()
    _mem_onboard_owner = token
    try:
        yield True
    finally:
        _mem_onboard_owner = None
        _mem_onboard_lock.release()
