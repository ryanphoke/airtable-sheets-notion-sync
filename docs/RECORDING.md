# Recording the portfolio media

Three pieces of media for the portfolio:

## 1. GIF: an edit in Airtable appearing in Google Sheets (`docs/media/sync-demo.gif`)

Setup: a real base and sheet configured as in the README, with a few rows already synced.

1. Put Airtable (left) and the Google Sheet (right) side by side; zoom both to ~110% so they're readable.
2. Start near-real-time syncing in a terminal (it can stay out of frame):
   `python -m twoway_sync watch --interval 2 --minutes 10`
   It syncs every 2 s; both tools refresh on their own, so you never switch windows.
3. Record (ScreenToGif on Windows, Kap on macOS, ~12 fps):
   - Change a row's **Status** in Airtable to `Done` (pick from the dropdown; it saves immediately).
   - Within ~3–5 s the Sheets cell updates. Hold on it for a second or two.
   - Optional second beat: edit **Owner** in Sheets and watch it arrive in Airtable.
4. Edit in ScreenToGif: delete idle frames before the first click, and select any remaining
   wait and use *Override delay* to shorten it. Aim for 8–12 s total, under 5 MB.

Each watch cycle costs one Airtable API request (the free plan allows 1,000 a month), so a
10-minute session uses about 300. Stop it with Ctrl+C when you're done.

## 2. Screenshot: the Sync log with a resolved conflict

1. Change the same row's **Status** in both tools: Airtable first, then Sheets a minute later.
2. Run the sync. Sheets wins (it's newer), and the Sync log tab gets a `conflict` row with both values.
3. Screenshot the **Sync log** tab: `docs/media/sync-log.png`.

## 3. Terminal demo (no accounts needed)

- SVG (already in the repo): `python -m twoway_sync demo --fast --export-svg docs/media/demo.svg`
- GIF: install [vhs](https://github.com/charmbracelet/vhs) and run `vhs docs/demo.tape` to get `docs/media/demo.gif`
