"""Deletions: soft by default, hard on request, and the safety rails around them."""

import pytest

from conftest import make_env, project_id
from twoway_sync.engine import SafetyError
from twoway_sync.normalize import TRUE


def test_row_deleted_in_sheets_is_flagged_not_removed_in_airtable(synced):
    sid = project_id(synced.gs, "Audit")
    synced.gs.remove(sid)
    synced.sync()

    row = synced.at.find(sid)
    assert row is not None, "soft delete keeps the record"
    assert row.fields["Deleted"] == TRUE
    assert row.fields["Project"] == "Audit", "nothing else is touched"


def test_row_deleted_in_airtable_is_flagged_in_sheets(synced):
    sid = project_id(synced.at, "Website")
    synced.at.remove(sid)
    synced.sync()
    assert synced.gs.find(sid).fields["Deleted"] == TRUE


def test_soft_deleted_row_stays_quiet_on_later_runs(synced):
    sid = project_id(synced.gs, "Audit")
    synced.gs.remove(sid)
    synced.sync()
    for _ in range(3):
        assert synced.sync().is_noop()
    assert synced.gs.find(sid) is None, "not resurrected"


def test_ticking_the_deleted_checkbox_propagates_like_any_edit(synced):
    sid = project_id(synced.gs, "Budget")
    synced.gs.edit(sid, {"Deleted": TRUE}, at=synced.later())
    synced.sync()
    assert synced.at.find(sid).fields["Deleted"] == TRUE
    synced.assert_in_sync()


def test_unticking_deleted_restores_the_row_on_the_other_side(synced):
    sid = project_id(synced.gs, "Audit")
    synced.gs.remove(sid)
    synced.sync()  # Airtable row now flagged Deleted
    synced.at.edit(sid, {"Deleted": ""}, at=synced.later())
    synced.sync()

    assert synced.gs.find(sid) is not None
    assert synced.sink.entries[-1].event == "restored"
    synced.assert_in_sync()


def test_hard_mode_removes_the_row_on_the_other_side():
    env = make_env(deletion_mode="hard")
    env.at.add({"Project": "Temp"})
    env.at.add({"Project": "Keep"})
    env.sync()
    sid = project_id(env.at, "Temp")
    env.at.remove(sid)
    env.sync()
    assert env.gs.find(sid) is None
    assert sid not in env.state.load_snapshot()
    env.assert_in_sync()


def test_deleted_on_one_side_but_edited_on_the_other_keeps_the_edit(synced):
    sid = project_id(synced.at, "Budget")
    synced.at.remove(sid)
    synced.gs.edit(sid, {"Status": "Still needed!"}, at=synced.later())
    synced.sync()

    restored = synced.at.find(sid)
    assert restored is not None and restored.fields["Status"] == "Still needed!"
    assert synced.sink.entries[-1].event == "delete_vs_edit"
    assert synced.sink.entries[-1].winner == "sheets"
    synced.assert_in_sync()


def test_deleted_on_both_sides_is_forgotten(synced):
    sid = project_id(synced.at, "Audit")
    synced.at.remove(sid)
    synced.gs.remove(sid)
    plan = synced.sync()
    assert sid in plan.snapshot_deletes
    assert sid not in synced.state.load_snapshot()
    assert all(o.writes_empty() for o in plan.ops.values())


def test_mass_deletion_is_refused():
    env = make_env(mass_delete_min_records=10, max_delete_fraction=0.5)
    for i in range(12):
        env.at.add({"Project": f"P{i}"})
    env.sync()
    for sid in env.gs.ids()[:8]:  # someone deletes 8 of 12 rows (or the wrong range is cleared)
        env.gs.remove(sid)

    with pytest.raises(SafetyError, match="8 of 12"):
        env.sync()
    assert all(r.fields["Deleted"] == "" for r in env.at.rows), "nothing was changed"


def test_mass_deletion_goes_through_with_force():
    env = make_env(mass_delete_min_records=10)
    for i in range(12):
        env.at.add({"Project": f"P{i}"})
    env.sync()
    for sid in env.gs.ids()[:8]:
        env.gs.remove(sid)
    env.settings.allow_mass_delete = True
    env.sync()
    assert sum(r.fields["Deleted"] == TRUE for r in env.at.rows) == 8


def test_an_empty_side_is_treated_as_an_error_not_a_mass_deletion(synced):
    synced.gs.rows.clear()  # wrong tab, revoked access returning nothing, etc.
    with pytest.raises(SafetyError, match="returned no rows"):
        synced.sync()
    assert all(r.fields["Deleted"] == "" for r in synced.at.rows)
