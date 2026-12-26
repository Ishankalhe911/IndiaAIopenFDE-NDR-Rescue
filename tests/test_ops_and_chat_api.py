from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from httpx import ASGITransport

from app.agent.orchestrator import ConversationOrchestrator
from app.agent.schemas import AgentTurnOutput, LlmTurnResult
from app.db.repository import get_conversation, get_shipment
from app.main import create_app
from app.settings import Settings
from app.tms.client import TmsClient
from app.tms.rate_limiter import PerKeyRateLimiter

TMS_BASE = "https://tms.example.test"
API_KEY = "tms_ops_test_key"
FRIDAY_IST = datetime(2026, 12, 25, 4, 30, tzinfo=UTC)


class FakeLlmClient:
    def __init__(self, outputs: list[AgentTurnOutput] | None = None) -> None:
        self._outputs = list(outputs or [])
        self.calls: int = 0

    async def generate_turn(self, *, system_prompt: str, user_prompt: str) -> LlmTurnResult:
        self.calls += 1
        if self._outputs:
            return LlmTurnResult(output=self._outputs.pop(0), tokens_in=110, tokens_out=30, cost_inr=0.009)
        return LlmTurnResult(
            output=AgentTurnOutput(
                intent="clarify",
                detected_language="en",
                reply_text="Please share your preferred date and slot.",
            ),
            tokens_in=100,
            tokens_out=25,
            cost_inr=0.008,
        )


def _sample_ndr(awb: str, *, brand: str = "Wakefit", reason: str = "CUSTOMER_NOT_REACHABLE") -> dict:
    return {
        "ndr_id": f"NDR-{awb}",
        "awb": awb,
        "brand": brand,
        "reason_code": reason,
        "courier_remark": "Phone switched off, no answer at door",
        "attempt_no": 2,
        "attempted_at": "2026-12-24T10:00:00Z",
        "payment_mode": "COD",
        "cod_amount": 899,
        "customer": {
            "name": "Riya Verma",
            "phone": "9811122233",
            "preferred_language": "en",
        },
        "address": {
            "line1": "Flat 99, Secret Lane",
            "city": "Pune",
            "pincode": "411001",
        },
        "items": [{"sku": "SKU1", "name": "Pillow", "qty": 1}],
        "status": "open",
    }


def _mock_tms_reads(awb: str, *, brand: str = "Wakefit", reason: str = "CUSTOMER_NOT_REACHABLE") -> None:
    ndr = _sample_ndr(awb, brand=brand, reason=reason)
    respx.get(f"{TMS_BASE}/v1/ndr", params={"awb": awb}).mock(
        return_value=httpx.Response(200, json={"data": [ndr], "page": 1, "per_page": 1, "total": 1, "next_page": None})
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
                "address": {"line1": "Flat 99, Secret Lane", "city": "Pune", "pincode": "411001"},
                "next_attempt": None,
                "opted_out": False,
                "timeline": [],
            },
        )
    )


def _make_app(llm: FakeLlmClient | None = None):
    settings = Settings(
        tms_base_url=TMS_BASE,
        tms_default_api_key=API_KEY,
        enable_eval_hooks=True,
        enable_background_workers=False,
        reminder_delay_seconds=0,
        escalation_delay_seconds=0,
    )
    tms = TmsClient(TMS_BASE, PerKeyRateLimiter(), max_retries=1)
    resolved_llm = llm or FakeLlmClient()
    app = create_app(tms_client=tms, llm_client=resolved_llm, settings=settings)
    app.state.orchestrator = ConversationOrchestrator(
        tms_client=tms,
        llm_client=resolved_llm,
        settings=settings,
        now_fn=lambda: FRIDAY_IST,
    )
    return app, tms, resolved_llm


