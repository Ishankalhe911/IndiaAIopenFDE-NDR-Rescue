from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from typing import Any, Self

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Shipment, TmsWrite, ensure_utc, utcnow
from app.db.repository import (
    claim_tms_write,
    mark_tms_write_failed_4xx,
    mark_tms_write_succeeded,
    record_timeline_event,
    release_tms_write_lock,
)
from app.tms.rate_limiter import PerKeyRateLimiter
from app.tms.schemas import (
    NdrItem,
    NdrListResponse,
    PincodeCheckResponse,
    ShipmentDetail,
    TmsTransientError,
    TmsValidationError,
)

logger = logging.getLogger(__name__)

SleepFn = Callable[[float], Awaitable[None]]

_POLL_INTERVAL_SECONDS = 0.1
_POLL_TIMEOUT_SECONDS = 15.0
_BACKOFF_BASE_SECONDS = 0.25
_BACKOFF_CAP_SECONDS = 8.0


def _parse_retry_after(header_value: str | None, default: int = 2) -> int:
    if not header_value:
        return default
    try:
        return max(int(float(header_value.strip())), 0)
    except (ValueError, TypeError):
        return default


def _extract_error_details(resp: httpx.Response) -> tuple[str, str, dict[str, Any] | None]:
    raw_body: dict[str, Any] | None = None
    try:
        parsed = resp.json()
        if isinstance(parsed, dict):
            raw_body = parsed
    except ValueError:
        raw_body = None

    code = f"HTTP_{resp.status_code}"
    message = resp.reason_phrase or "Request rejected by TMS"

    if raw_body is not None:
        err = raw_body.get("error")
        if isinstance(err, dict):
            if isinstance(err.get("code"), str) and err["code"]:
                code = err["code"]
            if isinstance(err.get("message"), str) and err["message"]:
                message = err["message"]
        else:
            if isinstance(raw_body.get("code"), str) and raw_body["code"]:
                code = raw_body["code"]
            if isinstance(raw_body.get("message"), str) and raw_body["message"]:
                message = raw_body["message"]
            elif isinstance(raw_body.get("detail"), str) and raw_body["detail"]:
                message = raw_body["detail"]

    return code, message, raw_body


def _build_safe_ok_detail(
    *,
    action_type: str,
    idempotency_key: str,
    attempts: int,
    payload: dict[str, Any],
    response_body: dict[str, Any],
) -> dict[str, Any]:
    """Build strictly PII-free timeline metadata for successful TMS writes."""
    detail: dict[str, Any] = {
        "action": action_type,
        "idempotency_key": idempotency_key,
        "attempts": attempts,
    }
    if action_type == "reattempt":
        next_att = response_body.get("next_attempt") or {}
        detail["date"] = next_att.get("date") or payload.get("date")
        detail["slot"] = next_att.get("slot") or payload.get("slot")
        detail["tms_status"] = response_body.get("status", "REATTEMPT_SCHEDULED")
    elif action_type == "address":
        addr = response_body.get("address") or {}
        detail["city"] = addr.get("city") or payload.get("city")
        detail["pincode"] = addr.get("pincode") or payload.get("pincode")
        detail["tms_status"] = response_body.get("status", "NDR")
    elif action_type == "prepaid":
        detail["payment_mode"] = response_body.get("payment_mode", "PREPAID_PENDING")
        detail["has_payment_link"] = bool(response_body.get("payment_link"))
    elif action_type == "rto":
        detail["reason"] = payload.get("reason")
        detail["tms_status"] = response_body.get("status", "RTO_CONFIRMED")
    elif action_type == "opt_out":
        detail["opted_out"] = bool(response_body.get("opted_out", True))
    return detail


