"""Command line: run / watch / check / log / demo."""

from __future__ import annotations

import argparse
import logging
import sys
import time
from datetime import datetime, timezone

from rich.console import Console
from rich.markup import escape
from rich.table import Table

from twoway_sync.adapters.airtable import AirtableError
from twoway_sync.adapters.sheets import SheetSchemaError
from twoway_sync.config import Config, ConfigError, load_config, load_dotenv
from twoway_sync.engine import SafetyError, SyncEngine
from twoway_sync.models import Plan
from twoway_sync.state import LockError, StateStore
from twoway_sync.summary import failure_summary, run_summary, write_step_summary

# Windows consoles and CI logs default to legacy code pages; the output uses ✓ ⟳ etc.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

console = Console()


def build_engine(cfg: Config) -> tuple[SyncEngine, StateStore]:
    from twoway_sync.adapters.airtable import AirtableSide
    from twoway_sync.adapters.sheets import connect

    state = StateStore(cfg.settings.state_path)
    airtable = AirtableSide.from_config(cfg.airtable, cfg.schema)
    sheets, log_sink = connect(cfg.sheets, cfg.schema, {airtable.name: airtable.label})
    engine = SyncEngine(airtable, sheets, state, cfg.schema, cfg.settings, log_sinks=[log_sink])
    return engine, state


def print_plan(plan: Plan, title: str) -> None:
    table = Table(title=title, title_justify="left")
    table.add_column("Side")
    table.add_column("Action")
    table.add_column("Sync ID")
    table.add_column("Fields")
    for side, ops in plan.ops.items():
        for a in ops.assign_ids:
            table.add_row(side, "assign ID", a.sync_id, f"(was {a.previous_id})" if a.previous_id else "")
        for w in ops.creates:
            table.add_row(side, "create", w.sync_id, ", ".join(f"{k}={v!r}" for k, v in w.fields.items() if v))
        for w in ops.updates:
            table.add_row(side, "update", w.sync_id, ", ".join(f"{k}={v!r}" for k, v in w.fields.items()))
        for sid in ops.deletes:
            table.add_row(side, "delete", sid, "")
    if table.row_count:
        console.print(table)
    print_log(plan.log)


def print_log(entries, title: str = "Sync log") -> None:
    if not entries:
        return
    sides = sorted({k for e in entries for k in e.values})
    table = Table(title=title, title_justify="left")
    for col in ["Time (UTC)", "Sync ID", "Event", "Field", *[f"{s} value" for s in sides], "Winner", "Details"]:
        table.add_column(col, overflow="fold")
    for e in entries:
        table.add_row(
            e.timestamp.strftime("%Y-%m-%d %H:%M:%S") if e.timestamp else "",
            e.sync_id, e.event, e.field,
            *[e.values.get(s, "") for s in sides],
            e.winner, e.detail,
        )
    console.print(table)


