"""Never create duplicates: new rows on both sides, copy-pasted IDs, crashes, lost state."""

import pytest

from conftest import project_id
from twoway_sync.state import StateStore


def test_new_row_on_both_sides_at_the_same_time(synced):
    synced.at.add({"Project": "Office move"}, at=synced.later())
    synced.gs.add({"Project": "Team offsite"}, at=synced.clock.now)
    synced.sync()

    assert len(synced.at.rows) == len(synced.gs.rows) == 5
    synced.assert_in_sync()


def test_same_new_project_typed_on_both_sides_becomes_two_records(env):
    # With no ID, matching on content would be a guess (two "Kickoff"s can be
    # different meetings), so each is its own record and both are kept.
    env.at.add({"Project": "Kickoff"})
    env.gs.add({"Project": "Kickoff"})
    env.sync()
    assert len(env.at.rows) == len(env.gs.rows) == 2
    env.assert_in_sync()


def test_copy_pasted_row_with_the_same_id_gets_a_new_id(synced):
    sid = project_id(synced.gs, "Website")
    original = synced.gs.find(sid)
    synced.gs.add({**original.fields, "Project": "Website v2"}, sync_id=sid, at=synced.later())

    synced.sync()

    assert synced.gs.find(sid).fields["Project"] == "Website", "the unchanged row keeps the ID"
    copy = synced.gs.find_by("Project", "Website v2")
    assert copy.sync_id != sid
    assert synced.at.find(copy.sync_id) is not None, "the copy is synced as a new record"
    assert synced.at.find(sid).fields["Project"] == "Website", "the original is not overwritten"
    assert synced.sink.entries[-1].event == "duplicate_id"
    synced.assert_in_sync()


def test_crash_after_id_write_back_does_not_duplicate_on_rerun(env):
    env.at.add({"Project": "Website"})
    env.gs.fail_on["apply"] = RuntimeError("network down")  # IDs written, create never happens
    with pytest.raises(RuntimeError):
        env.sync()
    assert env.at.rows[0].sync_id and env.gs.rows == []

    env.fresh_engine()
    env.sync()
    assert len(env.gs.rows) == 1
    env.assert_in_sync()


def test_crash_after_create_but_before_state_commit_does_not_duplicate(env):
    env.at.add({"Project": "Website"})
    env.gs.add({"Project": "Hiring"})
    original_commit = env.state.commit
    env.state.commit = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk full"))
    with pytest.raises(RuntimeError):
        env.sync()
    env.state.commit = original_commit
    assert len(env.at.rows) == len(env.gs.rows) == 2, "writes landed, state didn't"

    env.fresh_engine()
    plan = env.sync()
    assert all(o.writes_empty() for o in plan.ops.values()), "recognised as already in sync"
    assert len(env.at.rows) == len(env.gs.rows) == 2
    env.assert_in_sync()


def test_lost_state_database_does_not_duplicate_anything(synced):
    sid = project_id(synced.at, "Website")
    synced.at.edit(sid, {"Status": "Done"}, at=synced.later())
    synced.fresh_engine(StateStore(":memory:"))  # e.g. the CI cache was evicted

    synced.sync()

    assert len(synced.at.rows) == len(synced.gs.rows) == 3
    assert synced.gs.find(sid).fields["Status"] == "Done", "newest still wins"
    assert synced.sink.entries[-1].event == "first_sync_mismatch"
    synced.assert_in_sync()


def test_row_that_vanishes_before_its_id_is_written_is_not_copied(env):
    row = env.gs.add({"Project": "Typo row"})
    original_assign = env.gs.assign_ids

    def user_deletes_row_mid_sync(assignments):
        env.gs.rows.remove(row)
        return original_assign(assignments)

    env.gs.assign_ids = user_deletes_row_mid_sync
    env.sync()
    assert env.at.rows == [], "no orphan copy in Airtable"
    assert env.state.load_snapshot() == {}


def test_many_runs_never_grow_the_tables(synced):
    for i in range(10):
        if i % 3 == 0:
            synced.at.edit(project_id(synced.at, "Website"), {"Budget": str(i)}, at=synced.later())
        synced.sync()
    assert len(synced.at.rows) == len(synced.gs.rows) == 3
    synced.assert_in_sync()


def test_overlapping_runs_are_blocked_by_the_lock(synced):
    from twoway_sync.state import LockError

    synced.state.acquire_lock("other-runner", synced.clock.now)
    with pytest.raises(LockError):
        synced.sync()


def test_a_stale_lock_from_a_crashed_run_expires(synced):
    synced.state.acquire_lock("crashed-runner", synced.clock.now, ttl_seconds=60)
    synced.later(minutes=5)
    synced.sync()  # no error


def test_a_blank_row_without_an_id_is_ignored_until_someone_types_in_it(env):
    env.at.add({"Project": "Real"})
    blank = env.gs.add({})  # an empty row, e.g. Notion's "+ New" left untouched
    env.sync()
    assert blank.sync_id is None, "no ID written into the blank row"
    assert len(env.at.rows) == 1 and len(env.gs.rows) == 2

    blank.fields["Project"] = "Filled in later"
    blank.modified_at = env.later()
    env.sync()
    assert blank.sync_id and env.at.find_by("Project", "Filled in later")
    env.assert_in_sync()
