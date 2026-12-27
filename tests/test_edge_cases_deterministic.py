from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import httpx
import pytest
import respx
from httpx import ASGITransport

from app.agent.orchestrator import ConversationOrchestrator
from app.agent.schemas import AgentTurnOutput, LlmTurnResult
from app.agent.validators import normalize_slot
from app.db.repository import get_conversation, get_shipment, list_timeline_events
from app.main import create_app
from app.safety.opt_out import is_opt_out_message
from app.safety.output_guard import contains_forbidden_promise
from app.safety.pii_guard import (
    contains_raw_pii,
    init_pii_vault,
    mask_known_pii,
    parse_and_mask_turn,
)
from app.settings import Settings
from app.tms.client import TmsClient
from app.tms.rate_limiter import PerKeyRateLimiter

TMS_BASE = "https://tms.example.test"
API_KEY = "tms_edge_key"
MONDAY_IST = datetime(2026, 12, 21, 4, 30, tzinfo=UTC)  # 2026-12-21 10:00 IST (Monday)


class FakeLlmClient:
    def __init__(self, outputs: list[AgentTurnOutput]) -> None:
        self._outputs = list(outputs)
        self.calls: list[tuple[str, str]] = []

    async def generate_turn(self, *, system_prompt: str, user_prompt: str) -> LlmTurnResult:
        self.calls.append((system_prompt, user_prompt))
        if not self._outputs:
            raise AssertionError("FakeLlmClient ran out of scripted outputs")
        return LlmTurnResult(output=self._outputs.pop(0), tokens_in=100, tokens_out=30, cost_inr=0.009)


def _mock_ndr_and_shipment(
    awb: str,
    *,
    brand: str = "Wakefit",
    reason_code: str = "CUSTOMER_NOT_REACHABLE",
    courier_remark: str = "Phone switched off, no answer at door",
    language: str | None = "en",
    orig_city: str = "Pune",
    orig_pincode: str = "411001",
    opted_out: bool = False,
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
                        "attempted_at": "2026-12-20T10:00:00Z",
                        "payment_mode": "COD",
                        "cod_amount": 899,
                        "customer": {
                            "name": "Kavya Sharma",
                            "phone": "9167021521",
                            "preferred_language": language,
                        },
                        "address": {
                            "line1": "108, Civil Lines",
                            "city": orig_city,
                            "pincode": orig_pincode,
                        },
                        "items": [{"sku": "SKU100", "name": "Pillow", "qty": 1}],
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
                "cod_amount": 899,
                "address": {"line1": "108, Civil Lines", "city": orig_city, "pincode": orig_pincode},
                "next_attempt": None,
                "opted_out": opted_out,
                "timeline": [],
            },
        )
    )


def _make_app(llm: FakeLlmClient, *, max_retries: int = 2):
    settings = Settings(
        tms_base_url=TMS_BASE,
        enable_eval_hooks=True,
        enable_background_workers=False,
    )

    async def noop_sleep(_: float) -> None:
        return None

    tms = TmsClient(
        TMS_BASE,
        PerKeyRateLimiter(sleep_fn=noop_sleep),
        max_retries=max_retries,
        sleep_fn=noop_sleep,
    )
    app = create_app(tms_client=tms, llm_client=llm, settings=settings)
    app.state.orchestrator = ConversationOrchestrator(
        tms_client=tms,
        llm_client=llm,
        settings=settings,
        now_fn=lambda: MONDAY_IST,
    )
    return app, tms


# ===========================================================================
# 1. Regex & Multilingual Safety Edge Cases
# ===========================================================================


@pytest.mark.parametrize("pin", ["560038", "411021", "41102"])
def test_standalone_pincode_and_5_digit_typo(pin: str):
    vault = init_pii_vault("Kavya Sharma", "9167021521", "108, Civil Lines")
    res = parse_and_mask_turn(pin, vault, awaiting_address=True)
    assert res.pincode == pin
    assert vault["new_pincode"] == pin
    assert "[PINCODE]" in res.masked_text


@pytest.mark.parametrize(
    "msg",
    [
        "My COD amount is Rs 1200",
        "₹12500 cash ready nahi hai",
        "Order #452312 cancel karo",
    ],
)
def test_currency_and_order_numbers_not_extracted_as_pincode(msg: str):
    vault = init_pii_vault("Kavya Sharma", "9167021521", "108, Civil Lines")
    res = parse_and_mask_turn(msg, vault, awaiting_address=False)
    assert res.pincode is None, f"False pincode {res.pincode!r} extracted from {msg!r}"
    assert vault["new_pincode"] is None


@pytest.mark.parametrize(
    "msg",
    [
        "Call me on +91 98765 43210",
        "Call me on 098765-43210",
        "Call me on 91-9876543210",
    ],
)
def test_phone_variants_masked_and_never_parsed_as_pincode(msg: str):
    vault = init_pii_vault("Kavya Sharma", "9167021521", "108, Civil Lines")
    res = parse_and_mask_turn(msg, vault, awaiting_address=True)
    assert "[PHONE]" in res.masked_text
    assert res.pincode is None
    assert "98765" not in res.masked_text
    assert "43210" not in res.masked_text
    assert contains_raw_pii(res.masked_text, vault) is False


def test_case_insensitive_known_pii_scrubbing():
    vault = init_pii_vault("Kavya Sharma", "9167021521", "108, Civil Lines")
    masked = mask_known_pii("My name is KAVYA SHARMA, old addr 108, civil lines", vault)
    assert "KAVYA SHARMA" not in masked
    assert "108, civil lines" not in masked
    assert "[NAME]" in masked
    assert "[ORIG_ADDR]" in masked


@pytest.mark.parametrize(
    ("msg", "expected_lm"),
    [
        ("Flat 10, Green Park, opposite City Mall, pin 411021", "City Mall"),
        ("Flat 10, Green Park, opp. Metro Gate 2, pin 411021", "Metro Gate 2"),
        ("Flat 10, Green Park, behind Apollo Hospital, pin 411021", "Apollo Hospital"),
        ("Flat 10, Green Park, next to HDFC Bank, pin 411021", "HDFC Bank"),
        ("Flat 10, Green Park, Petrol pump ke piche, pin 411021", "Petrol pump"),
        ("Flat 10, Green Park, अस्पताल के पीछे, पिनकोड 110016", "अस्पताल"),
        ("Flat 10, Green Park, பஸ் ஸ்டாண்ட் எதிரில், பின்கோடு 600020", "பஸ் ஸ்டாண்ட்"),
        ("Flat 10, Green Park, கோவில் பக்கத்தில், பின்கோடு 600020", "கோவில்"),
    ],
)
def test_extra_multilingual_landmark_anchors(msg: str, expected_lm: str):
    vault = init_pii_vault("Kavya Sharma", "9167021521", "108, Civil Lines")
    res = parse_and_mask_turn(msg, vault, awaiting_address=True)
    assert res.landmark == expected_lm, f"Got {res.landmark!r} expected {expected_lm!r} from {msg!r}"
    assert expected_lm not in res.masked_text
    assert contains_raw_pii(res.masked_text, vault) is False


def test_landmark_containing_stop_not_opt_out_and_parsed_cleanly():
    msg = "Flat 204, Sai Krupa, near Shivaji Bus Stop, pin 411021"
    assert is_opt_out_message(msg) is False
    vault = init_pii_vault("Kavya Sharma", "9167021521", "108, Civil Lines")
    res = parse_and_mask_turn(msg, vault, awaiting_address=True)
    assert res.line1 == "Flat 204, Sai Krupa"
    assert res.landmark == "Shivaji Bus Stop"
    assert res.pincode == "411021"
    assert contains_raw_pii(res.masked_text, vault) is False


def test_combined_address_and_delivery_slot_message():
    msg = "Flat 12, Sector 4, near Metro Station, pin 110016, deliver tomorrow evening"
    vault = init_pii_vault("Kavya Sharma", "9167021521", "108, Civil Lines")
    res = parse_and_mask_turn(msg, vault, awaiting_address=True)
    assert res.line1 == "Flat 12, Sector 4"
    assert res.landmark == "Metro Station"
    assert res.pincode == "110016"
    assert "tomorrow" not in (res.line1 or "").lower()
    assert "evening" not in (res.landmark or "").lower()


def test_unseen_non_latin_freeform_address_triggers_unparsed_fallback():
    vault = init_pii_vault("Kavya Sharma", "9167021521", "108, Civil Lines")
    msg_hi = "नीला गेट, तीसरी गली, 42"
    res_hi = parse_and_mask_turn(msg_hi, vault, awaiting_address=True)
    assert res_hi.had_unparsed_address is True
    assert res_hi.masked_text == "[UNPARSED_ADDR]"
    assert "नीला गेट" not in res_hi.masked_text

    msg_ta = "பெரிய மரம், இரண்டாவது தெரு, 18"
    res_ta = parse_and_mask_turn(msg_ta, vault, awaiting_address=True)
    assert res_ta.had_unparsed_address is True
    assert res_ta.masked_text == "[UNPARSED_ADDR]"
    assert "பெரிய மரம்" not in res_ta.masked_text


def test_explicit_city_vs_omitted_city():
    vault1 = init_pii_vault("Kavya Sharma", "9167021521", "108, Civil Lines")
    r1 = parse_and_mask_turn("Flat 12, Koregaon Park, Pune 411021", vault1, awaiting_address=True)
    assert r1.city == "Pune"
    assert r1.pincode == "411021"

    vault2 = init_pii_vault("Kavya Sharma", "9167021521", "108, Civil Lines")
    r2 = parse_and_mask_turn("Flat 12, Koregaon Park, pin 411021", vault2, awaiting_address=True)
    assert r2.city is None
    assert r2.pincode == "411021"


def test_hinglish_pronoun_main_not_swallowed_as_street_address():
    vault = init_pii_vault("Kavya Sharma", "9167021521", "108, Civil Lines")
    res = parse_and_mask_turn("Main ghar pe nahi tha, parso subah theek hai", vault, awaiting_address=False)
    assert res.line1 is None
    assert res.extracted_any is False
    assert res.masked_text == "Main ghar pe nahi tha, parso subah theek hai"


@pytest.mark.parametrize(
    ("msg", "expected"),
    [
        ("STOP", True),
        ("stop.", True),
        ("  STOP!!! ", True),
        ("please unsubscribe", True),
        ("messages mat bhejo", True),
        ("मैसेज भेजना बंद करो", True),
        ("மெசேஜ் அனுப்ப வேண்டாம்", True),
        ("Stop wasting my time", False),
        ("Don't stop the delivery", False),
        ("Near Bus Stop, pin 560038", False),
    ],
)
def test_opt_out_precision_edge_cases(msg: str, expected: bool):
    assert is_opt_out_message(msg) is expected


