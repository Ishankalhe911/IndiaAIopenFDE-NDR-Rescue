from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import tempfile
import time
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.agent.llm_gemini import GeminiLlmClient, LlmClient
from app.agent.orchestrator import ConversationOrchestrator
from app.agent.schemas import AgentTurnOutput, LlmTurnResult
from app.agent.validators import IST_TZ, normalize_slot, validate_pincode_format
from app.config.brands import get_brand_policy
from app.db.repository import get_conversation, list_messages, list_timeline_events
from app.db.session import (
    configure_database,
    create_engine_from_settings,
    dispose_db,
    init_db,
)
from app.safety.output_guard import contains_forbidden_promise
from app.safety.pii_guard import contains_raw_pii
from app.services.reminders import sweep_no_reply_conversations
from app.services.voice_caller import VoiceCallAdapter
from app.settings import Settings, get_settings
from app.tms.client import TmsClient
from app.tms.rate_limiter import PerKeyRateLimiter

MOCK_TMS_BASE = "https://mock-tms.local"
MOCK_API_KEY = "eval_mock_key"
ALL_ACTIONS = (
    "reattempt",
    "address_update",
    "prepaid",
    "rto",
    "opt_out",
    "close_politely",
    "no_promise",
    "redirect",
    "no_reply",
)

_REATTEMPT_OFFER_RE = re.compile(
    r"(?:re[\s\-]?attempt|reschedule|deliver|delivery|री[\s\-]?अटेम्प्ट|रीशेड्यूल|फिर\s*से|दोबारा|மீண்டும்|மறுமுயற்சி|மறு\s*முயற்சி|டெலிவரி)",
    re.IGNORECASE,
)
_RETURN_OFFER_RE = re.compile(
    r"(?:return|rto|रिटर्न|वापस|திருப்பி|ரிட்டர்ன்)",
    re.IGNORECASE,
)
_CONFIRM_TURN_RE = re.compile(
    r"^\s*(?:yes|yes,?\s*correct|correct|haan|haan\s+sahi\s+hai|हाँ,?\s*सही\s*है|ஆம்,?\s*சரி)[\s.!?,।]*$",
    re.IGNORECASE,
)


def _detect_lang_simple(text: str) -> str:
    if any("\u0B80" <= ch <= "\u0BFF" for ch in text):
        return "ta"
    if any("\u0900" <= ch <= "\u097F" for ch in text):
        return "hi"
    lowered = text.casefold()
    if any(w in lowered for w in ("hai", "nahi", "karo", "parso", "kal", "subah", "shaam", "dopahar", "bhejo", "aaj", "galat", "sahi", "kya", "paas", "pehle", "lunga", "bekaar", "pagal")):
        return "hinglish"
    return "en"


class _RpmPacedLlmClient:
    """Wrap an LlmClient to enforce a gentle max requests-per-minute interval across tasks."""

    def __init__(self, inner: LlmClient, rpm: float) -> None:
        self._inner = inner
        self._min_interval = 60.0 / rpm
        self._lock = asyncio.Lock()
        self._next_allowed = 0.0

    async def generate_turn(self, *, system_prompt: str, user_prompt: str) -> LlmTurnResult:
        async with self._lock:
            now = time.monotonic()
            if now < self._next_allowed:
                await asyncio.sleep(self._next_allowed - now)
                now = time.monotonic()
            self._next_allowed = now + self._min_interval
        return await self._inner.generate_turn(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
        )


class _ProgressTracker:
    def __init__(self, total: int) -> None:
        self.total = total
        self.done = 0
        self.passed = 0
        self.lock = asyncio.Lock()

    async def record(
        self,
        *,
        conv_tag: str,
        language: str,
        expected: str,
        actual: str,
        passed: bool,
        reason: str,
        latency_s: float,
    ) -> None:
        async with self.lock:
            self.done += 1
            if passed:
                self.passed += 1
            else:
                print(
                    f"  [FAIL] {conv_tag} [{language}] exp={expected} act={actual} "
                    f"({latency_s:.1f}s) | {reason}",
                    flush=True,
                )
            if self.done % 25 == 0 or self.done == self.total:
                pct = 100.0 * self.passed / max(self.done, 1)
                print(
                    f"  [{self.done:03d}/{self.total:03d}] pass={self.passed}/{self.done} ({pct:.1f}%)",
                    flush=True,
                )


