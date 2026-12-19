"""One-time agent setup, driven through Hermes:

  check   -> Hermes reachable + key valid, Supabase reachable, DB migration applied
  install -> Hermes creates the project folder, clones + builds api-anything, registers it as its tool
  learn   -> per store (in parallel): Hermes reuses/learns a SEARCH op and a PRODUCT op with api-anything
  test    -> per store: Hermes calls those ops with the CLI only; we validate the data ourselves
             and save the verdict: active | partial | blocked | failed (blocked = fix later with a proxy)

Every step is logged in public.agent_setup_runs; results land in providers + provider_operations.
"""

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError

from app.agent import hermes_budget, prompts
from app.agent import hermes_client as hc
from app.config import get_settings
from app.core import provider_docs
from app.core.executors.api_anything import arg_value, normalize
from app.core.schemas import DiscoverResult, PriceResult
from app.db import repo
from app.db.postgrest import DBError, db, eq, in_

log = logging.getLogger(__name__)

SESSION_KEY = "ai-shop-assistant-setup"
BLOCKED_CLASSES = {"blocked", "challenge", "auth", "forbidden", "captcha"}
EXAMPLES = {
    "DE": ["Bluetooth Kopfhörer", "Laptop", "Kaffeemaschine"],
    "FR": ["casque bluetooth", "ordinateur portable", "machine à café"],
    None: ["wireless headphones", "laptop", "coffee maker"],
}
DEFAULT_ARG = {"discover": "query"}
PRODUCT_TASKS = ("price", "images", "specs", "reviews")

Emit = Callable[[str], None]


class SetupError(RuntimeError):
    pass


def examples_for(provider: dict) -> list[str]:
    return EXAMPLES.get((provider.get("country") or "").upper() or None, EXAMPLES[None])


# --------------------------------------------------------------------------- logging to agent_setup_runs
async def _log_start(step: str, provider_id: str | None = None) -> str | None:
    try:
        row = await db.insert("agent_setup_runs", {"step": step, "provider_id": provider_id})
        return row[0]["id"]
    except DBError as e:
        log.warning("could not log setup run (migration applied?): %s", e)
        return None


async def _log_end(run_id: str | None, status: str, *, output: Any = None, error: str | None = None,
                   tokens: int = 0, t0: float = 0) -> None:
    if not run_id:
        return
    try:
        await db.update("agent_setup_runs", {
            "status": status, "output": output, "error": (error or None) and error[:2000], "tokens_used": tokens,
            "duration_ms": int((time.monotonic() - t0) * 1000), "finished_at": repo.now_iso(),
        }, {"id": eq(run_id)})
    except DBError as e:
        log.warning("could not finish setup run log: %s", e)


async def _ask(prompt: str, *, timeout: float, session: str = SESSION_KEY,
               on_text: Emit | None = None, kind: str = "learn") -> tuple[Any, int, str]:
    """One Hermes turn. Inside `hermes_budget.run(...)` (country onboarding / repair) the call is metered: an
    estimate is reserved first (BudgetExhausted when it does not fit), the real tokens are accounted after."""
    messages = [{"role": "system", "content": prompts.SETUP_SYSTEM}, {"role": "user", "content": prompt}]
    async with hermes_budget.call(kind) as held:
        text, tokens = await hc.chat(messages, timeout=timeout, session_key=session, on_text=on_text)
        held.tokens = tokens
    try:
        return hc.parse_json(text), tokens, text
    except Exception as e:
        raise SetupError(f"Hermes did not return result JSON. Last output: {text[-600:]!r}") from e