@pytest.mark.asyncio
@respx.mock
async def test_webhook_ingestion_and_duplicate_dedupe(db_session_factory):
    awb = "DLVWH01"
    _mock_tms_reads(awb)
    app, tms, _ = _make_app()
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        r1 = await http.post("/webhooks/tms", json={"event": "ndr.created", "data": _sample_ndr(awb)})
        assert r1.status_code == 200
        body1 = r1.json()
        assert body1["status"] == "ingested"
        assert body1["awb"] == awb
        assert body1["conversation_id"]

        # Duplicate webhook delivery must NOT create a second conversation
        r2 = await http.post("/webhooks/tms", json=_sample_ndr(awb))
        assert r2.status_code == 200
        assert r2.json()["status"] == "duplicate"
        assert r2.json()["awb"] == awb

        q = await http.get("/api/ops/conversations")
        assert len(q.json()) == 1
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_chat_sandbox_get_and_post_messages(db_session_factory):
    awb = "DLVSB01"
    respx.post(f"{TMS_BASE}/v1/sandbox/ndr").mock(
        return_value=httpx.Response(201, json=_sample_ndr(awb))
    )
    _mock_tms_reads(awb)
    llm = FakeLlmClient(
        [
            AgentTurnOutput(
                intent="reattempt",
                detected_language="en",
                day_offset=1,
                slot="morning",
                reply_text="Confirm delivery on 2026-12-26 morning?",
            )
        ]
    )
    app, tms, _ = _make_app(llm)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        sb = await http.post(
            "/api/chat/sandbox",
            json={"reason_code": "unreachable", "language": "en", "customer_name": "Riya Verma"},
        )
        assert sb.status_code == 200
        cid = sb.json()["conversation_id"]
        assert sb.json()["chat_url"] == f"/chat/{cid}"

        state = await http.get(f"/api/chat/{cid}")
        assert state.status_code == 200
        assert state.json()["awb"] == awb
        assert len(state.json()["messages"]) == 1

        turn = await http.post(f"/api/chat/{cid}/messages", json={"text": "Tomorrow morning"})
        assert turn.status_code == 200
        assert turn.json()["status"] == "awaiting_confirm"
        assert "2026-12-26" in turn.json()["messages"][0]["text"]
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_ops_queue_filters_metrics_detail_and_zero_raw_pii(db_session_factory):
    _mock_tms_reads("DLVOP1", brand="Wakefit", reason="CUSTOMER_NOT_REACHABLE")
    _mock_tms_reads("DLVOP2", brand="boAt", reason="ADDRESS_ISSUE")
    app, tms, _ = _make_app()
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        r1 = await http.post("/webhooks/tms", json=_sample_ndr("DLVOP1", brand="Wakefit"))
        r2 = await http.post("/webhooks/tms", json=_sample_ndr("DLVOP2", brand="boAt", reason="ADDRESS_ISSUE"))
        cid1 = r1.json()["conversation_id"]
        assert r2.status_code == 200

        all_rows = await http.get("/api/ops/conversations")
        assert len(all_rows.json()) == 2
        dump = json.dumps(all_rows.json())
        assert "9811122233" not in dump
        assert "Flat 99, Secret Lane" not in dump
        assert "Riya Verma" not in dump

        by_brand = await http.get("/api/ops/conversations", params={"brand": "boAt"})
        assert [r["awb"] for r in by_brand.json()] == ["DLVOP2"]

        by_search = await http.get("/api/ops/conversations", params={"search": "DLVOP1"})
        assert [r["awb"] for r in by_search.json()] == ["DLVOP1"]

        detail = await http.get(f"/api/ops/conversations/{cid1}")
        assert detail.status_code == 200
        assert detail.json()["brand_policy"]["display_name"] == "Wakefit"
        assert [e["event_type"] for e in detail.json()["timeline_events"]] == [
            "NDR_INGESTED",
            "OUTBOUND_SENT",
        ]

        metrics = await http.get("/api/ops/metrics")
        assert metrics.status_code == 200
        assert metrics.json()["total_conversations"] == 2
        assert metrics.json()["cost_cap_inr"] == 10.0
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_takeover_and_ops_reply_visible_in_customer_chat(db_session_factory):
    awb = "DLVTO01"
    _mock_tms_reads(awb)
    llm = FakeLlmClient()
    app, tms, _ = _make_app(llm)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        cid = (await http.post("/webhooks/tms", json=_sample_ndr(awb))).json()["conversation_id"]

        to = await http.post(f"/api/ops/conversations/{cid}/takeover", json={"takeover": True})
        assert to.status_code == 200
        assert to.json()["human_takeover"] is True

        # Customer message during takeover must pause AI (0 LLM calls)
        cm = await http.post(f"/api/chat/{cid}/messages", json={"text": "Is anyone there?"})
        assert cm.status_code == 200
        assert cm.json()["messages"] == []
        assert llm.calls == 0

        rep = await http.post(
            f"/api/ops/conversations/{cid}/reply",
            json={"text": "Hi, Fatima from ops here. I am checking your order now."},
        )
        assert rep.status_code == 200
        assert rep.json()["sender"] == "ops"

        chat = await http.get(f"/api/chat/{cid}")
        assert any(m["sender"] == "ops" and "Fatima" in m["text"] for m in chat.json()["messages"])
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_manual_ops_resolve_updates_tms_shipment_and_timeline(db_session_factory):
    awb = "DLVRES01"
    _mock_tms_reads(awb)
    reatt_route = respx.post(f"{TMS_BASE}/v1/shipments/{awb}/reattempt").mock(
        return_value=httpx.Response(
            200,
            json={
                "awb": awb,
                "status": "REATTEMPT_SCHEDULED",
                "next_attempt": {"date": "2026-12-26", "slot": "afternoon"},
            },
        )
    )
    app, tms, _ = _make_app()
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        cid = (await http.post("/webhooks/tms", json=_sample_ndr(awb))).json()["conversation_id"]
        res = await http.post(
            f"/api/ops/conversations/{cid}/resolve",
            json={"action": "reattempt", "date": "2026-12-26", "slot": "afternoon", "note": "guard"},
        )
        assert res.status_code == 200
        assert res.json()["status"] == "resolved"
        assert res.json()["rescued"] is True
        assert reatt_route.call_count == 1

        detail = await http.get(f"/api/ops/conversations/{cid}")
        ev_types = [e["event_type"] for e in detail.json()["timeline_events"]]
        assert "TMS_WRITE_OK" in ev_types
        assert "MANUAL_OPS_RESOLVE" in ev_types

    async with db_session_factory() as session:
        ship = await get_shipment(session, awb)
        conv = await get_conversation(session, cid)
        assert ship is not None and ship.tms_status == "REATTEMPT_SCHEDULED"
        assert conv is not None and conv.status == "resolved" and conv.needs_human is False
    await tms.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_ops_sweep_reminders_endpoint(db_session_factory):
    awb = "DLVSWEEP01"
    _mock_tms_reads(awb)
    app, tms, _ = _make_app()
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        cid = (await http.post("/webhooks/tms", json=_sample_ndr(awb))).json()["conversation_id"]

        # Backdate last_agent_msg_at so sweep triggers reminder immediately even with real utcnow
        async with db_session_factory() as session:
            conv = await get_conversation(session, cid)
            assert conv is not None
            conv.last_agent_msg_at = datetime.now(UTC) - timedelta(hours=2)
            await session.commit()

        s1 = await http.post(
            "/api/ops/sweep-reminders",
            json={"reminder_delay_seconds": 0, "escalation_delay_seconds": 0},
        )
        assert s1.status_code == 200
        assert s1.json()["reminders_sent"] == 1

        s2 = await http.post(
            "/api/ops/sweep-reminders",
            json={"reminder_delay_seconds": 0, "escalation_delay_seconds": 0},
        )
        assert s2.status_code == 200
        assert s2.json()["escalated"] == 1
        assert s2.json()["voice_calls_triggered"] == 1
    await tms.aclose()
