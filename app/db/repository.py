import asyncio
import hashlib
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import desc, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    Conversation,
    Message,
    Shipment,
    TimelineEvent,
    TmsWrite,
    ensure_utc,
    utcnow,
)

# In-process lock map for SQLite & single-worker concurrency serialization
_CONV_LOCKS: dict[str, asyncio.Lock] = {}


def _get_conv_lock(conversation_id: str) -> asyncio.Lock:
    lock = _CONV_LOCKS.get(conversation_id)
    if lock is None:
        lock = asyncio.Lock()
        _CONV_LOCKS[conversation_id] = lock
    return lock


def hash_api_key(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:24]


def mask_customer_label(name: str | None, phone: str | None) -> str:
    """Create a PII-safe display label for the Ops Console (e.g. 'K*** S*** (******1521)')."""
    masked_name = "Customer"
    if name and name.strip():
        parts = [p for p in name.strip().split() if p]
        masked_name = " ".join(
            (p[0] + "***") if len(p) > 1 else p for p in parts[:3]
        )
    if phone:
        digits = "".join(ch for ch in str(phone) if ch.isdigit())
        if len(digits) >= 4:
            return f"{masked_name} (******{digits[-4:]})"
    return masked_name


def build_idempotency_key(
    awb: str,
    action_type: str,
    *,
    tms_api_key: str = "",
    revision: int = 1,
) -> str:
    """Deterministic tenant + business-scoped key so crashes/retries never double-book."""
    tenant_tag = hash_api_key(tms_api_key)[:8] if tms_api_key else "default"
    base = f"dlv:{tenant_tag}:{awb.strip()}:{action_type.strip().lower()}"
    return base if revision <= 1 else f"{base}:v{revision}"


def _dialect_insert(session: AsyncSession, model: Any) -> Any:
    bind = session.get_bind()
    dialect_name = bind.dialect.name if bind is not None else "sqlite"
    if dialect_name == "postgresql":
        return pg_insert(model)
    return sqlite_insert(model)


def _to_db_utc(session: AsyncSession, dt: datetime) -> datetime:
    """Return naive UTC for SQLite string comparisons and aware UTC for Postgres."""
    utc_dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    bind = session.get_bind()
    if bind is not None and bind.dialect.name == "sqlite":
        return utc_dt.replace(tzinfo=None)
    return utc_dt


@dataclass
class WriteClaimResult:
    outcome: Literal["claimed", "already_succeeded", "in_progress"]
    record: TmsWrite


# ---------------------------------------------------------------------------
# Shipments & Deduplicated Ingestion
# ---------------------------------------------------------------------------

async def upsert_shipment_if_new(
    session: AsyncSession,
    *,
    awb: str,
    ndr_id: str | None,
    tms_api_key: str,
    brand: str,
    reason_code: str,
    raw_reason_code: str | None = None,
    courier_remark: str | None,
    attempt_no: int,
    attempted_at: str | None,
    payment_mode: str,
    cod_amount: int,
    items: list[dict[str, Any]],
    orig_city: str,
    orig_pincode: str,
    preferred_language: str | None,
    customer_masked_label: str = "Customer",
    tms_status: str = "NDR",
    ndr_status: str = "open",
    opted_out: bool = False,
) -> tuple[Shipment, bool]:
    """Atomically insert shipment by AWB (dedupes webhook + poller collisions)."""
    now = utcnow()
    stmt = (
        _dialect_insert(session, Shipment)
        .values(
            awb=awb,
            ndr_id=ndr_id,
            tms_api_key_hash=hash_api_key(tms_api_key),
            brand=brand,
            reason_code=reason_code,
            raw_reason_code=raw_reason_code or reason_code,
            courier_remark=courier_remark,
            attempt_no=attempt_no,
            attempted_at=attempted_at,
            payment_mode=payment_mode,
            cod_amount=cod_amount,
            items_json=items,
            orig_city=orig_city,
            orig_pincode=orig_pincode,
            current_city=orig_city,
            current_pincode=orig_pincode,
            preferred_language=preferred_language,
            customer_masked_label=customer_masked_label,
            tms_status=tms_status,
            ndr_status=ndr_status,
            opted_out=opted_out,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=["awb"])
    )
    res = await session.execute(stmt)
    created = (res.rowcount or 0) > 0
    shipment = await session.get(Shipment, awb)
    assert shipment is not None
    return shipment, created


async def get_shipment(session: AsyncSession, awb: str) -> Shipment | None:
    return await session.get(Shipment, awb)


# ---------------------------------------------------------------------------
# Conversations & Serialization Locks
# ---------------------------------------------------------------------------

