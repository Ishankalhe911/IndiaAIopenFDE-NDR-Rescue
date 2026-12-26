from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.ext.mutable import MutableDict, MutableList
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(UTC)


def ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


class Base(DeclarativeBase):
    pass


class Shipment(Base):
    """PII-free shipment & NDR metadata mirror (raw phone/name/line1 live only in Conversation.pii_vault_json)."""

    __tablename__ = "shipments"

    awb: Mapped[str] = mapped_column(String(64), primary_key=True)
    ndr_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    tms_api_key_hash: Mapped[str] = mapped_column(String(64), index=True)

    brand: Mapped[str] = mapped_column(String(128), index=True)
    # Canonical normalized reason_code (e.g. CUSTOMER_NOT_REACHABLE, ADDRESS_ISSUE, ...)
    reason_code: Mapped[str] = mapped_column(String(64), index=True)
    raw_reason_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    courier_remark: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempt_no: Mapped[int] = mapped_column(Integer, default=1)
    attempted_at: Mapped[str | None] = mapped_column(String(64), nullable=True)

    payment_mode: Mapped[str] = mapped_column(String(32), default="COD")
    cod_amount: Mapped[int] = mapped_column(Integer, default=0)
    items_json: Mapped[list[dict[str, Any]]] = mapped_column(
        MutableList.as_mutable(JSON), default=list
    )

    # Non-PII geographic fields (orig from frozen /v1/ndr snapshot; current updated after POST /address)
    orig_city: Mapped[str] = mapped_column(String(128), default="")
    orig_pincode: Mapped[str] = mapped_column(String(16), default="")
    current_city: Mapped[str] = mapped_column(String(128), default="")
    current_pincode: Mapped[str] = mapped_column(String(16), default="")
    preferred_language: Mapped[str | None] = mapped_column(String(16), nullable=True)

    # Masked label safe for Ops Console queue & logs (e.g. "K*** S*** (******1521)")
    customer_masked_label: Mapped[str] = mapped_column(String(128), default="Customer")

    # Separate TMS shipment status vs NDR status (probes proved /address, /payment-mode, /opt-out keep NDR open)
    tms_status: Mapped[str] = mapped_column(String(32), default="NDR", index=True)
    ndr_status: Mapped[str] = mapped_column(String(16), default="open", index=True)
    opted_out: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    payment_link: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_attempt_json: Mapped[dict[str, Any] | None] = mapped_column(
        MutableDict.as_mutable(JSON), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class Conversation(Base):
    __tablename__ = "conversations"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid4())
    )
    awb: Mapped[str] = mapped_column(
        String(64), ForeignKey("shipments.awb", ondelete="CASCADE"), index=True
    )
    # Scoped per conversation so /api/eval/conversations works with any tenant key
    tms_api_key: Mapped[str] = mapped_column(String(256))

    language: Mapped[str] = mapped_column(String(16), default="en", index=True)
    # active | awaiting_confirm | resolved | opted_out | closed_abusive | needs_human
    status: Mapped[str] = mapped_column(String(32), default="active", index=True)
    # reattempt | address_update | prepaid | rto | opt_out | close_politely | no_reply | manual_ops
    outcome_action: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    rescued: Mapped[bool] = mapped_column(Boolean, default=False, index=True)

    human_takeover: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    needs_human: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    escalation_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Mutable JSON state machine buckets (auto-tracked by SQLAlchemy on in-place edits)
    agent_state: Mapped[dict[str, Any]] = mapped_column(
        MutableDict.as_mutable(JSON), default=dict
    )
    pending_action: Mapped[str | None] = mapped_column(String(32), nullable=True)
    pending_payload_json: Mapped[dict[str, Any] | None] = mapped_column(
        MutableDict.as_mutable(JSON), nullable=True
    )
    collected_slots_json: Mapped[dict[str, Any]] = mapped_column(
        MutableDict.as_mutable(JSON), default=dict
    )
    committed_actions_json: Mapped[list[str]] = mapped_column(
        MutableList.as_mutable(JSON), default=list
    )
    retry_counters_json: Mapped[dict[str, int]] = mapped_column(
        MutableDict.as_mutable(JSON), default=dict
    )

    # Local PII vault (raw phone, name, orig_line1, new line1/landmark — NEVER sent to LLM or logs)
    pii_vault_json: Mapped[dict[str, Any]] = mapped_column(
        MutableDict.as_mutable(JSON), default=dict
    )

    # SLA, Reminder & Voice escalation timestamps (max 1 reminder)
    first_contacted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    reminder_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    voice_call_triggered_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_customer_msg_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_agent_msg_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Unit economics metering (G1 + Ops KPI: must stay < INR 10 / rescued shipment)
    total_tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    total_tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    est_cost_inr: Mapped[float] = mapped_column(Float, default=0.0)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        Index("ix_conversations_status_updated", "status", "updated_at"),
        Index("ix_conversations_reminder_scan", "status", "human_takeover", "reminder_sent_at"),
    )


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    # ai | customer | ops | system
    sender: Mapped[str] = mapped_column(String(16), index=True)

    # PII-free text used for LLM history & audit logs
    masked_text: Mapped[str] = mapped_column(Text)
    # Re-hydrated customer-facing text for WhatsApp Web Chat / Ops Console
    display_text: Mapped[str] = mapped_column(Text)

    intent: Mapped[str | None] = mapped_column(String(32), nullable=True)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TmsWrite(Base):
    """Write-ahead idempotency ledger preventing duplicate TMS mutations under retries/races."""

    __tablename__ = "tms_writes"

    idempotency_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    awb: Mapped[str] = mapped_column(String(64), index=True)
    tms_api_key_hash: Mapped[str] = mapped_column(String(64), index=True)
    action_type: Mapped[str] = mapped_column(String(32), index=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)

    # Internal replay storage only — NEVER pass to LLM prompts or print to logs
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    # in_progress | succeeded | failed_4xx
    status: Mapped[str] = mapped_column(String(24), default="in_progress", index=True)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    response_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)

    attempts: Mapped[int] = mapped_column(Integer, default=1)
    locked_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    __table_args__ = (
        Index("ix_tms_writes_lookup", "awb", "tms_api_key_hash", "action_type", "status"),
    )


class TimelineEvent(Base):
    """Append-only strictly PII-free per-shipment audit trail (M4)."""

    __tablename__ = "timeline_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    awb: Mapped[str] = mapped_column(String(64), index=True)
    conversation_id: Mapped[str | None] = mapped_column(String(36), index=True, nullable=True)
    event_type: Mapped[str] = mapped_column(String(48), index=True)
    detail_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (Index("ix_timeline_awb_created", "awb", "created_at"),)
