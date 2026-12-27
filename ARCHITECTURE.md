# System Architecture — Dellivery NDR Rescue Agent & Ops Console

This document describes the production architecture, turn lifecycle, data model, safety guarantees, and operational topology of the **Dellivery NDR Rescue Agent**. Every module path, class name, table, column, and endpoint matches the live codebase.

---

## 1. System Overview & Architecture Diagram

```mermaid
flowchart TB
    subgraph External["External Surfaces & Users"]
        WH["TMS Webhook\nPOST /webhooks/tms"]
        CHAT["Customer WhatsApp Simulator\n/chat, /chat/:id"]
        OPS["Ops Console\n/ops"]
        EVAL["Eval Hooks\nPOST /api/eval/conversations\nPOST /api/eval/conversations/{id}/messages"]
    end

    subgraph App["FastAPI Service (uvicorn --workers 1)"]
        ING["Ingestion & Dedupe\napp/tms/ingestion.py"]
        ORCH["Conversation Orchestrator\napp/agent/orchestrator.py\n(per-conversation asyncio.Lock)"]
        PII["Pre-LLM PII Vault & Scrubber\napp/safety/pii_guard.py"]
        LLM["Gemini LLM Client\napp/agent/llm_gemini.py\n3.5-flash-lite → 3.1-flash-lite → 3.5-flash"]
        VAL["Deterministic Guards\nvalidators.py · state_framer.py\noutput_guard.py · opt_out.py"]
        TMS["Resilient TMS Client\napp/tms/client.py\nPerKeyRateLimiter (27 req/min)"]
        WRK["Background Workers\napp/services/workers.py\nPoller · Reminder Sweeper · VoiceCallAdapter"]
    end

    subgraph Data["Data & External APIs"]
        DB[("PostgreSQL (Neon/Render)\npool_pre_ping=True\nSQLite WAL locally")]
        TMSAPI["Dellivery TMS API\n30 req/min/key\nGET /v1/ndr?status=open"]
        GEMINI["Google Gemini API\nZero raw PII"]
    end

    WH --> ING
    CHAT --> ORCH
    OPS --> ORCH
    OPS --> TMS
    EVAL --> ORCH
    WRK --> ING
    WRK --> ORCH

    ING --> DB
    ORCH --> PII
    PII --> LLM
    LLM --> GEMINI
    LLM --> VAL
    VAL --> ORCH
    ORCH --> TMS
    TMS --> TMSAPI
    TMS --> DB
    ORCH --> DB
    WRK --> DB
```

### Component Responsibilities