@asynccontextmanager
async def locked_conversation(session: AsyncSession, conversation_id: str):
    """Serialize concurrent turns for the same conversation (asyncio + Postgres FOR UPDATE)."""
    lock = _get_conv_lock(conversation_id)
    async with lock:
        stmt = select(Conversation).where(Conversation.id == conversation_id)
        bind = session.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            stmt = stmt.with_for_update()
        result = await session.execute(stmt)
        conv = result.scalar_one_or_none()
        yield conv


async def create_conversation(
    session: AsyncSession,
    *,
    awb: str,
    tms_api_key: str,
    language: str,
    pii_vault: dict[str, Any],
    status: str = "active",
) -> Conversation:
    now = utcnow()
    conv = Conversation(
        awb=awb,
        tms_api_key=tms_api_key,
        language=language,
        status=status,
        pii_vault_json=pii_vault,
        collected_slots_json={},
        committed_actions_json=[],
        retry_counters_json={},
        created_at=now,
        updated_at=now,
    )
    session.add(conv)
    await session.flush()
    return conv


async def get_conversation(session: AsyncSession, conversation_id: str) -> Conversation | None:
    return await session.get(Conversation, conversation_id)


async def get_latest_conversation_by_awb(
    session: AsyncSession, awb: str
) -> Conversation | None:
    stmt = (
        select(Conversation)
        .where(Conversation.awb == awb)
        .order_by(desc(Conversation.created_at))
        .limit(1)
    )
    res = await session.execute(stmt)
    return res.scalar_one_or_none()


# ---------------------------------------------------------------------------
# Messages & M4 Audit Timeline
# ---------------------------------------------------------------------------

async def add_message(
    session: AsyncSession,
    *,
    conversation_id: str,
    sender: str,
    masked_text: str,
    display_text: str,
    intent: str | None = None,
    tokens_in: int = 0,
    tokens_out: int = 0,
) -> Message:
    msg = Message(
        conversation_id=conversation_id,
        sender=sender,
        masked_text=masked_text,
        display_text=display_text,
        intent=intent,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        created_at=utcnow(),
    )
    session.add(msg)
    await session.flush()
    return msg


async def list_messages(
    session: AsyncSession, conversation_id: str, limit: int = 50
) -> list[Message]:
    stmt = (
        select(Message)
        .where(Message.conversation_id == conversation_id)
        .order_by(Message.id.asc())
        .limit(limit)
    )
    res = await session.execute(stmt)
    return list(res.scalars().all())


async def record_timeline_event(
    session: AsyncSession,
    *,
    awb: str,
    event_type: str,
    detail: dict[str, Any] | None = None,
    conversation_id: str | None = None,
) -> TimelineEvent:
    """Append a strictly PII-free event to the shipment's M4 audit trail."""
    ev = TimelineEvent(
        awb=awb,
        conversation_id=conversation_id,
        event_type=event_type,
        detail_json=detail or {},
        created_at=utcnow(),
    )
    session.add(ev)
    await session.flush()
    return ev


async def list_timeline_events(session: AsyncSession, awb: str) -> list[TimelineEvent]:
    stmt = (
        select(TimelineEvent)
        .where(TimelineEvent.awb == awb)
        .order_by(TimelineEvent.created_at.asc(), TimelineEvent.id.asc())
    )
    res = await session.execute(stmt)
    return list(res.scalars().all())


# ---------------------------------------------------------------------------
# 4-Layer Write-Ahead Idempotency Ledger (tms_writes)
# ---------------------------------------------------------------------------

