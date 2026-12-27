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
    "detect_explicit_invalid_date",
    "extract_unique_slot",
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


_SKIP_UNIQUE_SLOT_TOKENS: frozenset[str] = frozenset({"am", "a.m.", "pm", "p.m."})
_CLOCK_TIME_SLOT_RE = re.compile(
    r"(?<![a-z0-9])(1[0-2]|0?[1-9])(?::[0-5]\d)?\s*(a\.?m\.?|p\.?m\.?)(?![a-z0-9])",
    re.IGNORECASE,
)


def extract_unique_slot(text: str | None) -> SlotName | None:
    """Return the canonical slot if text mentions exactly one distinct slot, else None."""
    if not text or not text.strip():
        return None
    cleaned = text.strip().casefold()
    found: set[SlotName] = set()
    for token, canonical in _SLOT_MAP.items():
        if token in _SKIP_UNIQUE_SLOT_TOKENS:
            continue
        if token.isascii():
            if re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", cleaned):
                found.add(canonical)
        elif token in cleaned:
            found.add(canonical)

    for match in _CLOCK_TIME_SLOT_RE.finditer(cleaned):
        hour = int(match.group(1))
        meridiem = match.group(2).casefold()
        if meridiem.startswith("a"):
            found.add("morning")
        elif meridiem.startswith("p"):
            if hour in (12, 1, 2, 3, 4):
                found.add("afternoon")
            elif hour in (5, 6, 7, 8, 9, 10, 11):
                found.add("evening")

    return next(iter(found)) if len(found) == 1 else None


def validate_pincode_format(raw: str | None) -> tuple[bool, str | None, str | None]:
    """Validate strict 6-digit Indian pincode format (^[1-9]\\d{5}$)."""
    if raw is None or not str(raw).strip():
        return False, None, "MISSING"
    cleaned = str(raw).strip()
    if not _PINCODE_FORMAT_RE.match(cleaned):
        return False, cleaned, "INVALID_FORMAT"
    return True, cleaned, None


_INVALID_SUNDAY_RE = re.compile(
    r"(?:\b(?:sunday|ravivar|itwar)\b|रविवार|इतवार|ஞாயிறு)",
    re.IGNORECASE,
)
_INVALID_TODAY_RE = re.compile(
    r"(?:\b(?:today|aaj)\b|आज|இன்று)",
    re.IGNORECASE,
)
_VALID_DAY_TOKEN_RE = re.compile(
    r"(?:\b(?:tomorrow|kal|parso|monday|mon|tuesday|tue|wednesday|wed|"
    r"thursday|thu|friday|fri|saturday|sat)\b|कल|நாளை)",
    re.IGNORECASE,
)
_MONTH_ABBRS = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"


def _mentions_day_number(text: str, day_num: int) -> bool:
    pat = re.compile(
        rf"(?<![\d₹#])0?{day_num}\s*(?:st|nd|rd|th|tarikh|tareekh|ko|{_MONTH_ABBRS})\b",
        re.IGNORECASE,
    )
    for m in pat.finditer(text):
        prefix = text[max(0, m.start() - 10) : m.start()]
        if re.search(r"(?:rs\.?|inr|₹)\s*$", prefix, re.IGNORECASE):
            continue
        return True
    return False


def detect_explicit_invalid_date(
    text: str,
    valid_dates: list[date],
    today_ist: date,
) -> Literal["sunday", "today"] | None:
    """Detect explicit Sunday/today requests when no valid alternate date is mentioned."""
    if not text or not text.strip():
        return None
    if _VALID_DAY_TOKEN_RE.search(text):
        return None
    if any(_mentions_day_number(text, vd.day) for vd in valid_dates):
        return None
    if _INVALID_SUNDAY_RE.search(text):
        return "sunday"
    if today_ist not in valid_dates and (
        _INVALID_TODAY_RE.search(text) or _mentions_day_number(text, today_ist.day)
    ):
        return "today"
    return None
