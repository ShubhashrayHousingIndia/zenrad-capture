# zenrad-capture

Copies TeleCRM leads that changed recently into a Google Sheet, about every 15 minutes, using GitHub Actions.

## What a run does

1. Asks the Sheet receiver when the last run was.
2. Checks robots.txt, signs in to TeleCRM once, and opens the All Leads view.
3. Reads the leads with activity since the last run in two passes, at a person's pace. Column choices and sorting last
   for that browser session only; the saved view is never changed.
   Lead IDs: IDs already in the Sheet are kept. Opening leads to read new IDs is switched off (21 Dec 2026),
   because opening a lead in TeleCRM updates its Last Activity. It stays off unless the owner says yes.
4. Sends the lead's name, its TeleCRM ID and 19 lead columns (status, rating, assignee, source, project, dates, call counts and
   campaign) to the Sheet receiver, which adds or updates rows in the tab `Zenrad_Leads`.
5. Call activity (receiver v5): when a lead's Calls Count, Connected Call Count or Total Call Duration went up since
   the previous run, the receiver adds one row to the tab `Zenrad_CallActivity`: the time window, the lead, its
   assignee and status, and the calls, connected calls and talk seconds added. No extra lead is opened for this.
6. Status log (receiver v6): when a lead's Status, Assignee, Rating, Interested Project, Next Follow-up On or a site
   visit date changed since the previous run, one row per changed field goes to the tab `Zenrad_StatusLog` (old value,
   new value, time window). TeleCRM's list shows only the current value, so two changes inside one window show as one.

Each run reads the leads with activity since the previous run (with a 15-minute overlap). Once a night, the first run
after 02:00 India time re-reads the past 24 hours as a safety net (set by `tools/run_timer.gs`).

## Backfill (one-off history load)

Actions > TeleCRM backfill > Run workflow, with a start date (default 2026-11-17). It reads every lead with activity on
or after that date, newest first, at 100 rows per page, in both passes, and adds or updates them in `Zenrad_Leads`.
It switches TeleCRM's rows-per-page to 100 at the start and back to 20 at the end (the owner said yes on 21 Dec 2026);
the report says `page_size_back_to_20`. It shares the capture's queue, so the regular runs wait while it runs (up to
2.5 hours). Leads new to the Sheet add no call-activity rows; changes to leads already there are logged. It needs
receiver v7 or later.

## Ad costs

`tools/meta_ads.py` (workflow "Meta ad costs", after every capture) copies what the owner's Meta ads cost, per ad and day, into Zenrad on
Cloudflare. It only reads, with a key that has nothing more than Meta's `ads_read` permission. Secrets: `META_TOKEN` (the key) and
`META_ACCOUNTS` (the ad accounts, digits only, separated by commas); `META_APP_SECRET` only if the Meta app asks for it. Without them it does nothing.
A key of the user in `NOT_THIS_USER` is refused before anything is read with it (the owner, 30 Dec 2026).
Only people who sent a lead form count as leads, not the website's pixel. A run started by hand fetches every day again. A refused key is tried once a day, or at
once when the workflow is started by hand; Zenrad shows what is wrong. Logs show counts only: no account, campaign or ad names, no amounts.

## Zenrad database

When the secrets `ZENRAD_URL` and `ZENRAD_KEY` exist, `tools/zenrad_feed.py` also updates the owner's Zenrad database,
through Zenrad's own import functions:

- After every run: the leads that run just read. New leads, and changes of status, lost reason, assignee, project or
  name. A first call that TeleCRM shows is marked at once.
- Every night: the calls from the two call exports, then the leads export, with the exact times, and changes the
  lead list did not show (a reassigned lead without other activity, for example). The Cloudflare one also gets who was in the list of
  which WhatsApp message to many (from "Batch Names"): the message's name and time and the lead IDs, never a text or a number.

An older lead whose TeleCRM ID the Sheet does not know yet is updated only when exactly one lead in Zenrad has the same
creation minute, name and source; the others wait for the export of the next night.

It asks Zenrad what it has and sends only what is new or different. It never deletes, an empty value never replaces one
Zenrad has, notes are never sent, and names go without phone numbers and emails. The Cloudflare one also gets the lead type, campaign,
next follow-up and site visit dates (every run), and the rating and how often a lead came in (with the nightly export: the list does not
show them). A follow-up date is kept after it has passed; only one that was still to come and is gone in TeleCRM is taken away. It refuses a database that is not Zenrad.
A problem there stops nothing else: the report says "not updated" and why, and Zenrad shows that its data is getting old.
To stop the feed, delete its secrets.

Zenrad is moving from Supabase to Cloudflare (owner, 22 Dec 2026). Until the switch the feed updates both: `ZENRAD_URL` and
`ZENRAD_KEY` are Supabase, `ZENRAD_SITE` and `ZENRAD_SITE_KEY` are Zenrad's own server on Cloudflare. Each has its own part in the
report, and a problem with one does not touch the other.

## TeleCRM exports (receiver v10)

`tools/telecrm_export.py` (workflow TeleCRM export) opens TeleCRM's saved export setups as a person would (All Leads >
Actions > Export Leads / Activity Report) and downloads each file, every column as exported. Then, for each file:

1. The complete file is saved as a zip in the folder "Zenrad TeleCRM archive" in the owner's Google Drive, read back and
   compared. There is one file per export and month: a newer copy replaces the older one of the same month, which goes
   to the Drive bin. A zip over 8 MB is saved in numbered parts. A file with less than 90% of the rows of the last saved
   one is refused.
2. Only after that, the rows of the last 90 days (leads: active or created in that time) replace the export's tab in a
   separate Google Sheet, "Zenrad TeleCRM exports".
