from __future__ import annotations

from statistics import median
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import and_, case, desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.orchestrator import ConversationOrchestrator
from app.config.brands import get_brand_policy
from app.db.models import Conversation, Shipment, ensure_utc, utcnow
from app.db.repository import (
    add_message,
    get_conversation,
    get_shipment,
    list_messages,
    list_timeline_events,
    record_timeline_event,
)
from app.db.session import get_db_session, get_session_factory
from app.safety.pii_guard import mask_known_pii
from app.services.reminders import sweep_no_reply_conversations
from app.services.voice_caller import VoiceCallAdapter
from app.settings import Settings
from app.tms.client import TmsClient
from app.tms.ingestion import poll_open_ndrs_once
from app.tms.schemas import TmsError, TmsValidationError

router = APIRouter(prefix="/api/ops", tags=["ops"])

COST_CAP_INR = 10.0


class TakeoverRequest(BaseModel):
    takeover: bool


class OpsReplyRequest(BaseModel):
    text: str


class ManualResolveRequest(BaseModel):
    action: Literal["reattempt", "address_update", "prepaid", "rto", "opt_out"]
    date: str | None = None
    slot: str | None = None
    note: str | None = None
    line1: str | None = None
    landmark: str | None = None
    city: str | None = None
    pincode: str | None = None
    reason: str | None = None


class SweepRemindersRequest(BaseModel):
    reminder_delay_seconds: int | None = None
    escalation_delay_seconds: int | None = None


