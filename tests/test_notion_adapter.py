"""The Notion adapter against a fake Notion API: schema checks, property shapes, paging, 429s."""

import pytest

from fakes import FakeAirtable, FakeNotion
from twoway_sync.adapters.airtable import AirtableSide
from twoway_sync.adapters.notion import NotionError, NotionSchemaError, NotionSide
from twoway_sync.config import FieldSpec, Schema, Settings
from twoway_sync.engine import SyncEngine
from twoway_sync.models import IdAssignment, SideOps, Write
from twoway_sync.normalize import parse_timestamp
from twoway_sync.ratelimit import RateLimiter
from twoway_sync.state import StateStore

SCHEMA = Schema(fields=(
    FieldSpec("Project", notion="Name"),
    FieldSpec("Owner"),
    FieldSpec("Status", "select"),
    FieldSpec("Priority", "select"),
    FieldSpec("Budget", "number"),
    FieldSpec("Due Date", "date"),
    FieldSpec("Done", "checkbox"),
))

PROPERTIES = {
    "Name": "title", "Owner": "rich_text", "Status": "status", "Priority": "select",
    "Budget": "number", "Due Date": "date", "Done": "checkbox",
    "Sync ID": "rich_text", "Deleted": "checkbox", "Tags": "multi_select",  # Tags isn't synced
}


def make_side(api: FakeNotion, schema: Schema = SCHEMA, sleeps: list | None = None, **kwargs) -> NotionSide:
    return NotionSide(
        "ntn_test", FakeNotion.DB, schema, limiter=RateLimiter(10_000, 1.0), session=api,
        sleep=(sleeps.append if sleeps is not None else lambda s: None), **kwargs,
    )


def test_every_problem_with_the_database_is_reported_before_anything_is_read():
    props = dict(PROPERTIES, Budget="rich_text")
    del props["Owner"], props["Deleted"]
    api = FakeNotion(props)
    with pytest.raises(NotionSchemaError) as err:
        make_side(api).fetch()
    message = str(err.value)
    assert "missing property 'Owner'" in message
    assert "missing property 'Deleted' (checkbox)" in message
    assert "'Budget' is rich_text, needs number" in message
    assert not any(path.endswith("/query") for _, path, _ in api.requests)


def test_a_database_with_several_data_sources_needs_one_named():
    api = FakeNotion(PROPERTIES, sources=2)
    with pytest.raises(NotionSchemaError, match="several data sources"):
        make_side(api).fetch()
    side = make_side(FakeNotion(PROPERTIES, sources=2), data_source="Source 1")
    assert side.fetch() == []


def test_fetch_pages_through_everything_and_names_the_synced_properties():
    api = FakeNotion(PROPERTIES, [{"Name": f"P{i}", "Sync ID": f"sync_{i}"} for i in range(250)])
    records = make_side(api).fetch()
    assert len(records) == 250 and records[249].fields["Project"] == "P249"
    queries = [r for r in api.requests if r[1].endswith("/query")]
    assert len(queries) == 3
    # Without filter_properties, 2026-12-01 would return only the title.
    assert records[0].sync_id == "sync_0"


def test_values_of_each_property_type_are_read_in_canonical_form():
    api = FakeNotion(PROPERTIES, [{
        "Name": "Website", "Owner": "Maya", "Status": "In progress", "Priority": "High",
        "Budget": 1500.0, "Due Date": "2026-12-20T15:00:00.000-05:00", "Done": True, "Sync ID": "sync_1",
    }, {"Name": "Empty"}])
    full, empty = make_side(api).fetch()
    assert full.fields == {
        "Project": "Website", "Owner": "Maya", "Status": "In progress", "Priority": "High",
        "Budget": "1500", "Due Date": "2026-12-20", "Done": "TRUE", "Deleted": "",
    }
    assert full.modified_at == parse_timestamp("2026-12-08T09:00:00Z")
    assert empty.sync_id is None
    assert empty.fields == {k: ("Empty" if k == "Project" else "") for k in full.fields}


def test_creates_use_each_property_types_shape():
    api = FakeNotion(PROPERTIES)
    side = make_side(api)
    side.fetch()
    side.apply(SideOps(creates=[Write("sync_9", {
        "Project": "Audit", "Owner": "Leo", "Status": "Done", "Priority": "", "Budget": "12.5",
        "Due Date": "2027-01-04", "Done": "TRUE", "Deleted": "",
    })]))
    pid = api.page_by("Sync ID", "sync_9")
    assert api.value(pid, "Name") == "Audit" and api.value(pid, "Status") == "Done"
    assert api.value(pid, "Priority") is None and api.value(pid, "Budget") == 12.5
    assert api.value(pid, "Due Date") == "2027-01-04" and api.value(pid, "Done") is True


