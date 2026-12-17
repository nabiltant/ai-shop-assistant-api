# AI Shop Assistant API (FastAPI)

The research backend for the **AI Shop Assistant** Expo app. It takes a chat message, fans out many small
research agents in parallel (one per store × per job: discover, price, images, specs, reviews), and writes every
result to Supabase the moment it's ready. The app shows it live through **Supabase Realtime**.

Full product blueprint: `../ai shop assistant expo/docs/PROJECT_MVP.md`.

```
Expo app ──POST /v1/chat (Supabase JWT)──► FastAPI ──enqueue──► worker
   ▲                                                       │  per task: cache → api-anything → Hermes
   └──────── Supabase Realtime ◄── writes (service role) ──┘           (proxy for store traffic)
```

## Quick start (local, no Redis, no scraping)

```powershell
cd "ai shop assistant api"
uv sync
copy .env.example .env      # then fill SUPABASE_SERVICE_ROLE_KEY and SUPABASE_JWT_SECRET
uv run uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

- `HERMES_MODE=mock` (default) returns realistic fake products, so the whole app flow works end-to-end today.
- `INLINE_WORKER=true` runs jobs, the scheduler and the price tracker inside the API process.
- API docs: http://localhost:8000/docs · health: http://localhost:8000/health?deep=true

In the Expo app set `EXPO_PUBLIC_API_URL` (Android emulator `http://10.0.2.2:8000`, phone `http://<PC LAN IP>:8000`)
and use `src/lib/api.ts`.

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| POST | `/v1/chat` | `{message, conversation_id?}` → `202 {conversation_id, user_message_id, assistant_message_id}` (never rate-limited). The assistant row always gets `created_at` = user row + 1 ms, so sorting by `created_at` never shows the reply above the message |
| POST | `/v1/messages/{id}/research` | answer a research offer: `{accept: bool}` → `202 {conversation_id, assistant_message_id, search_id \| null}`. 404 not your pending offer · 409 already answered · 429 `daily search limit reached` (free plan, on accept only) |
| POST | `/v1/messages/{id}/schedule` | answer a schedule proposal: `{accept: bool}` → `200 {schedule_id \| null}` (accept creates the schedule, computes `next_run_at`; 402 free plan limit) |
| POST | `/v1/searches/{id}/cancel` | stop a running search |
| POST | `/v1/products/{id}/refresh` | re-price all offers (pull-to-refresh) |
| POST | `/v1/schedules` | create a scheduled prompt (validates, computes `next_run_at`) |
| PATCH | `/v1/schedules/{id}` | edit / pause |
| POST | `/v1/schedules/{id}/run-now` | test a schedule |
| POST | `/v1/admin/bootstrap` | `X-Admin-Key`: Hermes learns api-anything ops for every store (one-time setup) |
| POST | `/v1/admin/providers/{id}/learn` | `X-Admin-Key`: learn / repair one store |
| GET | `/v1/admin/stats` | `X-Admin-Key`: executor mix (cache / api_anything / hermes), latency, tokens |
| GET | `/v1/go?url=<offer url>` | JWT. `{"url": <link for the user's country>, "country": "MA" \| null}` (see "Links per country") |
| GET | `/health` | liveness (`?deep=true` also checks Supabase). Shows `llm` (bool) and `llm_model` (model name, never the key) |

Simple CRUD (saved products, tracking, notifications, profile) goes **directly from the app to Supabase** under RLS.

### Chat flow: the assistant never starts a research on its own
`POST /v1/chat` → the assistant message goes `pending → complete` with one of these `metadata` shapes:

| `metadata` | when | next step |
|---|---|---|
| `{"type": "chat", "quick_replies": ["Find wireless headphones", "Best laptop under €800", ...]}` | greetings, thanks, small talk, general questions, and **answers about the previous research** (see Follow-ups) | none |
| `{"type": "chat", "action": {"kind": "track", "product_id": "<uuid>"}, "quick_replies": [...]}` | "Track price" / "alert me when it drops" after a research: the app can highlight / open the Track button of that product (text: "Tap **Track** on …") | optional: the app tracks `product_id` like the card's Track button |
| `{"type": "research_offer", "state": "pending", "offer": {"query", "title", "budget_max", "currency", "category", "must_have": [], "brands": [], "exclude_brands": [], "refines"?: "cheaper", "intent": {...}}}` | the message is about a product, or refines the previous research ("cheaper options", "other brands", …) | `POST /v1/messages/{id}/research` → `state` becomes `accepted` (+ `search_id`) or `declined` |
| `{"type": "schedule_confirm", "state": "pending", "schedule": {title, prompt, frequency, time_of_day, days_of_week, cron_expression, timezone}}` | recurring request | `POST /v1/messages/{id}/schedule` → `state` `accepted` (+ `schedule_id`) or `declined` |
| `{"type": "search_answer", "quick_replies"?: ["Which is best?", "Compare top 2", "Cheaper options", "Track price"]}` | the NEW assistant message inserted when a research offer is accepted (has `search_id`, starts `streaming` with "Researching…") | live research (below); every quick reply is understood as a follow-up |

