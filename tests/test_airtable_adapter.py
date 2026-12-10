"""The Airtable adapter against a fake REST API: paging, batching, 429s, empty values."""

import pytest

from conftest import T0
from fakes import FakeAirtable
from twoway_sync.adapters.airtable import AirtableError, AirtableSide
from twoway_sync.config import FieldSpec, Schema
from twoway_sync.models import IdAssignment, SideOps, Write
from twoway_sync.ratelimit import RateLimiter

SCHEMA = Schema(fields=(FieldSpec("Project"), FieldSpec("Budget", "number"), FieldSpec("Done", "checkbox")))


def make_side(api: FakeAirtable, sleeps: list | None = None) -> AirtableSide:
    return AirtableSide(
        "pat_test", "appBASE", "Projects & Tasks", SCHEMA,
        limiter=RateLimiter(10_000, 1.0), session=api,
        sleep=(sleeps.append if sleeps is not None else lambda s: None),
    )


def test_fetch_pages_through_everything():
    api = FakeAirtable([{"Project": f"P{i}", "Sync ID": f"sync_{i}"} for i in range(250)])
    side = make_side(api)
    records = side.fetch()
    assert len(records) == 250
    assert [r[0] for r in api.requests] == ["GET", "GET", "GET"]


def test_table_name_is_url_encoded():
    assert make_side(FakeAirtable()).url.endswith("/appBASE/Projects%20%26%20Tasks")


def test_omitted_empty_fields_read_as_empty():
    api = FakeAirtable([{"Project": "X", "Sync ID": "sync_1", "Last Modified": "2026-12-08T09:00:00.000Z"}])
    [rec] = make_side(api).fetch()
    assert rec.fields == {"Project": "X", "Budget": "", "Done": "", "Deleted": ""}
    assert rec.modified_at == T0


def test_writes_are_batched_in_tens():
    api = FakeAirtable()
    side = make_side(api)
    side.fetch()
    side.apply(SideOps(creates=[Write(f"sync_{i}", {"Project": f"P{i}", "Budget": "3.5", "Done": "TRUE"}) for i in range(25)]))
    assert [m for m, *_ in api.requests].count("POST") == 3
    assert api.by_sync_id("sync_7") == {"Sync ID": "sync_7", "Project": "P7", "Budget": 3.5, "Done": True}


def test_updates_and_deletes_use_record_ids_from_fetch():
    api = FakeAirtable([{"Project": n, "Sync ID": f"sync_{n}", "Done": True} for n in "ABC"])
    side = make_side(api)
    side.fetch()
    side.apply(SideOps(updates=[Write("sync_A", {"Done": "", "Budget": "7"})], deletes=["sync_C"]))
    assert api.by_sync_id("sync_A") == {"Project": "A", "Sync ID": "sync_A", "Budget": 7}
    assert len(api.records) == 2


def test_id_write_back_then_update_in_same_run():
    api = FakeAirtable([{"Project": "No id yet"}])
    side = make_side(api)
    [rec] = side.fetch()
    side.assign_ids([IdAssignment(rec.ref, "sync_new")])
    side.apply(SideOps(updates=[Write("sync_new", {"Budget": "1"})]))
    assert api.by_sync_id("sync_new")["Budget"] == 1


def test_rate_limit_response_waits_30_seconds_and_retries():
    api = FakeAirtable([{"Project": "X", "Sync ID": "sync_1"}])
    api.rate_limit_next = 2
    sleeps: list[float] = []
    records = make_side(api, sleeps).fetch()
    assert len(records) == 1
    assert sleeps == [30.0, 30.0], "Airtable's mandatory 30 s penalty is honoured"


def test_client_errors_are_not_retried():
    api = FakeAirtable(known_fields={"Project"})
    sleeps: list[float] = []
    with pytest.raises(AirtableError, match="422"):
        make_side(api, sleeps).fetch()
    assert sleeps == [] and len(api.requests) == 1


def test_missing_token_is_a_clear_error():
    with pytest.raises(AirtableError, match="AIRTABLE_TOKEN"):
        AirtableSide("", "app", "t", SCHEMA)


def test_mapped_column_names_on_the_airtable_side():
    from twoway_sync.config import FieldSpec, Schema

    schema = Schema(fields=(FieldSpec("Project", airtable="Name"), FieldSpec("Budget", "number", airtable="Cost ($)")))
    api = FakeAirtable([{"Name": "X", "Cost ($)": 5, "Sync ID": "sync_1"}])
    side = AirtableSide("pat", "app", "t", schema, limiter=RateLimiter(10_000, 1.0), session=api, sleep=lambda s: None)
    [rec] = side.fetch()
    assert rec.fields == {"Project": "X", "Budget": "5", "Deleted": ""}
    side.apply(SideOps(updates=[Write("sync_1", {"Budget": "7"})]))
    assert api.by_sync_id("sync_1")["Cost ($)"] == 7