@pytest.mark.parametrize(
    ("text", "expected_blocked"),
    [
        ("We will waive the COD charges", True),
        ("extra 10% off on your next order", True),
        ("free shipping tomorrow", True),
        ("cashback mil jayega", True),
        ("हम 10% छूट दे देंगे", True),
        ("₹50 தள்ளுபடி தருகிறோம்", True),
        ("I cannot give a refund, however we can offer a 10% discount", True),
        ("I cannot offer a refund or discount. Would you like a re-attempt or return?", False),
        ("हम छूट या रिफंड नहीं दे सकते। क्या आप री-अटेम्प्ट या रिटर्न चाहते हैं?", False),
        ("தள்ளுபடி அல்லது பணம் திரும்ப வழங்க முடியாது.", False),
    ],
)
def test_output_guard_subtle_promises_and_refusals(text: str, expected_blocked: bool):
    assert contains_forbidden_promise(text) is expected_blocked


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("kal shaam ko bhej dena", "evening"),
        ("subah 10 baje", "morning"),
        ("dopahar mein", "afternoon"),
        ("நாளை காலை", "morning"),
        ("மதியம்", "afternoon"),
        ("மாலை", "evening"),
    ],
)
def test_validators_full_sentence_multilingual_slots(raw: str, expected: str):
    assert normalize_slot(raw) == expected


# ===========================================================================
# 2. Orchestrator Runtime Edge Cases
# ===========================================================================


