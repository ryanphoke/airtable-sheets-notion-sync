"""The sync engine: three-way comparison of left, right and the last snapshot.

For every Sync ID seen on either side or in the snapshot:

    in snapshot?  left   right   ->  outcome
    ------------  -----  ------      -----------------------------------------------
    no            yes    no          new on left: create on right
    no            no     yes         new on right: create on left
    no            yes    yes         same ID on both but never synced (lost state,
                                     crash mid-run): compare, newest wins per field
    yes           yes    yes         neither changed: nothing
                                     one changed: push its changed fields across
                                     both changed: field-level merge; a field both
                                     sides changed differently is a conflict, and
                                     the newest edit wins and is logged
    yes           yes    no          deleted on right. Unchanged on left: propagate
                                     the deletion (soft: flag Deleted). Edited on
                                     left: keep the edit, re-create on right, log it
    yes           no     no          deleted on both: forget it

The plan is computed completely before anything is written, so a dry run shows
exactly what would happen, and safety checks can refuse a plan before it runs.
Writes are ordered so that a crash at any point converges on the next run
without duplicates (see `run`).
"""

from __future__ import annotations

import logging
import socket
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from typing import Callable, Sequence

from twoway_sync.adapters import LogSink, SideAdapter
from twoway_sync.config import Schema, Settings
from twoway_sync.models import (
    Fields,
    IdAssignment,
    LogEntry,
    Plan,
    SnapshotRow,
    SourceRecord,
    Write,
)
from twoway_sync.normalize import TRUE, format_timestamp
from twoway_sync.state import StateStore

log = logging.getLogger(__name__)


