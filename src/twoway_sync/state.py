"""Sync state in SQLite: the snapshot, a run history, a local copy of the sync log, and a run lock."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

from twoway_sync.models import LogEntry, Plan, SnapshotRow
from twoway_sync.normalize import format_timestamp, parse_timestamp

_SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshot (
    sync_id    TEXT PRIMARY KEY,
    fields     TEXT NOT NULL,
    tombstone  INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    summary     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sync_log (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    sync_id   TEXT NOT NULL,
    event     TEXT NOT NULL,
    field     TEXT NOT NULL,
    vals      TEXT NOT NULL,
    winner    TEXT NOT NULL,
    detail    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lock (
    name       TEXT PRIMARY KEY,
    owner      TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
"""


class LockError(RuntimeError):
    pass


class StateStore:
    def __init__(self, path: str = "sync_state.db"):
        # Autocommit mode; transactions are opened explicitly. The default
        # rollback journal (not WAL) keeps everything in the single .db file,
        # which is what the GitHub Actions cache saves between runs.
        self.conn = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.conn.executescript(_SCHEMA)

    def close(self) -> None:
        self.conn.close()

    # -- snapshot ---------------------------------------------------------------

    def load_snapshot(self) -> dict[str, SnapshotRow]:
        rows = self.conn.execute("SELECT sync_id, fields, tombstone FROM snapshot").fetchall()
        return {sid: SnapshotRow(sid, json.loads(fields), bool(tomb)) for sid, fields, tomb in rows}

    def commit(self, plan: Plan, started_at: datetime, finished_at: datetime) -> None:
        """Persist a successfully applied plan atomically: all of it or none of it."""
        now = format_timestamp(finished_at)
        c = self.conn
        c.execute("BEGIN IMMEDIATE")
        try:
            c.executemany(
                "INSERT INTO snapshot (sync_id, fields, tombstone, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(sync_id) DO UPDATE SET fields=excluded.fields, "
                "tombstone=excluded.tombstone, updated_at=excluded.updated_at",
                [(s.sync_id, json.dumps(s.fields, sort_keys=True), int(s.tombstone), now) for s in plan.snapshot_upserts],
            )
            c.executemany("DELETE FROM snapshot WHERE sync_id = ?", [(s,) for s in plan.snapshot_deletes])
            c.executemany(
                "INSERT INTO sync_log (timestamp, sync_id, event, field, vals, winner, detail) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (format_timestamp(e.timestamp), e.sync_id, e.event, e.field, json.dumps(e.values), e.winner, e.detail)
                    for e in plan.log
                ],
            )
            c.execute(
                "INSERT INTO runs (started_at, finished_at, summary) VALUES (?, ?, ?)",
                (format_timestamp(started_at), now, json.dumps(plan.summary())),
            )
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise

    # -- history ----------------------------------------------------------------

    def recent_log(self, limit: int = 20) -> list[LogEntry]:
        rows = self.conn.execute(
            "SELECT timestamp, sync_id, event, field, vals, winner, detail FROM sync_log ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            LogEntry(parse_timestamp(ts), sid, ev, f, json.loads(v), w, d)  # type: ignore[arg-type]
            for ts, sid, ev, f, v, w, d in reversed(rows)
        ]

    def run_count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]

    # -- lock -------------------------------------------------------------------

    def acquire_lock(self, owner: str, now: datetime, ttl_seconds: int = 900) -> None:
        """Stop two overlapping runs from both applying the same changes.

        A lock older than the TTL is treated as left behind by a crashed run.
        """
        c = self.conn
        c.execute("BEGIN IMMEDIATE")
        try:
            row = c.execute("SELECT owner, expires_at FROM lock WHERE name = 'sync'").fetchone()
            if row and row[0] != owner and parse_timestamp(row[1]) > now:  # type: ignore[operator]
                raise LockError(f"another sync run ({row[0]}) holds the lock until {row[1]}")
            c.execute(
                "INSERT OR REPLACE INTO lock (name, owner, expires_at) VALUES ('sync', ?, ?)",
                (owner, format_timestamp(now + timedelta(seconds=ttl_seconds))),
            )
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise

    def release_lock(self, owner: str) -> None:
        self.conn.execute("DELETE FROM lock WHERE name = 'sync' AND owner = ?", (owner,))


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