# --------------------------------------------------------------------------- check
async def check() -> dict:
    s = get_settings()
    out: dict[str, Any] = {"hermes_url": s.hermes_url}
    if s.hermes_mode != "http":
        raise SetupError("set HERMES_MODE=http in .env")
    if not s.hermes_api_key:
        raise SetupError("HERMES_API_KEY is empty in .env (use the API_SERVER_KEY from the Hermes server)")
    try:
        out["hermes"] = await hc.health()
    except Exception as e:
        raise SetupError(f"Hermes not reachable at {s.hermes_url}: {type(e).__name__}: {e}") from e
    out["hermes_models"] = await hc.models()  # raises HermesAuthError on a wrong key

    if not s.supabase_service_role_key:
        raise SetupError("SUPABASE_SERVICE_ROLE_KEY is empty in .env")
    try:
        provs = await db.select("providers", columns="id")
    except Exception as e:
        raise SetupError(f"Supabase not reachable / key rejected: {type(e).__name__}: {e}") from e
    out["providers"] = len(provs)
    try:
        await db.select("providers", columns="id,setup_status", limit=1)
        await db.select("agent_setup_runs", columns="id", limit=1)
    except DBError as e:
        raise SetupError(
            "DB migration missing: run supabase/migrations/20261217000000_agent_setup.sql "
            "(in the Expo project) in Supabase Studio > SQL Editor"
        ) from e
    return out


# --------------------------------------------------------------------------- install
async def latest_install() -> dict | None:
    row = await db.select_one("agent_setup_runs", columns="output",
                              filters={"step": eq("install"), "status": eq("completed")},
                              order="finished_at.desc")
    return row["output"] if row else None


async def install(on_text: Emit | None = None) -> dict:
    s = get_settings()
    run_id, t0 = await _log_start("install"), time.monotonic()
    try:
        data, tokens, _ = await _ask(prompts.install_prompt(s.agent_workspace_dir, s.api_anything_repo),
                                     timeout=s.setup_timeout_s, on_text=on_text)
    except Exception as e:
        await _log_end(run_id, "failed", error=str(e), t0=t0)
        raise
    if not isinstance(data, dict) or not data.get("ok") or not data.get("cli_command"):
        await _log_end(run_id, "failed", output=data, error=str((data or {}).get("error")), tokens=tokens, t0=t0)
        raise SetupError(f"install failed: {(data or {}).get('error') or data}")
    await _log_end(run_id, "completed", output=data, tokens=tokens, t0=t0)
    return data


# --------------------------------------------------------------------------- serve (direct fast path)
def write_env(values: dict[str, str], path: str = ".env") -> None:
    """Set KEY=value lines in .env in place (append when missing)."""
    try:
        lines = open(path, encoding="utf-8").read().splitlines()
    except FileNotFoundError:
        lines = []
    done = set()
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if key in values:
            lines[i] = f"{key}={values[key]}"
            done.add(key)
    lines += [f"{k}={v}" for k, v in values.items() if k not in done]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


async def probe_serve(url: str, token: str) -> dict:
    """Can THIS backend reach api-anything serve? Returns health + number of sites."""
    import httpx

    async with httpx.AsyncClient(timeout=15) as c:
        h = await c.get(f"{url}/v1/health")
        h.raise_for_status()
        s = await c.get(f"{url}/v1/sites", headers={"Authorization": f"Bearer {token}"})
        s.raise_for_status()
        sites = s.json()
        n = len(sites.get("sites", sites)) if isinstance(sites, dict | list) else 0
        return {"health": h.json(), "sites": n}


