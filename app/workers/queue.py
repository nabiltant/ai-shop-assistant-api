"""enqueue(): Redis/arq when REDIS_URL is set, otherwise run the job inline as an asyncio task (dev mode)."""

import asyncio
import logging

from app.config import get_settings

log = logging.getLogger(__name__)

_pool = None
_inline_tasks: set[asyncio.Task] = set()


async def _arq_pool():
    global _pool
    if _pool is None:
        from arq import create_pool
        from arq.connections import RedisSettings

        _pool = await create_pool(RedisSettings.from_dsn(get_settings().redis_url))
    return _pool


async def enqueue(job: str, *, _job_id: str | None = None, _defer_by: float | None = None, **kwargs) -> None:
    """`_job_id`: arq runs one job per id at a time (deduplication; also kept for `keep_result` seconds)."""
    if get_settings().redis_url:
        extra = {k: v for k, v in (("_job_id", _job_id), ("_defer_by", _defer_by)) if v is not None}
        await (await _arq_pool()).enqueue_job(job, **kwargs, **extra)
        return
    from app.workers.jobs import JOBS

    async def _run() -> None:
        try:
            await JOBS[job]({}, **kwargs)
        except Exception:
            log.exception("inline job %s failed", job)

    t = asyncio.create_task(_run(), name=f"job:{job}")
    _inline_tasks.add(t)
    t.add_done_callback(_inline_tasks.discard)


async def _loop(job: str, every_s: int, first_delay_s: int) -> None:
    from app.workers.jobs import JOBS

    await asyncio.sleep(first_delay_s)
    while True:
        try:
            await JOBS[job]({})
        except Exception:
            log.exception("periodic job %s failed", job)
        await asyncio.sleep(every_s)


def start_inline_loops() -> list[asyncio.Task]:
    """Dev mode only: scheduler (1 min), repair (1 week, never right after a restart), markets (15 min) and, when
    PRICE_TRACKING=true, tracker (15 min) inside the API process."""
    week = 7 * 24 * 3600
    loops = [
        asyncio.create_task(_loop("scheduler_tick", 60, 5)),
        asyncio.create_task(_loop("repair_tick", week, week)),
        asyncio.create_task(_loop("markets_tick", 900, 90)),
        asyncio.create_task(_loop("deals_tick", 900, 60)),
    ]
    if get_settings().price_tracking:
        loops.append(asyncio.create_task(_loop("tracker_tick", 900, 30)))
    return loops


async def close() -> None:
    global _pool
    if _pool is not None:
        await _pool.aclose()
        _pool = None
