"""Offline walkthrough: the real engine, run against two in-memory tables.

No accounts needed. Each step shows both tools side by side: yellow cells
changed since the previous frame, green rows are new, struck-through rows are
soft-deleted. Record it as a GIF with docs/demo.tape (vhs), or export an SVG.
"""

from __future__ import annotations

import itertools
import logging
import time
from datetime import datetime, timezone

from rich.columns import Columns
from rich.console import Console
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from twoway_sync.adapters.memory import FakeClock, MemoryLogSink, MemorySide
from twoway_sync.config import FieldSpec, Schema, Settings
from twoway_sync.engine import SyncEngine
from twoway_sync.models import Plan
from twoway_sync.normalize import TRUE
from twoway_sync.state import StateStore

FIELDS = ("Project", "Owner", "Status")


def short(plan: Plan) -> str:
    if plan.is_noop():
        return "nothing to do (0 writes)"
    parts = []
    for name, label in (("airtable", "Airtable"), ("sheets", "Sheets")):
        o = plan.ops[name]
        bits = [f"{n} {what}" for n, what in ((len(o.creates), "created"), (len(o.updates), "updated"), (len(o.deletes), "deleted")) if n]
        parts.append(f"{label}: {', '.join(bits) or 'no change'}")
    ids = sum(len(o.assign_ids) for o in plan.ops.values())
    if ids:
        parts.append(f"{ids} new Sync IDs written back")
    conflicts = plan.summary()["conflicts"]
    if conflicts:
        parts.append(f"{conflicts} conflict{'s' * (conflicts > 1)} resolved")
    return " | ".join(parts)


