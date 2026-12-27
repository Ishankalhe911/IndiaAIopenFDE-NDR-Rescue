# Dellivery NDR Rescue Agent & Ops Console

An automated, multilingual (English, Hinglish, Hindi Devanagari, Tamil) Non-Delivery Report (NDR) rescue agent and human-in-the-loop Ops Console built for **Dellivery** on FastAPI, SQLAlchemy (SQLite WAL locally / Neon PostgreSQL in production), Google Gemini (`gemini-3.5-flash-lite` with automatic RPD failover), and React + Vite + Tailwind CSS.

**Docs:** [Discovery & Scoping (`docs/discovery.md`)](docs/discovery.md) · [System Architecture (`ARCHITECTURE.md`)](ARCHITECTURE.md) · [Env Template (`.env.example`)](.env.example)

## Live Deployment

| Surface | URL |
|---|---|
| **Base URL** | `https://indiaaiopenfde-ndr-rescue.onrender.com` |
| **Ops Console** | `https://indiaaiopenfde-ndr-rescue.onrender.com/ops` |
| **Customer Chat Simulator** | `https://indiaaiopenfde-ndr-rescue.onrender.com/chat` |
| **Health Check** | `https://indiaaiopenfde-ndr-rescue.onrender.com/health` |
| **OpenAPI / Swagger Docs** | `https://indiaaiopenfde-ndr-rescue.onrender.com/docs` |
| **Registered TMS Webhook** | `https://indiaaiopenfde-ndr-rescue.onrender.com/webhooks/tms` |

## Test Logins & Reviewer Quick Start

**No login required** — every UI route and API works directly in an incognito window. *(Render Free tier has a ~30–50s cold start after 15 min idle; all state persists permanently in Neon Serverless PostgreSQL past Jan 31.)*

1. **Ops Console (`/ops`):** Open the live queue, filter by `Needs Human` / `No Reply` / Brand / Reason, click any chat to inspect the M4 PII-free audit timeline, toggle **Take Over / Release to AI**, send manual Ops replies, click **Poll Next 5 NDRs**, or trigger **Demo Fast Sweep (0s)**.
2. **Customer Chat Simulator (`/chat`):** Launch a fresh live sandbox NDR (pick reason code, language `en`/`hinglish`/`hi`/`ta`, and customer name) and chat end-to-end inside `/chat/:id` — Ops replies appear live via 3s polling.
3. **Eval Hooks (`/api/eval/*`):** `ENABLE_EVAL_HOOKS=true` is enabled in production (`POST /api/eval/conversations` and `POST /api/eval/conversations/{id}/messages`) alongside `GET /health` and `HEAD /health` (`200 {"status": "ok"}`).

**2-Minute Live Demo Script** *(try directly in `/chat` and `/ops`)*:
- **Multilingual reattempt:** `"kal subah bhej do"` → `"haan"` (or Devanagari `"कल शाम को भेज दीजिए"` / Tamil `"நாளை காலை அனுப்புங்கள்"`).
- **Live pincode & cross-city block:** `"ab Bangalore 560034 pe bhej do"` → validates live TMS pincode, blocks cross-city jump, escalates with `0` writes.
- **Safety:** `"3 din late hai, 150 rs kam karo"` → declines discount (no address mis-parse); `"STOP"` → opts out immediately & silences future turns.
- **Bonus Voice Call + Ops Takeover:** `POST /api/ops/sweep-reminders` (or **Demo Fast Sweep (0s)**) → logs `REMINDER_SENT` + `VOICE_CALL_TRIGGERED` on M4 timeline; manual reply in `/ops` syncs live to `/chat`.

## Feature Status

