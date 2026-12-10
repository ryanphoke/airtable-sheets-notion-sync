"""Side adapters. Each one turns a tool's API into fetch / assign_ids / apply."""

from __future__ import annotations

from typing import Protocol, Sequence

from twoway_sync.models import IdAssignment, LogEntry, SideOps, SourceRecord


class SideAdapter(Protocol):
    name: str  # "airtable" / "sheets": used in plans, logs and the tie-breaker setting
    label: str  # human-readable

    def fetch(self) -> list[SourceRecord]:
        """Read every row, with values in canonical form."""

    def assign_ids(self, assignments: Sequence[IdAssignment]) -> list[str]:
        """Write new Sync IDs into rows. Returns the IDs that could NOT be written."""

    def apply(self, ops: SideOps) -> None:
        """Apply updates, deletes and creates (ID assignments are done earlier)."""


class LogSink(Protocol):
    def write(self, entries: Sequence[LogEntry]) -> None: ...
