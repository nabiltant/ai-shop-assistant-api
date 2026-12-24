"""Research executor: the Hermes agent does the work, using the api-anything operations learned during setup.

HERMES_MODE:
  http -> Hermes API server (HERMES_URL, HERMES_API_KEY). Calls are streamed (see app/agent/hermes_client.py).
  mock -> deterministic fake data so the Expo app can be developed end-to-end without scraping.
  off  -> never used.

Each task prompt carries the store's learned fast path (site + operation + CLI command from the setup
process), so Hermes calls api-anything directly instead of browsing. Browsing is only the fallback.
"""

import asyncio
import hashlib
import json
import random
import re
import time

from pydantic import ValidationError

from app.agent import hermes_client as hc
from app.agent import prompts
from app.agent.safe_text import call_command, one_line, safe_url
from app.config import get_settings
from app.core import llm
from app.core.executors.api_anything import arg_value, normalize
from app.core.executors.base import Blocked, ExecResult, TaskSpec, Unavailable
from app.core.schemas import RESULT_MODELS, DiscoverItem, result_model
from app.db.postgrest import DBError, db, eq

RESEARCH_SESSION = "ai-shop-assistant-research"
_sem: asyncio.Semaphore | None = None
_cache: dict[str, tuple[float, object]] = {}
_CACHE_TTL_S = 300


def _semaphore() -> asyncio.Semaphore:
    global _sem
    if _sem is None:
        _sem = asyncio.Semaphore(get_settings().hermes_max_concurrency)
    return _sem


async def _cached(key: str, loader):
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < _CACHE_TTL_S:
        return hit[1]
    try:
        value = await loader()
    except DBError:
        value = None  # setup tables not migrated yet -> no fast path, Hermes browses
    _cache[key] = (time.monotonic(), value)
    return value


async def _install() -> dict | None:
    async def load():
        row = await db.select_one("agent_setup_runs", columns="output",
                                  filters={"step": eq("install"), "status": eq("completed")},
                                  order="finished_at.desc")
        return row["output"] if row else None

    return await _cached("install", load)


async def _ops(provider_id: str) -> list[dict]:
    async def load():
        return await db.select("provider_operations", filters={"provider_id": eq(provider_id),
                                                                "status": eq("active")})

    return await _cached(f"ops:{provider_id}", load) or []


def _url(spec: TaskSpec) -> str:
    """The product link, checked here too: links saved before the intake check existed are in the database."""
    url = safe_url(spec.url)
    if not url:
        raise Unavailable("unsafe product link")
    return url


_LINK_VALUE = re.compile(r"[\w.%~+-]{1,200}")  # a product id or a slug, letters of any language


async def fast_path(spec: TaskSpec) -> str:
    """Tell Hermes exactly which api-anything call answers this task (learned during setup)."""
    inst = await _install()
    site = spec.provider.get("api_anything_site")
    op = next((o for o in await _ops(spec.provider["id"]) if o["task_type"] == spec.task_type), None)
    if not inst or not site or not op:
        return "Fast path: none learned for this store yet. Browse the site."
    name, _, arg = op["operation"].partition(":")
    spec_url = None if spec.task_type == "discover" else _url(spec)
    value = one_line(spec.query, 120) if spec_url is None else arg_value(arg or None, spec_url)
    if spec_url is not None and value != spec_url and not _LINK_VALUE.fullmatch(value):
        raise Unavailable("no safe product id in the link")
    arg = arg or ("query" if spec.task_type == "discover" else "url")
    try:
        cmd = call_command(inst.get("cli_command"), site, name, arg, value, op.get("max_tier"))
    except ValueError as e:
        if spec_url is not None:
            raise Unavailable("no safe command for this product") from e
        return "Fast path: none usable for this store. Browse the site."
    return (f"Fast path (use this first, no browsing needed): run\n  {cmd}\n"
            "and map its JSON output to the result schema. Browse only if it returns ok=false.")


