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
- `INLINE_WORKER=true` runs jobs and the scheduler inside the API process (the price tracker only with `PRICE_TRACKING=true`).
- API docs: http://localhost:8000/docs · health: http://localhost:8000/health?deep=true

In the Expo app set `EXPO_PUBLIC_API_URL` (Android emulator `http://10.0.2.2:8000`, phone `http://<PC LAN IP>:8000`)
and use `src/lib/api.ts`.

## Endpoints

A request body over 32 KB gets 413 before the login is checked. Only `/v1/chat` (a photo) and
`/v1/device/jobs/{id}/result` (a page, 8 MB, read after the login check) may be bigger.

| Method | Path | Purpose |
|---|---|---|
| POST | `/v1/chat` | `{message?, conversation_id?, image?: {data: <base64>, mime}}` (a message or a photo is needed) → `202 {conversation_id, user_message_id, assistant_message_id}` (text is never rate-limited). Errors have one easy sentence in `detail`: 413 photo over 2 MB · 422 bad photo / empty request · 429 too many photos · 503 photo search off (see "Photo search"). The assistant row always gets `created_at` = user row + 1 ms, so sorting by `created_at` never shows the reply above the message |
| POST | `/v1/messages/{id}/research` | answer a research offer: `{accept: bool}` → `202 {conversation_id, assistant_message_id, search_id \| null}`. 404 not your pending offer · 409 already answered · 429 `daily search limit reached` (free plan, on accept only) |
| POST | `/v1/messages/{id}/schedule` | answer a schedule proposal: `{accept: bool}` → `200 {schedule_id \| null}` (accept creates the schedule, computes `next_run_at`; 402 when 4 are active already) |
| POST | `/v1/searches/{id}/cancel` | stop a running search |
| POST | `/v1/products/{id}/refresh` | re-price all offers (pull-to-refresh) |
| POST | `/v1/schedules` | create a scheduled prompt (validates, computes `next_run_at`); 402 with a text for the user when 4 are active already, on every plan |
| PATCH | `/v1/schedules/{id}` | edit / pause / resume (402 as above) |
| POST | `/v1/schedules/{id}/run-now` | test a schedule; 429 + `Retry-After` while it runs, within 5 minutes of its last run, or when the 10 runs of the UTC day are used up (cron and run now together) |
| POST | `/v1/admin/bootstrap` | `X-Admin-Key`: Hermes learns api-anything ops for every store (one-time setup) |
| POST | `/v1/admin/providers/{id}/learn` | `X-Admin-Key`: learn / repair one store |
| GET | `/v1/admin/stats` | `X-Admin-Key`: executor mix (cache / api_anything / hermes), latency, tokens |
| GET | `/v1/go?url=<offer url>` | JWT. `{"url": <link for the user's country>, "country": "MA" \| null}` (see "Links per country") |
| DELETE | `/v1/account` | Login needed. Deletes the account and all its data. 204 · 502 Supabase refused |
| GET | `/privacy`, `/support`, `/email/{confirmation,recovery}.html` | No login. Store pages and the Supabase Auth email templates |
| POST | `/v1/push/register` | Login optional. `{token, platform, country, timezone, deals}`: saves the phone for push (guest without login). 204 · 413 over 32 KB · 422 bad token · 429. Needs migration `20261227000000` |
| POST | `/v1/support` | Login optional. `{kind: contact \| report, reason, message, email, message_id}`: a message to the developer, or a reported AI answer (login needed). 204 · 401 · 404 not your answer · 413 over 32 KB · 422 (a guest must give an email) · 429 with `Retry-After` (10 requests per minute per address; in any 24 hours: 20 messages per user, 5 per guest address, 200 for all guests together). Reporting the same answer again gives 204 and saves nothing. Read them in Studio, table `support_messages`. Needs migration `20261229000000` |
| GET | `/v1/public/features` | No login. `{"image_search": bool}`: which optional parts are on |
| GET | `/v1/public/products?country=MA&q=&page=1` | No login. `{items, page, page_size: 12, has_more}` (see "Public products"). 422 bad `country` / `q` / `page` · 429 too many requests |
| GET | `/v1/public/products/{id}?country=MA` | No login. One product with its offers. 404 unknown or not shown in this country |
| POST | `/v1/device/heartbeat` | JWT. Smart browsing: `{platform, network, app_version}` → `{ok, active, extractor_version}`; sets `profiles.device_seen_at` (cleared when Wi-Fi-only and `network=cellular`) |
| POST | `/v1/device/jobs/{id}/claim` | JWT. `200 {...job, job}` (the row, also nested under `job`) · 404 not yours · 409 not queued / expired |
| POST | `/v1/device/jobs/{id}/result` | JWT. The phone's Result → `{accepted: n, requeued, page_currency, requested_currency}` · 404 not yours · 409 not claimed / expired · 422 final URL left the store |
| POST | `/v1/device/test` | JWT. `{provider_ids?, query?}` → `{job_ids, jobs}` (`kind=test` jobs, one per store the user would get; `jobs[]` says per store what it was asked for: `requested_currency` / `requested_language` / `user_currency` / `currency_honoured`) |
| GET | `/v1/device/extractor.js` | public. The extraction script (`application/javascript`, `ETag` / `X-Extractor-Version` = short sha1, `max-age=300`, `If-None-Match` → 304) |
| GET | `/health` | liveness (`?deep=true` also checks Supabase). Shows `llm` (bool), `llm_model` (model name, never the key) and `fx_date` (date of the exchange rates in use, or `"static"`) |

Simple CRUD (saved products, tracking, notifications, profile) goes **directly from the app to Supabase** under RLS.

### Chat flow: the assistant never starts a research on its own
`POST /v1/chat` → the assistant message goes `pending → complete` with one of these `metadata` shapes:

| `metadata` | when | next step |
|---|---|---|
| `{"type": "chat", "quick_replies": ["Find wireless headphones", "Best laptop under €800", ...]}` | greetings, thanks, small talk, general questions, and **answers about the previous research** (see Follow-ups) | none |
| `{"type": "chat", "guidance": "clarify", "clarify": {"term", "question", "options": [{"label", "query"}], "skip": {"label", "query"}, "step", "max_steps": 2, "kind": "options" \| "budget", "lang", "original", "collected": {"budget"?, "currency"?, "query"?, "must_have"?, "recipient"?}, "parent", "repeats"}, "quick_replies": [...]}` | a vague word ("oil", "charger", "case", "cable"...), a broad category ("laptop", "phone", "shoes", "headphones", "tv") or a gift request: ONE clarifying question with tappable options that are real product phrases (the last quick reply is "Just search") | none: the user's next message / quick-reply tap is resolved against the pending clarification (option, free text like "for my toyota diesel", "any", "you decide", "why?", a budget) and becomes a `research_offer` for the refined phrase (max 2 clarifying turns, see `app/core/dialogue.py`, `app/core/ambiguity.py`) |
| `{"type": "chat", "action": {"kind": "track", "product_id": "<uuid>"}, "quick_replies": [...]}` | "Track price" / "alert me when it drops" after a research: the app can highlight / open the Track button of that product (text: "Tap **Track** on …") | optional: the app tracks `product_id` like the card's Track button |
| `{"type": "chat", "compare": {...}, "quick_replies": [...]}` | "Compare top 2 / top 3 / 1 and 3" after a research: a short text + **structured data for a comparison table with images** (shape below) | the app renders `compare`; the text is the intro + verdict |
| `{"type": "research_offer", "state": "pending", "offer": {"query", "title", "budget_max", "currency", "category", "must_have": [], "brands": [], "exclude_brands": [], "stores"?: ["Amazon"], "refines"?: "cheaper", "intent": {...}}}` | the message is about a product, or refines the previous research ("cheaper options", "other brands", …) | `POST /v1/messages/{id}/research` → `state` becomes `accepted` (+ `search_id`) or `declined` |
| `{"type": "chat", "guidance": "store_unavailable", "stores": ["Best Buy"], "draft": {...}, "quick_replies": ["Search all stores"]}` | the user named only stores we can not search (see "Named stores") | "yes" or the quick reply → an offer for all stores |
| `{"type": "schedule_confirm", "state": "pending", "schedule": {title, prompt, frequency, time_of_day, days_of_week, cron_expression, timezone}}` | recurring request | `POST /v1/messages/{id}/schedule` → `state` `accepted` (+ `schedule_id`) or `declined` |
| `{"type": "price_check", "product_id"}` | a schedule made from a product: its offers are read again (`app/workers/price_check.py`), never a search; push only on a drop of more than 3 %, or back in stock | nothing |
| `{"type": "search_answer", "quick_replies"?: ["Which is best?", "Compare top 2", "Cheaper options", "Track price"]}` | the NEW assistant message inserted when a research offer is accepted (has `search_id`, starts `streaming` with "Researching…") | live research (below); every quick reply is understood as a follow-up |

