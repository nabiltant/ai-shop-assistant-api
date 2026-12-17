"""Agent setup CLI.

  uv run python -m app.agent check                 # Hermes + key + Supabase + migration
  uv run python -m app.agent install               # Hermes clones/builds api-anything into the project folder
  uv run python -m app.agent serve                 # Hermes runs `api-anything serve` as a service (fast direct path)
  uv run python -m app.agent providers             # learn + test every enabled store (parallel)
  uv run python -m app.agent providers --only amazon_de,ebay
  uv run python -m app.agent test                  # re-test learned stores (e.g. after adding a proxy)
  uv run python -m app.agent scout --countries DE,US   # find + add extra stores that work from the server
  uv run python -m app.agent rejudge               # re-check saved test reports with current rules (no Hermes)
  uv run python -m app.agent status                # table of stores: active / partial / blocked / failed
  uv run python -m app.agent all                   # check -> install -> providers -> status
Add -v to watch Hermes' streamed output live.
"""

import argparse
import asyncio
import sys
import time

from app.agent import setup
from app.core.http import close_all

ICON = {"active": "OK ", "partial": "~  ", "blocked": "BLK", "failed": "ERR", "pending": "...", "learning": ">> ",
        "testing": ">> "}


def _out(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')}  {msg}", flush=True)


async def _heartbeat(label: str) -> None:
    t0 = time.monotonic()
    while True:
        await asyncio.sleep(30)
        _out(f"… {label}: Hermes still working ({int(time.monotonic() - t0)} s)")


async def _with_heartbeat(label: str, coro):
    hb = asyncio.create_task(_heartbeat(label))
    try:
        return await coro
    finally:
        hb.cancel()


async def cmd_check() -> None:
    info = await setup.check()
    _out(f"Hermes {info['hermes'].get('version')} at {info['hermes_url']}: key OK, models {info['hermes_models']}")
    _out(f"Supabase OK: {info['providers']} providers, migration applied")


async def cmd_install(verbose: bool) -> None:
    _out("install: asking Hermes to create the project folder, clone + build api-anything (several minutes)…")
    on_text = (lambda t: print(t, end="", flush=True)) if verbose else None
    data = await _with_heartbeat("install", setup.install(on_text=on_text))
    _out(f"installed: {data.get('repo_path')}  api-anything {data.get('api_anything_version')}  "
         f"node {data.get('node_version')}")
    _out(f"cli: {data.get('cli_command')}  hermes tool: {data.get('hermes_registered')}  "
         f"smoke test: {data.get('smoke_test_ok')}")


async def cmd_serve(verbose: bool) -> None:
    _out("serve: asking Hermes to run api-anything serve as a permanent service…")
    on_text = (lambda t: print(t, end="", flush=True)) if verbose else None
    r = await _with_heartbeat("serve", setup.serve(on_text=on_text))
    srv = r["server"]
    _out(f"service: {srv.get('manager')} on port {srv.get('port')}, local health {srv.get('local_health_ok')}, "
         f"container={srv.get('in_container')} published={srv.get('port_published')}")
    if r["reachable"]:
        _out(f"REACHABLE from here: {r['url']} ({r['probe']['sites']} sites). Saved to .env -> direct fast path ON")
    else:
        _out(f"NOT reachable from here: {r['url']} ({r['error']}). Token saved to .env; research uses Hermes until "
             "the port is published (Dokploy: add a domain / port mapping to 8787) and API_ANYTHING_URL is set.")


async def cmd_providers(only, concurrency, query) -> dict:
    _out(f"providers: learning + testing stores, {concurrency} at a time…")
    return await _with_heartbeat("providers", setup.run_providers(only, concurrency=concurrency, query=query,
                                                                  emit=_out))


async def cmd_test(only, concurrency, query) -> dict:
    _out("test: re-testing learned operations…")
    return await _with_heartbeat("test", setup.test_providers(only, concurrency=concurrency, query=query, emit=_out))


async def cmd_status() -> None:
    rows = await setup.status_rows()
    print(f"\n{'':4}{'provider':16}{'status':10}{'ops':8}{'last setup':22}error")
    for r in rows:
        st = r.get("setup_status") or "pending"
        when = (r.get("last_setup_at") or "")[:19].replace("T", " ")
        err = (r.get("setup_error") or "")[:60]
        enabled = "" if r["is_enabled"] else " (disabled)"
        print(f"{ICON.get(st, '   '):4}{r['id']:16}{st:10}{r['ops_active']}/{r['ops_total']:<6}{when:22}{err}{enabled}")
    print()


async def main() -> int:
    ap = argparse.ArgumentParser(prog="python -m app.agent", description="Hermes + api-anything setup")
    ap.add_argument("command", choices=["check", "install", "serve", "providers", "scout", "test", "rejudge",
                                       "status", "all"])
    ap.add_argument("--only", help="comma-separated provider ids, e.g. amazon_de,ebay")
    ap.add_argument("--concurrency", type=int, default=3, help="stores processed in parallel (default 3)")
    ap.add_argument("--query", help="search text for the test call (default: per-country example)")
    ap.add_argument("--countries", default="DE,US", help="scout: countries to find stores for")
    ap.add_argument("--max-sites", type=int, default=15, help="scout: max candidate stores to test")
    ap.add_argument("-v", "--verbose", action="store_true", help="print Hermes' streamed output")
    a = ap.parse_args()
    only = [p.strip() for p in a.only.split(",")] if a.only else None

    try:
        if a.command in ("check", "all"):
            await cmd_check()
        if a.command in ("install", "all"):
            await cmd_install(a.verbose)
        if a.command in ("serve", "all"):
            await cmd_serve(a.verbose)
        if a.command in ("providers", "all"):
            await cmd_providers(only, a.concurrency, a.query)
        if a.command == "scout":
            on_text = (lambda t: print(t, end="", flush=True)) if a.verbose else None
            _out("scout: Hermes searches the api-anything catalog for stores that work from this server…")
            await _with_heartbeat("scout", setup.scout([c.strip().upper() for c in a.countries.split(",")],
                                                       max_sites=a.max_sites, emit=_out, on_text=on_text))
        if a.command == "rejudge":
            await setup.rejudge(emit=_out)
        if a.command == "test":
            await cmd_test(only, a.concurrency, a.query)
        if a.command in ("status", "providers", "scout", "test", "rejudge", "all"):
            await cmd_status()
        return 0
    except setup.SetupError as e:
        _out(f"SETUP ERROR: {e}")
        return 1
    except Exception as e:  # noqa: BLE001
        _out(f"ERROR: {type(e).__name__}: {e}")
        return 1
    finally:
        await close_all()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
