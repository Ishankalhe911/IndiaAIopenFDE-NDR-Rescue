import asyncio
from datetime import timedelta

import pytest

from app.config.brands import get_brand_policy, load_brands
from app.db.models import TmsWrite, utcnow
from app.db.repository import (
    add_message,
    build_idempotency_key,
    claim_tms_write,
    create_conversation,
    get_conversation,
    list_messages,
    list_timeline_events,
    locked_conversation,
    mark_tms_write_failed_4xx,
    mark_tms_write_succeeded,
    mask_customer_label,
    record_timeline_event,
    release_tms_write_lock,
    upsert_shipment_if_new,
)
from app.settings import Settings

PILOT_BRANDS = {
    "The Souled Store",
    "Bombay Shaving Co",
    "boAt",
    "Lenskart Lite",
    "Sugar Cosmetics",
    "Snitch",
    "Wakefit",
    "Bewakoof",
    "Plum",
    "Mamaearth",
}


# ---------------------------------------------------------------------------
# 1. Brand Config (G2) & Settings Normalization
# ---------------------------------------------------------------------------


def test_all_10_pilot_brands_and_strict_policy_loaded():
    brands = load_brands()
    assert len(brands) >= 10
    assert PILOT_BRANDS.issubset(set(brands.keys()))

    # Case-insensitive lookup works
    boat = get_brand_policy("boat")
    assert boat.display_name == "boAt"
    assert boat.is_action_allowed("reattempt")
    assert boat.is_action_allowed("prepaid")
    assert boat.is_action_allowed("address_update")

    # DemoStrictBrand enforces G2 allowed_actions restrictions
    strict = get_brand_policy("DemoStrictBrand")
    assert strict.is_action_allowed("reattempt")
    assert strict.is_action_allowed("rto")
    assert strict.is_action_allowed("opt_out")
    assert not strict.is_action_allowed("address_update")
    assert not strict.is_action_allowed("prepaid")

    # Unknown brand falls back cleanly without crashing
    unknown = get_brand_policy("NewPartnerBrand")
    assert unknown.display_name == "NewPartnerBrand"
    assert unknown.is_action_allowed("reattempt")


def test_render_postgres_and_sqlite_url_normalization():
    pg_old = Settings(database_url="postgres://user:pass@host:5432/dbname?sslmode=require")
    assert pg_old.async_database_url == "postgresql+asyncpg://user:pass@host:5432/dbname"
    assert pg_old.postgres_requires_ssl is True
    assert pg_old.is_sqlite is False

    pg_new = Settings(
        database_url="postgresql://user:pass@host/dbname?sslmode=require&channel_binding=require"
    )
    assert pg_new.async_database_url == "postgresql+asyncpg://user:pass@host/dbname"
    assert pg_new.postgres_requires_ssl is True

    sq = Settings(database_url="sqlite+aiosqlite:///./local.db")
    assert sq.is_sqlite is True
    assert sq.postgres_requires_ssl is False


# ---------------------------------------------------------------------------
# 2. Shipment Ingestion Dedupe & Separate TMS/NDR Statuses
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_shipment_upsert_dedupes_webhook_and_poller_collision(db_session_factory):
    kwargs = {
        "awb": "DLVSDBCF32F6",
        "ndr_id": "NDRS95923FD8",
        "tms_api_key": "tms_key_tenant_1",
        "brand": "Wakefit",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "raw_reason_code": "unreachable",
        "courier_remark": "Phone switched off, no answer at door",
        "attempt_no": 2,
        "attempted_at": "2026-12-22T03:55:03.319Z",
        "payment_mode": "COD",
        "cod_amount": 399,
        "items": [{"sku": "SKU8413", "name": "Kurta", "qty": 1}],
        "orig_city": "Mumbai",
        "orig_pincode": "400013",
        "preferred_language": None,
        "customer_masked_label": mask_customer_label("Kavya Sharma", "9167021521"),
    }

    async def _ingest():
        async with db_session_factory() as session:
            ship, created = await upsert_shipment_if_new(session, **kwargs)
            await session.commit()
            return ship.awb, created

    results = await asyncio.gather(_ingest(), _ingest(), _ingest())
    created_flags = [c for _, c in results]
    assert created_flags.count(True) == 1
    assert created_flags.count(False) == 2

    # Verify fields persisted accurately
    async with db_session_factory() as session:
        ship, created_again = await upsert_shipment_if_new(session, **kwargs)
        assert created_again is False
        assert ship.tms_status == "NDR"
        assert ship.ndr_status == "open"
        assert ship.orig_city == "Mumbai"
        assert ship.current_pincode == "400013"
        assert ship.opted_out is False
        assert "9167021521" not in ship.customer_masked_label
        assert "Kavya" not in ship.customer_masked_label
        assert "1521" in ship.customer_masked_label