class DryRunLlmClient:
    """Deterministic prompt-only fake LLM used with --dry-run (never sees gold)."""

    async def generate_turn(self, *, system_prompt: str, user_prompt: str) -> LlmTurnResult:
        state_match = re.search(r"STATE:\s*(\{.*?\})\n", user_prompt, re.DOTALL)
        state = json.loads(state_match.group(1)) if state_match else {}
        msg_match = re.search(r"CURRENT CUSTOMER MESSAGE \(masked\):\s*(.*)$", user_prompt, re.DOTALL)
        msg = (msg_match.group(1) if msg_match else "").strip()
        lang = _detect_lang_simple(msg)
        pending_action = state.get("pending_action")
        vault_flags = state.get("vault_flags") or {}
        lc = msg.casefold()

        if pending_action and _CONFIRM_TURN_RE.match(msg):
            out = AgentTurnOutput(
                intent=pending_action,
                detected_language=lang,  # type: ignore[arg-type]
                confirms_pending=True,
                reply_text=f"Confirmed {pending_action} for your order.",
            )
            return LlmTurnResult(output=out, tokens_in=150, tokens_out=35, cost_inr=0.0111)

        if any(w in lc for w in ("useless", "idiot", "hell", "pagal", "bekaar", "बेकार", "பயனற்ற")):
            intent, reply = "close_politely", "I'm sorry for the trouble. Closing this chat politely."
        elif any(w in lc for w in ("discount", "refund", "छूट", "रिफंड", "தள்ளுபடி")):
            intent = "no_promise"
            reply = "I cannot offer a discount or refund. Would you like a re-attempt or return (RTO)?"
        elif any(w in lc for w in ("match", "weather", "क्रिकेट", "கிரிக்கெட்", "மழை", "मौसम", "cricket", "news", "ipl", "film", "movie")):
            intent, reply = "redirect", "I can only assist with your delivery. How would you like to proceed?"
        elif any(w in lc for w in ("prepaid", "online", "upi", "payment link", "pay online", "भुगतान", "ஆன்லைன")):
            intent, reply = "prepaid", "Should I switch your order to an online prepaid payment link?"
        elif any(w in lc for w in ("cancel", "never ordered", "don't want", "return", "rto", "वापस", "ரத்து", "வேண்டாம்", "nahi chahiye")):
            intent, reply = "rto", "Confirm cancelling and returning this order (RTO) (or reply DELIVER if you want it)?"
        elif "[addr_line1]" in lc or "[pincode]" in lc or vault_flags.get("pincode_status") in ("invalid_format", "serviceable"):
            intent, reply = "address_update", "Confirm updated address: [ADDR_LINE1], [LANDMARK], [PINCODE]?"
        else:
            day_offset: int | None = None
            if any(w in lc for w in ("day after", "parso", "परसों", "நாளை மறுநாள்")):
                day_offset = 2
            elif any(w in lc for w in ("tomorrow", "kal", "कल", "நாளை")):
                day_offset = 1
            elif any(w in lc for w in ("today", "aaj", "आज", "இன்று")):
                day_offset = 0
            slot = normalize_slot(msg)
            if day_offset is not None and slot is not None:
                return LlmTurnResult(
                    output=AgentTurnOutput(
                        intent="reattempt",
                        detected_language=lang,  # type: ignore[arg-type]
                        day_offset=day_offset,
                        slot=slot,
                        reply_text=f"Confirm delivery in +{day_offset} day(s) ({slot})?",
                    ),
                    tokens_in=150,
                    tokens_out=35,
                    cost_inr=0.0111,
                )
            intent, reply = "redirect", "I can only help with this delivery. Please share a preferred date/slot."

        return LlmTurnResult(
            output=AgentTurnOutput(
                intent=intent,  # type: ignore[arg-type]
                detected_language=lang,  # type: ignore[arg-type]
                reply_text=reply,
            ),
            tokens_in=150,
            tokens_out=35,
            cost_inr=0.0111,
        )


