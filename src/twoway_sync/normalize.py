"""Value normalization.

Airtable and Google Sheets disagree about almost every value: Airtable omits
empty fields and unchecked checkboxes, Sheets returns "" and FALSE; Sheets may
hand back a date as a serial number and a number as 1000.0. If those were
compared raw, every run would see phantom changes and ping-pong them forever.

Everything is therefore converted to one canonical string per value before it
is compared, hashed or stored, and converted back to each side's native form
only when it is written.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

FIELD_TYPES = ("text", "select", "number", "checkbox", "date")

TRUE = "TRUE"
_TRUTHY = {"true", "1", "yes", "y", "x", "✓", "✔", "checked", "on"}
_SHEETS_EPOCH = datetime(1899, 12, 30)


def to_canonical(ftype: str, value: Any) -> str:
    if ftype == "checkbox":
        return _checkbox(value)
    if value is None:
        return ""
    if ftype == "number":
        return _number(value)
    if ftype == "date":
        return _date(value)
    if isinstance(value, list):  # e.g. a multi-value lookup; keep it stable
        return ", ".join(str(v) for v in value)
    return str(value).replace("\r\n", "\n").strip()


def _checkbox(value: Any) -> str:
    if isinstance(value, bool):
        return TRUE if value else ""
    if isinstance(value, (int, float)):
        return TRUE if value else ""
    if value is None:
        return ""
    return TRUE if str(value).strip().lower() in _TRUTHY else ""


def _number(value: Any) -> str:
    if isinstance(value, bool):
        value = int(value)
    if isinstance(value, (int, float)):
        d = Decimal(repr(value))
    else:
        s = str(value).strip().replace(",", "").replace("$", "").replace("€", "").replace("£", "")
        if s == "":
            return ""
        try:
            d = Decimal(s)
        except InvalidOperation:
            return str(value).strip()  # not a number; keep as typed rather than lose it
    if not d.is_finite():
        return str(value).strip()
    if d == d.to_integral_value():
        return str(int(d))
    return format(d.normalize(), "f")


def _date(value: Any) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return (_SHEETS_EPOCH + timedelta(days=float(value))).date().isoformat()
    s = str(value).strip()
    if not s:
        return ""
    try:
        return date.fromisoformat(s[:10]).isoformat()
    except ValueError:
        pass
    for fmt in ("%m/%d/%Y", "%Y/%m/%d", "%d %b %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return s


# --- canonical -> native ------------------------------------------------------


def to_airtable(ftype: str, canon: str) -> Any:
    if ftype == "checkbox":
        return canon == TRUE
    if canon == "":
        return None  # clears the field
    if ftype == "number":
        try:
            d = Decimal(canon)
        except InvalidOperation:
            return canon  # typecast=True lets Airtable try
        return int(d) if d == d.to_integral_value() else float(d)
    return canon


def to_sheets(ftype: str, canon: str) -> Any:
    """Native value for a USER_ENTERED write.

    Text is prefixed with an apostrophe so Sheets stores it literally: a project
    named "=IMPORTXML(...)" stays text (no formula injection), "00123" keeps its
    zeros and "TRUE" stays a word. The apostrophe itself is not stored.
    """
    if ftype == "checkbox":
        return canon == TRUE
    if canon == "":
        return ""
    if ftype == "number":
        try:
            d = Decimal(canon)
        except InvalidOperation:
            return "'" + canon
        return int(d) if d == d.to_integral_value() else float(d)
    if ftype == "date":
        return canon  # ISO dates are parsed into real date cells
    return "'" + canon


# --- timestamps ---------------------------------------------------------------


def parse_timestamp(value: Any) -> datetime | None:
    """Parse a last-modified value into an aware UTC datetime (None if absent)."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # A Sheets date-time serial; assumed to be UTC (the Apps Script writes ISO text instead).
        return (_SHEETS_EPOCH + timedelta(days=float(value))).replace(tzinfo=timezone.utc)
    s = str(value).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def format_timestamp(dt: datetime | None) -> str:
    if dt is None:
        return ""
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
