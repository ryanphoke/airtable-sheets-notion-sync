"""Three or more tools, kept in step through a hub.

The engine syncs two tools. For three, one tool is the hub and every other
tool syncs with it: with Airtable as the hub, Airtable <-> Sheets, then
Airtable <-> Notion. Each pair has its own snapshot, and all three tools share
the same Sync IDs, because every record's ID passes through the hub.

An edit in a later tool (Notion) reaches the hub in its pair's turn, after the
earlier pairs have run. So when a later pair writes to the hub, the earlier
pairs run once more, and one run still carries every change to every tool.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from twoway_sync.engine import SyncEngine
from twoway_sync.models import Plan


@dataclass
class PairResult:
    engine: SyncEngine
    plan: Plan
    follow_up: bool = False  # a second pass, to pass on changes a later pair made to the hub

    @property
    def sides(self) -> tuple[str, str]:
        return self.engine.left.name, self.engine.right.name


class HubSync:
    def __init__(self, engines: Sequence[SyncEngine]):
        if not engines:
            raise ValueError("at least one pair is needed")
        hubs = {e.left.name for e in engines}
        if len(hubs) != 1:
            raise ValueError("every pair must have the hub as its left side")
        self.engines = list(engines)
        self.hub = engines[0].left.name

    def run(self, dry_run: bool = False) -> list[PairResult]:
        results = [PairResult(e, e.run(dry_run=dry_run)) for e in self.engines]
        if dry_run:
            return results  # a dry run writes nothing, so a second pass would plan the same
        # The last pair that changed the hub decides how many earlier pairs must hear about it.
        last = max((i for i, r in enumerate(results) if i and r.plan.ops[self.hub].writes_empty() is False), default=0)
        for engine in self.engines[:last]:
            results.append(PairResult(engine, engine.run(), follow_up=True))
        return results