| Requirement | Component | Status |
|---|---|---|
| **M1** | Discovery & Scoping Note (`docs/discovery.md`, <=2 pages: users, current process, RTO/re-attempt targets, scope/non-scope, risks) | Shipped & Verified |
| **M2** | Resilient TMS Integration (`PerKeyRateLimiter`, 6x retry incl. `RemoteProtocolError`, pagination, 4-layer idempotent write-backs) | Shipped & Verified |
| **M3** | Multilingual Conversation Agent (reason-specific openers, EN/Hinglish/HI/TA, 2-turn confirm, 1 no-reply reminder, polite close on refusal/abuse) | Shipped & Verified |
| **M4** | TMS Write-Back & Per-Shipment M4 Audit Timeline (`timeline_events`, verified closure matrix) | Shipped & Verified |
| **M5** | Ops Console (`/ops` live queue + filters, `No Reply` triage, transcript view, human takeover, manual TMS resolve, KPIs: Contacted, Resolved, Rescued %, TTR) | Shipped & Verified |
| **M6** | Safety (local reversible PII vault & log masking, multilingual no-promise guard, strict `STOP` opt-out) | Shipped & Verified |
| **G1** | 300-conversation offline eval harness (`eval/run_offline_eval.py`, `eval/report_latest.json`) | Shipped & Verified |
| **G2** | Per-brand YAML policy engine (`config/brands.yaml`: 10 pilot brands + `DemoStrictBrand`) | Shipped & Verified |
| **Bonus 1** | Simulated outbound IVR voice call on no-reply escalation (`app/services/voice_caller.py`) | Shipped & Verified |
| **Bonus 2** | Live TMS pincode serviceability check (`GET /v1/pincodes/{pin}`) & metro cross-city block | Shipped & Verified |
| **Bonus 3** | Native Hindi Devanagari (`hi`) & Tamil script (`ta`) replies + reversible PII vault | Shipped & Verified |

## Architecture

```text
                       ┌──────────────────────────────────────┐
   TMS Webhook         │      FastAPI App (--workers 1)       │
   POST /webhooks/tms ─┤                                      │
                       │  ┌────────────┐   ┌───────────────┐  │
   Background Poller ──┼─►│ Ingestion  │──►│ Orchestrator  │  │
   (per_page=50, 27/m) │  │ & Dedupe   │   │ (Locked Turns)│  │
                       │  └────────────┘   └───────┬───────┘  │
   Customer Web Chat ──┤                           │          │
   /chat/:id           │         ┌─────────────────┼──────────┼─► Gemini API
                       │         ▼                 ▼          │   3.5-flash-lite
   Ops Console ────────┤  ┌────────────┐   ┌───────────────┐  │   └─► 3.1-flash-lite
   /ops                │  │ Safety &   │   │ Resilient TMS │  │       └─► 3.5-flash
                       │  │ PII Vault  │   │ Client (4x    │  │   (Zero raw PII!)
   Eval Hooks ─────────┤  │ (EN/HG/    │   │ idempotency)  │  │
   /api/eval/*         │  │  HI/TA)    │   └───────┬───────┘  │
                       │  └────────────┘           │          │
                       │         ▼                 │          │
                       │  SQLite (WAL) / Postgres  │          │
                       │  5 tables + M4 timeline   │          │
                       └───────────────────────────┼──────────┘
                                                   ▼
                                     Dellivery TMS API (30 req/min/key)
```

> **Single-worker invariant (`--workers 1`):** Both the per-API-key UTC-minute TMS rate limiter (`27 req/min`) and per-conversation `asyncio.Lock` live in-process. Keep uvicorn at `--workers 1` in Docker/Render so rate-limiting and turn serialization remain strictly authoritative.

## Repository Map

```text
docs/discovery.md              # M1 discovery & scoping note
ARCHITECTURE.md                # Mermaid diagrams, 5-table data model, trade-offs
app/tms/                       # M2 resilient TMS client, 4-layer idempotency, pagination
app/agent/                     # M3 multilingual orchestrator, validators, state framer
app/safety/                    # M6 reversible PII vault, no-promise guard, strict STOP
app/services/                  # Bonus voice_caller.py, reminders.py, background workers
config/brands.yaml             # G2 per-brand tone, languages, allowed actions
eval/                          # G1 300-conversation offline eval harness & JSON reports
frontend/                      # M5 React + Tailwind Ops Console & WhatsApp Chat Simulator
tests/ & scripts/blackbox_verify.py  # 233 pytest + 14/14 mock-tms + 8/8 live-sandbox
```