3. With the leads export, every night: the lead IDs in `Zenrad_Leads` are compared with the export. The run report says
   how many agree and differ. Nothing is corrected by the job.

A spreadsheet has a cell limit and TeleCRM's history only grows, so the history lives in the files, and the Sheet stays
the same size: each tab has a fixed cell cap, 3.9 million in all. If the last 90 days do not fit, only the newest rows
are kept. The tab `_exports` lists every copy: its rows, the rows in the full file, the file's name and what was kept.
If the receiver cannot save files (older than v10, or `setupArchive` was never run), nothing is left out: the whole
export goes to the Sheet. After a real clean-up in TeleCRM, delete the Script Property `ARCHIVE_ROWS` plus the tab's name
to accept a much smaller file.

A tab is replaced only when all its rows have arrived. The file is deleted from the runner at once; the log shows counts
only, and each export run deletes the logs of earlier export runs. When enabled, all exports run
every night, the calls first.

Three more exports hold the past of the leads: status changes, handovers and WhatsApp messages with their delivery word, without
numbers, addresses or texts. They come last each night and go to Zenrad's own server alone: no Sheet, no Drive. The first time
everything is sent, then the last days. A problem with them is reported and stops nothing else, except a sign-in, CAPTCHA, access
or rate-limit stop.

Only the export job can retrieve a ready CSV from `https://telecrm-reports.s3.ap-south-1.amazonaws.com`.
It uses the download link from TeleCRM, including links opened in a new tab, without sending browser cookies or login
headers to storage. It does not follow redirects from storage, log signed links or accept incomplete reports. The
storage response must have a CSV filename and a known size of at most 512 MiB. TeleCRM can show one ready notice several
times, stacked; exact copies count as one, and notices that say different things stop the export. Each file must have
the columns of its own export before it may replace a tab. The calls and notes exports open on "Last 7 Days": the job
sets the range to "All" and refuses a file that goes back less than 90 days, so older history is never replaced by a
short file. The login, lead capture and backfill
host rules are unchanged. Updating this code does not enable the workflow or start a live export.

Offline tests (Python 3.12, Playwright as in the export workflow, Chromium or Google Chrome installed):
`python -m unittest discover -s tests -v`. These use sample CSV data and do not contact TeleCRM, storage or Sheets.

An export problem (the panel, the file or the export Sheet) switches off the export job only. A sign-in, CAPTCHA, OTP,
access-denied or rate-limit stop during an export switches off the regular capture as well.

## Safety

- The login, the Sheet secret and the Zenrad key come from GitHub secrets. None is logged.
- Lead capture and backfill exclude phone, email and call recordings and filter contact details from names and values.
  The separate full exports described above retain every column, in the owner's export Sheet and Drive folder only.
- The run log and summary show counts only, never lead details.
- A run stops and writes nothing on a CAPTCHA, an OTP, a failed login, access denied, a rate limit, another host or a
  changed page. It never retries a login: it switches the schedule off until a person turns it back on.

## Setup

1. Google Sheet: Extensions > Apps Script (or a standalone project at script.google.com). Paste
   `tools/sheet_receiver.gs`, set the Script Properties `SHARED_SECRET` (32+ random characters) and, for a standalone
   project, `SHEET_ID`. Deploy as a web app: execute as Me, access Anyone.
2. GitHub: Settings > Secrets and variables > Actions. Add `TELECRM_USER`, `TELECRM_PASS`, `SHEET_WEBHOOK_URL` (the web
   app URL) and `SHEET_SECRET`. For the Zenrad database also `ZENRAD_URL` (the Supabase project URL) and `ZENRAD_KEY` (a
   secret key made for this job only, in Supabase under Settings > API Keys, so it can be deleted without touching others).
3. Actions > TeleCRM capture > Run workflow, once by hand. After that it runs on its own.
4. Every-30-minute timer (recommended): GitHub starts scheduled runs late, often hours apart. In Apps Script add
   `tools/run_timer.gs` as a new script file, set the Script Property `GH_RUN_TOKEN` to a fine-grained GitHub token
   with only this repository and only "Actions: Read and write", then run `installTimer` once. Every 30 minutes it
   starts a run, unless one is already running or the workflow has switched itself off. It never switches it back on.
   `removeTimer` undoes it.
   The same timer can write a mail when something is wrong: the workflow is switched off, no run has worked for 75
   minutes, or GitHub did not answer it twice in a row; and once more when a run has worked again. Set the Script
   Property `ALERT_TO` to the address (never in a file here), then run `testAlert` once and allow it to send mail.
   Between two of these runs `.github/workflows/telecrm-capture-between.yml` starts one more, so TeleCRM is read about
   every 15 minutes (the owner's yes, 23 Dec 2026). It starts nothing after a failed run or a stop.

## When the schedule switches itself off

Check TeleCRM in a browser (for a CAPTCHA, an expired password or a changed page), fix it, then Actions > TeleCRM
capture > Enable workflow.

When the Sheet's own script fails ("receiver error"), nothing is wrong in TeleCRM. The run asks once more after 20 seconds; if that fails
too it ends, and the next run reads the same time again, so nothing is lost. Only the fourth time in a row switches the schedule off (the owner's
yes, 29 Dec 2026). Then look at Apps Script > Executions. `sheet_errors` in a report says how often it happened in that run.

## Updating the receiver

Paste the new `tools/sheet_receiver.gs` into Apps Script and save. For v10, choose `setupArchive` in the editor and press
Run once: it asks for the Google Drive permission and makes the archive folder. Then Deploy > Manage deployments >
Edit > Version: New version > Deploy. The URL stays the same.
