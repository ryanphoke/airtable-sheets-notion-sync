"""The Google Sheets adapter against a fake worksheet: headers, row drift, escaping, call budget."""

import pytest

from conftest import T0
from fakes import FakeWorksheet
from twoway_sync.adapters.memory import FakeClock, MemoryLogSink, MemorySide
from twoway_sync.adapters.sheets import SheetSchemaError, SheetsLogSink, SheetsSide, col_letter
from twoway_sync.config import FieldSpec, Schema, Settings
from twoway_sync.engine import SyncEngine
from twoway_sync.models import IdAssignment, SideOps, Write
from twoway_sync.ratelimit import RateLimiter
from twoway_sync.state import StateStore

SCHEMA = Schema(fields=(FieldSpec("Project"), FieldSpec("Budget", "number"), FieldSpec("Due", "date")))
# Deliberately not in schema order, with a column the sync doesn't know about.
HEADER = ["Notes (not synced)", "Budget", "Project", "Sync ID", "Deleted", "Due", "Last Modified"]


def make_side(rows):
    ws = FakeWorksheet([HEADER, *rows])
    side = SheetsSide(ws, SCHEMA, limiter=RateLimiter(10_000, 1.0))
    return ws, side


def make_engine(ws_rows):
    clock = FakeClock(T0)
    ws, sheets = make_side(ws_rows)
    airtable = MemorySide("airtable", SCHEMA, clock)
    engine = SyncEngine(airtable, sheets, StateStore(":memory:"), SCHEMA, Settings(), log_sinks=[MemoryLogSink()], clock=clock)
    return clock, ws, sheets, airtable, engine


def test_col_letter():
    assert [col_letter(n) for n in (1, 26, 27, 52, 703)] == ["A", "Z", "AA", "AZ", "AAA"]


def test_columns_are_found_by_header_name_not_position():
    _, side = make_side([["keep me", 1500.0, "Website", "sync_1", False, 46364, "2026-12-08T09:00:00Z"]])
    [rec] = side.fetch()
    assert rec.sync_id == "sync_1"
    assert rec.fields == {"Project": "Website", "Budget": "1500", "Due": "2026-12-08", "Deleted": ""}
    assert rec.modified_at == T0


def test_missing_column_is_a_clear_error():
    ws = FakeWorksheet([["Project", "Sync ID"]])
    with pytest.raises(SheetSchemaError, match="missing column"):
        SheetsSide(ws, SCHEMA).fetch()


def test_blank_rows_are_skipped():
    _, side = make_side([["", "", "", "", "", "", ""], ["", 5, "Real", "", "", "", ""]])
    assert [r.fields["Project"] for r in side.fetch()] == ["Real"]


def test_id_is_written_to_the_right_row_even_after_rows_shift():
    ws, side = make_side([["", 1, "A", "", "", "", ""], ["", 2, "B", "", "", "", ""]])
    recs = side.fetch()
    # Between reading and writing, someone inserts a row at the top.
    ws.cells.insert(1, ["", 9, "Inserted", "", "", "", ""])
    failed = side.assign_ids([IdAssignment(recs[1].ref, "sync_B"), IdAssignment(recs[0].ref, "sync_A")])

    assert failed == []
    assert ws.row_where("Project", "A")["Sync ID"] == "sync_A"
    assert ws.row_where("Project", "B")["Sync ID"] == "sync_B"
    assert ws.row_where("Project", "Inserted")["Sync ID"] == ""


def test_id_write_reports_failure_when_the_row_was_edited_or_removed():
    ws, side = make_side([["", 1, "A", "", "", "", ""]])
    [rec] = side.fetch()
    ws.cells[1][2] = "A (edited)"
    assert side.assign_ids([IdAssignment(rec.ref, "sync_A")]) == ["sync_A"]


def test_updates_follow_the_id_after_a_sort_and_leave_other_cells_alone():
    ws, side = make_side([
        ["note 1", 1, "A", "sync_A", False, "", ""],
        ["note 2", 2, "B", "sync_B", False, "", ""],
    ])
    side.fetch()
    ws.cells[1:] = list(reversed(ws.cells[1:]))  # sorted descending meanwhile
    side.apply(SideOps(updates=[Write("sync_A", {"Budget": "42"}, T0)]))

    a = ws.row_where("Sync ID", "sync_A")
    assert a["Budget"] == 42 and a["Notes (not synced)"] == "note 1"
    assert a["Last Modified"] == "2026-12-08T09:00:00Z"
    assert ws.row_where("Sync ID", "sync_B")["Budget"] == 2


def test_text_is_written_literally_no_formula_injection():
    ws, side = make_side([])
    side.apply(SideOps(creates=[Write("sync_X", {"Project": "=IMPORTXML(\"http://evil\")", "Budget": "", "Due": "", "Deleted": ""}, T0)]))
    assert "'=IMPORTXML(\"http://evil\")" in ws.raw_writes, "sent with the literal-text prefix"
    assert ws.row_where("Sync ID", "sync_X")["Project"] == "=IMPORTXML(\"http://evil\")"


def test_hard_deletes_remove_the_right_rows_bottom_up():
    ws, side = make_side([[ "", 1, n, f"sync_{n}", "", "", ""] for n in "ABCDE"])
    side.fetch()
    side.apply(SideOps(deletes=["sync_B", "sync_D"]))
    assert ws.column("Project") == ["A", "C", "E"]
    assert ws.calls.count("spreadsheet.batch_update") == 1, "one request for all deletes"