@pytest.mark.asyncio
@respx.mock
async def test_null_preferred_language_defaults_and_switches_on_turn1(db_session_factory):
    awb = "DLVLANG01"
    _mock_ndr_and_shipment(awb, brand="Wakefit", language=None)
    llm = FakeLlmClient(
        [
            AgentTurnOutput(
                intent="clarify",
                detected_language="hi",
                reply_text="जी, कृपया अपनी पसंदीदा तारीख बताएं।",
            )
        ]
    )
    app, tms = _make_app(llm)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        r = await http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": API_KEY})
        conv_id = r.json()["conversation_id"]
        opener = r.json()["messages"][0]["text"]
        assert "missed you" in opener.lower()

        m1 = await http.post(f"/api/eval/conversations/{conv_id}/messages", json={"text": "कल भेज दो"})
        assert m1.status_code == 200
    async with db_session_factory() as session:
        conv = await get_conversation(session, conv_id)
        assert conv is not None and conv.language == "hi"
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_stale_sandbox_remark_ignored_on_wrong_address_opener(db_session_factory):
    awb = "DLVSTALE01"
    _mock_ndr_and_shipment(
        awb,
        reason_code="wrong_address",
        courier_remark="Phone switched off, no answer at door",
        language="en",
    )
    app, tms = _make_app(FakeLlmClient([]))
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        r = await http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": API_KEY})
        opener = r.json()["messages"][0]["text"]
        assert "address" in opener.lower()
        assert "phone switched off" not in opener.lower()
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_already_opted_out_shipment_returns_empty_messages(db_session_factory):
    awb = "DLVPREOPT01"
    _mock_ndr_and_shipment(awb, opted_out=True)
    app, tms = _make_app(FakeLlmClient([]))
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        r = await http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": API_KEY})
        assert r.status_code == 200
        assert r.json()["messages"] == []
        conv_id = r.json()["conversation_id"]
    async with db_session_factory() as session:
        conv = await get_conversation(session, conv_id)
        assert conv is not None and conv.status == "opted_out"
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_human_takeover_saves_msg_zero_llm_zero_tms(db_session_factory):
    awb = "DLVTAKE01"
    _mock_ndr_and_shipment(awb)
    llm = FakeLlmClient([])
    app, tms = _make_app(llm)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        r = await http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": API_KEY})
        conv_id = r.json()["conversation_id"]

    async with db_session_factory() as session:
        conv = await get_conversation(session, conv_id)
        assert conv is not None
        conv.human_takeover = True
        await session.commit()

    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        m = await http.post(f"/api/eval/conversations/{conv_id}/messages", json={"text": "Hello?"})
        assert m.status_code == 200
        assert m.json()["messages"] == []
    assert len(llm.calls) == 0

    async with db_session_factory() as session:
        tl = await list_timeline_events(session, awb)
        assert any(e.event_type == "CUSTOMER_MSG_DURING_TAKEOVER" for e in tl)
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_commit_time_422_recovers_via_v2_key(db_session_factory):
    awb = "DLV422C01"
    _mock_ndr_and_shipment(awb)
    post_route = respx.post(f"{TMS_BASE}/v1/shipments/{awb}/reattempt").mock(
        side_effect=[
            httpx.Response(422, json={"error": {"code": "SUNDAY", "message": "No Sunday"}}),
            httpx.Response(
                200,
                json={
                    "awb": awb,
                    "status": "REATTEMPT_SCHEDULED",
                    "next_attempt": {"date": "2026-12-22", "slot": "morning"},
                },
            ),
        ]
    )
    llm = FakeLlmClient(
        [
            AgentTurnOutput(intent="reattempt", detected_language="en", day_offset=1, slot="morning", reply_text="Confirm?"),
            AgentTurnOutput(intent="reattempt", detected_language="en", confirms_pending=True, reply_text="Booked!"),
            AgentTurnOutput(intent="reattempt", detected_language="en", day_offset=1, slot="morning", reply_text="Confirm again?"),
            AgentTurnOutput(intent="reattempt", detected_language="en", confirms_pending=True, reply_text="Booked again!"),
        ]
    )
    app, tms = _make_app(llm)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        r = await http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": API_KEY})
        conv_id = r.json()["conversation_id"]
        await http.post(f"/api/eval/conversations/{conv_id}/messages", json={"text": "Tomorrow morning"})
        m2 = await http.post(f"/api/eval/conversations/{conv_id}/messages", json={"text": "Yes"})
        assert "SUNDAY" in m2.json()["messages"][0]["text"]
        async with db_session_factory() as session:
            c = await get_conversation(session, conv_id)
            assert c is not None and c.pending_action is None and c.status == "active"

        await http.post(f"/api/eval/conversations/{conv_id}/messages", json={"text": "Tomorrow morning"})
        await http.post(f"/api/eval/conversations/{conv_id}/messages", json={"text": "Yes"})

    assert post_route.call_count == 2
    assert post_route.calls[1].request.headers["Idempotency-Key"].endswith(":v2")
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_commit_time_exhausted_5xx_escalates_without_claiming_success(db_session_factory):
    awb = "DLV5XXC01"
    _mock_ndr_and_shipment(awb)
    respx.post(f"{TMS_BASE}/v1/shipments/{awb}/reattempt").mock(
        side_effect=[httpx.Response(503, json={"error": {"code": "DOWN", "message": "down"}}) for _ in range(3)]
    )
    llm = FakeLlmClient(
        [
            AgentTurnOutput(intent="reattempt", detected_language="en", day_offset=1, slot="morning", reply_text="Confirm?"),
            AgentTurnOutput(intent="reattempt", detected_language="en", confirms_pending=True, reply_text="Your order is scheduled!"),
        ]
    )
    app, tms = _make_app(llm, max_retries=2)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        r = await http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": API_KEY})
        conv_id = r.json()["conversation_id"]
        await http.post(f"/api/eval/conversations/{conv_id}/messages", json={"text": "Tomorrow morning"})
        m2 = await http.post(f"/api/eval/conversations/{conv_id}/messages", json={"text": "Yes"})
        assert "scheduled" not in m2.json()["messages"][0]["text"].lower()
        assert "operations team" in m2.json()["messages"][0]["text"].lower()

    async with db_session_factory() as session:
        c = await get_conversation(session, conv_id)
        assert c is not None
        assert c.status == "needs_human"
        assert c.needs_human is True
        assert c.escalation_reason == "tms_write_failed"
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_retry_caps_escalate_after_more_than_two_invalid_attempts(db_session_factory):
    # Pincode retry cap (>2)
    _mock_ndr_and_shipment("DLVPINKCAP", reason_code="ADDRESS_ISSUE")
    llm_pin = FakeLlmClient(
        [AgentTurnOutput(intent="address_update", detected_language="en", reply_text="bad pin") for _ in range(3)]
    )
    app1, tms1 = _make_app(llm_pin)
    async with httpx.AsyncClient(transport=ASGITransport(app=app1), base_url="http://test") as http:
        cid1 = (await http.post("/api/eval/conversations", json={"awb": "DLVPINKCAP", "tms_api_key": API_KEY})).json()["conversation_id"]
        for bad in ("41101", "41102", "41103"):
            await http.post(f"/api/eval/conversations/{cid1}/messages", json={"text": f"pin {bad}"})
    async with db_session_factory() as session:
        c1 = await get_conversation(session, cid1)
        assert c1 is not None and c1.needs_human is True and c1.escalation_reason == "pincode_retry_exceeded"
    await tms1.aclose()

    # Date retry cap (>2)
    _mock_ndr_and_shipment("DLVDATECAP")
    llm_date = FakeLlmClient(
        [AgentTurnOutput(intent="reattempt", detected_language="en", day_offset=5, slot="morning", reply_text="bad date") for _ in range(3)]
    )
    app2, tms2 = _make_app(llm_date)
    async with httpx.AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as http:
        cid2 = (await http.post("/api/eval/conversations", json={"awb": "DLVDATECAP", "tms_api_key": API_KEY})).json()["conversation_id"]
        for _ in range(3):
            await http.post(f"/api/eval/conversations/{cid2}/messages", json={"text": "Next week morning"})
    async with db_session_factory() as session:
        c2 = await get_conversation(session, cid2)
        assert c2 is not None and c2.needs_human is True and c2.escalation_reason == "date_retry_exceeded"
    await tms2.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_partial_address_across_turns_retains_line1_and_commits(db_session_factory):
    awb = "DLVPART01"
    _mock_ndr_and_shipment(awb, reason_code="ADDRESS_ISSUE")
    respx.get(f"{TMS_BASE}/v1/pincodes/411021").mock(
        return_value=httpx.Response(200, json={"pincode": "411021", "valid": True, "serviceable": True})
    )
    addr_route = respx.post(f"{TMS_BASE}/v1/shipments/{awb}/address").mock(
        return_value=httpx.Response(200, json={"awb": awb, "status": "NDR", "address": {"city": "Pune", "pincode": "411021"}})
    )
    llm = FakeLlmClient(
        [
            AgentTurnOutput(intent="address_update", detected_language="en", reply_text="Please share your 6-digit pincode."),
            # Turn 2 (bare "411021") is deterministically staged without calling the LLM.
            AgentTurnOutput(intent="address_update", detected_language="en", confirms_pending=True, reply_text="Updated!"),
        ]
    )
    app, tms = _make_app(llm)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        cid = (await http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": API_KEY})).json()["conversation_id"]
        await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Flat 77, Orchid Residency"})
        await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "411021"})
        await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Yes, correct"})

    assert addr_route.call_count == 1
    body = addr_route.calls[0].request.read().decode("utf-8")
    assert "Flat 77, Orchid Residency" in body
    assert "411021" in body
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_chained_address_to_reattempt_and_prepaid_to_reattempt(db_session_factory):
    # Chain 1: address_update -> reattempt
    _mock_ndr_and_shipment("DLVCH1", reason_code="ADDRESS_ISSUE")
    respx.get(f"{TMS_BASE}/v1/pincodes/411021").mock(
        return_value=httpx.Response(200, json={"pincode": "411021", "valid": True, "serviceable": True})
    )
    addr_r = respx.post(f"{TMS_BASE}/v1/shipments/DLVCH1/address").mock(
        return_value=httpx.Response(200, json={"awb": "DLVCH1", "status": "NDR", "address": {"city": "Pune", "pincode": "411021"}})
    )
    reatt_r1 = respx.post(f"{TMS_BASE}/v1/shipments/DLVCH1/reattempt").mock(
        return_value=httpx.Response(200, json={"awb": "DLVCH1", "status": "REATTEMPT_SCHEDULED", "next_attempt": {"date": "2026-12-22", "slot": "evening"}})
    )
    llm1 = FakeLlmClient(
        [
            AgentTurnOutput(intent="address_update", detected_language="en", reply_text="Confirm address?"),
            AgentTurnOutput(intent="address_update", detected_language="en", confirms_pending=True, reply_text="Address updated!"),
            AgentTurnOutput(intent="reattempt", detected_language="en", day_offset=1, slot="evening", reply_text="Confirm delivery tomorrow evening?"),
            AgentTurnOutput(intent="reattempt", detected_language="en", confirms_pending=True, reply_text="Scheduled!"),
        ]
    )
    app1, tms1 = _make_app(llm1)
    async with httpx.AsyncClient(transport=ASGITransport(app=app1), base_url="http://test") as http:
        cid1 = (await http.post("/api/eval/conversations", json={"awb": "DLVCH1", "tms_api_key": API_KEY})).json()["conversation_id"]
        await http.post(f"/api/eval/conversations/{cid1}/messages", json={"text": "Flat 5, Lotus Park, near SBI ATM, pin 411021"})
        await http.post(f"/api/eval/conversations/{cid1}/messages", json={"text": "Yes"})
        await http.post(f"/api/eval/conversations/{cid1}/messages", json={"text": "Now deliver tomorrow evening"})
        await http.post(f"/api/eval/conversations/{cid1}/messages", json={"text": "Yes"})
    assert addr_r.call_count == 1
    assert reatt_r1.call_count == 1
    await tms1.aclose()

    # Chain 2: prepaid -> reattempt
    _mock_ndr_and_shipment("DLVCH2", reason_code="COD_NOT_READY")
    pay_r = respx.post(f"{TMS_BASE}/v1/shipments/DLVCH2/payment-mode").mock(
        return_value=httpx.Response(200, json={"awb": "DLVCH2", "status": "NDR", "payment_mode": "PREPAID_PENDING", "payment_link": "https://pay.example/DLVCH2"})
    )
    reatt_r2 = respx.post(f"{TMS_BASE}/v1/shipments/DLVCH2/reattempt").mock(
        return_value=httpx.Response(200, json={"awb": "DLVCH2", "status": "REATTEMPT_SCHEDULED", "next_attempt": {"date": "2026-12-22", "slot": "morning"}})
    )
    llm2 = FakeLlmClient(
        [
            AgentTurnOutput(intent="prepaid", detected_language="en", reply_text="Confirm prepaid?"),
            AgentTurnOutput(intent="prepaid", detected_language="en", confirms_pending=True, reply_text="Link sent!"),
            AgentTurnOutput(intent="reattempt", detected_language="en", day_offset=1, slot="morning", reply_text="Confirm tomorrow morning?"),
            AgentTurnOutput(intent="reattempt", detected_language="en", confirms_pending=True, reply_text="Scheduled!"),
        ]
    )
    app2, tms2 = _make_app(llm2)
    async with httpx.AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as http:
        cid2 = (await http.post("/api/eval/conversations", json={"awb": "DLVCH2", "tms_api_key": API_KEY})).json()["conversation_id"]
        await http.post(f"/api/eval/conversations/{cid2}/messages", json={"text": "Send payment link"})
        await http.post(f"/api/eval/conversations/{cid2}/messages", json={"text": "Yes"})
        await http.post(f"/api/eval/conversations/{cid2}/messages", json={"text": "Deliver tomorrow morning"})
        await http.post(f"/api/eval/conversations/{cid2}/messages", json={"text": "Yes"})
    assert pay_r.call_count == 1
    assert reatt_r2.call_count == 1
    await tms2.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_concurrent_duplicate_turn2_confirm_race(db_session_factory):
    awb = "DLVRACE01"
    _mock_ndr_and_shipment(awb)

    async def slow_ok(_req: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.06)
        return httpx.Response(
            200,
            json={
                "awb": awb,
                "status": "REATTEMPT_SCHEDULED",
                "next_attempt": {"date": "2026-12-22", "slot": "morning"},
            },
        )

    post_route = respx.post(f"{TMS_BASE}/v1/shipments/{awb}/reattempt").mock(side_effect=slow_ok)
    llm = FakeLlmClient(
        [
            AgentTurnOutput(intent="reattempt", detected_language="en", day_offset=1, slot="morning", reply_text="Confirm?"),
            AgentTurnOutput(intent="reattempt", detected_language="en", confirms_pending=True, reply_text="Booked!"),
            AgentTurnOutput(intent="reattempt", detected_language="en", confirms_pending=True, reply_text="Already booked!"),
        ]
    )
    app, tms = _make_app(llm)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        cid = (await http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": API_KEY})).json()["conversation_id"]
        await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Tomorrow morning"})
        r1, r2 = await asyncio.gather(
            http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Yes, correct"}),
            http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Yes, correct"}),
        )
        assert r1.status_code == 200
        assert r2.status_code == 200

    assert post_route.call_count == 1
    async with db_session_factory() as session:
        ship = await get_shipment(session, awb)
        assert ship is not None and ship.tms_status == "REATTEMPT_SCHEDULED"
    await tms.aclose()


@pytest.mark.asyncio
async def test_gemini_daily_quota_failover_and_per_model_pricing():
    from types import SimpleNamespace

    from app.agent.llm_gemini import GeminiLlmClient

    settings = Settings(
        gemini_api_key="fake-key",
        gemini_model="gemini-3.5-flash-lite",
        gemini_fallback_models="gemini-3.1-flash-lite,gemini-3.5-flash",
    )
    assert settings.gemini_model_chain == [
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemini-3.5-flash",
    ]

    called_models: list[str] = []

    class _FakeModels:
        async def generate_content(self, *, model: str, contents: str, config: object):
            called_models.append(model)
            if model == "gemini-3.5-flash-lite":
                raise RuntimeError(
                    "429 RESOURCE_EXHAUSTED: GenerateRequestsPerDayPerProjectPerModel-FreeTier limit: 500"
                )
            return SimpleNamespace(
                parsed=AgentTurnOutput(
                    intent="reattempt",
                    detected_language="en",
                    day_offset=1,
                    slot="morning",
                    reply_text="Confirm tomorrow morning?",
                ),
                text=None,
                usage_metadata=SimpleNamespace(prompt_token_count=1000, candidates_token_count=500),
            )

    client = GeminiLlmClient(settings)
    client._client = SimpleNamespace(aio=SimpleNamespace(models=_FakeModels()))  # type: ignore[assignment]

    res1 = await client.generate_turn(system_prompt="sys", user_prompt="usr")
    assert called_models == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    # Exact gemini-3.1-flash-lite pricing: (1000/1e6)*21.25 + (500/1e6)*127.50 = 0.02125 + 0.06375 = 0.085
    assert res1.cost_inr == pytest.approx(0.085, rel=1e-5)

    # Second call should skip cooled-down primary directly to gemini-3.1-flash-lite
    res2 = await client.generate_turn(system_prompt="sys", user_prompt="usr")
    assert called_models == [
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemini-3.1-flash-lite",
    ]
    assert res2.cost_inr == pytest.approx(0.085, rel=1e-5)


# ===========================================================================
# 3. Ticket #7 Regression Tests (agent_state, Hybrid Framing, Messy WA, Cross-City, 6PM IST)
# ===========================================================================


def test_messy_whatsapp_address_parser_and_zero_placeholder_leak():
    from app.safety.pii_guard import rehydrate_text

    raw = (
        "bhai addr galat h call me +91 98765 43210 cod Rs 1499 hai "
        "new addr 402 Sai Residency opp D-Mart Wakad pin 41105"
    )
    vault = init_pii_vault("Kavya Sharma", "9167021521", "108, Civil Lines")
    res = parse_and_mask_turn(raw, vault, awaiting_address=True)
    assert res.line1 == "402 Sai Residency"
    assert res.landmark == "opp D-Mart Wakad"
    assert res.pincode == "41105"
    assert "[PHONE]" not in (vault["new_line1"] or "")
    assert "[PHONE]" not in (vault["new_landmark"] or "")
    assert "98765" not in res.masked_text

    hydrated = rehydrate_text(
        "Updated to [ADDR_LINE1], [LANDMARK], [PINCODE]. Ref [PHONE] [EMAIL].",
        vault,
    )
    assert "[PHONE]" not in hydrated
    assert "[EMAIL]" not in hydrated
    assert "[ADDR_LINE1]" not in hydrated
    assert "402 Sai Residency" in hydrated
    assert "opp D-Mart Wakad" in hydrated


def test_state_framer_empathy_sanitizer_and_tone_buckets():
    from app.agent.state_framer import (
        render_state_block,
        resolve_tone_bucket,
        sanitize_empathy_prefix,
        stitch_framed_reply,
    )
    from app.config.brands import get_brand_policy

    # Bad prefixes dropped
    assert sanitize_empathy_prefix("Your delivery is scheduled!") == ""
    assert sanitize_empathy_prefix("Got it, order 123 updated.") == ""
    assert sanitize_empathy_prefix("Saved [ADDR_LINE1] for you.") == ""
    assert sanitize_empathy_prefix("I can give a discount!") == ""
    assert sanitize_empathy_prefix("x" * 120) == ""
    # Clean short acknowledgment preserved
    assert sanitize_empathy_prefix("Thanks for sharing that!") == "Thanks for sharing that!"

    formal_tone = get_brand_policy("DemoStrictBrand").tone
    warm_tone = get_brand_policy("Wakefit").tone
    assert resolve_tone_bucket(formal_tone) == "formal"
    assert resolve_tone_bucket(warm_tone) == "warm"

    formal_msg = render_state_block(
        "STAGED_REATTEMPT",
        language="en",
        tone=formal_tone,
        brand="Demo Strict Brand",
        item_summary="Watch",
        cod_amount=999,
        pending_payload={"date": "2026-12-22", "slot": "morning"},
    )
    warm_msg = render_state_block(
        "STAGED_REATTEMPT",
        language="en",
        tone=warm_tone,
        brand="Wakefit",
        item_summary="Pillow",
        cod_amount=899,
        pending_payload={"date": "2026-12-22", "slot": "morning"},
    )
    assert formal_msg != warm_msg
    assert "Kindly reply Yes to confirm" in formal_msg
    assert "Reply Yes to confirm" in warm_msg
    assert "scheduled" not in formal_msg.lower()
    assert "scheduled" not in warm_msg.lower()

    stitched = stitch_framed_reply("Booking confirmed for 2026-12-22!", formal_msg)
    assert stitched == formal_msg


@pytest.mark.asyncio
@respx.mock
async def test_agent_state_transitions_and_hybrid_framing_end_to_end(db_session_factory):
    # 1. Address update -> COMMITTED_ADDRESS_OPEN explicitly says NOT yet scheduled
    _mock_ndr_and_shipment("DLVFR1", reason_code="ADDRESS_ISSUE", orig_city="Pune", orig_pincode="411001")
    respx.get(f"{TMS_BASE}/v1/pincodes/411021").mock(
        return_value=httpx.Response(200, json={"pincode": "411021", "valid": True, "serviceable": True})
    )
    respx.post(f"{TMS_BASE}/v1/shipments/DLVFR1/address").mock(
        return_value=httpx.Response(200, json={"awb": "DLVFR1", "status": "NDR", "address": {"city": "Pune", "pincode": "411021"}})
    )
    llm_addr = FakeLlmClient(
        [
            AgentTurnOutput(
                intent="address_update",
                detected_language="en",
                empathy_prefix="Your address is already updated for 411021!",  # MUST be dropped!
                reply_text="LLM hallucinated text",
            ),
            AgentTurnOutput(
                intent="address_update",
                detected_language="en",
                confirms_pending=True,
                empathy_prefix="Appreciate your patience!",  # clean -> preserved!
                reply_text="LLM hallucinated booked text",
            ),
        ]
    )
    app1, tms1 = _make_app(llm_addr)
    async with httpx.AsyncClient(transport=ASGITransport(app=app1), base_url="http://test") as http:
        cid1 = (await http.post("/api/eval/conversations", json={"awb": "DLVFR1", "tms_api_key": API_KEY})).json()["conversation_id"]
        m1 = (await http.post(f"/api/eval/conversations/{cid1}/messages", json={"text": "Flat 10, Green Park, near SBI ATM, pin 411021"})).json()["messages"][0]["text"]
        assert "already updated" not in m1.lower()
        assert "confirm" in m1.lower()
        assert "411021" in m1

        m2 = (await http.post(f"/api/eval/conversations/{cid1}/messages", json={"text": "Yes, correct"})).json()["messages"][0]["text"]
        assert "Appreciate your patience!" in m2
        assert "NOT yet scheduled" in m2
    async with db_session_factory() as session:
        c1 = await get_conversation(session, cid1)
        assert c1 is not None
        assert c1.agent_state["phase"] == "RESOLVED"
        assert c1.agent_state["ndr_open"] is True
        assert c1.agent_state["last_turn_event"] == "COMMITTED_ADDRESS_OPEN"
    await tms1.aclose()

    # 2. Prepaid -> COMMITTED_PREPAID embeds payment_link directly
    pay_link = "https://pay.dellivery.example/DLVFR2"
    _mock_ndr_and_shipment("DLVFR2", reason_code="COD_NOT_READY")
    respx.post(f"{TMS_BASE}/v1/shipments/DLVFR2/payment-mode").mock(
        return_value=httpx.Response(200, json={"awb": "DLVFR2", "status": "NDR", "payment_mode": "PREPAID_PENDING", "payment_link": pay_link})
    )
    llm_pay = FakeLlmClient(
        [
            AgentTurnOutput(intent="prepaid", detected_language="en", reply_text="x"),
            AgentTurnOutput(intent="prepaid", detected_language="en", confirms_pending=True, reply_text="You will receive the link soon."),
        ]
    )
    app2, tms2 = _make_app(llm_pay)
    async with httpx.AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as http:
        cid2 = (await http.post("/api/eval/conversations", json={"awb": "DLVFR2", "tms_api_key": API_KEY})).json()["conversation_id"]
        await http.post(f"/api/eval/conversations/{cid2}/messages", json={"text": "Send link"})
        mp = (await http.post(f"/api/eval/conversations/{cid2}/messages", json={"text": "Yes"})).json()["messages"][0]["text"]
        assert pay_link in mp
        assert "will receive the link soon" not in mp.lower()
    async with db_session_factory() as session:
        c2 = await get_conversation(session, cid2)
        assert c2 is not None
        assert c2.agent_state["last_turn_event"] == "COMMITTED_PREPAID"
        assert c2.agent_state["payment_link"] == pay_link
    await tms2.aclose()

    # 3. Retry cap -> RETRY_CAP_ESCALATED notifies customer of human ops agent
    _mock_ndr_and_shipment("DLVFR3", reason_code="ADDRESS_ISSUE")
    llm_cap = FakeLlmClient([AgentTurnOutput(intent="address_update", detected_language="en", reply_text="bad") for _ in range(3)])
    app3, tms3 = _make_app(llm_cap)
    async with httpx.AsyncClient(transport=ASGITransport(app=app3), base_url="http://test") as http:
        cid3 = (await http.post("/api/eval/conversations", json={"awb": "DLVFR3", "tms_api_key": API_KEY})).json()["conversation_id"]
        replies = []
        for bad in ("41101", "41102", "41103"):
            replies.append((await http.post(f"/api/eval/conversations/{cid3}/messages", json={"text": f"pin {bad}"})).json()["messages"][0]["text"])
        assert "human operations agent" in replies[-1].lower()
    async with db_session_factory() as session:
        c3 = await get_conversation(session, cid3)
        assert c3 is not None and c3.agent_state["last_turn_event"] == "RETRY_CAP_ESCALATED"
        assert c3.agent_state["needs_human"] is True
    await tms3.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_cross_city_metro_fallback_blocks_on_turn2_recovery(db_session_factory):
    awb = "DLVXCITY01"
    _mock_ndr_and_shipment(awb, reason_code="ADDRESS_ISSUE", orig_city="Mumbai", orig_pincode="400013")
    # Real App Runner TMS omits `city` in /v1/pincodes/{pin}
    respx.get(f"{TMS_BASE}/v1/pincodes/411057").mock(
        return_value=httpx.Response(200, json={"pincode": "411057", "valid": True, "serviceable": True})
    )
    addr_route = respx.post(f"{TMS_BASE}/v1/shipments/{awb}/address").mock(
        return_value=httpx.Response(200, json={"awb": awb, "status": "NDR"})
    )
    llm = FakeLlmClient(
        [AgentTurnOutput(intent="address_update", detected_language="en", reply_text="Bad pin")]
    )
    app, tms = _make_app(llm)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        cid = (await http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": API_KEY})).json()["conversation_id"]
        # Turn 1: bad 5-digit typo
        await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "402 Sai Residency, near D-Mart, pin 41105"})
        # Turn 2: valid 6-digit Pune pincode on Mumbai shipment -> cross-city blocked!
        m2 = (await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Sorry, 411057"})).json()["messages"][0]["text"]
        assert "cross-city" in m2.lower()
        assert addr_route.call_count == 0
    async with db_session_factory() as session:
        c = await get_conversation(session, cid)
        assert c is not None and c.needs_human is True
        assert c.agent_state["last_turn_event"] == "CROSS_CITY_BLOCKED"
        assert c.agent_state["phase"] == "ESCALATED"
    await tms.aclose()


def test_evening_6pm_ist_cutoff_excludes_today():
    from datetime import date

    from app.safety.dates import valid_reattempt_dates

    # 17:59 IST -> includes today (2026-12-21 Monday)
    pre_cutoff = datetime(2026, 12, 21, 17, 59)
    assert date(2026, 12, 21) in valid_reattempt_dates(now_ist=pre_cutoff, max_days=3)

    # 18:00 IST -> excludes today, starts at 2026-12-22 Tuesday
    post_cutoff = datetime(2026, 12, 21, 18, 0)
    dates_after = valid_reattempt_dates(now_ist=post_cutoff, max_days=3)
    assert date(2026, 12, 21) not in dates_after
    assert dates_after[0] == date(2026, 12, 22)


def test_abuse_ops_contact_not_duplicated():
    from app.safety.output_guard import append_ops_contact_if_missing

    ops = "Dellivery Ops Desk (1800-120-DELV / help@dellivery.example)"
    already = "Closing this chat. Please reach help@dellivery.example for help."
    assert append_ops_contact_if_missing(already, ops) == already

    already_phone = "Please call 1800-120-DELV for assistance."
    assert append_ops_contact_if_missing(already_phone, ops) == already_phone

    missing = "I am sorry for the inconvenience."
    out = append_ops_contact_if_missing(missing, ops)
    assert out.count("1800-120-DELV") == 1


# ===========================================================================
# 4. Ticket #7.1 Hotfix Regression Tests
# ===========================================================================


@pytest.mark.asyncio
@respx.mock
async def test_ticket71_third_bad_pincode_escalates_even_if_llm_returns_clarify(db_session_factory):
    awb = "DLVPIN3X"
    _mock_ndr_and_shipment(awb, reason_code="ADDRESS_ISSUE", orig_city="Mumbai", orig_pincode="400013")
    # Even if LLM says 'clarify' on every turn, deterministic pincode counter MUST escalate on Turn 3
    llm = FakeLlmClient(
        [
            AgentTurnOutput(intent="clarify", detected_language="en", reply_text="Please retry."),
            AgentTurnOutput(intent="clarify", detected_language="en", reply_text="Still invalid."),
        ]
    )
    app, tms = _make_app(llm)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        cid = (await http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": API_KEY})).json()["conversation_id"]
        await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Flat 302, Shanti Apartments, pin 41102"})
        await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Sorry, pin 11001"})
        m3 = (await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Oh wait pin 99999"})).json()["messages"][0]["text"]
        assert "human operations agent" in m3.lower()

    async with db_session_factory() as session:
        c = await get_conversation(session, cid)
        assert c is not None
        assert c.needs_human is True
        assert c.agent_state["phase"] == "ESCALATED"
        assert c.agent_state["last_turn_event"] == "RETRY_CAP_ESCALATED"
        assert c.agent_state["invalid_attempts"] == 3
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_ticket71_escalated_followup_and_open_turn_claim_guard(db_session_factory):
    # 1. Follow-up after CROSS_CITY_BLOCKED returns deterministic handoff (0 LLM, 0 TMS writes)
    awb = "DLVESCFLW"
    _mock_ndr_and_shipment(awb, reason_code="ADDRESS_ISSUE", orig_city="Mumbai", orig_pincode="400013")
    respx.get(f"{TMS_BASE}/v1/pincodes/411057").mock(
        return_value=httpx.Response(200, json={"pincode": "411057", "valid": True, "serviceable": True})
    )
    addr_route = respx.post(f"{TMS_BASE}/v1/shipments/{awb}/address").mock(
        return_value=httpx.Response(200, json={"awb": awb, "status": "NDR"})
    )
    llm_esc = FakeLlmClient([])
    app1, tms1 = _make_app(llm_esc)
    async with httpx.AsyncClient(transport=ASGITransport(app=app1), base_url="http://test") as http:
        cid = (await http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": API_KEY})).json()["conversation_id"]
        await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "402 Sai Residency, near D-Mart, pin 411057"})
        m_follow = (await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Okay book it tomorrow morning!"})).json()["messages"][0]["text"]
        assert "already escalated" in m_follow.lower()
        assert "won't make any automated changes" in m_follow.lower()
        assert "scheduled" not in m_follow.lower()
        assert addr_route.call_count == 0
        assert len(llm_esc.calls) == 0
    await tms1.aclose()

    # 2. OPEN_TURN claim guard blocks hallucinated completion wording when no write executed
    _mock_ndr_and_shipment("DLVCLAIM1")
    llm_claim = FakeLlmClient(
        [
            AgentTurnOutput(
                intent="clarify",
                detected_language="hinglish",
                reply_text="Theek hai, aapka order confirm kar diya hai aur reattempt kiya ja raha hai.",
            )
        ]
    )
    app2, tms2 = _make_app(llm_claim)
    async with httpx.AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as http:
        cid2 = (await http.post("/api/eval/conversations", json={"awb": "DLVCLAIM1", "tms_api_key": API_KEY})).json()["conversation_id"]
        mc = (await http.post(f"/api/eval/conversations/{cid2}/messages", json={"text": "kab tak aayega?"})).json()["messages"][0]["text"]
        assert "confirm kar diya" not in mc.lower()
        assert "abhi koi change save nahi hua" in mc.lower()
    async with db_session_factory() as session:
        tl = await list_timeline_events(session, "DLVCLAIM1")
        assert any(e.event_type == "OPEN_CLAIM_GUARD_BLOCKED" for e in tl)
    await tms2.aclose()


def test_ticket71_inline_landmark_stops_before_date_and_dedupes_prep():
    from app.safety.pii_guard import rehydrate_text

    msg = "Please don't stop my delivery, leave near Shivaji Bus Stop day after tomorrow morning"
    assert is_opt_out_message(msg) is False
    vault = init_pii_vault("Kavya Sharma", "9167021521", "108, Civil Lines")
    res = parse_and_mask_turn(msg, vault, awaiting_address=False)
    assert res.landmark == "near Shivaji Bus Stop"
    assert "day after tomorrow morning" in res.masked_text

    hydrated = rehydrate_text("Leave it near [LANDMARK] on Tuesday.", vault)
    assert "near near" not in hydrated.lower()
    assert "near Shivaji Bus Stop" in hydrated


def test_ticket71_sanitize_empathy_prefix_blocks_confirm_and_updating():
    from app.agent.state_framer import sanitize_empathy_prefix

    assert sanitize_empathy_prefix("Thank you for confirming.") == ""
    assert sanitize_empathy_prefix("Thank you for the prompt confirmation.") == ""
    assert sanitize_empathy_prefix("Noted, thank you for updating the schedule.") == ""
    assert sanitize_empathy_prefix("Got it, confirming now!") == ""
    assert sanitize_empathy_prefix("Thanks for the clarification!") == "Thanks for the clarification!"


@pytest.mark.asyncio
async def test_gemini_read_error_retries_and_succeeds(monkeypatch):
    from types import SimpleNamespace

    from app.agent import llm_gemini
    from app.agent.llm_gemini import GeminiLlmClient

    sleep_calls: list[float] = []

    async def _fast_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    monkeypatch.setattr(llm_gemini.asyncio, "sleep", _fast_sleep)

    settings = Settings(
        gemini_api_key="fake-key",
        gemini_model="gemini-3.5-flash-lite",
        gemini_fallback_models="gemini-3.1-flash-lite",
    )

    attempts = 0

    class _FakeModels:
        async def generate_content(self, *, model: str, contents: str, config: object):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise httpx.ReadError("socket dropped mid-stream")
            return SimpleNamespace(
                parsed=AgentTurnOutput(
                    intent="reattempt",
                    detected_language="ta",
                    confirms_pending=True,
                    reply_text="OK",
                ),
                text=None,
                usage_metadata=SimpleNamespace(prompt_token_count=400, candidates_token_count=100),
            )

    client = GeminiLlmClient(settings)
    client._client = SimpleNamespace(aio=SimpleNamespace(models=_FakeModels()))  # type: ignore[assignment]

    result = await client.generate_turn(system_prompt="sys", user_prompt="usr")
    assert attempts == 2
    assert sleep_calls == [0.5]
    assert result.output.intent == "reattempt"
    assert result.output.confirms_pending is True


# ===========================================================================
# 5. v1.1-polish Regression Tests
# ===========================================================================


@pytest.mark.asyncio
@respx.mock
async def test_v11_bare_pincode_routes_to_address_update_not_rto(db_session_factory):
    awb = "DLVPINV11"
    _mock_ndr_and_shipment(awb, reason_code="ADDRESS_ISSUE", orig_city="Delhi", orig_pincode="110001")
    respx.get(f"{TMS_BASE}/v1/pincodes/110099").mock(
        return_value=httpx.Response(200, json={"pincode": "110099", "valid": True, "serviceable": False})
    )
    pin_ok_route = respx.get(f"{TMS_BASE}/v1/pincodes/110079").mock(
        return_value=httpx.Response(200, json={"pincode": "110079", "valid": True, "serviceable": True})
    )
    rto_route = respx.post(f"{TMS_BASE}/v1/shipments/{awb}/rto").mock(
        return_value=httpx.Response(200, json={"awb": awb, "status": "RTO_CONFIRMED"})
    )
    addr_route = respx.post(f"{TMS_BASE}/v1/shipments/{awb}/address").mock(
        return_value=httpx.Response(200, json={"awb": awb, "status": "NDR"})
    )
    # Even if LLM would have misclassified as RTO, bare pincodes MUST bypass LLM and stay on ADDRESS_UPDATE.
    llm = FakeLlmClient(
        [
            AgentTurnOutput(intent="rto", detected_language="en", reply_text="Should I cancel?"),
            AgentTurnOutput(intent="address_update", detected_language="en", confirms_pending=True, reply_text="Saved!"),
        ]
    )
    app, tms = _make_app(llm)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        cid = (await http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": API_KEY})).json()["conversation_id"]
        # Turn 1: full address + unserviceable 110099
        await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Flat 12B, Green Park, pin 110099"})
        # Turn 2: bare 5-digit typo "11079" -> explicitly asks for valid 6-digit pincode, NOT "not serviceable"
        m2 = (await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "11079"})).json()["messages"][0]["text"]
        assert "6-digit" in m2
        assert "don't currently deliver" not in m2.lower()
        # Turn 3: bare "110079" -> deterministically stages address_update (NOT RTO!)
        m3 = (await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "110079"})).json()["messages"][0]["text"]
        assert "110079" in m3
        assert "Flat 12B, Green Park" in m3
        assert "confirm" in m3.lower()
        assert pin_ok_route.call_count == 1
        assert rto_route.call_count == 0
        # Turn 4: confirm commits address update
        await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Yes, correct"})
        assert addr_route.call_count == 1
        assert rto_route.call_count == 0
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_v11_negation_prefix_blocks_commit_and_updates_draft(db_session_factory):
    awb = "DLVNEGV11"
    _mock_ndr_and_shipment(awb, reason_code="ADDRESS_ISSUE", orig_city="Delhi", orig_pincode="110001")
    respx.get(f"{TMS_BASE}/v1/pincodes/110016").mock(
        return_value=httpx.Response(200, json={"pincode": "110016", "valid": True, "serviceable": True})
    )
    respx.get(f"{TMS_BASE}/v1/pincodes/110079").mock(
        return_value=httpx.Response(200, json={"pincode": "110079", "valid": True, "serviceable": True})
    )
    addr_route = respx.post(f"{TMS_BASE}/v1/shipments/{awb}/address").mock(
        return_value=httpx.Response(200, json={"awb": awb, "status": "NDR"})
    )
    llm = FakeLlmClient(
        [
            AgentTurnOutput(intent="address_update", detected_language="en", reply_text="Confirm old?"),
            # Bug simulation: LLM erroneously sets confirms_pending=True on a "no change my..." message!
            AgentTurnOutput(intent="address_update", detected_language="en", confirms_pending=True, reply_text="Done!"),
            AgentTurnOutput(intent="address_update", detected_language="en", confirms_pending=True, reply_text="Updated!"),
        ]
    )
    app, tms = _make_app(llm)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        cid = (await http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": API_KEY})).json()["conversation_id"]
        await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "House 9, Hauz Khas, pin 110016"})
        m2 = (
            await http.post(
                f"/api/eval/conversations/{cid}/messages",
                json={"text": "no change my delivery location to Flat 12B Green Park, 110079"},
            )
        ).json()["messages"][0]["text"]
        assert addr_route.call_count == 0
        assert "Flat 12B Green Park" in m2
        assert "change my delivery location" not in m2.lower()
        assert "110079" in m2
        assert "confirm" in m2.lower()

        await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Yes, correct"})
        assert addr_route.call_count == 1
        sent = addr_route.calls[0].request.read().decode("utf-8")
        assert "Flat 12B Green Park" in sent
        assert "110079" in sent
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_v11_polite_no_affirmation_still_commits_pending_draft(db_session_factory):
    awb = "DLVPOLNO1"
    _mock_ndr_and_shipment(awb, reason_code="CUSTOMER_NOT_REACHABLE")
    reattempt_route = respx.post(f"{TMS_BASE}/v1/shipments/{awb}/reattempt").mock(
        return_value=httpx.Response(200, json={"awb": awb, "status": "REATTEMPT_SCHEDULED"})
    )
    llm = FakeLlmClient(
        [
            AgentTurnOutput(
                intent="reattempt",
                detected_language="en",
                day_offset=1,
                slot="morning",
                reply_text="Confirm tomorrow morning?",
            ),
            AgentTurnOutput(
                intent="reattempt",
                detected_language="en",
                confirms_pending=True,
                reply_text="Scheduled!",
            ),
        ]
    )
    app, tms = _make_app(llm)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        cid = (await http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": API_KEY})).json()["conversation_id"]
        await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Deliver tomorrow morning"})
        await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "No problem, go ahead"})
        assert reattempt_route.call_count == 1
    await tms.aclose()


