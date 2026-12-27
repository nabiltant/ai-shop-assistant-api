"""arq worker entrypoint (production):  arq app.workers.settings.WorkerSettings"""

import logging

from arq import cron
from arq.connections import RedisSettings
from arq.worker import func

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


def functions() -> list:
    """Every job; the one-time store setup (learn + test, one Hermes turn at a time) gets more than `job_timeout`."""
    slow = {"setup_local_store": get_settings().setup_timeout_s + 900}
    return [func(f, name=name, timeout=slow[name]) if name in slow else f for name, f in jobs.JOBS.items()]


class WorkerSettings:
    functions = functions()
    cron_jobs = [
        cron(jobs.scheduler_tick, second=0, run_at_startup=True),  # every minute
        cron(jobs.repair_tick, weekday="mon", hour=3, minute=7),  # once a week: it spends Hermes tokens
        cron(jobs.markets_tick, minute={3, 18, 33, 48}),
        cron(jobs.deals_tick, minute=5),  # the daily deal at local noon
        # price tracking re-prices tracked products (may use Hermes): off unless PRICE_TRACKING=true
        *([cron(jobs.tracker_tick, minute={0, 15, 30, 45})] if get_settings().price_tracking else []),
    ]
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url or "redis://localhost:6379/0")
    on_startup = startup
    on_shutdown = shutdown
    max_jobs = 50
    job_timeout = 600
    keep_result = 60