def _apply_shipment_mirror_update(
    shipment: Shipment | None,
    *,
    action_type: str,
    payload: dict[str, Any],
    response_body: dict[str, Any],
) -> None:
    """Update the live shipment mirror according to the verified TMS closure matrix."""
    if shipment is None:
        return

    if action_type == "reattempt":
        shipment.tms_status = str(response_body.get("status") or "REATTEMPT_SCHEDULED")
        shipment.ndr_status = "closed"
        next_att = response_body.get("next_attempt")
        if isinstance(next_att, dict):
            shipment.next_attempt_json = dict(next_att)
        else:
            shipment.next_attempt_json = {
                "date": payload.get("date"),
                "slot": payload.get("slot"),
            }
    elif action_type == "rto":
        shipment.tms_status = str(response_body.get("status") or "RTO_CONFIRMED")
        shipment.ndr_status = "closed"
    elif action_type == "address":
        addr = response_body.get("address") if isinstance(response_body.get("address"), dict) else {}
        new_city = addr.get("city") or payload.get("city")
        new_pin = addr.get("pincode") or payload.get("pincode")
        if new_city:
            shipment.current_city = str(new_city)
        if new_pin:
            shipment.current_pincode = str(new_pin)
        shipment.ndr_status = "open"
    elif action_type == "prepaid":
        shipment.payment_mode = str(response_body.get("payment_mode") or "PREPAID_PENDING")
        if "payment_link" in response_body:
            shipment.payment_link = response_body.get("payment_link")
        shipment.ndr_status = "open"
    elif action_type == "opt_out":
        shipment.opted_out = bool(response_body.get("opted_out", True))
        shipment.ndr_status = "open"

    shipment.updated_at = utcnow()