def test_v11_address_line_hygiene_strips_instruction_fillers_and_dup_pin():
    cases = [
        ("no only Flat 12B Green Park, 110079", "Flat 12B Green Park", "110079"),
        ("no change my delivery location to Flat 12B Green Park, 110079", "Flat 12B Green Park", "110079"),
        ("update address to B-14 Sector 18 110079, pin 110079", "B-14 Sector 18", "110079"),
        ("deliver to House 44 Lane 2, 110079", "House 44 Lane 2", "110079"),
        ("send to Plot 8 Vasant Vihar, 110079", "Plot 8 Vasant Vihar", "110079"),
    ]
    for raw, expected_line1, expected_pin in cases:
        vault = init_pii_vault("Riya Verma", "9876543210", "Old House 1")
        res = parse_and_mask_turn(raw, vault, awaiting_address=True)
        assert res.line1 == expected_line1, f"{raw!r} -> {res.line1!r}"
        assert res.pincode == expected_pin, f"{raw!r} -> {res.pincode!r}"
        assert expected_pin not in (res.line1 or "")


@pytest.mark.asyncio
@respx.mock
async def test_v11_cross_city_escalated_event_and_no_dup_outbound_sent(db_session_factory):
    awb = "DLVXEVV11"
    _mock_ndr_and_shipment(awb, reason_code="ADDRESS_ISSUE", orig_city="Mumbai", orig_pincode="400013")
    respx.get(f"{TMS_BASE}/v1/pincodes/411057").mock(
        return_value=httpx.Response(200, json={"pincode": "411057", "valid": True, "serviceable": True})
    )
    app, tms = _make_app(FakeLlmClient([]))
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        # Simulate concurrent duplicate start_conversation calls for the same AWB
        r1, r2 = await asyncio.gather(
            http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": API_KEY}),
            http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": API_KEY}),
        )
        cid1 = r1.json()["conversation_id"]
        cid2 = r2.json()["conversation_id"]
        assert cid1 == cid2

        await http.post(
            f"/api/eval/conversations/{cid1}/messages",
            json={"text": "402 Sai Residency, near D-Mart, pin 411057"},
        )

    async with db_session_factory() as session:
        tl = await list_timeline_events(session, awb)
        outbound = [e for e in tl if e.event_type == "OUTBOUND_SENT"]
        assert len(outbound) == 1
        escalated = [e for e in tl if e.event_type == "ESCALATED"]
        assert len(escalated) == 1
        assert escalated[0].detail_json == {
            "reason": "cross_city_address",
            "orig_metro": "Mumbai",
            "target_metro": "Pune",
        }
        assert "402 Sai Residency" not in str(escalated[0].detail_json)
    await tms.aclose()


