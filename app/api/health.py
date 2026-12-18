from fastapi import APIRouter

from app.config import get_settings
from app.core import fx
from app.db.postgrest import db

router = APIRouter(tags=["health"])


@router.get("/health")
async def health(deep: bool = False) -> dict:
    s = get_settings()
    out: dict = {
        "ok": True,
        "environment": s.environment,
        "queue": "redis" if s.redis_url else "inline",
        "hermes_mode": s.hermes_mode,
        "api_anything": s.api_anything_enabled,
        "llm": s.llm_enabled,
        "llm_model": s.llm_model if s.llm_enabled else None,  # never the key
        "proxy": bool(s.proxy_url_template),
        "fx_date": fx.rates_date(),  # date of the exchange rates in use, or "static"
    }
    if deep:
        try:
            out["providers"] = len(await db.select("providers", columns="id"))
            out["supabase"] = "ok"
        except Exception as e:  # noqa: BLE001
            out["ok"], out["supabase"] = False, f"error: {type(e).__name__}"
    return out