class TmsClient:
    """Resilient, rate-limited, write-ahead idempotent async client for the Dellivery TMS API."""

    def __init__(
        self,
        base_url: str,
        rate_limiter: PerKeyRateLimiter,
        *,
        fallback_base_url: str = "",
        max_retries: int = 6,
        http_client: httpx.AsyncClient | None = None,
        sleep_fn: SleepFn = asyncio.sleep,
        timeout: float = 15.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self.base_url = self._base_url
        self._fallback_base_url = fallback_base_url.strip().rstrip("/")
        self._key_base_urls: dict[str, str] = {}
        self.rate_limiter = rate_limiter
        self.max_retries = max_retries
        self._sleep = sleep_fn
        self._owns_client = http_client is None
        self._http = http_client or httpx.AsyncClient(
            base_url=self._base_url,
            timeout=timeout,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._http.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    def _backoff_seconds(self, attempt: int) -> float:
        base = min(_BACKOFF_BASE_SECONDS * (2**attempt), _BACKOFF_CAP_SECONDS)
        return base + random.uniform(0.0, 0.25)

    def _url(self, path: str, base: str | None = None) -> str:
        if path.startswith(("http://", "https://")):
            return path
        if not path.startswith("/"):
            path = "/" + path
        return f"{base or self._base_url}{path}"

    async def _request_with_retry(
        self,
        method: str,
        path: str,
        *,
        api_key: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> tuple[int, dict[str, Any], int]:
        """Execute an HTTP call with per-key rate limiting and retry policy.

        Returns (status_code, parsed_json_dict, attempts_used).
        """
        headers: dict[str, str] = {"Authorization": f"Bearer {api_key}"}
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key

        base = self._key_base_urls.get(api_key, self._base_url)
        tried_fallback = False
        last_status: int | None = None

        for attempt in range(self.max_retries + 1):
            await self.rate_limiter.acquire(api_key)
            attempt_no = attempt + 1
            url = self._url(path, base=base)
            try:
                resp = await self._http.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=headers,
                )
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                last_status = None
                logger.warning(
                    "TMS transport error on %s %s (attempt %d/%d): %s",
                    method,
                    path,
                    attempt_no,
                    self.max_retries + 1,
                    type(exc).__name__,
                )
                if attempt < self.max_retries:
                    await self._sleep(self._backoff_seconds(attempt))
                    continue
                raise TmsTransientError(
                    f"TMS transport error after {attempt_no} attempts: {type(exc).__name__}",
                    last_status=None,
                ) from exc

            status = resp.status_code

            if (
                status == 401
                and self._fallback_base_url
                and not tried_fallback
                and base != self._fallback_base_url
            ):
                tried_fallback = True
                base = self._fallback_base_url
                logger.info(
                    "TMS 401 on %s %s; retrying key against fallback host",
                    method,
                    path,
                )
                await self.rate_limiter.acquire(api_key)
                fb_url = self._url(path, base=base)
                try:
                    resp = await self._http.request(
                        method,
                        fb_url,
                        params=params,
                        json=json_body,
                        headers=headers,
                    )
                    status = resp.status_code
                except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                    last_status = None
                    if attempt < self.max_retries:
                        await self._sleep(self._backoff_seconds(attempt))
                        continue
                    raise TmsTransientError(
                        f"TMS transport error after {attempt_no} attempts: {type(exc).__name__}",
                        last_status=None,
                    ) from exc
                if status != 401:
                    self._key_base_urls[api_key] = self._fallback_base_url

            if 200 <= status < 300:
                try:
                    data = resp.json()
                except ValueError:
                    data = {}
                return status, data if isinstance(data, dict) else {"data": data}, attempt_no

            if status == 429:
                last_status = 429
                retry_after = _parse_retry_after(resp.headers.get("Retry-After"), default=2)
                self.rate_limiter.register_rate_limit(api_key, retry_after)
                logger.warning(
                    "TMS 429 rate limited on %s %s (attempt %d/%d, retry_after=%ds)",
                    method,
                    path,
                    attempt_no,
                    self.max_retries + 1,
                    retry_after,
                )
                if attempt < self.max_retries:
                    continue
                raise TmsTransientError(
                    f"TMS rate limit persisted after {attempt_no} attempts",
                    last_status=429,
                )

            if status >= 500:
                last_status = status
                logger.warning(
                    "TMS %d on %s %s (attempt %d/%d)",
                    status,
                    method,
                    path,
                    attempt_no,
                    self.max_retries + 1,
                )
                if attempt < self.max_retries:
                    await self._sleep(self._backoff_seconds(attempt))
                    continue
                raise TmsTransientError(
                    f"TMS server error {status} after {attempt_no} attempts",
                    last_status=status,
                )

            # All other 4xx responses (400, 404, 422, etc.): ZERO retries.
            code, message, raw_body = _extract_error_details(resp)
            logger.info(
                "TMS %d validation error on %s %s: code=%s",
                status,
                method,
                path,
                code,
            )
            raise TmsValidationError(
                status_code=status,
                code=code,
                message=message,
                raw_body=raw_body,
            )

        raise TmsTransientError(
            f"TMS request exhausted retries on {method} {path}",
            last_status=last_status,
        )

    # ------------------------------------------------------------------
    # Read & Utility Endpoints
    # ------------------------------------------------------------------

    async def list_ndrs(
        self,
        api_key: str,
        *,
        status: str = "open",
        page: int = 1,
        per_page: int = 50,
    ) -> NdrListResponse:
        _, data, _ = await self._request_with_retry(
            "GET",
            "/v1/ndr",
            api_key=api_key,
            params={"status": status, "page": page, "per_page": per_page},
        )
        return NdrListResponse.model_validate(data)

    async def iter_all_open_ndrs(
        self,
        api_key: str,
        *,
        per_page: int = 50,
    ) -> AsyncIterator[NdrItem]:
        page: int | None = 1
        while page is not None:
            resp = await self.list_ndrs(
                api_key,
                status="open",
                page=page,
                per_page=per_page,
            )
            for item in resp.data:
                yield item
            page = resp.next_page

    async def get_ndr_by_awb(self, api_key: str, awb: str) -> NdrItem | None:
        _, data, _ = await self._request_with_retry(
            "GET",
            "/v1/ndr",
            api_key=api_key,
            params={"awb": awb},
        )
        resp = NdrListResponse.model_validate(data)
        return resp.data[0] if resp.data else None

    async def get_shipment(self, api_key: str, awb: str) -> ShipmentDetail:
        _, data, _ = await self._request_with_retry(
            "GET",
            f"/v1/shipments/{awb}",
            api_key=api_key,
        )
        return ShipmentDetail.model_validate(data)

    async def check_pincode(self, api_key: str, pincode: str) -> PincodeCheckResponse:
        _, data, _ = await self._request_with_retry(
            "GET",
            f"/v1/pincodes/{pincode}",
            api_key=api_key,
        )
        return PincodeCheckResponse.model_validate(data)

    async def register_webhook(self, api_key: str, url: str) -> dict[str, Any]:
        _, data, _ = await self._request_with_retry(
            "POST",
            "/v1/webhooks",
            api_key=api_key,
            json_body={"url": url},
        )
        return data

    async def create_sandbox_ndr(
        self,
        api_key: str,
        reason_code: str,
        language: str,
        customer_name: str,
    ) -> NdrItem:
        _, data, _ = await self._request_with_retry(
            "POST",
            "/v1/sandbox/ndr",
            api_key=api_key,
            json_body={
                "reason_code": reason_code,
                "language": language,
                "customer_name": customer_name,
            },
        )
        return NdrItem.model_validate(data)

    # ------------------------------------------------------------------
    # Write-Ahead Idempotent Write Execution
    # ------------------------------------------------------------------

    async def _execute_idempotent_write(
        self,
        session: AsyncSession,
        *,
        api_key: str,
        awb: str,
        action_type: str,
        path: str,
        payload: dict[str, Any],
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        deadline = utcnow() + timedelta(seconds=_POLL_TIMEOUT_SECONDS)

        while True:
            claim = await claim_tms_write(
                session,
                awb=awb,
                tms_api_key=api_key,
                action_type=action_type,
                payload=payload,
            )

            if claim.outcome == "already_succeeded":
                return dict(claim.record.response_json or {})

            if claim.outcome == "in_progress":
                idem_key = claim.record.idempotency_key
                stealable = False
                while utcnow() < deadline:
                    await asyncio.sleep(_POLL_INTERVAL_SECONDS)
                    await session.rollback()
                    res = await session.execute(
                        select(TmsWrite)
                        .where(TmsWrite.idempotency_key == idem_key)
                        .execution_options(populate_existing=True)
                    )
                    row = res.scalar_one_or_none()
                    if row is None:
                        stealable = True
                        break
                    if row.status == "succeeded":
                        return dict(row.response_json or {})
                    if row.status == "failed_4xx":
                        raw_body = row.response_json if isinstance(row.response_json, dict) else None
                        err_msg = "Previous attempt rejected by TMS"
                        if isinstance(raw_body, dict) and isinstance(raw_body.get("error"), dict):
                            err_msg = str(raw_body["error"].get("message") or err_msg)
                        raise TmsValidationError(
                            status_code=row.http_status or 422,
                            code=row.error_code or "VALIDATION_ERROR",
                            message=err_msg,
                            raw_body=raw_body,
                        )
                    locked_until = ensure_utc(row.locked_until)
                    if locked_until is None or locked_until <= utcnow():
                        stealable = True
                        break

                if stealable:
                    continue
                raise TmsTransientError(
                    f"Timed out waiting for in-progress TMS write ({action_type}) on {awb}",
                    last_status=None,
                )

            # outcome == "claimed" -> execute POST with exact idempotency_key across retries
            idem_key = claim.record.idempotency_key
            try:
                http_status, response_body, attempts_used = await self._request_with_retry(
                    "POST",
                    path,
                    api_key=api_key,
                    json_body=payload,
                    idempotency_key=idem_key,
                )
            except TmsValidationError as exc:
                await record_timeline_event(
                    session,
                    awb=awb,
                    conversation_id=conversation_id,
                    event_type="TMS_WRITE_4XX",
                    detail={
                        "action": action_type,
                        "error_code": exc.code,
                        "http_status": exc.status_code,
                        "idempotency_key": idem_key,
                    },
                )
                await mark_tms_write_failed_4xx(
                    session,
                    idempotency_key=idem_key,
                    http_status=exc.status_code,
                    error_code=exc.code,
                    response_body=exc.raw_body,
                )
                raise
            except TmsTransientError as exc:
                await release_tms_write_lock(session, idempotency_key=idem_key)
                await record_timeline_event(
                    session,
                    awb=awb,
                    conversation_id=conversation_id,
                    event_type="TMS_WRITE_FAILED",
                    detail={
                        "action": action_type,
                        "last_status": exc.last_status,
                        "idempotency_key": idem_key,
                    },
                )
                await session.commit()
                raise

            shipment = await session.get(Shipment, awb)
            _apply_shipment_mirror_update(
                shipment,
                action_type=action_type,
                payload=payload,
                response_body=response_body,
            )
            await record_timeline_event(
                session,
                awb=awb,
                conversation_id=conversation_id,
                event_type="TMS_WRITE_OK",
                detail=_build_safe_ok_detail(
                    action_type=action_type,
                    idempotency_key=idem_key,
                    attempts=attempts_used,
                    payload=payload,
                    response_body=response_body,
                ),
            )
            await mark_tms_write_succeeded(
                session,
                idempotency_key=idem_key,
                http_status=http_status,
                response_body=response_body,
                attempts=attempts_used,
            )
            return response_body

    # ------------------------------------------------------------------
    # 5 Idempotent Write Endpoints
    # ------------------------------------------------------------------

    async def schedule_reattempt(
        self,
        session: AsyncSession,
        api_key: str,
        awb: str,
        date: str,
        slot: str,
        note: str = "",
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        return await self._execute_idempotent_write(
            session,
            api_key=api_key,
            awb=awb,
            action_type="reattempt",
            path=f"/v1/shipments/{awb}/reattempt",
            payload={"date": date, "slot": slot, "note": note},
            conversation_id=conversation_id,
        )

    async def update_address(
        self,
        session: AsyncSession,
        api_key: str,
        awb: str,
        line1: str,
        landmark: str,
        city: str,
        pincode: str,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        return await self._execute_idempotent_write(
            session,
            api_key=api_key,
            awb=awb,
            action_type="address",
            path=f"/v1/shipments/{awb}/address",
            payload={
                "line1": line1,
                "landmark": landmark,
                "city": city,
                "pincode": pincode,
            },
            conversation_id=conversation_id,
        )

    async def switch_to_prepaid(
        self,
        session: AsyncSession,
        api_key: str,
        awb: str,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        return await self._execute_idempotent_write(
            session,
            api_key=api_key,
            awb=awb,
            action_type="prepaid",
            path=f"/v1/shipments/{awb}/payment-mode",
            payload={"mode": "prepaid"},
            conversation_id=conversation_id,
        )

    async def confirm_rto(
        self,
        session: AsyncSession,
        api_key: str,
        awb: str,
        reason: str,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        return await self._execute_idempotent_write(
            session,
            api_key=api_key,
            awb=awb,
            action_type="rto",
            path=f"/v1/shipments/{awb}/rto",
            payload={"reason": reason},
            conversation_id=conversation_id,
        )

    async def opt_out(
        self,
        session: AsyncSession,
        api_key: str,
        awb: str,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        return await self._execute_idempotent_write(
            session,
            api_key=api_key,
            awb=awb,
            action_type="opt_out",
            path=f"/v1/shipments/{awb}/opt-out",
            payload={},
            conversation_id=conversation_id,
        )