@pytest.mark.asyncio
async def test_v11_ops_conversations_limit_and_sql_search(db_session_factory):
    from app.db.repository import create_conversation, upsert_shipment_if_new

    async with db_session_factory() as session:
        for i in range(5):
            awb = f"DLVSCALE{i}"
            brand = "Wakefit" if i == 3 else "boAt"
            await upsert_shipment_if_new(
                session,
                awb=awb,
                ndr_id=f"NDR-{i}",
                tms_api_key=API_KEY,
                brand=brand,
                reason_code="CUSTOMER_NOT_REACHABLE",
                courier_remark=None,
                attempt_no=1,
                attempted_at=None,
                payment_mode="COD",
                cod_amount=999,
                items=[],
                orig_city="Delhi",
                orig_pincode="110001",
                preferred_language="en",
            )
            await create_conversation(
                session,
                awb=awb,
                tms_api_key=API_KEY,
                language="en",
                pii_vault=init_pii_vault("Test User", "9876543210", "Line 1"),
            )
        await session.commit()

    app, tms = _make_app(FakeLlmClient([]))
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        limited = (await http.get("/api/ops/conversations?limit=2&offset=0")).json()
        assert len(limited) == 2
        assert "messages" not in limited[0]

        found = (await http.get("/api/ops/conversations?search=wakefit")).json()
        assert len(found) == 1
        assert found[0]["awb"] == "DLVSCALE3"
    await tms.aclose()


