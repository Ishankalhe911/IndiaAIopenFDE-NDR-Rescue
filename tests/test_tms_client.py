from __future__ import annotations

import httpx
import pytest
import respx

from app.db.repository import list_timeline_events
from app.tms.client import TmsClient
from app.tms.ingestion import ingest_ndr_payload, poll_open_ndrs_once
from app.tms.rate_limiter import PerKeyRateLimiter
from app.tms.schemas import (
    normalize_reason_code,
    sanitize_courier_remark,
)

BASE_URL = "https://tms.example.test"


def _make_ndr(
    awb: str,
    *,
    ndr_id: str | None = None,
    reason_code: str = "unreachable",
    courier_remark: str = "Phone switched off, no answer at door",
    brand: str = "Wakefit",
    language: str | None = "en",
) -> dict:
    return {
        "ndr_id": ndr_id or f"NDR-{awb}",
        "awb": awb,
        "brand": brand,
        "reason_code": reason_code,
        "courier_remark": courier_remark,
        "attempt_no": 2,
        "attempted_at": "2026-12-22T03:55:03.319Z",
        "payment_mode": "COD",
        "cod_amount": 399,
        "customer": {
            "name": "Kavya Sharma",
            "phone": "9167021521",
            "preferred_language": language,
        },
        "address": {
            "line1": "108, Civil Lines",
            "city": "Mumbai",
            "pincode": "400013",
        },
        "items": [{"sku": "SKU8413", "name": "Kurta", "qty": 1}],
        "status": "open",
    }


def test_reason_code_normalization_and_remark_sanitizer():
    assert normalize_reason_code("unreachable") == "CUSTOMER_NOT_REACHABLE"
    assert normalize_reason_code("customer_not_reachable") == "CUSTOMER_NOT_REACHABLE"
    assert normalize_reason_code("wrong_address") == "ADDRESS_ISSUE"
    assert normalize_reason_code("ADDRESS_ISSUE") == "ADDRESS_ISSUE"
    assert normalize_reason_code("cod_not_ready") == "COD_NOT_READY"
    assert normalize_reason_code("refused") == "CUSTOMER_REFUSED"
    assert normalize_reason_code("customer_refused") == "CUSTOMER_REFUSED"
    assert normalize_reason_code("future_delivery") == "FUTURE_DELIVERY_REQUESTED"
    assert normalize_reason_code("future_delivery_requested") == "FUTURE_DELIVERY_REQUESTED"

    default_remark = "Phone switched off, no answer at door"
    assert sanitize_courier_remark("CUSTOMER_NOT_REACHABLE", default_remark) == default_remark
    assert sanitize_courier_remark("ADDRESS_ISSUE", default_remark) is None
    assert sanitize_courier_remark("COD_NOT_READY", default_remark) is None
    assert sanitize_courier_remark("ADDRESS_ISSUE", "Pincode mismatch") == "Pincode mismatch"
    assert sanitize_courier_remark("CUSTOMER_REFUSED", "   ") is None


@pytest.mark.asyncio
@respx.mock
async def test_429_retry_after_sleeps_and_recovers():
    sleeps: list[float] = []
    now = 1_800_000_000.0  # exact UTC minute boundary

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    limiter = PerKeyRateLimiter(
        max_per_minute=27,
        sleep_fn=fake_sleep,
        clock_fn=lambda: now,
    )
    route = respx.get(f"{BASE_URL}/v1/pincodes/560076").mock(
        side_effect=[
            httpx.Response(
                429,
                headers={"Retry-After": "2"},
                json={"error": {"code": "RATE_LIMITED", "message": "Too many requests"}},
            ),
            httpx.Response(
                200,
                json={"pincode": "560076", "valid": True, "serviceable": True},
            ),
        ]
    )

    async with TmsClient(BASE_URL, limiter, sleep_fn=fake_sleep) as client:
        res = await client.check_pincode("tms_key_429", "560076")

    assert res.pincode == "560076"
    assert res.valid is True
    assert res.serviceable is True
    assert route.call_count == 2
    assert sleeps == [pytest.approx(2.5)]