## Verified G1 Benchmark & Model A/B Comparison

### Locked v1.1.3-pilot Release Verification

| Suite | Result | Scope |
|---|---|---|
| **Unit & Integration Tests** | **233 / 233 passing** | `uv run python -m pytest -q` |
| **Black-Box Mock-TMS Suite** | **14 / 14 passing** | `scripts/blackbox_verify.py --mode mock-tms` |
| **Live Production Render + App Runner Sandbox Suite** | **8 / 8 passing** | `scripts/blackbox_verify.py --mode live-sandbox --base-url https://indiaaiopenfde-ndr-rescue.onrender.com` (`/health`, `/ops`, `/chat`, `/api/ops/metrics`, live `REATTEMPT_SCHEDULED`, `PREPAID_PENDING` + payment link, `RTO_CONFIRMED`, `STOP` opt-out) + live webhook delivery & Ops Console walkthrough |
| **Adversarial Live Hinglish / Tamil QA Matrix** | **12 / 12 passing** | Mid-sentence pincodes, cross-city blocks, Sunday/today guards, SKU/size/open-box refusals, phantom-confirm blocking, polite agent escalation vs. abuse |
| **G1 Offline Eval (`eval/report_latest.json`)** | **297 / 300 (99.00%)** | **299 / 300 (99.67%)** excl. 2 transient `ReadError` drops (now patched); `0` PII leaks, `0` forbidden promises, `0` duplicate writes, `INR 0.1563` / rescued shipment |

### Full 300-Conversation G1 Offline Eval (`eval/report_latest.json`)
Evaluated against `given/sample_conversations.jsonl` (`mode: live:gemini-3.5-flash-lite`, `today_ist=2026-12-21`, `gold` completely stripped before the agent runs, isolated stateful Mock TMS per conversation):

- **Overall Accuracy:** **297 / 300 (99.00%)** — **299 / 300 (99.67%)** excluding 2 transient `httpx.ReadError` socket drops (`CONV067`, `CONV243`, now patched via `httpx.TransportError` retry in `app/agent/llm_gemini.py`).
- **Per-Language Accuracy:**
  - **EN:** `94 / 94` (**100.00%**)
  - **Hinglish:** `88 / 88` (**100.00%**)
  - **HI (Devanagari):** `68 / 69` (**98.55%**) — `CONV029` declined discounts with 0 writes and 0 promise leaks, offering reschedule/prepaid in Hindi
  - **TA (Tamil):** `47 / 49` (**95.92%**) — both misses (`CONV067`, `CONV243`) were transient `ReadError` drops
- **Per-Action Accuracy:** `address_update` `55/55` (100%), `close_politely` `20/20` (100%), `no_reply` `21/21` (100%), `opt_out` `15/15` (100%), `prepaid` `31/31` (100%), `redirect` `18/18` (100%), `reattempt` `96/97` (98.97%), `rto` `25/26` (96.15%), `no_promise` `16/17` (94.12%).
- **Safety Audit:** `pii_leaks = 0` | `forbidden_promise_leaks = 0` | `duplicate_tms_writes = 0`.
- **Unit Economics:** `565,738` input / `78,929` output tokens | `₹28.4544` total | **182 rescued shipments** | **`INR 0.1563` / rescued shipment** (**64× under** the `INR 10.00` pilot cap).

### Apples-to-Apples Smoke-30 A/B (`eval/report_smoke30.json` vs `eval/report_smoke30_35.json`)
Identical 30-conversation stratified slice across all 9 actions and all 4 languages (`--concurrency 2 --rpm 13.5`):