async def serve(on_text: Emit | None = None, port: int = 8787) -> dict:
    import secrets

    inst = await latest_install()
    if not inst:
        raise SetupError("api-anything is not installed yet: run the install step first")
    token = get_settings().api_anything_token or secrets.token_hex(24)
    # logged as step 'check' so latest_install() keeps returning the real install record
    run_id, t0 = await _log_start("check"), time.monotonic()
    try:
        data, tokens, _ = await _ask(prompts.serve_prompt(inst, token, port), timeout=900, on_text=on_text)
    except Exception as e:
        await _log_end(run_id, "failed", error=f"serve: {e}", t0=t0)
        raise
    if not isinstance(data, dict) or not data.get("ok") or not data.get("public_ip"):
        await _log_end(run_id, "failed", output={"serve": data}, error="serve failed", tokens=tokens, t0=t0)
        raise SetupError(f"serve step failed: {(data or {}).get('error') or data}")
    url = f"http://{data['public_ip']}:{data.get('port') or port}"
    await _log_end(run_id, "completed", output={"serve": data, "url": url}, tokens=tokens, t0=t0)
    # The token is saved even when unreachable, so a later port publish / domain only needs the URL.
    write_env({"API_ANYTHING_TOKEN": token})
    try:
        probe = await probe_serve(url, token)
    except Exception as e:
        return {"url": url, "reachable": False, "server": data,
                "error": f"{type(e).__name__}: {e}".strip(": ")}
    write_env({"API_ANYTHING_URL": url, "API_ANYTHING_TOKEN": token})
    get_settings.cache_clear()
    return {"url": url, "reachable": True, "probe": probe, "server": data}


async def direct_call(site: str, op: dict, value: str, timeout: float = 60) -> tuple[dict, int]:
    """Call api-anything serve directly (what research does in production). Returns (result, latency ms)."""
    import httpx

    s = get_settings()
    name, _, arg = op["operation"].partition(":")
    if op["task_type"] != "discover":
        value = arg_value(arg or None, value)
    arg = arg or ("query" if op["task_type"] == "discover" else "url")
    t0 = time.monotonic()
    async with httpx.AsyncClient(base_url=s.api_anything_url.rstrip("/"), timeout=timeout,
                                 headers={"Authorization": f"Bearer {s.api_anything_token}"}) as c:
        res = (await c.post(f"/v1/call/{site}/{name}", json={"args": {arg: value}, "maxTier": op["max_tier"]})).json()
        while not res.get("ok") and res.get("class") == "pending" and time.monotonic() - t0 < timeout:
            await asyncio.sleep(0.5)
            res = (await c.get(f"/v1/jobs/{res['job']}")).json()
    return res, int((time.monotonic() - t0) * 1000)


async def _direct_report(site: str, discover: dict, product: dict | None, query: str,
                         domain: str | None = None) -> dict:
    d, d_ms = await direct_call(site, discover, query)
    report = {"discover": {"ok": bool(d.get("ok")), "class": d.get("class"), "tier": d.get("tier"),
                           "items": d.get("data") if d.get("ok") else [], "ms": d_ms}, "product": None}
    if product and d.get("ok"):
        items = DiscoverResult.model_validate(normalize("discover", d.get("data"), domain)).items
        if items:
            p, p_ms = await direct_call(site, product, items[0].url)
            report["product"] = {"ok": bool(p.get("ok")), "class": p.get("class"), "tier": p.get("tier"),
                                 "data": p.get("data") if p.get("ok") else None, "ms": p_ms}
    return report


# --------------------------------------------------------------------------- learn
def _op_name(op: dict, task_type: str) -> str:
    name = str(op.get("operation") or "").strip()[:100]
    arg = str(op.get("arg") or "").strip()
    default = DEFAULT_ARG.get(task_type, "url")
    return f"{name}:{arg}" if arg and arg != default else name


def _op_status(v: Any) -> str:
    return v if v in ("active", "blocked", "broken") else "broken"


async def _set_provider(provider_id: str, **values) -> None:
    await db.update("providers", values | {"last_setup_at": repo.now_iso()}, {"id": eq(provider_id)})
    provider_docs.schedule(provider_id)  # the store's agent doc follows its setup state


