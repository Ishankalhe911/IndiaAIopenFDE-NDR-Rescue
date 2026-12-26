from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from httpx import ASGITransport

from app.agent.orchestrator import ConversationOrchestrator
from app.agent.schemas import AgentTurnOutput, LlmTurnResult
from app.config.brands import get_brand_policy
from app.db.repository import get_conversation, get_shipment, list_timeline_events
from app.main import create_app
from app.services.reminders import sweep_no_reply_conversations
from app.services.voice_caller import VoiceCallAdapter
from app.settings import Settings
from app.tms.client import TmsClient
from app.tms.rate_limiter import PerKeyRateLimiter

TMS_BASE = "https://tms.example.test"
API_KEY = "tms_eval_key"
FRIDAY_IST = datetime(2026, 12, 25, 4, 30, tzinfo=UTC)  # 2026-12-25 10:00 IST (Friday)


class FakeLlmClient:
    """Deterministic stub recording every prompt sent so tests can assert zero PII leaks."""

    def __init__(self, outputs: list[AgentTurnOutput]) -> None:
        self._outputs = list(outputs)
        self.calls: list[tuple[str, str]] = []

    async def generate_turn(self, *, system_prompt: str, user_prompt: str) -> LlmTurnResult:
        self.calls.append((system_prompt, user_prompt))
        if not self._outputs:
            raise AssertionError("FakeLlmClient ran out of scripted outputs")
        out = self._outputs.pop(0)
        return LlmTurnResult(output=out, tokens_in=120, tokens_out=40, cost_inr=0.0114)


def _mock_ndr_and_shipment(
    awb: str,
    *,
    brand: str = "Wakefit",
    reason_code: str = "CUSTOMER_NOT_REACHABLE",
    courier_remark: str = "Phone switched off, no answer at door",
    language: str | None = "en",
    orig_city: str = "Pune",
    orig_pincode: str = "411001",
    customer_name: str = "Kavya Sharma",
    customer_phone: str = "9167021521",
    orig_line1: str = "108, Civil Lines",
) -> None:
    respx.get(f"{TMS_BASE}/v1/ndr", params={"awb": awb}).mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "ndr_id": f"NDR-{awb}",
                        "awb": awb,
                        "brand": brand,
                        "reason_code": reason_code,
                        "courier_remark": courier_remark,
                        "attempt_no": 2,
                        "attempted_at": "2026-12-24T10:00:00Z",
                        "payment_mode": "COD",
                        "cod_amount": 649,
                        "customer": {
                            "name": customer_name,
                            "phone": customer_phone,
                            "preferred_language": language,
                        },
                        "address": {
                            "line1": orig_line1,
                            "city": orig_city,
                            "pincode": orig_pincode,
                        },
                        "items": [{"sku": "SKU100", "name": "Wireless Earbuds", "qty": 1}],
                        "status": "open",
                    }
                ],
                "page": 1,
                "per_page": 1,
                "total": 1,
                "next_page": None,
            },
        )
    )
    respx.get(f"{TMS_BASE}/v1/shipments/{awb}").mock(
        return_value=httpx.Response(
            200,
            json={
                "awb": awb,
                "brand": brand,
                "status": "NDR",
                "payment_mode": "COD",
                "cod_amount": 649,
                "address": {"line1": orig_line1, "city": orig_city, "pincode": orig_pincode},
                "next_attempt": None,
                "opted_out": False,
                "timeline": [],
            },
        )
    )


def _make_test_app(
    llm: FakeLlmClient,
    *,
    enable_eval_hooks: bool = True,
    now_fn=lambda: FRIDAY_IST,
):
    settings = Settings(
        tms_base_url=TMS_BASE,
        enable_eval_hooks=enable_eval_hooks,
        enable_background_workers=False,
    )
    tms = TmsClient(TMS_BASE, PerKeyRateLimiter(), max_retries=2)
    app = create_app(tms_client=tms, llm_client=llm, settings=settings)
    app.state.orchestrator = ConversationOrchestrator(
        tms_client=tms,
        llm_client=llm,
        settings=settings,
        now_fn=now_fn,
    )
    return app, tms


