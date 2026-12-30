import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api import (
    account,
    admin,
    chat,
    device,
    health,
    links,
    messages,
    pages,
    public,
    push,
    schedules,
    searches,
    support,
)
from app.config import get_settings
from app.core import fx, photo_search
from app.core.body_limit import BodyLimit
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
    if s.environment == "production" and not (s.apple_team_id and s.apple_key_id and s.apple_private_key):
        log.warning("APPLE_TEAM_ID / APPLE_KEY_ID / APPLE_PRIVATE_KEY missing: deleting an account will not "
                    "cancel its Apple login (an App Store rule)")
    loops.append(asyncio.create_task(fx.ensure_fresh()))  # live exchange rates, without delaying startup
    if s.image_search and not s.image_search_enabled:
        log.warning("photo search stays off: HERMES_VISION_URL and HERMES_VISION_API_KEY must be set, and be different "
                    "from HERMES_URL and HERMES_API_KEY")
    yield
    for t in loops:
        t.cancel()
    await photo_search.close()
    await queue.close()
    await close_all()


app = FastAPI(title="AI Shop Assistant API", version="0.1.0", lifespan=lifespan)

app.add_middleware(BodyLimit)  # before CORS: its answers get the CORS headers too

_settings = get_settings()
if _settings.cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_settings.cors_origins,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type"],
    )


@app.exception_handler(RequestValidationError)
async def bad_request(request: Request, exc: RequestValidationError) -> JSONResponse:
    """The chat shows `detail` to the user: one easy sentence. The default answer also repeats the input (the photo)."""
    if request.url.path != "/v1/chat":
        return await request_validation_exception_handler(request, exc)
    where = {str(part) for e in exc.errors() for part in e.get("loc", ())}
    if "image" in where:
        detail = photo_search.BAD_IMAGE
    elif "message" in where:
        detail = "The message must be text with 2000 characters or less."
    else:
        detail = "The request is not valid."
    return JSONResponse(status_code=422, content={"detail": detail})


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
app.include_router(push.router)
app.include_router(support.router)
app.include_router(account.router)
app.include_router(pages.router)
