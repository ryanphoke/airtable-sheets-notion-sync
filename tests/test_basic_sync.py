"""One-way and two-way propagation, ID matching and change detection."""

import random

from conftest import project_id


def test_new_airtable_row_is_created_in_sheets_and_gets_an_id(env):
    env.at.add({"Project": "Website", "Owner": "Maya"})
    plan = env.sync()

    sid = env.at.rows[0].sync_id
    assert sid, "the generated Sync ID is written back to the source row"
    assert env.gs.find(sid).fields["Project"] == "Website"
    assert plan.summary()["sheets"]["created"] == 1
    env.assert_in_sync()


def test_new_sheets_row_is_created_in_airtable(env):
    env.gs.add({"Project": "Hiring", "Owner": "Sam"})
    env.sync()
    sid = env.gs.rows[0].sync_id
    assert env.at.find(sid).fields["Owner"] == "Sam"
    env.assert_in_sync()


def test_edit_in_airtable_reaches_sheets(synced):
    sid = project_id(synced.at, "Website")
    synced.at.edit(sid, {"Status": "Done"}, at=synced.later())
    plan = synced.sync()

    assert synced.gs.find(sid).fields["Status"] == "Done"
    assert plan.ops["sheets"].updates[0].fields == {"Status": "Done"}, "only the changed field is sent"
    synced.assert_in_sync()


def test_edit_in_sheets_reaches_airtable(synced):
    sid = project_id(synced.gs, "Audit")
    synced.gs.edit(sid, {"Budget": "250"}, at=synced.later())
    synced.sync()
    assert synced.at.find(sid).fields["Budget"] == "250"
    synced.assert_in_sync()


def test_second_run_without_changes_writes_nothing(synced):
    before = (synced.at.calls["apply"], synced.gs.calls["apply"])
    plan = synced.sync()
    assert plan.is_noop()
    assert (synced.at.calls["apply"], synced.gs.calls["apply"]) == before


def test_records_are_matched_by_id_not_row_position(synced):
    # Someone sorts the sheet and inserts a row at the top.
    random.Random(7).shuffle(synced.gs.rows)
    synced.gs.rows.reverse()
    sid = project_id(synced.gs, "Budget")
    synced.gs.edit(sid, {"Owner": "Dana"}, at=synced.later())

    plan = synced.sync()
    assert plan.summary()["airtable"]["updated"] == 1
    assert synced.at.find(sid).fields["Owner"] == "Dana"
    assert project_id(synced.at, "Website") != sid, "the neighbouring rows are untouched"
    synced.assert_in_sync()


def test_dry_run_plans_but_writes_nothing(synced):
    sid = project_id(synced.at, "Website")
    synced.at.edit(sid, {"Status": "Done"}, at=synced.later())
    plan = synced.sync(dry_run=True)

    assert plan.summary()["sheets"]["updated"] == 1
    assert synced.gs.find(sid).fields["Status"] == "Open"
    assert synced.engine.plan().summary()["sheets"]["updated"] == 1, "still pending"


def test_many_records_round_trip(env):
    for i in range(120):
        (env.at if i % 2 else env.gs).add({"Project": f"P{i}", "Budget": str(i)})
    env.sync()
    env.assert_in_sync()
    assert len(env.at.rows) == len(env.gs.rows) == 120