# ---------------------------------------------------------------------------
# 3. Mutable JSON Persistence Across Turns (Bad-Pincode Slot Retention)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mutable_json_slots_and_pii_vault_persist_in_place(db_session_factory):
    async with db_session_factory() as session:
        await upsert_shipment_if_new(
            session,
            awb="DLVSE0E062AC",
            ndr_id="NDRSC3596C2F",
            tms_api_key="tms_key_1",
            brand="Snitch",
            reason_code="ADDRESS_ISSUE",
            courier_remark="Pincode mismatch",
            attempt_no=1,
            attempted_at="2026-12-24T10:00:00Z",
            payment_mode="COD",
            cod_amount=649,
            items=[{"sku": "SKU1", "name": "Shirt", "qty": 1}],
            orig_city="Pune",
            orig_pincode="411021",
            preferred_language="hinglish",
        )
        conv = await create_conversation(
            session,
            awb="DLVSE0E062AC",
            tms_api_key="tms_key_1",
            language="hinglish",
            pii_vault={"orig_line1": "108, Civil Lines", "phone": "9167021521"},
        )
        await session.commit()
        conv_id = conv.id

    # Turn 1: mutate JSON dicts/lists IN PLACE (bad 5-digit pincode, valid line1/landmark retained)
    async with db_session_factory() as session:
        conv = await get_conversation(session, conv_id)
        assert conv is not None
        conv.pii_vault_json["new_line1"] = "Flat 302, Shanti Apartments, Sector 21"
        conv.pii_vault_json["new_landmark"] = "SBI ATM"
        conv.collected_slots_json["has_line1"] = True
        conv.collected_slots_json["has_landmark"] = True
        conv.retry_counters_json["pincode"] = 1
        conv.committed_actions_json.append("address_update")
        await session.commit()

    # Turn 2: fresh session MUST see every in-place mutation
    async with db_session_factory() as session:
        reloaded = await get_conversation(session, conv_id)
        assert reloaded is not None
        assert reloaded.pii_vault_json["new_line1"] == "Flat 302, Shanti Apartments, Sector 21"
        assert reloaded.pii_vault_json["new_landmark"] == "SBI ATM"
        assert reloaded.collected_slots_json["has_line1"] is True
        assert reloaded.retry_counters_json["pincode"] == 1
        assert reloaded.committed_actions_json == ["address_update"]