**`compare` shape** (additive field of a `chat` message; 2 or 3 products, `refs` = ranks: "compare 1 and 3", "compare top 3"):
```json
{"products": [{"product_id": "<uuid>", "title": "Short cleaned title (max ~60 chars)", "image": "<first image url>" | null,
               "images": ["<url>", ...], "price": 4.19 | null, "currency": "EUR", "original_price": 5.99 | null,
               "price_user": 46.1 | null, "currency_user": "MAD",
               "rating": 4.6 | null, "review_count": 1200 | null, "in_stock": true | false | null,
               "delivery_eta": "3-5 days" | null, "badge": "best_price" | null, "specs": {"Capacity": "2 L"}}],
 "rows": [{"label": "Price", "values": ["€4.19", "€5.79"], "winner": 0},
          {"label": "Rating", "values": ["4.2★", "4.6★"], "winner": 1},
          {"label": "Reviews", ...}, {"label": "Delivery", ...}, {"label": "Stock", "values": ["In stock", "In stock"], "winner": null},
          {"label": "Capacity", "values": ["2 L", "3 L"], "winner": null}],
 "verdict": "I'd pick #2: it has the lower price and more reviews.", "winner_index": 1}
```
`values[i]` belongs to `products[i]`; `winner` is the winning index per row or `null` (tie / unknown); rows with
no data at all are omitted, spec rows are only the specs every compared product has (max 5, never a winner).
`price` / `currency` are the original offer's; `price_user` / `currency_user` are the same price converted to the
user's currency (`profiles.currency`). Row winners: lowest price (compared in EUR-equivalent), highest rating, more reviews (a product with data beats one
with none: the missing side shows "No reviews yet"), faster delivery, in stock. Price values are always written in the
user's currency only ("46.10 MAD"; no "≈" pairs). `winner_index` = quality / trust score (`followup.overall_scores`): price 2 (EUR,
cheapest = 1), rating 3, reviews 2 (log-scaled), stock 2, delivery 1; missing rating / reviews score 0 (a penalty),
and an unrated product can't beat a solidly reviewed one (>= 4.0★ and >= 50 reviews) unless it is > 2.5x cheaper.
The verdict states the trade-off ("I'd pick #1: it's well reviewed (4.4★, 20,633 reviews). #2 is cheaper (~€7) but
has no ratings, so it's a gamble."). The same trust logic applies to "Which is best?" and to the ranking badge
`best_overall` (an unrated product never gets it over a well-rated one). The text is short ("Here's the head-to-head. **#1** wins on
price; **#2** wins on rating and reviews. I'd pick #2: ...") and never lists full store titles: all follow-up
answers use short titles (cut at the first comma / spaced dash / bracket, max ~60 chars).

Declining a research offer inserts a short `chat` reply. White-label: no assistant text, ranking `reason` or
progress line ever names a store or domain ("Scanning 4 trusted stores…", "Comparing 12 offers…").
New, optional fields (old apps can ignore them): the follow-up types `feedback` and `rated` (LLM `followup.type`; no new metadata keys),
`chat.action`, `offer.exclude_brands`, `offer.refines`
(`cheaper | budget | brands | exclude | must_have | more | premium | location | stores`, only on refinement offers),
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
- **Memory** (both paths): facts the user shares (name, country, likes) are stored in `profiles.memory` (jsonb;
  migration `supabase/migrations/20261217000100_profile_memory.sql` in the Expo repo). Without the column the
  save error is swallowed and the facts are re-read from the conversation history. The LLM prompt always has the
  line "Known facts about the user: ..." and the last 24 messages; the model also returns `memory` (facts of
  the current message). It must end chat replies with a shopping question.
- **Small-talk engine** (`app/core/smalltalk.py`, rule path): "my name is Nabil" -> "Nice to meet you, Nabil! What
  product are you looking for today?"; "what is my name?" -> "Your name is Nabil. What can I help you find?"
  (profile memory, else history); "my name is nabil and you?" = introduction + who the assistant is + question;
  also "how are you", "are you a robot", "who made you", "where are you from", compliments, jokes, "what can you
  do", thanks / bye / ok; names are extracted from "my name is / I'm / I am / call me / je m'appelle / ana / smiti
  / ich heiße / me llamo / اسمي" (never "I'm looking for..."). EN / FR / AR / DE / ES + Latin Darija; variants
  rotate (never the same text within the last replies); the name is used only now and then; unknown non-product
  text gets "I'm not sure I got that, but I'm great at finding products..." variants. Every reply ends with a
  shopping question. Messages with a product request still become research offers (name remembered).
- **Rules** (no LLM, or fallback): small talk and complaints get varied replies (several variants per reply type,
  never the same text twice in a row in a conversation); "why do you repeat?", "you are not smart", "?" get a
  specific apology. Sentences / complaints / questions to the assistant (pronouns, question words, negations, no product signal; e.g.
"why you recommend the one who have no rating") are conversation, never a research offer. Any product-like message becomes a research offer: shopping verbs + a noun phrase ("I want
  argan oil", "need a gift for my mom") and short noun phrases of 1-5 words that aren't greetings / questions /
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
| "that's not logical", "why do you recommend this one?", "makes no sense", "the second has no rating" (also FR / Darija basics) | `chat` (never a research offer): how the pick was made (rows it won), the valid point admitted ("You're right: #2 has no ratings yet, so I shouldn't have put it ahead. Price alone isn't enough."), the corrected pick; quick replies "Show only rated products", "Cheaper options" |
| "show only rated products" | `chat`: the stored results that have ratings and reviews |
| "Track price", "notify me when it drops" | `chat` with `action: {kind: "track", product_id}` |
| a different product ("I need a laptop") | a normal, fresh `research_offer` (no `refines`) |
| greetings / thanks / small talk | `chat` as before; anything else unclear gets a reply that mentions the current product |

Refinements keep `query` / `title` = the original product; the store agents search for
`brands + query + must_have` and the search cache key includes brands / must-have / excluded brands.

### Named stores ("the phone with the best camera in Amazon")
`app/core/store_names.py` reads the store from the user's own message (the chat model returns the product phrase only).
- `offer.stores` / `intent.stores` hold the display names. Only these stores are searched and shown: no other shops, no
  exploring, no Shopify, no wider search with others, and offers of other stores in the shared catalog are left out.
- "cheaper" and other follow-ups keep the store, "what about ebay?" changes it, "search all stores" removes it. A new
  product starts free again. A store named before a clarifying question is remembered.
- A store we can not search ("Best Buy" when it is not in `providers`, "noon.com") is said plainly, nothing is searched.
  Nothing found there: said plainly too (`guidance: "store_empty"`), with "Search all stores".
- **For the app:** the `search_answer` message of such a search has `metadata.stores` (names) and `metadata.store_ids`
  (= `offers.provider_id`) from its insert on; a `compare` answer about it has them too. Show only offers of these stores.
- Names on no list only count as a web address or as "the X store / website" ("a hoodie from Stranger Things" is no store).
  "amazon echo dot", "made in China" or "shoes from Nike" are not stores. "Not on amazon" does not exclude Amazon yet.

### Photo search
Off by default (`IMAGE_SEARCH`). `app/core/photo_search.py`: one Hermes call turns the photo into a short product phrase,
the user's note adds a store, place, budget or colour, and the result is a normal `research_offer`.
- **The photo is not kept:** it lives in the memory of the API process until the call ends. It never goes to the database,
  the queue (Redis keeps jobs on disk, arq logs arguments) or the logs. The user's row only has `metadata.image: true`.
  Hermes itself may keep its sessions: turn that off, or clean them, on the Hermes server.
- **The answer is untrusted:** only 1-10 words of letters, digits, spaces and `.+-` are accepted, never a link. The search
  is marked `intent.shop_text`, so Hermes never gets these words, and a conversation that had a photo is answered by the
  rules, not by Hermes. The same when the user sends the words of such a search again in another chat or a schedule.
- **Needs a second Hermes profile without tools:** the photo itself can hold text that tells the model to use its terminal.
  Photo search stays off until `HERMES_VISION_URL` and `HERMES_VISION_API_KEY` are set and differ from the main ones.
- **Limits:** a request without a Bearer token is refused before its body is read, a body above about 2.8 MB before it is
  parsed. 2 MB per photo, the first bytes must fit the type, 2 open photos per user, `IMAGE_SEARCH_PER_DAY` (20) per user
  and `IMAGE_SEARCH_TOTAL_PER_DAY` (500) for all users (counted in the API process, start again after a restart).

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
    store_names.py   stores the user names in a message
    photo_search.py  a photo -> a product phrase (one Hermes call), limits
    body_limit.py    refuses a too big request early (32 KB; chat has room for a photo)
    smalltalk.py     rule-based small talk + user memory (name, country, likes), steers back to shopping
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
    device_fetch.py  smart browsing: localized store URLs / cookies, job planning, result validation, waiting
  device/
    extractor.js     DOM extractors the app injects into store pages (GET /v1/device/extractor.js)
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
After 3 failures in a row an op is marked `broken` and re-learned by the weekly repair job.

**LLM** (the conversational agent + research answer text; strongly recommended). Any OpenAI-compatible Chat
Completions API: `POST {LLM_BASE_URL}/chat/completions` with `Authorization: Bearer {LLM_API_KEY}`. Without it,
Hermes itself is the chat model when `HERMES_MODE=http` (`LLM_VIA_HERMES=false` turns that off -> rules only).
Hermes has tools, so it never gets text of shop pages: with Hermes as the model, research answers are always the
template text, and the rules answer every chat message after the first search of a conversation.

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

**Store tiers and the affinity map** (`app/core/regions.py`, same rule for EVERY country): the profile `country`
(ISO-2, set in the app) is the source of truth; when it is empty, the profile currency points to a region (EUR -> DE,
USD -> US, GBP -> GB, INR -> IN, CAD -> CA, MAD -> MA, DZD -> DZ, TND -> TN, AED -> AE, SAR -> SA, ...). A user gets,
in this priority order:

1. **LOCAL** - stores of the user's own country (`providers.country == country`), plus `LOCAL_ALIASES` where another
   country's stores are home (AT -> DE, LI -> DE, IE -> GB, MC -> FR, LU -> FR + DE). Once onboarded: Avito / Jumia
   for Morocco, Leboncoin for France, ...
2. **GLOBAL** - international `.com`-style marketplaces (`providers.country` null: AliExpress, eBay, Google Shopping,
   ...) plus the `.com` Amazon store (`amazon_com`) for every country that has no Amazon store of its own in the
   pool (a Moroccan user gets amazon.com here; a Japanese user's `amazon_com` job loads amazon.co.jp).
3. **REGIONAL AFFINITY** - stores of the "families" close to the country (`AFFINITY`, closest first): the French sites
   (amazon.fr, cdiscount, fnac, ...) are focused on France, so they serve francophone / nearby countries and not
   everyone. Countries with big local stores (US, DE, FR, GB, ES, IT, JP, AU, BR, TR, ...) have an empty / tiny list:
   local stores dominate there.

| Country | Affinity families after local + global (`regions.AFFINITY`) |
|---|---|
| MA / DZ / TN | FR only (no DE / ES / IT: the owner does not want German data for Moroccans) |
| SN CI CM ML BF NE TG BJ GN MG CD CG GA DJ MR TD CF KM BI RW HT | FR |
| BE | FR, NL (language `nl`: NL, FR; `de`: DE, FR) |
| CH | DE (language `fr`: FR; `it`: IT) |
| DE AT LI FR GB IE ES IT US BR JP AU AE TR IN SG RU LU | none (local stores dominate; AT / LI -> DE, IE -> GB, LU -> FR + DE are local aliases) |
| NL | BE |
| SE / NO / DK / FI / IS | DE (SE), SE + DE (NO), DE + SE (DK), SE + DE (FI), DE + GB (IS) |
| PL / EE / LV / LT | DE (+ PL for the Baltics) |
| CZ SK HU RO BG HR SI RS BA MK AL ME XK | DE, PL |
| UA | PL, DE |
| GR | DE, IT |
| CY | GR, GB, DE |
| MT | IT, GB |
| PT / AD | ES (AD: ES, FR) |
| MX | US, ES |
| AR CL CO PE UY PY BO EC VE CR PA GT HN SV NI DO CU | ES, US |
| CA / PR | US |
| SA | AE |
| KW QA BH OM | AE, SA |
| EG, JO LB IQ SY PS YE LY SD | AE, SA |
| IL | US, GB |
| PK BD LK NP BT MV | IN, AE |
| MY ID TH VN PH BN KH LA MM | SG |
| HK | SG, JP |
| TW | JP, SG |
| KR | JP |
| NZ FJ PG | AU |
| ZA | GB |
| NG GH KE UG TZ ZM ZW ET NA BW MU | GB, AE |
| KZ / UZ | TR, AE |
| any other country | none (local + global only; euro-area countries not listed: DE, FR) |

**Home-country rules** (`regions.local_allowed` / `affinity_allowed` / `LOCAL_ONLY`, enforced in `onboard.placement`,
`known_stores`, `markets.select_markets` and the `markets_tick` audit `markets.audit_foreign_locals`; violations listed by
`GET /v1/admin/markets/violations`, repaired by `POST /v1/admin/markets/audit`): a LOCAL market row of country X needs a
store whose home country (scout `home_country`, provider country, TLD) is X or an alias; classifieds / used-goods sites
(avito, leboncoin, kleinanzeigen, olx, ...) are home-country only, never affinity or global; affinity = same-language /
close-trade shipping RETAILERS only; affinity stores whose shipping is not confirmed (`ships_to_country` not true) are
fillers of last resort. `amazon_de` for a Moroccan user is a carrier loaded as amazon.fr (`site_used` on the job).

**Search pages are not products**: `extractor.js` generic / `device_fetch.clean_item` drop the store's own search page
(title "Résultats de recherche pour ...", search URLs, the job URL itself); promotion to `active` needs >= 3 distinct
priced product URLs.

**Price verification** (`PRICE_VERIFY*` settings, `matching.apply_verified_price`, `offers.meta`): for AliExpress,
Alibaba, Temu, Shein, Banggood (+ generic marketplaces) the phone reads the product page of the top results after the first
answer; the page's default-SKU price (what the user sees) replaces a listing price that differs by more than 25 % after
fx, the old value is kept in `meta.price_listing`, the SKU range in `meta.price_min/price_max`. AliExpress prices without
a readable currency stay unpriced (no `requested` fallback). The store may still show another price for another SKU.

**Which Amazon / eBay site a job loads** (`regions.amazon_host` / `ebay_host`, used by `device_fetch.build_job`):
the user's own site when the country has one (US amazon.com, CA .ca, GB .co.uk, DE / AT / CH .de, FR / MC / LU .fr,
ES / PT .es, IT, NL, PL, SE, TR, EG, AE, SA, IN, JP, AU, SG, BE .com.be, BR, MX; eBay: US, CA, GB, IE, DE, AT, CH, FR,
ES, IT, NL, PL, AU, SG, BE / LU / MC -> ebay.fr, PT -> ebay.es); otherwise the **global** site (`amazon.com` for the
`amazon_com` store, `ebay.com` for the country-less `ebay` store), and a **regional** store (provider country set:
`amazon_de`, `ebay_fr`, ...) gets the site of the user's first affinity family that has one (Morocco: amazon.fr).
Result: a Moroccan user searches amazon.com + amazon.fr + ebay.com (+ AliExpress), a German one amazon.de + ebay.de
only; stores that resolve to the same page are loaded once. AliExpress always gets the user's country / currency /
language cookies (`aep_usuc_f`). Links: `/v1/go` keeps an Amazon link that is already on a site that serves the
user (Morocco: amazon.com and amazon.fr) and rewrites any other marketplace by ASIN.

**Selection** (`regions.pick_providers` without market rows, `markets.select_markets` with them): tiers are
interleaved so every search mixes local and global stores, affinity stores take at most `limit // 3` slots (1 for
big local markets) and fill the rest only when local + global give fewer stores; the result is ordered local ->
global -> affinity. Blocked / failed stores are skipped (blocked ones come back only through the phone path),
**markets known not to ship to the country (`provider_markets.ships_to_country = false`) are skipped**, and
"never one store only" still applies. The table below is the legacy `REGION_PREFERENCES` tail (stores used only when
fewer than 3 stores qualified before it): MA / DZ / TN then AE, GB; EG then GB. Far stores (IN, CA, US, AU, ...)
are only added, one at a time, when fewer than 2 stores exist at all.

Offers are stored in the store's own currency (a DE store -> EUR, shown as "EUR 4.19" to a MAD user; global stores
-> the page's own currency) and compared in EUR-equivalent (`fx.to_eur`, live rates, see "Exchange rates") for
ranking, badges and "cheapest" / compare.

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
GB/UK/IE amazon.co.uk · DE/AT/CH/LI amazon.de · FR/MC/LU amazon.fr · BE amazon.com.be · **MA/DZ/TN amazon.fr** (default for a foreign ASIN link; a link already on amazon.com / amazon.fr stays, see above) ·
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
3. after discover, **every ranked product** (up to `IMAGES_DIRECT_MAX`, 40) with < 3 images gets the direct page
   fetch (at most `IMAGES_DIRECT_CONCURRENCY`, 6, pages at once) over up to 3 of its offers, then, if nothing was
   found, its other offers (e.g. the same product at another store). AliExpress items are fetched as the canonical
   `https://www.aliexpress.com/item/<id>.html`, then `https://m.aliexpress.com/item/<id>.html`, then the stored URL;
   `window.runParams` / `imageModule` / `"imagePathList"` / `"imageUrl"` are parsed, bot-check / punish pages are
   detected and logged (`page images: <url> -> bot check ...` / `no images (...)` at INFO, so a store that blocks
   the server is visible in the logs). Only for the top `IMAGES_FILL_TOP` (6) products, only when the direct fetch
   found nothing and the product has fewer than `IMAGES_HERMES_BELOW` (0 = off by default) images, a Hermes images task runs
   (~50k tokens each, `IMAGES_HERMES_CONCURRENCY` at a time). Direct fetches are recorded as executor `api_anything` tier 1 in `agent_tasks` (the table's check
   constraint has no separate value). `IMAGES_DIRECT_FETCH=false` disables them; `HERMES_MODE=mock` never
   fetches real pages.

## Exchange rates (FX)

`app/core/fx.py` loads free live rates (no key) from
`https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@latest/v1/currencies/eur.json`, falling back to
`https://latest.currency-api.pages.dev/v1/currencies/eur.json` (`{"date": "...", "eur": {"mad": 11.01, ...}}`, 1 EUR = N units).
Rates are cached in memory for 6 h (5 s timeouts, retry after 10 min on failure); if both URLs fail the last good
rates, or the static table (MAD, DZD, TND, EGP, AED, SAR, INR, JPY, CAD, TRY, CHF, AUD, BRL, MXN, PLN, SEK, ...),
stay in use. Nothing ever raises because of FX. Rates are refreshed at API / worker startup and at the start of every
chat turn, search and tracker run (`await fx.ensure_fresh()`); `GET /health` shows `fx_date`.

- **Comparing**: ranking, best offer, price score, "cheapest", compare winners all use `fx.to_eur`. A budget is in
  `intent.currency` (the user's currency) and is converted before it is applied to offers.
- **Text**: every price written into user-visible text (follow-up answers, compare rows, `search_results.reason`, the
  search answer, research-offer budgets, quick replies, price-alert notifications) is converted into
  `profiles.currency` and formatted by `fx.fmt_money` (`€4.19`, `$12.50`, `£3.00`, `₹650.00`, `45.00 MAD`, `1,249 JPY`).
  A budget the user types in another currency ("under 30 euro") keeps that currency in its offer text.
- **Compare metadata**: `compare.products[*]` keep the offer's numeric `price` + `currency` and add `price_user` +
  `currency_user`.
- **Price alerts**: `tracked_products.target_price`, `last_seen_price` and `lowest_seen_price` are in
  `tracked_products.currency` (the app stores the user's currency there). The tracker converts the best offer's landed
  price (price + shipping) into that currency before comparing and writes the notification in it.

## Smart browsing (the user's phone loads the store pages)

Contract with the app: [`docs/smart-browsing.md`](../ai%20shop%20assistant%20expo/docs/smart-browsing.md) in the Expo
repo (DB: migration `20261218000000_device_fetch.sql`). Code: `app/core/device_fetch.py`, `app/api/device.py`,
`app/device/extractor.js`.

- **When**: `profiles.device_fetch_enabled` and a heartbeat within `DEVICE_FETCH_ONLINE_S` (45 s). Otherwise searches
  run exactly as before. `DEVICE_FETCH=false` turns the feature off for everyone.
- **Store choice**: the usual `regions.pick_providers`, but stores that are blocked on the server
  (`setup_status` blocked / failed) are allowed when the phone can load them. Stores that resolve to the same page
  (amazon_de + amazon_com → amazon.fr for a Moroccan user) are loaded once. Stores not meant for the user's country
  (Walmart / Best Buy outside the US, MediaMarkt outside DE/AT, OTTO outside DE) never get a device job.
- **Localization** (language = `profiles.locale` unless it is the default `en`, else the country's language: MA→fr,
  DE→de, US→en, AE→ar, ...; currency = `profiles.currency`):

  | Store | URL | Cookies / expected currency |
  |---|---|---|
  | Amazon (all) | `https://www.<links.AMAZON_MARKETPLACE host>/s?k=<q>&language=<ll_CC>`, product `/dp/<ASIN>?language=` | `i18n-prefs=<CUR>`, `lc-<site>=<ll_CC>`, `sp-cdn="L5Z9:<CC>"` (deliver-to country) on `.<host>`; user currency (Amazon Currency Converter: not every currency is offered, the test screen shows it) |
  | AliExpress | `https://www.aliexpress.com/w/wholesale-<q-dashed>.html?SearchText=<q>`, product `/item/<id>.html` | `aep_usuc_f=site=<site>&c_tp=<CUR>&region=<CC>&b_locale=<ll_CC>`, `intl_locale`, `aep_common_f` on `.aliexpress.com`; `<site>` is the country's own AliExpress site (`ALI_SITE_BY_COUNTRY`) or `glo` for countries without one (MA, DZ, TN: `site=fra` would price the page like a French shopper's); user currency, verified against the page |
  | eBay | country site (MA/DZ/TN/BE/LU→ebay.fr, AT→ebay.at, GB→ebay.co.uk, ...) `/sch/i.html?_nkw=<q>` | none; site currency (EUR on ebay.fr: eBay converts foreign listings itself) |
  | Google Shopping | `https://www.google.com/search?tbm=shop&q=<q>&hl=<ll>&gl=<cc>&cr=country<CC>` | none; the country's currency, except `GOOGLE_FOREIGN_CURRENCY` countries (MA, DZ, TN, EG, ...) where Google prices in EUR whatever we ask - the job says EUR and the store goes last in the plan |

- **Headers**: every job carries `headers = {"Accept-Language": "<ll-CC>,<ll>;q=0.9,...,en;q=0.7"}`
  (`accept_language()`: the user's language for their country, then the country's other language - `ar` for
  MA/DZ/TN - then English) and, only when `DEVICE_FETCH_USER_AGENT` is set, a `user_agent`. Both are optional
  columns (migration `20261218000100_device_fetch_resident.sql`): without them the API drops the fields and
  keeps working. The app's own WebView UA is already a real phone UA, so no UA is sent by default - a wrong one
  changes the page layout and breaks the extractors.
- **What the stores really honour** (one real search from a Moroccan phone, MA / MAD / fr):

  | Store | Requested | Served | Fallback |
  |---|---|---|---|
  | Amazon (amazon.fr) | fr + MAD | **fr + MAD** ✅ | - |
  | eBay (ebay.fr) | fr + EUR | fr + EUR ✅ (site currency) | fx converts EUR → MAD for display |
  | Google Shopping | fr + MAD | fr + **EUR** ❌ | page currency is kept as EUR, fx converts, store ranked last |
  | AliExpress | fr + MAD | fr + whatever `aep_usuc_f` was accepted ⚠️ | the page's own currency is read and reported; no currency readable → the price is dropped |
  | Product pages | fr + user currency | now always report `page_currency` | server executors |
  | Walmart / Best Buy (US) | `walmart.com/search?q=` · `bestbuy.com/site/searchpage.jsp?st=<q>&intl=nosplash` | Best Buy `intl_splash=false`; USD |
  | MediaMarkt (DE/AT) · OTTO (DE) | `mediamarkt.<de\|at>/de/search.html?query=` · `otto.de/suche/<q>/` | EUR |
  | Nike · Steam · Craigslist (if enabled) | `nike.com/<cc>/w?q=` · `store.steampowered.com/search/?term=&cc=&l=` · `craigslist.org/search/sss?query=` (US/CA) | local currency |

- **Flow in a search** (worker): one `device_fetch_jobs` row per store (`kind=search`, expires in
  `DEVICE_FETCH_JOB_TTL_S`), then the search waits up to `DEVICE_FETCH_WAIT_S` (20 s) by polling the jobs every
  `DEVICE_FETCH_POLL_S` (0.5 s, one query per search). The result endpoint runs in the API process: it validates the
  items and hands them to the worker through Redis (`device:result:<job id>`, 10 min) or, without Redis (inline mode),
  process memory. Items then go through the normal path (`matching.upsert_item` → offers → enrich → ranking →
  realtime), offers keep the page's currency (FX converts for display). The store's `agent_tasks` row is completed
  with `executor=api_anything`, `used_proxy=false`, `result.device=true`. A job that fails, is blocked or times out
  falls back to the server executors, unless the store is blocked on the server (then the task fails with
  `device: <reason>`). Leftover jobs are marked `expired`.
- **Product pages**: after the discover wave, the top `DEVICE_FETCH_PRODUCT_TOP` (6) ranked products with < 3 photos
  or no specs get a `kind=product` job for their best offer (`amazon_product`, `aliexpress_product`, else the generic
  product extractor); price / photos / specs / rating are applied to the catalog. Missed ones go to the normal photo fill.
- **Currency never decides whether a user gets products.** Two rules:
  1. A job never asks a store for the USER's currency (MAD / DZD ... come back as text the extractor cannot read, or
     the store ignores them). It asks for a deterministic CANONICAL currency per store family
     (`device_fetch.canonical_currency`): Amazon = its host's own (amazon.com USD, .co.uk GBP, .fr/.de/.it/.es/.nl
     EUR, .ca CAD, .in INR, .ae AED, .sa SAR, .eg EGP, .com.tr TRY, .co.jp JPY, .com.au AUD), `i18n-prefs` set to
     that; AliExpress = **USD** (`c_tp=USD`, whatever the user's country); eBay = the site's own (ebay.com USD,
     .co.uk GBP, .fr/.de/.it/.es EUR ...); Google Shopping = EUR for the countries it prices in EUR, else the
     country's own; Walmart / Best Buy USD; MediaMarkt / OTTO EUR; Nike / Steam = the country's. Language,
     `Accept-Language` and country cookies are unchanged. `/v1/device/test` reports `requested_currency` (canonical)
     and `user_currency` (info only).
  2. Offers keep the STORE currency; ranking, budgets ("under 8000 MAD"), compare tables, follow-ups and texts
     convert to the user's currency through `fx` (live rates, static table for anything unknown, never raises).
- **Currency fallback chain** (`device_fetch.finish_currency`) for a price the page did not label
  (`items[].currency_source`: `page` = a code in the page's data, `meta` = JSON-LD / og tags, `symbol` = the rendered
  price text, `unknown`): (1) the page-level currency the page itself reported, (2) the HOST-native currency of a
  single-currency store site (`host`: amazon.fr = EUR), (3) the canonical currency REQUESTED in the job
  (`requested`) - safe because it is deterministic per store and not the user's. Google Shopping and the generic
  extractor only *expect* a currency, so they have no step 3. Only when all fail the listing is kept with
  `price: null`. This replaces the old "drop the price when unknown" rule, which emptied searches of users whose
  currency the store printed as "MAD 45,90" / "45,90 Dhs" / "DH 45,90". `page_currency` stays what the page really
  served (never a fallback). `host` / `requested` are stored in `offers.currency_source` as `unknown` until a
  migration widens its check constraint (`matching.db_currency_source`).
- **Unpriced listings are still results**: `ranking.rank` keeps a product whose offers have no price
  (`unpriced_offer`), orders it after the priced ones of the same relevance band (score x `UNPRICED_FACTOR` 0.6) and
  the app shows "Price on request" (`price: null`). The orchestrator queues a phone `product` job for up to
  `UNPRICED_READ_MAX` (6) of them (`device_detail_plans`), and the price is written to the offer when it arrives.
  The extractor reads `MAD 45,90`, `45,90 Dhs`, `DH 45,90`, `45,90 د.م.`, `US $12.34`, `CA$`, `Rs.`, `₺`, `kr`,
  `zł`, Arabic-Indic digits and the usual 1.234,56 / 1 234,56 / 1,234.56 number formats
  (`tests/test_currency_fallback.py`).
- **Resident-proxy mode** (`DEVICE_FETCH_IMAGES_FIRST`, on): while the phone is online it is the default source
  for photos, specs, rating, stock and price of the top products - the per-store enrich wave skips its `images`
  task, and `page_images` / Hermes only run for products the phone did not deliver (or when no phone is online).
  Product jobs may use ANY store the product is offered at (best offer first), photos are merged full-size
  (AliExpress `_50x50`, Amazon `._AC_UY218_` suffixes stripped) up to 12, and `apply_enrichment("specs", ...)`
  MERGES specs so a later server task can never wipe what the phone collected.
- **Interrupted jobs are retried**: a result whose error says `interrupted` / `timeout` / `background` /
  `cancel` / `webview` / `network` (the app was backgrounded mid-load) goes back to `queued` with a fresh
  `expires_at` while `attempts < DEVICE_FETCH_MAX_ATTEMPTS` (2), instead of failing at once; the same happens to
  a job still `claimed` when the search's wait window ends (`device_fetch.requeue`, jobs never claimed are
  `expired` as before). After the last attempt the store falls back to the server executors.
- **Validation** of every result: job owner = JWT user, status `claimed`, not expired (a claim extends the expiry to
  at least now + 30 s), final URL on the job's host or the same store family (422 otherwise), item URLs on that family
  (others dropped), https images only, prices > 0 and < 200k EUR, at most `DEVICE_FETCH_MAX_ITEMS` (60) items, html
  over 1.5 MB ignored; empty items + html → JSON-LD / og:* parsed on the server. `test` jobs only record
  `page_language` / `page_currency` / `item_count` / `duration_ms` / `bytes` / `error`, no products.
- **Privacy**: opt-in per user, only the user's own searches create jobs, only the owner can read (RLS) or
  claim / answer (API) a job, results never feed another user's job; cookies set on the phone are locale / currency
  preferences only (never consent or login cookies). The phone never solves captchas (`blocked: true`).
- **Settings**: `DEVICE_FETCH` (true), `DEVICE_FETCH_ONLINE_S` (45), `DEVICE_FETCH_WAIT_S` (20), `DEVICE_FETCH_POLL_S`
  (0.5), `DEVICE_FETCH_JOB_TTL_S` (60; test jobs 3x), `DEVICE_FETCH_PRODUCT_TOP` (6), `DEVICE_FETCH_MAX_ITEMS` (60),
  `DEVICE_FETCH_SEARCH_STORES` (0 = `MAX_PROVIDERS_PER_SEARCH`), `DEVICE_FETCH_MAX_CONCURRENT` (3, reported to the
  app in the heartbeat), `DEVICE_FETCH_MAX_ATTEMPTS` (2), `DEVICE_FETCH_IMAGES_FIRST` (true),
  `DEVICE_FETCH_USER_AGENT` ("").

### Shipping to the user's country

Offers are shared by all users, so what a phone sees about shipping is stored **per country**
(`offers.ships_to`, migration `20261222000000_shipping_docs.sql`):
`{"MA": {"ok": false, "at": "<iso>", "text": "Does not ship to Morocco"}, "US": {"ok": true, ...}}`.

- **Reading it**: `extractor.js` reads the shipping / delivery signal from the page the user's phone loaded (stores
  render their own "ships to your location" state there): eBay search cards (delivery cost / free / "Does not ship
  to") and the item page's shipping block (`ebay_product`), Amazon cards and product pages ("cannot be shipped to
  your selected delivery location", `#exports_desktop_undeliverable_buybox`, delivery date lines), AliExpress
  product pages ("Ship to", "Cannot ship", "not available in your country"). Cues are language-agnostic
  (EN / FR / DE / ES / IT / AR); a negative cue always beats a positive one. Each item gets `ships_to_user`
  (true / false / null) and `shipping_text`.
- **Storing it**: `matching.upsert_item(item, provider, currency, country)` merges the answer into
  `offers.ships_to[country]` (other countries stay; no answer = nothing written); product jobs refresh it
  (`matching.record_shipping`). Both tolerate the column being missing (first rejected write drops it).
- **Using it**: `ranking.rank(..., country)` **drops offers whose `ships_to[user country]` is false** (a product left
  without offers disappears; "Comparing N offers" doesn't count them), **ranks unknown ones lower**
  (`UNKNOWN_SHIP_FACTOR` 0.92, never hidden; stores of the user's own country count as shipping) and the reason text
  adds "+<cost> shipping" when the cost is known. At market level `provider_markets.ships_to_country=false` keeps
  a store out of the selection.
- **Google Shopping**: prices are read from classes, `aria-label`s and price-looking leaf spans (never struck-through
  ones); the redirect URL stays the item `url`, the real merchant URL is decoded into `merchant_url`. A market whose
  relevant items carry no price at all (>= 3 relevant items, none priced) counts as a failure for THAT country, so the
  normal health machine demotes it there (no country is special-cased).

## Store documentation for agents

`app/core/provider_docs.py` keeps one doc per store in `provider_docs` (markdown + JSON), generated from live state:
domain, family, how it loads (phone extractor id / server), every market (kind, tier, status, path, shipping verdict,
search URL template, health, last error), languages / currencies the phones really got per country
(`device_fetch_jobs`), shipping coverage (`offers.ships_to`), api-anything operations and known quirks (bot checks,
consent pages). It is rebuilt after onboarding, setup / test runs and whenever a market changes status (debounced to
one rebuild a minute); a short version of the relevant docs is added to the Hermes learn / test prompts. Admin
(`X-Admin-Key`): `GET /v1/admin/providers/docs` (index, `?refresh=true` rebuilds all) and
`GET /v1/admin/providers/{id}/doc` (markdown; `?format=json` for the data, `?refresh=true` to rebuild first).
`PROVIDER_DOCS_ENABLED=false` turns it off. Tolerant to the table being missing.

## Public products (no login)

`app/core/storefront.py` shows guests the products of everybody's searches. Only product and offer facts are returned.
- **Shown:** priced offers of known shops (`known_stores.is_known_host`: our own store list, Amazon, eBay, AliExpress,
  Etsy; no classifieds), read in the last `PUBLIC_MAX_AGE_DAYS` (14), not known to be out of stock, not known to refuse the
  country. Never shown: sex products (word list), prices under 30% of the usual price of the same product, photos that are
  not on a known shop's servers. `description` is always null (free text from phones).
- **Who may write public data** (`app/core/provenance.py`): users' phones report many offers, and a phone can lie. Every
  offer write stores its source in `offers.meta.source` (server, or phone + the sealed account). Phone data is public only
  from accounts at least `PUBLIC_MIN_ACCOUNT_DAYS` (7) old, up to `PUBLIC_MAX_OFFERS_PER_DAY` (300) writes a day and
  `PUBLIC_MAX_OFFERS_PER_ACCOUNT` (1000) offers in the list. A newer account sees its own results as before, but changes no
  title, photo or rating of a product others know, and guests keep seeing the last trusted price (`offers.meta.public`).
- **Without `q`:** only special products. `deal` = 10-80% below the old price, `top_rated` = 4.3+ stars from 100+ reviews,
  `best_price` = cheapest of 2+ shops. **With `q`:** all products whose title / brand has every word
  (at least 2 characters, the first 8 words count).
- **Order:** shops of the country, shops that ship there (`local: true` for both), then world and neighbour shops, then the
  rest. Inside each step the shops take turns.
- **Links** are cleaned of tracking parameters and get the country's site like `/v1/go`.
- **Load:** one snapshot (at most 5000 newest offers) stays in memory for 2 minutes; the search runs on it (2 threads at
  most, finished lists are kept), so the search text never reaches the database.
- **Rate limit** (`app/core/rate_limit.py`): `PUBLIC_RATE_PER_MINUTE` (120) per client address, counted in the API process.
  The address comes from the last `X-Forwarded-For` entry (written by Traefik); when that is a Cloudflare address, from
  `CF-Connecting-IP`. Update the Cloudflare list there when https://www.cloudflare.com/ips/ changes.

## World shops first

Every search in every country starts with the world core (`app/core/world_core.py`): eBay, Amazon (the site right for
the user), AliExpress, Google Shopping and Etsy, loaded by the user's phone when it is online. A refusal of our *server*
(`provider_markets.status` blocked / dead / degraded) does not leave them out; only a disabled provider or
`ships_to_country=false` does. Without a phone only the core shops the server can reach are used.

- Other shops (local ones first, chosen by the rules below) are a **bonus**: they fill the free places up to
  `MAX_PROVIDERS_PER_SEARCH`, always at least 2. Their phone jobs are created after the core ones and the answer
  does not wait for them; what they find still streams into the same search. Shops phones mostly fail to load
  (Banggood in production: 2 of 16) get no place.
- The answer waits for the first shop that **brought a product**; a shop that fails fast does not end the wait.
- "... in Morocco": the shops of that place lead and are waited for, then the world shops. "... from Etsy": only that shop.

**Shopify Global Catalog** (`SHOPIFY_CATALOG`, off by default; `app/core/executors/shopify_catalog.py`): one server call per
search for products that ship to the user's country, beside the store pages. Titles and links are untrusted: cleaned,
never sent to Hermes, shop pages never opened by the server. Timeout 6 s, 10 minutes cache, a pause after a refusal. The
first use adds a disabled `providers` row `shopify_catalog` (offers need it). Shopify's rules: calls without a key share
one limit and are not for production; keep price / stock 10 minutes and texts / pictures 24 hours at most; no product
database built from it; links stay as given. Our `products` / `offers` tables keep data longer: solve that and get a key
before production use.

## Self-learning store markets

Stores are data, not code: every user gets **local** stores of their country, then **global** ones, then
**regional-affinity** ones (see "Store tiers and the affinity map"): a US user amazon.com / ebay.com / bestbuy, never
amazon.fr; a Moroccan user Moroccan stores once discovered, then amazon.com / ebay.com / AliExpress, then amazon.fr
(the French family); and the list keeps growing and healing itself.
At most 10 products per search (ranking) is unchanged; the store count per search is `MAX_PROVIDERS_PER_SEARCH`.

**Flow**
1. *First search from a country works immediately* with the stores that already exist (seeded markets / regions).
2. In the background `onboard_country(country)` (arq job, queued once, `_job_id=onboard:<CC>` + the
   `country_onboarding` row as lock) asks Hermes for the country's stores (only a list: domain,
   kind local | global, **tier** local | global | affinity, ships-to-country, search URL with `{q}`; an affinity store
   of another country is registered as a `global` market row of THIS country with `[affinity]` in its notes, so its
   health and shipping are tracked per country; stores that don't ship there are not listed), registers them as `providers` (enabled, `needs_proxy`,
   `setup_status='pending'`) + `provider_markets` rows (`candidate`), probes each one cheaply (a phone of that
   country when one is online, plain server HTTP through the country proxy; 0 tokens) and only for stores that
   return products runs Hermes/api-anything learn + test (`agent.setup.setup_provider`). Verified stores become
   `active` (`partial` -> `testing`). Hermes spend is capped (settings below); when a cap is hit the run stops
   and resumes later without a second discovery.
3. From then on every user of that country uses those stores (selection below). The first user pays, all benefit.
4. *Continuous learning*: each search adds **one exploration store** (a `candidate`/`testing` market of the user's
   country, least recently checked first, due for a check). It runs in parallel and never extends the wait window;
   its products are shown only if the market is already `active` AND they pass the relevance gate (so in practice
   never) - the result only updates the health stats. Real stores report their result too.
5. `markets_tick` (cron, every 15 min) re-checks markets whose `next_check_at` passed with a canned query
   (api-anything op, else server HTTP, else the phone), resumes unfinished onboardings. A
   `done` country is never set up again (admin `force` only); a failing one is tried `ONBOARD_MAX_ATTEMPTS` (3) times.
   Broken api-anything operations are re-learned once a week (`repair_tick`, Monday 03:07).

**Selection** (`app/core/markets.py: select_markets`): rows of the user's country + `*` (global). Local ACTIVE and
global ACTIVE markets (plus the `.com` Amazon store) are interleaved (local first), so both kinds get a slot; affinity
stores (rows of kind `global` for the country, or the `AFFINITY` families from `regions.py`) fill at most `limit // 3`
slots and the rest only when local + global are short; final order local -> global -> affinity -> filler; `blocked`/`dead` markets only when
the user's phone is online and the market's `via` is `device`/`both`; `ships_to_country=false` is skipped;
`degraded` markets (and `active` ones whose `via` is still `none`) only fill up to 3 stores. ONLY proven (`active`, working path) markets take primary slots: `candidate` / `testing` ones are exploration probes only, until the health machine promotes them. `markets.store_wait_budget(market)` caps how long one store may hold a search (6 s unproven, `STORE_WAIT_ACTIVE_S` proven). A country without local
markets takes all its affinity stores from `regions.py`; with local markets one affinity store is kept. No rows / table missing / nothing usable -> the old `regions.pick_providers` list. Stores without a dedicated
phone extractor are loaded with the `generic` extractor from the market's `search_url_template`.

**Health** (`record_market_result`; thresholds are constants in `markets.py`):

| from | event | to |
| --- | --- | --- |
| candidate | 1 ok result | testing |
| testing | 3 ok results total and avg relevance >= 0.6 | active |
| active | 3 failures in a row | degraded |
| degraded | 6 failures in a row | blocked |
| blocked | 20 failures in a row | dead |
| candidate / testing | 4 failures in a row | blocked |
| degraded | 1 ok | active |
| blocked / dead | 1 ok | degraded (then 1 more ok -> active) |

"ok" = the store returned products and at least one passed the relevance gate; products that all fail the gate
for a niche query are a "neutral" result (only the averages move). A failure schedules the next check after
`15 min * 2^(fails-1)` (max 7 days); active stores are re-probed every 12 h, unproven ones may be explored again
after 10 min. `via` records which path works (`device`, `server`, `both`).

**Tables** (migration `20261220000000_provider_markets.sql` in the Expo repo; additive, seeds markets from the
existing `providers` rows; service role only): `provider_markets`, `country_onboarding`. Until it is applied the
API logs one warning and keeps using `regions.py`.

**Settings**: `MARKETS_ENABLED` (true), `MARKETS_EXPLORE` (true), `ONBOARD_COUNTRIES` (true; also needs
`HERMES_MODE=http`), `ONBOARD_MAX_STORES_PER_RUN` (12 Hermes learn/test runs per run), `ONBOARD_DAILY_TOKEN_BUDGET`
(300000 GLOBAL Hermes tokens per rolling 24 h, all countries and runs; an estimate - `ONBOARD_SCOUT_ESTIMATE_TOKENS` 40000 / `ONBOARD_CALL_ESTIMATE_TOKENS` 60000 - is reserved atomically before EVERY Hermes call, real tokens are accounted after; `ONBOARD_MAX_TOKENS_PER_RUN` 150000; one onboarding run at a time; `ONBOARD_COUNTRIES=false` is a kill switch; `GET /v1/admin/markets` shows `budget` used/reserved/remaining/by_country and `why_not_active` per market), `ONBOARD_CONCURRENCY` (2, max 2),
`ONBOARD_MAX_ATTEMPTS` (3), `ONBOARD_MAX_STORES_LISTED` (25), `MARKETS_TICK_BATCH` (6 re-checks per tick).

**Local stores the server cannot load (HTTP 403 from the data-centre IP).** The user's phone is a real local IP, so
`markets.reprobe_via_device(country)` re-probes `blocked` / `dead` / unproven markets of a country through the phone of a
user OF THAT COUNTRY (never another country's): two `search` jobs with the store's canned category queries, judged by
relevance and by >= 3 distinct priced product urls, recorded with `via='device'` (per-path counters). Success:
`blocked`/`dead` -> `testing` (a thinner result stays blocked + `needs_extractor`), then the normal machine promotes it
to `active` after 3 relevant results. A 403 on the phone too keeps `blocked` with the exponential backoff; a phone that
never answers records nothing. Triggers: `markets_tick` (cron, batch 6, only when such a phone is online) and the START
of a search (`SearchRun._local_probe_targets`: up to 2 local markets never tried on a phone, in parallel, never delaying
the answer; their products show only when the market is `active` and passes the relevance gate).

**Store-family extractors** (`app/device/extractor.js`, ids in `device_fetch.STORE_EXTRACTORS`, family tag via
`known_stores.family`): `jumia_search` (`article.prd`, `a.core`, `h3.name`, `div.prc`, `div.old`, `img.img[data-src]`),
`magento_search` (`li.product-item`, `.product-item-link`, `[data-price-type=finalPrice] .price`, `.old-price`,
`img.product-image-photo`; electroplanet / kitea / bricoma / marjane / hmall), `prestashop_search`
(`article.product-miniature`, `.product-title a`, `.price`, `.regular-price`), `shopify_search` (`.product-card`,
`/products/` links), `woocommerce_search` (`li.product`, `.woocommerce-loop-product__title`, `.price ins/del`),
`avito_search` (listing links `/fr/.../*.htm` + "DH" price text), `decathlon_search`, `sephora_search`, `zara_search`;
every one falls back to embedded JSON state (`__NEXT_DATA__`, `__NUXT__`, `__INITIAL_STATE__`, JSON scripts), JSON-LD
and the generic extractor, which now also recognises Magento / PrestaShop / WooCommerce / Shopify / Jumia markup and
waits for the cards (not just the first JSON-LD block). Node tests: `tests/test_store_families.py` +
`tests/js/fake_dom.js`.

**Location constraint** ("in Morocco", "in Casablanca"; `Intent.location {country, city?, text}`, read defensively):
its country replaces the profile country for store selection, shipping checks and ranking (the phone is not used for a
place it is not in); ranking prefers offers from stores of that country (x1.15), then verified `ships_to[country]`
(x1.08), unknown last (x0.85, never hidden), and picks the local offer of a product sold by several stores.

**Accessory compatibility** (`relevance.compat_check`): "<accessory> for <device model>" queries ("phone case for pixel
9 pro") parse the target model (family + number + variant words); a title must list EXACTLY that model (Pixel 9 Pro !=
Pixel 9 Pro XL != Pixel 9, "9/9 Pro" lists both); other variants of the number are dropped, a title listing >= 5 models
or >= 3 phone brands is universal spam: a close (tier 2) match only, and dropped when a clean exact-fit listing exists.

**Which stores a search asks** (`app/core/categories.py`): stores that cannot sell the product are skipped (no DIY shop
for shoes), local stores that fit come first, then Amazon and the other global stores. The query is sent in the store's
language (`app/core/local_query.py`, French). A local store without a verdict gets ONE Hermes / api-anything setup in
the background (`onboard.setup_local_store`, only when `API_ANYTHING_URL` is set); afterwards its API answers first
(0 tokens). Stores that refuse the server are loaded by the user's phone. When the phone's page has no readable product,
`app/core/page_cards.py` reads the page HTML itself (free). An optional last step, one small Hermes call
(`SNAPSHOT_HERMES=false` by default, needs `HERMES_MODE=http`), is only made for the shops in
`app/agent/known_stores.py` of the user's country, not for stores found by an agent or a user. The page is untrusted and
Hermes has tools, so no word, class or link of the page is sent: each text is a placeholder (`TEXT_3`) with its length,
plus the amounts that look like prices, written again by the API (`149.00 MAD`). Hermes answers placeholder + price; the
title comes from the card. Limits: once per search, once per user and day, `SNAPSHOT_MAX_PER_DAY`, the Hermes token
budget (`ONBOARD_DAILY_TOKEN_BUDGET`, `ONBOARD_COUNTRIES=false` stops it too), and per country and store once
a week plus one call for each other user a rule needs; a call that taught no rule locks the store for one hour only.
What a call teaches is one small reading rule (Redis `snapshot:rule:<CC>:<host>`, 30 days; no text, price or link of the
page). It is a candidate (`...:candidates`), used for its own user only, until the pages of `SNAPSHOT_RULE_USERS` (3)
different users gave the same rule. Then every user in that country reads that store without AI. Only accounts of at
least `SNAPSHOT_RULE_MIN_ACCOUNT_DAYS` (7) days make AI calls and confirm or remove rules (age from Supabase Auth;
unknown = no); new users still get the free reading and the shared rules. Test servers can set it to 0.
When a product page the phone opened in the same search shows a price that differs by more than
`PRICE_VERIFY_TOLERANCE`, the rule stops for that user. It is removed for everybody after such reports from 2 different
users, or when it cannot read the pages of 2 different users without a success in between; the weekly locks of that
store and country go too, so it can be learned again at once (the daily limits stay). Not stopped: 3 old accounts
sharing a wrong rule, 2 removing a good one; a wrong price whose product page nobody opens.

**Admin** (`X-Admin-Key`): `GET /v1/admin/markets?country=MA` lists the markets that serve that country (its own +
global) with status / via / counters, and the onboarding rows; `POST /v1/admin/markets/onboard {"country": "MA"}`
forces a discovery run (202; `queued:false` when one is already pending or running). Store docs:
`GET /v1/admin/providers/docs`, `GET /v1/admin/providers/{id}/doc` (see "Store documentation for agents").

## Production

```powershell
docker compose up -d --build     # redis + api + 2 workers + api-anything
```
Worker command: `arq app.workers.settings.WorkerSettings` (cron: scheduler every minute, markets every 15 min,
repair weekly, tracker every 15 min only with `PRICE_TRACKING=true`). Set `INLINE_WORKER=false` and `REDIS_URL`.

## Development

```powershell
uv run pytest        # classifier, agent (mocked LLM), white-label, images, regions, links, endpoints, pipeline (mock Hermes)
uv run ruff check app tests scripts
```