@pytest.mark.asyncio
@respx.mock
async def test_rate_limiter_waits_after_27_calls_counting_500s():
    sleeps: list[float] = []
    now = 1_800_000_010.0  # 10s into a UTC minute -> 50s until next boundary

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    limiter = PerKeyRateLimiter(
        max_per_minute=27,
        sleep_fn=fake_sleep,
        clock_fn=lambda: now,
    )

    responses: list[httpx.Response] = [
        httpx.Response(500, json={"error": {"code": "INTERNAL", "message": "boom"}})
        for _ in range(3)
    ] + [
        httpx.Response(200, json={"pincode": "400013", "valid": True, "serviceable": True})
        for _ in range(25)
    ]
    route = respx.get(f"{BASE_URL}/v1/pincodes/400013").mock(side_effect=responses)

    async with TmsClient(BASE_URL, limiter, sleep_fn=fake_sleep) as client:
        # 1st call hits 3 x 500s then succeeds on 4th HTTP request (4 tokens consumed)
        await client.check_pincode("tms_key_limit", "400013")
        # Next 23 calls consume tokens 5..27 (no rate-limit wait yet)
        for _ in range(23):
            await client.check_pincode("tms_key_limit", "400013")
        assert all(s < 10.0 for s in sleeps)

        # 28th HTTP request MUST wait ~50s until the next UTC minute boundary
        await client.check_pincode("tms_key_limit", "400013")

    assert route.call_count == 28
    boundary_waits = [s for s in sleeps if s >= 49.0]
    assert len(boundary_waits) == 1
    assert boundary_waits[0] == pytest.approx(50.0)


@pytest.mark.asyncio
@respx.mock
async def test_iter_all_open_ndrs_paginates_three_pages():
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    limiter = PerKeyRateLimiter(sleep_fn=fake_sleep)
    route = respx.get(f"{BASE_URL}/v1/ndr").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "data": [_make_ndr("DLVP1A"), _make_ndr("DLVP1B")],
                    "page": 1,
                    "per_page": 2,
                    "total": 5,
                    "next_page": 2,
                },
            ),
            httpx.Response(
                200,
                json={
                    "data": [_make_ndr("DLVP2A"), _make_ndr("DLVP2B")],
                    "page": 2,
                    "per_page": 2,
                    "total": 5,
                    "next_page": 3,
                },
            ),
            httpx.Response(
                200,
                json={
                    "data": [_make_ndr("DLVP3A")],
                    "page": 3,
                    "per_page": 2,
                    "total": 5,
                    "next_page": None,
                },
            ),
        ]
    )

    async with TmsClient(BASE_URL, limiter, sleep_fn=fake_sleep) as client:
        items = [item async for item in client.iter_all_open_ndrs("tms_key_page", per_page=2)]

    assert [it.awb for it in items] == ["DLVP1A", "DLVP1B", "DLVP2A", "DLVP2B", "DLVP3A"]
    assert route.call_count == 3
    requested_pages = [req.url.params["page"] for req, _ in route.calls]
    assert requested_pages == ["1", "2", "3"]


@pytest.mark.asyncio
@respx.mock
async def test_poller_dedupes_existing_and_opted_out_awbs(db_session_factory):
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    limiter = PerKeyRateLimiter(sleep_fn=fake_sleep)
    api_key = "tms_key_poll"

    # Pre-seed an opted_out shipment
    async with db_session_factory() as session:
        res = await ingest_ndr_payload(
            session,
            api_key,
            _make_ndr("DLVOPT01", reason_code="wrong_address"),
            source="webhook",
        )
        res.shipment.opted_out = True
        await session.commit()

        # Verify normalization & default remark stripping on webhook ingest
        assert res.status == "ingested"
        assert res.shipment.reason_code == "ADDRESS_ISSUE"
        assert res.shipment.courier_remark is None
        assert "9167021521" not in res.shipment.customer_masked_label

    page_payload = {
        "data": [
            _make_ndr("DLVNEW01", reason_code="unreachable"),
            _make_ndr("DLVOPT01", reason_code="wrong_address"),
        ],
        "page": 1,
        "per_page": 50,
        "total": 2,
        "next_page": None,
    }
    respx.get(f"{BASE_URL}/v1/ndr").mock(
        side_effect=[
            httpx.Response(200, json=page_payload),
            httpx.Response(200, json=page_payload),
        ]
    )

    async with TmsClient(BASE_URL, limiter, sleep_fn=fake_sleep) as client:
        first = await poll_open_ndrs_once(db_session_factory, client, api_key)
        second = await poll_open_ndrs_once(db_session_factory, client, api_key)

    assert first == {
        "fetched": 2,
        "newly_ingested": 1,
        "skipped_existing": 0,
        "skipped_opted_out": 1,
    }
    assert second == {
        "fetched": 2,
        "newly_ingested": 0,
        "skipped_existing": 1,
        "skipped_opted_out": 1,
    }

    async with db_session_factory() as session:
        tl_new = await list_timeline_events(session, "DLVNEW01")
        tl_opt = await list_timeline_events(session, "DLVOPT01")
        assert [e.event_type for e in tl_new] == ["NDR_INGESTED"]
        assert [e.event_type for e in tl_opt] == ["NDR_INGESTED"]


