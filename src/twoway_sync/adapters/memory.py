"""In-memory side: behaves like a real tool for tests and the offline demo.

Rows live in a list (so order can be shuffled, like sorting a sheet), people's
edits go through `add` / `edit` / `remove` with a timestamp, and failures can be
injected to simulate a crash mid-sync.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Sequence

from twoway_sync.config import Schema
from twoway_sync.models import Fields, IdAssignment, LogEntry, SideOps, SourceRecord


@dataclass(eq=False)
class MemRow:
    sync_id: str | None
    fields: Fields
    modified_at: datetime | None = None


class MemorySide:
    def __init__(
        self,
        name: str,
        schema: Schema,
        clock: Callable[[], datetime],
        *,
        label: str | None = None,
        sync_writes_bump_modified: bool = True,
    ):
        self.name = name
        self.label = label or name.capitalize()
        self.schema = schema
        self.clock = clock
        # Airtable's "Last modified time" field updates on any write (True).
        # The Sheets adapter writes the source's timestamp itself (False).
        self.sync_writes_bump_modified = sync_writes_bump_modified
        self.rows: list[MemRow] = []
        self.calls: Counter[str] = Counter()
        self.fail_on: dict[str, Exception] = {}  # method name -> exception to raise once

    # -- what a person does in the tool -------------------------------------------

    def add(self, fields: dict[str, str], sync_id: str | None = None, at: datetime | None = None) -> MemRow:
        row = MemRow(sync_id, self._full(fields), at or self.clock())
        self.rows.append(row)
        return row

    def edit(self, sync_id: str, fields: dict[str, str], at: datetime | None = None) -> None:
        row = self.find(sync_id)
        if row is None:
            raise KeyError(sync_id)
        row.fields.update(fields)
        row.modified_at = at or self.clock()

    def remove(self, sync_id: str) -> None:
        self.rows = [r for r in self.rows if r.sync_id != sync_id]

    def find(self, sync_id: str) -> MemRow | None:
        return next((r for r in self.rows if r.sync_id == sync_id), None)

    def find_by(self, field_name: str, value: str) -> MemRow | None:
        return next((r for r in self.rows if r.fields.get(field_name) == value), None)

    def ids(self) -> list[str | None]:
        return [r.sync_id for r in self.rows]

    def values(self) -> dict[str, Fields]:
        return {r.sync_id: dict(r.fields) for r in self.rows if r.sync_id}

    # -- adapter interface ----------------------------------------------------------

    def fetch(self) -> list[SourceRecord]:
        self._call("fetch")
        return [SourceRecord(r.sync_id, dict(r.fields), r.modified_at, ref=r) for r in self.rows]

    def assign_ids(self, assignments: Sequence[IdAssignment]) -> list[str]:
        self._call("assign_ids")
        failed = []
        for a in assignments:
            if any(r is a.ref for r in self.rows):
                a.ref.sync_id = a.sync_id
            else:
                failed.append(a.sync_id)
        return failed

    def apply(self, ops: SideOps) -> None:
        self._call("apply")
        stamp = self.clock()
        for w in ops.updates:
            row = self.find(w.sync_id)
            if row is None:
                continue
            row.fields.update(w.fields)
            row.modified_at = stamp if self.sync_writes_bump_modified else w.modified_at
        for sid in ops.deletes:
            self.remove(sid)
        for w in ops.creates:
            when = stamp if self.sync_writes_bump_modified else w.modified_at
            self.rows.append(MemRow(w.sync_id, self._full(w.fields), when))

    # -- helpers --------------------------------------------------------------------

    def _call(self, method: str) -> None:
        self.calls[method] += 1
        if method in self.fail_on:
            raise self.fail_on.pop(method)

    def _full(self, fields: dict[str, str]) -> Fields:
        full = {f: "" for f in self.schema.compare_fields}
        full.update(fields)
        return full


class FakeClock:
    """A controllable clock shared by the engine and the in-memory sides."""

    def __init__(self, start: datetime):
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> datetime:
        from datetime import timedelta

        self.now = self.now + timedelta(**kwargs)
        return self.now


@dataclass
class MemoryLogSink:
    entries: list[LogEntry] = field(default_factory=list)

    def write(self, entries: Sequence[LogEntry]) -> None:
        self.entries.extend(entries)