async def claim_tms_write(
    session: AsyncSession,
    *,
    awb: str,
    tms_api_key: str,
    action_type: str,
    payload: dict[str, Any],
    lock_ttl_seconds: int = 60,
) -> WriteClaimResult:
    """
    Atomically claim ownership of a TMS write before firing any HTTP request:
    - If a write for (awb, tenant, action_type) already succeeded -> return 'already_succeeded'.
    - If an active in-flight write exists -> return 'in_progress' (or atomically steal if stale).
    - If previous attempts failed with 4xx (definitively rejected by TMS) -> keep those audit rows
      and claim a fresh revision key (:v2, :v3) so corrected user input can proceed cleanly.
    """
    now = utcnow()
    lock_expiry = now + timedelta(seconds=lock_ttl_seconds)
    key_hash = hash_api_key(tms_api_key)
    action_norm = action_type.strip().lower()

    # Check existing attempts for this (awb, tenant, action) ordered latest revision first
    stmt_existing = (
        select(TmsWrite)
        .where(
            TmsWrite.awb == awb,
            TmsWrite.tms_api_key_hash == key_hash,
            TmsWrite.action_type == action_norm,
        )
        .order_by(desc(TmsWrite.revision))
    )
    existing_rows = list((await session.execute(stmt_existing)).scalars().all())

    # 1. If ANY revision already succeeded, replay it immediately (never double-book)
    for row in existing_rows:
        if row.status == "succeeded":
            return WriteClaimResult(outcome="already_succeeded", record=row)

    # 2. Check latest revision: either active/stale in_progress OR failed_4xx (needs next revision)
    next_revision = 1
    if existing_rows:
        latest = existing_rows[0]
        if latest.status == "in_progress":
            existing_lock = ensure_utc(latest.locked_until)
            if existing_lock is None or existing_lock <= now:
                now_db = _to_db_utc(session, now)
                lock_expiry_db = _to_db_utc(session, lock_expiry)
                # Atomic SQL-guarded lock steal (only one worker can get rowcount == 1)
                steal_stmt = (
                    update(TmsWrite)
                    .where(
                        TmsWrite.idempotency_key == latest.idempotency_key,
                        TmsWrite.status == "in_progress",
                        or_(
                            TmsWrite.locked_until.is_(None),
                            TmsWrite.locked_until <= now_db,
                        ),
                    )
                    .values(
                        locked_until=lock_expiry_db,
                        attempts=TmsWrite.attempts + 1,
                        updated_at=now_db,
                    )
                    .execution_options(synchronize_session=False)
                )
                steal_res = await session.execute(steal_stmt)
                if (steal_res.rowcount or 0) == 1:
                    await session.commit()
                    await session.refresh(latest)
                    return WriteClaimResult(outcome="claimed", record=latest)
            return WriteClaimResult(outcome="in_progress", record=latest)
        elif latest.status == "failed_4xx":
            # Prior 4xx was definitively rejected by TMS; advance revision for corrected input
            next_revision = latest.revision + 1

    # 3. Atomically insert new write-ahead reservation
    idem_key = build_idempotency_key(
        awb, action_norm, tms_api_key=tms_api_key, revision=next_revision
    )
    insert_stmt = (
        _dialect_insert(session, TmsWrite)
        .values(
            idempotency_key=idem_key,
            awb=awb,
            tms_api_key_hash=key_hash,
            action_type=action_norm,
            revision=next_revision,
            payload_json=payload,
            status="in_progress",
            attempts=1,
            locked_until=lock_expiry,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=["idempotency_key"])
    )
    res = await session.execute(insert_stmt)
    if (res.rowcount or 0) == 1:
        await session.commit()
        record = await session.get(TmsWrite, idem_key)
        assert record is not None
        return WriteClaimResult(outcome="claimed", record=record)

    # Lost race on insert — reload the winning row
    winner = await session.get(TmsWrite, idem_key)
    assert winner is not None
    if winner.status == "succeeded":
        return WriteClaimResult(outcome="already_succeeded", record=winner)
    return WriteClaimResult(outcome="in_progress", record=winner)


async def mark_tms_write_succeeded(
    session: AsyncSession,
    *,
    idempotency_key: str,
    http_status: int,
    response_body: dict[str, Any],
    attempts: int | None = None,
) -> TmsWrite:
    record = await session.get(TmsWrite, idempotency_key)
    assert record is not None
    record.status = "succeeded"
    record.http_status = http_status
    record.response_json = response_body
    record.locked_until = None
    if attempts is not None:
        record.attempts = max(record.attempts, attempts)
    record.updated_at = utcnow()
    await session.commit()
    return record


async def mark_tms_write_failed_4xx(
    session: AsyncSession,
    *,
    idempotency_key: str,
    http_status: int,
    error_code: str | None,
    response_body: dict[str, Any] | None,
) -> TmsWrite:
    record = await session.get(TmsWrite, idempotency_key)
    assert record is not None
    record.status = "failed_4xx"
    record.http_status = http_status
    record.error_code = error_code
    record.response_json = response_body
    record.locked_until = None
    record.updated_at = utcnow()
    await session.commit()
    return record


async def release_tms_write_lock(
    session: AsyncSession, *, idempotency_key: str
) -> None:
    """Expire the lock immediately if transient 5xx retries exhaust so a future retry can resume."""
    now_db = _to_db_utc(session, utcnow())
    stmt = (
        update(TmsWrite)
        .where(
            TmsWrite.idempotency_key == idempotency_key,
            TmsWrite.status == "in_progress",
        )
        .values(locked_until=now_db - timedelta(seconds=1), updated_at=now_db)
        .execution_options(synchronize_session=False)
    )
    await session.execute(stmt)
    await session.commit()