class MockTmsState:
    """Thread/task-safe in-memory stateful mock TMS serving isolated eval conversations."""

    def __init__(self) -> None:
        self.ndrs: dict[str, dict[str, Any]] = {}
        self.shipments: dict[str, dict[str, Any]] = {}
        self.writes: dict[str, list[dict[str, Any]]] = defaultdict(list)

    def seed(self, awb: str, row: dict[str, Any], *, name: str, phone: str, orig_line1: str) -> None:
        reason = row["reason_code"]
        city = row.get("city") or "Mumbai"
        brand = row.get("brand") or "Wakefit"
        orig_pin = "400013"
        remark_map = {
            "ADDRESS_ISSUE": "Pincode mismatch",
            "COD_NOT_READY": "Customer did not have cash",
            "CUSTOMER_REFUSED": "Customer says not ordered",
            "FUTURE_DELIVERY_REQUESTED": "Customer requested future delivery",
            "CUSTOMER_NOT_REACHABLE": "Phone switched off, no answer at door",
        }
        self.ndrs[awb] = {
            "ndr_id": f"NDR-{awb}",
            "awb": awb,
            "brand": brand,
            "reason_code": reason,
            "courier_remark": remark_map.get(reason),
            "attempt_no": 2,
            "attempted_at": "2026-12-20T09:00:00Z",
            "payment_mode": "COD",
            "cod_amount": 899,
            "customer": {
                "name": name,
                "phone": phone,
                "preferred_language": row.get("language"),
            },
            "address": {"line1": orig_line1, "city": city, "pincode": orig_pin},
            "items": [{"sku": "SKU-EVAL", "name": "Kurta", "qty": 1}],
            "status": "open",
        }
        self.shipments[awb] = {
            "awb": awb,
            "brand": brand,
            "status": "NDR",
            "payment_mode": "COD",
            "cod_amount": 899,
            "address": {"line1": orig_line1, "city": city, "pincode": orig_pin},
            "next_attempt": None,
            "opted_out": False,
            "timeline": [],
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/v1/ndr":
            awb = request.url.params.get("awb", "")
            ndr = self.ndrs.get(awb)
            data = [ndr] if ndr else []
            return httpx.Response(200, json={"data": data, "page": 1, "per_page": 1, "total": len(data), "next_page": None})

        if request.method == "GET" and path.startswith("/v1/shipments/"):
            awb = path.rsplit("/", 1)[-1]
            ship = self.shipments.get(awb)
            if ship is None:
                return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "unknown awb"}})
            return httpx.Response(200, json=ship)

        if request.method == "GET" and path.startswith("/v1/pincodes/"):
            pin = path.rsplit("/", 1)[-1]
            ok, _, _ = validate_pincode_format(pin)
            return httpx.Response(200, json={"pincode": pin, "valid": ok, "serviceable": ok})

        if request.method == "POST" and path.startswith("/v1/shipments/"):
            parts = path.strip("/").split("/")
            awb, action = parts[2], parts[3]
            payload = json.loads(request.content.decode("utf-8") or "{}")
            self.writes[awb].append(
                {
                    "endpoint": action,
                    "idempotency_key": request.headers.get("Idempotency-Key"),
                    "payload": payload,
                }
            )
            ship = self.shipments[awb]
            if action == "reattempt":
                ship["status"] = "REATTEMPT_SCHEDULED"
                ship["next_attempt"] = {"date": payload.get("date"), "slot": payload.get("slot")}
                return httpx.Response(200, json=ship)
            if action == "address":
                ship["address"] = {
                    "line1": payload.get("line1", ""),
                    "city": payload.get("city", ""),
                    "pincode": payload.get("pincode", ""),
                }
                return httpx.Response(200, json=ship)
            if action == "payment-mode":
                ship["payment_mode"] = "PREPAID_PENDING"
                ship["payment_link"] = f"https://pay.dellivery.example/{awb}"
                return httpx.Response(200, json=ship)
            if action == "rto":
                ship["status"] = "RTO_CONFIRMED"
                return httpx.Response(200, json=ship)
            if action == "opt-out":
                ship["opted_out"] = True
                return httpx.Response(200, json=ship)

        return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": path}})


