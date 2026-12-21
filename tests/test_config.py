"""Config: choosing the tools, the [notion] section, per-pair state files, and how the CLI wires pairs."""

import textwrap

import pytest

from twoway_sync.adapters.memory import FakeClock, MemoryLogSink, MemorySide
from twoway_sync.config import ConfigError, load_config

FIELDS = """
[[fields]]
name = "Project"
notion = "Name"

[[fields]]
name = "Status"
type = "select"
"""

SECTIONS = """
[airtable]
base_id = "appX"
table = "Projects"

[sheets]
spreadsheet_id = "sheetX"
worksheet = "Projects"

[notion]
database_id = "${NOTION_DATABASE_ID}"
"""


def write(tmp_path, sync: str, sections: str = SECTIONS):
    path = tmp_path / "sync.toml"
    path.write_text(textwrap.dedent(f"[sync]\n{sync}\n{sections}\n{FIELDS}"), encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def notion_env(monkeypatch):
    monkeypatch.delenv("SYNC_SIDES", raising=False)
    monkeypatch.setenv("NOTION_DATABASE_ID", "db123")
    monkeypatch.setenv("NOTION_TOKEN", "ntn_test")
    monkeypatch.setenv("AIRTABLE_TOKEN", "pat_test")


def test_default_is_airtable_and_sheets_as_before(tmp_path):
    cfg = load_config(write(tmp_path, "", SECTIONS.split("[notion]")[0]))
    assert cfg.sides == ("airtable", "sheets") and cfg.notion is None
    assert cfg.pairs == [("airtable", "sheets")]
    assert cfg.settings.tie_breaker == "airtable"
    assert cfg.state_path("sheets") == "sync_state.db", "existing deployments keep their state file"


def test_airtable_and_notion_only_needs_those_sections(tmp_path):
    cfg = load_config(write(tmp_path, 'sides = ["airtable", "notion"]', SECTIONS.replace("[sheets]", "[unused]")))
    assert cfg.sheets is None and cfg.notion.database_id == "db123" and cfg.notion.token == "ntn_test"
    assert cfg.schema.columns("notion")["Project"] == "Name"


def test_three_tools_sync_through_the_first_with_a_state_file_per_pair(tmp_path):
    cfg = load_config(write(tmp_path, 'sides = ["airtable", "sheets", "notion"]\ntie_breaker = "notion"'))
    assert cfg.hub == "airtable"
    assert cfg.pairs == [("airtable", "sheets"), ("airtable", "notion")]
    assert cfg.state_path("sheets") == "sync_state.db"
    assert cfg.state_path("notion") == "sync_state-notion.db"


@pytest.mark.parametrize("sync, message", [
    ('sides = ["airtable", "hubspot"]', "unknown tool hubspot"),
    ('sides = ["airtable"]', "two or three different tools"),
    ('sides = ["notion", "notion"]', "two or three different tools"),
    ('sides = ["airtable", "notion"]\ntie_breaker = "sheets"', "tie_breaker must be one of"),
])
def test_bad_tool_choices_are_explained(tmp_path, sync, message):
    with pytest.raises(ConfigError, match=message):
        load_config(write(tmp_path, sync))


def test_a_missing_notion_database_id_is_explained(tmp_path, monkeypatch):
    monkeypatch.delenv("NOTION_DATABASE_ID")
    with pytest.raises(ConfigError, match=r"\[notion\] database_id is not set"):
        load_config(write(tmp_path, 'sides = ["airtable", "notion"]'))


def test_cli_builds_one_engine_per_pair_with_the_tie_breaker_that_fits(tmp_path, monkeypatch):
    import twoway_sync.adapters.sheets as sheets_module
    from twoway_sync.cli import Sync

    seen_labels = {}

    def fake_connect(cfg, schema, labels):
        seen_labels.update(labels)
        return MemorySide("sheets", schema, FakeClock(None), label="Google Sheets"), MemoryLogSink()

    monkeypatch.setattr(sheets_module, "connect", fake_connect)
    monkeypatch.chdir(tmp_path)
    cfg = load_config(write(tmp_path, 'sides = ["airtable", "sheets", "notion"]\ntie_breaker = "notion"'))
    sync = Sync(cfg)
    try:
        [first, second] = sync.hub.engines
        assert (first.left.name, first.right.name) == ("airtable", "sheets")
        assert (second.left.name, second.right.name) == ("airtable", "notion")
        assert first.settings.tie_breaker == "airtable", "notion isn't in the first pair, so the hub breaks ties"
        assert second.settings.tie_breaker == "notion"
        assert first.left is second.left, "one Airtable connection serves both pairs"
        assert list(seen_labels) == ["airtable", "sheets", "notion"], "Sync log columns follow the configured order"
        assert (tmp_path / "sync_state-notion.db").exists()
    finally:
        sync.close()


def test_sync_sides_variable_overrides_the_file(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNC_SIDES", "airtable, sheets ,notion")
    cfg = load_config(write(tmp_path, 'sides = ["airtable", "sheets"]'))
    assert cfg.sides == ("airtable", "sheets", "notion")


def test_the_example_config_loads_as_shipped(monkeypatch):
    from pathlib import Path

    for var in ("AIRTABLE_BASE_ID", "GOOGLE_SHEET_ID"):
        monkeypatch.setenv(var, "x")
    monkeypatch.delenv("SYNC_SIDES", raising=False)
    example = Path(__file__).parent.parent / "sync.example.toml"
    assert load_config(example).sides == ("airtable", "sheets")
    monkeypatch.setenv("SYNC_SIDES", "airtable,sheets,notion")
    assert load_config(example).notion.database_id == "db123"
