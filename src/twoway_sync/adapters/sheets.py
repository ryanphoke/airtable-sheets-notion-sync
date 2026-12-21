"""Google Sheets side, via gspread.

Sheets has no record IDs and no per-row modified time, and people insert,
sort and reorder freely. So:

* Columns are found by header name, never by position; reordering is harmless.
* Rows are found by their Sync ID, re-read right before writing. Row numbers
  from the earlier fetch are never trusted, because someone may have sorted or
  inserted rows in the seconds between reading and writing.
* A row that has no ID yet is found again by a fingerprint of its contents.
* "Last Modified" is stamped by a small Apps Script onEdit trigger
  (apps_script/last_modified.gs) when a person edits; the sync stamps it when
  it writes. onEdit doesn't fire for API writes, so the two don't loop.
* Every call goes through a token bucket under the 60-requests-per-minute quota,
  and a whole run needs only a handful of calls: one read and one batched
  write per phase.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Callable, Sequence

from twoway_sync.config import Schema, SheetsConfig
from twoway_sync.models import IdAssignment, LogEntry, SideOps, SourceRecord, Write
from twoway_sync.normalize import format_timestamp, parse_timestamp, to_canonical, to_sheets
from twoway_sync.ratelimit import RateLimiter, with_retries

log = logging.getLogger(__name__)

USER_ENTERED = "USER_ENTERED"


class SheetSchemaError(RuntimeError):
    pass


def col_letter(n: int) -> str:
    """1 -> A, 27 -> AA."""
    s = ""
    while n:
        n, rem = divmod(n - 1, 26)
        s = chr(65 + rem) + s
    return s


def a1(row: int, col: int) -> str:
    return f"{col_letter(col)}{row}"


def fingerprint(row: Sequence[Any]) -> str:
    cells = [str(c) for c in row]
    while cells and cells[-1] == "":
        cells.pop()
    return hashlib.sha1(json.dumps(cells).encode()).hexdigest()


def _cell(row: Sequence[Any], idx: int) -> Any:
    return row[idx] if idx < len(row) else ""


def _blank(row: Sequence[Any]) -> bool:
    """True for an empty row. An unticked checkbox reads back as FALSE, so a
    column of pre-inserted checkboxes must not turn empty rows into records."""
    return all(c is None or c is False or c == "" for c in row)


class SheetsSide:
    name = "sheets"
    label = "Google Sheets"

    def __init__(
        self,
        worksheet: Any,
        schema: Schema,
        *,
        limiter: RateLimiter | None = None,
        sleep: Callable[[float], None] | None = None,
    ):
        self.ws = worksheet
        self.schema = schema
        self.col = schema.columns(self.name)  # field name -> sheet header
        self.limiter = limiter or RateLimiter(50, 60.0, burst=10)
        self._sleep = sleep
        self.request_count = 0

    def call(self, fn: Callable, *args: Any, **kwargs: Any) -> Any:
        def once() -> Any:
            self.limiter.acquire()
            self.request_count += 1
            return fn(*args, **kwargs)

        extra = {"sleep": self._sleep} if self._sleep else {}
        return with_retries(once, what=f"Sheets {getattr(fn, '__name__', 'call')}", **extra)

    # -- reading --------------------------------------------------------------------

    def _read(self) -> tuple[dict[str, int], list[list[Any]]]:
        """Return (header name -> 0-based column, data rows). Row i of the list is sheet row i + 2."""
        values = self.call(
            self.ws.get_values,
            value_render_option="UNFORMATTED_VALUE",
            date_time_render_option="SERIAL_NUMBER",
        )
        if not values:
            raise SheetSchemaError(f"worksheet {self.ws.title!r} is empty; it needs a header row")
        return self._columns(values[0]), values[1:]

    def _columns(self, header: Sequence[Any]) -> dict[str, int]:
        cols: dict[str, int] = {}
        for i, h in enumerate(header):
            name = str(h).strip()
            if not name:
                continue
            if name in cols:
                raise SheetSchemaError(f"header {name!r} appears twice in {self.ws.title!r}")
            cols[name] = i
        s = self.schema
        required = [s.id_field, *self.col.values()] + ([s.modified_field] if s.modified_field else [])
        missing = [c for c in required if c not in cols]
        if missing:
            raise SheetSchemaError(f"worksheet {self.ws.title!r} is missing column(s): {', '.join(missing)}")
        return cols

    def fetch(self) -> list[SourceRecord]:
        s = self.schema
        cols, rows = self._read()
        out = []
        for i, row in enumerate(rows, start=2):
            if _blank(row):
                continue
            fields = {spec.name: to_canonical(spec.type, _cell(row, cols[self.col[spec.name]])) for spec in s.compare_specs}
            sid = str(_cell(row, cols[s.id_field])).strip() or None
            modified = parse_timestamp(_cell(row, cols[s.modified_field])) if s.modified_field else None
            out.append(SourceRecord(sid, fields, modified, ref=(i, fingerprint(row))))
        return out

    # -- writing --------------------------------------------------------------------

    def assign_ids(self, assignments: Sequence[IdAssignment]) -> list[str]:
        cols, rows = self._read()
        prints = {i: fingerprint(row) for i, row in enumerate(rows, start=2) if not _blank(row)}
        claimed: set[int] = set()
        failed: list[str] = []
        data = []
        id_col = cols[self.schema.id_field] + 1
        for a in assignments:
            row_no, fp = a.ref
            if prints.get(row_no) == fp and row_no not in claimed:
                target = row_no
            else:  # the row moved (sort / insert above it); find it by content
                target = next((r for r, p in prints.items() if p == fp and r not in claimed), None)
            if target is None:
                failed.append(a.sync_id)  # edited or deleted mid-run; retried next run
                continue
            claimed.add(target)
            data.append({"range": a1(target, id_col), "values": [["'" + a.sync_id]]})
        if data:
            self.call(self.ws.batch_update, data, value_input_option=USER_ENTERED)
        return failed

    def apply(self, ops: SideOps) -> None:
        s = self.schema
        cols, rows = self._read()
        row_of: dict[str, int] = {}
        for i, row in enumerate(rows, start=2):
            sid = str(_cell(row, cols[s.id_field])).strip()
            if sid and sid not in row_of:
                row_of[sid] = i

        # 1. Updates: one batched call, cell by cell, so untouched cells (and any
        #    columns the sync doesn't know about) are left alone.
        data = []
        for w in ops.updates:
            r = row_of.get(w.sync_id)
            if r is None:
                log.warning("Sheets: row for %s disappeared before it could be updated; skipping", w.sync_id)
                continue
            for name, value in w.fields.items():
                data.append({"range": a1(r, cols[self.col[name]] + 1), "values": [[to_sheets(s.type_of(name), value)]]})
            if s.modified_field:
                data.append({"range": a1(r, cols[s.modified_field] + 1), "values": [[self._stamp(w)]]})
        if data:
            self.call(self.ws.batch_update, data, value_input_option=USER_ENTERED)

        # 2. Hard deletes, bottom-up in one request so row numbers don't shift under us.
        doomed = sorted({row_of[sid] for sid in ops.deletes if sid in row_of}, reverse=True)
        if doomed:
            requests = [
                {"deleteDimension": {"range": {"sheetId": self.ws.id, "dimension": "ROWS",
                                               "startIndex": r - 1, "endIndex": r}}}
                for r in doomed
            ]
            self.call(self.ws.spreadsheet.batch_update, {"requests": requests})

        # 3. Creates, written into the empty rows right after the last record.
        #    (Not append_rows: Sheets appends after the last *non-empty* cell, and
        #    pre-inserted checkboxes count, so new rows would land far below.)
        #    Row numbers here are from the read just above; deletes only remove
        #    rows above `start`, so shift it up by that many.
        if ops.creates:
            width = max(cols.values()) + 1
            last = max((i for i, row in enumerate(rows, start=2) if not _blank(row)), default=1)
            start = last + 1 - len(doomed)
            end = start + len(ops.creates) - 1
            grid_rows = getattr(self.ws, "row_count", None)
            if isinstance(grid_rows, int) and end > grid_rows - len(doomed):
                self.call(self.ws.add_rows, end - (grid_rows - len(doomed)))
            data = [
                {"range": f"A{r}:{col_letter(width)}{r}", "values": [self._row(w, cols, width)]}
                for r, w in zip(range(start, end + 1), ops.creates)
            ]
            self.call(self.ws.batch_update, data, value_input_option=USER_ENTERED)

    def _row(self, w: Write, cols: dict[str, int], width: int) -> list[Any]:
        s = self.schema
        row: list[Any] = [""] * width
        row[cols[s.id_field]] = "'" + w.sync_id
        for name, value in w.fields.items():
            row[cols[self.col[name]]] = to_sheets(s.type_of(name), value)
        if s.modified_field:
            row[cols[s.modified_field]] = self._stamp(w)
        return row

    @staticmethod
    def _stamp(w: Write) -> str:
        # Stored as text so it reads back as the same ISO string, time zone included.
        return "'" + format_timestamp(w.modified_at) if w.modified_at else ""


class SheetsLogSink:
    """Appends entries to the "Sync log" tab, creating the tab on first use."""

    def __init__(self, spreadsheet: Any, title: str, side_labels: dict[str, str], call: Callable[..., Any]):
        self.spreadsheet = spreadsheet
        self.title = title
        self.sides = list(side_labels)
        self.labels = side_labels
        self.call = call
        self._ws: Any = None

    @property
    def header(self) -> list[str]:
        return (
            ["Timestamp (UTC)", "Sync ID", "Event", "Field"]
            + [f"{self.labels[n]} value" for n in self.sides]
            + ["Winner", "Details"]
        )

    def _worksheet(self) -> Any:
        if self._ws is None:
            import gspread

            try:
                self._ws = self.call(self.spreadsheet.worksheet, self.title)
            except gspread.WorksheetNotFound:
                self._ws = self.call(self.spreadsheet.add_worksheet, self.title, rows=1000, cols=len(self.header))
                self.call(self._ws.append_row, self.header, value_input_option=USER_ENTERED)
        return self._ws

    def rows(self, entries: Sequence[LogEntry]) -> list[list[str]]:
        def text(v: str) -> str:
            return "'" + v if v else ""

        return [
            [format_timestamp(e.timestamp), text(e.sync_id), e.event, e.field]
            + [text(e.values.get(n, "")) for n in self.sides]
            + [self.labels.get(e.winner, e.winner), e.detail]
            for e in entries
        ]

    def write(self, entries: Sequence[LogEntry]) -> None:
        if entries:
            self.call(self._worksheet().append_rows, self.rows(entries), value_input_option=USER_ENTERED)


def connect(cfg: SheetsConfig, schema: Schema, left_labels: dict[str, str]) -> tuple[SheetsSide, SheetsLogSink]:
    """Open the worksheet with a service account and build the side and its log sink."""
    import gspread

    if cfg.credentials_json:
        gc = gspread.service_account_from_dict(json.loads(cfg.credentials_json))
    elif cfg.credentials_file:
        gc = gspread.service_account(filename=cfg.credentials_file)
    else:
        gc = gspread.service_account()  # ~/.config/gspread/service_account.json

    limiter = RateLimiter(cfg.requests_per_minute, 60.0, burst=10)
    bootstrap = SheetsSide(None, schema, limiter=limiter)
    spreadsheet = bootstrap.call(gc.open_by_key, cfg.spreadsheet_id)
    worksheet = bootstrap.call(spreadsheet.worksheet, cfg.worksheet)
    side = SheetsSide(worksheet, schema, limiter=limiter)
    side.request_count = bootstrap.request_count
    labels = {**left_labels}
    labels.setdefault(side.name, side.label)  # keep the caller's column order
    return side, SheetsLogSink(spreadsheet, cfg.log_worksheet, labels, side.call)
