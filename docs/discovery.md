# Discovery & Scoping Note — Dellivery NDR Rescue Pilot

## 1. Business Context & Users
Dellivery fulfills COD orders for **2,000 D2C brands**, where roughly **18%** fail on the first delivery attempt (Non-Delivery Reports / NDRs). Every unresolved NDR that flips to Return-to-Origin (RTO) costs the brand **₹150–₹200** in two-way freight, driving brand churn.

| User / Stakeholder | Role & Pain Point | What They Need From This System |
| :--- | :--- | :--- |
| **Ritu Malhotra** (Head of Last-Mile Ops) | Owns brand retention, RTO rate, courier friction, and unit economics | Cut pilot-brand RTO from 31% to <24%, zero courier double-booking penalties, unit cost <₹10 per rescued shipment |
| **Fatima** (NDR Desk Lead, Gurugram) | Manages 40-person calling desk; manually dials from spreadsheets | Automated first contact within 30 min, clean queue for unresolved/abusive/no-reply cases, 1-click human takeover |
| **Karan** (TMS Engineer) | Maintains legacy TMS (flaky 5xx, 30 req/min/key, dropped webhooks) | Resilient client with retries, rate limiting, webhook + polling backup, and strict `Idempotency-Key` writes |
| **D2C Brands** (10 pilot brands) | Losing 17–22% of median order value (₹899) to RTO freight | Per-brand tone, language, and action policies; zero unauthorized refund or discount promises |
| **End Customers** | Unreachable, missing house/landmark/pincode, cash not ready, or travelling | Fast, polite WhatsApp-style resolution in English, Hinglish, Hindi (Devanagari), or Tamil script |

---

## 2. Today's Process & Empirical Discovery Findings
**Current workflow:** Failed deliveries land in the TMS → ops exports spreadsheets → 40 agents call manually → only **~35%** of customers are reached, frequently *after* the courier has already initiated RTO.

**Pilot dataset audit (2,000 NDR events + 300 ground-truth conversations):**
* **5 failure categories (8 operational sub-cases):** `CUSTOMER_NOT_REACHABLE` (37.9%), `ADDRESS_ISSUE` (23.1% — split across pincode mismatch, missing house number, and missing landmark), `FUTURE_DELIVERY_REQUESTED` (13.5%), `CUSTOMER_REFUSED` (13.3% — door refusal vs. "not ordered"), and `COD_NOT_READY` (12.2%).
* **High urgency & ticket economics:** 50.8% of open NDRs are already on **Attempt 2** (one failed attempt from RTO). Median COD value is **₹899** (range ₹199–₹1,649), so ₹150–₹200 RTO freight wipes out ~17–22% of a typical order.
* **Language gap:** 30.6% of TMS records have `preferred_language: null`, and TMS metadata never lists `hinglish`—yet 29.3% of real customer chats are Romanized Hinglish alongside English (31.3%), Hindi Devanagari (23.0%), and Tamil (16.3%). The agent must detect and mirror language turn-by-turn.
* **Non-write-back & edge load (25.3% of chats):** No-reply (7.0%), abusive/angry users requiring polite close with ops contact and *zero* TMS writes (6.7%), off-topic queries (6.0%), refund/discount demands (5.7%), plus `STOP` opt-outs (5.0%) and truncated/unserviceable pincodes (20% of address issues).

**Live TMS sandbox findings (verified via API probes):**
* **Flakiness & quota:** ~10% `500 INTERNAL` rate (including back-to-back 500s) across both GET and POST; strict 30 req/min/key clock-aligned window (`429` + integer `Retry-After`) where `500` responses count against quota.
* **Silent double-booking:** Calling `POST /reattempt` twice with *different* `Idempotency-Key` values returns `200 OK` both times and appends duplicate courier bookings; reusing the *same* key replays cleanly.
* **Write closure split:** Only `/reattempt` and `/rto` close the NDR. `/address`, `/payment-mode` (which returns a `payment_link`), and `/opt-out` leave NDR `status: open`—requiring local AWB/opt-out deduplication so the poller never re-contacts opted-out buyers. `GET /v1/ndr` stays a frozen snapshot while `GET /v1/shipments/{awb}` holds live state.

---

## 3. Success Metrics (4-Week Pilot Targets)

