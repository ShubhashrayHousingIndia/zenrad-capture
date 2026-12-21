/**
 * Zenrad: Google Sheet receiver for the TeleCRM capture (tools/telecrm_capture.py).
 *
 * Paste this into the Google Sheet "marketing data" (Extensions > Apps Script), or into a new standalone project at
 * script.google.com with the Script Property SHEET_ID set. See docs/ZENRAD.md for the setup.
 * It writes only to the tab "Zenrad_Leads", keyed by a one-way lead key. It stores the lead's name (the owner asked for
 * it on 20 Dec 2026) but never phone numbers or emails: it blanks any value that looks like one, and strips them from names.
 *
 * The shared secret lives in Project Settings > Script Properties as SHARED_SECRET (you create it; it is never in code).
 *
 * v5 (21 Dec 2026): call activity. When a lead's Calls Count, Connected Call Count or Total Call Duration goes up
 * between two runs, one row is added to the tab "Zenrad_CallActivity" with what was added and the time window
 * (previous capture to this capture). This feeds live call-count and talk-time charts without opening any lead.
 *
 * v6 (21 Dec 2026): status log. When a lead already in the Sheet shows a different Status, Assignee, Rating,
 * Interested Project, Next Follow-up On, Site Visit Schedule Date or Site Visit Done Date, one row per changed field is
 * added to the tab "Zenrad_StatusLog": the window, the lead, the field, the old value and the new value.
 *
 * v7 (21 Dec 2026): backfill. A backfill upsert (backfill: true) adds leads new to the Sheet without call-activity
 * rows, so the one-off history load does not flood Zenrad_CallActivity. Changes to leads already there are logged.
 *
 * v8 (21 Dec 2026): TeleCRM exports. The export job (tools/telecrm_export.py) sends each saved TeleCRM export whole,
 * every column as exported (the owner chose this, CRM Note included), with export_begin / export_rows /
 * export_commit. They go to a separate spreadsheet, "Zenrad TeleCRM exports" (made on first use; its id is kept in the
 * Script Property EXPORT_SHEET_ID), one tab per export. Rows are written to a loading tab and swapped in only when all
 * have arrived. Cells are stored as plain text exactly as exported; a value that starts with "=" gets a leading
 * apostrophe so it can never run as a formula. The "_exports" tab lists each copy (tab, rows, columns, times).
 *
 * v9 (22 Dec 2026): smaller export tabs. Google allows 10 million cells per spreadsheet, empty ones included, and a new
 * tab starts with 26 columns. The loading tab now keeps only as many columns as the export has. No exported column or
 * row is removed.
 *
 * v10 (22 Dec 2026): full exports as files, recent rows in the Sheet (the owner chose the last 90 days). Before a tab is
 * replaced, the job sends the complete export as a zip file (archive_file). It is saved in the Google Drive folder
 * "Zenrad TeleCRM archive" (made on first use; its id is kept in the Script Property ARCHIVE_FOLDER_ID), read back and
 * compared. There is one file per export and month: a newer copy of the same month replaces the older one, which goes to
 * the Drive bin. A large export comes in numbered parts. A file with far fewer rows than the last saved one is refused. Run setupArchive once from the editor.
 */

const TAB = 'Zenrad_Leads';
const KEY = 'lead_key';
const COLUMNS = ['Status', 'Rating', 'Assignee', 'Lead Source', 'Lead Type', 'Interested Project', 'Created On',
  'Last Activity On', 'Next Follow-up On', 'Site Visit Schedule Date', 'Site Visit Done Date', 'First Call',
  'First Successful Call', 'Calls Count', 'Connected Call Count', 'Total Call Duration', 'Facebook Campaign',
  'Facebook Ad Set Name', 'Facebook Ad'];