@pytest.mark.asyncio
@respx.mock
async def test_read_and_utility_endpoints():
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    limiter = PerKeyRateLimiter(sleep_fn=fake_sleep)
    respx.get(f"{BASE_URL}/v1/ndr", params={"awb": "DLVONE"}).mock(
        return_value=httpx.Response(
            200,
            json={"data": [_make_ndr("DLVONE")], "page": 1, "per_page": 1, "total": 1, "next_page": None},
        )
    )
    respx.get(f"{BASE_URL}/v1/ndr", params={"awb": "DLVMISSING"}).mock(
        return_value=httpx.Response(
            200,
            json={"data": [], "page": 1, "per_page": 1, "total": 0, "next_page": None},
        )
    )
    respx.get(f"{BASE_URL}/v1/shipments/DLVONE").mock(
        return_value=httpx.Response(
            200,
            json={
                "awb": "DLVONE",
                "brand": "Wakefit",
                "status": "NDR",
                "payment_mode": "COD",
                "cod_amount": 399,
                "address": {"line1": "108 Civil Lines", "city": "Mumbai", "pincode": "400013"},
                "next_attempt": None,
                "opted_out": False,
                "timeline": [{"at": "2026-12-22T03:55:03Z", "event": "DELIVERY_FAILED", "detail": "unreachable"}],
            },
        )
    )
    respx.post(f"{BASE_URL}/v1/webhooks").mock(
        return_value=httpx.Response(200, json={"url": "https://app.example/webhooks/tms"})
    )
    respx.post(f"{BASE_URL}/v1/sandbox/ndr").mock(
        return_value=httpx.Response(201, json=_make_ndr("DLVSBOX1", reason_code="cod_not_ready"))
    )

    async with TmsClient(BASE_URL, limiter, sleep_fn=fake_sleep) as client:
        assert (await client.get_ndr_by_awb("k", "DLVONE")).awb == "DLVONE"
        assert await client.get_ndr_by_awb("k", "DLVMISSING") is None
        ship = await client.get_shipment("k", "DLVONE")
        assert ship.status == "NDR"
        wh = await client.register_webhook("k", "https://app.example/webhooks/tms")
        assert wh["url"] == "https://app.example/webhooks/tms"
        created = await client.create_sandbox_ndr("k", "cod_not_ready", "hi", "Test User")
        assert created.awb == "DLVSBOX1"


def test_rate_limiter_cooldown_capped_at_65_seconds():
    now = 1_800_000_000.0
    limiter = PerKeyRateLimiter(clock_fn=lambda: now)
    limiter.register_rate_limit("k", 120)
    assert limiter._buckets["k"].cooldown_until == pytest.approx(now + 65.0)