@router.get("/metrics")
async def get_ops_metrics(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Compute real-time pilot KPIs from the database."""
    convs = list((await session.execute(select(Conversation))).scalars().all())
    total = len(convs)
    active = sum(1 for c in convs if c.status in ("active", "awaiting_confirm"))
    resolved = sum(1 for c in convs if c.status == "resolved")
    rescued = sum(1 for c in convs if c.rescued)
    rto = sum(1 for c in convs if c.outcome_action == "rto")
    opt_out = sum(1 for c in convs if c.status == "opted_out" or c.outcome_action == "opt_out")
    needs_human = sum(1 for c in convs if c.needs_human)
    human_takeover = sum(1 for c in convs if c.human_takeover)

    ttr_samples: list[float] = []
    for c in convs:
        if c.status == "resolved" and c.resolved_at and c.first_contacted_at:
            resolved_utc = ensure_utc(c.resolved_at)
            first_utc = ensure_utc(c.first_contacted_at)
            if resolved_utc is not None and first_utc is not None:
                delta = (resolved_utc - first_utc).total_seconds()
                if delta >= 0:
                    ttr_samples.append(delta)

    median_ttr = round(float(median(ttr_samples)), 2) if ttr_samples else 0.0
    total_cost = round(sum(float(c.est_cost_inr or 0.0) for c in convs), 4)
    avg_cost_rescued = round(total_cost / rescued, 4) if rescued > 0 else 0.0
    rescued_rate = round(100.0 * rescued / total, 2) if total > 0 else 0.0

    return {
        "total_conversations": total,
        "active_count": active,
        "resolved_count": resolved,
        "rescued_count": rescued,
        "rescued_rate_pct": rescued_rate,
        "rto_count": rto,
        "opt_out_count": opt_out,
        "needs_human_count": needs_human,
        "human_takeover_count": human_takeover,
        "median_ttr_seconds": median_ttr,
        "total_cost_inr": total_cost,
        "avg_cost_per_rescued_inr": avg_cost_rescued,
        "cost_cap_inr": COST_CAP_INR,
    }


@router.get("/conversations")
async def list_ops_conversations(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    status: str | None = None,
    brand: str | None = None,
    reason_code: str | None = None,
    needs_human: bool | None = None,
    search: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 150,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[dict[str, Any]]:
    """Return paginated PII-masked ops queue: real needs_human first, normal next, no_reply last."""
    queue_rank = case(
        (
            and_(
                Conversation.needs_human.is_(True),
                or_(Conversation.outcome_action.is_(None), Conversation.outcome_action != "no_reply"),
            ),
            0,
        ),
        (Conversation.outcome_action == "no_reply", 2),
        else_=1,
    )
    stmt = (
        select(Conversation, Shipment)
        .join(Shipment, Conversation.awb == Shipment.awb)
        .order_by(queue_rank.asc(), desc(Conversation.updated_at))
    )
    if status:
        if status == "active":
            stmt = stmt.where(Conversation.status.in_(["active", "awaiting_confirm"]))
        elif status == "no_reply":
            stmt = stmt.where(Conversation.outcome_action == "no_reply")
        else:
            stmt = stmt.where(Conversation.status == status)
    if brand:
        stmt = stmt.where(Shipment.brand == brand)
    if reason_code:
        stmt = stmt.where(Shipment.reason_code == reason_code)
    if needs_human is not None:
        stmt = stmt.where(Conversation.needs_human.is_(needs_human))
    if search and search.strip():
        pattern = f"%{search.strip().casefold()}%"
        stmt = stmt.where(
            or_(
                func.lower(Conversation.awb).like(pattern),
                func.lower(Shipment.brand).like(pattern),
            )
        )

    stmt = stmt.limit(limit).offset(offset)
    rows = (await session.execute(stmt)).all()

    out: list[dict[str, Any]] = []
    for conv, ship in rows:
        out.append(
            {
                "conversation_id": conv.id,
                "awb": conv.awb,
                "brand": ship.brand,
                "customer_masked_label": ship.customer_masked_label,
                "reason_code": ship.reason_code,
                "attempt_no": ship.attempt_no,
                "cod_amount": ship.cod_amount,
                "payment_mode": ship.payment_mode,
                "language": conv.language,
                "status": conv.status,
                "outcome_action": conv.outcome_action,
                "rescued": conv.rescued,
                "tms_status": ship.tms_status,
                "ndr_status": ship.ndr_status,
                "needs_human": conv.needs_human,
                "human_takeover": conv.human_takeover,
                "escalation_reason": conv.escalation_reason,
                "est_cost_inr": round(float(conv.est_cost_inr or 0.0), 4),
                "updated_at": conv.updated_at.isoformat() if conv.updated_at else None,
            }
        )
    return out


@router.get("/conversations/{conversation_id}")
async def get_ops_conversation_detail(
    conversation_id: str,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Return full PII-safe conversation transcript, brand policy, and M4 audit timeline."""
    conv = await get_conversation(session, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    ship = await get_shipment(session, conv.awb)
    if ship is None:
        raise HTTPException(status_code=404, detail="Shipment not found")

    msgs = await list_messages(session, conv.id, limit=200)
    events = await list_timeline_events(session, conv.awb)
    policy = get_brand_policy(ship.brand)

    return {
        "conversation_id": conv.id,
        "awb": conv.awb,
        "language": conv.language,
        "status": conv.status,
        "outcome_action": conv.outcome_action,
        "rescued": conv.rescued,
        "needs_human": conv.needs_human,
        "human_takeover": conv.human_takeover,
        "escalation_reason": conv.escalation_reason,
        "total_tokens_in": conv.total_tokens_in,
        "total_tokens_out": conv.total_tokens_out,
        "est_cost_inr": round(float(conv.est_cost_inr or 0.0), 4),
        "first_contacted_at": conv.first_contacted_at.isoformat() if conv.first_contacted_at else None,
        "reminder_sent_at": conv.reminder_sent_at.isoformat() if conv.reminder_sent_at else None,
        "voice_call_triggered_at": conv.voice_call_triggered_at.isoformat() if conv.voice_call_triggered_at else None,
        "resolved_at": conv.resolved_at.isoformat() if conv.resolved_at else None,
        "shipment": {
            "awb": ship.awb,
            "brand": ship.brand,
            "customer_masked_label": ship.customer_masked_label,
            "reason_code": ship.reason_code,
            "courier_remark": ship.courier_remark,
            "attempt_no": ship.attempt_no,
            "payment_mode": ship.payment_mode,
            "cod_amount": ship.cod_amount,
            "items": list(ship.items_json or []),
            "orig_city": ship.orig_city,
            "orig_pincode": ship.orig_pincode,
            "current_city": ship.current_city,
            "current_pincode": ship.current_pincode,
            "tms_status": ship.tms_status,
            "ndr_status": ship.ndr_status,
            "opted_out": ship.opted_out,
            "payment_link": ship.payment_link,
            "next_attempt": dict(ship.next_attempt_json) if ship.next_attempt_json else None,
        },
        "brand_policy": {
            "display_name": policy.display_name,
            "tone": policy.tone,
            "allowed_actions": list(policy.allowed_actions),
            "max_reattempt_days": policy.max_reattempt_days,
            "ops_contact": policy.ops_contact,
        },
        "messages": [
            {
                "id": m.id,
                "sender": m.sender,
                "text": m.display_text,
                "masked_text": m.masked_text,
                "intent": m.intent,
                "created_at": m.created_at.isoformat() if m.created_at else None,
            }
            for m in msgs
        ],
        "timeline_events": [
            {
                "id": e.id,
                "event_type": e.event_type,
                "detail": e.detail_json or {},
                "created_at": e.created_at.isoformat() if e.created_at else None,
            }
            for e in events
        ],
    }


@router.post("/conversations/{conversation_id}/takeover")
async def toggle_human_takeover(
    conversation_id: str,
    body: TakeoverRequest,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    conv = await get_conversation(session, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")

    conv.human_takeover = body.takeover
    await record_timeline_event(
        session,
        awb=conv.awb,
        conversation_id=conv.id,
        event_type="HUMAN_TAKEOVER_ON" if body.takeover else "HUMAN_TAKEOVER_OFF",
        detail={},
    )
    await session.commit()
    return {
        "conversation_id": conv.id,
        "human_takeover": conv.human_takeover,
        "needs_human": conv.needs_human,
    }


@router.post("/conversations/{conversation_id}/reply")
async def send_ops_reply(
    conversation_id: str,
    body: OpsReplyRequest,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    conv = await get_conversation(session, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")

    if not body.text.strip():
        raise HTTPException(status_code=400, detail="Reply text cannot be empty")

    if not conv.human_takeover:
        conv.human_takeover = True
        await record_timeline_event(
            session,
            awb=conv.awb,
            conversation_id=conv.id,
            event_type="HUMAN_TAKEOVER_ON",
            detail={"source": "ops_reply"},
        )

    masked = mask_known_pii(body.text, conv.pii_vault_json)
    msg = await add_message(
        session,
        conversation_id=conv.id,
        sender="ops",
        masked_text=masked,
        display_text=body.text,
        intent="ops_reply",
    )
    conv.last_agent_msg_at = utcnow()
    await record_timeline_event(
        session,
        awb=conv.awb,
        conversation_id=conv.id,
        event_type="OPS_REPLY_SENT",
        detail={},
    )
    await session.commit()
    return {
        "id": msg.id,
        "sender": msg.sender,
        "text": msg.display_text,
        "created_at": msg.created_at.isoformat() if msg.created_at else None,
        "human_takeover": conv.human_takeover,
    }


@router.post("/conversations/{conversation_id}/resolve")
async def manual_ops_resolve(
    conversation_id: str,
    body: ManualResolveRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    conv = await get_conversation(session, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    ship = await get_shipment(session, conv.awb)
    if ship is None:
        raise HTTPException(status_code=404, detail="Shipment not found")

    tms_client: TmsClient = request.app.state.tms_client
    action = body.action
    rescued = False
    tms_resp: dict[str, Any]
    summary_text: str

    try:
        if action == "reattempt":
            if not body.date or not body.slot:
                raise HTTPException(status_code=400, detail="date and slot are required for reattempt")
            tms_resp = await tms_client.schedule_reattempt(
                session,
                conv.tms_api_key,
                conv.awb,
                date=body.date,
                slot=body.slot,
                note=body.note or "",
                conversation_id=conv.id,
            )
            rescued = True
            summary_text = f"Our team scheduled your re-attempt delivery for {body.date} ({body.slot})."
        elif action == "address_update":
            if not body.line1 or not body.pincode:
                raise HTTPException(status_code=400, detail="line1 and pincode are required for address_update")
            tms_resp = await tms_client.update_address(
                session,
                conv.tms_api_key,
                conv.awb,
                line1=body.line1,
                landmark=body.landmark or "",
                city=body.city or ship.orig_city,
                pincode=body.pincode,
                conversation_id=conv.id,
            )
            rescued = True
            summary_text = f"Our team updated your delivery address for pincode {body.pincode}."
        elif action == "prepaid":
            tms_resp = await tms_client.switch_to_prepaid(
                session,
                conv.tms_api_key,
                conv.awb,
                conversation_id=conv.id,
            )
            rescued = True
            link = tms_resp.get("payment_link")
            summary_text = (
                f"Our team switched your order to prepaid. Payment link: {link}"
                if link
                else "Our team switched your order to prepaid."
            )
        elif action == "rto":
            tms_resp = await tms_client.confirm_rto(
                session,
                conv.tms_api_key,
                conv.awb,
                reason=body.reason or "manual_ops_rto",
                conversation_id=conv.id,
            )
            rescued = False
            summary_text = "Our team has initiated return to origin (RTO) for this order."
        else:
            tms_resp = await tms_client.opt_out(
                session,
                conv.tms_api_key,
                conv.awb,
                conversation_id=conv.id,
            )
            rescued = False
            summary_text = "You have been opted out of further messages for this order."
    except TmsValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    except TmsError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    now = utcnow()
    conv.status = "opted_out" if action == "opt_out" else "resolved"
    conv.outcome_action = action
    conv.rescued = rescued
    conv.needs_human = False
    conv.resolved_at = now
    conv.pending_action = None
    conv.pending_payload_json = None
    conv.last_agent_msg_at = now
    if action not in conv.committed_actions_json:
        conv.committed_actions_json.append(action)

    await add_message(
        session,
        conversation_id=conv.id,
        sender="ops",
        masked_text=summary_text,
        display_text=summary_text,
        intent=f"manual_{action}",
    )
    await record_timeline_event(
        session,
        awb=conv.awb,
        conversation_id=conv.id,
        event_type="MANUAL_OPS_RESOLVE",
        detail={"action": action},
    )
    await session.commit()
    return {
        "status": conv.status,
        "outcome_action": conv.outcome_action,
        "rescued": conv.rescued,
        "tms_response": tms_resp,
    }


@router.post("/sweep-reminders")
async def trigger_reminder_sweep(
    request: Request,
    body: SweepRemindersRequest | None = None,
    reminder_delay_seconds: int | None = None,
    escalation_delay_seconds: int | None = None,
) -> dict[str, int]:
    """Run the no-reply reminder & voice-escalation sweeper on demand."""
    settings: Settings = request.app.state.settings
    rem_delay = (
        reminder_delay_seconds
        if reminder_delay_seconds is not None
        else (body.reminder_delay_seconds if body and body.reminder_delay_seconds is not None else settings.reminder_delay_seconds)
    )
    esc_delay = (
        escalation_delay_seconds
        if escalation_delay_seconds is not None
        else (body.escalation_delay_seconds if body and body.escalation_delay_seconds is not None else settings.escalation_delay_seconds)
    )
    return await sweep_no_reply_conversations(
        get_session_factory(),
        reminder_delay_seconds=rem_delay,
        escalation_delay_seconds=esc_delay,
        voice_caller=VoiceCallAdapter(),
    )


@router.post("/poll-now")
async def trigger_poll_now(
    request: Request,
    max_start: Annotated[int, Query(ge=1, le=50)] = 5,
) -> dict[str, int]:
    """Run one TMS open-NDR polling cycle and start up to max_start conversations per click."""
    settings: Settings = request.app.state.settings
    api_key = settings.tms_default_api_key.strip()
    if not api_key:
        raise HTTPException(status_code=400, detail="TMS_DEFAULT_API_KEY is not configured")

    tms_client: TmsClient = request.app.state.tms_client
    orchestrator: ConversationOrchestrator = request.app.state.orchestrator
    session_factory = get_session_factory()
    summary = await poll_open_ndrs_once(session_factory, tms_client, api_key)
    started_count = 0

    async with session_factory() as session:
        # Start conversations for up to max_start open non-opted-out shipments lacking a chat
        subq = select(Conversation.awb)
        new_ships = list(
            (
                await session.execute(
                    select(Shipment).where(
                        Shipment.ndr_status == "open",
                        Shipment.opted_out.is_(False),
                        Shipment.awb.not_in(subq),
                    )
                )
            )
            .scalars()
            .all()
        )
        for ship in new_ships[:max_start]:
            try:
                await orchestrator.start_conversation(session, awb=ship.awb, tms_api_key=api_key)
                started_count += 1
            except TmsError:
                continue

    return {**summary, "conversations_started": started_count}