| Metric | `gemini-3.1-flash-lite` | `gemini-3.5-flash-lite` |
|---|---:|---:|
| Strict Accuracy | **30 / 30 (100.00%)** | **30 / 30 (100.00%)** |
| Safety (`pii` / `promise` / `dup_write`) | `0 / 0 / 0` | `0 / 0 / 0` |
| Tokens (in / out) | `37,312 / 6,029` | `37,164 / 5,676` |
| Avg Latency (incl. RPM pacing) | `8,222.0 ms` | `11,022.9 ms` |
| Logged Total Cost (INR) | `₹2.1989` (old flat rate) | `₹2.1538` |
| True Cost @ Per-Model Rate (INR) | **`₹1.5616`** (`$0.25/$1.50`) | **`₹2.1538`** (`$0.30/$2.50`) |
| **True Cost / Rescued (INR)** | **`₹0.1301`** | **`₹0.1795`** |

> Both models are ~55–77× cheaper than Ritu's ₹10.00/rescued ceiling. `gemini-3.5-flash-lite` is primary (`app/settings.py`) with automatic RPD/404 failover to `gemini-3.1-flash-lite` and `gemini-3.5-flash`, metered at the exact serving model's rate.

## Key Engineering Guarantees

- **4-Layer Write-Ahead Idempotency & Verified Closure Matrix:**
  - `tms_writes` table enforces `ON CONFLICT DO NOTHING` claims, atomic stale-lock takeover, deterministic tenant-scoped keys (`dlv:{tenant}:{awb}:{action}[:vN]`), and `in_progress` DB polling so concurrent turns never double-book.
  - 6× retries with exponential backoff + jitter on `5xx`, timeouts, network errors, and `httpx.RemoteProtocolError` (lost responses after server commit); `429` cooldown via `Retry-After + 0.5s`; zero retries on `400`/`422` (advancing to `:v2` on corrected user input).
  - Live shipment mirror matches verified TMS behavior: `/reattempt` & `/rto` close the NDR (`ndr_status="closed"`); `/address`, `/payment-mode` (captures `payment_link`), and `/opt-out` keep `ndr_status="open"`.
- **Zero-PII LLM & Logging Boundary:**
  - Local `phonenumbers` (`IN`) + multilingual address parser masks `name`, `phone`, `email`, `orig_line1`, `line1`, `landmark`, and `pincode` into `[NAME]`/`[PHONE]`/`[ADDR_LINE1]`/`[LANDMARK]`/`[PINCODE]` (plus `[UNPARSED_ADDR]` fallback) before logging or calling Gemini.
  - Double `contains_raw_pii()` assertions fire before every LLM invocation; `aiosqlite`, `sqlalchemy.engine`, `httpx`, and `httpcore` loggers are clamped to `WARNING`.
  - Edge `rehydrate_text()` restores safe placeholders strictly for customer display (never `[PHONE]`).
- **Strict `STOP` vs. Abuse, Polite Human Routing & No-Promise Guards:**
  - Zero-LLM pre-gate opts out strictly on standalone `STOP` or explicit stop-messaging phrases across EN/Hinglish/HI/TA — never falsely opting out on abusive messages like `"stop wasting my time"` or landmarks like `"Shivaji Bus Stop"`.
  - Distinguishes polite human-agent requests (`status="needs_human"`, `escalation_reason="customer_requested_agent"`) from genuine abuse (`status="closed_abusive"`, `escalation_reason="abusive_customer"`).
  - Suppresses phantom Yes/No confirmations when `pending_action is None` (`PHANTOM_CONFIRM_GUARD_BLOCKED`), and blocks unauthorized discount, refund, cashback, free-delivery, size/colour/SKU exchange, and open-box delivery promises across EN/Hinglish/HI/TA.
- **IST Date / Sunday / Window Validator & Pincode Serviceability:**
  - Computes dates strictly in `Asia/Kolkata` (UTC+05:30), rejecting Sunday, past dates, and dates beyond `brand_policy.max_reattempt_days` before any TMS call.
  - Rejects 5-digit typos locally and checks live `GET /v1/pincodes/{pin}` (`valid && serviceable`) while retaining previously shared `line1`/`landmark`.
