"""The Markdown report written to the GitHub Actions run page."""

from conftest import T0, project_id
from twoway_sync.engine import SafetyError
from twoway_sync.summary import failure_summary, run_summary, write_step_summary

LABELS = {"airtable": "Airtable", "sheets": "Google Sheets"}


def test_summary_of_a_run_with_a_conflict(synced):
    sid = project_id(synced.at, "Budget")
    synced.at.edit(sid, {"Status": "In review"}, at=synced.later())
    synced.gs.edit(sid, {"Status": "A | B"}, at=synced.later())  # a pipe must not break the table
    plan = synced.sync()

    md = run_summary(plan, LABELS, {"airtable": 3, "sheets": 5}, T0)
    assert "| | Airtable | Google Sheets |" in md
    assert "| Updated | 1 | 0 |" in md
    assert r"| conflict | Status | In review | A \| B | Google Sheets |" in md
    assert "API requests: Airtable 3, Google Sheets 5" in md


def test_summary_of_a_quiet_run(synced):
    md = run_summary(synced.sync(), LABELS, {"airtable": 1, "sheets": 1}, T0)
    assert "Already in sync" in md and "| Created" not in md


def test_failure_summaries_distinguish_refused_from_partial():
    assert "Refused, nothing was changed" in failure_summary(SafetyError("8 of 12"), T0, nothing_written=True)
    assert "Stopped partway" in failure_summary(RuntimeError("timeout"), T0, nothing_written=False)


def test_summary_is_only_written_inside_github_actions(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert write_step_summary("x") is False
    target = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(target))
    assert write_step_summary("hello") and write_step_summary("again")
    assert target.read_text(encoding="utf-8") == "hello\nagain\n"
