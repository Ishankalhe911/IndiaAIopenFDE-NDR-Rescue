from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Literal

from app.safety.dates import (
    IST_TZ,
    get_ist_today,
    get_valid_reattempt_dates,
    to_ist_datetime,
    valid_reattempt_dates,
)

__all__ = [
    "IST_TZ",
    "DateValidationResult",
    "SlotName",
    "get_ist_today",
    "get_valid_reattempt_dates",
    "normalize_slot",
    "resolve_reattempt_date",
    "valid_reattempt_dates",
    "validate_pincode_format",
]

SlotName = Literal["morning", "afternoon", "evening"]

_PINCODE_FORMAT_RE = re.compile(r"^[1-9]\d{5}$")

_SLOT_MAP: dict[str, SlotName] = {
    # English
    "morning": "morning",
    "am": "morning",
    "a.m.": "morning",
    "afternoon": "afternoon",
    "noon": "afternoon",
    "midday": "afternoon",
    "evening": "evening",
    "pm": "evening",
    "p.m.": "evening",
    # Hinglish
    "subah": "morning",
    "subha": "morning",
    "savere": "morning",
    "dopahar": "afternoon",
    "dophar": "afternoon",
    "dopehar": "afternoon",
    "shaam": "evening",
    "sham": "evening",
    # Hindi Devanagari
    "सुबह": "morning",
    "सवेरे": "morning",
    "दोपहर": "afternoon",
    "शाम": "evening",
    # Tamil
    "காலை": "morning",
    "மதியம்": "afternoon",
    "மாலை": "evening",
}


@dataclass
class DateValidationResult:
    valid: bool
    resolved_date: date | None = None
    date_iso: str | None = None
    error_code: Literal["SUNDAY", "TOO_FAR", "IN_PAST", "INVALID_FORMAT", "MISSING"] | None = None
    suggested_dates: list[str] = field(default_factory=list)


_to_ist_datetime = to_ist_datetime


def resolve_reattempt_date(
    *,
    day_offset: int | None = None,
    date_iso: str | None = None,
    now_ist: datetime | None = None,
    max_days: int = 3,
) -> DateValidationResult:
    """Resolve and validate a requested re-attempt date against IST window and Sunday rules."""
    today = get_ist_today(now_ist)
    suggested = [d.isoformat() for d in get_valid_reattempt_dates(now_ist=now_ist, max_days=max_days)]

    target: date
    if date_iso is not None and date_iso.strip():
        try:
            target = date.fromisoformat(date_iso.strip())
        except ValueError:
            return DateValidationResult(
                valid=False,
                error_code="INVALID_FORMAT",
                suggested_dates=suggested,
            )
    elif day_offset is not None:
        target = today + timedelta(days=day_offset)
    else:
        return DateValidationResult(
            valid=False,
            error_code="MISSING",
            suggested_dates=suggested,
        )

    if target < today:
        return DateValidationResult(
            valid=False,
            resolved_date=target,
            date_iso=target.isoformat(),
            error_code="IN_PAST",
            suggested_dates=suggested,
        )

    if (target - today).days > max_days:
        return DateValidationResult(
            valid=False,
            resolved_date=target,
            date_iso=target.isoformat(),
            error_code="TOO_FAR",
            suggested_dates=suggested,
        )

    if target.weekday() == 6:
        return DateValidationResult(
            valid=False,
            resolved_date=target,
            date_iso=target.isoformat(),
            error_code="SUNDAY",
            suggested_dates=suggested,
        )

    return DateValidationResult(
        valid=True,
        resolved_date=target,
        date_iso=target.isoformat(),
        error_code=None,
        suggested_dates=suggested,
    )


def normalize_slot(raw: str | None) -> SlotName | None:
    """Normalize multilingual delivery slot phrases to morning | afternoon | evening."""
    if not raw or not raw.strip():
        return None
    cleaned = raw.strip().casefold()
    if cleaned in _SLOT_MAP:
        return _SLOT_MAP[cleaned]
    for token, canonical in _SLOT_MAP.items():
        if token.isascii():
            # Word-boundary match avoids "am" matching inside "shaam"/"sham".
            if re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", cleaned):
                return canonical
        elif token in cleaned:
            return canonical
    return None


def validate_pincode_format(raw: str | None) -> tuple[bool, str | None, str | None]:
    """Validate strict 6-digit Indian pincode format (^[1-9]\\d{5}$)."""
    if raw is None or not str(raw).strip():
        return False, None, "MISSING"
    cleaned = str(raw).strip()
    if not _PINCODE_FORMAT_RE.match(cleaned):
        return False, cleaned, "INVALID_FORMAT"
    return True, cleaned, None
