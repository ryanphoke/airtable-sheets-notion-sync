"""Both sides edited the same record between two syncs."""

from conftest import make_env, project_id


def test_same_field_newest_edit_wins_and_is_logged(synced):
    sid = project_id(synced.at, "Budget")
    synced.at.edit(sid, {"Status": "In review"}, at=synced.later(1))
    synced.gs.edit(sid, {"Status": "Approved"}, at=synced.later(2))  # newer
    plan = synced.sync()

    assert synced.at.find(sid).fields["Status"] == "Approved"
    synced.assert_in_sync()
    [entry] = synced.sink.entries
    assert entry.event == "conflict"
    assert entry.field == "Status"
    assert entry.values == {"airtable": "In review", "sheets": "Approved"}
    assert entry.winner == "sheets"
    assert plan.summary()["conflicts"] == 1


def test_newest_wins_in_the_other_direction_too(synced):
    sid = project_id(synced.at, "Budget")
    synced.gs.edit(sid, {"Owner": "Sam"}, at=synced.later(1))
    synced.at.edit(sid, {"Owner": "Priya K."}, at=synced.later(1))  # newer
    synced.sync()
    assert synced.gs.find(sid).fields["Owner"] == "Priya K."
    assert synced.sink.entries[0].winner == "airtable"
    synced.assert_in_sync()


def test_different_fields_are_merged_without_a_conflict(synced):
    sid = project_id(synced.at, "Website")
    synced.at.edit(sid, {"Status": "Done"}, at=synced.later())
    synced.gs.edit(sid, {"Budget": "900"}, at=synced.later())
    synced.sync()

    merged = synced.at.find(sid).fields
    assert merged["Status"] == "Done" and merged["Budget"] == "900", "neither edit is lost"
    assert synced.sink.entries == []
    synced.assert_in_sync()


def test_identical_edits_on_both_sides_are_not_a_conflict(synced):
    sid = project_id(synced.at, "Audit")
    synced.at.edit(sid, {"Status": "Done"}, at=synced.later())
    synced.gs.edit(sid, {"Status": "Done"}, at=synced.later())
    plan = synced.sync()
    assert synced.sink.entries == []
    assert all(o.writes_empty() for o in plan.ops.values())


def test_equal_timestamps_use_the_tie_breaker():
    env = make_env(tie_breaker="sheets")
    env.at.add({"Project": "X", "Status": "Open"})
    env.sync()
    sid = env.at.rows[0].sync_id
    same_moment = env.later()
    env.at.edit(sid, {"Status": "A"}, at=same_moment)
    env.gs.edit(sid, {"Status": "B"}, at=same_moment)
    env.sync()
    assert env.at.find(sid).fields["Status"] == "B"
    assert "tie-breaker sheets" in env.sink.entries[-1].detail


def test_missing_timestamp_uses_the_tie_breaker(synced):
    sid = project_id(synced.at, "Website")
    synced.at.edit(sid, {"Owner": "A"}, at=synced.later())
    synced.gs.edit(sid, {"Owner": "B"}, at=synced.later())
    synced.gs.find(sid).modified_at = None  # e.g. the Apps Script stamp isn't installed
    synced.sync()
    assert synced.gs.find(sid).fields["Owner"] == "A"  # default tie-breaker: airtable
    assert "timestamp is missing" in synced.sink.entries[-1].detail


def test_conflict_on_one_field_and_a_merge_on_another(synced):
    sid = project_id(synced.at, "Budget")
    synced.at.edit(sid, {"Status": "Blocked", "Owner": "Ann"}, at=synced.later())
    synced.gs.edit(sid, {"Status": "Done", "Budget": "5"}, at=synced.later())
    synced.sync()
    final = synced.gs.find(sid).fields
    assert final == {**final, "Status": "Done", "Owner": "Ann", "Budget": "5"}
    assert [e.field for e in synced.sink.entries] == ["Status"]
    synced.assert_in_sync()
