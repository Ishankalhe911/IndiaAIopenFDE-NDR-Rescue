from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest
import respx
from sqlalchemy import select

from app.db.models import TmsWrite
from app.db.repository import get_shipment, list_timeline_events, upsert_shipment_if_new
from app.tms.client import TmsClient
from app.tms.rate_limiter import PerKeyRateLimiter
from app.tms.schemas import TmsTransientError, TmsValidationError

BASE_URL = "https://tms.example.test"


async def _seed_shipment(session_factory, awb: str, api_key: str = "tms_key_idem") -> None:
    async with session_factory() as session:
        await upsert_shipment_if_new(
            session,
            awb=awb,
            ndr_id=f"NDR-{awb}",
            tms_api_key=api_key,
            brand="Wakefit",
            reason_code="ADDRESS_ISSUE",
            courier_remark=None,
            attempt_no=2,
            attempted_at="2026-12-22T03:55:03.319Z",
            payment_mode="COD",
            cod_amount=399,
            items=[{"sku": "SKU8413", "name": "Kurta", "qty": 1}],
            orig_city="Mumbai",
            orig_pincode="400013",
            preferred_language="en",
            customer_masked_label="K*** S*** (******1521)",
        )
        await session.commit()


@pytest.mark.asyncio
@respx.mock
async def test_three_500s_then_succeeds_with_same_idempotency_key(db_session_factory):
    awb = "DLV500OK01"
    api_key = "tms_key_500"
    await _seed_shipment(db_session_factory, awb, api_key)

    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    limiter = PerKeyRateLimiter(sleep_fn=fake_sleep)
    route = respx.post(f"{BASE_URL}/v1/shipments/{awb}/reattempt").mock(
        side_effect=[
            httpx.Response(500, json={"error": {"code": "INTERNAL", "message": "err1"}}),
            httpx.Response(500, json={"error": {"code": "INTERNAL", "message": "err2"}}),
            httpx.Response(500, json={"error": {"code": "INTERNAL", "message": "err3"}}),
            httpx.Response(
                200,
                json={
                    "awb": awb,
                    "status": "REATTEMPT_SCHEDULED",
                    "next_attempt": {"date": "2026-12-26", "slot": "afternoon"},
                    "payment_mode": "COD",
                    "opted_out": False,
                },
            ),
        ]
    )

    async with TmsClient(BASE_URL, limiter, sleep_fn=fake_sleep) as client, db_session_factory() as session:
        result = await client.schedule_reattempt(
            session, api_key, awb, "2026-12-26", "afternoon", note="leave at gate"
        )

    assert result["status"] == "REATTEMPT_SCHEDULED"
    assert route.call_count == 4
    assert len(sleeps) == 3

    idem_keys = [req.headers["Idempotency-Key"] for req, _ in route.calls]
    assert len(set(idem_keys)) == 1

    async with db_session_factory() as session:
        tl = await list_timeline_events(session, awb)
        assert [e.event_type for e in tl] == ["TMS_WRITE_OK"]
        assert tl[0].detail_json["attempts"] == 4


@pytest.mark.asyncio
@respx.mock
async def test_read_timeout_retries_with_same_key_and_records_single_ok(db_session_factory):
    awb = "DLVTIMEOUT01"
    api_key = "tms_key_to"
    await _seed_shipment(db_session_factory, awb, api_key)

    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    limiter = PerKeyRateLimiter(sleep_fn=fake_sleep)
    route = respx.post(f"{BASE_URL}/v1/shipments/{awb}/reattempt").mock(
        side_effect=[
            httpx.ReadTimeout("dropped after TMS commit"),
            httpx.Response(
                200,
                json={
                    "awb": awb,
                    "status": "REATTEMPT_SCHEDULED",
                    "next_attempt": {"date": "2026-12-26", "slot": "morning"},
                },
            ),
        ]
    )

    async with TmsClient(BASE_URL, limiter, sleep_fn=fake_sleep) as client, db_session_factory() as session:
        res = await client.schedule_reattempt(session, api_key, awb, "2026-12-26", "morning")

    assert res["status"] == "REATTEMPT_SCHEDULED"
    assert route.call_count == 2
    idem_keys = [req.headers["Idempotency-Key"] for req, _ in route.calls]
    assert len(set(idem_keys)) == 1

    async with db_session_factory() as session:
        tl = await list_timeline_events(session, awb)
        assert [e.event_type for e in tl] == ["TMS_WRITE_OK"]