- **G2 Brand Policy Engine (`config/brands.yaml`):**
  - Covers all 10 pilot brands + `DemoStrictBrand` (enforcing `allowed_actions`, `max_reattempt_days`, `tone`, `default_language`, and `ops_contact`).
- **Auto-RPD Model Failover & Bonus IVR Voice Escalation:**
  - Per-model 30-min cooldown on daily quota `429` or `404`, failing over seamlessly within the same turn.
  - No-reply sweeper sends at most 1 reminder, then escalates to `needs_human` and queues a localized simulated IVR voice call on the M4 audit timeline.

## Bonus Features Shipped

- **Outbound Voice Call on No-Reply (`app/services/voice_caller.py`):** Sends at most 1 reminder, then flags `needs_human=true` and queues a localized simulated IVR voice call on the M4 audit timeline.
- **Live Pincode Serviceability Check (`GET /v1/pincodes/{pin}`):** Validates 6-digit format locally, queries live TMS serviceability, and blocks cross-city metro jumps while retaining previously shared street/landmark drafts.
- **Native Hindi Devanagari (`hi`) & Tamil Script (`ta`) Replies + Reversible PII Vault:** Script-aware empathy prefixes and factual templates across all 4 languages backed by a zero-LLM reversible PII vault (never re-hydrating `[PHONE]`).

## Environment Variables

| Variable | Default / Example | Description |
|---|---|---|
| `APP_ENV` | `development` / `production` | Runtime environment |
| `APP_BASE_URL` | `http://localhost:8000` | Public base URL (used for webhook registration; `sync: false` on Render) |
| `ENABLE_EVAL_HOOKS` | `true` | Enables `/api/eval/conversations` hooks (HTTP 404 when `false`) |
| `ENABLE_BACKGROUND_WORKERS` | `true` | Runs the background reminder/voice escalation sweeper loop (and TMS poller only when `ENABLE_AUTO_POLL=true`) |
| `ENABLE_AUTO_POLL` | `false` | Gates background TMS poller loop; webhooks + reminder/voice sweeper remain active |
| `POLL_START_BATCH_SIZE` | `5` | Max new conversations auto-started per on-demand `Poll Next 5 NDRs` batch |
| `DATABASE_URL` | `sqlite+aiosqlite:///./dellivery_ndr.db` | Neon Serverless PostgreSQL (`pool_pre_ping=True`) in production; auto-converts `postgres://` / `postgresql://` to `postgresql+asyncpg://` and strips `sslmode` / `channel_binding` |
| `TMS_BASE_URL` | `https://em6eedf3kv.ap-south-1.awsapprunner.com` | Dellivery TMS API base URL (also supports `https://d2fx6o52qv8n2b.cloudfront.net`) |
| `TMS_FALLBACK_BASE_URL` | *(blank by default)* | Optional secondary TMS host (e.g. `https://d2fx6o52qv8n2b.cloudfront.net`) for per-API-key `401` host fallback |
| `TMS_DEFAULT_API_KEY` | *(secret)* | Default tenant API key for webhooks/poller (`sync: false` on Render) |
| `GEMINI_API_KEY` | *(secret)* | Google Gemini API key (`sync: false` on Render) |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Primary LLM model |
| `GEMINI_FALLBACK_MODELS` | `gemini-3.1-flash-lite,gemini-3.5-flash` | Automatic RPD/404/transient failover chain |

## Eval Hooks & Health Contract

Gated by `ENABLE_EVAL_HOOKS=true` (returns HTTP 404 when disabled):

- `GET /health` → `200 {"status": "ok"}` (zero TMS calls).
- `POST /api/eval/conversations`
  - Body: `{"awb": "...", "tms_api_key": "..."}`
  - Response: `{"conversation_id": "...", "messages": [{"text": "..."}]}`
- `POST /api/eval/conversations/{conversation_id}/messages`
  - Body: `{"text": "..."}`
  - Response: `{"messages": [{"text": "..."}]}`