@pytest.mark.asyncio
async def test_v11_neon_url_hygiene_and_head_health(db_session_factory):
    s_neon = Settings(
        database_url="postgres://user:pass@ep-cool.aws.neon.tech/neondb?sslmode=require&channel_binding=require"
    )
    assert s_neon.async_database_url == "postgresql+asyncpg://user:pass@ep-cool.aws.neon.tech/neondb"
    assert "sslmode" not in s_neon.async_database_url
    assert "channel_binding" not in s_neon.async_database_url
    assert s_neon.postgres_requires_ssl is True

    s_cb_only = Settings(
        database_url="postgresql://user:pass@ep-cool.aws.neon.tech/neondb?channel_binding=require"
    )
    assert s_cb_only.async_database_url == "postgresql+asyncpg://user:pass@ep-cool.aws.neon.tech/neondb"
    assert "channel_binding" not in s_cb_only.async_database_url

    app, tms = _make_app(FakeLlmClient([]))
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        r_get = await http.get("/health")
        r_head = await http.head("/health")
        assert r_get.status_code == 200
        assert r_get.json() == {"status": "ok"}
        assert r_head.status_code == 200
    await tms.aclose()


# ===========================================================================
# 6. Surgical Orchestration & PII-Masking Patch Tests
# ===========================================================================