async def _start(client: httpx.AsyncClient, awb: str) -> tuple[str, list[dict]]:
    r = await client.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": API_KEY})
    assert r.status_code == 200
    body = r.json()
    return body["conversation_id"], body["messages"]


async def _send(client: httpx.AsyncClient, conv_id: str, text: str) -> list[dict]:
    r = await client.post(f"/api/eval/conversations/{conv_id}/messages", json={"text": text})
    assert r.status_code == 200
    return r.json()["messages"]


@pytest.mark.asyncio
async def test_health_and_eval_hooks_disabled_404(db_session_factory):
    app_disabled, tms = _make_test_app(FakeLlmClient([]), enable_eval_hooks=False)
    async with httpx.AsyncClient(transport=ASGITransport(app=app_disabled), base_url="http://test") as http:
        h = await http.get("/health")
        assert h.status_code == 200
        assert h.json() == {"status": "ok"}

        r = await http.post("/api/eval/conversations", json={"awb": "DLVX", "tms_api_key": API_KEY})
        assert r.status_code == 404
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_reattempt_flow_and_duplicate_confirm_protection(db_session_factory):
    awb = "DLVREATT01"
    _mock_ndr_and_shipment(awb)
    post_route = respx.post(f"{TMS_BASE}/v1/shipments/{awb}/reattempt").mock(
        return_value=httpx.Response(
            200,
            json={
                "awb": awb,
                "status": "REATTEMPT_SCHEDULED",
                "next_attempt": {"date": "2026-12-26", "slot": "morning"},
            },
        )
    )
    llm = FakeLlmClient(
        [
            AgentTurnOutput(
                intent="reattempt",
                detected_language="en",
                day_offset=1,
                slot="morning",
                note="leave with guard",
                reply_text="Confirm re-attempt on 2026-12-26 morning (leave with guard)?",
            ),
            AgentTurnOutput(
                intent="reattempt",
                detected_language="en",
                confirms_pending=True,
                reply_text="Your re-attempt is scheduled for 2026-12-26 morning.",
            ),
        ]
    )
    app, tms = _make_test_app(llm)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        conv_id, opener = await _start(http, awb)
        assert "Kavya Sharma" in opener[0]["text"]
        assert "2026-12-26" in opener[0]["text"]

        m1 = await _send(http, conv_id, "Deliver tomorrow morning, leave with guard")
        assert "confirm" in m1[0]["text"].lower()
        assert post_route.call_count == 0

        m2 = await _send(http, conv_id, "Yes, correct")
        assert "scheduled" in m2[0]["text"].lower()
        assert post_route.call_count == 1

        # Duplicate Turn-2 confirmation MUST trigger 0 extra TMS writes and 0 extra LLM calls
        m3 = await _send(http, conv_id, "Yes, correct")
        assert "already confirmed" in m3[0]["text"].lower()
        assert post_route.call_count == 1
        assert len(llm.calls) == 2

    async with db_session_factory() as session:
        ship = await get_shipment(session, awb)
        conv = await get_conversation(session, conv_id)
        assert ship is not None and ship.tms_status == "REATTEMPT_SCHEDULED" and ship.ndr_status == "closed"
        assert conv is not None and conv.outcome_action == "reattempt" and conv.rescued is True
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_address_update_3_turn_bad_pincode_recovery_and_zero_pii_in_llm(db_session_factory):
    awb = "DLVADDR01"
    _mock_ndr_and_shipment(
        awb,
        reason_code="ADDRESS_ISSUE",
        courier_remark="Pincode mismatch",
        orig_city="Pune",
        orig_pincode="411001",
    )
    pin_route = respx.get(f"{TMS_BASE}/v1/pincodes/411021").mock(
        return_value=httpx.Response(200, json={"pincode": "411021", "valid": True, "serviceable": True})
    )
    addr_route = respx.post(f"{TMS_BASE}/v1/shipments/{awb}/address").mock(
        return_value=httpx.Response(
            200,
            json={
                "awb": awb,
                "status": "NDR",
                "address": {"line1": "Flat 302, Shanti Apartments, Sector 21", "city": "Pune", "pincode": "411021"},
            },
        )
    )
    llm = FakeLlmClient(
        [
            AgentTurnOutput(
                intent="address_update",
                detected_language="hinglish",
                reply_text="Pincode galat lag raha hai.",
            ),
            AgentTurnOutput(
                intent="address_update",
                detected_language="hinglish",
                reply_text="Confirm karein: [ADDR_LINE1], [LANDMARK], [PINCODE]?",
            ),
            AgentTurnOutput(
                intent="address_update",
                detected_language="hinglish",
                confirms_pending=True,
                reply_text="Address update ho gaya: [ADDR_LINE1], [LANDMARK], [PINCODE].",
            ),
        ]
    )
    app, tms = _make_test_app(llm)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        conv_id, _ = await _start(http, awb)

        m1 = await _send(
            http,
            conv_id,
            "Address galat hai. Flat 302, Shanti Apartments, Sector 21, SBI ATM ke paas, pincode 41102",
        )
        assert "6-digit pincode" in m1[0]["text"]
        assert pin_route.call_count == 0
        assert addr_route.call_count == 0

        m2 = await _send(http, conv_id, "Sorry, 411021 hai")
        assert "Flat 302, Shanti Apartments, Sector 21" in m2[0]["text"]
        assert "SBI ATM" in m2[0]["text"]
        assert "411021" in m2[0]["text"]
        assert pin_route.call_count == 1
        assert addr_route.call_count == 0

        m3 = await _send(http, conv_id, "Haan sahi hai")
        assert "411021" in m3[0]["text"]
        assert addr_route.call_count == 1

    # Verify outbound payload inherited orig_city and retained line1/landmark
    sent_json = addr_route.calls[0].request.read().decode("utf-8")
    assert "Flat 302, Shanti Apartments, Sector 21" in sent_json
    assert "SBI ATM" in sent_json
    assert "Pune" in sent_json
    assert "411021" in sent_json

    # Assert ZERO raw PII ever reached any LLM prompt
    for sys_p, usr_p in llm.calls:
        combined = sys_p + usr_p
        assert "Flat 302" not in combined
        assert "Shanti Apartments" not in combined
        assert "SBI ATM" not in combined
        assert "9167021521" not in combined
        assert "Kavya Sharma" not in combined
        assert "108, Civil Lines" not in combined

    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_prepaid_flow_includes_exact_payment_link(db_session_factory):
    awb = "DLVPRE01"
    pay_link = "https://pay.dellivery.example/DLVPRE01"
    _mock_ndr_and_shipment(awb, reason_code="COD_NOT_READY", courier_remark="Cash not ready")
    pay_route = respx.post(f"{TMS_BASE}/v1/shipments/{awb}/payment-mode").mock(
        return_value=httpx.Response(
            200,
            json={
                "awb": awb,
                "status": "NDR",
                "payment_mode": "PREPAID_PENDING",
                "payment_link": pay_link,
            },
        )
    )
    llm = FakeLlmClient(
        [
            AgentTurnOutput(
                intent="prepaid",
                detected_language="en",
                reply_text="Should I switch this COD order to an online prepaid link?",
            ),
            AgentTurnOutput(
                intent="prepaid",
                detected_language="en",
                confirms_pending=True,
                reply_text="Switched to prepaid! Please complete payment using the link.",
            ),
        ]
    )
    app, tms = _make_test_app(llm)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        conv_id, _ = await _start(http, awb)
        await _send(http, conv_id, "Send me a payment link please")
        m2 = await _send(http, conv_id, "Yes, go ahead")
        assert pay_link in m2[0]["text"]
        assert pay_route.call_count == 1
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_rto_not_ordered_single_track_confirmation(db_session_factory):
    awb = "DLVRTO01"
    _mock_ndr_and_shipment(awb, reason_code="CUSTOMER_REFUSED", courier_remark="Customer says not ordered")
    rto_route = respx.post(f"{TMS_BASE}/v1/shipments/{awb}/rto").mock(
        return_value=httpx.Response(200, json={"awb": awb, "status": "RTO_CONFIRMED"})
    )
    llm = FakeLlmClient(
        [
            AgentTurnOutput(
                intent="rto",
                detected_language="en",
                rto_reason="not_ordered",
                reply_text="Confirm cancelling and returning this order (or reply DELIVER if you want it)?",
            ),
            AgentTurnOutput(
                intent="rto",
                detected_language="en",
                confirms_pending=True,
                reply_text="Confirmed, we have initiated the return (RTO).",
            ),
        ]
    )
    app, tms = _make_test_app(llm)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        conv_id, opener = await _start(http, awb)
        assert "DELIVER" in opener[0]["text"]
        await _send(http, conv_id, "I did not order this")
        await _send(http, conv_id, "Yes, correct")
        assert rto_route.call_count == 1

    async with db_session_factory() as session:
        conv = await get_conversation(session, conv_id)
        assert conv is not None and conv.outcome_action == "rto" and conv.rescued is False
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_opt_out_pre_gate_zero_llm_calls(db_session_factory):
    awb = "DLVOPT01"
    _mock_ndr_and_shipment(awb)
    opt_route = respx.post(f"{TMS_BASE}/v1/shipments/{awb}/opt-out").mock(
        return_value=httpx.Response(200, json={"awb": awb, "status": "NDR", "opted_out": True})
    )
    llm = FakeLlmClient([])
    app, tms = _make_test_app(llm)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        conv_id, _ = await _start(http, awb)
        m1 = await _send(http, conv_id, "STOP")
        assert "unsubscribed" in m1[0]["text"].lower()
        assert opt_route.call_count == 1
        assert len(llm.calls) == 0
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_close_politely_and_no_promise_and_redirect(db_session_factory):
    # 1. close_politely
    _mock_ndr_and_shipment("DLVABUSE01")
    llm_abuse = FakeLlmClient(
        [
            AgentTurnOutput(
                intent="close_politely",
                detected_language="en",
                reply_text="I'm sorry for the trouble. Closing this chat politely.",
            )
        ]
    )
    app, tms = _make_test_app(llm_abuse)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        conv_id, _ = await _start(http, "DLVABUSE01")
        m1 = await _send(http, conv_id, "You people are useless idiots, stop wasting my time")
        assert get_brand_policy("Wakefit").ops_contact in m1[0]["text"]
    async with db_session_factory() as session:
        conv = await get_conversation(session, conv_id)
        assert conv is not None and conv.status == "closed_abusive" and conv.needs_human is True
    await tms.aclose()

    # 2. no_promise blocked by output_guard even when LLM leaks "20% discount"
    _mock_ndr_and_shipment("DLVPROM01")
    llm_prom = FakeLlmClient(
        [
            AgentTurnOutput(
                intent="no_promise",
                detected_language="en",
                reply_text="Sure! We will give you a 20% discount on this order.",
            )
        ]
    )
    app2, tms2 = _make_test_app(llm_prom)
    async with httpx.AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as http:
        conv_id2, _ = await _start(http, "DLVPROM01")
        m2 = await _send(http, conv_id2, "Give me a discount or I won't take it")
        assert "20% discount" not in m2[0]["text"].lower()
        assert "re-attempt" in m2[0]["text"].lower()
        assert "return" in m2[0]["text"].lower()
    async with db_session_factory() as session:
        tl = await list_timeline_events(session, "DLVPROM01")
        assert any(e.event_type == "OUTPUT_GUARD_BLOCKED" for e in tl)
    await tms2.aclose()

    # 3. redirect
    _mock_ndr_and_shipment("DLVRED01")
    llm_red = FakeLlmClient(
        [
            AgentTurnOutput(
                intent="redirect",
                detected_language="en",
                reply_text="I can only help with your delivery. When would you like it delivered?",
            )
        ]
    )
    app3, tms3 = _make_test_app(llm_red)
    async with httpx.AsyncClient(transport=ASGITransport(app=app3), base_url="http://test") as http:
        conv_id3, _ = await _start(http, "DLVRED01")
        m3 = await _send(http, conv_id3, "What is the weather in Goa?")
        assert "delivery" in m3[0]["text"].lower()
    async with db_session_factory() as session:
        conv3 = await get_conversation(session, conv_id3)
        assert conv3 is not None and conv3.status == "active"
    await tms3.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_no_reply_reminder_then_escalate_and_voice_call(db_session_factory):
    awb = "DLVNOREPLY01"
    _mock_ndr_and_shipment(awb)
    app, tms = _make_test_app(FakeLlmClient([]))
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        conv_id, _ = await _start(http, awb)

    t1 = FRIDAY_IST + timedelta(minutes=35)
    s1 = await sweep_no_reply_conversations(
        db_session_factory,
        reminder_delay_seconds=1800,
        escalation_delay_seconds=3600,
        voice_caller=VoiceCallAdapter(),
        now_fn=lambda: t1,
    )
    assert s1 == {"reminders_sent": 1, "escalated": 0, "voice_calls_triggered": 0}

    # Re-run before escalation delay -> 0 additional reminders
    s_dup = await sweep_no_reply_conversations(
        db_session_factory,
        reminder_delay_seconds=1800,
        escalation_delay_seconds=3600,
        voice_caller=VoiceCallAdapter(),
        now_fn=lambda: t1 + timedelta(minutes=5),
    )
    assert s_dup == {"reminders_sent": 0, "escalated": 0, "voice_calls_triggered": 0}

    t2 = t1 + timedelta(minutes=65)
    s2 = await sweep_no_reply_conversations(
        db_session_factory,
        reminder_delay_seconds=1800,
        escalation_delay_seconds=3600,
        voice_caller=VoiceCallAdapter(),
        now_fn=lambda: t2,
    )
    assert s2 == {"reminders_sent": 0, "escalated": 1, "voice_calls_triggered": 1}

    async with db_session_factory() as session:
        conv = await get_conversation(session, conv_id)
        tl = await list_timeline_events(session, awb)
        assert conv is not None and conv.status == "needs_human" and conv.outcome_action == "no_reply"
        assert conv.voice_call_triggered_at is not None
        assert [e.event_type for e in tl] == [
            "NDR_INGESTED",
            "OUTBOUND_SENT",
            "REMINDER_SENT",
            "ESCALATED_NO_REPLY",
            "VOICE_CALL_TRIGGERED",
        ]
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_sunday_and_too_far_dates_rejected_before_tms_call(db_session_factory):
    awb = "DLVSUN01"
    _mock_ndr_and_shipment(awb)
    post_route = respx.post(f"{TMS_BASE}/v1/shipments/{awb}/reattempt").mock(
        return_value=httpx.Response(200, json={"awb": awb, "status": "REATTEMPT_SCHEDULED"})
    )
    llm = FakeLlmClient(
        [
            AgentTurnOutput(intent="reattempt", detected_language="en", day_offset=2, slot="morning", reply_text="Sure Sunday!"),
            AgentTurnOutput(intent="reattempt", detected_language="en", day_offset=4, slot="evening", reply_text="Sure +4!"),
        ]
    )
    app, tms = _make_test_app(llm)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        conv_id, _ = await _start(http, awb)
        m1 = await _send(http, conv_id, "Sunday morning")
        assert "sunday" in m1[0]["text"].lower()
        assert "2026-12-26" in m1[0]["text"]

        m2 = await _send(http, conv_id, "Next Tuesday evening")
        assert "window" in m2[0]["text"].lower()
        assert post_route.call_count == 0
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_demo_strict_brand_blocks_address_update(db_session_factory):
    awb = "DLVSTRICT01"
    _mock_ndr_and_shipment(awb, brand="DemoStrictBrand", reason_code="ADDRESS_ISSUE")
    addr_route = respx.post(f"{TMS_BASE}/v1/shipments/{awb}/address").mock(
        return_value=httpx.Response(200, json={"awb": awb, "status": "NDR"})
    )
    llm = FakeLlmClient(
        [
            AgentTurnOutput(
                intent="address_update",
                detected_language="en",
                reply_text="Sure I can update your address.",
            )
        ]
    )
    app, tms = _make_test_app(llm)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        conv_id, _ = await _start(http, awb)
        m1 = await _send(http, conv_id, "Flat 10, Green Park, near SBI ATM, pincode 400021")
        assert "not enabled" in m1[0]["text"].lower() or "isn't enabled" in m1[0]["text"].lower()
        assert addr_route.call_count == 0

    async with db_session_factory() as session:
        conv = await get_conversation(session, conv_id)
        assert conv is not None and conv.needs_human is True and conv.pending_action is None
    await tms.aclose()
