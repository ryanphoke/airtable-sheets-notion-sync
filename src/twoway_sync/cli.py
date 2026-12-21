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

from dataclasses import replace

from twoway_sync.adapters.airtable import AirtableError
from twoway_sync.adapters.notion import NotionError
from twoway_sync.adapters.sheets import SheetSchemaError
from twoway_sync.config import LABELS, Config, ConfigError, load_config, load_dotenv
from twoway_sync.engine import SafetyError, SyncEngine
from twoway_sync.hub import HubSync, PairResult
from twoway_sync.models import Plan
from twoway_sync.state import LockError, StateStore
from twoway_sync.summary import failure_summary, run_summary, write_step_summary

# Windows consoles and CI logs default to legacy code pages; the output uses ✓ ⟳ etc.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

console = Console()

# Errors that stop a run before anything is written; reported without a traceback.
REFUSALS = (SafetyError, LockError, ConfigError, AirtableError, SheetSchemaError, NotionError)


class Sync:
    """The configured tools, one engine per pair, and their state files."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.sides: dict = {}
        self.states: list[StateStore] = []
        log_sinks = []
        labels = {s: LABELS[s] for s in cfg.sides}  # Sync log columns, in the configured order
        for name in cfg.sides:
            if name == "airtable":
                from twoway_sync.adapters.airtable import AirtableSide

                self.sides[name] = AirtableSide.from_config(cfg.airtable, cfg.schema)
            elif name == "notion":
                from twoway_sync.adapters.notion import NotionSide

                self.sides[name] = NotionSide.from_config(cfg.notion, cfg.schema)
            elif name == "sheets":
                from twoway_sync.adapters.sheets import connect

                self.sides[name], sink = connect(cfg.sheets, cfg.schema, labels)
                log_sinks.append(sink)
        engines = []
        for hub, other in cfg.pairs:
            state = StateStore(cfg.state_path(other))
            self.states.append(state)
            tie = cfg.settings.tie_breaker if cfg.settings.tie_breaker in (hub, other) else hub
            engines.append(SyncEngine(self.sides[hub], self.sides[other], state, cfg.schema,
                                      replace(cfg.settings, tie_breaker=tie), log_sinks=log_sinks))
        self.hub = HubSync(engines)

    @property
    def labels(self) -> dict[str, str]:
        return {n: s.label for n, s in self.sides.items()}

    def requests(self) -> dict[str, object]:
        return {n: getattr(s, "request_count", "?") for n, s in self.sides.items()}

    def close(self) -> None:
        for state in self.states:
            state.close()


def pair_title(result: PairResult, labels: dict[str, str]) -> str:
    left, right = result.sides
    return f"{labels[left]} ↔ {labels[right]}" + (" (second pass)" if result.follow_up else "")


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
    sync = Sync(cfg)
    started = datetime.now(timezone.utc)
    try:
        results = sync.hub.run(dry_run=args.dry_run)
    except Exception as exc:
        write_step_summary(failure_summary(exc, started, nothing_written=isinstance(exc, REFUSALS)))
        raise
    finally:
        sync.close()
    labels, requests = sync.labels, sync.requests()
    if args.dry_run and len(results) > 1:
        console.print("[yellow]Each pair is planned on its own; changes one pair would carry to the hub "
                      "reach the other tools on the real run.[/]")
    for result in results:
        title = pair_title(result, labels)
        print_plan(result.plan, f"{title}: " + ("planned changes (dry run, nothing written)" if args.dry_run else "applied changes"))
        console.print(("[yellow]DRY RUN[/] " if args.dry_run else "") + f"{title}: {result.plan.describe()}")
        pair_labels = {n: labels[n] for n in result.sides}
        write_step_summary(run_summary(result.plan, pair_labels, {}, started, dry_run=args.dry_run, pair=title))
    console.print("API requests: " + ", ".join(f"{labels[n]} {v}" for n, v in requests.items()))
    write_step_summary("API requests: " + ", ".join(f"{labels[n]} {v}" for n, v in requests.items()) + "\n")
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    """Sync every few seconds over one open connection: near-real-time, for demos.

    Every cycle costs at least one Airtable request (the free plan allows
    1,000 a month), so it stops by itself after --minutes.
    """
    from twoway_sync.demo import short

    cfg = load_config(args.config)
    interval = max(2.0, args.interval)
    sync = Sync(cfg)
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
                changed = False
                for result in sync.hub.run():
                    plan = result.plan
                    if plan.is_noop():
                        continue
                    changed = True
                    console.print(f"[dim]{datetime.now():%H:%M:%S}[/] [bold cyan]⟳[/] {escape(short(plan))}")
                    for entry in plan.log:
                        console.print(f"         [yellow]{entry.event}[/] {escape(entry.field)} → {escape(entry.winner)} wins")
                changes += changed
            except REFUSALS:
                raise
            except Exception as exc:  # transient (network, quota): report and keep watching
                console.print(f"[dim]{datetime.now():%H:%M:%S}[/] [red]sync failed, retrying next cycle:[/] {escape(str(exc))}")
            time.sleep(max(0.0, interval - (time.monotonic() - started)))
    except KeyboardInterrupt:
        pass
    finally:
        sync.close()
    requests = ", ".join(f"{sync.labels[n]} {v}" for n, v in sync.requests().items())
    console.print(f"stopped after {cycles} cycles, {changes} with changes. API requests: {requests}")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    console.print(f"config OK: {len(cfg.schema.fields)} synced fields, deletion mode {cfg.schema.deletion_mode}")
    sync = Sync(cfg)
    try:
        for side in sync.sides.values():
            records = side.fetch()
            without_id = sum(1 for r in records if not r.sync_id)
            console.print(f"[green]✓[/] {side.label}: {len(records)} rows readable, {without_id} without a Sync ID yet")
        for (hub, other), state in zip(cfg.pairs, sync.states):
            console.print(f"state {LABELS[hub]} ↔ {LABELS[other]}: {len(state.load_snapshot())} records in snapshot, "
                          f"{state.run_count()} runs recorded")
    finally:
        sync.close()
    return 0


def cmd_log(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    for hub, other in cfg.pairs:
        state = StateStore(cfg.state_path(other))
        try:
            title = f"Last {args.n} sync log entries" + (f", {LABELS[hub]} ↔ {LABELS[other]}" if len(cfg.pairs) > 1 else "")
            print_log(state.recent_log(args.n), title)
        finally:
            state.close()
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    from twoway_sync.demo import run_demo

    run_demo(pause=0 if args.fast else args.pause, export_svg=args.export_svg)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="twoway-sync", description="Two-way sync between Airtable, Google Sheets and Notion")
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
    except REFUSALS as exc:
        console.print(f"[red]error:[/] {escape(str(exc))}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