@pytest.mark.asyncio
@respx.mock
async def test_concurrent_schedule_reattempt_makes_strictly_one_post(db_session_factory):
    awb = "DLVCONC01"
    api_key = "tms_key_conc"
    await _seed_shipment(db_session_factory, awb, api_key)

    limiter = PerKeyRateLimiter()
    expected = {
        "awb": awb,
        "status": "REATTEMPT_SCHEDULED",
        "next_attempt": {"date": "2026-12-26", "slot": "evening"},
    }

    async def slow_ok(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.08)
        return httpx.Response(200, json=expected)

    route = respx.post(f"{BASE_URL}/v1/shipments/{awb}/reattempt").mock(side_effect=slow_ok)

    async def call_once():
        async with db_session_factory() as session:
            return await client.schedule_reattempt(session, api_key, awb, "2026-12-26", "evening")

    async with TmsClient(BASE_URL, limiter) as client:
        res_a, res_b = await asyncio.gather(call_once(), call_once())

    assert route.call_count == 1
    assert res_a == expected
    assert res_b == expected

    async with db_session_factory() as session:
        tl = await list_timeline_events(session, awb)
        assert [e.event_type for e in tl] == ["TMS_WRITE_OK"]


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("err_code", ["SUNDAY", "BAD_DATE", "BAD_SLOT", "NOT_SERVICEABLE"])
async def test_422_zero_retries_and_subsequent_write_uses_v2(db_session_factory, err_code):
    awb = f"DLV422{err_code[:6]}"
    api_key = "tms_key_422"
    await _seed_shipment(db_session_factory, awb, api_key)

    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    limiter = PerKeyRateLimiter(sleep_fn=fake_sleep)
    route = respx.post(f"{BASE_URL}/v1/shipments/{awb}/reattempt").mock(
        side_effect=[
            httpx.Response(
                422,
                json={"error": {"code": err_code, "message": f"rejected: {err_code}"}},
            ),
            httpx.Response(
                200,
                json={
                    "awb": awb,
                    "status": "REATTEMPT_SCHEDULED",
                    "next_attempt": {"date": "2026-12-26", "slot": "morning"},
                },
            ),
        ]
    )

    async with TmsClient(BASE_URL, limiter, sleep_fn=fake_sleep) as client:
        async with db_session_factory() as session:
            with pytest.raises(TmsValidationError) as exc_info:
                await client.schedule_reattempt(session, api_key, awb, "2026-12-27", "bad")
            assert exc_info.value.status_code == 422
            assert exc_info.value.code == err_code

        assert route.call_count == 1
        assert sleeps == []

        async with db_session_factory() as session:
            ok = await client.schedule_reattempt(session, api_key, awb, "2026-12-26", "morning")
            assert ok["status"] == "REATTEMPT_SCHEDULED"

    assert route.call_count == 2
    key_v1 = route.calls[0].request.headers["Idempotency-Key"]
    key_v2 = route.calls[1].request.headers["Idempotency-Key"]
    assert not key_v1.endswith(":v2")
    assert key_v2 == f"{key_v1}:v2"

    async with db_session_factory() as session:
        tl = await list_timeline_events(session, awb)
        assert [e.event_type for e in tl] == ["TMS_WRITE_4XX", "TMS_WRITE_OK"]
        assert tl[0].detail_json["error_code"] == err_code


@pytest.mark.asyncio
@respx.mock
async def test_closure_matrix_across_all_five_write_endpoints(db_session_factory):
    api_key = "tms_key_matrix"
    for awb in ("DLVMATRIX1", "DLVMATRIX2", "DLVMATRIX3", "DLVMATRIX4", "DLVMATRIX5"):
        await _seed_shipment(db_session_factory, awb, api_key)

    limiter = PerKeyRateLimiter()
    respx.post(f"{BASE_URL}/v1/shipments/DLVMATRIX1/reattempt").mock(
        return_value=httpx.Response(
            200,
            json={
                "awb": "DLVMATRIX1",
                "status": "REATTEMPT_SCHEDULED",
                "next_attempt": {"date": "2026-12-26", "slot": "morning"},
            },
        )
    )
    respx.post(f"{BASE_URL}/v1/shipments/DLVMATRIX2/rto").mock(
        return_value=httpx.Response(200, json={"awb": "DLVMATRIX2", "status": "RTO_CONFIRMED"})
    )
    respx.post(f"{BASE_URL}/v1/shipments/DLVMATRIX3/address").mock(
        return_value=httpx.Response(
            200,
            json={
                "awb": "DLVMATRIX3",
                "status": "NDR",
                "address": {"line1": "Flat 9", "city": "Bengaluru", "pincode": "560076"},
            },
        )
    )
    respx.post(f"{BASE_URL}/v1/shipments/DLVMATRIX4/payment-mode").mock(
        return_value=httpx.Response(
            200,
            json={
                "awb": "DLVMATRIX4",
                "status": "NDR",
                "payment_mode": "PREPAID_PENDING",
                "payment_link": "https://pay.dellivery.example/DLVMATRIX4",
            },
        )
    )
    respx.post(f"{BASE_URL}/v1/shipments/DLVMATRIX5/opt-out").mock(
        return_value=httpx.Response(
            200, json={"awb": "DLVMATRIX5", "status": "NDR", "opted_out": True}
        )
    )

    async with TmsClient(BASE_URL, limiter) as client:
        async with db_session_factory() as session:
            await client.schedule_reattempt(session, api_key, "DLVMATRIX1", "2026-12-26", "morning")
        async with db_session_factory() as session:
            await client.confirm_rto(session, api_key, "DLVMATRIX2", "customer_refused")
        async with db_session_factory() as session:
            await client.update_address(
                session,
                api_key,
                "DLVMATRIX3",
                "Flat 9, Secret Towers",
                "Behind Secret Temple",
                "Bengaluru",
                "560076",
            )
        async with db_session_factory() as session:
            await client.switch_to_prepaid(session, api_key, "DLVMATRIX4")
        async with db_session_factory() as session:
            await client.opt_out(session, api_key, "DLVMATRIX5")

    async with db_session_factory() as session:
        s1 = await get_shipment(session, "DLVMATRIX1")
        s2 = await get_shipment(session, "DLVMATRIX2")
        s3 = await get_shipment(session, "DLVMATRIX3")
        s4 = await get_shipment(session, "DLVMATRIX4")
        s5 = await get_shipment(session, "DLVMATRIX5")

        assert s1 is not None and s1.tms_status == "REATTEMPT_SCHEDULED" and s1.ndr_status == "closed"
        assert s1.next_attempt_json == {"date": "2026-12-26", "slot": "morning"}
        assert s2 is not None and s2.tms_status == "RTO_CONFIRMED" and s2.ndr_status == "closed"
        assert s3 is not None and s3.ndr_status == "open" and s3.current_city == "Bengaluru" and s3.current_pincode == "560076"
        assert s4 is not None and s4.ndr_status == "open" and s4.payment_mode == "PREPAID_PENDING"
        assert s4.payment_link == "https://pay.dellivery.example/DLVMATRIX4"
        assert s5 is not None and s5.ndr_status == "open" and s5.opted_out is True