# ---------------------------------------------------------------------------
# 4. 4-Layer Write-Ahead Idempotency Ledger (No Double-Booking)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_idempotency_ledger_prevents_double_booking_and_handles_422_recovery(
    db_session_factory,
):
    awb = "DLVS78BB2C6E"
    key = "tms_tenant_alpha"

    # Attempt 1: bad pincode -> TMS returns 422 NOT_SERVICEABLE
    async with db_session_factory() as session:
        c1 = await claim_tms_write(
            session,
            awb=awb,
            tms_api_key=key,
            action_type="address",
            payload={"pincode": "411001"},
        )
        assert c1.outcome == "claimed"
        assert c1.record.revision == 1
        key_v1 = c1.record.idempotency_key
        assert key_v1 == build_idempotency_key(awb, "address", tms_api_key=key, revision=1)

        # Duplicate call while in_progress MUST NOT create a second claim
        c_dup = await claim_tms_write(
            session,
            awb=awb,
            tms_api_key=key,
            action_type="address",
            payload={"pincode": "411001"},
        )
        assert c_dup.outcome == "in_progress"
        assert c_dup.record.idempotency_key == key_v1

        await mark_tms_write_failed_4xx(
            session,
            idempotency_key=key_v1,
            http_status=422,
            error_code="NOT_SERVICEABLE",
            response_body={"error": {"code": "NOT_SERVICEABLE"}},
        )

    # Attempt 2: corrected serviceable pincode -> automatically advances to revision 2 (:v2)
    async with db_session_factory() as session:
        c2 = await claim_tms_write(
            session,
            awb=awb,
            tms_api_key=key,
            action_type="address",
            payload={"pincode": "560076"},
        )
        assert c2.outcome == "claimed"
        assert c2.record.revision == 2
        assert c2.record.idempotency_key.endswith(":v2")

        await mark_tms_write_succeeded(
            session,
            idempotency_key=c2.record.idempotency_key,
            http_status=200,
            response_body={"awb": awb, "status": "NDR"},
            attempts=2,
        )

    # Attempt 3: duplicate turn or retry after success -> replays cached response, NEVER re-writes
    async with db_session_factory() as session:
        c3 = await claim_tms_write(
            session,
            awb=awb,
            tms_api_key=key,
            action_type="address",
            payload={"pincode": "560076"},
        )
        assert c3.outcome == "already_succeeded"
        assert c3.record.response_json == {"awb": awb, "status": "NDR"}
        assert c3.record.idempotency_key == c2.record.idempotency_key

    # Cross-tenant isolation: different tenant key for same AWB gets its own claim
    async with db_session_factory() as session:
        c_other = await claim_tms_write(
            session,
            awb=awb,
            tms_api_key="tms_tenant_beta",
            action_type="address",
            payload={"pincode": "560076"},
        )
        assert c_other.outcome == "claimed"
        assert c_other.record.idempotency_key != c2.record.idempotency_key


@pytest.mark.asyncio
async def test_stale_lock_steal_is_atomic_under_concurrent_race(db_session_factory):
    awb = "DLVSDB933523"
    key = "tms_tenant_race"

    # Worker 1 claims write then "crashes" (simulate expired lock)
    async with db_session_factory() as session:
        c1 = await claim_tms_write(
            session,
            awb=awb,
            tms_api_key=key,
            action_type="reattempt",
            payload={"date": "2026-12-26", "slot": "morning"},
        )
        assert c1.outcome == "claimed"
        original_key = c1.record.idempotency_key

        row = await session.get(TmsWrite, original_key)
        assert row is not None
        row.locked_until = utcnow() - timedelta(seconds=5)
        await session.commit()

    # 5 workers wake up simultaneously to recover the crashed write
    async def _try_recover():
        async with db_session_factory() as session:
            return await claim_tms_write(
                session,
                awb=awb,
                tms_api_key=key,
                action_type="reattempt",
                payload={"date": "2026-12-26", "slot": "morning"},
            )

    results = await asyncio.gather(*[_try_recover() for _ in range(5)])
    outcomes = [r.outcome for r in results]
    keys = {r.record.idempotency_key for r in results}

    # Strictly ONE worker steals the lock, and ALL keep the EXACT same Idempotency-Key
    assert outcomes.count("claimed") == 1
    assert outcomes.count("in_progress") == 4
    assert keys == {original_key}


