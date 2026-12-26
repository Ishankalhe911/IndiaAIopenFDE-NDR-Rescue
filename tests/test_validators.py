from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from app.agent.validators import (
    get_ist_today,
    get_valid_reattempt_dates,
    normalize_slot,
    resolve_reattempt_date,
    validate_pincode_format,
)


def test_utc_to_ist_midnight_rollover():
    utc_late = datetime(2026, 12, 25, 19, 30, tzinfo=UTC)  # 2026-12-26 01:00 IST
    assert get_ist_today(utc_late) == date(2026, 12, 26)

    utc_early = datetime(2026, 12, 25, 18, 29, tzinfo=UTC)  # 2026-12-25 23:59 IST
    assert get_ist_today(utc_early) == date(2026, 12, 25)


def test_friday_ist_sunday_collision_and_suggestions():
    friday_ist = datetime(2026, 12, 25, 10, 0)  # Friday 2026-12-25 IST
    valid_dates = get_valid_reattempt_dates(now_ist=friday_ist, max_days=3)
    assert valid_dates == [date(2026, 12, 25), date(2026, 12, 26), date(2026, 12, 28)]

    res_sun = resolve_reattempt_date(day_offset=2, now_ist=friday_ist, max_days=3)
    assert res_sun.valid is False
    assert res_sun.error_code == "SUNDAY"
    assert res_sun.date_iso == "2026-12-27"
    assert res_sun.suggested_dates == ["2026-12-25", "2026-12-26", "2026-12-28"]

    res_mon = resolve_reattempt_date(day_offset=3, now_ist=friday_ist, max_days=3)
    assert res_mon.valid is True
    assert res_mon.date_iso == "2026-12-28"


def test_date_window_bounds_and_strict_brand_max_days():
    friday_ist = datetime(2026, 12, 25, 10, 0)

    res_far = resolve_reattempt_date(day_offset=4, now_ist=friday_ist, max_days=3)
    assert res_far.valid is False
    assert res_far.error_code == "TOO_FAR"

    res_past = resolve_reattempt_date(day_offset=-1, now_ist=friday_ist, max_days=3)
    assert res_past.valid is False
    assert res_past.error_code == "IN_PAST"

    res_strict = resolve_reattempt_date(day_offset=3, now_ist=friday_ist, max_days=2)
    assert res_strict.valid is False
    assert res_strict.error_code == "TOO_FAR"

    res_bad_fmt = resolve_reattempt_date(date_iso="26/12/2026", now_ist=friday_ist)
    assert res_bad_fmt.valid is False
    assert res_bad_fmt.error_code == "INVALID_FORMAT"

    res_missing = resolve_reattempt_date(now_ist=friday_ist)
    assert res_missing.valid is False
    assert res_missing.error_code == "MISSING"

    res_iso_ok = resolve_reattempt_date(date_iso="2026-12-26", now_ist=friday_ist)
    assert res_iso_ok.valid is True
    assert res_iso_ok.resolved_date == date(2026, 12, 26)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("morning", "morning"),
        ("AM", "morning"),
        ("afternoon", "afternoon"),
        ("noon", "afternoon"),
        ("evening", "evening"),
        ("PM", "evening"),
        ("subah", "morning"),
        ("dopahar", "afternoon"),
        ("shaam", "evening"),
        ("shaam ko bhejo", "evening"),
        ("sham", "evening"),
        ("सुबह", "morning"),
        ("दोपहर", "afternoon"),
        ("शाम", "evening"),
        ("காலை", "morning"),
        ("மதியம்", "afternoon"),
        ("மாலை", "evening"),
        ("midnight", None),
        ("", None),
        (None, None),
    ],
)
def test_normalize_slot_multilingual(raw: str | None, expected: str | None):
    assert normalize_slot(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("411021", (True, "411021", None)),
        (" 560038 ", (True, "560038", None)),
        ("41102", (False, "41102", "INVALID_FORMAT")),
        ("011021", (False, "011021", "INVALID_FORMAT")),
        ("4110211", (False, "4110211", "INVALID_FORMAT")),
        ("abc123", (False, "abc123", "INVALID_FORMAT")),
        ("", (False, None, "MISSING")),
        (None, (False, None, "MISSING")),
    ],
)
def test_validate_pincode_format(raw: str | None, expected: tuple[bool, str | None, str | None]):
    assert validate_pincode_format(raw) == expected