const HEADER = [KEY].concat(COLUMNS, ['captured_at', 'Name', 'TeleCRM ID']);  // Name added 20 Dec 2026 at the owner's request
const MAX_ROWS_PER_CALL = 2000;
const CALL_TAB = 'Zenrad_CallActivity';
const CALL_HEADER = ['window_from', 'window_to', 'lead_key', 'TeleCRM ID', 'Name', 'Assignee', 'Status',
  'calls_added', 'connected_added', 'talk_seconds_added', 'calls_total', 'connected_total', 'talk_seconds_total',
  'first_seen'];
const LOG_TAB = 'Zenrad_StatusLog';
const LOG_HEADER = ['window_from', 'window_to', 'lead_key', 'TeleCRM ID', 'Name', 'Assignee', 'field', 'old_value',
  'new_value'];
const LOGGED_FIELDS = ['Status', 'Assignee', 'Rating', 'Interested Project', 'Next Follow-up On',
  'Site Visit Schedule Date', 'Site Visit Done Date'];

function doPost(e) {
  try {
    const body = JSON.parse((e && e.postData && e.postData.contents) || '{}');
    const props = PropertiesService.getScriptProperties();
    const secret = props.getProperty('SHARED_SECRET');
    if (!secret || secret.length < 24) return reply({ok: false, error: 'SHARED_SECRET is not set (24+ characters)'});
    if (!sameText(String(body.secret || ''), secret)) return reply({ok: false, error: 'unauthorised'});

    if (body.action === 'watermark') {
      return reply({ok: true, watermark: props.getProperty('WATERMARK') || null});
    }
    if (body.action === 'ids') {
      // Which of these lead keys already have a TeleCRM ID in the Sheet.
      const want = new Set((Array.isArray(body.keys) ? body.keys : []).slice(0, 500).map(String));
      const sheet = tab();
      const last = sheet.getLastRow();
      const ids = {};
      if (last > 1 && want.size) {
        const col = HEADER.indexOf('TeleCRM ID') + 1;
        const keys = sheet.getRange(2, 1, last - 1, 1).getValues();
        const vals = sheet.getRange(2, col, last - 1, 1).getValues();
        keys.forEach((k, i) => { if (want.has(k[0]) && vals[i][0]) ids[k[0]] = vals[i][0]; });
      }
      return reply({ok: true, ids: ids});
    }
    if (body.action === 'export_begin' || body.action === 'export_rows' || body.action === 'export_commit') {
      return reply(exportAction(body));
    }
    if (body.action === 'archive_file') return reply(archiveAction(body));
    if (body.action !== 'upsert') return reply({ok: false, error: 'unknown action'});
    if (JSON.stringify(body.columns) !== JSON.stringify(COLUMNS)) return reply({ok: false, error: 'column list changed'});
    const rows = Array.isArray(body.rows) ? body.rows : [];
    if (rows.length > MAX_ROWS_PER_CALL) return reply({ok: false, error: 'too many rows'});

    const lock = LockService.getScriptLock();
    lock.waitLock(30000);
    try {
      const sheet = tab();
      const last = sheet.getLastRow();
      // Read the whole table once, change it in memory, write it back once: row-by-row writes are too slow.
      const table = last > 1 ? sheet.getRange(2, 1, last - 1, HEADER.length).getValues() : [];
      const where = new Map(table.map((row, i) => [row[0], i]));
      const capturedAt = String(body.captured_at || new Date().toISOString()).slice(0, 40);
      let added = 0, updated = 0;
      const appends = [];
      const activity = [];
      const changes = [];
      rows.forEach(r => {
        const key = String(r[KEY] || '');
        if (!/^[0-9a-f]{64}$/.test(key)) return;
        const values = [key].concat(COLUMNS.map(c => clean(r[c])), [capturedAt, cleanName(r.Name), cleanId(r['TeleCRM ID'])]);
        if (where.has(key) && where.get(key) >= 0) {
          const old = table[where.get(key)];
          // A pass that did not see a column sends nothing for it: keep the value already there.
          const merged = values.map((v, i) => (v === '' && r[HEADER[i]] === undefined ? old[i] : v));
          const act = callActivity(old, merged, false);
          if (act) activity.push(act);
          fieldChanges(old, merged).forEach(c => changes.push(c));
          table[where.get(key)] = merged;
          updated++;
        } else if (!where.has(key)) {
          const act = body.backfill ? null : callActivity(null, values, true);
          if (act) activity.push(act);
          appends.push(values);
          where.set(key, -1);
          added++;
        }
      });
      if (updated) sheet.getRange(2, 1, table.length, HEADER.length).setValues(table);
      if (appends.length) {
        ensureRows(sheet, last + appends.length);
        sheet.getRange(last + 1, 1, appends.length, HEADER.length).setValues(appends);
      }
      if (activity.length) {
        const calls = callTab(sheet.getParent());
        ensureRows(calls, calls.getLastRow() + activity.length);
        calls.getRange(calls.getLastRow() + 1, 1, activity.length, CALL_HEADER.length).setValues(activity);
      }
      if (changes.length) {
        const log = logTab(sheet.getParent());
        ensureRows(log, log.getLastRow() + changes.length);
        log.getRange(log.getLastRow() + 1, 1, changes.length, LOG_HEADER.length).setValues(changes);
      }
      if (body.watermark && /^\d{4}-\d{2}-\d{2}T/.test(String(body.watermark))) {
        props.setProperty('WATERMARK', String(body.watermark).slice(0, 40));
      }
      return reply({ok: true, added: added, updated: updated, call_activity: activity.length,
        status_changes: changes.length});
    } finally {
      lock.releaseLock();
    }
  } catch (err) {
    return reply({ok: false, error: 'receiver error'});
  }
}

