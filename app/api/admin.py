from fastapi import APIRouter, Depends, status
from pydantic import BaseModel

from app.agent import setup as agent_setup
from app.db.postgrest import db
from app.deps import require_admin
from app.workers.queue import enqueue

router = APIRouter(prefix="/v1/admin", tags=["admin"], dependencies=[Depends(require_admin)])


class SetupRequest(BaseModel):
    only: list[str] | None = None
    reinstall: bool = False


@router.get("/setup/check")
async def setup_check() -> dict:
    """Hermes reachable + key valid, Supabase reachable, migration applied."""
    try:
        return {"ok": True} | await agent_setup.check()
    except agent_setup.SetupError as e:
        return {"ok": False, "error": str(e)}


@router.post("/setup", status_code=status.HTTP_202_ACCEPTED)
async def run_setup(body: SetupRequest | None = None) -> dict:
    """Background version of `python -m app.agent all`: install api-anything via Hermes, learn + test stores."""
    b = body or SetupRequest()
    await enqueue("agent_setup", only=b.only, reinstall=b.reinstall)
    return {"queued": True}


@router.post("/providers/{provider_id}/learn", status_code=status.HTTP_202_ACCEPTED)
async def learn(provider_id: str) -> dict:
    """Re-learn + re-test one store (e.g. after its site changed)."""
    await enqueue("learn_provider", provider_id=provider_id)
    return {"queued": True}


@router.get("/setup/status")
async def setup_status() -> list[dict]:
    return await agent_setup.status_rows()


@router.get("/stats")
async def stats() -> dict:
    """Executor mix and failure rate over the last 500 research tasks (are we saving tokens?)."""
    rows = await db.select("agent_tasks", columns="executor,status,provider_id,duration_ms,tokens_used",
                           order="created_at.desc", limit=500)
    mix: dict[str, int] = {}
    for r in rows:
        key = r["executor"] or r["status"]
        mix[key] = mix.get(key, 0) + 1
    done = [r for r in rows if r["duration_ms"]]
    return {
        "tasks": len(rows),
        "mix": mix,
        "avg_ms": int(sum(r["duration_ms"] for r in done) / len(done)) if done else None,
        "tokens": sum(r["tokens_used"] or 0 for r in rows),
    }