def test_long_text_is_split_into_runs_and_reads_back_the_same():
    api = FakeNotion(PROPERTIES)
    side = make_side(api)
    side.fetch()
    notes = "x" * 4500
    side.apply(SideOps(creates=[Write("sync_1", {"Project": "Long", "Owner": notes})]))
    [rec] = side.fetch()
    assert rec.fields["Owner"] == notes


def test_updates_and_clears_use_page_ids_from_fetch():
    api = FakeNotion(PROPERTIES, [{"Name": n, "Sync ID": f"sync_{n}", "Budget": 5, "Status": "Open"} for n in "ABC"])
    side = make_side(api)
    side.fetch()
    side.apply(SideOps(updates=[Write("sync_B", {"Budget": "", "Status": "Done"})]))
    pid = api.page_by("Name", "B")
    assert api.value(pid, "Budget") is None and api.value(pid, "Status") == "Done"
    assert api.value(api.page_by("Name", "A"), "Budget") == 5


def test_hard_delete_moves_the_page_to_the_trash():
    api = FakeNotion(PROPERTIES, [{"Name": n, "Sync ID": f"sync_{n}"} for n in "AB"])
    side = make_side(api)
    side.fetch()
    side.apply(SideOps(deletes=["sync_A"]))
    assert len(api.pages) == 1 and len(api.trash) == 1
    assert [r.sync_id for r in side.fetch()] == ["sync_B"]


def test_an_id_for_a_page_trashed_mid_run_is_reported_as_not_written():
    api = FakeNotion(PROPERTIES, [{"Name": "Keep"}, {"Name": "Gone"}])
    side = make_side(api)
    keep, gone = side.fetch()
    api.trash[gone.ref] = api.pages.pop(gone.ref)  # someone deletes it while the sync runs
    failed = side.assign_ids([IdAssignment(keep.ref, "sync_1"), IdAssignment(gone.ref, "sync_2")])
    assert failed == ["sync_2"]
    assert api.value(keep.ref, "Sync ID") == "sync_1"


def test_rate_limit_waits_for_retry_after():
    api = FakeNotion(PROPERTIES, [{"Name": "X", "Sync ID": "sync_1"}])
    api.rate_limit_next = 2
    sleeps: list[float] = []
    assert len(make_side(api, sleeps=sleeps).fetch()) == 1
    assert sleeps == [2.0, 2.0]


def test_validation_errors_are_not_retried():
    api = FakeNotion(PROPERTIES)
    sleeps: list[float] = []
    side = make_side(api, sleeps=sleeps)
    side.fetch()
    api.DS = "other"  # the fake now rejects the parent
    with pytest.raises(NotionError, match="400"):
        side.apply(SideOps(creates=[Write("sync_1", {"Project": "X"})]))
    assert sleeps == []


def test_a_value_that_is_not_a_number_is_a_clear_error():
    api = FakeNotion(PROPERTIES)
    side = make_side(api)
    side.fetch()
    with pytest.raises(NotionError, match="'Budget' is a number property"):
        side.apply(SideOps(creates=[Write("sync_1", {"Project": "X", "Budget": "about 5k"})]))


def test_missing_token_is_a_clear_error():
    with pytest.raises(NotionError, match="NOTION_TOKEN"):
        NotionSide("", FakeNotion.DB, SCHEMA)


def test_airtable_and_notion_sync_end_to_end_through_the_real_adapters():
    schema = Schema(fields=(FieldSpec("Project", notion="Name"), FieldSpec("Status", "select"), FieldSpec("Budget", "number")))
    airtable_api = FakeAirtable([{"Project": "Website", "Status": "Open", "Budget": 100}])
    notion_api = FakeNotion({"Name": "title", "Status": "select", "Budget": "number", "Sync ID": "rich_text", "Deleted": "checkbox"},
                            [{"Name": "Launch", "Status": "Planned"}])
    airtable = AirtableSide("pat", "app", "Projects", schema, limiter=RateLimiter(10_000, 1.0),
                            session=airtable_api, sleep=lambda s: None)
    notion = make_side(notion_api, schema)
    engine = SyncEngine(airtable, notion, StateStore(":memory:"), schema, Settings())

    engine.run()
    assert len(airtable_api.records) == 2 and len(notion_api.pages) == 2
    sid = airtable_api.records["rec00001"]["Sync ID"]
    pid = notion_api.page_by("Sync ID", sid)
    assert notion_api.value(pid, "Name") == "Website" and notion_api.value(pid, "Budget") == 100

    notion_api.edit(pid, {"Status": "Done"}, at="2026-12-08T10:00:00.000Z")
    engine.run()
    assert airtable_api.by_sync_id(sid)["Status"] == "Done"

    before = len(airtable_api.requests) + len(notion_api.requests)
    assert engine.run().is_noop()
    assert len(airtable_api.requests) + len(notion_api.requests) - before == 2, "a quiet run is one read per tool"