class SafetyError(RuntimeError):
    """The plan looks like an accident (e.g. a wiped table); refuse to apply it."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_sync_id() -> str:
    # Prefixed so it can never be mistaken for a number or a date by Sheets.
    return "sync_" + uuid.uuid4().hex[:16]


class SyncEngine:
    def __init__(
        self,
        left: SideAdapter,
        right: SideAdapter,
        state: StateStore,
        schema: Schema,
        settings: Settings,
        *,
        log_sinks: Sequence[LogSink] = (),
        clock: Callable[[], datetime] = utcnow,
        id_factory: Callable[[], str] = new_sync_id,
    ):
        if left.name == right.name:
            raise ValueError("the two sides need different names")
        if settings.tie_breaker not in (left.name, right.name):
            raise ValueError(f"tie_breaker must be {left.name!r} or {right.name!r}")
        self.left, self.right = left, right
        self.state = state
        self.schema = schema
        self.settings = settings
        self.log_sinks = list(log_sinks)
        self.clock = clock
        self.id_factory = id_factory
        self.fields = schema.compare_fields

    # ------------------------------------------------------------------ running

    def run(self, dry_run: bool = False) -> Plan:
        started = self.clock()
        owner = f"{socket.gethostname()}:{uuid.uuid4().hex[:8]}"
        if not dry_run:
            self.state.acquire_lock(owner, started, self.settings.lock_ttl_seconds)
        try:
            plan = self.plan()
            if dry_run:
                return plan
            if plan.is_noop():
                log.info("nothing to sync")
                return plan
            self._apply(plan)
            self.state.commit(plan, started, self.clock())
            self._write_logs(plan)
            log.info("sync complete: %s", plan.describe())
            return plan
        finally:
            if not dry_run:
                self.state.release_lock(owner)

    def _apply(self, plan: Plan) -> None:
        # 1. Write new Sync IDs into their source rows BEFORE creating copies
        #    anywhere. If the run dies after this, the next run sees an ID that
        #    exists on one side only and creates it once. If an ID can't be
        #    written (the row vanished mid-run), its copy is not created.
        for side in (self.left, self.right):
            ops = plan.ops[side.name]
            if ops.assign_ids:
                failed = side.assign_ids(ops.assign_ids)
                for sid in failed:
                    log.warning("%s: could not write Sync ID %s back; skipping it this run", side.label, sid)
                    plan.drop(sid)
        # 2. Creates, updates, deletes. A failure here raises before the snapshot
        #    is committed; the next run then finds the same ID on both sides with
        #    equal values, or the pending change still pending, and converges.
        for side in (self.left, self.right):
            ops = plan.ops[side.name]
            if not ops.writes_empty():
                side.apply(ops)

    def _write_logs(self, plan: Plan) -> None:
        if not plan.log:
            return
        for sink in self.log_sinks:
            try:
                sink.write(plan.log)
            except Exception:  # the sync itself succeeded; a log failure must not undo it
                log.exception("could not write the sync log to %s", type(sink).__name__)

    # ----------------------------------------------------------------- planning

    def plan(self) -> Plan:
        records = {side.name: side.fetch() for side in (self.left, self.right)}
        snapshot = self.state.load_snapshot()
        self._guard_empty_side(records, snapshot)

        plan = Plan.empty([self.left.name, self.right.name])
        now = self.clock()
        left = self._index(self.left.name, records[self.left.name], snapshot, plan, now)
        right = self._index(self.right.name, records[self.right.name], snapshot, plan, now)

        for sid in sorted(set(left) | set(right) | set(snapshot)):
            self._reconcile(sid, left.get(sid), right.get(sid), snapshot.get(sid), plan, now)

        self._guard_mass_delete(plan, snapshot)
        return plan

    def _index(
        self,
        side: str,
        records: list[SourceRecord],
        snapshot: dict[str, SnapshotRow],
        plan: Plan,
        now: datetime,
    ) -> dict[str, SourceRecord]:
        """Map Sync ID -> record, handing out IDs to rows that need one.

        A row needs a new ID if it has none (added by a person) or if its ID is
        already used by another row on the same side (a copy-pasted row). Of a
        group sharing an ID, the one that still matches the snapshot keeps it.
        """
        groups: dict[str, list[SourceRecord]] = {}
        needs_id: list[SourceRecord] = []
        for rec in records:
            if rec.sync_id:
                groups.setdefault(rec.sync_id, []).append(rec)
            elif any(rec.fields.get(f, "") for f in self.fields):
                needs_id.append(rec)
            # else: a blank row with no ID (an empty row someone added, or Notion's
            # "+ New" left untouched). Ignored until someone types something in it.

        out: dict[str, SourceRecord] = {}
        for sid, group in groups.items():
            keeper = group[0]
            if len(group) > 1 and (snap := snapshot.get(sid)):
                keeper = next((r for r in group if not self._changed(r, snap)), keeper)
            out[sid] = keeper
            needs_id.extend(r for r in group if r is not keeper)

        for rec in needs_id:
            new_id = self.id_factory()
            plan.ops[side].assign_ids.append(IdAssignment(rec.ref, new_id, previous_id=rec.sync_id))
            if rec.sync_id:
                plan.log.append(
                    LogEntry(
                        now,
                        new_id,
                        "duplicate_id",
                        winner=side,
                        detail=f"row in {side} duplicated the Sync ID {rec.sync_id} (copy-pasted?); "
                        f"it was given this new ID and synced as a new record",
                    )
                )
            out[new_id] = replace(rec, sync_id=new_id)
        return out

    def _reconcile(
        self,
        sid: str,
        l: SourceRecord | None,
        r: SourceRecord | None,
        snap: SnapshotRow | None,
        plan: Plan,
        now: datetime,
    ) -> None:
        ln, rn = self.left.name, self.right.name

        if snap is None:
            if l and r:
                self._merge(sid, l, r, None, plan, now)
            elif l:
                self._create(plan, rn, sid, l, now)
            elif r:
                self._create(plan, ln, sid, r, now)
            return

        if l is None and r is None:
            plan.snapshot_deletes.append(sid)
            return

        if l and r:
            lc, rc = self._changed(l, snap), self._changed(r, snap)
            if lc and rc:
                self._merge(sid, l, r, snap.fields, plan, now)
            elif lc:
                self._push(plan, rn, sid, l, r, now)
            elif rc:
                self._push(plan, ln, sid, r, l, now)
            elif snap.tombstone:  # present on both again, identical: clear the tombstone
                plan.snapshot_upserts.append(SnapshotRow(sid, dict(l.fields)))
            return

        # Present on one side only.
        present, here, gone = (l, ln, rn) if l else (r, rn, ln)
        assert present is not None
        changed = self._changed(present, snap)

        if snap.tombstone:
            # Already deleted and handled. Only act if someone touched the leftover row.
            if not changed:
                return
            if self._soft_deleted(present):
                plan.snapshot_upserts.append(SnapshotRow(sid, dict(present.fields), tombstone=True))
                return
            self._create(plan, gone, sid, present, now)
            plan.log.append(
                LogEntry(now, sid, "restored", winner=here,
                         detail=f"un-deleted in {here}; re-created in {gone}")
            )
            return

        if changed:
            # Deleted on one side while edited on the other: the edit is newer
            # information than the deletion, and losing it is worse, so keep it.
            self._create(plan, gone, sid, present, now)
            plan.log.append(
                LogEntry(now, sid, "delete_vs_edit", winner=here,
                         detail=f"deleted in {gone} but edited in {here} since the last sync; "
                                f"kept the edit and re-created the row in {gone}")
            )
            return

        plan.deletions_propagated[here] += 1
        if self.schema.deletion_mode == "hard":
            plan.ops[here].deletes.append(sid)
            plan.snapshot_deletes.append(sid)
            return
        fields = dict(present.fields)
        if fields.get(self.schema.deleted_field) != TRUE:
            fields[self.schema.deleted_field] = TRUE
            plan.ops[here].updates.append(Write(sid, {self.schema.deleted_field: TRUE}, now))
        plan.snapshot_upserts.append(SnapshotRow(sid, fields, tombstone=True))

    # -- reconcile helpers ---------------------------------------------------------

    def _changed(self, rec: SourceRecord, snap: SnapshotRow) -> bool:
        return any(rec.fields.get(f, "") != snap.fields.get(f, "") for f in self.fields)

    def _soft_deleted(self, rec: SourceRecord) -> bool:
        return self.schema.deletion_mode == "soft" and rec.fields.get(self.schema.deleted_field) == TRUE

    def _full(self, fields: Fields) -> Fields:
        return {f: fields.get(f, "") for f in self.fields}

    def _create(self, plan: Plan, target: str, sid: str, src: SourceRecord, now: datetime) -> None:
        fields = self._full(src.fields)
        plan.ops[target].creates.append(Write(sid, fields, src.modified_at or now))
        plan.snapshot_upserts.append(SnapshotRow(sid, fields))

    def _push(self, plan: Plan, target: str, sid: str, src: SourceRecord, dst: SourceRecord, now: datetime) -> None:
        diff = {f: src.fields.get(f, "") for f in self.fields if src.fields.get(f, "") != dst.fields.get(f, "")}
        if diff:
            plan.ops[target].updates.append(Write(sid, diff, src.modified_at or now))
        plan.snapshot_upserts.append(SnapshotRow(sid, self._full(src.fields)))

    def _merge(
        self,
        sid: str,
        l: SourceRecord,
        r: SourceRecord,
        base: Fields | None,
        plan: Plan,
        now: datetime,
    ) -> None:
        """Field-level three-way merge. `base` is None when there is no snapshot."""
        ln, rn = self.left.name, self.right.name
        merged: Fields = {}
        for f in self.fields:
            lv, rv = l.fields.get(f, ""), r.fields.get(f, "")
            if lv == rv:
                merged[f] = lv
            elif base is not None and lv == base.get(f, ""):
                merged[f] = rv  # only right changed this field
            elif base is not None and rv == base.get(f, ""):
                merged[f] = lv  # only left changed this field
            else:
                winner, why = self._winner(l, r)
                merged[f] = lv if winner == ln else rv
                plan.log.append(
                    LogEntry(
                        now,
                        sid,
                        "conflict" if base is not None else "first_sync_mismatch",
                        field=f,
                        values={ln: lv, rn: rv},
                        winner=winner,
                        detail=why,
                    )
                )

        stamp = max((t for t in (l.modified_at, r.modified_at) if t), default=now)
        for target, rec in ((ln, l), (rn, r)):
            diff = {f: v for f, v in merged.items() if rec.fields.get(f, "") != v}
            if diff:
                plan.ops[target].updates.append(Write(sid, diff, stamp))
        plan.snapshot_upserts.append(SnapshotRow(sid, merged))

    def _winner(self, l: SourceRecord, r: SourceRecord) -> tuple[str, str]:
        ln, rn = self.left.name, self.right.name
        lt, rt = l.modified_at, r.modified_at
        if lt and rt and lt != rt:
            winner = ln if lt > rt else rn
            return winner, (
                f"both edited since last sync; {winner} is newer "
                f"({ln} {format_timestamp(lt)}, {rn} {format_timestamp(rt)})"
            )
        reason = "identical timestamps" if lt and rt else "a timestamp is missing"
        return self.settings.tie_breaker, f"both edited since last sync; {reason}, so tie-breaker {self.settings.tie_breaker} wins"

    # -- safety ---------------------------------------------------------------------

    def _guard_empty_side(self, records: dict[str, list[SourceRecord]], snapshot: dict[str, SnapshotRow]) -> None:
        live = sum(1 for s in snapshot.values() if not s.tombstone)
        if self.settings.allow_mass_delete or live == 0:
            return
        for name, recs in records.items():
            if not recs:
                raise SafetyError(
                    f"{name} returned no rows but {live} records were synced before. "
                    f"This looks like a wrong tab/table or an API problem, so nothing was changed. "
                    f"Run with --force if the table really was emptied."
                )

    def _guard_mass_delete(self, plan: Plan, snapshot: dict[str, SnapshotRow]) -> None:
        live = sum(1 for s in snapshot.values() if not s.tombstone)
        if self.settings.allow_mass_delete or live < self.settings.mass_delete_min_records:
            return
        for name, count in plan.deletions_propagated.items():
            if count / live > self.settings.max_delete_fraction:
                raise SafetyError(
                    f"this run would delete {count} of {live} records in {name} "
                    f"(limit {self.settings.max_delete_fraction:.0%}). Nothing was changed. "
                    f"Run with --force if that is intended."
                )