Declining a research offer inserts a short `chat` reply. White-label: no assistant text, ranking `reason` or
progress line ever names a store or domain ("Scanning 4 trusted stores…", "Comparing 12 offers…").
New, optional fields (old apps can ignore them): `chat.action`, `offer.exclude_brands`, `offer.refines`
(`cheaper | budget | brands | exclude | must_have | more | premium`, only on refinement offers),
`offer.intent.language` (ISO 639-1 of the user's message; the answer is written in it). With an LLM configured,
`chat.quick_replies` are written by the model in the user's language, and `research_offer` / `schedule_confirm`
texts are the model's own words (same metadata).

### How replies are written
- **LLM configured** (`LLM_*`): one call per chat turn (`app/core/agent.py`). The model gets a system prompt
  ("AI Shop Assistant", a warm, concise shopping expert), the user's country / currency, the conversation's
  previous research (intent + ranked results with prices, stock, delivery, ratings, key specs), its own last
  replies (never repeated) and the recent history, and returns JSON `{kind: chat|research|schedule|answer, reply,
  language, intent, followup, schedule, quick_replies}`. It recommends, compares and explains trade-offs from the
  stored data plus general product knowledge, proposes research for products it hasn't researched, never invents
  prices / stock, never names stores, answers in the user's language (Arabic, Darija, French, English, German...)
  and uses **bold** for product names and prices. Any error / timeout (~20 s) / invalid JSON -> the rules below.
- **Rules** (no LLM, or fallback): small talk and complaints get varied replies (several variants per reply type,
  never the same text twice in a row in a conversation); "why do you repeat?", "you are not smart", "?" get a
  specific apology. Any product-like message becomes a research offer: shopping verbs + a noun phrase ("I want
  argan oil", "need a gift for my mom") and short noun phrases of 1-6 words that aren't greetings / questions /
  small talk ("Argan oil", "olive oil 1L", "something for dry skin", "huile d'argan"). Language is detected
  roughly (Arabic script -> Arabic, common French / German / Spanish words) for greetings, fallbacks and offers.

### Follow-ups (conversation memory)
Every chat turn loads a conversation context (`app/core/context.py`): the recent history, the latest
completed/partial search of the conversation (its intent + ranked results with the best offer price, stock,
delivery, rating, reviews, key specs and badge) and the latest research offer that wasn't accepted. Then
(`app/core/followup.py`, rule-based; the LLM gets the same context and returns the same shapes):

| User says (after a research) | Reply |
|---|---|
| "Cheaper options", "something cheaper", "too expensive" | `research_offer` for the same product, `budget_max` = 70 % of the median result price (max 80 % of the old budget), rounded down: "Want me to look for cheaper **hydration bladders** under **€25**?" |
| "under 30 euro", "max 25€" (also after a pending/declined offer: "under 50 then") | `research_offer`, same product, new budget |
| "other brands", "not Sony", "no Bose please" | `research_offer` with `exclude_brands` (excluded brands are dropped from the ranking) |
| "from Camelbak", "any Osprey ones?" | `research_offer` with `brands` |
| "and in black?", "what about 2L?", "bigger", "with a bite valve", "without BPA", "waterproof ones" | `research_offer` with the feature added to `must_have` |
| "more options", "show me more", "premium ones" | `research_offer` for the same product |
| "which one is best?", "what do you recommend?", "is the 2nd one worth it?" | `chat`: top pick + why (+ a cheaper alternative) |
| "compare top 2", "compare the first two", "compare 1 and 3", "which is better, 1 or 2?" | `chat`: side by side (price, rating, reviews, delivery, stock, key specs) + verdict |
| "what's the cheapest", "best rated?", "fastest delivery?" | `chat` from the stored results |
| "tell me more about the second one", "#2", "the last one" | `chat`: details of that product |
| "is it waterproof?", "what size is it?", "does the 2nd one have a hose cover?", "which one has 3L?" | `chat` from specs / title; unknown → `research_offer` with the feature in `must_have` ("I don't have that detail…") |
| "how much is it?", "is it in stock?", "which ones are in stock?", "delivery time?" | `chat` from the best offer |
| "Track price", "notify me when it drops" | `chat` with `action: {kind: "track", product_id}` |
| a different product ("I need a laptop") | a normal, fresh `research_offer` (no `refines`) |
| greetings / thanks / small talk | `chat` as before; anything else unclear gets a reply that mentions the current product |

Refinements keep `query` / `title` = the original product; the store agents search for
`brands + query + must_have` and the search cache key includes brands / must-have / excluded brands.

### What the app subscribes to after accepting a research offer
1. `messages` where `conversation_id=eq.<id>`: the new `search_answer` message goes `streaming → complete`.
2. `searches` where `id=eq.<search_id>`: `status`, `progress` (0–100), `providers`.
3. `agent_tasks` where `search_id=eq.<search_id>`: one row per parallel agent (store chips in the UI).
4. `search_results` where `search_id=eq.<search_id>`: ranked product cards (`rank`, `badge`, `reason`), provisional
   while stores answer, final at the end.
5. `offers` for visible products: prices updating live.

## Layout

```
app/
  main.py            FastAPI app, CORS, lifespan
  config.py          all settings (env / .env)
  deps.py            Supabase JWT verification (HS256 secret or JWKS)
  api/               chat, searches, schedules, admin, health
  core/
    agent.py         LLM conversational agent: one JSON call per chat turn (chat | research | schedule | answer)
    intent.py        intent: chat | research | schedule | answer (rule-based classifier, the fallback)
    lang.py          rough language detection for rule-based replies + country names
    regions.py       which stores a user gets (country -> ordered store regions)
    links.py         offer links rewritten for the user's country (GET /v1/go)
    context.py       conversation memory: history + last search intent + ranked results + open offer
    followup.py      follow-ups: refinements -> new research offer, questions -> answers from stored results
    orchestrator.py  discover wave → dedupe → enrich wave → rank → stream answer
    executors/       cache.py · page_images.py · api_anything.py · hermes.py  (the executor ladder)
    matching.py      product fingerprint (GTIN → brand|model → title) + catalog upserts
    ranking.py       deterministic score + badges (LLM only writes the text)
    writer.py        chat replies, research offers, streamed answers (white-label: no store names)
    schedule_time.py next run (daily / weekly / cron, user timezone)
    proxy.py         per-country sticky residential proxy URLs
  db/                PostgREST client (service role) + helpers
  workers/           jobs (chat, search, schedules, tracker, learn/repair), arq settings, Expo push
tests/               unit tests + full pipeline test against an in-memory DB
```

## Agent setup (run once): Hermes + api-anything

Hermes lives at `https://agent-api.bestproductsforme.com` (in `.env`). The setup process makes Hermes prepare
everything on its own server, then checks every store and records the result in Supabase.

1. Fill `.env`: `HERMES_API_KEY` (= `API_SERVER_KEY` on the Hermes server), `SUPABASE_SERVICE_ROLE_KEY`,
   `SUPABASE_JWT_SECRET`, `ADMIN_API_KEY`.
2. Apply `ai shop assistant expo/supabase/migrations/20261217000000_agent_setup.sql` in Supabase Studio > SQL Editor.
3. Run:
   ```powershell
   uv run python -m app.agent check       # Hermes reachable + key OK, Supabase OK, migration applied
   uv run python -m app.agent install     # Hermes: mkdir ~/ai-shop-assistant, git clone api-anything, build, register
   uv run python -m app.agent providers   # each store: learn SEARCH + PRODUCT ops, then test them for real
   uv run python -m app.agent status      # OK active · ~ partial · BLK blocked · ERR failed
   ```
   (`all` runs everything in order; `-v` shows Hermes' live output; `--only amazon_de,ebay` limits stores.)

   More:
   ```powershell
   uv run python -m app.agent scout --countries DE,US   # Hermes finds + tests extra catalog stores, adds working ones
   uv run python -m app.agent rejudge                   # re-check saved test reports with current rules (no Hermes)
   uv run python scripts/research_bench.py "gaming mouse under 60 euro" --country DE   # real-speed search test
   ```
   The bench runs the real pipeline with real Hermes but keeps search rows in memory (nothing written to the DB).

What gets saved:
- `providers.setup_status`: `active` (search + product work) · `partial` (search only) · `blocked` (store refused our
  VPS IP: fix later with a proxy, then `python -m app.agent test`) · `failed`. Plus `setup_error`, `setup_sample`.
- `provider_operations`: the learned api-anything ops per store/task, with status `active | blocked | broken`.
- `agent_setup_runs`: a log of every install / learn / test step with Hermes' JSON report.

After setup, research from the Expo app goes to Hermes. Each task prompt includes the store's exact api-anything
command, so Hermes calls it directly instead of browsing, which is fast and cheap. Blocked and failed stores are skipped.
Calls to Hermes are streamed because Cloudflare in front of the endpoint cuts plain requests after 100 s.

## Connecting the real agents

**Hermes** (research fallback + learning). On the Hermes host, in `~/.hermes/.env`:
```
API_SERVER_ENABLED=true
API_SERVER_KEY=<long random>
HTTPS_PROXY=<your residential proxy>      # Hermes browses through the proxy; never put it in prompts
```
Run `hermes gateway` (serves `http://127.0.0.1:8642/v1`). Then set here `HERMES_MODE=http`, `HERMES_URL`,
`HERMES_API_KEY`.

**api-anything** (fast path, 0 tokens): `npx -y api-anything serve --port 8787` (proxy: `API_ANYTHING_PROXY`).
Set `API_ANYTHING_URL` and `API_ANYTHING_TOKEN` (from `~/.api-anything/serve-token`). Then call
`POST /v1/admin/bootstrap` once. Hermes learns each store, and the results land in `provider_operations`.
`provider_operations.operation` is the op name, or `op:argname` when the op's input isn't `query`/`url`.
After 3 failures in a row an op is marked `broken` and re-learned by the hourly repair job.

**LLM** (the conversational agent + research answer text; strongly recommended). Any OpenAI-compatible Chat
Completions API: `POST {LLM_BASE_URL}/chat/completions` with `Authorization: Bearer {LLM_API_KEY}`. Without it,
the rule-based path (above) is used. Hermes is never used for chat replies or intent: it only does store research.

| Provider | `LLM_BASE_URL` | `LLM_MODEL` (example) | `LLM_API_KEY` |
|---|---|---|---|
| Anthropic (OpenAI-compatible endpoint) | `https://api.anthropic.com/v1/` | `claude-haiku-5-5` (fast, cheap) or `claude-sonnet-5-5` | Claude Console API key |
| OpenAI | `https://api.openai.com/v1` | `gpt-4.1-mini` | OpenAI key |
| OpenRouter | `https://openrouter.ai/api/v1` | `anthropic/claude-haiku-5-5`, `openai/gpt-4.1-mini`, ... | OpenRouter key |

Optional: `LLM_TIMEOUT_S` (default 20; on timeout the rules answer), `LLM_OMIT_TEMPERATURE` (default auto:
temperature is not sent to Claude models / api.anthropic.com, which reject temperature < 1 there),
`LLM_EXTRA_HEADERS` / `LLM_EXTRA_BODY` (JSON merged into every request, e.g.
`LLM_EXTRA_HEADERS={"anthropic-workspace-id": "wrkspc_..."}` for an organization-scoped Anthropic key, or
OpenRouter's `{"HTTP-Referer": "...", "X-Title": "AI Shop Assistant"}`). No `response_format` is sent (Anthropic's
compatibility layer only accepts a strict `json_schema` there): JSON is requested in the prompt and parsed
tolerantly. Anthropic notes its OpenAI-compatible layer is meant mainly for testing/comparing models; it works
for this use, and the native Messages API would be the long-term option. Check `GET /health` -> `llm_model`.

**Stores per user** (`app/core/regions.py`): the profile `country` (ISO-2, set in the app) is the source of truth.
When it is empty, the profile currency points to a region (EUR -> DE, USD -> US, GBP -> GB, INR -> IN,
CAD -> CA, MAD -> MA, DZD -> DZ, TND -> TN, AED -> AE, SAR -> SA, ...). Stores are picked in this order
(`*` = global stores, `providers.country` null: AliExpress, eBay, ...); stores of regions not listed are skipped,
blocked / failed stores are always skipped, at most `MAX_PROVIDERS_PER_SEARCH`:

| User country | Store regions, in order |
|---|---|
| MA | `*`, FR, ES |
| DZ, TN | `*`, FR |
| DE | DE, `*` |
| AT / CH | AT / CH, DE, `*` |
| FR | FR, `*` |
| BE | BE, FR, `*` |
| LU | LU, FR, DE, `*` |
| NL | NL, DE, `*` |
| ES / IT | own, `*` |
| GB | GB, `*` |
| IE | IE, GB, `*` |
| US / CA / IN / AE | own, `*` |
| SA | SA, AE, `*` |
| no country, currency EUR | DE, `*`, any euro-area store |
| other euro-area country | own, `*`, DE, FR |
| any other country | own, `*`, US |
| nothing known | `*`, US |

If no store matches at all, every enabled store is used (better some results than none). Research progress and
answers mention the country only generically ("Scanning 4 trusted stores for you in Morocco…"), never a store.

**Links per country** (`app/core/links.py`, `GET /v1/go`). Products and offers are shared by all users, so links
are stored as the store returned them and rewritten when opened. The Expo app implements the same table
client-side; keep both in sync:

| Link | Rewritten to |
|---|---|
| any `amazon.*` URL with an ASIN (`/dp/X`, `/gp/product/X`, `/gp/aw/d/X`, `/product/X`) | `https://www.<marketplace>/dp/<ASIN>` (query / tracking dropped) |
| any `aliexpress.*` item (`/item/<id>.html`, `?productId=<id>`) | `https://www.aliexpress.com/item/<id>.html` |
| anything else (incl. amazon search pages, `amzn.to`) | unchanged |

Amazon marketplace per country: US amazon.com · CA amazon.ca · MX amazon.com.mx · BR amazon.com.br ·
GB/UK/IE amazon.co.uk · DE/AT/CH/LI amazon.de · FR/MC/LU amazon.fr · BE amazon.com.be · **MA/DZ/TN amazon.fr** ·
ES/PT amazon.es · IT amazon.it · NL amazon.nl · PL amazon.pl · SE amazon.se · TR amazon.com.tr · EG amazon.eg ·
AE amazon.ae · SA amazon.sa · IN amazon.in · JP amazon.co.jp · AU amazon.com.au · SG amazon.sg ·
every other country amazon.com. `/v1/go` uses the profile country, or the currency's region when it is empty.

**Product photos**. Every product should end with a gallery of up to 12 images merged across its offers:
1. discover keeps every image a store's search result has (Amazon gives galleries; AliExpress' search op gives
   `image: null`);
2. per-store enrichment (`images` tasks) tries the cache, then a **direct page fetch**
   (`app/core/executors/page_images.py`: a browser-like GET of the offer page, through `PROXY_URL_TEMPLATE` when
   set, reading `og:image` / `twitter:image` / JSON-LD `image` / Amazon `hiRes` / AliExpress `imagePathList` and
   `"images": [...]` arrays; AliExpress `_50x50` style suffixes are stripped to the full-size image), then
   api-anything, then Hermes;
3. after discover, the top `IMAGES_FILL_TOP` (6) ranked products with < 3 images get the direct page fetch over
   up to 3 of their offers, whatever the store. Only when that finds nothing and the product has fewer than
   `IMAGES_HERMES_BELOW` (1) images, a Hermes images task runs (~50k tokens each, `IMAGES_HERMES_CONCURRENCY` at
   a time). Direct fetches are recorded as executor `api_anything` tier 1 in `agent_tasks` (the table's check
   constraint has no separate value). `IMAGES_DIRECT_FETCH=false` disables them; `HERMES_MODE=mock` never
   fetches real pages.

## Production

```powershell
docker compose up -d --build     # redis + api + 2 workers + api-anything
```
Worker command: `arq app.workers.settings.WorkerSettings` (cron: scheduler every minute, tracker every 15 min,
repair hourly). Set `INLINE_WORKER=false` and `REDIS_URL`.

## Development

```powershell
uv run pytest        # classifier, agent (mocked LLM), white-label, images, regions, links, endpoints, pipeline (mock Hermes)
uv run ruff check app tests scripts
```
