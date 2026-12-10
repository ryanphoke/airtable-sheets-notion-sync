# Two-Way Sync: Airtable and Google Sheets (with Conflict Handling)

[![Tests](https://github.com/ryanphoke/airtable-google-sheets-sync/actions/workflows/tests.yml/badge.svg)](https://github.com/ryanphoke/airtable-google-sheets-sync/actions/workflows/tests.yml)
[![Sync](https://github.com/ryanphoke/airtable-google-sheets-sync/actions/workflows/sync.yml/badge.svg)](https://github.com/ryanphoke/airtable-google-sheets-sync/actions/workflows/sync.yml)
![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

Keeps an Airtable table and a Google Sheet in sync in both directions, so a team can work on one project tracker in whichever tool they prefer.

Syncing sounds simple until two people edit the same row, someone sorts the sheet, a row is copy-pasted, or the job crashes halfway through. This project is mostly about those cases, and every one of them has a test.

![An edit in Airtable appearing in Google Sheets](docs/media/sync-demo.gif)
<sub>Live recording: an edit in Airtable shows up in Sheets on the next run. See [docs/RECORDING.md](docs/RECORDING.md) for how it's made.</sub>

## What it does

- **Matches records by a stable ID** (a `Sync ID` column), never by row position. Sorting, filtering, inserting rows or reordering columns can't break the link.
- **Detects changes on both sides** by comparing each record against a stored snapshot of the last agreed state, and uses last-modified timestamps to decide who is newer.
- **Resolves conflicts per field.** If both sides edited *different* fields of the same record, both edits are kept. If both edited the *same* field, the newest edit wins, and the conflict is written to a **"Sync log"** tab with both values.
- **Handles additions and deletions.** Deletions are soft by default: the row on the other side gets its `Deleted` box ticked instead of disappearing. Hard deletes are one setting away.
- **Runs on a schedule** on GitHub Actions, stays under both APIs' rate limits, and **never creates duplicates**, even after a crash or a lost state file. Each run posts a readable report (what changed, which conflicts were resolved) on its Actions page.
- **Maps columns that are named differently** in each tool ("Due Date" in Airtable, "Deadline" in Sheets) with one line of config.

## How it works

```mermaid
flowchart LR
    A[(Airtable)] -- fetch --> E
    S[(Google Sheets)] -- fetch --> E
    DB[(SQLite snapshot)] -- last agreed state --> E
    E{{"Engine: 3-way compare<br/>per Sync ID"}} --> P[Plan]
    P -- "1. write new IDs back" --> A & S
    P -- "2. creates / updates / deletes" --> A & S
    P -- "3. commit snapshot" --> DB
    P -- "4. conflicts" --> L[["Sync log tab"]]
```

Every run is **plan first, then apply**. The engine reads both sides and the snapshot. It works out every create, update, delete and conflict, checks the plan against safety rules, and only then writes. That is also what makes `--dry-run` exact.

For each `Sync ID` the engine compares three versions: Airtable's, Sheets', and the snapshot.

| In snapshot? | Airtable | Sheets | Outcome |
|---|---|---|---|
| no | ✓ | — | New in Airtable: create in Sheets |
| no | — | ✓ | New in Sheets: create in Airtable |
| no | ✓ | ✓ | Same ID on both but never synced (lost state, crash): compare, newest wins per field |
| yes | ✓ | ✓ | Push whichever side changed; if both changed, merge field by field (conflicts: newest wins + log) |
| yes | ✓ | — | Deleted in Sheets: flag `Deleted` in Airtable. If Airtable was *edited* meanwhile, keep the edit and re-create the row |
| yes | — | — | Deleted on both: forget it |

Values are normalized before comparing. Airtable omits empty fields where Sheets returns `""`, `1500` vs `1500.0` vs `"1,500"`, date serial numbers vs ISO dates, unchecked vs missing. Without this, every run would see phantom changes and bounce them back and forth.

### Write ordering (why crashes don't cause duplicates)

1. **New IDs are written into their source rows first.** If the run dies right after, the next run sees an ID that exists on one side only, and creates it once.
2. **Then creates, updates and deletes.** If one fails, the snapshot is not committed. The next run finds identical values under the same ID on both sides and just records them.
3. **The snapshot is committed in one SQLite transaction**, all or nothing.
4. **Conflicts are appended to the Sync log tab.** A logging failure never undoes a sync.

## Edge cases handled

Each row links to the test that proves it (103 tests, under 1 s, no network).

| Edge case | What happens | Test |
|---|---|---|
| Same field edited on both sides | Newest edit wins; both values logged to the Sync log tab | [test_conflicts.py](tests/test_conflicts.py) `test_same_field_newest_edit_wins_and_is_logged` |
| Different fields edited on both sides | Merged; neither edit lost, no conflict | `test_different_fields_are_merged_without_a_conflict` |
| Same edit made on both sides | Not a conflict; nothing written | `test_identical_edits_on_both_sides_are_not_a_conflict` |
| Equal or missing timestamps | Configurable tie-breaker side wins; reason logged | `test_equal_timestamps_use_the_tie_breaker`, `test_missing_timestamp_uses_the_tie_breaker` |
| Row deleted on one side | Other side's row gets `Deleted` ticked, not removed | [test_deletions.py](tests/test_deletions.py) `test_row_deleted_in_sheets_is_flagged_not_removed_in_airtable` |
| Deleted on one side, edited on the other | Edit wins; row re-created; logged as `delete_vs_edit` | `test_deleted_on_one_side_but_edited_on_the_other_keeps_the_edit` |
| Deleted on both sides | Forgotten cleanly | `test_deleted_on_both_sides_is_forgotten` |
| Soft-deleted row un-ticked | Restored on the other side; logged | `test_unticking_deleted_restores_the_row_on_the_other_side` |
| Hard-delete mode | Row removed on the other side | `test_hard_mode_removes_the_row_on_the_other_side` |
| Half the sheet deleted by accident | Run refused, nothing changed (`--force` overrides) | `test_mass_deletion_is_refused` |
| A side returns zero rows (wrong tab, API glitch) | Run refused instead of deleting everything | `test_an_empty_side_is_treated_as_an_error_not_a_mass_deletion` |
| New row on both sides at once | Both created on both sides, no duplicates | [test_no_duplicates.py](tests/test_no_duplicates.py) `test_new_row_on_both_sides_at_the_same_time` |
| Row copy-pasted including its Sync ID | Copy gets a new ID, synced as a new record; logged | `test_copy_pasted_row_with_the_same_id_gets_a_new_id` |
| Crash after writing IDs, before creating | Re-run creates exactly once | `test_crash_after_id_write_back_does_not_duplicate_on_rerun` |
| Crash after writing, before saving state | Re-run recognises it's already in sync | `test_crash_after_create_but_before_state_commit_does_not_duplicate` |
| State database lost (cache evicted) | Rebuilt from both sides; no duplicates; newest still wins | `test_lost_state_database_does_not_duplicate_anything` |
| Row deleted while the sync is running | Its copy is not created (no orphan) | `test_row_that_vanishes_before_its_id_is_written_is_not_copied` |
| Two runs overlap | Second run blocked by a lock; stale locks expire | `test_overlapping_runs_are_blocked_by_the_lock` |
| Sheet sorted, or rows inserted mid-sync | Rows found again by ID (or content), not position | `test_records_are_matched_by_id_not_row_position`, [test_sheets_adapter.py](tests/test_sheets_adapter.py) `test_id_is_written_to_the_right_row_even_after_rows_shift` |
| Columns reordered, extra columns added | Columns found by header name; unknown columns untouched | `test_columns_are_found_by_header_name_not_position`, `test_updates_follow_the_id_after_a_sort_and_leave_other_cells_alone` |
| Columns named differently in each tool | Mapped per side in config; the snapshot and log use one name | `test_mapped_column_names_are_read_and_written_under_the_sheet_header`, `test_mapped_column_names_on_the_airtable_side` |
| Text that looks like a formula (`=IMPORTXML(...)`) | Written as literal text (no formula injection) | `test_text_is_written_literally_no_formula_injection` |
| `00123`, `TRUE`, IDs that look like numbers | Stay text in Sheets | [test_normalize.py](tests/test_normalize.py) `test_native_conversions` |
| Empty vs missing, `1500` vs `"1,500"`, date serials | Normalized; no phantom changes | `test_numbers_agree`, `test_dates_including_sheets_serial_numbers` |
| Nothing changed | Zero writes; a quiet run only reads each side once | `test_second_run_without_changes_writes_nothing`, `test_full_sync_through_the_sheets_adapter_uses_few_api_calls` |
| Airtable 429 rate limit | Waits Airtable's 30 s penalty, retries | [test_airtable_adapter.py](tests/test_airtable_adapter.py) `test_rate_limit_response_waits_30_seconds_and_retries` |
| Transient 5xx / network errors | Exponential back-off with jitter; 4xx fails fast | [test_ratelimit_and_state.py](tests/test_ratelimit_and_state.py) |
| More than 100 Airtable records / more than 10 writes | Paged reads, writes batched in tens | `test_fetch_pages_through_everything`, `test_writes_are_batched_in_tens` |

## The Sync log

Every conflict and every judgment call is appended to a **Sync log** tab in the spreadsheet (created automatically), and also kept in the local SQLite state (`twoway-sync log`):

![The Sync log tab: two resolved conflicts and a copy-pasted row](docs/media/sync-log.png)
<sub>From a live run. Row 1: Status was set to "In progress" in Airtable at 23:26:03 and to "Done" in Sheets at 23:27:11; the newer edit (Sheets) won on both sides. Row 2: a row copy-pasted in Sheets, Sync ID included, was given a new ID instead of overwriting the original.</sub>

Events: `conflict`, `first_sync_mismatch`, `delete_vs_edit`, `restored`, `duplicate_id`.

## Try it without any accounts

The demo runs the real engine against two in-memory tables and shows each step side by side. Yellow cells changed, green rows are new, struck-through rows are soft-deleted.

```bash
pip install -e ".[dev]"
python -m twoway_sync demo          # add --fast to skip pauses
pytest                              # the edge-case suite
```

[![Terminal demo](docs/media/demo.svg)](docs/media/demo.svg)

## Setup

### 1. Airtable
Create a table (e.g. `Projects`) with your synced fields, plus:

| Field | Type |
|---|---|
| `Sync ID` | Single line text |
| `Deleted` | Checkbox |
| `Last Modified` | Last modified time (all fields) |

Create a [personal access token](https://airtable.com/create/tokens) with `data.records:read` and `data.records:write` on that base.

### 2. Google Sheets
- Add a `Projects` tab whose header row contains the same field names plus `Sync ID`, `Deleted` and `Last Modified` (any order).
- Create a Google Cloud service account with the Sheets API enabled, download its JSON key, and **share the spreadsheet with the service account's email** as Editor.
- Open **Extensions → Apps Script**, paste [apps_script/last_modified.gs](apps_script/last_modified.gs) and save. It stamps `Last Modified` whenever a person edits a row. That's how Sheets gets per-row timestamps; without it, conflicts fall back to the tie-breaker.

### 3. Configure and run locally
```bash
cp sync.example.toml sync.toml      # adjust table/tab names and [[fields]]
cp .env.example .env                # fill in your token, base ID, sheet ID, key path
                                    # (loaded automatically; real env vars take priority)

python -m twoway_sync check         # read-only: config, columns, access
python -m twoway_sync run --dry-run # see exactly what would change
python -m twoway_sync run
python -m twoway_sync watch         # sync every 3 s for 10 min: near-real-time, for demos
python -m twoway_sync log           # recent conflicts
```

**Columns named differently?** Map them in `sync.toml`; nothing else changes:
```toml
[[fields]]
name = "Due Date"      # the field's name in the snapshot and the Sync log
type = "date"
sheets = "Deadline"    # the Google Sheets header (or `airtable = "..."` for the Airtable side)
```

### 4. Schedule it (GitHub Actions)
[.github/workflows/sync.yml](.github/workflows/sync.yml) runs the sync **every 2 hours**, and on demand from the Actions tab (*Run workflow*, optionally as a dry run). Two hours fits Airtable's free plan, which allows 1,000 API requests a month; this schedule uses about 360. On a paid plan, change the cron to `*/5 * * * *` for every 5 minutes, GitHub's minimum.

Add the repository secrets `AIRTABLE_TOKEN`, `AIRTABLE_BASE_ID`, `GOOGLE_SHEET_ID` and `GOOGLE_SERVICE_ACCOUNT_JSON` (the key file's contents). A `concurrency` group keeps runs from overlapping. The SQLite snapshot is carried between runs in the Actions cache; if it is ever evicted, the next run rebuilds it safely (see the edge-cases table).

Each run writes a report to its page in the Actions tab:

> ### Sync run: 2026-12-09 23:56 UTC
> | | Airtable | Google Sheets |
> |---|---|---|
> | Created | 0 | 1 |
> | Updated | 1 | 0 |
> | Deleted | 0 | 0 |
> | New Sync IDs written | 0 | 0 |
>
> **Sync log: 1 entry**
>
> | Event | Field | Airtable value | Google Sheets value | Winner | Details |
> |---|---|---|---|---|---|
> | conflict | Status | In progress | Done | Google Sheets | both edited since last sync; sheets is newer |
>
> API requests: Airtable 3, Google Sheets 7

If a run is refused (for example by the mass-deletion guard), the report says so and that nothing was changed.

## Rate limits

| API | Limit | What the sync does |
|---|---|---|
| Airtable | 5 requests/s per base; a 429 blocks for 30 s | Token bucket at 4/s; 100-record pages; writes in batches of 10; honours the 30 s penalty |
| Google Sheets | 60 write requests/min per user | Token bucket at 50/min (burst 10); one read + one batched write per phase. A quiet run is **3 requests** (open the sheet and tab, one read), a busy one about 7 |

## Design decisions

- **Snapshot + timestamps, not timestamps alone.** Timestamps tell you *when* something changed but not *what*. Airtable's record-level modified time even changes when the sync itself writes. Comparing against the last agreed snapshot finds exactly which fields changed on which side; timestamps only break ties between conflicting edits.
- **Field-level merge.** "Newest record wins" would throw away the other person's edit to a different column. Only truly conflicting fields are resolved by time.
- **Soft delete by default.** A wrongly deleted row in a shared tracker is far worse than an extra ticked box. A deletion racing an edit keeps the edit.
- **Row order isn't synced.** Order is a per-person view preference (that's half the reason people pick different tools), and Airtable's API can't set it anyway: order belongs to each view, not the records. To make both tools look the same, give both the same sort (e.g. Due Date).
- **No content matching for new rows.** Two rows both called "Kickoff" might be different meetings; guessing would merge them. Only the ID links records.
- **Refuse suspicious runs.** If a side suddenly returns nothing, or a run would delete more than half the records, it stops without changing anything.
- **Tools are adapters.** The engine never talks to Airtable or Sheets directly; each tool is one adapter with three methods (`fetch`, `assign_ids`, `apply`). Syncing Notion, HubSpot or a database instead means writing one new adapter; the conflict, deletion and duplicate handling come for free.

## Project layout

```
src/twoway_sync/
  engine.py           three-way compare, field-level merge, safety checks, write ordering
  normalize.py        canonical values; native conversions per side
  state.py            SQLite snapshot, run history, sync log copy, run lock
  ratelimit.py        token bucket + retry/back-off
  adapters/airtable.py  REST API: paging, batches of 10, 429 handling
  adapters/sheets.py    gspread: header mapping, row relocation, Sync log tab
  adapters/memory.py    in-memory side for tests and the demo
  summary.py          the Markdown run report for GitHub Actions
  demo.py, cli.py
tests/                103 tests; fakes.py emulates the Airtable API and a worksheet
apps_script/          per-row Last Modified stamp for Sheets
.github/workflows/    scheduled sync + test matrix
```

## Limitations

- Synced field types: text, single select, number, checkbox, date. Attachments, linked records and multi-selects are not synced.
- Conflict timestamps are per record (that's what Airtable provides), so "newest" means the record edited most recently.
- GitHub's cron can start a few minutes late under load. For tighter timing, run the same `python -m twoway_sync run` from Lambda or any scheduler; the lock prevents overlaps.

## License

MIT. See [LICENSE](LICENSE).
