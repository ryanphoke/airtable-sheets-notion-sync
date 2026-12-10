/**
 * Stamps "Last Modified" (ISO-8601, UTC) on every row a person edits.
 *
 * Google Sheets has no per-row modified time, and the sync needs one to decide
 * which edit is newer when both tools changed the same field.
 *
 * Install: in the spreadsheet, Extensions > Apps Script, paste this file, save.
 * It's a simple trigger, so no authorization is needed.
 *
 * onEdit fires only for edits made in the Sheets UI, not for API writes, so
 * the sync's own writes don't re-stamp rows (the sync stamps them itself).
 */
const SHEET_NAME = 'Projects';
const MODIFIED_HEADER = 'Last Modified';
const IGNORED_HEADERS = ['Sync ID', 'Last Modified'];

function onEdit(e) {
  const range = e.range;
  const sheet = range.getSheet();
  if (sheet.getName() !== SHEET_NAME) return;

  const headers = sheet.getRange(1, 1, 1, sheet.getLastColumn()).getValues()[0].map(String);
  const modCol = headers.indexOf(MODIFIED_HEADER) + 1;
  if (modCol === 0) return;

  // Ignore edits that only touch bookkeeping columns.
  let relevant = false;
  for (let c = range.getColumn(); c <= range.getLastColumn(); c++) {
    if (!IGNORED_HEADERS.includes(headers[c - 1])) relevant = true;
  }
  if (!relevant) return;

  const firstRow = Math.max(range.getRow(), 2); // never the header
  const lastRow = range.getLastRow();           // pastes can cover many rows
  if (lastRow < firstRow) return;

  const stamp = new Date().toISOString();
  const target = sheet.getRange(firstRow, modCol, lastRow - firstRow + 1, 1);
  target.setNumberFormat('@'); // keep it as text so it reads back unchanged
  target.setValues(Array.from({ length: lastRow - firstRow + 1 }, () => [stamp]));
}