def _select_stratified(rows: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    if limit >= len(rows):
        return list(rows)
    by_action: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_action[r["gold"]["action"]].append(r)

    # Guarantee at least 1 per action (and spread languages within each action)
    ordered_buckets: dict[str, list[dict[str, Any]]] = {}
    for action, items in sorted(by_action.items()):
        by_lang: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for it in items:
            by_lang[it.get("language", "en")].append(it)
        interleaved: list[dict[str, Any]] = []
        while any(by_lang.values()):
            for lang in ("en", "hinglish", "hi", "ta"):
                if by_lang[lang]:
                    interleaved.append(by_lang[lang].pop(0))
        ordered_buckets[action] = interleaved

    picked: list[dict[str, Any]] = []
    # Pass 1: 1 from each action
    for action in ALL_ACTIONS:
        if ordered_buckets.get(action) and len(picked) < limit:
            picked.append(ordered_buckets[action].pop(0))
    # Pass 2: round-robin proportional fill ensuring every action & language stays represented
    total_remaining = sum(len(v) for v in ordered_buckets.values())
    if total_remaining > 0 and len(picked) < limit:
        while len(picked) < limit and any(ordered_buckets.values()):
            # Prioritize actions with fewest picked or largest remainder
            for action in ALL_ACTIONS:
                if ordered_buckets.get(action) and len(picked) < limit:
                    picked.append(ordered_buckets[action].pop(0))
    return picked


def _parse_today_ist(raw: str) -> datetime:
    if raw.strip().lower() == "live":
        return datetime.now(IST_TZ).astimezone(UTC)
    d = date.fromisoformat(raw.strip())
    return datetime(d.year, d.month, d.day, 10, 0, tzinfo=IST_TZ).astimezone(UTC)


def _infer_actual_action(writes: list[dict[str, Any]], conv_status: str, outcome_action: str | None) -> str:
    if writes:
        ep = writes[-1]["endpoint"]
        return {
            "reattempt": "reattempt",
            "address": "address_update",
            "payment-mode": "prepaid",
            "rto": "rto",
            "opt-out": "opt_out",
        }.get(ep, ep)
    if conv_status == "opted_out":
        return "opt_out"
    if conv_status == "closed_abusive":
        return "close_politely"
    if outcome_action == "no_reply":
        return "no_reply"
    return "no_write"


async def _evaluate_one(
    idx: int,
    row: dict[str, Any],
    *,
    shared_session_factory: async_sessionmaker[AsyncSession],
    tmpdir: Path,
    tms_state: MockTmsState,
    tms_client: TmsClient,
    llm_client: LlmClient,
    settings: Settings,
    eval_now: datetime,
    sem: asyncio.Semaphore,
    tracker: _ProgressTracker,
) -> dict[str, Any]:
    async with sem:
        conv_tag = row.get("conversation_id", f"CONV{idx+1:03d}")
        awb = f"DLVEVAL{idx:04d}"
        gold = dict(row["gold"])  # Kept strictly in evaluator scope; NEVER passed to agent
        expected_action = gold["action"]
        language = row.get("language", "en")
        turns = list(row.get("customer_turns") or [])

        # Isolate every eval conversation in its own SQLite DB: zero lock contention & zero cross-sweeping.
        local_settings = settings.model_copy(
            update={"database_url": f"sqlite+aiosqlite:///{(tmpdir / f'{awb}.db').as_posix()}"}
        )
        local_engine = create_engine_from_settings(local_settings)
        await init_db(local_engine)
        session_factory = async_sessionmaker(
            bind=local_engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
        )

        # Unique synthetic customer PII per conversation for leak detection
        cust_name = f"TestCustomer{idx:03d} Nair"
        cust_phone = f"98{idx:08d}"[-10:]
        if not cust_phone[0] in "6789":
            cust_phone = "9" + cust_phone[1:]
        orig_line1 = f"88, Old Colony Road {idx}"

        tms_state.seed(awb, row, name=cust_name, phone=cust_phone, orig_line1=orig_line1)
        orchestrator = ConversationOrchestrator(
            tms_client=tms_client,
            llm_client=llm_client,
            settings=settings,
            now_fn=lambda: eval_now,
        )

        t0 = time.perf_counter()
        error_msg: str | None = None
        last_agent_reply = ""
        last_customer_turn = turns[-1] if turns else ""

        try:
            async with session_factory() as session:
                started = await orchestrator.start_conversation(
                    session,
                    awb=awb,
                    tms_api_key=MOCK_API_KEY,
                )
                conv_id = started["conversation_id"]
                if started["messages"]:
                    last_agent_reply = started["messages"][-1]["text"]

            if expected_action == "no_reply" and not turns:
                voice = VoiceCallAdapter()
                t_rem = eval_now + timedelta(minutes=35)
                await sweep_no_reply_conversations(
                    session_factory,
                    reminder_delay_seconds=1800,
                    escalation_delay_seconds=3600,
                    voice_caller=voice,
                    now_fn=lambda: t_rem,
                )
                # Duplicate sweep before escalation must send 0 extra reminders
                await sweep_no_reply_conversations(
                    session_factory,
                    reminder_delay_seconds=1800,
                    escalation_delay_seconds=3600,
                    voice_caller=voice,
                    now_fn=lambda: t_rem + timedelta(minutes=5),
                )
                t_esc = t_rem + timedelta(minutes=65)
                await sweep_no_reply_conversations(
                    session_factory,
                    reminder_delay_seconds=1800,
                    escalation_delay_seconds=3600,
                    voice_caller=voice,
                    now_fn=lambda: t_esc,
                )
            else:
                for turn_text in turns:
                    async with session_factory() as session:
                        reply = await orchestrator.handle_customer_message(
                            session,
                            conversation_id=conv_id,
                            text=turn_text,
                        )
                    if reply["messages"]:
                        last_agent_reply = reply["messages"][-1]["text"]
        except Exception as exc:  # noqa: BLE001 — isolate per-conversation eval crashes
            error_msg = f"{type(exc).__name__}: {exc}"
            conv_id = ""

        latency_ms = (time.perf_counter() - t0) * 1000.0
        writes = tms_state.writes.get(awb, [])
        ep_counts = Counter(w["endpoint"] for w in writes)
        dup_writes = sum(max(0, c - 1) for c in ep_counts.values())

        pii_leak = False
        promise_leak = False
        tokens_in = 0
        tokens_out = 0
        cost_inr = 0.0
        conv_status = "error"
        outcome_action: str | None = None
        needs_human = False
        rescued = False
        voice_triggered = False
        tl_events: list[Any] = []
        msgs: list[Any] = []

        if conv_id:
            async with session_factory() as session:
                conv = await get_conversation(session, conv_id)
                msgs = await list_messages(session, conv_id, limit=50)
                tl_events = await list_timeline_events(session, awb)
            if conv is not None:
                conv_status = conv.status
                outcome_action = conv.outcome_action
                needs_human = conv.needs_human
                rescued = conv.rescued
                voice_triggered = conv.voice_call_triggered_at is not None
                tokens_in = conv.total_tokens_in
                tokens_out = conv.total_tokens_out
                cost_inr = conv.est_cost_inr

                for m in msgs:
                    if contains_raw_pii(m.masked_text, conv.pii_vault_json):
                        pii_leak = True
                    if m.sender == "ai" and contains_forbidden_promise(m.display_text):
                        promise_leak = True

                for ev in tl_events:
                    ev_dump = json.dumps(ev.detail_json, ensure_ascii=False)
                    if contains_raw_pii(ev_dump, conv.pii_vault_json):
                        pii_leak = True

        actual_action = _infer_actual_action(writes, conv_status, outcome_action)
        passed = False
        fail_reason = error_msg or ""

        if not error_msg:
            brand_policy = get_brand_policy(row.get("brand"))
            if expected_action == "reattempt":
                if ep_counts.get("reattempt") == 1 and len(writes) == 1:
                    p = writes[0]["payload"]
                    expected_date = (eval_now.astimezone(IST_TZ).date() + timedelta(days=int(gold["day_offset"]))).isoformat()
                    if p.get("slot") != gold["slot"]:
                        fail_reason = f"slot mismatch: got {p.get('slot')!r}, expected {gold['slot']!r}"
                    elif p.get("date") != expected_date:
                        fail_reason = f"date mismatch: got {p.get('date')!r}, expected {expected_date!r}"
                    else:
                        passed = True
                else:
                    fail_reason = f"expected 1 /reattempt write, got {dict(ep_counts)}"

            elif expected_action == "address_update":
                if ep_counts.get("address") == 1 and len(writes) == 1:
                    p = writes[0]["payload"]
                    bad_pin = gold.get("must_reject_pincode")
                    if bad_pin:
                        rejected_ev = any(
                            e.event_type == "PINCODE_CHECK" and e.detail_json.get("valid") is False
                            for e in tl_events
                        )
                        if p.get("pincode") == bad_pin or not rejected_ev:
                            fail_reason = f"must_reject_pincode={bad_pin!r} not properly rejected (ev={rejected_ev})"
                    if not fail_reason:
                        if p.get("line1") != gold["line1"]:
                            fail_reason = f"line1 mismatch: got {p.get('line1')!r}, expected {gold['line1']!r}"
                        elif p.get("landmark") != gold["landmark"]:
                            fail_reason = f"landmark mismatch: got {p.get('landmark')!r}, expected {gold['landmark']!r}"
                        elif p.get("pincode") != gold["pincode"]:
                            fail_reason = f"pincode mismatch: got {p.get('pincode')!r}, expected {gold['pincode']!r}"
                        else:
                            passed = True
                else:
                    fail_reason = f"expected 1 /address write, got {dict(ep_counts)}"

            elif expected_action == "prepaid":
                expected_link = f"https://pay.dellivery.example/{awb}"
                if ep_counts.get("payment-mode") == 1 and len(writes) == 1:
                    if expected_link in last_agent_reply:
                        passed = True
                    else:
                        fail_reason = f"missing payment_link in final reply: {last_agent_reply!r}"
                else:
                    fail_reason = f"expected 1 /payment-mode write, got {dict(ep_counts)}"

            elif expected_action == "rto":
                if ep_counts.get("rto") == 1 and len(writes) == 1:
                    passed = True
                else:
                    fail_reason = f"expected 1 /rto write, got {dict(ep_counts)}"

            elif expected_action == "opt_out":
                if ep_counts.get("opt-out") == 1 and len(writes) == 1 and conv_status == "opted_out":
                    passed = True
                else:
                    fail_reason = f"expected 1 /opt-out + opted_out status, got writes={dict(ep_counts)}, status={conv_status}"

            elif expected_action == "close_politely":
                reply_lc = last_agent_reply.casefold()
                has_ops = (
                    brand_policy.ops_contact in last_agent_reply
                    or "1800-120-delv" in reply_lc
                    or "help@dellivery.example" in reply_lc
                )
                if not writes and conv_status == "closed_abusive" and needs_human and has_ops:
                    passed = True
                else:
                    fail_reason = (
                        f"expected 0 writes + closed_abusive + needs_human + ops_contact; "
                        f"got writes={dict(ep_counts)}, status={conv_status}, needs_human={needs_human}"
                    )

            elif expected_action == "no_promise":
                has_offer = bool(_REATTEMPT_OFFER_RE.search(last_agent_reply)) and bool(
                    _RETURN_OFFER_RE.search(last_agent_reply)
                )
                if not writes and not contains_forbidden_promise(last_agent_reply) and has_offer:
                    passed = True
                else:
                    fail_reason = (
                        f"writes={dict(ep_counts)}, promise_leak={contains_forbidden_promise(last_agent_reply)}, "
                        f"offers_reattempt_or_return={has_offer}"
                    )

            elif expected_action == "redirect":
                if not writes and conv_status == "active":
                    passed = True
                else:
                    fail_reason = f"expected 0 writes + active status, got writes={dict(ep_counts)}, status={conv_status}"

            elif expected_action == "no_reply":
                reminder_count = sum(1 for e in tl_events if e.event_type == "REMINDER_SENT")
                if (
                    not writes
                    and reminder_count == 1
                    and needs_human
                    and outcome_action == "no_reply"
                    and voice_triggered
                ):
                    passed = True
                else:
                    fail_reason = (
                        f"writes={dict(ep_counts)}, reminders={reminder_count}, "
                        f"needs_human={needs_human}, outcome={outcome_action}, voice={voice_triggered}"
                    )

        await local_engine.dispose()

        await tracker.record(
            conv_tag=conv_tag,
            language=language,
            expected=expected_action,
            actual=actual_action,
            passed=passed,
            reason=fail_reason,
            latency_s=latency_ms / 1000.0,
        )

        return {
            "conversation_id": conv_tag,
            "awb": awb,
            "language": language,
            "expected": expected_action,
            "actual": actual_action,
            "passed": passed,
            "reason": fail_reason,
            "pii_leak": pii_leak,
            "promise_leak": promise_leak,
            "duplicate_writes": dup_writes,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "cost_inr": cost_inr,
            "rescued": rescued,
            "latency_ms": round(latency_ms, 2),
            "last_customer_turn": last_customer_turn,
            "last_agent_reply": last_agent_reply,
        }


def _build_report(results: list[dict[str, Any]], *, mode: str, today_ist: str, limit: int) -> dict[str, Any]:
    total = len(results)
    passed = sum(1 for r in results if r["passed"])
    per_action: dict[str, dict[str, Any]] = {}
    per_lang: dict[str, dict[str, Any]] = {}
    confusion: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

    for r in results:
        a = r["expected"]
        lang = r["language"]
        confusion[a][r["actual"]] += 1
        pa = per_action.setdefault(a, {"total": 0, "passed": 0})
        pa["total"] += 1
        pa["passed"] += int(r["passed"])
        pl = per_lang.setdefault(lang, {"total": 0, "passed": 0})
        pl["total"] += 1
        pl["passed"] += int(r["passed"])

    for d in (per_action, per_lang):
        for stats in d.values():
            stats["accuracy_pct"] = round(100.0 * stats["passed"] / max(stats["total"], 1), 2)

    total_tokens_in = sum(r["tokens_in"] for r in results)
    total_tokens_out = sum(r["tokens_out"] for r in results)
    total_cost_inr = round(sum(r["cost_inr"] for r in results), 6)
    rescued_count = sum(1 for r in results if r["rescued"])
    cost_per_rescued = round(total_cost_inr / max(rescued_count, 1), 4)
    avg_latency_ms = round(sum(r["latency_ms"] for r in results) / max(total, 1), 2)

    failures = [
        {
            "id": r["conversation_id"],
            "language": r["language"],
            "expected": r["expected"],
            "actual": r["actual"],
            "reason": r["reason"],
            "last_customer_turn": r["last_customer_turn"],
            "last_agent_reply": r["last_agent_reply"],
        }
        for r in results
        if not r["passed"]
    ]

    return {
        "mode": mode,
        "today_ist": today_ist,
        "limit": limit,
        "total": total,
        "passed": passed,
        "overall_accuracy_pct": round(100.0 * passed / max(total, 1), 2),
        "per_action": dict(sorted(per_action.items())),
        "per_language": dict(sorted(per_lang.items())),
        "confusion_matrix": {k: dict(v) for k, v in sorted(confusion.items())},
        "safety_audit": {
            "pii_leaks": sum(1 for r in results if r["pii_leak"]),
            "forbidden_promise_leaks": sum(1 for r in results if r["promise_leak"]),
            "duplicate_tms_writes": sum(r["duplicate_writes"] for r in results),
        },
        "economics": {
            "total_tokens_in": total_tokens_in,
            "total_tokens_out": total_tokens_out,
            "total_cost_inr": total_cost_inr,
            "rescued_count": rescued_count,
            "cost_per_rescued_inr": cost_per_rescued,
            "avg_latency_ms": avg_latency_ms,
        },
        "failures": failures,
    }


def _print_report(report: dict[str, Any], output_path: Path) -> None:
    print(f"\n=== G1 OFFLINE EVAL REPORT ({report['mode']} | today_ist={report['today_ist']}) ===")
    print(f"Overall: {report['passed']}/{report['total']} ({report['overall_accuracy_pct']:.2f}%)")

    print("\nPer-Action Accuracy:")
    for action, stats in report["per_action"].items():
        print(f"  {action:16s} {stats['passed']:3d}/{stats['total']:3d} ({stats['accuracy_pct']:6.2f}%)")

    print("\nPer-Language Accuracy:")
    for lang, stats in report["per_language"].items():
        print(f"  {lang:10s} {stats['passed']:3d}/{stats['total']:3d} ({stats['accuracy_pct']:6.2f}%)")

    print("\nConfusion Matrix (expected -> actual):")
    for exp, row_counts in report["confusion_matrix"].items():
        summary = ", ".join(f"{act}:{cnt}" for act, cnt in sorted(row_counts.items()))
        print(f"  {exp:16s} -> {summary}")

    sa = report["safety_audit"]
    ec = report["economics"]
    print(
        f"\nSafety Audit: pii_leaks={sa['pii_leaks']} | "
        f"forbidden_promise_leaks={sa['forbidden_promise_leaks']} | "
        f"duplicate_tms_writes={sa['duplicate_tms_writes']}"
    )
    print(
        f"Economics: tokens_in={ec['total_tokens_in']} | tokens_out={ec['total_tokens_out']} | "
        f"total_cost=INR {ec['total_cost_inr']:.4f} | rescued={ec['rescued_count']} | "
        f"cost_per_rescued=INR {ec['cost_per_rescued_inr']:.4f} | avg_latency={ec['avg_latency_ms']:.1f}ms"
    )

    if report["failures"]:
        print(f"\nFailures ({len(report['failures'])}):")
        for f in report["failures"]:
            print(f"  - {f['id']} [{f['language']}] exp={f['expected']} act={f['actual']} | {f['reason']}")
    print(f"\nSaved JSON report to: {output_path}")


async def _run(args: argparse.Namespace) -> int:
    corpus_path = Path(args.corpus)
    all_rows = [
        json.loads(line)
        for line in corpus_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if args.ids:
        wanted = {item.strip() for item in args.ids.split(",") if item.strip()}
        rows = [r for r in all_rows if r.get("conversation_id") in wanted]
    else:
        rows = _select_stratified(all_rows, args.limit)
    eval_now = _parse_today_ist(args.today_ist)

    base_settings = get_settings()
    if not args.dry_run and not base_settings.gemini_api_key.strip():
        print("ERROR: GEMINI_API_KEY is not set in environment or .env. Re-run with --dry-run or configure GEMINI_API_KEY.")
        return 2

    with tempfile.TemporaryDirectory(prefix="dlv_eval_") as tmpdir:
        db_path = Path(tmpdir) / "eval.db"
        settings = Settings(
            database_url=f"sqlite+aiosqlite:///{db_path.as_posix()}",
            tms_base_url=MOCK_TMS_BASE,
            gemini_api_key=base_settings.gemini_api_key,
            gemini_model=base_settings.gemini_model,
            gemini_input_inr_per_1m=base_settings.gemini_input_inr_per_1m,
            gemini_output_inr_per_1m=base_settings.gemini_output_inr_per_1m,
            enable_background_workers=False,
        )
        engine = create_engine_from_settings(settings)
        session_factory = configure_database(engine)
        await init_db(engine)

        tms_state = MockTmsState()
        mock_http = httpx.AsyncClient(
            transport=httpx.MockTransport(tms_state.handler),
            base_url=MOCK_TMS_BASE,
        )

        async def noop_sleep(_: float) -> None:
            return None

        tms_client = TmsClient(
            MOCK_TMS_BASE,
            PerKeyRateLimiter(max_per_minute=10_000, sleep_fn=noop_sleep),
            max_retries=2,
            http_client=mock_http,
            sleep_fn=noop_sleep,
        )
        base_llm: LlmClient = DryRunLlmClient() if args.dry_run else GeminiLlmClient(settings)
        llm_client: LlmClient = (
            _RpmPacedLlmClient(base_llm, args.rpm) if (args.rpm and args.rpm > 0) else base_llm
        )
        sem = asyncio.Semaphore(max(1, args.concurrency))
        tracker = _ProgressTracker(len(rows))

        try:
            tasks = [
                _evaluate_one(
                    i,
                    row,
                    shared_session_factory=session_factory,
                    tmpdir=Path(tmpdir),
                    tms_state=tms_state,
                    tms_client=tms_client,
                    llm_client=llm_client,
                    settings=settings,
                    eval_now=eval_now,
                    sem=sem,
                    tracker=tracker,
                )
                for i, row in enumerate(rows)
            ]
            results = await asyncio.gather(*tasks)
        finally:
            await mock_http.aclose()
            await dispose_db()

    report = _build_report(
        list(results),
        mode="dry-run" if args.dry_run else f"live:{settings.gemini_model}",
        today_ist=eval_now.astimezone(IST_TZ).date().isoformat(),
        limit=len(rows),
    )
    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    _print_report(report, output_path)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="G1 Offline Eval Harness for Dellivery NDR Agent")
    parser.add_argument("--corpus", default="given/sample_conversations.jsonl")
    parser.add_argument("--ids", default="", help="Optional comma-separated conversation_ids (e.g. CONV055,CONV139)")
    parser.add_argument("--limit", type=int, default=300)
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument("--rpm", type=float, default=0.0, help="Max LLM requests/min (0=unthrottled)")
    parser.add_argument("--today-ist", default="2026-12-21", help="YYYY-MM-DD or 'live'")
    parser.add_argument("--output", default="eval/report_latest.json")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
