"""Configuration: a TOML file for the shape of the data, env vars for secrets."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from twoway_sync.normalize import FIELD_TYPES


class ConfigError(ValueError):
    pass


SIDES = ("airtable", "sheets", "notion")  # every tool there is an adapter for
LABELS = {"airtable": "Airtable", "sheets": "Google Sheets", "notion": "Notion"}


@dataclass(frozen=True)
class FieldSpec:
    """One synced field. `name` is the field's canonical name (used in the
    snapshot and the Sync log); `airtable` / `sheets` / `notion` override the
    column name in that tool, for when the tools don't use the same name."""

    name: str
    type: str = "text"
    airtable: str | None = None
    sheets: str | None = None
    notion: str | None = None

    def column(self, side: str) -> str:
        """This field's column name in the given tool ("airtable", "sheets" or "notion")."""
        return getattr(self, side, None) or self.name


@dataclass(frozen=True)
class Schema:
    """The columns that are synced, plus the three bookkeeping columns."""

    fields: tuple[FieldSpec, ...]
    id_field: str = "Sync ID"
    modified_field: str = "Last Modified"
    deleted_field: str = "Deleted"
    deletion_mode: str = "soft"  # soft: flag the row Deleted; hard: remove it

    @property
    def compare_specs(self) -> tuple[FieldSpec, ...]:
        """Fields whose values are compared and synced."""
        if self.deletion_mode == "soft":
            return self.fields + (FieldSpec(self.deleted_field, "checkbox"),)
        return self.fields

    @property
    def compare_fields(self) -> tuple[str, ...]:
        return tuple(f.name for f in self.compare_specs)

    def type_of(self, name: str) -> str:
        for f in self.compare_specs:
            if f.name == name:
                return f.type
        raise KeyError(name)

    def columns(self, side: str) -> dict[str, str]:
        """Canonical field name -> column name in the given tool."""
        return {f.name: f.column(side) for f in self.compare_specs}


@dataclass
class Settings:
    tie_breaker: str = "airtable"  # side that wins when timestamps are equal or missing
    max_delete_fraction: float = 0.5  # refuse runs that would delete more than this share
    mass_delete_min_records: int = 10  # ...once at least this many records are synced
    allow_mass_delete: bool = False  # set by --force
    state_path: str = "sync_state.db"
    lock_ttl_seconds: int = 900


@dataclass
class AirtableConfig:
    token: str
    base_id: str
    table: str
    requests_per_second: float = 4.0  # Airtable allows 5/s per base; keep headroom


@dataclass
class SheetsConfig:
    spreadsheet_id: str
    worksheet: str
    log_worksheet: str = "Sync log"
    requests_per_minute: float = 50.0  # Sheets allows 60 writes/min per user; keep headroom
    credentials_json: str = ""  # service-account JSON contents (CI)
    credentials_file: str = ""  # or a path to it (local)


@dataclass
class NotionConfig:
    token: str
    database_id: str
    data_source: str = ""  # only needed if the database has several data sources
    requests_per_second: float = 2.5  # Notion allows about 3/s per integration


@dataclass
class Config:
    schema: Schema
    settings: Settings
    airtable: AirtableConfig | None = None
    sheets: SheetsConfig | None = None
    notion: NotionConfig | None = None
    # The synced tools, in order. With two, they sync with each other. With
    # three, the first is the hub: each other tool syncs with it in turn.
    sides: tuple[str, ...] = ("airtable", "sheets")
    path: Path = field(default_factory=lambda: Path("sync.toml"))

    @property
    def hub(self) -> str:
        return self.sides[0]

    @property
    def pairs(self) -> list[tuple[str, str]]:
        """(hub, other) for every other tool, in the configured order."""
        return [(self.hub, other) for other in self.sides[1:]]

    def state_path(self, other: str) -> str:
        """The first pair keeps `state_path`; later pairs get their own file next to it,
        e.g. sync_state-notion.db."""
        base = self.settings.state_path
        if other == self.sides[1] or base == ":memory:":
            return base
        p = Path(base)
        return str(p.with_name(f"{p.stem}-{other}{p.suffix}"))


def load_dotenv(path: str | Path = ".env") -> list[str]:
    """Load KEY=VALUE lines from a .env file into the environment.

    Variables that are already set win, so real environment variables (e.g.
    GitHub Actions secrets) are never overridden. Returns the keys it set.
    """
    path = Path(path)
    if not path.is_file():
        return []
    loaded = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value
            loaded.append(key)
    return loaded


def _expand(value: object) -> object:
    if isinstance(value, str):
        return os.path.expandvars(value)
    return value


def _require(section: dict, key: str, where: str) -> str:
    value = _expand(section.get(key, ""))
    if not value or (isinstance(value, str) and value.startswith("${")):
        raise ConfigError(f"[{where}] {key} is not set (check the config file and environment variables)")
    return str(value)