async def learn(provider: dict, inst: dict, on_text: Emit | None = None) -> dict:
    s = get_settings()
    await _set_provider(provider["id"], setup_status="learning", setup_error=None)
    run_id, t0 = await _log_start("learn", provider["id"]), time.monotonic()
    try:
        notes = await provider_docs.hermes_notes([provider["id"]])
        data, tokens, _ = await _ask(prompts.learn_prompt(provider, inst, examples_for(provider), notes=notes),
                                     timeout=s.setup_timeout_s, on_text=on_text)
        if not isinstance(data, dict):
            raise SetupError("learn result is not a JSON object")
    except hermes_budget.BudgetExhausted:
        await _log_end(run_id, "failed", error="token budget", t0=t0)
        await _set_provider(provider["id"], setup_status="pending")
        raise
    except Exception as e:
        await _log_end(run_id, "failed", error=str(e), t0=t0)
        await _set_provider(provider["id"], setup_status="failed", setup_error=str(e)[:1000])
        raise

    rows = []
    for op in data.get("operations") or []:
        tt = op.get("task_type")
        if tt not in ("discover", *PRODUCT_TASKS) or not op.get("operation"):
            continue
        rows.append({
            "provider_id": provider["id"], "task_type": tt, "operation": _op_name(op, tt),
            "max_tier": min(3, max(1, int(op.get("max_tier") or 2))), "status": _op_status(op.get("status")),
        })
    # images/specs/reviews fall back to the product op when Hermes only reported "price"
    price = next((r for r in rows if r["task_type"] == "price"), None)
    if price:
        for tt in ("images", "specs", "reviews"):
            if not any(r["task_type"] == tt for r in rows):
                rows.append(price | {"task_type": tt})
    if rows:
        await db.insert("provider_operations", rows, upsert=True, on_conflict="provider_id,task_type,operation",
                        returning=False)
    if data.get("site"):
        await db.update("providers", {"api_anything_site": str(data["site"])[:100]}, {"id": eq(provider["id"])})

    status = data.get("status") if data.get("status") in ("active", "partial", "blocked", "failed") else "failed"
    await _log_end(run_id, "blocked" if status == "blocked" else "completed", output=data, tokens=tokens, t0=t0)
    if status == "blocked" or not rows:
        await _set_provider(provider["id"], setup_status="blocked" if status == "blocked" else "failed",
                            setup_error=(data.get("error") or "no operations learned")[:1000],
                            setup_sample=data.get("sample"))
    return data | {"status": status, "_rows": rows}


# --------------------------------------------------------------------------- test
def judge(result: dict, domain: str | None = None) -> tuple[str, dict, str | None]:
    """Validate a test report with our own schemas. Returns (status, sample, error)."""
    d = result.get("discover") or {}
    p = result.get("product") or None

    items = []
    if d.get("ok"):
        items = DiscoverResult.model_validate(normalize("discover", d.get("items") or [], domain)).items
    discover_ok = len(items) > 0 and any(i.price is not None for i in items)

    product_ok, product = False, None
    if p and p.get("ok"):
        try:
            product = PriceResult.model_validate(normalize("price", p.get("data") or {}))
            product_ok = product.price is not None
        except ValidationError:
            product_ok = False

    sample = {"search": [i.model_dump(mode="json") for i in items[:3]],
              "product": product.model_dump(mode="json") if product else None}
    d_cls, p_cls = str(d.get("class") or "").lower(), str((p or {}).get("class") or "").lower()

    if items and not discover_ok:
        # products found but no prices: usually geo-restriction (store hides prices for the server's country)
        text = json.dumps(result, ensure_ascii=False).lower()
        if any(w in text for w in ("cannot be shipped", "delivery location", "ship to", "not available in your")):
            return "blocked", sample, "no prices for the server's location (store won't ship there): needs a proxy " \
                                      "in the store's country"
        return "failed", sample, "products found but without prices"
    if discover_ok and product_ok:
        return "active", sample, None
    if discover_ok:
        return "partial", sample, f"product op failed ({p_cls or 'no data'})"
    if d_cls in BLOCKED_CLASSES or (p_cls in BLOCKED_CLASSES and not discover_ok):
        return "blocked", sample, f"store blocked this server ({d_cls or p_cls})"
    return "failed", sample, f"search returned no usable products ({d_cls or 'empty'})"


