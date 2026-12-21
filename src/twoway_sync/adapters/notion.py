"""Notion side, over the REST API (Notion-Version 2026-12-01).

A Notion database holds one or more data sources; rows are pages in a data
source, and each column is a typed property. So:

* The config names the database (the ID in its URL). The adapter looks up its
  data source and that data source's property types once, and checks that
  every synced field exists with a type it can read and write, before anything
  is read or written.
* Values are read and written in the shape the property's type needs (title and
  rich text are arrays of text runs, select and status are option names, and so
  on), so "Status" can be a select in one database and a status in another.
* "Last Modified" is the page's own `last_edited_time`. Like Airtable's, it also
  changes when the sync writes, which the snapshot compare allows for.
* Hard deletes move the page to the trash (it can be restored for 30 days).
* Notion allows about 3 requests a second per integration. There are no batch
  writes, so each create or update is one request; every request goes through
  the token bucket, and 429s wait for Retry-After.
"""

from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Sequence

from twoway_sync.config import NotionConfig, Schema
from twoway_sync.models import IdAssignment, SideOps, SourceRecord
from twoway_sync.normalize import TRUE, parse_timestamp, to_canonical
from twoway_sync.ratelimit import RateLimiter, RetryableHTTPError, with_retries

log = logging.getLogger(__name__)

API_ROOT = "https://api.notion.com/v1"
NOTION_VERSION = "2026-12-01"
PAGE_SIZE = 100
TEXT_CHUNK = 2000  # Notion's limit per text run

# Which Notion property types each synced field type may use.
COMPATIBLE: dict[str, tuple[str, ...]] = {
    "text": ("title", "rich_text", "url", "email", "phone_number"),
    "select": ("select", "status"),
    "number": ("number",),
    "checkbox": ("checkbox",),
    "date": ("date",),
}


class NotionError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class NotionSchemaError(NotionError):
    """The database is missing a synced property, or one has an unusable type."""


def _rich_text(value: str) -> list[dict]:
    return [{"type": "text", "text": {"content": value[i : i + TEXT_CHUNK]}} for i in range(0, len(value), TEXT_CHUNK)]


def _plain(runs: list[dict] | None) -> str:
    return "".join(r.get("plain_text") or r.get("text", {}).get("content", "") for r in runs or [])


def read_value(prop: dict) -> Any:
    """A Notion property value -> a plain Python value for `to_canonical`."""
    ptype = prop.get("type")
    value = prop.get(ptype) if ptype else None
    if ptype in ("title", "rich_text"):
        return _plain(value)
    if ptype in ("select", "status"):
        return value.get("name") if value else None
    if ptype == "date":
        return value.get("start") if value else None
    return value  # number, checkbox, url, email, phone_number: already plain


def write_value(ptype: str, ftype: str, canon: str, field: str) -> dict:
    """A canonical value -> the property value Notion expects for `ptype`."""
    if ptype in ("title", "rich_text"):
        return {ptype: _rich_text(canon)}
    if ptype in ("url", "email", "phone_number"):
        return {ptype: canon or None}
    if ptype in ("select", "status"):
        return {ptype: {"name": canon} if canon else None}
    if ptype == "checkbox":
        return {"checkbox": canon == TRUE}
    if ptype == "date":
        return {"date": {"start": canon} if canon else None}
    if ptype == "number":
        if canon == "":
            return {"number": None}
        try:
            d = Decimal(canon)
        except InvalidOperation:
            raise NotionError(f"Notion: {field!r} is a number property, but the value {canon!r} is not a number") from None
        return {"number": int(d) if d == d.to_integral_value() else float(d)}
    raise NotionSchemaError(f"Notion: property type {ptype!r} is not supported (field {field!r})")


