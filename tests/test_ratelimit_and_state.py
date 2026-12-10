import pytest

from conftest import T0
from twoway_sync.config import ConfigError, build_schema
from twoway_sync.models import LogEntry, Plan, SnapshotRow
from twoway_sync.ratelimit import RateLimiter, RetryableHTTPError, with_retries
from twoway_sync.state import StateStore


class FakeTime:
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def clock(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


def test_token_bucket_paces_requests():
    ft = FakeTime()
    limiter = RateLimiter(5, 1.0, clock=ft.clock, sleep=ft.sleep)
    for _ in range(20):
        limiter.acquire()
    # The first 5 go out as a burst, the remaining 15 at 5/s.
    assert ft.t == pytest.approx(3.0)


def test_per_minute_limit_with_small_burst():
    ft = FakeTime()
    limiter = RateLimiter(50, 60.0, burst=10, clock=ft.clock, sleep=ft.sleep)
    for _ in range(60):
        limiter.acquire()
    assert ft.t == pytest.approx(50 * 60 / 50)  # 50 requests beyond the burst at 1.2 s each


def test_retries_transient_errors_then_succeeds():
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise RetryableHTTPError(503)
        return "ok"

    sleeps = []
    assert with_retries(flaky, sleep=sleeps.append) == "ok"
    assert len(sleeps) == 2 and sleeps[1] > sleeps[0], "exponential back-off"


def test_gives_up_after_max_attempts():
    def down():
        raise RetryableHTTPError(500)

    with pytest.raises(RetryableHTTPError):
        with_retries(down, attempts=3, sleep=lambda s: None)


def test_non_retryable_errors_raise_immediately():
    sleeps = []
    with pytest.raises(ValueError):
        with_retries(lambda: (_ for _ in ()).throw(ValueError("bad")), sleep=sleeps.append)
    assert sleeps == []


def test_state_commit_round_trip_and_log(tmp_path):
    path = str(tmp_path / "state.db")
    store = StateStore(path)
    plan = Plan.empty(["airtable", "sheets"])
    plan.snapshot_upserts = [SnapshotRow("s1", {"A": "1"}), SnapshotRow("s2", {"A": "2"}, tombstone=True)]
    plan.log = [LogEntry(T0, "s1", "conflict", "A", {"airtable": "1", "sheets": "0"}, "airtable", "newer")]
    store.commit(plan, T0, T0)
    store.close()

    reopened = StateStore(path)
    snap = reopened.load_snapshot()
    assert snap["s1"].fields == {"A": "1"} and snap["s2"].tombstone
    assert reopened.recent_log()[0].values == {"airtable": "1", "sheets": "0"}
    assert reopened.run_count() == 1


def test_config_rejects_bookkeeping_columns_as_fields():
    with pytest.raises(ConfigError, match="bookkeeping"):
        build_schema([{"name": "Sync ID"}], {})
    with pytest.raises(ConfigError, match="type"):
        build_schema([{"name": "X", "type": "attachment"}], {})


def test_dotenv_loads_values_but_never_overrides_real_env(tmp_path, monkeypatch):
    import os

    from twoway_sync.config import load_dotenv

    env_file = tmp_path / ".env"
    env_file.write_text(
        '# comment\nAIRTABLE_TOKEN="pat123"\nexport GOOGLE_SHEET_ID=sheet-abc\nAIRTABLE_BASE_ID=from-file\n\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("AIRTABLE_TOKEN", raising=False)
    monkeypatch.delenv("GOOGLE_SHEET_ID", raising=False)
    monkeypatch.setenv("AIRTABLE_BASE_ID", "from-real-env")

    assert sorted(load_dotenv(env_file)) == ["AIRTABLE_TOKEN", "GOOGLE_SHEET_ID"]
    assert os.environ["AIRTABLE_TOKEN"] == "pat123"
    assert os.environ["GOOGLE_SHEET_ID"] == "sheet-abc"
    assert os.environ["AIRTABLE_BASE_ID"] == "from-real-env"
    assert load_dotenv(tmp_path / "missing.env") == []


def test_config_column_mapping():
    schema = build_schema(
        [{"name": "Due Date", "type": "date", "sheets": "Deadline"}, {"name": "Project", "airtable": "Name"}], {}
    )
    assert schema.columns("sheets")["Due Date"] == "Deadline"
    assert schema.columns("airtable") == {"Due Date": "Due Date", "Project": "Name", "Deleted": "Deleted"}
    with pytest.raises(ConfigError, match="same sheets column"):
        build_schema([{"name": "A", "sheets": "X"}, {"name": "B", "sheets": "X"}], {})
    with pytest.raises(ConfigError, match="bookkeeping column Sync ID"):
        build_schema([{"name": "A", "airtable": "Sync ID"}], {})