| Module Path | Key Symbols | Responsibility |
|---|---|---|
| `app/main.py` | `create_app`, `lifespan` | Wires routers (`/health`, `/webhooks`, `/api/chat`, `/api/ops`, `/api/eval`), CORS, static `frontend/dist` SPA mount, and `BackgroundWorkers`. Clamps noisy loggers (`aiosqlite`, `sqlalchemy.engine`, `httpx`, `httpcore`) to `WARNING`. |
| `app/tms/ingestion.py` | `ingest_ndr_payload`, `poll_open_ndrs_once` | Normalizes `reason_code`, strips default sandbox remarks, computes `customer_masked_label`, and atomically upserts `shipments` with AWB + `opted_out` deduplication. |
| `app/tms/rate_limiter.py` | `PerKeyRateLimiter` | Clock-aligned UTC-minute token limiter (`max_per_minute=27`, keeping headroom under TMS's `30/min` cap) plus `429 Retry-After + 0.5s` cooldowns (capped at `65s`). |
| `app/tms/client.py` | `TmsClient` | Bearer-auth `httpx.AsyncClient` with per-API-key `401` host fallback via `TMS_FALLBACK_BASE_URL`, 6× exponential backoff + jitter on `5xx`, `TimeoutException`, `NetworkError`, and `RemoteProtocolError`; zero retries on `400`/`422`; write-ahead idempotency ledger integration. |
| `app/safety/opt_out.py` | `is_opt_out_message` | Zero-LLM matcher for standalone `STOP` and explicit stop-messaging phrases (EN/Hinglish/HI/TA); ignores abuse (`"stop wasting my time"`) and landmarks (`"Bus Stop"`). |
| `app/safety/pii_guard.py` | `init_pii_vault`, `mask_known_pii`, `parse_and_mask_turn`, `rehydrate_text`, `contains_raw_pii`, `is_cross_city_change` | `phonenumbers` (`IN`) + multilingual address/landmark/pincode parser; `[UNPARSED_ADDR]` fail-safe; generic noun fallback on unpopulated address placeholders; never re-hydrates `[PHONE]`. |
| `app/safety/output_guard.py` | `contains_forbidden_promise`, `enforce_no_promise`, `enforce_open_turn_no_claim`, `append_ops_contact_if_missing` | Clause-level multilingual blocker for discount, refund, cashback, free-delivery, size/colour/SKU exchange, and open-box promises, plus false `OPEN_TURN` completion claims. |
| `app/agent/validators.py` | `resolve_reattempt_date`, `detect_explicit_invalid_date`, `normalize_slot`, `extract_unique_slot`, `validate_pincode_format` | Strict `Asia/Kolkata` (IST) calendar/Sunday/window validation, clock-time & multilingual slot parsing, and strict `^[1-9]\d{5}$` pincode checks. |
| `app/agent/state_framer.py` | `build_default_agent_state`, `sanitize_empathy_prefix`, `render_state_block`, `stitch_framed_reply` | Persisted PII-free `agent_state` schema, script-aware `empathy_prefix` sanitizer, tone-bucketed (`formal` vs `warm`) factual templates across EN/Hinglish/HI/TA, and COD handover nudge. |
| `app/agent/llm_gemini.py` | `GeminiLlmClient`, `MODEL_PRICING_INR_PER_1M` | Structured JSON output (`AgentTurnOutput`), exact per-model INR metering, `httpx.TransportError` + `429`/`5xx` retries, and automatic 30-minute cooldown failover across `gemini_model_chain`. |
| `app/agent/orchestrator.py` | `ConversationOrchestrator` | Serialized turn engine enforcing Layer-1 pre-gates, soft re-engagement for `no_reply_after_reminder`, local pincode/date/unparsed guards, 2-turn single-track confirmation, negative-prefix & polite-`"no"` rules, phantom-confirm blocking, and synchronous TMS write-back. |
| `app/services/workers.py` | `BackgroundWorkers` | Runs `reminder-sweeper` whenever `ENABLE_BACKGROUND_WORKERS=true`, while `tms-poller` is additionally gated by `ENABLE_AUTO_POLL` (default `false`) to avoid flooding pre-seeded sandbox backlogs. |
| `app/services/reminders.py` | `sweep_no_reply_conversations` | Sends at most 1 reminder, then escalates silent chats (`needs_human=True`, `outcome_action="no_reply"`, `escalation_reason="no_reply_after_reminder"`) and triggers `VoiceCallAdapter`. Never re-escalates once `last_customer_msg_at` is set. |
| `app/services/voice_caller.py` | `VoiceCallAdapter` | Simulated outbound IVR voice caller queuing localized scripts across EN/Hinglish/HI/TA and logging `VOICE_CALL_TRIGGERED` on the M4 audit timeline. |
| `app/config/brands.py` | `BrandPolicy`, `load_brand_registry`, `get_brand_policy` | Loads G2 per-brand policy from `config/brands.yaml` (`allowed_actions`, `max_reattempt_days`, `tone`, `default_language`, `ops_contact`) for all 10 pilot brands plus `DemoStrictBrand`. |
| `app/api/ops_routes.py` | `/api/ops/*` | KPIs, paginated SQL-searched queue (`limit=150`, max `500`) with `No Reply` triage ordering, M4 audit timeline detail, human takeover, manual ops replies, idempotent manual TMS resolve, capped on-demand polling (`max_start=5`), and reminder sweep. |
| `app/api/chat_routes.py` | `/api/chat/*` | Live sandbox NDR launcher (`/api/chat/sandbox`), customer chat polling state, and message turn forwarding. |
| `app/api/webhooks.py` | `POST /webhooks/tms` | Accepts flat or nested TMS webhook envelopes, deduplicates by AWB, and triggers immediate Turn-0 outreach. |
| `app/api/eval_routes.py` | `/api/eval/*` | Synchronous evaluation hooks gated by `ENABLE_EVAL_HOOKS=true` (HTTP `404` when disabled). |

> **Single-Worker Invariant (`--workers 1`):** Both the per-API-key UTC-minute TMS rate limiter (`PerKeyRateLimiter`, `27 req/min`) and per-conversation `asyncio.Lock` map (`_CONV_LOCKS`) live in-process. Keep uvicorn at `--workers 1` in Docker/Render so rate-limiting and turn serialization remain strictly authoritative without requiring a separate Redis cluster.

---

## 2. End-to-End Turn Lifecycle & Safety Boundaries

```mermaid
sequenceDiagram
    actor C as Customer
    participant O as Orchestrator (Locked)
    participant P as PII Guard / Vault
    participant V as Deterministic Guards
    participant G as Gemini API (Failover Chain)
    participant T as Resilient TMS Client
    participant D as PostgreSQL / SQLite

    C->>O: POST message (raw text)
    Note over O: Acquire per-conversation asyncio.Lock<br/>(+ SELECT ... FOR UPDATE on Postgres)

    rect rgb(240, 248, 255)
        Note over O: 1. Zero-LLM Pre-Gates
        O->>O: human_takeover / opted_out / closed_abusive / STOP opt-out
        O->>O: Soft re-engage if no_reply_after_reminder
        O->>O: Hard lock if phase == ESCALATED
    end

    Note over O,P: 2. Language / Script Detection + 3. Reversible PII Vault
    O->>P: parse_and_mask_turn(text, pii_vault, awaiting_address)
    P-->>O: masked_text + extracted (line1, landmark, pincode, city)
    O->>D: Persist Message(masked_text, display_text)

    alt Local Pincode / Unparsed Address / Explicit Sunday-Today
        O->>V: validate_pincode_format / check_pincode / detect_explicit_invalid_date
        V-->>O: Deterministic reply or STAGED_ADDRESS_UPDATE / CROSS_CITY_BLOCKED
        O->>D: Persist reply + M4 timeline event (0 LLM calls)
        O-->>C: Display reply
    else Standard Turn
        O->>P: assert not contains_raw_pii(masked_text & user_prompt)
        Note over O,D: Release SQLite write lock before LLM network call
        O->>G: 4. generate_turn(system_prompt + AUTHORITATIVE agent_state)
        G-->>O: AgentTurnOutput (intent, lang, slots, confirms_pending, empathy_prefix)

        O->>V: Apply negation/polite-no guards, BrandPolicy (G2),<br/>IST date/slot & COD prepaid checks
        alt Confirmed Pending Action
            O->>T: Idempotent POST with Idempotency-Key (claim_tms_write)
            T->>D: Mark tms_writes succeeded + mirror Shipment + TMS_WRITE_OK
        end

        Note over O,V: 5. Post-LLM Safety Nets
        O->>V: state_framer (tone-aligned copy + script-checked empathy_prefix)
        O->>V: enforce_open_turn_no_claim + phantom-confirm guard
        O->>V: enforce_no_promise (discounts, refunds, size/SKU, open-box)
        O->>P: Edge rehydrate_text() (never restores [PHONE])
        O->>D: Persist Message + updated agent_state + M4 timeline
        O-->>C: Display reply (with payment_link if prepaid committed)
    end
```

Key turn invariants:
1. **Zero-LLM Pre-Gates** fire before any vault/slot mutation: `human_takeover`, `opted_out`, `closed_abusive`, strict standalone `STOP` opt-out, hard `ESCALATED` locks, and soft wake-up exclusively for `no_reply_after_reminder`.
2. **Script / Language Detection** runs directly on the raw incoming text (`[\u0900-\u097F]` → `hi`, `[\u0B80-\u0BFF]` → `ta`) so deterministic replies always mirror the buyer's script even before Gemini executes.
3. **Zero-PII LLM Boundary**: `pii_guard.py` masks known TMS secrets (`name`, `phone`, `orig_line1`), emails, Indian mobile numbers, pincodes, and context-gated street/landmark fields before DB logging or calling Gemini, guarded by two `contains_raw_pii()` assertions.
4. **Single-Track 2-Turn Confirmation**: No TMS mutation fires until a validated draft is staged (`STAGED_*`), presented with exact details, and unambiguously confirmed by the buyer (negation-prefix modifications like `"no change my delivery location to ..."` reset the draft, while polite affirmations like `"No problem, go ahead"` still confirm).
5. **Post-LLM Safety Nets**: `state_framer.py` renders deterministic factual blocks for all hard transitions; `enforce_open_turn_no_claim` and `_PHANTOM_CONFIRM_RE` prevent false completion or phantom Yes/No prompts; `enforce_no_promise` blocks unauthorized discounts, refunds, waivers, size/colour/SKU changes, and open-box delivery promises across EN/Hinglish/HI/TA.

---

## 3. Data Model, 4-Layer Idempotency & TMS Closure Matrix

Defined in `app/db/models.py` (auto-created by `init_db()` with safe `ALTER TABLE ... ADD COLUMN agent_state` migration for existing SQLite/PostgreSQL databases):

```mermaid
erDiagram
    shipments ||--o{ conversations : "awb (FK)"
    conversations ||--o{ messages : "conversation_id (FK)"
    shipments ||--o{ tms_writes : "awb"
    shipments ||--o{ timeline_events : "awb"
    conversations ||--o{ timeline_events : "conversation_id"

    shipments {
        string awb PK
        string ndr_id
        string tms_api_key_hash
        string brand
        string reason_code
        text courier_remark
        int attempt_no
        string payment_mode
        int cod_amount
        string orig_city
        string orig_pincode
        string current_city
        string current_pincode
        string customer_masked_label
        string tms_status
        string ndr_status
        bool opted_out
        text payment_link
    }

    conversations {
        string id PK
        string awb FK
        string tms_api_key
        string language
        string status
        string outcome_action
        bool rescued
        bool human_takeover
        bool needs_human
        string escalation_reason
        json agent_state
        string pending_action
        json collected_slots_json
        json committed_actions_json
        json retry_counters_json
        json pii_vault_json
        int total_tokens_in
        int total_tokens_out
        float est_cost_inr
        datetime first_contacted_at
        datetime reminder_sent_at
        datetime voice_call_triggered_at
        datetime last_customer_msg_at
        datetime last_agent_msg_at
        datetime resolved_at
    }

    messages {
        int id PK
        string conversation_id FK
        string sender
        text masked_text
        text display_text
        string intent
        int tokens_in
        int tokens_out
        datetime created_at
    }

    tms_writes {
        string idempotency_key PK
        string awb
        string tms_api_key_hash
        string action_type
        int revision
        json payload_json
        string status
        int http_status
        json response_json
        string error_code
        int attempts
        datetime locked_until
    }

    timeline_events {
        int id PK
        string awb
        string conversation_id
        string event_type
        json detail_json
        datetime created_at
    }
```

| Table | Primary Key | Key Columns & Purpose |
|---|---|---|
| `shipments` | `awb` | PII-free TMS mirror: `ndr_id`, `tms_api_key_hash`, `brand`, canonical `reason_code`, sanitized `courier_remark`, `attempt_no`, `payment_mode`, `cod_amount`, `orig_city`/`orig_pincode`, `current_city`/`current_pincode`, `customer_masked_label`, separate `tms_status` & `ndr_status`, `opted_out`, `payment_link`, `next_attempt_json`. |
| `conversations` | `id` (UUID) | Per-chat state: `awb` (FK), `tms_api_key`, `language`, `status`, `outcome_action`, `rescued`, `human_takeover`, `needs_human`, `escalation_reason`, persisted PII-free `agent_state`, `pending_action`, `pending_payload_json`, `collected_slots_json`, `committed_actions_json`, `retry_counters_json`, local `pii_vault_json`, SLA timestamps (`first_contacted_at`, `reminder_sent_at`, `voice_call_triggered_at`, `last_customer_msg_at`, `last_agent_msg_at`, `resolved_at`), and token/INR metering (`total_tokens_in`, `total_tokens_out`, `est_cost_inr`). |
| `messages` | `id` | Dual-column transcript storing `masked_text` (LLM history/audit) and `display_text` (edge-rehydrated UI copy), `sender` (`ai`/`customer`/`ops`/`system`), `intent`, `tokens_in`, `tokens_out`. |
| `tms_writes` | `idempotency_key` | Write-ahead idempotency ledger: `awb`, `tms_api_key_hash`, `action_type`, `revision`, `payload_json`, `status` (`in_progress`/`succeeded`/`failed_4xx`), `http_status`, `response_json`, `error_code`, `attempts`, `locked_until`. |
| `timeline_events` | `id` | Append-only strictly PII-free M4 audit trail: `awb`, `conversation_id`, `event_type` (`NDR_INGESTED`, `OUTBOUND_SENT`, `PINCODE_CHECK`, `TMS_WRITE_OK`, `TMS_WRITE_4XX`, `TMS_WRITE_FAILED`, `REMINDER_SENT`, `VOICE_CALL_TRIGGERED`, `ESCALATED`, `ESCALATED_HUMAN_REQUEST`, `CUSTOMER_REENGAGED`, `OUTPUT_GUARD_BLOCKED`, `OPEN_CLAIM_GUARD_BLOCKED`, `PHANTOM_CONFIRM_GUARD_BLOCKED`, `HUMAN_TAKEOVER_ON/OFF`, `OPS_REPLY_SENT`, `MANUAL_OPS_RESOLVE`), `detail_json`. |

### 4-Layer Write-Ahead Idempotency
1. **Deterministic Business Keys**: `dlv:{tenant_hash8}:{awb}:{action}[:vN]` (advancing to `:v2` only after a `4xx` validation failure and corrected customer input).
2. **Atomic DB Claim (`claim_tms_write`)**: Uses `ON CONFLICT DO NOTHING` insert into `tms_writes` with stale-lock takeover (`.execution_options(synchronize_session=False)` + `refresh()`).
3. **Concurrent Replay & Polling**: `already_succeeded` returns cached `response_json` immediately (0 HTTP calls); `in_progress` polls DB (`0.1s` intervals up to `15s`) so concurrent duplicate requests issue strictly **1** outbound POST.
4. **Transport Retry Stability**: On `5xx`, `TimeoutException`, `NetworkError`, or `RemoteProtocolError` (lost response after server commit), `TmsClient` retries up to 6 times using the **exact same** `Idempotency-Key`.

### Verified TMS Closure Matrix
| Endpoint | Live `shipments` Mirror Update | `ndr_status` |
|---|---|---|
| `POST /v1/shipments/{awb}/reattempt` | `tms_status="REATTEMPT_SCHEDULED"`, `next_attempt_json` | **`closed`** |
| `POST /v1/shipments/{awb}/rto` | `tms_status="RTO_CONFIRMED"` | **`closed`** |
| `POST /v1/shipments/{awb}/address` | `current_city`, `current_pincode` | **`open`** (allows chaining reattempt) |
| `POST /v1/shipments/{awb}/payment-mode` | `payment_mode="PREPAID_PENDING"`, `payment_link` | **`open`** (allows chaining reattempt) |
| `POST /v1/shipments/{awb}/opt-out` | `opted_out=True` | **`open`** (deduped locally so poller never re-contacts) |

---

## 4. Resilience, Brand Policy (G2) & Multi-Model Economics

- **TMS Resiliency**: Every HTTP call (including retries and `5xx` responses) consumes a UTC-minute token from `PerKeyRateLimiter` (`27/min` vs `30/min` server limit). `429` responses register a per-key cooldown of `Retry-After + 0.5s` (capped at `65s`). `400`/`422` validation errors fail fast with zero retries and map to `TmsValidationError`.
- **LLM Failover & Cost Control (`app/agent/llm_gemini.py`)**: Primary model `gemini-3.5-flash-lite` (`₹25.50 / ₹212.50` per 1M tokens) fails over seamlessly within the same turn to `gemini-3.1-flash-lite` (`₹21.25 / ₹127.50`) and `gemini-3.5-flash` on daily-quota `429`, `404`, or exhausted transient retries (`TimeoutError`, `httpx.TransportError`, `429`/`5xx`), applying a 30-minute per-model cooldown and billing each turn at the actual serving model's rate.
- **Brand Policy Engine (`config/brands.yaml`)**: Covers all 10 pilot brands plus `DemoStrictBrand`. Deterministically enforces `allowed_actions`, `max_reattempt_days`, `allow_neighbor_delivery`, `tone` (mapped to `formal` / `warm` framing buckets), `default_language`, and `ops_contact`. Disallowed actions escalate cleanly (`status="needs_human"`, `escalation_reason="policy_disallowed_action"`, `ESCALATED` event) with zero TMS writes.
- **Human-in-the-Loop Escalation**: Hard escalations (`cross_city_blocked`, `pincode_retry_exceeded`, `date_retry_exceeded`, `policy_disallowed_action`, `tms_write_failed`, `abusive_customer`, `customer_requested_agent`) lock automated replies until Ops takes over; soft `no_reply_after_reminder` escalations wake up automatically if the buyer replies before Ops intervenes.

---

## 5. Deployment Topology & Verification Gates

- **Container (`Dockerfile`)**: Multi-stage build — Stage 1 (`node:22-slim`) runs `npm ci && npm run build` to produce `frontend/dist`; Stage 2 (`python:3.12-slim` + `uv`) installs frozen dependencies, copies `app/`, `config/`, `docs/`, `eval/`, `scripts/`, and `frontend/dist`, and starts `uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1`.
- **Database (`app/settings.py`, `app/db/session.py`)**: Production runs on **Neon Serverless PostgreSQL** (permanent free tier past Jan 31) with `pool_pre_ping=True`. `async_database_url` auto-converts `postgres://` and `postgresql://` to `postgresql+asyncpg://`, strips libpq query parameters (`sslmode`, `channel_binding`), and enables `ssl="require"` when requested. SQLite WAL (`busy_timeout=30000`, `foreign_keys=ON`) is used for local dev and tests.
- **Health & Monitoring**: `GET /health` and `HEAD /health` return HTTP `200 {"status": "ok"}` with zero TMS calls. Render Blueprint (`render.yaml`) wires `healthCheckPath: /health`, `ENABLE_EVAL_HOOKS=true`, `ENABLE_BACKGROUND_WORKERS=true`, and App Runner `TMS_BASE_URL=https://em6eedf3kv.ap-south-1.awsapprunner.com`.
- **Verification Gates**:
  - Static analysis: `uv run ruff check app tests scripts`
  - Unit & integration suite: `uv run python -m pytest -q`
  - Standalone zero-import black-box suite: `uv run python scripts/blackbox_verify.py --mode mock-tms` (14 HTTP checks vs external Mock TMS + real `uvicorn`) and `--mode live-sandbox` (real Render + App Runner TMS verification).
  - Offline G1 benchmark: `eval/run_offline_eval.py` (`eval/report_latest.json`: **297/300 = 99.00%** strict, `0` PII leaks, `0` forbidden promises, `0` duplicate writes, **`INR 0.1563` / rescued shipment**).

---

## Key Architectural Trade-Offs & v2 Roadmap

1. **Single-Worker `--workers 1` In-Process Rate Limiter & `asyncio.Lock` vs. Redis / Celery**
   - *Pilot choice:* Keeping `PerKeyRateLimiter` (`27 req/min/key`) and `_CONV_LOCKS` in-process fits the `30 req/min/key` TMS quota and keeps hosting simple with zero broker ops overhead.
   - *v2 roadmap:* Introduce Redis-backed distributed rate limiting and advisory/distributed conversation locks when scaling horizontally past 1 container or high-volume multi-tenant traffic.
2. **Context-Gated Regex PII Vault vs. Local Multilingual NER (`GLiNER2.5` / `Kavach` ONNX)**
   - *Pilot choice:* Deterministic `phonenumbers` + multilingual regex/context-gated vault stays comfortably inside Render's `512 MB` RAM limit and keeps unit cost `< ₹0.20 / rescued`, though live QA surfaced the inherent PII-vs-NLU trade-off (over-masking edge complaints vs. catching unusual street lines like `"Shanti Niketan, Koramangala"`).
   - *v2 roadmap:* Pair a quantized local ONNX NER sidecar (`GLiNER2.5` / `Kavach`) with a zero-data-retention (ZDR) LLM endpoint for higher recall on free-form Indian addresses without losing NLU signal.
3. **Hybrid AI Semantics + Deterministic Invariants (CALM Pattern) vs. Free-Form Tool Calling**
   - *Pilot choice:* Gemini proposes structured intent & slots, while Python deterministically owns every TMS write, IST/Sunday date window, cross-city metro pincode block, confirmation gate, and phrasing frame — eliminating tool-hallucination and unauthorized promise risk.
   - *v2 roadmap:* Expand the structured LLM schema with `requested_date_raw`, `request_human`, and `unsupported_request` so natural phrases (e.g., regional date formats or polite agent escalations) flow even more cleanly into deterministic handlers.
4. **Neon Serverless PostgreSQL vs. Render 30-Day Expiring Free Postgres**
   - *Pilot choice:* Production uses Neon's permanent free Serverless PostgreSQL (`pool_pre_ping=True`, libpq query-param stripping in `app/settings.py`) so persisted NDR state, `tms_writes`, and M4 audit logs survive past Render's 30-day free Postgres expiration.
5. **Dual Ingestion (Webhook + Paginated Poller) & Local `opted_out` Dedupe**
   - *Pilot choice:* Combining `POST /webhooks/tms` with the paginated `GET /v1/ndr?status=open` poller handles dropped webhooks while keeping First Contact `< 30 min`. Because live TMS probes proved `/address`, `/payment-mode`, and `/opt-out` leave `ndr_status="open"`, local AWB + `opted_out` deduplication in `shipments` prevents the poller from ever re-contacting opted-out buyers.