async def test(provider: dict, inst: dict, query: str | None = None, on_text: Emit | None = None) -> dict:
    provider = await db.select_one("providers", filters={"id": eq(provider["id"])}) or provider
    ops = await db.select("provider_operations", filters={"provider_id": eq(provider["id"]),
                                                           "status": in_(["active", "broken", "blocked"])})
    discover = next((o for o in ops if o["task_type"] == "discover"), None)
    product = next((o for o in ops if o["task_type"] == "price"), None)
    site = provider.get("api_anything_site")
    if not discover or not site:
        await _set_provider(provider["id"], setup_status="failed", setup_error="no search operation learned")
        return {"status": "failed", "error": "no search operation learned"}

    def as_prompt_op(o: dict | None) -> dict | None:
        if not o:
            return None
        name, _, arg = o["operation"].partition(":")
        return {"operation": name, "arg": arg or None, "max_tier": o["max_tier"]}

    await _set_provider(provider["id"], setup_status="testing")
    run_id, t0 = await _log_start("test", provider["id"]), time.monotonic()
    query = query or examples_for(provider)[0]
    tokens = 0
    try:
        if get_settings().api_anything_enabled:  # direct HTTP: real production latency, no agent turn
            result = await _direct_report(site, discover, product, query, provider.get("domain"))
        else:
            result, tokens, _ = await _ask(
                prompts.test_prompt(provider, inst, site, as_prompt_op(discover), as_prompt_op(product), query,
                                    notes=await provider_docs.hermes_notes([provider["id"]])),
                timeout=600, on_text=on_text, kind="test")
        status, sample, error = judge(result if isinstance(result, dict) else {}, provider.get("domain"))
        if isinstance(result, dict):
            sample["ms"] = {k: (result.get(k) or {}).get("ms") for k in ("discover", "product")}
    except hermes_budget.BudgetExhausted:
        await _log_end(run_id, "failed", error="token budget", t0=t0)
        await _set_provider(provider["id"], setup_status="pending")
        raise
    except Exception as e:
        await _log_end(run_id, "failed", error=str(e), t0=t0)
        await _set_provider(provider["id"], setup_status="failed", setup_error=str(e)[:1000])
        raise

    # operation statuses follow the verdict
    d_status = "active" if status in ("active", "partial") else ("blocked" if status == "blocked" else "broken")
    p_status = "active" if status == "active" else ("blocked" if status == "blocked" else "broken")
    await db.update("provider_operations", {"status": d_status}, {"id": eq(discover["id"])})
    product_ids = [o["id"] for o in ops if o["task_type"] in PRODUCT_TASKS]
    if product_ids:
        await db.update("provider_operations", {"status": p_status}, {"id": in_(product_ids)})

    await _set_provider(provider["id"], setup_status=status, setup_error=error, setup_sample=sample)
    await _log_end(run_id, "blocked" if status == "blocked" else "completed",
                   output={"verdict": status, "report": result}, error=error, tokens=tokens, t0=t0)
    return {"status": status, "error": error, "sample": sample}


async def _apply_verdict(provider_id: str, status: str, sample: dict, error: str | None) -> None:
    ops = await db.select("provider_operations", filters={"provider_id": eq(provider_id)})
    d_status = "active" if status in ("active", "partial") else ("blocked" if status == "blocked" else "broken")
    p_status = "active" if status == "active" else ("blocked" if status == "blocked" else "broken")
    for o in ops:
        new = d_status if o["task_type"] == "discover" else p_status
        if o["status"] != "disabled" and o["status"] != new:
            await db.update("provider_operations", {"status": new}, {"id": eq(o["id"])})
    await _set_provider(provider_id, setup_status=status, setup_error=error, setup_sample=sample)