class LineStreamer:
    """Turns `PRODUCT {json}` lines from Hermes' streamed reply into products the moment each line completes."""

    MARK = "PRODUCT"

    def __init__(self, on_item, domain: str | None):
        self.on_item = on_item
        self.domain = domain
        self.buf = ""
        self.items: list[dict] = []
        self._seen: set[str] = set()
        self._tasks: list[asyncio.Task] = []

    def feed(self, text: str) -> None:
        self.buf += text
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            self._line(line)

    def _line(self, line: str) -> None:
        line = line.strip().strip("`").strip()
        if not line.startswith(self.MARK):
            return
        try:
            obj = json.loads(line[len(self.MARK):].strip(" :"))
            rec = normalize("discover", [obj], self.domain)["items"][0]
            item = DiscoverItem.model_validate(rec)
        except (ValueError, IndexError, TypeError):
            return
        if item.url in self._seen:
            return
        self._seen.add(item.url)
        self.items.append(rec)
        self._tasks.append(asyncio.get_running_loop().create_task(self.on_item(item)))

    async def drain(self) -> None:
        self._line(self.buf)
        self.buf = ""
        await asyncio.gather(*self._tasks, return_exceptions=True)


def _target(spec: TaskSpec) -> str:
    if spec.task_type != "discover":
        return f"product url: {_url(spec)}"
    page = int(spec.context.get("page") or 1)
    # widening wave: the NEXT result page of the same search (page 1 was already read)
    return f"search query: {one_line(spec.query, 120)!r}" + (f" (result page {page}, not page 1)" if page > 1 else "")


def _why_invalid(e: Exception, model) -> str:
    """What was wrong, without the values: they are shop page text and must not come back as our instruction."""
    if not isinstance(e, ValidationError):
        return "it was not valid JSON"
    fields = [str(x["loc"][0]) if x["loc"] and x["loc"][0] in model.model_fields else "result" for x in e.errors()]
    return "wrong or missing: " + ", ".join(dict.fromkeys(fields))


async def run(spec: TaskSpec, *, timeout: float | None = None) -> ExecResult:
    s = get_settings()
    if s.hermes_mode == "off":
        raise Unavailable("hermes off")
    if s.hermes_mode == "mock":
        return await _mock(spec)
    if spec.task_type not in RESULT_MODELS:
        raise Unavailable(f"hermes can't do {spec.task_type}")
    if spec.provider.get("setup_status") == "blocked" and spec.task_type == "discover":
        raise Blocked("store marked blocked during setup")

    timeout = timeout or s.hermes_timeout_s
    model = result_model(spec.task_type, spec.context.get("full", False))
    task_label = "product page (price, stock, images, specs, rating)" if model is not RESULT_MODELS.get(
        spec.task_type) else spec.task_type
    prompt = prompts.research_prompt(task_label, spec.provider, _target(spec), model.model_json_schema(),
                                     await fast_path(spec), spec.country, spec.currency)
    messages = [{"role": "system", "content": prompts.RESEARCH_SYSTEM}, {"role": "user", "content": prompt}]
    tokens = 0
    on_item = spec.context.get("on_item") if spec.task_type == "discover" else None
    async with _semaphore():
        for attempt in range(2):
            streamer = LineStreamer(on_item, spec.provider.get("domain")) if on_item else None
            try:
                content, used = await hc.chat(
                    messages, timeout=timeout, session_key=RESEARCH_SESSION,
                    idempotency_key=f"{spec.agent_task_id}-{attempt}" if spec.agent_task_id else None,
                    on_text=streamer.feed if streamer else None)
            except hc.HermesBusy as e:
                raise Unavailable("hermes busy") from e
            except hc.HermesError as e:
                if streamer and streamer.items:  # products already streamed: keep them
                    await streamer.drain()
                    return ExecResult(data={"items": streamer.items}, executor="hermes", tokens=tokens)
                raise Unavailable(str(e)) from e
            tokens += used
            if streamer:
                await streamer.drain()
                if streamer.items:  # the PRODUCT lines are the result; the final JSON is only a terminator
                    return ExecResult(data={"items": streamer.items}, executor="hermes", tokens=tokens)
            try:
                data = hc.parse_json(content)
                if isinstance(data, dict) and data.get("error") == "blocked":
                    raise Blocked("hermes reported blocked")
                model.model_validate(data)
                return ExecResult(data=data, executor="hermes", tokens=tokens)
            except (llm.LLMError, ValidationError) as e:
                if attempt == 1:
                    raise Unavailable(f"hermes returned invalid JSON: {e}") from e
                messages += [
                    {"role": "assistant", "content": content[-4000:]},
                    {"role": "user", "content": f"Your result JSON was invalid ({_why_invalid(e, model)}). "
                                                "Send the corrected result JSON only, between the markers."},
                ]
    raise Unavailable("unreachable")


