"""Fake API backends for the real adapters: a gspread-like worksheet and an Airtable HTTP session."""

from __future__ import annotations

import re
from typing import Any

# ---------------------------------------------------------------- Google Sheets


def _parse_a1(ref: str) -> tuple[int, int]:
    m = re.fullmatch(r"([A-Z]+)(\d+)", ref)
    assert m, ref
    col = 0
    for ch in m.group(1):
        col = col * 26 + (ord(ch) - 64)
    return int(m.group(2)), col


def user_entered(value: Any) -> Any:
    """Roughly what Sheets stores for a USER_ENTERED value."""
    if not isinstance(value, str):
        return value
    if value.startswith("'"):
        return value[1:]  # literal text; the apostrophe is not stored
    if value.upper() in ("TRUE", "FALSE"):
        return value.upper() == "TRUE"
    try:
        f = float(value)
        return int(f) if f.is_integer() else f
    except ValueError:
        return value


class FakeWorksheet:
    def __init__(self, rows: list[list[Any]], title: str = "Projects"):
        self.cells = [list(r) for r in rows]
        self.title = title
        self.id = 0
        self.spreadsheet = self  # deleteDimension goes through spreadsheet.batch_update
        self.calls: list[str] = []
        self.raw_writes: list[Any] = []  # values exactly as the adapter sent them
        self.row_count = 1000  # grid size, like a new Google Sheet

    def add_rows(self, n: int) -> None:
        self.calls.append("add_rows")
        self.row_count += n

    def get_values(self, **_: Any) -> list[list[Any]]:
        self.calls.append("get_values")
        width = max((len(r) for r in self.cells), default=0)
        return [r + [""] * (width - len(r)) for r in self.cells]

    def _set(self, row: int, col: int, value: Any) -> None:
        while len(self.cells) < row:
            self.cells.append([])
        r = self.cells[row - 1]
        while len(r) < col:
            r.append("")
        r[col - 1] = user_entered(value)

    def batch_update(self, data: Any, value_input_option: str | None = None) -> None:
        if isinstance(data, dict):  # Spreadsheet.batch_update
            self.calls.append("spreadsheet.batch_update")
            for req in data["requests"]:
                del self.cells[req["deleteDimension"]["range"]["startIndex"]]
                self.row_count -= 1
            return
        self.calls.append("batch_update")
        assert value_input_option == "USER_ENTERED"
        for d in data:
            row, col = _parse_a1(d["range"].split(":")[0])
            assert row <= self.row_count, f"{d['range']} exceeds grid limits"
            for offset, value in enumerate(d["values"][0]):
                self.raw_writes.append(value)
                self._set(row, col + offset, value)

    def append_rows(self, rows: list[list[Any]], value_input_option: str | None = None, table_range: str | None = None) -> None:
        self.calls.append("append_rows")
        for row in rows:
            self.raw_writes.extend(row)
            self.cells.append([user_entered(v) for v in row])

    # helpers for assertions
    def header(self) -> list[str]:
        return [str(h) for h in self.cells[0]]

    def column(self, name: str) -> list[Any]:
        i = self.header().index(name)
        return [r[i] if i < len(r) else "" for r in self.cells[1:]]

    def row_where(self, name: str, value: Any) -> dict[str, Any]:
        i = self.header().index(name)
        for r in self.cells[1:]:
            if i < len(r) and r[i] == value:
                return dict(zip(self.header(), r + [""] * (len(self.header()) - len(r))))
        raise KeyError(value)


# --------------------------------------------------------------------- Airtable


class FakeResponse:
    def __init__(self, status: int, payload: Any = None):
        self.status_code = status
        self._payload = payload or {}
        self.text = str(payload)
        self.headers: dict[str, str] = {}

    def json(self) -> Any:
        return self._payload


class FakeAirtable:
    """Implements the slice of the Airtable REST API the adapter uses, with its limits."""

    def __init__(self, records: list[dict[str, Any]] | None = None, known_fields: set[str] | None = None):
        self.headers: dict[str, str] = {}
        self.records: dict[str, dict[str, Any]] = {}
        self._next = 1
        for fields in records or []:
            self._create(fields)
        self.requests: list[tuple[str, Any, Any]] = []
        self.rate_limit_next = 0  # respond 429 to this many upcoming requests
        self.known_fields = known_fields

    def _create(self, fields: dict[str, Any]) -> dict[str, Any]:
        rid = f"rec{self._next:05d}"
        self._next += 1
        self.records[rid] = {k: v for k, v in fields.items() if v not in (None, False, "")}
        return {"id": rid, "createdTime": "2026-12-08T09:00:00.000Z", "fields": dict(self.records[rid])}

    def _update(self, rid: str, fields: dict[str, Any]) -> dict[str, Any]:
        rec = self.records[rid]
        for k, v in fields.items():
            if v in (None, False, ""):  # Airtable omits empty values
                rec.pop(k, None)
            else:
                rec[k] = v
        return {"id": rid, "fields": dict(rec)}

    def request(self, method: str, url: str, params: Any = None, json: Any = None, timeout: Any = None) -> FakeResponse:
        self.requests.append((method, params, json))
        if self.rate_limit_next:
            self.rate_limit_next -= 1
            return FakeResponse(429, {"error": "RATE_LIMIT_REACHED"})
        if method == "GET":
            p = dict(params)
            wanted = [v for k, v in params if k == "fields[]"]
            if self.known_fields is not None and (unknown := set(wanted) - self.known_fields):
                return FakeResponse(422, {"error": {"type": "UNKNOWN_FIELD_NAME", "message": sorted(unknown)}})
            size = int(p.get("pageSize", 100))
            start = int(p.get("offset", 0))
            ids = list(self.records)
            page = [
                {"id": rid, "createdTime": "2026-12-08T09:00:00.000Z",
                 "fields": {k: v for k, v in self.records[rid].items() if k in wanted}}
                for rid in ids[start : start + size]
            ]
            out: dict[str, Any] = {"records": page}
            if start + size < len(ids):
                out["offset"] = str(start + size)
            return FakeResponse(200, out)
        if method in ("POST", "PATCH"):
            recs = json["records"]
            if len(recs) > 10:
                return FakeResponse(422, {"error": "too many records"})
            if method == "POST":
                return FakeResponse(200, {"records": [self._create(r["fields"]) for r in recs]})
            return FakeResponse(200, {"records": [self._update(r["id"], r["fields"]) for r in recs]})
        if method == "DELETE":
            ids = [v for k, v in params if k == "records[]"]
            if len(ids) > 10:
                return FakeResponse(422, {"error": "too many records"})
            for rid in ids:
                del self.records[rid]
            return FakeResponse(200, {"records": [{"id": i, "deleted": True} for i in ids]})
        raise AssertionError(method)

    def by_sync_id(self, sid: str) -> dict[str, Any]:
        return next(f for f in self.records.values() if f.get("Sync ID") == sid)
