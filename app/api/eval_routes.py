from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.orchestrator import ConversationOrchestrator
from app.db.session import get_db_session
from app.settings import Settings

router = APIRouter(prefix="/api/eval", tags=["eval"])


class StartConversationRequest(BaseModel):
    awb: str
    tms_api_key: str


class MessageTurnRequest(BaseModel):
    text: str


class MessageOut(BaseModel):
    text: str


class StartConversationResponse(BaseModel):
    conversation_id: str
    messages: list[MessageOut]


class MessageTurnResponse(BaseModel):
    messages: list[MessageOut]


def _require_eval_hooks(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    if not settings.enable_eval_hooks:
        raise HTTPException(status_code=404, detail="Eval hooks are disabled")
    return settings


@router.post("/conversations", response_model=StartConversationResponse)
async def start_eval_conversation(
    body: StartConversationRequest,
    request: Request,
    _settings: Annotated[Settings, Depends(_require_eval_hooks)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> StartConversationResponse:
    orchestrator: ConversationOrchestrator = request.app.state.orchestrator
    result = await orchestrator.start_conversation(
        session,
        awb=body.awb,
        tms_api_key=body.tms_api_key,
    )
    return StartConversationResponse(
        conversation_id=result["conversation_id"],
        messages=[MessageOut(**m) for m in result["messages"]],
    )


@router.post("/conversations/{conversation_id}/messages", response_model=MessageTurnResponse)
async def send_eval_message(
    conversation_id: str,
    body: MessageTurnRequest,
    request: Request,
    _settings: Annotated[Settings, Depends(_require_eval_hooks)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> MessageTurnResponse:
    orchestrator: ConversationOrchestrator = request.app.state.orchestrator
    try:
        result = await orchestrator.handle_customer_message(
            session,
            conversation_id=conversation_id,
            text=body.text,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return MessageTurnResponse(messages=[MessageOut(**m) for m in result["messages"]])