def cmd_run(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    cfg.settings.allow_mass_delete = args.force
    engine, state = build_engine(cfg)
    started = datetime.now(timezone.utc)
    try:
        plan = engine.run(dry_run=args.dry_run)
    except Exception as exc:
        refused = isinstance(exc, (SafetyError, LockError, ConfigError, AirtableError, SheetSchemaError))
        write_step_summary(failure_summary(exc, started, nothing_written=refused))
        raise
    finally:
        state.close()
    print_plan(plan, "Planned changes (dry run, nothing written)" if args.dry_run else "Applied changes")
    console.print(("[yellow]DRY RUN[/] " if args.dry_run else "") + plan.describe())
    sides = (engine.left, engine.right)
    requests = {s.name: getattr(s, "request_count", "?") for s in sides}
    console.print("API requests: " + ", ".join(f"{s.label} {requests[s.name]}" for s in sides))
    labels = {s.name: s.label for s in sides}
    write_step_summary(run_summary(plan, labels, requests, started, dry_run=args.dry_run))
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    """Sync every few seconds over one open connection: near-real-time, for demos.

    Every cycle costs at least one Airtable request (the free plan allows
    1,000 a month), so it stops by itself after --minutes.
    """
    from twoway_sync.demo import short

    cfg = load_config(args.config)
    interval = max(2.0, args.interval)
    engine, state = build_engine(cfg)
    logging.getLogger("twoway_sync").setLevel(logging.WARNING)  # one line per change, not per cycle
    deadline = time.monotonic() + args.minutes * 60
    cycles = changes = 0
    console.print(
        f"[bold cyan]watching[/] every {interval:g}s for up to {args.minutes:g} min "
        f"(Ctrl+C to stop). Edit either tool and the change follows."
    )
    try:
        while time.monotonic() < deadline:
            started = time.monotonic()
            cycles += 1
            try:
                plan = engine.run()
                if not plan.is_noop():
                    changes += 1
                    console.print(f"[dim]{datetime.now():%H:%M:%S}[/] [bold cyan]⟳[/] {escape(short(plan))}")
                    for entry in plan.log:
                        console.print(f"         [yellow]{entry.event}[/] {escape(entry.field)} → {escape(entry.winner)} wins")
            except (SafetyError, LockError, ConfigError, AirtableError, SheetSchemaError):
                raise
            except Exception as exc:  # transient (network, quota): report and keep watching
                console.print(f"[dim]{datetime.now():%H:%M:%S}[/] [red]sync failed, retrying next cycle:[/] {escape(str(exc))}")
            time.sleep(max(0.0, interval - (time.monotonic() - started)))
    except KeyboardInterrupt:
        pass
    finally:
        state.close()
    requests = ", ".join(f"{s.label} {getattr(s, 'request_count', '?')}" for s in (engine.left, engine.right))
    console.print(f"stopped after {cycles} cycles, {changes} with changes. API requests: {requests}")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    console.print(f"config OK: {len(cfg.schema.fields)} synced fields, deletion mode {cfg.schema.deletion_mode}")
    engine, state = build_engine(cfg)
    try:
        for side in (engine.left, engine.right):
            records = side.fetch()
            without_id = sum(1 for r in records if not r.sync_id)
            console.print(f"[green]✓[/] {side.label}: {len(records)} rows readable, {without_id} without a Sync ID yet")
        console.print(f"state: {len(state.load_snapshot())} records in snapshot, {state.run_count()} runs recorded")
    finally:
        state.close()
    return 0


def cmd_log(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    state = StateStore(cfg.settings.state_path)
    try:
        print_log(state.recent_log(args.n), f"Last {args.n} sync log entries")
    finally:
        state.close()
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    from twoway_sync.demo import run_demo

    run_demo(pause=0 if args.fast else args.pause, export_svg=args.export_svg)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="twoway-sync", description="Two-way sync: Airtable <-> Google Sheets")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    parser.add_argument("--env-file", default=".env", help="file of KEY=VALUE secrets (default: .env)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("run", help="run one sync cycle")
    p.add_argument("--config", default="sync.toml")
    p.add_argument("--dry-run", action="store_true", help="show what would change without writing")
    p.add_argument("--force", action="store_true", help="allow a run that deletes many records")
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("watch", help="sync every few seconds (near-real-time, for demos)")
    p.add_argument("--config", default="sync.toml")
    p.add_argument("--interval", type=float, default=3.0, help="seconds between syncs (min 2)")
    p.add_argument("--minutes", type=float, default=10.0, help="stop after this long (protects API quotas)")
    p.set_defaults(fn=cmd_watch)

    p = sub.add_parser("check", help="validate config and connectivity (read-only)")
    p.add_argument("--config", default="sync.toml")
    p.set_defaults(fn=cmd_check)

    p = sub.add_parser("log", help="show recent sync log entries from the local state")
    p.add_argument("--config", default="sync.toml")
    p.add_argument("-n", type=int, default=20)
    p.set_defaults(fn=cmd_log)

    p = sub.add_parser("demo", help="offline walkthrough with in-memory tables (no accounts needed)")
    p.add_argument("--fast", action="store_true", help="no pauses")
    p.add_argument("--pause", type=float, default=1.6, help="seconds between steps")
    p.add_argument("--export-svg", metavar="PATH", help="also save the output as an SVG")
    p.set_defaults(fn=cmd_demo)

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    load_dotenv(args.env_file)
    try:
        return args.fn(args)
    except (ConfigError, SafetyError, LockError, AirtableError, SheetSchemaError) as exc:
        console.print(f"[red]error:[/] {escape(str(exc))}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