async def rejudge(emit: Emit = print) -> dict[str, str]:
    """Re-validate the latest saved test report of every store with the current rules (no Hermes calls)."""
    out: dict[str, str] = {}
    for p in await db.select("providers", columns="id,domain"):
        run = await db.select_one("agent_setup_runs", columns="output",
                                  filters={"step": eq("test"), "provider_id": eq(p["id"])}, order="started_at.desc")
        report = ((run or {}).get("output") or {}).get("report")
        if not isinstance(report, dict):
            continue
        status, sample, error = judge(report, p["domain"])
        await _apply_verdict(p["id"], status, sample, error)
        out[p["id"]] = status
        n = len(sample.get("search") or [])
        emit(f"[{p['id']}] {status.upper()} ({n} valid products in saved report)" + (f" - {error}" if error else ""))
    return out


# --------------------------------------------------------------------------- scout new stores
def _slug(domain: str) -> str:
    d = domain.lower().removeprefix("www.")
    name, _, tld = d.rpartition(".")
    base = re.sub(r"[^a-z0-9]+", "_", name or d).strip("_")
    return f"{base}_{tld}" if tld and tld not in ("com",) else base


async def scout(countries: list[str], *, max_sites: int = 15, add: bool = True, emit: Emit = print,
                on_text: Emit | None = None) -> list[dict]:
    """Ask Hermes for catalog stores that work from this server; validate each with judge(); add the good ones."""
    inst = await latest_install()
    if not inst:
        raise SetupError("api-anything is not installed yet: run the install step first")
    existing = await db.select("providers", columns="id,domain")
    known = {p["domain"].removeprefix("www.") for p in existing}
    run_id, t0 = await _log_start("learn"), time.monotonic()
    try:
        data, tokens, _ = await _ask(prompts.scout_prompt(inst, countries, sorted(known), max_sites),
                                     timeout=get_settings().setup_timeout_s, on_text=on_text)
    except Exception as e:
        await _log_end(run_id, "failed", error=f"scout: {e}", t0=t0)
        raise
    await _log_end(run_id, "completed", output={"scout": data}, tokens=tokens, t0=t0)

    results = []
    ids = {p["id"] for p in existing}
    for st in (data or {}).get("stores", []) if isinstance(data, dict) else []:
        domain = str(st.get("domain") or "").lower().removeprefix("www.")
        if not domain or domain in known or not st.get("site") or not (st.get("search") or {}).get("operation"):
            continue
        status, sample, error = judge(st.get("report") or {}, domain)
        if not st.get("works") and status == "failed":
            status, error = ("blocked", st.get("reason")) if "block" in str(st.get("reason")).lower() else (
                "failed", st.get("reason") or error)
        row = {"domain": domain, "name": st.get("name") or domain, "status": status, "error": error,
               "ms": st.get("ms"), "sample": sample}
        results.append(row)
        emit(f"[scout] {domain:28} {status.upper():8} {st.get('ms') or '-'} ms  {error or ''}")
        if not add or status not in ("active", "partial"):
            continue
        pid = _slug(domain)
        while pid in ids:
            pid += "_2"
        ids.add(pid)
        country = (st.get("country") or "").upper()[:2] or None
        await db.insert("providers", {
            "id": pid, "name": str(row["name"])[:80], "domain": domain, "country": country,
            "api_anything_site": str(st["site"])[:100], "priority": 50, "is_enabled": True,
            "setup_status": status, "setup_sample": sample, "setup_error": error, "last_setup_at": repo.now_iso(),
        })
        ops = [{"task_type": "discover", **st["search"]}]
        if st.get("product") and (st["product"] or {}).get("operation"):
            ops += [{"task_type": tt, **st["product"]} for tt in PRODUCT_TASKS]
        await db.insert("provider_operations", [{
            "provider_id": pid, "task_type": o["task_type"], "operation": _op_name(o, o["task_type"]),
            "max_tier": min(3, max(1, int(o.get("max_tier") or 2))),
            "status": "active" if o["task_type"] == "discover" or status == "active" else "broken",
        } for o in ops], upsert=True, on_conflict="provider_id,task_type,operation", returning=False)
        emit(f"[scout] added provider {pid}")
    return results


