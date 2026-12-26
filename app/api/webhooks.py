from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.orchestrator import ConversationOrchestrator
from app.db.session import get_db_session
from app.settings import Settings
from app.tms.ingestion import ingest_ndr_payload
from app.tms.schemas import NdrItem, TmsError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


def _extract_ndr_dict(body: dict[str, Any]) -> dict[str, Any]:
    """Support both flat NDR payloads and nested {'event': ..., 'data': ...} webhook envelopes."""
    if "awb" in body:
        return body
    for key in ("data", "ndr", "payload"):
        nested = body.get(key)
        if isinstance(nested, dict):
            if "awb" in nested:
                return nested
            if isinstance(nested.get("ndr"), dict) and "awb" in nested["ndr"]:
                return nested["ndr"]
    return body


@router.post("/tms")
async def receive_tms_webhook(
    body: dict[str, Any],
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Ingest TMS ndr.created events, dedupe by AWB, and trigger immediate Turn-0 outreach."""
    settings: Settings = request.app.state.settings
    api_key = (
        request.headers.get("X-TMS-API-Key")
        or request.headers.get("x-tms-api-key")
        or settings.tms_default_api_key
    ).strip()
    if not api_key:
        raise HTTPException(
            status_code=400,
            detail="No TMS API key configured (provide X-TMS-API-Key header or TMS_DEFAULT_API_KEY).",
        )

    raw_ndr = _extract_ndr_dict(body)
    try:
        ndr_item = NdrItem.model_validate(raw_ndr)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=f"Invalid NDR webhook payload: {exc.errors()}") from exc

    ingest_res = await ingest_ndr_payload(
        session,
        api_key,
        ndr_item,
        source="webhook",
    )
    await session.commit()

    if not ingest_res.created:
        return {
            "status": "duplicate",
            "awb": ingest_res.shipment.awb,
            "reason": ingest_res.status,
        }

    if ingest_res.shipment.opted_out:
        return {
            "status": "skipped_opted_out",
            "awb": ingest_res.shipment.awb,
        }

    orchestrator: ConversationOrchestrator = request.app.state.orchestrator
    try:
        started = await orchestrator.start_conversation(
            session,
            awb=ingest_res.shipment.awb,
            tms_api_key=api_key,
        )
        return {
            "status": "ingested",
            "awb": ingest_res.shipment.awb,
            "conversation_id": started["conversation_id"],
        }
    except TmsError as exc:
        logger.warning(
            "Webhook ingested awb=%s but Turn-0 outreach failed: %s",
            ingest_res.shipment.awb,
            type(exc).__name__,
        )
        return {
            "status": "ingested_outreach_pending",
            "awb": ingest_res.shipment.awb,
        }