@pytest.mark.asyncio
@respx.mock
async def test_update_address_never_leaks_pii_to_timeline_or_logs(db_session_factory, caplog):
    awb = "DLVPII01"
    api_key = "tms_key_pii_secret"
    secret_line1 = "Flat 402, Lotus Residency, MG Road"
    secret_landmark = "Opposite Golden Peacock Bakery"
    await _seed_shipment(db_session_factory, awb, api_key)

    respx.post(f"{BASE_URL}/v1/shipments/{awb}/address").mock(
        return_value=httpx.Response(
            200,
            json={
                "awb": awb,
                "status": "NDR",
                "address": {"line1": secret_line1, "city": "Bengaluru", "pincode": "560076"},
            },
        )
    )

    caplog.set_level(logging.INFO)
    caplog.set_level(logging.DEBUG, logger="app")
    async with TmsClient(BASE_URL, PerKeyRateLimiter()) as client, db_session_factory() as session:
        await client.update_address(
            session, api_key, awb, secret_line1, secret_landmark, "Bengaluru", "560076"
        )

    async with db_session_factory() as session:
        tl = await list_timeline_events(session, awb)
        assert len(tl) == 1
        tl_dump = json.dumps(tl[0].detail_json)
        assert secret_line1 not in tl_dump
        assert secret_landmark not in tl_dump
        assert "Lotus Residency" not in tl_dump
        assert "Golden Peacock" not in tl_dump
        assert "9167021521" not in tl_dump
        assert "Kavya" not in tl_dump

    assert secret_line1 not in caplog.text
    assert secret_landmark not in caplog.text
    assert api_key not in caplog.text


@pytest.mark.asyncio
@respx.mock
async def test_exhausted_5xx_releases_lock_and_records_failed(db_session_factory):
    awb = "DLVEXH5XX"
    api_key = "tms_key_exh"
    await _seed_shipment(db_session_factory, awb, api_key)

    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    limiter = PerKeyRateLimiter(sleep_fn=fake_sleep)
    respx.post(f"{BASE_URL}/v1/shipments/{awb}/rto").mock(
        side_effect=[
            httpx.Response(503, json={"error": {"code": "DOWN", "message": "down"}})
            for _ in range(3)
        ]
    )

    async with (
        TmsClient(BASE_URL, limiter, max_retries=2, sleep_fn=fake_sleep) as client,
        db_session_factory() as session,
    ):
        with pytest.raises(TmsTransientError) as exc_info:
            await client.confirm_rto(session, api_key, awb, "customer_refused")
        assert exc_info.value.last_status == 503

    assert len(sleeps) == 2

    async with db_session_factory() as session:
        tl = await list_timeline_events(session, awb)
        assert [e.event_type for e in tl] == ["TMS_WRITE_FAILED"]
        rows = list((await session.execute(select(TmsWrite).where(TmsWrite.awb == awb))).scalars())
        assert len(rows) == 1
        assert rows[0].status == "in_progress"