# --------------------------------------------------------------------------- orchestration
async def setup_provider(provider: dict, inst: dict, *, query: str | None = None, emit: Emit = print) -> str:
    pid = provider["id"]
    try:
        await hermes_budget.check("learn")  # metered runs: don't even start when the budget can't pay for it
    except hermes_budget.BudgetExhausted as e:
        emit(f"[{pid}] DEFERRED: {e}")
        return "deferred"
    emit(f"[{pid}] learning operations…")
    try:
        learned = await learn(provider, inst)
    except hermes_budget.BudgetExhausted as e:
        emit(f"[{pid}] DEFERRED: {e}")
        return "deferred"
    except Exception as e:
        emit(f"[{pid}] FAILED while learning: {e}")
        return "failed"
    if learned["status"] == "blocked":
        emit(f"[{pid}] BLOCKED: {learned.get('error') or 'store refused this server'}")
        return "blocked"
    if not learned["_rows"]:
        emit(f"[{pid}] FAILED: no operations learned ({learned.get('error')})")
        return "failed"
    emit(f"[{pid}] learned {len(learned['_rows'])} operations; testing…")
    try:
        verdict = await test(provider, inst, query)
    except hermes_budget.BudgetExhausted as e:
        emit(f"[{pid}] DEFERRED: {e}")
        return "deferred"
    except Exception as e:
        emit(f"[{pid}] FAILED while testing: {e}")
        return "failed"
    first = (verdict.get("sample") or {}).get("search") or []
    hint = f" e.g. {first[0]['title'][:50]!r} {first[0].get('price')}" if first else ""
    emit(f"[{pid}] {verdict['status'].upper()}{hint}" + (f" ({verdict['error']})" if verdict.get("error") else ""))
    return verdict["status"]


async def select_providers(only: list[str] | None) -> list[dict]:
    filters = {"is_enabled": eq(True)}
    if only:
        filters["id"] = in_(only)
    return await db.select("providers", filters=filters, order="priority.asc")


async def run_providers(only: list[str] | None = None, *, concurrency: int = 3, query: str | None = None,
                        emit: Emit = print) -> dict[str, str]:
    inst = await latest_install()
    if not inst:
        raise SetupError("api-anything is not installed yet: run the install step first")
    providers = await select_providers(only)
    if not providers:
        raise SetupError("no matching enabled providers")
    sem = asyncio.Semaphore(concurrency)

    async def one(p: dict) -> tuple[str, str]:
        async with sem:
            return p["id"], await setup_provider(p, inst, query=query, emit=emit)

    return dict(await asyncio.gather(*(one(p) for p in providers)))


async def test_providers(only: list[str] | None = None, *, concurrency: int = 3, query: str | None = None,
                         emit: Emit = print) -> dict[str, str]:
    inst = await latest_install()
    if not inst:
        raise SetupError("api-anything is not installed yet: run the install step first")
    sem = asyncio.Semaphore(concurrency)

    async def one(p: dict) -> tuple[str, str]:
        async with sem:
            try:
                v = await test(p, inst, query)
            except Exception as e:
                emit(f"[{p['id']}] FAILED: {e}")
                return p["id"], "failed"
            emit(f"[{p['id']}] {v['status'].upper()}" + (f" ({v['error']})" if v.get("error") else ""))
            return p["id"], v["status"]

    return dict(await asyncio.gather(*(one(p) for p in await select_providers(only))))


async def status_rows() -> list[dict]:
    provs = await db.select("providers", columns="id,name,is_enabled,setup_status,setup_error,last_setup_at",
                            order="priority.asc")
    ops = await db.select("provider_operations", columns="provider_id,task_type,status")
    for p in provs:
        mine = [o for o in ops if o["provider_id"] == p["id"]]
        p["ops_active"] = sum(1 for o in mine if o["status"] == "active")
        p["ops_total"] = len(mine)
    return provs