def test_full_sync_through_the_sheets_adapter_uses_few_api_calls():
    clock, ws, sheets, airtable, engine = make_engine([["", "1,200", "From sheets", "", "", "", ""]])
    for i in range(30):
        airtable.add({"Project": f"From airtable {i}", "Budget": str(i)})
    engine.run()

    assert len(ws.cells) - 1 == 31
    sid = ws.row_where("Project", "From sheets")["Sync ID"]
    assert airtable.find(sid).fields["Budget"] == "1200"
    # fetch + (read + write) for IDs + (read + append) for creates
    assert sheets.request_count <= 5

    airtable.edit(sid, {"Budget": "1300"}, at=clock.advance(minutes=1))
    clock.advance(minutes=1)
    engine.run()
    assert ws.row_where("Sync ID", sid)["Budget"] == 1300

    clock.advance(minutes=1)
    before = sheets.request_count
    assert engine.run().is_noop()
    assert sheets.request_count - before == 1, "a quiet run is a single read"


def test_sync_log_rows():
    sink = SheetsLogSink(None, "Sync log", {"airtable": "Airtable", "sheets": "Google Sheets"}, call=lambda f, *a, **k: f(*a, **k))
    from twoway_sync.models import LogEntry

    [row] = sink.rows([LogEntry(T0, "sync_1", "conflict", "Status", {"airtable": "A", "sheets": "B"}, "sheets", "newer")])
    assert sink.header == ["Timestamp (UTC)", "Sync ID", "Event", "Field", "Airtable value", "Google Sheets value", "Winner", "Details"]
    assert row == ["2026-12-08T09:00:00Z", "'sync_1", "conflict", "Status", "'A", "'B", "Google Sheets", "newer"]


CHECKBOX_ONLY = ["", "", "", "", False, "", ""]  # an empty row with an unticked Deleted checkbox


def test_unticked_checkbox_rows_are_not_records():
    # The real setup: checkboxes inserted down the Deleted column to row 1000.
    _, side = make_side([["", 1, "A", "", False, "", ""], ["", 0, "B", "", False, "", ""]] + [CHECKBOX_ONLY] * 997)
    recs = side.fetch()
    assert [r.fields["Project"] for r in recs] == ["A", "B"]
    assert recs[1].fields["Budget"] == "0", "a zero is a value, not a blank"


def test_first_sync_with_a_checkbox_column_creates_nothing_extra():
    clock, ws, sheets, airtable, engine = make_engine(
        [["", 5, "From sheets", "", False, "", ""]] + [CHECKBOX_ONLY] * 998
    )
    for name in ("A", "B", "C"):
        airtable.add({"Project": name})
    engine.run()

    assert len(airtable.rows) == 4, "only the one real Sheets row was copied to Airtable"
    projects = ws.column("Project")
    assert projects[0] == "From sheets"
    assert sorted(projects[1:4]) == ["A", "B", "C"], "new rows fill the first empty rows, not row 1001+"
    assert all(p == "" for p in projects[4:])
    assert ws.row_count == 1000


def test_creates_grow_the_grid_when_the_sheet_is_full():
    ws, side = make_side([["", 1, "A", "sync_A", False, "", ""]])
    ws.row_count = 2  # header + one row, no spare rows
    side.fetch()
    side.apply(SideOps(creates=[Write(f"sync_{i}", {"Project": f"N{i}"}, T0) for i in range(3)]))
    assert ws.row_count == 5 and "add_rows" in ws.calls
    assert ws.column("Project") == ["A", "N0", "N1", "N2"]


def test_delete_and_create_in_the_same_run_leave_no_gap():
    ws, side = make_side([["", 1, n, f"sync_{n}", False, "", ""] for n in "ABC"] + [CHECKBOX_ONLY] * 5)
    side.fetch()
    side.apply(SideOps(deletes=["sync_B"], creates=[Write("sync_N", {"Project": "New"}, T0)]))
    assert ws.column("Project")[:4] == ["A", "C", "New", ""]


MAPPED = Schema(fields=(
    FieldSpec("Project", sheets="Task"),
    FieldSpec("Due Date", "date", airtable="Due Date", sheets="Deadline"),
))


def test_mapped_column_names_are_read_and_written_under_the_sheet_header():
    ws = FakeWorksheet([["Deadline", "Task", "Sync ID", "Deleted", "Last Modified"],
                        [46364, "Ship it", "sync_1", False, ""]])
    side = SheetsSide(ws, MAPPED, limiter=RateLimiter(10_000, 1.0))
    [rec] = side.fetch()
    assert rec.fields == {"Project": "Ship it", "Due Date": "2026-12-08", "Deleted": ""}, "canonical names inside"

    side.apply(SideOps(updates=[Write("sync_1", {"Due Date": "2027-01-02"}, T0)],
                       creates=[Write("sync_2", {"Project": "New", "Due Date": "", "Deleted": ""}, T0)]))
    assert ws.row_where("Sync ID", "sync_1")["Deadline"] == "2027-01-02"
    assert ws.row_where("Sync ID", "sync_2")["Task"] == "New"


def test_a_missing_mapped_column_is_reported_by_its_sheet_name():
    ws = FakeWorksheet([["Project", "Due Date", "Sync ID", "Deleted", "Last Modified"]])
    with pytest.raises(SheetSchemaError, match="Task, Deadline"):
        SheetsSide(ws, MAPPED).fetch()