@pytest.mark.asyncio
@respx.mock
async def test_reattempt_retries_remote_protocol_error_with_same_idempotency_key(
    db_session_factory,
):
    from sqlalchemy import select

    from app.db.models import TmsWrite

    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    limiter = PerKeyRateLimiter(sleep_fn=fake_sleep)
    awb = "DLVRPE01"
    api_key = "tms_key_rpe"

    async with db_session_factory() as session:
        await ingest_ndr_payload(session, api_key, _make_ndr(awb), source="poll")
        await session.commit()

    route = respx.post(f"{BASE_URL}/v1/shipments/{awb}/reattempt").mock(
        side_effect=[
            httpx.RemoteProtocolError("Server disconnected without sending a response"),
            httpx.Response(200, json={"awb": awb, "status": "REATTEMPT_SCHEDULED"}),
        ]
    )

    async with (
        TmsClient(BASE_URL, limiter, sleep_fn=fake_sleep) as client,
        db_session_factory() as session,
    ):
        resp = await client.schedule_reattempt(
            session,
            api_key,
            awb,
            date="2026-12-28",
            slot="morning",
        )

    assert resp["status"] == "REATTEMPT_SCHEDULED"
    assert route.call_count == 2
    keys = [req.headers["Idempotency-Key"] for req, _ in route.calls]
    assert keys[0] == keys[1]

    async with db_session_factory() as session:
        writes = list((await session.execute(select(TmsWrite).where(TmsWrite.awb == awb))).scalars().all())
        assert len(writes) == 1
        assert writes[0].status == "succeeded"
        tl = await list_timeline_events(session, awb)
        assert [e.event_type for e in tl if e.event_type == "TMS_WRITE_OK"] == ["TMS_WRITE_OK"]


@pytest.mark.asyncio
@respx.mock
async def test_401_fallback_binds_per_api_key_and_isolates_other_keys():
    from app.tms.schemas import TmsValidationError

    fallback_url = "https://fallback-tms.example.test"

    async def fake_sleep(_seconds: float) -> None:
        return None

    limiter = PerKeyRateLimiter(sleep_fn=fake_sleep)
    primary_cf_route = respx.get(f"{BASE_URL}/v1/pincodes/560034").mock(
        return_value=httpx.Response(401, json={"error": {"code": "UNAUTHORIZED", "message": "bad key"}})
    )
    fallback_cf_route = respx.get(f"{fallback_url}/v1/pincodes/560034").mock(
        return_value=httpx.Response(200, json={"pincode": "560034", "valid": True, "serviceable": True})
    )
    primary_ar_route = respx.get(f"{BASE_URL}/v1/pincodes/400013").mock(
        return_value=httpx.Response(200, json={"pincode": "400013", "valid": True, "serviceable": True})
    )
    primary_bad_route = respx.get(f"{BASE_URL}/v1/pincodes/110001").mock(
        return_value=httpx.Response(401, json={"error": {"code": "UNAUTHORIZED", "message": "bad key"}})
    )
    fallback_bad_route = respx.get(f"{fallback_url}/v1/pincodes/110001").mock(
        return_value=httpx.Response(401, json={"error": {"code": "UNAUTHORIZED", "message": "still bad"}})
    )

    async with TmsClient(
        BASE_URL,
        limiter,
        fallback_base_url=fallback_url,
        sleep_fn=fake_sleep,
    ) as client:
        # 1. CloudFront-minted key hits primary -> 401 -> fallback 200 (cached for this key)
        r1 = await client.check_pincode("cf_key", "560034")
        assert r1.serviceable is True
        assert primary_cf_route.call_count == 1
        assert fallback_cf_route.call_count == 1

        # 2. Second call for same key goes directly to fallback (no extra 401 on primary)
        r2 = await client.check_pincode("cf_key", "560034")
        assert r2.serviceable is True
        assert primary_cf_route.call_count == 1
        assert fallback_cf_route.call_count == 2

        # 3. Different key still uses primary host
        r3 = await client.check_pincode("ar_key", "400013")
        assert r3.serviceable is True
        assert primary_ar_route.call_count == 1

        # 4. Invalid key returning 401 on both hosts is NOT cached and raises TmsValidationError(401)
        with pytest.raises(TmsValidationError) as exc_info:
            await client.check_pincode("bad_key", "110001")
        assert exc_info.value.status_code == 401
        assert "bad_key" not in client._key_base_urls
        assert primary_bad_route.call_count == 1
        assert fallback_bad_route.call_count == 1