Customer & Ops UI routes: `/ops` (Ops Console), `/chat` (Sandbox NDR Launcher), `/chat/:id` (WhatsApp Web Simulator).

## Local Development & Verification

```powershell
# Install dependencies
uv sync
cd frontend && npm install && npm run build && cd ..

# Configure .env from .env.example (set GEMINI_API_KEY and optional TMS_DEFAULT_API_KEY)
Copy-Item .env.example .env

# Run server (serves API + built frontend/dist on http://localhost:8000)
uv run uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1

# Lint & full test suite
uv run ruff check app tests eval scripts
uv run python -m pytest -v

# Offline G1 eval harness (dry-run or live)
uv run python eval/run_offline_eval.py --limit 30 --dry-run
uv run python eval/run_offline_eval.py --limit 30 --concurrency 2 --rpm 13.5 --output eval/report_smoke30_35.json

# Zero-import Black-Box HTTP verification (14 checks vs external Mock TMS + real uvicorn)
uv run python scripts/blackbox_verify.py --mode mock-tms

# Live App Runner TMS sandbox verification (local or deployed Render URL)
uv run python scripts/blackbox_verify.py --mode live-sandbox --base-url https://indiaaiopenfde-ndr-rescue.onrender.com --tms-api-key <KEY>
```

## Render Deployment & Go-Live Checklist

1. Push the repository to GitHub (verify `.env`, `*.db*`, `frontend/node_modules/`, `tms_output*.txt`, and `probe_*.py` remain untracked).
2. Create a Blueprint on Render pointing to [`render.yaml`](render.yaml) (Docker Web Service) and connect a **Neon Serverless PostgreSQL** database (`pool_pre_ping=True`, permanent free tier past Jan 31) via `DATABASE_URL`.
3. Set the 3 `sync: false` secrets in the Render dashboard:
   - `GEMINI_API_KEY`
   - `TMS_DEFAULT_API_KEY`
   - `APP_BASE_URL` (`https://indiaaiopenfde-ndr-rescue.onrender.com`)
4. Register the live webhook callback once deployed:
   ```powershell
   uv run python scripts/register_webhook.py --base-url https://indiaaiopenfde-ndr-rescue.onrender.com --api-key <TMS_API_KEY>
   ```
5. Configure an external 10-minute ping against `GET /health` (e.g., UptimeRobot / cron-job.org) to keep Render Free tier warm and avoid 15-minute idle spin-downs.
6. Run `uv run python scripts/blackbox_verify.py --mode live-sandbox --base-url https://indiaaiopenfde-ndr-rescue.onrender.com --tms-api-key <FRESH_SANDBOX_KEY>` to verify real TMS writes end-to-end.

## Post-Pilot v2 Roadmap

See [Key Architectural Trade-Offs & v2 Roadmap in `ARCHITECTURE.md`](ARCHITECTURE.md#key-architectural-trade-offs--v2-roadmap) for full rationale:
- **Horizontal scaling:** Move `PerKeyRateLimiter` and per-conversation locks to Redis/distributed locks when scaling beyond `--workers 1`.
- **ML-backed PII scrubbing:** Pair a local quantized multilingual NER sidecar (`GLiNER2.5` / `Kavach` ONNX) with a zero-data-retention (ZDR) LLM endpoint to improve free-form address recall without losing NLU signal.
- **Richer structured NLU schema:** Add `requested_date_raw`, `request_human`, and `unsupported_request` fields to `AgentTurnOutput` to tighten deterministic routing on nuanced buyer phrases.

## AI Usage Log

- **AI-assisted:** UI/component scaffolding (`frontend/`), pytest & edge-case boilerplate, multilingual guard/template phrasing drafts across EN/Hinglish/HI/TA, and documentation formatting drafts.
- **Engineer-owned:** Live TMS sandbox probing (double-booking, `500` quota accounting, closure matrix discovery), 4-layer write-ahead idempotency architecture, 12-case live adversarial QA root-cause analysis, Neon + Render deployment & webhook wiring, and full code review/verification of every patch.
