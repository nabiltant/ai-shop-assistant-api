import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api import admin, chat, device, health, links, messages, public, schedules, searches
from app.config import get_settings
from app.core import fx
from app.core.http import close_all
from app.db.postgrest import DBError
from app.workers import queue

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    loops = []
    if s.inline_worker and not s.redis_url:
        loops = queue.start_inline_loops()
        log.info("inline worker mode: scheduler/tracker loops running in the API process")
    if not s.supabase_url or not s.supabase_service_role_key:
        log.warning("SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY missing: database calls will fail")
    loops.append(asyncio.create_task(fx.ensure_fresh()))  # live exchange rates, without delaying startup
    yield
    for t in loops:
        t.cancel()
    await queue.close()
    await close_all()


app = FastAPI(title="AI Shop Assistant API", version="0.1.0", lifespan=lifespan)

_settings = get_settings()
if _settings.cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_settings.cors_origins,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type"],
    )


@app.exception_handler(DBError)
async def db_error(_: Request, exc: DBError) -> JSONResponse:
    log.error("database error: %s", exc)
    return JSONResponse(status_code=502, content={"detail": "database error"})


app.include_router(health.router)
app.include_router(chat.router)
app.include_router(messages.router)
app.include_router(searches.router)
app.include_router(schedules.router)
app.include_router(admin.router)
app.include_router(links.router)
app.include_router(public.router)
app.include_router(device.router)
