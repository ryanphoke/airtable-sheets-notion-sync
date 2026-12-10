"""Plain data types shared by the engine, the adapters and the state store."""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import datetime
from typing import Any

# Field values are always held in canonical string form (see normalize.py), so a
# value read from Airtable and the same value read from Sheets compare equal.
Fields = dict[str, str]


@dataclass
class SourceRecord:
    """One record as read from one side."""

    sync_id: str | None
    fields: Fields
    modified_at: datetime | None = None
    # Side-specific handle used to find the row again: an Airtable record id,
    # or a (row number, content fingerprint) pair for Sheets.
    ref: Any = None


@dataclass
class Write:
    """A create or update to send to one side. For updates, only changed fields."""

    sync_id: str
    fields: Fields
    modified_at: datetime | None = None


@dataclass
class IdAssignment:
    """Write a freshly generated Sync ID back into a row that had none (or a duplicate)."""

    ref: Any
    sync_id: str
    previous_id: str | None = None


@dataclass
class LogEntry:
    """One line of the "Sync log" tab."""

    timestamp: datetime
    sync_id: str
    event: str  # conflict | first_sync_mismatch | delete_vs_edit | restored | duplicate_id
    field: str = ""
    values: dict[str, str] = dc_field(default_factory=dict)  # side name -> value
    winner: str = ""
    detail: str = ""


@dataclass
class SnapshotRow:
    """What both sides agreed on at the end of the last successful sync."""

    sync_id: str
    fields: Fields
    # True once a deletion has been carried out: the row is gone from one side
    # (and, in soft mode, flagged Deleted on the other).
    tombstone: bool = False


@dataclass
class SideOps:
    assign_ids: list[IdAssignment] = dc_field(default_factory=list)
    creates: list[Write] = dc_field(default_factory=list)
    updates: list[Write] = dc_field(default_factory=list)
    deletes: list[str] = dc_field(default_factory=list)

    def is_empty(self) -> bool:
        return not (self.assign_ids or self.creates or self.updates or self.deletes)

    def writes_empty(self) -> bool:
        return not (self.creates or self.updates or self.deletes)


@dataclass
class Plan:
    """Everything one sync run will do. Computed first, then applied."""

    ops: dict[str, SideOps]
    snapshot_upserts: list[SnapshotRow] = dc_field(default_factory=list)
    snapshot_deletes: list[str] = dc_field(default_factory=list)
    log: list[LogEntry] = dc_field(default_factory=list)
    deletions_propagated: dict[str, int] = dc_field(default_factory=dict)

    @classmethod
    def empty(cls, side_names: list[str]) -> Plan:
        return cls(
            ops={n: SideOps() for n in side_names},
            deletions_propagated={n: 0 for n in side_names},
        )

    def is_noop(self) -> bool:
        return (
            all(o.is_empty() for o in self.ops.values())
            and not self.snapshot_upserts
            and not self.snapshot_deletes
            and not self.log
        )

    def drop(self, sync_id: str) -> None:
        """Forget every write for a record (used when its ID could not be written back)."""
        for ops in self.ops.values():
            ops.creates = [w for w in ops.creates if w.sync_id != sync_id]
            ops.updates = [w for w in ops.updates if w.sync_id != sync_id]
            ops.deletes = [s for s in ops.deletes if s != sync_id]
        self.snapshot_upserts = [s for s in self.snapshot_upserts if s.sync_id != sync_id]
        self.snapshot_deletes = [s for s in self.snapshot_deletes if s != sync_id]

    def summary(self) -> dict[str, Any]:
        return {
            **{
                name: {
                    "ids_assigned": len(o.assign_ids),
                    "created": len(o.creates),
                    "updated": len(o.updates),
                    "deleted": len(o.deletes),
                }
                for name, o in self.ops.items()
            },
            "conflicts": sum(1 for e in self.log if e.event in ("conflict", "first_sync_mismatch")),
            "log_entries": len(self.log),
        }

    def describe(self) -> str:
        parts = []
        for name, o in self.ops.items():
            parts.append(
                f"{name}: +{len(o.creates)} created, ~{len(o.updates)} updated, "
                f"-{len(o.deletes)} deleted, {len(o.assign_ids)} IDs assigned"
            )
        s = self.summary()
        parts.append(f"conflicts: {s['conflicts']}, log entries: {s['log_entries']}")
        return " | ".join(parts)
