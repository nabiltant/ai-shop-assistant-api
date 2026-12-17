"""Real-speed research benchmark: the real pipeline + real Hermes, but search rows kept in memory.

Copies providers, learned operations and the install record from Supabase (read only), then runs the exact
pipeline the app triggers (intent -> parallel discover -> dedupe -> enrich -> rank -> answer) and prints a
timeline. Nothing is written to your database, and no user account is needed.

  uv run python scripts/research_bench.py "wireless headphones under 200 euro" --country DE
"""

import argparse
import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.http import close_all  # noqa: E402
from app.db import postgrest, repo  # noqa: E402
from tests.fake_db import FakeDB  # noqa: E402

USER = "00000000-0000-0000-0000-00000000be0c"


async def main(query: str, country: str, currency: str) -> None:
    real = postgrest.PostgREST()
    providers = await real.select("providers", filters={"is_enabled": "eq.true"}, order="priority.asc")
    ops = await real.select("provider_operations")
    installs = await real.select("agent_setup_runs", filters={"step": "eq.install", "status": "eq.completed"},
                                 order="finished_at.desc", limit=1)

    fake = FakeDB()
    fake.t("providers").extend(providers)
    fake.t("provider_operations").extend(ops)
    fake.t("agent_setup_runs").extend(installs)
    fake.t("profiles").append({"id": USER, "country": country, "currency": currency, "timezone": "UTC",
                               "plan": "pro"})
    for name in ("select", "select_one", "insert", "update", "delete", "rpc"):
        setattr(postgrest.db, name, getattr(fake, name))
    repo._providers_cache = None

    from app.config import get_settings
    from app.core.orchestrator import pick_providers

    usable = [p["id"] for p in pick_providers(providers, country, currency, get_settings().max_providers_per_search)]
    print(f"stores used for {country}: {usable}")

    t0 = time.monotonic()
    marks: dict[str, float] = {}

    async def watch() -> None:
        seen_tasks: set[str] = set()
        seen_offers: set[str] = set()
        while True:
            await asyncio.sleep(0.1)
            el = time.monotonic() - t0
            if fake.t("search_results") and "first_card" not in marks:
                marks["first_card"] = el
                print(f"{el:6.1f}s  first product card in the app")
            for o in fake.t("offers"):
                if o["id"] not in seen_offers:
                    seen_offers.add(o["id"])
                    title = next((p["title"] for p in fake.t("products") if p["id"] == o["product_id"]), "?")
                    print(f"{el:6.1f}s  + product #{len(seen_offers):<2} {o['provider_id']:12} {o.get('price')!s:>8}  "
                          f"{title[:55]}")
            for t in fake.t("agent_tasks"):
                if t["status"] in ("completed", "failed") and t["id"] not in seen_tasks:
                    seen_tasks.add(t["id"])
                    full = " (full page)" if t["task_type"] == "price" and (t.get("result") or {}).get("specs") else ""
                    print(f"{el:6.1f}s  {t['status']:9} {t['task_type']:8}{full:12} {t['provider_id']:14} "
                          f"via {t.get('executor') or '-':12} {(t.get('duration_ms') or 0) / 1000:5.1f}s "
                          f"{(t.get('error') or '')[:70]}")
            msgs = [m for m in fake.t("messages") if m["role"] == "assistant"]
            if len(msgs) > 1 and "answer_start" not in marks and msgs[-1]["content"] \
                    and not msgs[-1]["content"].startswith(("Scanning", "Comparing", "Researching", "Looks like")):
                marks["answer_start"] = el
                print(f"{el:6.1f}s  answer starts streaming")

    from app.workers.jobs import process_chat_turn

    conv = (await fake.insert("conversations", {"user_id": USER, "title": query}))[0]
    await fake.insert("messages", {"conversation_id": conv["id"], "user_id": USER, "role": "user", "content": query})
    msg = (await fake.insert("messages", {"conversation_id": conv["id"], "user_id": USER, "role": "assistant",
                                          "status": "pending"}))[0]
    w = asyncio.create_task(watch())
    await process_chat_turn({}, conversation_id=conv["id"], user_id=USER, message=query,
                            assistant_message_id=msg["id"])
    offer = next(m for m in fake.t("messages") if m["id"] == msg["id"])
    if (offer.get("metadata") or {}).get("type") != "research_offer":
        print(f"not a product message (no research offered): {offer['content']}")
    else:  # the user taps "Yes" on the research offer
        from app.api import messages as messages_api
        from app.deps import CurrentUser
        from app.workers.jobs import JOBS

        queued: list = []

        async def enqueue(job, **kw):
            queued.append((job, kw))

        messages_api.enqueue = enqueue
        res = await messages_api.research_decision(msg["id"], messages_api.Decision(accept=True),
                                                   user=CurrentUser(id=USER))
        for job, kw in queued:
            await JOBS[job]({}, **kw)
        msg = {"id": str(res.assistant_message_id)}
    await asyncio.sleep(0.5)
    w.cancel()
    total = time.monotonic() - t0

    search = fake.t("searches")[0] if fake.t("searches") else {}
    print(f"\nstatus: {search.get('status')}  total {total:.1f}s  first card {marks.get('first_card', 0):.1f}s  "
          f"answer {marks.get('answer_start', 0):.1f}s")
    tasks = fake.t("agent_tasks")
    mix: dict[str, int] = {}
    for t in tasks:
        mix[t.get("executor") or t["status"]] = mix.get(t.get("executor") or t["status"], 0) + 1
    print(f"tasks: {len(tasks)}  mix: {mix}  tokens: {sum(t.get('tokens_used') or 0 for t in tasks)}")
    print(f"products: {len(fake.t('products'))}  offers: {len(fake.t('offers'))}")
    final = next(m for m in fake.t("messages") if m["id"] == msg["id"])
    print("\n--- assistant answer ---\n" + final["content"])
    await close_all()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("query")
    ap.add_argument("--country", default="DE")
    ap.add_argument("--currency", default="EUR")
    a = ap.parse_args()
    asyncio.run(main(a.query, a.country.upper(), a.currency.upper()))
