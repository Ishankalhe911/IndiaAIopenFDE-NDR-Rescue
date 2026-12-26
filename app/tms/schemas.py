from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

CANONICAL_REASON_CODES: frozenset[str] = frozenset(
    {
        "CUSTOMER_NOT_REACHABLE",
        "ADDRESS_ISSUE",
        "COD_NOT_READY",
        "CUSTOMER_REFUSED",
        "FUTURE_DELIVERY_REQUESTED",
    }
)

_REASON_ALIAS_MAP: dict[str, str] = {
    "unreachable": "CUSTOMER_NOT_REACHABLE",
    "customer_not_reachable": "CUSTOMER_NOT_REACHABLE",
    "wrong_address": "ADDRESS_ISSUE",
    "address_issue": "ADDRESS_ISSUE",
    "cod_not_ready": "COD_NOT_READY",
    "refused": "CUSTOMER_REFUSED",
    "customer_refused": "CUSTOMER_REFUSED",
    "future_delivery": "FUTURE_DELIVERY_REQUESTED",
    "future_delivery_requested": "FUTURE_DELIVERY_REQUESTED",
}

_SANDBOX_DEFAULT_REMARK = "phone switched off, no answer at door"


def normalize_reason_code(raw_reason: str | None) -> str:
    """Map raw/alias TMS reason codes to the 5 canonical UPPER_SNAKE_CASE codes."""
    if not raw_reason:
        return "CUSTOMER_NOT_REACHABLE"
    normalized = raw_reason.strip().lower().replace("-", "_").replace(" ", "_")
    return _REASON_ALIAS_MAP.get(normalized, normalized.upper())


def sanitize_courier_remark(canonical_reason: str, raw_remark: str | None) -> str | None:
    """Drop the sandbox's hardcoded default remark when inconsistent with reason_code."""
    if raw_remark is None:
        return None
    cleaned = raw_remark.strip()
    if not cleaned:
        return None
    if (
        cleaned.casefold() == _SANDBOX_DEFAULT_REMARK
        and canonical_reason != "CUSTOMER_NOT_REACHABLE"
    ):
        return None
    return cleaned


class TmsError(Exception):
    """Base exception for all TMS client failures."""


class TmsValidationError(TmsError):
    """Raised on non-retryable 4xx responses (e.g., SUNDAY, BAD_DATE, BAD_SLOT, NOT_SERVICEABLE)."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        raw_body: dict[str, Any] | None = None,
    ) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        self.raw_body = raw_body
        super().__init__(f"TMS {status_code} {code}: {message}")


class TmsTransientError(TmsError):
    """Raised when retries exhaust on 5xx, 429, timeout, or network errors."""

    def __init__(self, message: str, last_status: int | None = None) -> None:
        self.message = message
        self.last_status = last_status
        super().__init__(message)


class TmsCustomer(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = None
    phone: str | None = None
    preferred_language: str | None = None


class TmsAddress(BaseModel):
    model_config = ConfigDict(extra="ignore")

    line1: str = ""
    landmark: str | None = None
    city: str = ""
    pincode: str = ""


class TmsItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    sku: str = ""
    name: str = ""
    qty: int = 1


class TmsNextAttempt(BaseModel):
    model_config = ConfigDict(extra="ignore")

    date: str
    slot: str


class TmsTimelineEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    at: str
    event: str
    detail: str = ""


class NdrItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    ndr_id: str | None = None
    awb: str
    brand: str = "Unknown"
    reason_code: str
    courier_remark: str | None = None
    attempt_no: int = 1
    attempted_at: str | None = None
    payment_mode: str = "COD"
    cod_amount: int = 0
    customer: TmsCustomer = Field(default_factory=TmsCustomer)
    address: TmsAddress = Field(default_factory=TmsAddress)
    items: list[TmsItem] = Field(default_factory=list)
    status: str | None = None


class NdrListResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    data: list[NdrItem] = Field(default_factory=list)
    page: int = 1
    per_page: int = 50
    total: int = 0
    next_page: int | None = None


class ShipmentDetail(BaseModel):
    model_config = ConfigDict(extra="ignore")

    awb: str
    brand: str | None = None
    status: str = "NDR"
    payment_mode: str = "COD"
    cod_amount: int | None = None
    address: TmsAddress = Field(default_factory=TmsAddress)
    next_attempt: TmsNextAttempt | None = None
    payment_link: str | None = None
    opted_out: bool = False
    timeline: list[TmsTimelineEntry] = Field(default_factory=list)


class PincodeCheckResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    pincode: str
    valid: bool
    serviceable: bool
    city: str | None = None