def build_schema(raw_fields: list[dict], sync: dict) -> Schema:
    if not raw_fields:
        raise ConfigError("at least one [[fields]] entry is required")
    specs = []
    for f in raw_fields:
        name = str(f.get("name", "")).strip()
        ftype = str(f.get("type", "text")).strip()
        if not name:
            raise ConfigError("every [[fields]] entry needs a name")
        if ftype not in FIELD_TYPES:
            raise ConfigError(f"field {name!r}: type must be one of {', '.join(FIELD_TYPES)}")
        overrides = {side: str(f[side]).strip() for side in SIDES if str(f.get(side, "")).strip()}
        specs.append(FieldSpec(name, ftype, **overrides))
    schema = Schema(
        fields=tuple(specs),
        id_field=sync.get("id_field", "Sync ID"),
        modified_field=sync.get("modified_field", "Last Modified"),
        deleted_field=sync.get("deleted_field", "Deleted"),
        deletion_mode=sync.get("deletion_mode", "soft"),
    )
    if schema.deletion_mode not in ("soft", "hard"):
        raise ConfigError("deletion_mode must be 'soft' or 'hard'")
    names = [f.name for f in specs]
    reserved = {schema.id_field, schema.modified_field, schema.deleted_field}
    if len(set(names)) != len(names):
        raise ConfigError("field names must be unique")
    if clash := reserved.intersection(names):
        raise ConfigError(f"{', '.join(sorted(clash))} is a bookkeeping column; don't list it under [[fields]]")
    for side in SIDES:
        columns = [f.column(side) for f in specs]
        if len(set(columns)) != len(columns):
            raise ConfigError(f"two fields map to the same {side} column")
        if clash := reserved.intersection(columns):
            raise ConfigError(f"a field maps to the {side} bookkeeping column {', '.join(sorted(clash))}")
    return schema


def load_config(path: str | Path) -> Config:
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"config file not found: {path} (copy sync.example.toml to start)")
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    sync = raw.get("sync", {})
    # SYNC_SIDES (e.g. "airtable,sheets,notion") overrides the file, so a scheduled
    # workflow can add a tool with a repository variable instead of a code change.
    raw_sides = os.environ.get("SYNC_SIDES", "").strip() or sync.get("sides", ["airtable", "sheets"])
    if isinstance(raw_sides, str):
        raw_sides = [s for s in raw_sides.split(",") if s.strip()]
    sides = tuple(str(s).strip().lower() for s in raw_sides)
    if unknown := [s for s in sides if s not in SIDES]:
        raise ConfigError(f"sides: unknown tool {', '.join(unknown)} (choose from {', '.join(SIDES)})")
    if len(sides) not in (2, 3) or len(set(sides)) != len(sides):
        raise ConfigError("sides must list two or three different tools, e.g. [\"airtable\", \"sheets\"]")

    schema = build_schema(raw.get("fields", []), sync)
    settings = Settings(
        tie_breaker=sync.get("tie_breaker", sides[0]),
        max_delete_fraction=float(sync.get("max_delete_fraction", 0.5)),
        mass_delete_min_records=int(sync.get("mass_delete_min_records", 10)),
        state_path=str(_expand(sync.get("state_path", "sync_state.db"))),
    )
    if settings.tie_breaker not in sides:
        raise ConfigError(f"tie_breaker must be one of the synced tools: {', '.join(sides)}")

    cfg = Config(schema=schema, settings=settings, sides=sides, path=path)
    if "airtable" in sides:
        at = raw.get("airtable", {})
        cfg.airtable = AirtableConfig(
            token=os.environ.get("AIRTABLE_TOKEN", ""),
            base_id=_require(at, "base_id", "airtable"),
            table=_require(at, "table", "airtable"),
            requests_per_second=float(at.get("requests_per_second", 4.0)),
        )
    if "sheets" in sides:
        gs = raw.get("sheets", {})
        cfg.sheets = SheetsConfig(
            spreadsheet_id=_require(gs, "spreadsheet_id", "sheets"),
            worksheet=_require(gs, "worksheet", "sheets"),
            log_worksheet=str(gs.get("log_worksheet", "Sync log")),
            requests_per_minute=float(gs.get("requests_per_minute", 50.0)),
            credentials_json=os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", ""),
            credentials_file=os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", ""),
        )
    if "notion" in sides:
        no = raw.get("notion", {})
        cfg.notion = NotionConfig(
            token=os.environ.get("NOTION_TOKEN", ""),
            database_id=_require(no, "database_id", "notion"),
            data_source=str(_expand(no.get("data_source", ""))),
            requests_per_second=float(no.get("requests_per_second", 2.5)),
        )
    return cfg
