"""Three tools kept in step through a hub: Airtable <-> Sheets, then Airtable <-> Notion."""

from __future__ import annotations

import itertools

import pytest

from conftest import T0
from twoway_sync.adapters.memory import FakeClock, MemoryLogSink, MemorySide
from twoway_sync.config import FieldSpec, Schema, Settings
from twoway_sync.engine import SyncEngine
from twoway_sync.hub import HubSync
from twoway_sync.state import StateStore

SCHEMA = Schema(fields=(FieldSpec("Project"), FieldSpec("Owner"), FieldSpec("Status", "select")))


class Three:
    def __init__(self) -> None:
        self.clock = FakeClock(T0)
        self.at = MemorySide("airtable", SCHEMA, self.clock)
        self.gs = MemorySide("sheets", SCHEMA, self.clock, sync_writes_bump_modified=False)
        self.no = MemorySide("notion", SCHEMA, self.clock)  # last_edited_time moves on sync writes too
        self.sink = MemoryLogSink()
        counter = itertools.count(1)
        ids = lambda: f"sync_{next(counter):04d}"  # noqa: E731 - shared, so IDs are unique across pairs
        self.hub = HubSync([
            SyncEngine(self.at, self.gs, StateStore(":memory:"), SCHEMA, Settings(), log_sinks=[self.sink],
                       clock=self.clock, id_factory=ids),
            SyncEngine(self.at, self.no, StateStore(":memory:"), SCHEMA, Settings(), log_sinks=[self.sink],
                       clock=self.clock, id_factory=ids),
        ])

    def sync(self):
        self.clock.advance(minutes=1)
        return self.hub.run()

    def later(self):
        return self.clock.advance(minutes=1)

    def assert_all_equal(self) -> None:
        for side in (self.at, self.gs, self.no):
            ids = side.ids()
            assert None not in ids and len(ids) == len(set(ids)), f"{side.name}: every row has one unique ID"
        assert self.at.values() == self.gs.values() == self.no.values()


@pytest.fixture
def three() -> Three:
    t = Three()
    t.at.add({"Project": "Website", "Owner": "Maya", "Status": "Open"})
    t.at.add({"Project": "Budget", "Owner": "Leo", "Status": "Open"})
    t.sync()
    t.assert_all_equal()
    t.sink.entries.clear()
    return t


def sid(side: MemorySide, project: str) -> str:
    row = side.find_by("Project", project)
    assert row and row.sync_id
    return row.sync_id


def test_new_rows_in_each_tool_reach_all_three_in_one_run(three):
    three.at.add({"Project": "From Airtable"})
    three.gs.add({"Project": "From Sheets"})
    three.no.add({"Project": "From Notion"})
    three.sync()
    three.assert_all_equal()
    assert len(three.at.rows) == 5


def test_an_edit_in_the_last_tool_reaches_the_first_in_the_same_run(three):
    three.no.edit(sid(three.no, "Website"), {"Status": "Done"}, at=three.later())
    results = three.sync()
    three.assert_all_equal()
    assert three.gs.find_by("Project", "Website").fields["Status"] == "Done"
    assert [r.follow_up for r in results] == [False, False, True], "Sheets heard about it in a second pass"


def test_a_quiet_run_writes_nothing_and_needs_no_second_pass(three):
    results = three.sync()
    assert len(results) == 2 and all(r.plan.is_noop() for r in results)


def test_an_edit_in_the_first_tool_needs_no_second_pass(three):
    three.gs.edit(sid(three.gs, "Website"), {"Owner": "Priya"}, at=three.later())
    results = three.sync()
    three.assert_all_equal()
    assert len(results) == 2


def test_deleting_in_one_tool_flags_the_row_deleted_in_both_others(three):
    three.no.remove(sid(three.no, "Website"))
    three.sync()
    assert three.at.find_by("Project", "Website").fields["Deleted"] == "TRUE"
    assert three.gs.find_by("Project", "Website").fields["Deleted"] == "TRUE"
    assert three.no.find_by("Project", "Website") is None
    assert three.at.find_by("Project", "Budget").fields["Deleted"] == ""
    assert all(r.plan.is_noop() for r in three.sync()), "and it stays settled"


def test_different_fields_edited_in_two_tools_are_both_kept(three):
    s = sid(three.at, "Website")
    three.gs.edit(s, {"Owner": "Priya"}, at=three.later())
    three.no.edit(s, {"Status": "Blocked"}, at=three.later())
    three.sync()
    three.assert_all_equal()
    assert three.at.find(s).fields == {"Project": "Website", "Owner": "Priya", "Status": "Blocked", "Deleted": ""}
    assert three.sink.entries == []


def test_same_field_edited_in_two_tools_ends_with_one_value_everywhere_and_is_logged(three):
    # A documented limit: the hub's own modified time moves when the sync writes to it,
    # so in a clash between two tools that aren't the hub, the one listed first wins.
    s = sid(three.at, "Website")
    three.gs.edit(s, {"Status": "In review"}, at=three.later())
    three.no.edit(s, {"Status": "Done"}, at=three.later())
    three.sync()
    three.assert_all_equal()
    assert three.no.find(s).fields["Status"] == "In review"
    [entry] = three.sink.entries
    assert entry.event == "conflict" and entry.values == {"airtable": "In review", "notion": "Done"}


def test_hub_sync_checks_its_pairs():
    with pytest.raises(ValueError):
        HubSync([])
    t = Three()
    engines = t.hub.engines
    swapped = SyncEngine(t.no, t.at, StateStore(":memory:"), SCHEMA, Settings(tie_breaker="notion"))
    with pytest.raises(ValueError, match="hub"):
        HubSync([engines[0], swapped])
