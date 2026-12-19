from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel

from app.agent import onboard
from app.agent import setup as agent_setup
from app.core import markets, provider_docs
from app.core.regions import cc
from app.db.postgrest import db, eq, in_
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


@router.get("/providers/docs")
async def provider_docs_index(refresh: bool = False) -> dict:
    """Index of the per-store documentation agents read (one entry per store). `?refresh=true` rebuilds every doc
    from live state first. Declared before `/providers/{provider_id}/doc` so `docs` is never taken as an id."""
    if refresh:
        await provider_docs.refresh_all()
    return {"docs": await provider_docs.index(),
            "note": "GET /v1/admin/providers/{id}/doc returns one store's markdown (?format=json for the data)"}


@router.get("/providers/{provider_id}/doc", response_model=None)
async def provider_doc(provider_id: str, format: str = Query(default="markdown", pattern="^(markdown|json)$"),
                       refresh: bool = False) -> Response | dict:
    """One store's documentation for agents: how it loads, where it serves, languages / currencies, shipping,
    health and known quirks (markdown by default, `?format=json` for the same facts as data)."""
    row = await provider_docs.refresh(provider_id, force=True) if refresh else await provider_docs.get(provider_id)
    if not row:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown provider")
    if format == "json":
        return {"provider_id": provider_id, "updated_at": row.get("updated_at"), "data": row.get("data")}
    return Response(content=row.get("markdown") or "", media_type="text/markdown; charset=utf-8")


class OnboardRequest(BaseModel):
    country: str
    force: bool = False  # bypass the cooldown / a stuck pending row (the token budget still applies)
    ignore_budget: bool = False  # also bypass the rolling-24h Hermes token budget


@router.get("/markets")
async def list_markets(country: str | None = Query(default=None, min_length=2, max_length=2)) -> dict:
    """Store markets (status / via / counters per store and country, `why_not_active`: the reason a store is not
    promoted - see also `last_error` and `notes`, e.g. `needs_extractor`), the country onboarding rows and the
    GLOBAL Hermes token budget (`budget`: used / reserved / remaining / per-country spend).
    `?country=MA` shows the markets that serve Morocco (its own + global ones)."""
    if not markets.available():
        return {"available": False, "markets": [], "onboarding": [],
                "note": "provider_markets missing: apply 20261220000000_provider_markets.sql"}
    try:
        filters = {"country": in_([cc(country), "*"])} if country else {}
        rows = await db.select("provider_markets", filters=filters, order="priority.asc")
        ob = await db.select("country_onboarding", filters={"country": eq(cc(country))} if country else {},
                             order="requested_at.desc")
    except Exception as e:  # noqa: BLE001
        markets._mark_down(e)
        return {"available": False, "markets": [], "onboarding": [], "note": str(e)[:300]}
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    rows = [{**r, "why_not_active": markets.why_not_active(r)} for r in rows]
    return {"available": True, "country": cc(country) or None, "counts": counts, "markets": rows, "onboarding": ob,
            "budget": await onboard.budget_state(),
            "note": "budget = GLOBAL Hermes tokens over the last 24h (used / reserved / remaining, by_country); "
                    "why_not_active, last_error and notes explain why a store is not promoted"}


@router.get("/markets/violations")
async def market_violations() -> dict:
    """LOCAL market rows that break the home-country rule (a foreign store registered as a local store of a country:
    kleinanzeigen_de / leboncoin_fr for Morocco). Read only; `POST /markets/audit` repairs them (markets_tick does it
    every 15 minutes anyway: classifieds are deleted, other foreign stores demoted to affinity rows)."""
    if not markets.available():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "provider_markets tables are not available")
    found = await markets.audit_foreign_locals(fix=False)
    return {"count": len(found), "violations": found,
            "rule": "a local row of country X needs a store whose home country (provider country / TLD / classifieds "
                    "table) is X or one of its aliases; classifieds are home-country only"}


@router.post("/markets/audit")
async def market_audit() -> dict:
    """Repair the violations listed by GET /markets/violations (delete / demote to affinity); returns what was done."""
    if not markets.available():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "provider_markets tables are not available")
    done = await markets.audit_foreign_locals(fix=True)
    return {"fixed": len(done), "actions": done}


@router.post("/markets/onboard", status_code=status.HTTP_202_ACCEPTED)
async def onboard_country(body: OnboardRequest) -> dict:
    """Queue a discovery run for one country. `force` bypasses the cooldown (a finished / failed / pending row
    is claimed again); `ignore_budget` also skips the rolling-24h token budget (see GET /markets `budget`)."""
    c = cc(body.country)
    if len(c) != 2 or not c.isalpha():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "country must be an ISO-2 code")
    if not markets.available():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "provider_markets tables are not available")
    queued = await onboard.request_onboarding(c, force=body.force, ignore_budget=body.ignore_budget)
    return {"queued": queued, "country": c,
            "note": None if queued else "cooldown active or already pending / running (use force: true)"}