class Demo:
    def __init__(self, console: Console, pause: float):
        self.console = console
        self.pause = pause
        self.clock = FakeClock(datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc))
        self.schema = Schema(fields=(FieldSpec("Project"), FieldSpec("Owner"), FieldSpec("Status", "select")))
        self.at = MemorySide("airtable", self.schema, self.clock, label="Airtable")
        self.gs = MemorySide("sheets", self.schema, self.clock, label="Google Sheets", sync_writes_bump_modified=False)
        self.sink = MemoryLogSink()
        counter = itertools.count(1)
        self.engine = SyncEngine(
            self.at, self.gs, StateStore(":memory:"), self.schema, Settings(tie_breaker="airtable"),
            log_sinks=[self.sink], clock=self.clock, id_factory=lambda: f"sync_{next(counter):03d}",
        )
        self._seen: dict[int, dict] = {}  # id(row) -> fields at the previous frame

    # -- rendering ---------------------------------------------------------------------

    def table(self, side: MemorySide) -> Table:
        t = Table(expand=True, show_edge=False, pad_edge=False, header_style="bold")
        for col, width in (("Sync ID", 8), ("Project", 16), ("Owner", 6), ("Status", 11), ("Del", 3), ("Edited", 6)):
            t.add_column(col, width=width, no_wrap=True, overflow="ellipsis")
        for row in side.rows:
            before = self._seen.get(id(row))
            deleted = row.fields.get("Deleted") == TRUE
            base = "dim strike" if deleted else ("green" if before is None and self._seen else "")
            cells = [Text(row.sync_id or "—", style=base or ("red" if not row.sync_id else ""))]
            if before is not None and before.get("_id") != row.sync_id:
                cells[0].stylize("bold black on yellow")
            for f in FIELDS:
                style = base
                if before is not None and before.get(f) != row.fields.get(f):
                    style = "bold black on yellow"
                cells.append(Text(row.fields.get(f, ""), style=style))
            cells.append(Text("✓" if deleted else "", style="bold black on yellow" if before is not None and before.get("Deleted") != row.fields.get("Deleted") else ""))
            cells.append(Text(row.modified_at.strftime("%H:%M") if row.modified_at else "", style="dim"))
            t.add_row(*cells)
        return t

    def show(self, caption: str) -> None:
        panels = [
            Panel(self.table(self.at), title="[bold #fcb400]Airtable[/]", border_style="#fcb400", width=69),
            Panel(self.table(self.gs), title="[bold #0f9d58]Google Sheets[/]", border_style="#0f9d58", width=69),
        ]
        self.console.print(Text(caption, style="italic"))
        self.console.print(Columns(panels))
        self._seen = {
            id(r): {**r.fields, "_id": r.sync_id} for side in (self.at, self.gs) for r in side.rows
        }
        self.wait()

    def step(self, n: int, title: str) -> None:
        self.console.print()
        self.console.print(Rule(f"[bold]{n}. {title}", align="left"))

    def sync(self) -> None:
        self.clock.advance(minutes=1)
        self.console.print(f"[bold cyan]⟳ sync at {self.clock.now:%H:%M}[/] ", end="")
        self.console.print(f"[cyan]{short(self.engine.run())}[/]")
        self.show("after sync:")

    def show_log(self) -> None:
        t = Table(title="Sync log tab", title_justify="left", title_style="bold", expand=True)
        for col in ("Time", "Sync ID", "Event", "Field", "Airtable value", "Sheets value", "Winner", "Details"):
            t.add_column(col, overflow="fold")
        for e in self.sink.entries:
            t.add_row(
                f"{e.timestamp:%H:%M}", e.sync_id, e.event, e.field,
                e.values.get("airtable", ""), e.values.get("sheets", ""),
                e.winner, e.detail,
            )
        self.console.print(t)
        self.wait()

    def wait(self) -> None:
        if self.pause:
            time.sleep(self.pause)

    # -- the story -----------------------------------------------------------------------

    def run(self) -> None:
        at, gs, clock = self.at, self.gs, self.clock
        self.console.print(Rule("[bold]Two-Way Sync: Airtable ⇄ Google Sheets (with conflict handling)"))

        self.step(1, "First sync: 3 projects in Airtable, 1 in Sheets, nothing linked yet")
        for name, owner, status in (
            ("Website redesign", "Maya", "In progress"),
            ("Q1 budget", "Priya", "Not started"),
            ("Vendor audit", "Leo", "In progress"),
        ):
            at.add({"Project": name, "Owner": owner, "Status": status})
        gs.add({"Project": "Hiring plan", "Owner": "Sam", "Status": "Blocked"})
        self.show("before: rows have no Sync IDs")
        self.sync()

        web = at.find_by("Project", "Website redesign").sync_id
        budget = at.find_by("Project", "Q1 budget").sync_id
        audit = at.find_by("Project", "Vendor audit").sync_id

        self.step(2, "An edit in Airtable appears in Google Sheets")
        at.edit(web, {"Status": "Done"}, at=clock.advance(minutes=2))
        self.show("Maya marks 'Website redesign' Done in Airtable:")
        self.sync()

        self.step(3, "Conflict: both sides edit the same field")
        at.edit(budget, {"Status": "In review"}, at=clock.advance(minutes=1))
        gs.edit(budget, {"Status": "Approved"}, at=clock.advance(minutes=2))
        self.show("Airtable sets 'In review' at 09:05, Sheets sets 'Approved' at 09:07:")
        self.sync()
        self.console.print("[bold]Newest edit wins[/] (Sheets, 09:07), and the conflict is logged:")
        self.show_log()

        self.step(4, "A row deleted in Sheets is soft-deleted in Airtable")
        gs.remove(audit)
        self.show("someone deletes the 'Vendor audit' row in Sheets:")
        self.sync()

        self.step(5, "A new row on both sides at the same time")
        at.add({"Project": "Office move", "Owner": "Leo", "Status": "Not started"}, at=clock.advance(minutes=1))
        gs.add({"Project": "Team offsite", "Owner": "Maya", "Status": "Not started"}, at=clock.now)
        self.show("one new row in each tool, before the next sync:")
        self.sync()

        self.step(6, "A copy-pasted row (Sync ID included) is not treated as the same record")
        src = gs.find(web)
        gs.add({**src.fields, "Project": "Website v2", "Status": "Not started"}, sync_id=web, at=clock.advance(minutes=1))
        self.show("a Sheets row is duplicated, so two rows share one Sync ID:")
        self.sync()

        self.step(7, "Run again: nothing changed, so nothing is written")
        self.console.print(f"[bold cyan]⟳ sync[/] [cyan]{short(self.engine.run())}[/]")
        self.console.print()
        self.show_log()


def run_demo(pause: float = 1.6, export_svg: str | None = None) -> None:
    logging.getLogger("twoway_sync").setLevel(logging.WARNING)  # the frames tell the story
    console = Console(record=bool(export_svg), width=140)
    Demo(console, pause).run()
    if export_svg:
        console.save_svg(export_svg, title="twoway-sync demo")
        console.print(f"[dim]saved {export_svg}[/]")