const EXPORT_BOOK_NAME = 'Zenrad TeleCRM exports';
const EXPORT_TABS = ['Leads export', 'Calls SIM export', 'Calls CallerDesk export', 'User notes export'];
const EXPORT_MAX_ROWS_PER_CALL = 5000;
const EXPORT_LOG_HEADER = ['tab', 'rows', 'columns', 'exported_at', 'copied_at', 'rows_in_file', 'saved_file', 'note'];
const ARCHIVE_FOLDER_NAME = 'Zenrad TeleCRM archive';
const ARCHIVE_MAX_CHARS = 48 * 1024 * 1024;  // base64; Google allows 50 MB per request
const ARCHIVE_MIN_SHARE = 0.9;  // refuse a file with less than 90% of the rows of the last saved one

function exportBook() {
  const props = PropertiesService.getScriptProperties();
  const id = props.getProperty('EXPORT_SHEET_ID');
  if (id) return SpreadsheetApp.openById(id);
  const book = SpreadsheetApp.create(EXPORT_BOOK_NAME);
  props.setProperty('EXPORT_SHEET_ID', book.getId());
  return book;
}

function exportAction(body) {
  const tab = String(body.tab || '');
  if (EXPORT_TABS.indexOf(tab) < 0) return {ok: false, error: 'unknown export tab'};
  const lock = LockService.getScriptLock();
  lock.waitLock(30000);
  try {
    const book = exportBook();
    const loadingName = tab + ' (loading)';
    if (body.action === 'export_begin') {
      const header = Array.isArray(body.header) ? body.header.map(textCell) : [];
      if (!header.length || header.length > 300) return {ok: false, error: 'bad header'};
      const old = book.getSheetByName(loadingName);
      if (old) book.deleteSheet(old);
      const sheet = book.insertSheet(loadingName);
      ensureCols(sheet, header.length);
      dropSpareCols(sheet, header.length);
      sheet.getRange(1, 1, 1, header.length).setNumberFormat('@').setValues([header]).setFontWeight('bold');
      sheet.setFrozenRows(1);
      return {ok: true};
    }
    const sheet = book.getSheetByName(loadingName);
    if (!sheet) return {ok: false, error: 'export not started'};
    const width = sheet.getLastColumn();
    if (body.action === 'export_rows') {
      const rows = Array.isArray(body.rows) ? body.rows : [];
      const start = Number(body.start);
      if (!rows.length || rows.length > EXPORT_MAX_ROWS_PER_CALL || !(start >= 0)) return {ok: false, error: 'bad rows'};
      const values = rows.map(r => {
        const row = (Array.isArray(r) ? r : []).slice(0, width).map(textCell);
        while (row.length < width) row.push('');
        return row;
      });
      ensureRows(sheet, start + 1 + values.length);
      sheet.getRange(start + 2, 1, values.length, width).setNumberFormat('@').setValues(values);
      return {ok: true};
    }
    // export_commit: swap the loading tab in only when every row has arrived
    const got = sheet.getLastRow() - 1;
    if (got !== Number(body.rows)) return {ok: false, error: 'row count differs: ' + got};
    const current = book.getSheetByName(tab);
    if (current) book.deleteSheet(current);
    sheet.setName(tab);
    let log = book.getSheetByName('_exports');
    if (!log) log = book.insertSheet('_exports');
    log.getRange(1, 1, 1, EXPORT_LOG_HEADER.length).setValues([EXPORT_LOG_HEADER]).setFontWeight('bold');
    ensureRows(log, log.getLastRow() + 1);
    log.getRange(log.getLastRow() + 1, 1, 1, EXPORT_LOG_HEADER.length).setNumberFormat('@')
      .setValues([[tab, String(got), String(width), String(body.exported_at || '').slice(0, 40), new Date().toISOString(),
        textCell(body.full_rows), textCell(body.file).slice(0, 80), textCell(body.note).slice(0, 120)]]);
    const first = book.getSheetByName('Sheet1');
    if (first && book.getSheets().length > 1 && first.getLastRow() === 0) book.deleteSheet(first);
    return {ok: true, rows: got};
  } finally {
    lock.releaseLock();
  }
}

