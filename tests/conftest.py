from __future__ import annotations

import itertools
from dataclasses import dataclass
from datetime import datetime, timezone

import pytest

from twoway_sync.adapters.memory import FakeClock, MemoryLogSink, MemorySide
from twoway_sync.config import FieldSpec, Schema, Settings
from twoway_sync.engine import SyncEngine
from twoway_sync.models import Plan
from twoway_sync.state import StateStore

T0 = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)


@dataclass
class Env:
    clock: FakeClock
    at: MemorySide  # "airtable"
    gs: MemorySide  # "sheets"
    state: StateStore
    sink: MemoryLogSink
    engine: SyncEngine
    schema: Schema
    settings: Settings

    def sync(self, **kwargs) -> Plan:
        self.clock.advance(minutes=1)
        return self.engine.run(**kwargs)

    def later(self, minutes: float = 1) -> datetime:
        return self.clock.advance(minutes=minutes)

    def assert_in_sync(self) -> None:
        """Both sides hold exactly the same records, each ID once."""
        at_ids, gs_ids = self.at.ids(), self.gs.ids()
        assert None not in at_ids and None not in gs_ids, "every row has a Sync ID"
        assert len(at_ids) == len(set(at_ids)), "no duplicate IDs in Airtable"
        assert len(gs_ids) == len(set(gs_ids)), "no duplicate IDs in Sheets"
        assert self.at.values() == self.gs.values()

    def fresh_engine(self, state: StateStore | None = None) -> None:
        """Simulate a new process (e.g. the next cron run), optionally with different state."""
        self.state = state or self.state
        self.engine = make_engine(self.at, self.gs, self.state, self.schema, self.settings, self.sink, self.clock)


def make_engine(at, gs, state, schema, settings, sink, clock) -> SyncEngine:
    counter = itertools.count(1)
    taken = {i for i in at.ids() + gs.ids() if i}

    def next_id() -> str:
        while True:
            candidate = f"sync_{next(counter):04d}"
            if candidate not in taken:
                taken.add(candidate)
                return candidate

    return SyncEngine(at, gs, state, schema, settings, log_sinks=[sink], clock=clock, id_factory=next_id)


def make_env(deletion_mode: str = "soft", **settings_kwargs) -> Env:
    clock = FakeClock(T0)
    schema = Schema(
        fields=(
            FieldSpec("Project"),
            FieldSpec("Owner"),
            FieldSpec("Status", "select"),
            FieldSpec("Budget", "number"),
        ),
        deletion_mode=deletion_mode,
    )
    settings = Settings(**settings_kwargs)
    at = MemorySide("airtable", schema, clock, sync_writes_bump_modified=True)
    gs = MemorySide("sheets", schema, clock, sync_writes_bump_modified=False)
    state = StateStore(":memory:")
    sink = MemoryLogSink()
    engine = make_engine(at, gs, state, schema, settings, sink, clock)
    return Env(clock, at, gs, state, sink, engine, schema, settings)


@pytest.fixture
def env() -> Env:
    return make_env()


@pytest.fixture
def synced(env: Env) -> Env:
    """Three projects already synced to both sides."""
    for name, owner in (("Website", "Maya"), ("Budget", "Priya"), ("Audit", "Leo")):
        env.at.add({"Project": name, "Owner": owner, "Status": "Open", "Budget": "100"})
    env.sync()
    env.assert_in_sync()
    env.sink.entries.clear()
    return env


def project_id(side: MemorySide, name: str) -> str:
    row = side.find_by("Project", name)
    assert row is not None and row.sync_id
    return row.sync_id