# ------------------------------------------------------------------ mock mode
_MOCK_BRANDS = ["Sony", "Bose", "Apple", "Samsung", "JBL", "Sennheiser", "Anker", "Xiaomi", "Philips", "Lenovo"]


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:60]


async def _mock(spec: TaskSpec) -> ExecResult:
    seed = int(hashlib.md5((spec.query or spec.url or "").encode()).hexdigest()[:8], 16)
    prov_rng = random.Random(seed ^ int(hashlib.md5(spec.provider["id"].encode()).hexdigest()[:8], 16))
    await asyncio.sleep(prov_rng.uniform(0.3, 1.8))  # makes the realtime streaming visible in the app

    if spec.task_type == "discover":
        rng = random.Random(seed)  # same products across stores -> dedupe creates multi-store offers
        base = (spec.query or "product").strip().title()
        budget = spec.context.get("budget_max") or rng.choice([79, 149, 299, 499, 999])
        items = []
        for _ in range(5):
            brand = rng.choice(_MOCK_BRANDS)
            model = f"{brand[:2].upper()}-{rng.randint(100, 999)}"
            if prov_rng.random() < 0.25:  # each store misses some products
                continue
            price = round(budget * rng.uniform(0.55, 1.05) * prov_rng.uniform(0.93, 1.07), 2)
            slug = _slug(f"{brand} {base} {model}")
            items.append(item := {
                "title": f"{brand} {base} {model}",
                "url": f"https://www.{spec.provider['domain']}/p/{slug}",
                "price": price, "currency": spec.currency,
                "image": f"https://picsum.photos/seed/{slug}/600/600",
                "images": [f"https://picsum.photos/seed/{slug}-alt/600/600"],
                "brand": brand, "model": model,
                "rating": round(rng.uniform(3.6, 4.9), 1), "review_count": rng.randint(20, 20000),
            })
            if spec.context.get("on_item"):  # stream like the real agent: one product at a time
                await asyncio.sleep(0.1)
                await spec.context["on_item"](DiscoverItem.model_validate(item))
        return ExecResult(data={"items": items}, executor="hermes")

    if spec.task_type == "price" and spec.context.get("full"):
        merged: dict = {}
        for part in ("price", "images", "specs", "reviews"):
            sub = TaskSpec(**{**spec.__dict__, "task_type": part, "context": {**spec.context, "full": False}})
            merged |= (await _mock(sub)).data
        return ExecResult(data=merged, executor="hermes")

    if spec.task_type == "price":
        base_price = spec.context.get("last_price") or prov_rng.uniform(50, 500)
        price = round(float(base_price) * prov_rng.uniform(0.95, 1.02), 2)
        return ExecResult(data={
            "price": price, "original_price": round(price * prov_rng.uniform(1.0, 1.3), 2),
            "currency": spec.currency, "shipping_cost": prov_rng.choice([0, 0, 0, 4.99]),
            "in_stock": prov_rng.random() > 0.1, "delivery_eta": prov_rng.choice(["1-2 days", "2-3 days", "3-5 days"]),
            "seller": spec.provider["name"],
        }, executor="hermes")

    slug = _slug(spec.url or "x")
    if spec.task_type == "images":
        return ExecResult(data={"images": [f"https://picsum.photos/seed/{slug}-{i}/800/800" for i in range(4)]},
                          executor="hermes")
    if spec.task_type == "specs":
        return ExecResult(data={
            "specs": {"Battery": f"{prov_rng.randint(10, 40)} h", "Weight": f"{prov_rng.randint(150, 900)} g",
                      "Connectivity": "Bluetooth 5.3", "Warranty": "2 years"},
            "description": "Mock product description generated in HERMES_MODE=mock.",
        }, executor="hermes")
    if spec.task_type == "reviews":
        return ExecResult(data={
            "rating": round(prov_rng.uniform(3.8, 4.9), 1), "review_count": prov_rng.randint(50, 30000),
            "pros": ["Great value", "Comfortable"], "cons": ["Average battery"],
        }, executor="hermes")
    raise Unavailable("mock: unsupported task")