// Run this once from the editor (choose setupArchive, then Run): it asks for the Drive permission and makes the folder.
function setupArchive() {
  const folder = archiveFolder();
  console.log('Ready. Full exports will be saved in the Drive folder "' + folder.getName() + '".');
}

function archiveFolder() {
  const props = PropertiesService.getScriptProperties();
  const id = props.getProperty('ARCHIVE_FOLDER_ID');
  if (id) return DriveApp.getFolderById(id);
  const folder = DriveApp.createFolder(ARCHIVE_FOLDER_NAME);
  props.setProperty('ARCHIVE_FOLDER_ID', folder.getId());
  return folder;
}

// Save one complete export as a zip file and check the saved copy before answering ok. Only files with this export's own
// name, in this script's own folder, are ever moved to the bin.
function archiveAction(body) {
  const tab = String(body.tab || '');
  if (EXPORT_TABS.indexOf(tab) < 0) return {ok: false, error: 'unknown export tab'};
  const month = String(body.month || ''), md5 = String(body.md5 || ''), rows = Number(body.rows);
  if (!/^20\d{2}-(0[1-9]|1[0-2])$/.test(month) || !/^[0-9a-f]{32}$/.test(md5) || !(rows > 0)) return {ok: false, error: 'bad file details'};
  const part = Number(body.part || 1), parts = Number(body.parts || 1);
  if (!(part >= 1 && part <= parts && parts <= 50 && part % 1 === 0 && parts % 1 === 0)) return {ok: false, error: 'bad file details'};
  const data = String(body.data || '');
  if (!data || data.length > ARCHIVE_MAX_CHARS) return {ok: false, error: 'the file is missing or too large'};
  const lock = LockService.getScriptLock();
  lock.waitLock(30000);
  try {
    let folder;
    try {
      folder = archiveFolder();
    } catch (err) {
      return {ok: false, error: 'archive not set up: run setupArchive'};
    }
    if (folder.isTrashed()) return {ok: false, error: 'the archive folder is in the Drive bin'};
    const props = PropertiesService.getScriptProperties();
    const before = Number(props.getProperty('ARCHIVE_ROWS ' + tab) || 0);
    if (rows < before * ARCHIVE_MIN_SHARE) return {ok: false, error: 'far fewer rows than the last saved file: ' + rows + ', was ' + before};
    const bytes = Utilities.base64Decode(data);
    if (md5Hex(bytes) !== md5) return {ok: false, error: 'the file arrived damaged'};
    const single = tab + ' ' + month + '.zip';
    const name = parts > 1 ? tab + ' ' + month + ' part ' + part + '.zip' : single;
    const file = folder.createFile(Utilities.newBlob(bytes, 'application/zip', name));
    const saved = DriveApp.getFileById(file.getId()).getBlob().getBytes();
    if (md5Hex(saved) !== md5) {
      file.setTrashed(true);
      return {ok: false, error: 'the saved file differs from the export'};
    }
    binOlder(folder, name, file.getId());
    if (part === parts) {
      if (parts > 1) binOlder(folder, single, '');  // this month's earlier copy, from before it needed parts
      props.setProperty('ARCHIVE_ROWS ' + tab, String(rows));
    }
    return {ok: true, name: name, bytes: saved.length};
  } finally {
    lock.releaseLock();
  }
}

