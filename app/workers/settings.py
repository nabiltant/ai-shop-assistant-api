"""arq worker entrypoint (production):  arq app.workers.settings.WorkerSettings"""

import logging

from arq import cron
from arq.connections import RedisSettings

from app.config import get_settings
from app.core import fx
from app.core.http import close_all
from app.workers import jobs

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


async def startup(ctx) -> None:
    await fx.ensure_fresh()
    logging.getLogger(__name__).info("worker started (fx rates: %s)", fx.rates_date())


async def shutdown(ctx) -> None:
    await close_all()


class WorkerSettings:
    functions = list(jobs.JOBS.values())
    cron_jobs = [
        cron(jobs.scheduler_tick, second=0, run_at_startup=True),  # every minute
        cron(jobs.tracker_tick, minute={0, 15, 30, 45}),
        cron(jobs.repair_tick, minute=7),
        cron(jobs.markets_tick, minute={3, 18, 33, 48}),
    ]
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url or "redis://localhost:6379/0")
    on_startup = startup
    on_shutdown = shutdown
    max_jobs = 50
    job_timeout = 600
    keep_result = 60