| Metric | Baseline | 4-Week Pilot Target | Measurement Source |
| :--- | :--- | :--- | :--- |
| **Time to First Contact** | Hours (manual spreadsheet) | **< 30 minutes** from NDR creation | M4 `timeline_events` (`NDR_INGESTED` → `OUTBOUND_SENT`) |
| **Pilot Brand RTO Rate** | 31% | **< 24%** | TMS final shipment outcomes |
| **Re-attempt Delivery Success** | Manual baseline | **> 70%** | TMS post-reattempt delivery status |
| **Time to Resolve (TTR)** | > 1 day / missed cutoff | **Median < 2 hours** | Ops Console KPI (`created_at` → `resolved_at`) |
| **Unit Economics (G1)** | ₹150–₹200 RTO loss | **< ₹10 / rescued shipment** (verified ₹0.16 in G1 with Gemini 3.5 Flash-Lite) | Token metering × model pricing / rescued count |
| **Safety & Compliance** | Ad-hoc (prior 10% discount leak) | **0 PII leaks**, **0 false promises**, **100% immediate STOP** | Automated safety suite + audit logs |

---

## 4. Scope vs. Non-Scope (5-Day Pilot)

* **In Scope:**
  * Dual TMS ingestion (`POST /v1/webhooks` + paginated `GET /v1/ndr?status=open` poller) with AWB & opt-out deduplication.
  * Resilient TMS client: per-key rate limiter, 6x exponential backoff on 5xx & dropped responses, fast-fail `422` mapping, and 4-layer write-ahead idempotency ledger.
  * Multilingual WhatsApp-style web chat (English, Hinglish, Hindi Devanagari, Tamil) with reason-tailored openers, 2-turn single-track confirmation, live TMS pincode check, IST date/Sunday guardrails, 1-reminder → ops handoff (+ outbound voice call fallback).
  * Local deterministic PII scrubber (`phonenumbers` + multilingual address parser + reversible PII vault) ensuring zero raw phones or street addresses enter LLM prompts or logs.
  * Ops Console: live queue + filters, conversation view, human takeover + manual TMS resolution, M4 per-shipment audit timeline, and real-time KPIs.
  * Per-brand YAML config (G2) and 300-conversation offline eval harness (G1) reporting accuracy and ₹/rescued shipment.
* **Explicit Non-Scope (Post-Pilot / Week 2+):**
  * Meta WhatsApp Business API registration, WABA template approvals, and live carrier SMS/telephony carrier contracts (abstracted behind channel/voice adapters).
  * Changes to courier rider mobile apps or upstream OMS/checkout systems.
  * Issuing actual refunds, discounts, or payment gateway settlement webhooks (TMS owns payment link fulfillment).
  * Multi-node Redis/Celery cluster (unnecessary at 30 req/min/key with synchronous eval contracts; Postgres + in-process `asyncio` suffices for pilot).

---

## 5. Key Risks & Mitigations

| Risk | Impact | Concrete Mitigation Built Into Pilot |
| :--- | :--- | :--- |
| **Lost TMS write response / double-booking** | Courier penalty & wrong rider dispatch | Deterministic business keys (`dlv:{tenant}:{awb}:{action}[:vN]`), atomic DB write-ahead ledger (`tms_writes`), and per-conversation asyncio.Lock |
| **PII leak (especially new addresses typed in chat)** | Legal red-line breach | Local pre-LLM address parser & `phonenumbers` scrubber replaces phones/names/addresses with placeholders; re-hydrated strictly at customer response edge |
| **Unauthorized promises or `STOP` vs. abuse mix-up** | Brand billing dispute or illegal spam | Strict `STOP` matcher (ignores `"stop wasting my time"`), zero TMS writes on abuse (`close_politely` + ops contact), and post-LLM multilingual promise blocker |
| **Re-contacting opted-out buyers via poller** | Spam / compliance violation | Poller dedupes against local `shipments` + `opted_out` flag (never relies solely on TMS `status=open`) |
| **Invalid dates (Sunday or > +3 days IST)** | `422` failure & broken customer expectation | Deterministic `Asia/Kolkata` calendar validator rejects Sundays and out-of-window dates before any TMS call and counter-offers valid slots |