function binOlder(folder, name, keepId) {
  const same = folder.getFilesByName(name);
  while (same.hasNext()) {
    const old = same.next();
    if (old.getId() !== keepId) old.setTrashed(true);
  }
}

function md5Hex(bytes) {
  return Utilities.computeDigest(Utilities.DigestAlgorithm.MD5, bytes)
    .map(b => ('0' + ((b + 256) % 256).toString(16)).slice(-2)).join('');
}

// Exactly as exported, as text; only a leading "=" is escaped so a cell can never become a formula.
function textCell(v) {
  const s = v === undefined || v === null ? '' : String(v).slice(0, 49000);
  return s.charAt(0) === '=' ? "'" + s : s;
}

function ensureCols(sheet, upTo) {
  const max = sheet.getMaxColumns();
  if (upTo > max) sheet.insertColumnsAfter(max, upTo - max);
}

// Only for a loading tab that was just made and is still empty: remove the columns the export does not use.
function dropSpareCols(sheet, keep) {
  const max = sheet.getMaxColumns();
  if (max > keep) sheet.deleteColumns(keep + 1, max - keep);
}

function doGet() {
  return reply({ok: false, error: 'use POST'});
}

function tab() {
  // Bound to the Sheet (Extensions > Apps Script) it uses that Sheet. As a standalone script (script.google.com),
  // set the Script Property SHEET_ID to the Sheet's id (the long part of its address between /d/ and /edit).
  const id = PropertiesService.getScriptProperties().getProperty('SHEET_ID');
  const book = id ? SpreadsheetApp.openById(id) : SpreadsheetApp.getActiveSpreadsheet();
  if (!book) throw new Error('no Sheet: set SHEET_ID');
  let sheet = book.getSheetByName(TAB);
  if (!sheet) {
    sheet = book.insertSheet(TAB);
    sheet.setFrozenRows(1);
  }
  if (sheet.getLastColumn() < HEADER.length || sheet.getRange(1, HEADER.length).getValue() !== HEADER[HEADER.length - 1]) {
    sheet.getRange(1, 1, 1, HEADER.length).setValues([HEADER]).setFontWeight('bold');
  }
  return sheet;
}

