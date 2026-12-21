"""A Markdown report of a sync run, shown on the run's page in GitHub Actions.

GitHub renders whatever a step appends to the file named by $GITHUB_STEP_SUMMARY,
so anyone opening a run sees what changed and which conflicts were resolved
without reading logs. Outside Actions this does nothing.
"""

from __future__ import annotations

import os
from datetime import datetime

from twoway_sync.models import Plan


def _md(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ") if value else ""


def run_summary(
    plan: Plan,
    labels: dict[str, str],
    requests: dict[str, object],
    when: datetime,
    dry_run: bool = False,
    pair: str = "",
) -> str:
    sides = list(plan.ops)
    title = "Sync dry run (nothing written)" if dry_run else "Sync run"
    lines = [f"### {title}: {when:%Y-%m-%d %H:%M} UTC" + (f", {pair}" if pair else ""), ""]

    if all(ops.is_empty() for ops in plan.ops.values()):
        # (The snapshot may still be refreshed, e.g. after another runner synced.)
        lines.append("✅ **Already in sync.** Nothing to write.")
    else:
        lines += [
            "| | " + " | ".join(labels[s] for s in sides) + " |",
            "|---|" + "---|" * len(sides),
        ]
        for label, attr in (("Created", "creates"), ("Updated", "updates"), ("Deleted", "deletes"),
                            ("New Sync IDs written", "assign_ids")):
            lines.append(f"| {label} | " + " | ".join(str(len(getattr(plan.ops[s], attr))) for s in sides) + " |")

    if plan.log:
        lines += ["", f"**Sync log: {len(plan.log)} entr{'y' if len(plan.log) == 1 else 'ies'}**", "",
                  "| Event | Field | " + " | ".join(f"{labels[s]} value" for s in sides) + " | Winner | Details |",
                  "|---|---|" + "---|" * len(sides) + "---|---|"]
        for e in plan.log:
            values = " | ".join(_md(e.values.get(s, "")) for s in sides)
            lines.append(f"| {e.event} | {_md(e.field)} | {values} | {labels.get(e.winner, e.winner)} | {_md(e.detail)} |")

    if requests:
        lines += ["", "API requests: " + ", ".join(f"{labels.get(k, k)} {v}" for k, v in requests.items())]
    lines.append("")
    return "\n".join(lines)


def failure_summary(exc: BaseException, when: datetime, nothing_written: bool) -> str:
    """`nothing_written`: the run was refused before any write (safety check, lock, config)."""
    outcome = (
        "**Refused, nothing was changed.**" if nothing_written
        else "**Stopped partway.** The next run finishes the job without duplicating anything."
    )
    return "\n".join([
        f"### Sync run: {when:%Y-%m-%d %H:%M} UTC",
        "",
        f"❌ {outcome} `{type(exc).__name__}`: {_md(str(exc))}",
        "",
    ])


def write_step_summary(markdown: str) -> bool:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return False
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(markdown + "\n")
    return True