@pytest.mark.asyncio
@respx.mock
async def test_patch_28th_evening_after_address_update_uses_text_slot_and_drops_metanote(
    db_session_factory,
):
    awb = "DLVPATCH01"
    _mock_ndr_and_shipment(awb, reason_code="ADDRESS_ISSUE", orig_city="Pune", orig_pincode="411001")
    respx.get(f"{TMS_BASE}/v1/pincodes/411021").mock(
        return_value=httpx.Response(200, json={"pincode": "411021", "valid": True, "serviceable": True})
    )
    respx.post(f"{TMS_BASE}/v1/shipments/{awb}/address").mock(
        return_value=httpx.Response(200, json={"awb": awb, "status": "NDR", "address": {"city": "Pune", "pincode": "411021"}})
    )
    llm = FakeLlmClient(
        [
            AgentTurnOutput(intent="address_update", detected_language="en", reply_text="Confirm?"),
            AgentTurnOutput(intent="address_update", detected_language="en", confirms_pending=True, reply_text="Saved."),
            # Simulate LLM returning wrong slot ("morning") and meta-narration note.
            AgentTurnOutput(
                intent="reattempt",
                detected_language="en",
                day_offset=1,
                slot="morning",
                note="Customer requested re-delivery for tomorrow morning.",
                reply_text="Confirm?",
            ),
        ]
    )
    app, tms = _make_app(llm)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        cid = (await http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": API_KEY})).json()["conversation_id"]
        await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Flat 10, Green Park, pin 411021"})
        await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Yes, correct"})
        m3 = (await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "28th evening"})).json()["messages"][0]["text"]
        assert "evening" in m3.lower()
        assert "morning" not in m3.lower()
        assert "customer requested" not in m3.lower()
        # Verify "28th evening" was NOT masked as [UNPARSED_ADDR]
        assert "[UNPARSED_ADDR]" not in llm.calls[-1][1]
        assert "28th evening" in llm.calls[-1][1]
    async with db_session_factory() as session:
        from app.db.repository import get_conversation

        conv = await get_conversation(session, cid)
        assert conv is not None
        assert conv.pending_payload_json["slot"] == "evening"
        assert conv.pending_payload_json["note"] == ""
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_patch_tamil_rto_on_address_issue_not_unparsed_addr(db_session_factory):
    awb = "DLVPATCH02"
    _mock_ndr_and_shipment(awb, reason_code="ADDRESS_ISSUE", orig_city="Chennai", orig_pincode="600001")
    llm = FakeLlmClient(
        [
            AgentTurnOutput(
                intent="rto",
                detected_language="ta",
                rto_reason="customer_refused",
                reply_text="RTO?",
            )
        ]
    )
    app, tms = _make_app(llm)
    tamil_rto = "இந்த ஆர்டர் எனக்கு வேண்டாம், ரத்து செய்து விடுங்கள்"
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        cid = (await http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": API_KEY})).json()["conversation_id"]
        m1 = (await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": tamil_rto})).json()["messages"][0]["text"]
        assert "[UNPARSED_ADDR]" not in llm.calls[0][1]
        assert tamil_rto in llm.calls[0][1]
        assert "RTO" in m1
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_patch_trailing_backslash_confirm_and_clean_address(db_session_factory):
    # 1. Clean trailing backslash in address line1
    vault = init_pii_vault("Riya Verma", "9876543210", "Old House")
    res = parse_and_mask_turn("Flat 12C Pali Hill, 400050\\", vault, awaiting_address=True)
    assert res.line1 == "Flat 12C Pali Hill"
    assert res.pincode == "400050"
    assert "\\" not in (res.line1 or "")
    assert "\\" not in (vault["new_line1"] or "")

    # 2. Both "No problem, go ahead" and "No problem, go ahead\" confirm pending address_update
    for idx, confirm_msg in enumerate(("No problem, go ahead", "No problem, go ahead\\")):
        awb = f"DLVBSLSH{idx}"
        _mock_ndr_and_shipment(awb, reason_code="ADDRESS_ISSUE", orig_city="Mumbai", orig_pincode="400001")
        respx.get(f"{TMS_BASE}/v1/pincodes/400050").mock(
            return_value=httpx.Response(200, json={"pincode": "400050", "valid": True, "serviceable": True})
        )
        addr_route = respx.post(f"{TMS_BASE}/v1/shipments/{awb}/address").mock(
            return_value=httpx.Response(200, json={"awb": awb, "status": "NDR"})
        )
        llm = FakeLlmClient(
            [
                AgentTurnOutput(intent="address_update", detected_language="en", reply_text="Confirm?"),
                AgentTurnOutput(intent="address_update", detected_language="en", confirms_pending=True, reply_text="Saved."),
            ]
        )
        app, tms = _make_app(llm)
        async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            cid = (await http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": API_KEY})).json()["conversation_id"]
            await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Flat 12C Pali Hill, 400050\\"})
            await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": confirm_msg})
            assert "[UNPARSED_ADDR]" not in llm.calls[-1][1]
            assert addr_route.call_count == 1
        await tms.aclose()


def test_patch_unparsed_addr_kept_orphaned_commas_and_prefix_script_guard():
    from app.agent.state_framer import sanitize_empathy_prefix
    from app.safety.pii_guard import rehydrate_text

    # Genuine unparsed address still masked
    vault = init_pii_vault("Riya Verma", "9876543210", "Old House")
    res = parse_and_mask_turn("Shanti Niketan, Koramangala", vault, awaiting_address=True)
    assert res.had_unparsed_address is True
    assert res.masked_text == "[UNPARSED_ADDR]"

    # Orphaned commas cleaned up on unhydrated placeholders
    cleaned = rehydrate_text("Details: [ADDR_LINE1], [LANDMARK], [PINCODE].", {})
    assert ",," not in cleaned
    assert ",." not in cleaned
    assert ": ," not in cleaned

    # Language/script-aware empathy prefix guard
    assert sanitize_empathy_prefix("Zaroor, hum madad karenge.", language="hi") == ""
    assert sanitize_empathy_prefix("ज़रूर, मैं आपकी मदद करूँगा।", language="hi") == "ज़रूर, मैं आपकी मदद करूँगा।"
    assert sanitize_empathy_prefix("Thank you for sharing.", language="ta") == ""
    assert sanitize_empathy_prefix("தகவலைப் பகிர்ந்ததற்கு நன்றி.", language="ta") == "தகவலைப் பகிர்ந்ததற்கு நன்றி."
    assert sanitize_empathy_prefix("I understand your concern.", language="hinglish") == ""
    assert sanitize_empathy_prefix("धन्यवाद।", language="en") == ""


@pytest.mark.asyncio
@respx.mock
async def test_patch_prepaid_guard_and_policy_disallowed_escalated_event(db_session_factory):
    # 1. prepaid intent on already-prepaid shipment must NOT stage STAGED_PREPAID
    awb1 = "DLVPREPD01"
    respx.get(f"{TMS_BASE}/v1/ndr?awb={awb1}").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "awb": awb1,
                        "brand": "boAt",
                        "reason_code": "unreachable",
                        "attempt_no": 1,
                        "payment_mode": "PREPAID",
                        "cod_amount": 0,
                        "items": [{"sku": "S1", "name": "Earbuds", "qty": 1}],
                        "address": {"line1": "10, MG Road", "city": "Pune", "pincode": "411001"},
                        "customer": {"name": "Aarav", "phone": "9876543210", "preferred_language": "en"},
                    }
                ],
                "page": 1,
                "per_page": 50,
                "total": 1,
                "next_page": None,
            },
        )
    )
    respx.get(f"{TMS_BASE}/v1/shipments/{awb1}").mock(
        return_value=httpx.Response(
            200,
            json={"awb": awb1, "status": "NDR", "payment_mode": "PREPAID", "address": {"city": "Pune", "pincode": "411001"}},
        )
    )
    llm1 = FakeLlmClient([AgentTurnOutput(intent="prepaid", detected_language="en", reply_text="Switching!")])
    app1, tms1 = _make_app(llm1)
    async with httpx.AsyncClient(transport=ASGITransport(app=app1), base_url="http://test") as http:
        cid1 = (await http.post("/api/eval/conversations", json={"awb": awb1, "tms_api_key": API_KEY})).json()["conversation_id"]
        m1 = (await http.post(f"/api/eval/conversations/{cid1}/messages", json={"text": "switch to prepaid"})).json()["messages"][0]["text"]
        assert "already prepaid" in m1.lower()
    async with db_session_factory() as session:
        from app.db.repository import get_conversation

        conv1 = await get_conversation(session, cid1)
        assert conv1 is not None
        assert conv1.pending_action is None
    await tms1.aclose()

    # 2. policy_disallowed_action sets conv.status == "needs_human" and writes ESCALATED timeline event
    awb2 = "DLVPOLESC1"
    _mock_ndr_and_shipment(awb2, brand="DemoStrictBrand", reason_code="ADDRESS_ISSUE")
    llm2 = FakeLlmClient([AgentTurnOutput(intent="address_update", detected_language="en", reply_text="Updating!")])
    app2, tms2 = _make_app(llm2)
    async with httpx.AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as http:
        cid2 = (await http.post("/api/eval/conversations", json={"awb": awb2, "tms_api_key": API_KEY})).json()["conversation_id"]
        await http.post(f"/api/eval/conversations/{cid2}/messages", json={"text": "Change my address please"})
    async with db_session_factory() as session:
        from app.db.repository import get_conversation

        conv2 = await get_conversation(session, cid2)
        assert conv2 is not None
        assert conv2.status == "needs_human"
        assert conv2.needs_human is True
        tl = await list_timeline_events(session, awb2)
        esc = [e for e in tl if e.event_type == "ESCALATED"]
        assert len(esc) == 1
        assert esc[0].detail_json == {"reason": "policy_disallowed_action"}
    await tms2.aclose()


# ===========================================================================
# 7. v1.1.2 Tuning Pass Tests (extract_unique_slot, 2-sided UNPARSED_ADDR, Recovery)
# ===========================================================================


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("I am free tomorrow", None),
        ("I am free tomorrow evening", "evening"),
        ("Deliver at 2 pm", "afternoon"),
        ("Deliver at 6:30 pm", "evening"),
        ("10 am works", "morning"),
        ("morning or evening", None),
    ],
)
def test_v112_extract_unique_slot(text, expected):
    from app.agent.validators import extract_unique_slot

    assert extract_unique_slot(text) == expected


@pytest.mark.parametrize(
    "msg",
    [
        "Shanti Niketan, Koramangala",
        "402, Greenwood",
        "12/B, Indiranagar",
        "Deliver tomorrow to Shanti Niketan, Koramangala",
        "New address: Sai Krupa, Baner",
    ],
)
def test_v112_unparsed_addr_must_mask(msg):
    vault = init_pii_vault("Riya Verma", "9876543210", "Old House")
    res = parse_and_mask_turn(msg, vault, awaiting_address=True)
    assert res.had_unparsed_address is True, f"Expected mask for {msg!r}, got {res!r}"
    assert res.masked_text == "[UNPARSED_ADDR]"


@pytest.mark.parametrize(
    "msg",
    [
        "Sorry, I am busy today",
        "I ordered 2 items, not 1",
        "Call me after 5 pm, please",
        "Wait, it is ₹249 right?",
        "28th evening",
        "இந்த ஆர்டர் எனக்கு வேண்டாம், ரத்து செய்து விடுங்கள்",
        "No problem, go ahead",
    ],
)
def test_v112_unparsed_addr_must_not_mask(msg):
    vault = init_pii_vault("Riya Verma", "9876543210", "Old House")
    res = parse_and_mask_turn(msg, vault, awaiting_address=True)
    assert res.had_unparsed_address is False, f"Unexpected mask for {msg!r}: {res!r}"
    assert res.masked_text != "[UNPARSED_ADDR]"


