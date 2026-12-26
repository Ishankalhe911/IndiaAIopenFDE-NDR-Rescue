from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import Shipment
from app.db.repository import (
    mask_customer_label,
    record_timeline_event,
    upsert_shipment_if_new,
)
from app.tms.client import TmsClient
from app.tms.schemas import NdrItem, normalize_reason_code, sanitize_courier_remark


@dataclass
class IngestResult:
    shipment: Shipment
    status: Literal["ingested", "skipped_existing", "skipped_opted_out"]

    @property
    def created(self) -> bool:
        return self.status == "ingested"


async def ingest_ndr_payload(
    session: AsyncSession,
    api_key: str,
    payload: dict[str, Any] | NdrItem,
    *,
    source: str = "poll",
) -> IngestResult:
    """Normalize and deduplicate an NDR payload into shipments + M4 audit timeline.

    Flushes changes into the caller's session without committing.
    """
    item = payload if isinstance(payload, NdrItem) else NdrItem.model_validate(payload)
    canonical_reason = normalize_reason_code(item.reason_code)
    clean_remark = sanitize_courier_remark(canonical_reason, item.courier_remark)
    masked_label = mask_customer_label(item.customer.name, item.customer.phone)

    shipment, created = await upsert_shipment_if_new(
        session,
        awb=item.awb,
        ndr_id=item.ndr_id,
        tms_api_key=api_key,
        brand=item.brand,
        reason_code=canonical_reason,
        raw_reason_code=item.reason_code,
        courier_remark=clean_remark,
        attempt_no=item.attempt_no,
        attempted_at=item.attempted_at,
        payment_mode=item.payment_mode,
        cod_amount=item.cod_amount,
        items=[it.model_dump() for it in item.items],
        orig_city=item.address.city,
        orig_pincode=item.address.pincode,
        preferred_language=item.customer.preferred_language,
        customer_masked_label=masked_label,
        tms_status="NDR",
        ndr_status=item.status or "open",
        opted_out=False,
    )

    if not created:
        if shipment.opted_out:
            return IngestResult(shipment=shipment, status="skipped_opted_out")
        return IngestResult(shipment=shipment, status="skipped_existing")

    await record_timeline_event(
        session,
        awb=shipment.awb,
        event_type="NDR_INGESTED",
        detail={
            "source": source,
            "reason_code": canonical_reason,
            "brand": item.brand,
            "attempt_no": item.attempt_no,
        },
    )
    return IngestResult(shipment=shipment, status="ingested")


async def poll_open_ndrs_once(
    session_factory: async_sessionmaker[AsyncSession],
    tms_client: TmsClient,
    api_key: str,
    *,
    per_page: int = 50,
) -> dict[str, int]:
    """Fetch all open NDR pages and ingest each item idempotently."""
    summary = {
        "fetched": 0,
        "newly_ingested": 0,
        "skipped_existing": 0,
        "skipped_opted_out": 0,
    }
    async for item in tms_client.iter_all_open_ndrs(api_key, per_page=per_page):
        summary["fetched"] += 1
        async with session_factory() as session:
            result = await ingest_ndr_payload(
                session,
                api_key,
                item,
                source="poll",
            )
            await session.commit()
        if result.status == "ingested":
            summary["newly_ingested"] += 1
        elif result.status == "skipped_opted_out":
            summary["skipped_opted_out"] += 1
        else:
            summary["skipped_existing"] += 1
    return summary