// One Zenrad_CallActivity row when a lead's call numbers went up, or null. Numbers that went down or are blank add
// nothing. For a lead seen for the first time, the window has no start and first_seen is 'yes': its totals may
// include calls from before the capture started.
function callActivity(old, now, isNew) {
  const at = c => HEADER.indexOf(c);
  const num = v => (v === '' || v === null || v === undefined || isNaN(Number(v)) ? null : Number(v));
  const cols = ['Calls Count', 'Connected Call Count', 'Total Call Duration'];
  const totals = cols.map(c => num(now[at(c)]));
  const before = cols.map(c => (old ? num(old[at(c)]) || 0 : 0));  // a blank stored value means no calls yet
  const added = totals.map((t, i) => (t === null || before[i] === null || t <= before[i] ? 0 : t - before[i]));
  if (!added.some(a => a > 0)) return null;
  return [old ? old[at('captured_at')] : '', now[at('captured_at')], now[0], now[at('TeleCRM ID')], now[at('Name')],
    now[at('Assignee')], now[at('Status')]].concat(added, totals.map(t => (t === null ? '' : t)), [isNew ? 'yes' : 'no']);
}

// Zenrad_StatusLog rows for the logged fields whose value changed. A blank new value is logged too (a field cleared),
// but only when the capture actually read that field: unread fields keep their old value and so never differ.
function fieldChanges(old, now) {
  const at = c => HEADER.indexOf(c);
  const text = v => (v === null || v === undefined ? '' : String(v)).trim();
  const out = [];
  LOGGED_FIELDS.forEach(f => {
    const a = text(old[at(f)]), b = text(now[at(f)]);
    if (a === b) return;
    out.push([old[at('captured_at')], now[at('captured_at')], now[0], now[at('TeleCRM ID')], now[at('Name')],
      now[at('Assignee')], f, a, b]);
  });
  return out;
}

// A new tab has 1,000 rows; add rows before writing past the end (the backfill can add thousands of leads).
function ensureRows(sheet, upTo) {
  const max = sheet.getMaxRows();
  if (upTo > max) sheet.insertRowsAfter(max, upTo - max + 500);
}

function logTab(book) {
  let sheet = book.getSheetByName(LOG_TAB);
  if (!sheet) {
    sheet = book.insertSheet(LOG_TAB);
    sheet.getRange(1, 1, 1, LOG_HEADER.length).setValues([LOG_HEADER]).setFontWeight('bold');
    sheet.setFrozenRows(1);
  }
  return sheet;
}

function callTab(book) {
  let sheet = book.getSheetByName(CALL_TAB);
  if (!sheet) {
    sheet = book.insertSheet(CALL_TAB);
    sheet.getRange(1, 1, 1, CALL_HEADER.length).setValues([CALL_HEADER]).setFontWeight('bold');
    sheet.setFrozenRows(1);
  }
  return sheet;
}

function clean(v) {
  if (v === undefined || v === null) return '';
  const s = String(v).replace(/\s+/g, ' ').trim().slice(0, 200);
  if (s.indexOf('@') >= 0) return '';
  const runs = s.match(/\d[\d\s\-+().]{8,}\d/g) || [];
  if (runs.some(m => (m.match(/\d/g) || []).length >= 10)) return '';
  if (/^[=+\-@]/.test(s)) return "'" + s;  // never let a value become a formula
  return s;
}

// A lead's name, with anything that looks like an email or phone number taken out (never stored).
function cleanName(v) {
  if (v === undefined || v === null) return '';
  let s = String(v).replace(/\S*@\S*/g, ' ').replace(/\b(?:https?:\/\/|www\.)\S+/gi, ' ');
  s = s.replace(/\+?\d[\d\s\-().]{8,}\d/g, m => ((m.match(/\d/g) || []).length >= 10 ? ' ' : m));
  s = s.replace(/\s+/g, ' ').trim().slice(0, 120);
  if (/^[=+\-@]/.test(s)) s = "'" + s;
  return s;
}

// A TeleCRM lead ID: exactly 24 hex characters, or nothing.
function cleanId(v) {
  const s = String(v === undefined || v === null ? '' : v).trim().toLowerCase();
  return /^[0-9a-f]{24}$/.test(s) ? s : '';
}

function sameText(a, b) {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

function reply(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}
