from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.orchestrator import ConversationOrchestrator
from app.db.repository import get_conversation, get_shipment, list_messages
from app.db.session import get_db_session
from app.settings import Settings
from app.tms.client import TmsClient
from app.tms.schemas import TmsError

router = APIRouter(prefix="/api/chat", tags=["chat"])


class SandboxChatRequest(BaseModel):
    reason_code: str = "unreachable"
    language: str | None = "en"
    customer_name: str = "Aarav Sharma"
    tms_api_key: str | None = None


class ChatMessageRequest(BaseModel):
    text: str


@router.post("/sandbox")
async def create_sandbox_chat(
    body: SandboxChatRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Create a fresh live TMS sandbox NDR and start a WhatsApp-style rescue chat."""
    settings: Settings = request.app.state.settings
    api_key = (body.tms_api_key or settings.tms_default_api_key or "").strip()
    if not api_key:
        raise HTTPException(
            status_code=400,
            detail="No TMS API key configured. Provide tms_api_key or set TMS_DEFAULT_API_KEY.",
        )

    tms_client: TmsClient = request.app.state.tms_client
    orchestrator: ConversationOrchestrator = request.app.state.orchestrator
    try:
        created_ndr = await tms_client.create_sandbox_ndr(
            api_key,
            reason_code=body.reason_code,
            language=body.language or "en",
            customer_name=body.customer_name,
        )
        started = await orchestrator.start_conversation(
            session,
            awb=created_ndr.awb,
            tms_api_key=api_key,
        )
    except TmsError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    conv_id = started["conversation_id"]
    return {
        "conversation_id": conv_id,
        "awb": created_ndr.awb,
        "chat_url": f"/chat/{conv_id}",
        "messages": started["messages"],
    }


@router.get("/{conversation_id}")
async def get_chat_state(
    conversation_id: str,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Return PII-safe conversation & shipment state for the customer WhatsApp UI."""
    conv = await get_conversation(session, conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    shipment = await get_shipment(session, conv.awb)
    if shipment is None:
        raise HTTPException(status_code=404, detail="Shipment not found")

    msgs = await list_messages(session, conv.id, limit=200)
    return {
        "conversation_id": conv.id,
        "awb": conv.awb,
        "brand": shipment.brand,
        "reason_code": shipment.reason_code,
        "attempt_no": shipment.attempt_no,
        "cod_amount": shipment.cod_amount,
        "payment_mode": shipment.payment_mode,
        "items": list(shipment.items_json or []),
        "orig_city": shipment.orig_city,
        "current_city": shipment.current_city,
        "current_pincode": shipment.current_pincode,
        "status": conv.status,
        "outcome_action": conv.outcome_action,
        "tms_status": shipment.tms_status,
        "ndr_status": shipment.ndr_status,
        "payment_link": shipment.payment_link,
        "human_takeover": conv.human_takeover,
        "language": conv.language,
        "messages": [
            {
                "id": m.id,
                "sender": m.sender,
                "text": m.display_text,
                "created_at": m.created_at.isoformat() if m.created_at else None,
            }
            for m in msgs
        ],
    }


@router.post("/{conversation_id}/messages")
async def post_chat_message(
    conversation_id: str,
    body: ChatMessageRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Send a customer message through the orchestrator and return updated status & replies."""
    orchestrator: ConversationOrchestrator = request.app.state.orchestrator
    try:
        result = await orchestrator.handle_customer_message(
            session,
            conversation_id=conversation_id,
            text=body.text,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    conv = await get_conversation(session, conversation_id)
    shipment = await get_shipment(session, conv.awb) if conv is not None else None
    return {
        "messages": result["messages"],
        "status": conv.status if conv is not None else None,
        "outcome_action": conv.outcome_action if conv is not None else None,
        "payment_link": shipment.payment_link if shipment is not None else None,
    }