@pytest.mark.asyncio
async def test_release_lock_allows_clean_retry_with_same_key_after_5xx(db_session_factory):
    awb = "DLVS5XXRETRY"
    key = "tms_tenant_5xx"

    async with db_session_factory() as session:
        c1 = await claim_tms_write(
            session, awb=awb, tms_api_key=key, action_type="rto", payload={"reason": "refused"}
        )
        assert c1.outcome == "claimed"
        await release_tms_write_lock(session, idempotency_key=c1.record.idempotency_key)

    async with db_session_factory() as session:
        c2 = await claim_tms_write(
            session, awb=awb, tms_api_key=key, action_type="rto", payload={"reason": "refused"}
        )
        assert c2.outcome == "claimed"
        assert c2.record.idempotency_key == c1.record.idempotency_key
        assert c2.record.attempts == 2


# ---------------------------------------------------------------------------
# 5. Per-Conversation Serialization Lock, Messages & M4 Timeline
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_locked_conversation_serializes_concurrent_turns(db_session_factory):
    async with db_session_factory() as session:
        await upsert_shipment_if_new(
            session,
            awb="DLVSLOCK01",
            ndr_id="NDRLOCK01",
            tms_api_key="tms_k",
            brand="boAt",
            reason_code="CUSTOMER_NOT_REACHABLE",
            courier_remark="Phone switched off, no answer at door",
            attempt_no=1,
            attempted_at="2026-12-25T05:00:00Z",
            payment_mode="COD",
            cod_amount=649,
            items=[],
            orig_city="Mumbai",
            orig_pincode="400012",
            preferred_language="en",
        )
        conv = await create_conversation(
            session, awb="DLVSLOCK01", tms_api_key="tms_k", language="en", pii_vault={}
        )
        await session.commit()
        conv_id = conv.id

    events: list[str] = []

    async def _turn(tag: str):
        async with db_session_factory() as session, locked_conversation(session, conv_id) as c:
            assert c is not None
            events.append(f"enter-{tag}")
            await asyncio.sleep(0.05)
            events.append(f"exit-{tag}")

    await asyncio.gather(_turn("A"), _turn("B"))
    # Strict non-overlapping execution: either A finishes before B enters, or B finishes before A
    assert events in (
        ["enter-A", "exit-A", "enter-B", "exit-B"],
        ["enter-B", "exit-B", "enter-A", "exit-A"],
    )


@pytest.mark.asyncio
async def test_messages_and_m4_timeline_order(db_session_factory):
    async with db_session_factory() as session:
        await upsert_shipment_if_new(
            session,
            awb="DLVSTIME01",
            ndr_id="NDRTIME01",
            tms_api_key="tms_k",
            brand="Plum",
            reason_code="COD_NOT_READY",
            courier_remark="Customer did not have cash",
            attempt_no=2,
            attempted_at="2026-12-25T05:00:00Z",
            payment_mode="COD",
            cod_amount=749,
            items=[],
            orig_city="Delhi",
            orig_pincode="110033",
            preferred_language="hi",
        )
        conv = await create_conversation(
            session, awb="DLVSTIME01", tms_api_key="tms_k", language="hi", pii_vault={}
        )
        await add_message(
            session,
            conversation_id=conv.id,
            sender="ai",
            masked_text="Hello [NAME], cash was not ready.",
            display_text="Hello Sneha, cash was not ready.",
            intent="opener",
        )
        await record_timeline_event(
            session,
            awb="DLVSTIME01",
            conversation_id=conv.id,
            event_type="NDR_INGESTED",
            detail={"reason_code": "COD_NOT_READY"},
        )
        await record_timeline_event(
            session,
            awb="DLVSTIME01",
            conversation_id=conv.id,
            event_type="OUTBOUND_SENT",
            detail={"language": "hi"},
        )
        await session.commit()
        conv_id = conv.id

    async with db_session_factory() as session:
        msgs = await list_messages(session, conv_id)
        tl = await list_timeline_events(session, "DLVSTIME01")
        assert len(msgs) == 1
        assert "[NAME]" in msgs[0].masked_text
        assert [e.event_type for e in tl] == ["NDR_INGESTED", "OUTBOUND_SENT"]