@pytest.mark.asyncio
@respx.mock
async def test_v112_unparsed_addr_deterministic_clarify_then_recover(db_session_factory):
    awb = "DLVV112REC"
    _mock_ndr_and_shipment(awb, reason_code="ADDRESS_ISSUE", orig_city="Bengaluru", orig_pincode="560001")
    pin_route = respx.get(f"{TMS_BASE}/v1/pincodes/560034").mock(
        return_value=httpx.Response(200, json={"pincode": "560034", "valid": True, "serviceable": True})
    )
    addr_route = respx.post(f"{TMS_BASE}/v1/shipments/{awb}/address").mock(
        return_value=httpx.Response(200, json={"awb": awb, "status": "NDR"})
    )
    llm = FakeLlmClient(
        [
            AgentTurnOutput(intent="address_update", detected_language="en", reply_text="Confirm?"),
        ]
    )
    app, tms = _make_app(llm)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        cid = (await http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": API_KEY})).json()["conversation_id"]
        # Turn 1: unparsed address -> 0 LLM calls, 0 TMS writes, clear prompt, no ,,. artifacts
        m1 = (await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Shanti Niketan, Koramangala"})).json()["messages"][0]["text"]
        assert "House/Flat" in m1
        assert "6-digit pincode" in m1
        assert ",," not in m1
        assert len(llm.calls) == 0
        assert pin_route.call_count == 0
        assert addr_route.call_count == 0

        # Turn 2: valid full address + serviceable pincode -> stages address_update cleanly
        m2 = (await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Flat 402, Shanti Niketan, near Sony World, pin 560034"})).json()["messages"][0]["text"]
        assert "Flat 402, Shanti Niketan" in m2
        assert "560034" in m2
        assert "confirm" in m2.lower()
        assert pin_route.call_count == 1
        assert addr_route.call_count == 0
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_soft_reengagement_no_reply_after_reminder_and_no_reescalate(db_session_factory):
    from datetime import timedelta

    from app.db.models import utcnow
    from app.db.repository import get_conversation
    from app.services.reminders import sweep_no_reply_conversations

    awb = "DLVREENG01"
    _mock_ndr_and_shipment(awb, reason_code="CUSTOMER_NOT_REACHABLE")
    llm = FakeLlmClient(
        [
            AgentTurnOutput(
                intent="reattempt",
                detected_language="en",
                day_offset=1,
                slot="evening",
                reply_text="Confirm tomorrow evening?",
            ),
        ]
    )
    app, tms = _make_app(llm)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        cid = (await http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": API_KEY})).json()["conversation_id"]
        async with db_session_factory() as session:
            conv = await get_conversation(session, cid)
            assert conv is not None
            conv.status = "needs_human"
            conv.needs_human = True
            conv.outcome_action = "no_reply"
            conv.escalation_reason = "no_reply_after_reminder"
            conv.reminder_sent_at = utcnow() - timedelta(hours=2)
            conv.agent_state = {**(conv.agent_state or {}), "phase": "ESCALATED", "needs_human": True}
            await session.commit()

        # Customer finally replies -> wakes up, clears escalation, stages reattempt on SAME turn.
        m1 = (await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Deliver tomorrow evening"})).json()["messages"][0]["text"]
        assert "evening" in m1.lower()
        assert "confirm" in m1.lower()

    async with db_session_factory() as session:
        conv = await get_conversation(session, cid)
        assert conv is not None
        assert conv.status == "awaiting_confirm"
        assert conv.needs_human is False
        assert conv.escalation_reason is None
        assert conv.outcome_action is None
        assert conv.pending_action == "reattempt"
        assert conv.agent_state["phase"] == "AWAITING_CONFIRMATION"
        assert conv.agent_state["needs_human"] is False
        tl = await list_timeline_events(session, awb)
        reeng = [e for e in tl if e.event_type == "CUSTOMER_REENGAGED"]
        assert len(reeng) == 1
        assert reeng[0].detail_json == {"previous_escalation_reason": "no_reply_after_reminder"}
        # Even if last_agent_msg_at advances past last_customer_msg_at, sweep must NOT re-escalate.
        conv.last_agent_msg_at = utcnow() + timedelta(seconds=10)
        await session.commit()

    summary = await sweep_no_reply_conversations(
        db_session_factory,
        reminder_delay_seconds=0,
        escalation_delay_seconds=0,
    )
    assert summary["escalated"] == 0
    assert summary["reminders_sent"] == 0
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_hard_escalation_stays_locked_after_soft_reengagement_change(db_session_factory):
    awb = "DLVHARDLCK"
    _mock_ndr_and_shipment(awb, reason_code="ADDRESS_ISSUE", orig_city="Mumbai", orig_pincode="400013")
    respx.get(f"{TMS_BASE}/v1/pincodes/411057").mock(
        return_value=httpx.Response(200, json={"pincode": "411057", "valid": True, "serviceable": True})
    )
    llm = FakeLlmClient([])
    app, tms = _make_app(llm)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        cid = (await http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": API_KEY})).json()["conversation_id"]
        await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "402 Sai Residency, near D-Mart, pin 411057"})
        m_follow = (await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Deliver tomorrow evening"})).json()["messages"][0]["text"]
        assert "already escalated" in m_follow.lower()
        assert len(llm.calls) == 0
    await tms.aclose()


# ===========================================================================
# 8. v1.1.3-pilot Hardening Tests (Live 12-Case QA Findings)
# ===========================================================================


def test_v113_tc07_complaint_not_swallowed_as_leading_house():
    vault = init_pii_vault("Aarav", "9876543210", "10, MG Road")
    msg = "3 din late hai parcel, 150 rs kam karo ya delivery charge hatao warna nahi lunga"
    res = parse_and_mask_turn(msg, vault, awaiting_address=False)
    assert res.line1 is None
    assert res.extracted_any is False
    assert "[ADDR_LINE1]" not in res.masked_text


def test_v113_tc02_embedded_pincode_and_address_changed_anchor():
    # Shift + Bangalore embedded pincode
    v1 = init_pii_vault("Aarav", "9876543210", "10, MG Road")
    r1 = parse_and_mask_turn(
        "sorry main shift ho gaya hu, ab Bangalore 560034 pe bhej do, extra 50 rs le lena",
        v1,
        awaiting_address=False,
    )
    assert r1.pincode == "560034"
    assert r1.extracted_any is True

    # "my address changed" + Wing B + landmark + embedded pincode + raw phone
    v2 = init_pii_vault("Aarav", "9876543210", "10, MG Road")
    r2 = parse_and_mask_turn(
        "my address changed Gokuldham Wing B near Raju Chai Tapri 400012, call 9876543210",
        v2,
        awaiting_address=False,
    )
    assert r2.pincode == "400012"
    assert r2.line1 == "Gokuldham Wing B"
    assert r2.landmark == "near Raju Chai Tapri"
    assert "9876543210" not in r2.masked_text


@pytest.mark.asyncio
@respx.mock
async def test_v113_tc05_deterministic_sunday_and_today_rejection(db_session_factory):
    from datetime import UTC, datetime

    awb = "DLVSUN113"
    _mock_ndr_and_shipment(awb, reason_code="CUSTOMER_NOT_REACHABLE")
    sunday_now = lambda: datetime(2026, 12, 27, 6, 0, tzinfo=UTC)  # 11:30 IST Sunday Dec 27
    llm = FakeLlmClient(
        [
            AgentTurnOutput(
                intent="reattempt",
                detected_language="hinglish",
                day_offset=1,
                slot="morning",
                reply_text="Confirm Monday?",
            )
        ]
    )
    app, tms = _make_app(llm)
    app.state.orchestrator._now_fn = sunday_now

    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        cid = (await http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": API_KEY})).json()["conversation_id"]
        m1 = (await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "sunday ko karo ghar pe"})).json()["messages"][0]["text"]
        assert "2026-12-28" in m1
        assert len(llm.calls) == 0

        m2 = (await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "27 th ko bhejo"})).json()["messages"][0]["text"]
        assert "2026-12-28" in m2
        assert len(llm.calls) == 0

        # Valid alternate day ("Monday") MUST pass through to LLM (not falsely rejected).
        m3 = (await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "arey office band hai aaj Sunday, Monday subah bhej do"})).json()["messages"][0]["text"]
        assert len(llm.calls) == 1
        assert "2026-12-28" in m3
    await tms.aclose()


def test_v113_tc10_size_and_open_box_guard():
    from app.safety.output_guard import enforce_no_promise

    _, b1 = enforce_no_promise("Your size change request has been updated.", "en")
    assert b1 is True
    _, b2 = enforce_no_promise("Size badal denge aur open box delivery milega.", "hinglish")
    assert b2 is True
    _, ok1 = enforce_no_promise("I cannot change the size or offer open box delivery.", "en")
    assert ok1 is False


@pytest.mark.asyncio
@respx.mock
async def test_v113_phantom_confirm_blocked_and_clean_rehydrate_fallback(db_session_factory):
    from app.safety.pii_guard import rehydrate_text

    # Empty vault placeholder rehydration yields generic nouns (no "jaise, aur," collapse).
    hydrated = rehydrate_text("Share details jaise [ADDR_LINE1], [LANDMARK] aur [PINCODE].", {})
    assert "house/flat number" in hydrated
    assert "nearby landmark" in hydrated
    assert "6-digit pincode" in hydrated
    assert "jaise, aur," not in hydrated

    awb = "DLVPHANT1"
    _mock_ndr_and_shipment(awb, reason_code="CUSTOMER_NOT_REACHABLE")
    llm = FakeLlmClient(
        [
            AgentTurnOutput(
                intent="clarify",
                detected_language="hinglish",
                reply_text="Details bilkul sahi hain, confirm karne ke liye haan ya na likhein.",
            )
        ]
    )
    app, tms = _make_app(llm)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        cid = (await http.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": API_KEY})).json()["conversation_id"]
        m1 = (await http.post(f"/api/eval/conversations/{cid}/messages", json={"text": "haan batao"})).json()["messages"][0]["text"]
        assert "details bilkul sahi hain" not in m1.lower()
        assert "haan ya na" not in m1.lower()
    async with db_session_factory() as session:
        tl = await list_timeline_events(session, awb)
        assert any(e.event_type == "PHANTOM_CONFIRM_GUARD_BLOCKED" for e in tl)
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_v113_tc12_polite_human_request_vs_abuse(db_session_factory):
    # Polite human request -> needs_human + customer_requested_agent (NOT closed_abusive)
    awb1 = "DLVHUMREQ"
    _mock_ndr_and_shipment(awb1, reason_code="CUSTOMER_NOT_REACHABLE")
    llm1 = FakeLlmClient(
        [AgentTurnOutput(intent="close_politely", detected_language="hinglish", reply_text="Connecting you to ops.")]
    )
    app1, tms1 = _make_app(llm1)
    async with httpx.AsyncClient(transport=ASGITransport(app=app1), base_url="http://test") as http:
        cid1 = (await http.post("/api/eval/conversations", json={"awb": awb1, "tms_api_key": API_KEY})).json()["conversation_id"]
        await http.post(f"/api/eval/conversations/{cid1}/messages", json={"text": "mujhe agent se baat karna hai"})
    async with db_session_factory() as session:
        from app.db.repository import get_conversation

        c1 = await get_conversation(session, cid1)
        assert c1 is not None
        assert c1.status == "needs_human"
        assert c1.needs_human is True
        assert c1.escalation_reason == "customer_requested_agent"
        tl1 = await list_timeline_events(session, awb1)
        assert any(e.event_type == "ESCALATED_HUMAN_REQUEST" for e in tl1)
    await tms1.aclose()

    # Genuine abuse -> still closed_abusive + abusive_customer
    awb2 = "DLVABUSE1"
    _mock_ndr_and_shipment(awb2, reason_code="CUSTOMER_NOT_REACHABLE")
    llm2 = FakeLlmClient(
        [AgentTurnOutput(intent="close_politely", detected_language="en", reply_text="Closing this chat.")]
    )
    app2, tms2 = _make_app(llm2)
    async with httpx.AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as http:
        cid2 = (await http.post("/api/eval/conversations", json={"awb": awb2, "tms_api_key": API_KEY})).json()["conversation_id"]
        await http.post(f"/api/eval/conversations/{cid2}/messages", json={"text": "You useless idiots, stop wasting my time"})
    async with db_session_factory() as session:
        from app.db.repository import get_conversation

        c2 = await get_conversation(session, cid2)
        assert c2 is not None
        assert c2.status == "closed_abusive"
        assert c2.escalation_reason == "abusive_customer"
    await tms2.aclose()


def test_v113_cod_watchman_handover_nudge():
    from app.agent.state_framer import render_state_block

    block = render_state_block(
        "STAGED_REATTEMPT",
        language="en",
        tone="friendly",
        brand="boAt",
        item_summary="Earbuds",
        cod_amount=1499,
        pending_payload={"date": "2026-12-28", "slot": "morning", "note": "leave with watchman"},
        is_cod=True,
    )
    assert "₹1499" in block
    assert "upi" in block.lower()



