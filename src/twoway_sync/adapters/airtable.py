"""Airtable side, over the REST API.

Plain `requests` rather than a client library, so that every HTTP call passes
through the rate limiter: list pages, and creates / updates / deletes in
batches of 10 (Airtable's per-request maximum).
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Sequence
from urllib.parse import quote

from twoway_sync.config import AirtableConfig, Schema
from twoway_sync.models import IdAssignment, SideOps, SourceRecord
from twoway_sync.normalize import parse_timestamp, to_airtable, to_canonical
from twoway_sync.ratelimit import RateLimiter, RetryableHTTPError, with_retries

log = logging.getLogger(__name__)

API_ROOT = "https://api.airtable.com/v0"
BATCH = 10
RATE_LIMIT_PENALTY_SECONDS = 30.0  # Airtable blocks for 30 s after a 429


class AirtableError(RuntimeError):
    pass


def _chunks(items: list, size: int = BATCH):
    for i in range(0, len(items), size):
        yield items[i : i + size]


class AirtableSide:
    name = "airtable"
    label = "Airtable"

    def __init__(
        self,
        token: str,
        base_id: str,
        table: str,
        schema: Schema,
        *,
        limiter: RateLimiter | None = None,
        session: Any = None,
        sleep: Callable[[float], None] | None = None,
    ):
        if not token:
            raise AirtableError("AIRTABLE_TOKEN is not set")
        import requests  # imported here so the engine and tests don't need it

        self.url = f"{API_ROOT}/{base_id}/{quote(table, safe='')}"
        self.schema = schema
        self.col = schema.columns(self.name)  # field name -> Airtable column name
        self.limiter = limiter or RateLimiter(4, 1.0)
        self.session = session or requests.Session()
        self.session.headers.update({"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        self._sleep = sleep
        self._record_ids: dict[str, str] = {}  # sync id -> Airtable record id, from the last fetch
        self.request_count = 0

    @classmethod
    def from_config(cls, cfg: AirtableConfig, schema: Schema) -> AirtableSide:
        return cls(cfg.token, cfg.base_id, cfg.table, schema, limiter=RateLimiter(cfg.requests_per_second, 1.0))

    # -- HTTP -----------------------------------------------------------------------

    def _request(self, method: str, *, params: Any = None, json: Any = None) -> dict:
        def once() -> dict:
            self.limiter.acquire()
            self.request_count += 1
            resp = self.session.request(method, self.url, params=params, json=json, timeout=30)
            if resp.status_code == 429:
                raise RetryableHTTPError(429, "rate limited", retry_after=RATE_LIMIT_PENALTY_SECONDS)
            if resp.status_code >= 500:
                raise RetryableHTTPError(resp.status_code, resp.text[:200])
            if resp.status_code >= 400:
                raise AirtableError(f"Airtable {method} failed with {resp.status_code}: {resp.text[:500]}")
            return resp.json()

        kwargs = {"sleep": self._sleep} if self._sleep else {}
        return with_retries(once, what=f"Airtable {method}", **kwargs)

    # -- adapter interface ------------------------------------------------------------

    def fetch(self) -> list[SourceRecord]:
        s = self.schema
        wanted = [s.id_field, *self.col.values()] + ([s.modified_field] if s.modified_field else [])
        base_params = [("pageSize", "100")] + [("fields[]", f) for f in wanted]
        records: list[SourceRecord] = []
        self._record_ids = {}
        offset = None
        while True:
            params = base_params + ([("offset", offset)] if offset else [])
            data = self._request("GET", params=params)
            for raw in data.get("records", []):
                f = raw.get("fields", {})
                sid = str(f.get(s.id_field, "") or "").strip() or None
                fields = {spec.name: to_canonical(spec.type, f.get(self.col[spec.name])) for spec in s.compare_specs}
                modified = parse_timestamp(f.get(s.modified_field)) if s.modified_field else None
                records.append(
                    SourceRecord(sid, fields, modified or parse_timestamp(raw.get("createdTime")), ref=raw["id"])
                )
                if sid and sid not in self._record_ids:
                    self._record_ids[sid] = raw["id"]
            offset = data.get("offset")
            if not offset:
                return records

    def assign_ids(self, assignments: Sequence[IdAssignment]) -> list[str]:
        payload = [{"id": a.ref, "fields": {self.schema.id_field: a.sync_id}} for a in assignments]
        for chunk in _chunks(payload):
            self._request("PATCH", json={"records": chunk})
        for a in assignments:
            self._record_ids[a.sync_id] = a.ref
        return []

    def apply(self, ops: SideOps) -> None:
        updates = []
        for w in ops.updates:
            rec_id = self._record_ids.get(w.sync_id)
            if rec_id is None:
                log.warning("Airtable: no record for %s any more; skipping update", w.sync_id)
                continue
            updates.append({"id": rec_id, "fields": self._native(w.fields)})
        for chunk in _chunks(updates):
            self._request("PATCH", json={"records": chunk, "typecast": True})

        delete_ids = [self._record_ids[s] for s in ops.deletes if s in self._record_ids]
        for chunk in _chunks(delete_ids):
            self._request("DELETE", params=[("records[]", rid) for rid in chunk])

        creates = [{"fields": {self.schema.id_field: w.sync_id, **self._native(w.fields)}} for w in ops.creates]
        for chunk in _chunks(creates):
            data = self._request("POST", json={"records": chunk, "typecast": True})
            for raw in data.get("records", []):
                sid = raw.get("fields", {}).get(self.schema.id_field)
                if sid:
                    self._record_ids[sid] = raw["id"]

    def _native(self, fields: dict[str, str]) -> dict[str, Any]:
        # The Last Modified field is computed by Airtable, so it's never written.
        return {self.col[name]: to_airtable(self.schema.type_of(name), v) for name, v in fields.items()}

