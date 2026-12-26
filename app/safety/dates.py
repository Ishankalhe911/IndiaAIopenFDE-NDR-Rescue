from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    IST_TZ: timezone | ZoneInfo = ZoneInfo("Asia/Kolkata")
except ZoneInfoNotFoundError:
    # Windows Python without tzdata package: IST is permanently UTC+05:30 (no DST).
    IST_TZ = timezone(timedelta(hours=5, minutes=30))

EVENING_CUTOFF_HOUR_IST = 18


def to_ist_datetime(now_ist: datetime | None = None) -> datetime:
    """Convert an optional timestamp into IST (naive inputs are treated as IST)."""
    if now_ist is None:
        return datetime.now(IST_TZ)
    if now_ist.tzinfo is None:
        return now_ist.replace(tzinfo=IST_TZ)
    return now_ist.astimezone(IST_TZ)


def get_ist_today(now_ist: datetime | None = None) -> date:
    """Return the current calendar date in IST (Asia/Kolkata)."""
    return to_ist_datetime(now_ist).date()


def valid_reattempt_dates(
    now_ist: datetime | None = None,
    max_days: int = 3,
) -> list[date]:
    """Return all non-Sunday dates within the re-attempt window in IST.

    At or after 18:00 IST (6 PM), same-day dispatch has closed so `today_ist`
    is excluded and valid dates begin at `today_ist + 1`.
    """
    ist_dt = to_ist_datetime(now_ist)
    today = ist_dt.date()
    start_offset = 1 if ist_dt.hour >= EVENING_CUTOFF_HOUR_IST else 0
    return [
        candidate
        for offset in range(start_offset, max_days + 1)
        if (candidate := today + timedelta(days=offset)).weekday() != 6
    ]


# Alias used across agent validators and orchestrator
get_valid_reattempt_dates = valid_reattempt_dates