class NotionSide:
    name = "notion"
    label = "Notion"

    def __init__(
        self,
        token: str,
        database_id: str,
        schema: Schema,
        *,
        data_source: str = "",
        limiter: RateLimiter | None = None,
        session: Any = None,
        sleep: Callable[[float], None] | None = None,
    ):
        if not token:
            raise NotionError("NOTION_TOKEN is not set")
        import requests  # imported here so the engine and tests don't need it

        self.database_id = database_id.replace("-", "")
        self.data_source_name = data_source
        self.schema = schema
        self.col = schema.columns(self.name)  # field name -> Notion property name
        self.limiter = limiter or RateLimiter(2.5, 1.0, burst=3)
        self.session = session or requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {token}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        })
        self._sleep = sleep
        self.data_source_id: str | None = None
        self.ptypes: dict[str, str] = {}  # property name -> Notion property type
        self._prop_ids: list[str] = []  # for filter_properties on queries
        self._page_ids: dict[str, str] = {}  # sync id -> page id, from the last fetch
        self.request_count = 0

    @classmethod
    def from_config(cls, cfg: NotionConfig, schema: Schema) -> NotionSide:
        return cls(
            cfg.token, cfg.database_id, schema, data_source=cfg.data_source,
            limiter=RateLimiter(cfg.requests_per_second, 1.0, burst=3),
        )

    # -- HTTP -----------------------------------------------------------------------

    def _request(self, method: str, path: str, *, params: Any = None, json: Any = None) -> dict:
        url = f"{API_ROOT}/{path}"

        def once() -> dict:
            self.limiter.acquire()
            self.request_count += 1
            resp = self.session.request(method, url, params=params, json=json, timeout=30)
            if resp.status_code == 429:
                try:
                    wait = float(resp.headers.get("Retry-After", 1))
                except (TypeError, ValueError):
                    wait = 1.0
                raise RetryableHTTPError(429, "rate limited", retry_after=wait)
            if resp.status_code == 409 or resp.status_code >= 500:  # 409: Notion's "conflict, retry"
                raise RetryableHTTPError(resp.status_code, resp.text[:200])
            if resp.status_code >= 400:
                raise NotionError(f"Notion {method} {path} failed with {resp.status_code}: {resp.text[:500]}",
                                  resp.status_code)
            return resp.json()

        kwargs = {"sleep": self._sleep} if self._sleep else {}
        return with_retries(once, what=f"Notion {method}", **kwargs)

    # -- schema -----------------------------------------------------------------------

    def _ensure_schema(self) -> None:
        if self.data_source_id is not None:
            return
        db = self._request("GET", f"databases/{self.database_id}")
        sources = db.get("data_sources") or []
        if not sources:
            raise NotionSchemaError("Notion: the database has no data sources (is the integration connected to it?)")
        if self.data_source_name:
            match = [s for s in sources if s.get("name") == self.data_source_name]
            if not match:
                names = ", ".join(repr(s.get("name")) for s in sources)
                raise NotionSchemaError(f"Notion: no data source named {self.data_source_name!r} (found {names})")
            source = match[0]
        elif len(sources) > 1:
            names = ", ".join(repr(s.get("name")) for s in sources)
            raise NotionSchemaError(f"Notion: the database has several data sources ({names}); set data_source in [notion]")
        else:
            source = sources[0]

        ds = self._request("GET", f"data_sources/{source['id']}")
        props: dict[str, dict] = ds.get("properties", {})
        s = self.schema
        problems = []
        wanted: list[tuple[str, tuple[str, ...]]] = [(s.id_field, ("rich_text",))]
        wanted += [(self.col[spec.name], COMPATIBLE[spec.type]) for spec in s.compare_specs]
        for prop_name, allowed in wanted:
            prop = props.get(prop_name)
            if prop is None:
                problems.append(f"missing property {prop_name!r} ({' or '.join(allowed)})")
            elif prop.get("type") not in allowed:
                problems.append(f"property {prop_name!r} is {prop.get('type')}, needs {' or '.join(allowed)}")
        if problems:
            raise NotionSchemaError("Notion database: " + "; ".join(problems))

        self.data_source_id = source["id"]
        self.ptypes = {name: p["type"] for name, p in props.items()}
        self._prop_ids = [props[name].get("id", name) for name, _ in wanted]

    # -- adapter interface ------------------------------------------------------------

    def fetch(self) -> list[SourceRecord]:
        self._ensure_schema()
        s = self.schema
        # Since 2026-12-01 a query returns only the title unless properties are named.
        params = [("filter_properties[]", pid) for pid in self._prop_ids]
        records: list[SourceRecord] = []
        self._page_ids = {}
        cursor = None
        while True:
            body: dict[str, Any] = {"page_size": PAGE_SIZE}
            if cursor:
                body["start_cursor"] = cursor
            data = self._request("POST", f"data_sources/{self.data_source_id}/query", params=params, json=body)
            for page in data.get("results", []):
                if page.get("in_trash"):
                    continue
                props = page.get("properties", {})
                sid = str(read_value(props.get(s.id_field, {})) or "").strip() or None
                fields = {
                    spec.name: to_canonical(spec.type, read_value(props.get(self.col[spec.name], {})))
                    for spec in s.compare_specs
                }
                modified = parse_timestamp(page.get("last_edited_time")) or parse_timestamp(page.get("created_time"))
                records.append(SourceRecord(sid, fields, modified, ref=page["id"]))
                if sid and sid not in self._page_ids:
                    self._page_ids[sid] = page["id"]
            if not data.get("has_more"):
                return records
            cursor = data.get("next_cursor")

    def assign_ids(self, assignments: Sequence[IdAssignment]) -> list[str]:
        failed = []
        for a in assignments:
            try:
                self._request("PATCH", f"pages/{a.ref}", json={"properties": {self.schema.id_field: {"rich_text": _rich_text(a.sync_id)}}})
            except NotionError as exc:
                if exc.status not in (400, 404):  # 404 gone, 400 trashed meanwhile
                    raise
                failed.append(a.sync_id)
                continue
            self._page_ids[a.sync_id] = a.ref
        return failed

    def apply(self, ops: SideOps) -> None:
        for w in ops.updates:
            page_id = self._page_ids.get(w.sync_id)
            if page_id is None:
                log.warning("Notion: no page for %s any more; skipping update", w.sync_id)
                continue
            self._request("PATCH", f"pages/{page_id}", json={"properties": self._native(w.fields)})

        for sid in ops.deletes:
            page_id = self._page_ids.pop(sid, None)
            if page_id:
                self._request("PATCH", f"pages/{page_id}", json={"in_trash": True})

        for w in ops.creates:
            properties = {self.schema.id_field: {"rich_text": _rich_text(w.sync_id)}, **self._native(w.fields)}
            page = self._request("POST", "pages", json={
                "parent": {"type": "data_source_id", "data_source_id": self.data_source_id},
                "properties": properties,
            })
            self._page_ids[w.sync_id] = page["id"]

    def _native(self, fields: dict[str, str]) -> dict[str, Any]:
        # last_edited_time is Notion's own, so it's never written.
        out = {}
        for name, canon in fields.items():
            prop = self.col[name]
            out[prop] = write_value(self.ptypes[prop], self.schema.type_of(name), canon, name)
        return out
