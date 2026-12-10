"""Values that look different on each side but mean the same thing must compare equal."""

from datetime import datetime, timezone

import pytest

from twoway_sync.normalize import parse_timestamp, to_airtable, to_canonical, to_sheets


@pytest.mark.parametrize(
    "airtable_value, sheets_value",
    [
        (None, ""),  # Airtable omits empty fields; Sheets returns ""
        (1500, 1500.0),  # int vs float
        (1500, "1,500"),  # formatted text
        (0.1, "0.10"),
        (12.5, "$12.50"),
    ],
)
def test_numbers_agree(airtable_value, sheets_value):
    assert to_canonical("number", airtable_value) == to_canonical("number", sheets_value)


@pytest.mark.parametrize("value", [True, "TRUE", "true", "yes", "x", "✓", 1])
def test_checked(value):
    assert to_canonical("checkbox", value) == "TRUE"


@pytest.mark.parametrize("value", [None, False, "", "FALSE", "no", 0])
def test_unchecked_and_missing_are_the_same(value):
    assert to_canonical("checkbox", value) == ""


@pytest.mark.parametrize("value", ["2026-12-08", 46364, 46364.0, "12/8/2026", "2026-12-08T15:30:00.000Z"])
def test_dates_including_sheets_serial_numbers(value):
    assert to_canonical("date", value) == "2026-12-08"


def test_text_trims_and_unifies_line_endings():
    assert to_canonical("text", "  line1\r\nline2 ") == "line1\nline2"


def test_unparseable_number_is_kept_not_lost():
    assert to_canonical("number", "approx 5") == "approx 5"


def test_native_conversions():
    assert to_airtable("number", "1200") == 1200
    assert to_airtable("number", "") is None
    assert to_airtable("checkbox", "") is False
    assert to_sheets("text", "00123") == "'00123"
    assert to_sheets("text", "") == ""
    assert to_sheets("number", "2.5") == 2.5
    assert to_sheets("checkbox", "TRUE") is True


def test_timestamps():
    utc = timezone.utc
    assert parse_timestamp("2026-12-08T09:00:00.000Z") == datetime(2026, 12, 8, 9, tzinfo=utc)
    assert parse_timestamp("2026-12-08T10:00:00+01:00") == datetime(2026, 12, 8, 9, tzinfo=utc)
    assert parse_timestamp("") is None
    assert parse_timestamp("not a date") is None
