"""Copy TeleCRM's saved exports into the owner's Google Drive and Google Sheet, every column as exported.

Approved by the owner on 21 Dec 2026: the saved export setups in TeleCRM (All Leads > Actions > Export Leads /
Activity Report) are downloaded as a person would. Through the Sheet receiver, each complete file is saved as a zip in a
folder of the owner's Google Drive, and then its rows of the last 90 days, every column, replace its tab in a separate
Google Sheet (22 Dec 2026). The owner chose to keep every column, including CRM Note, in both. Nothing from the files is
written to this repository, printed or logged: the run reports counts only. The downloaded file lives only on the
temporary runner and is deleted before the run ends.

Same controls as the capture, with one download-only exception: the approved TeleCRM reports bucket.
"""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import zipfile
from datetime import datetime, timedelta
from http.client import HTTPException, HTTPSConnection
from urllib.parse import unquote, urljoin, urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import zenrad_feed  # noqa: E402
from telecrm_capture import (IST, ORIGIN, ROBOTS_PATHS, TRANSIENT, Stop, call_receiver, check_page, check_robots,  # noqa: E402
                             clean_name, lead_key, open_leads, parse_when, pause, sign_in_once)

# (menu item, saved setup name in TeleCRM, tab in the export Sheet)
EXPORTS = {
    "leads": ("Export Leads", "Zenrad readonly", "Leads export"),
    "calls_sim": ("Activity Report", "Zenrad calls SIM", "Calls SIM export"),
    "calls_cdesk": ("Activity Report", "Zenrad calls CDesk", "Calls CallerDesk export"),
    "notes": ("Activity Report", "Zenrad user notes", "User notes export"),
    # The past of the leads goes to Zenrad's own server alone: no tab, no file in Drive (the owner, 24 Dec 2026).
    "past_status": ("Activity Report", "Zenrad status change", None),
    "past_owner": ("Activity Report", "Zenrad reassignments", None),
    "past_whatsapp": ("Activity Report", "Zenrad whatsapp", None),
}
# export -> (its name in Zenrad, Zenrad's field -> the export's column)
HISTORY = {
    "past_status": ("status", {"old_status": "From status", "new_status": "To status", "old_reason": "From Lost reason", "new_reason": "To Lost reason"}),
    "past_owner": ("owner", {"old_owner": "Assigned From name", "new_owner": "Assigned To name"}),
    "past_whatsapp": ("whatsapp", {"incoming": "WhatsApp Message Type", "template": "Template Name", "campaign": "Campaign Name", "status": "Message Status"}),
}
# Columns that are taken along when the export has them (the owner added "Error Code" on 25 Dec 2026).
HISTORY_MORE = {"past_whatsapp": {"error": "Error Code"}}
HISTORY_ALL = {"lead": "Lead id", "at": "Action Created At", "who": "Action Created By name"}
# TeleCRM names every activity file just "Report download-<date time>", so check the columns before a file may replace a tab.
MUST_HAVE = {
    "leads": {"Lead id", "Name", "Created On", "Last Activity On", "Status"},
    "calls_sim": {"Lead id", "Call Start Time", "Caller name"},
    "calls_cdesk": {"Lead id", "Caller", "Call Type", "Action Created At"},
    "notes": {"Lead id", "User Note"},
    **{key: {*HISTORY_ALL.values(), *columns.values()} for key, (_, columns) in HISTORY.items()},
}
# The activity panel opens on "Last 7 Days" and offers All, Today, Yesterday, Last 7 Days and Custom (seen 22 Dec 2026).
# Each copy replaces its tab, so it must hold the whole history: choose "All", then check how far back the file goes.
ALL_TIME = "All"
RANGE_LABEL = re.compile(r"^\s*(All|Today|Yesterday|Last 7 Days|Custom)\s*$")
HISTORY_COLUMN = {"calls_sim": "Call Start Time", "calls_cdesk": "Action Created At", "notes": "Action Created At",
                  **{key: HISTORY_ALL["at"] for key in HISTORY}}
MIN_HISTORY_DAYS = 90
# A spreadsheet has a cell limit and TeleCRM's history only grows. So the complete file is saved in the owner's Drive, and
# the Sheet keeps the rows of the last 90 days (the owner's choice, 22 Dec 2026): for leads, activity or creation. The
# cell caps hold however busy it gets: 3.9 million in all, and at most 6.5 million while a new leads tab loads.
KEEP_DAYS = 90
RECENT_BY = {"leads": ("Last Activity On", "Created On"), **{key: (col,) for key, col in HISTORY_COLUMN.items() if key not in HISTORY}}
TAB_CELLS = {"leads": 2_600_000, "calls_sim": 900_000, "calls_cdesk": 200_000, "notes": 200_000}
PART_BYTES = 8 * 1024 * 1024  # a larger zip is saved in parts, which also keeps each file easy to copy elsewhere
MAX_PARTS = 50
ID_BATCH = 500  # lead keys per question to the receiver
# What Zenrad gets (never notes): its field -> the export's column.
ZENRAD_LEAD = {"id": "Lead id", "name": "Name", "source": "Lead Source", "project": "Interested Project",
               "assignee": "Assignee name", "created_at": "Created On", "status": "Status", "lost_reason": "Lost Reason",
               "status_changed_at": "Status Last Updated On", "first_call": "First Call"}
# Sent as well when the export has the column; a missing one does not stop the rest.
ZENRAD_MORE = {"lead_type": "Lead Type", "rating": "Rating", "captures": "Capture Frequency", "campaign": "Facebook Campaign",
               "ad_set": "Facebook Ad Set Name", "ad": "Facebook Ad", "follow_up_at": "Next Follow-up On",
               "visit_planned_at": "Site Visit Schedule Date", "visit_done_at": "Site Visit Done Date",
               "enquired_at": "Captured On", "whatsapp_in_at": "Last Incoming WhatsApp On"}
UTM_CAMPAIGN = re.compile(r"^\s*(utm[ _-]*campaign([ _-]*name)?|campaign[ _-]*\(?utm\)?)\s*$", re.I)  # the other field a campaign can stand in
BULK = {"Lead id", "Batch Names", "Last Outgoing WhatsApp On"}  # who got which WhatsApp message to many: names and times, never a text
ZENRAD_CALL = {"lead_id": "Lead id", "direction": "Call Type", "duration": "Duration(in sec)", "outcome": "Feedback"}
ZENRAD_CALLS = {"calls_sim": {**ZENRAD_CALL, "call_time": "Call Start Time", "agent": "Caller name"},
                "calls_cdesk": {**ZENRAD_CALL, "call_time": "Action Created At", "agent": "Action Created By name"}}
NOT_SET_UP = (": unknown action", ": archive not set up: run setupArchive")  # receiver older than v10, or no Drive yet
NOTICE_WORD = {"Export Leads": "Leads", "Activity Report": "Report"}  # "Your Leads download (...) is ready for download"
# Calls before leads: the reports of the morning need yesterday's calls, and a problem with the big leads file must not cost them.
# The past of the leads comes last for the same reason.
GROUPS = {"all": ["calls_sim", "calls_cdesk", "notes", "leads", *HISTORY], "history": [*HISTORY], "whatsapp": ["past_whatsapp"], "leads": ["leads"], "activity": ["calls_sim", "calls_cdesk", "notes"]}
CHUNK_ROWS = 2000          # rows per call to the Sheet receiver
MAX_ROWS = 5_000_000       # refuse anything larger than this per file
DOWNLOAD_WAIT_MS = 180_000  # once "Download File" is clicked
READY_WAIT_S = 900          # TeleCRM queues the export; wait up to 15 minutes for "Download Ready"
MAX_CELL = 49_000          # Google Sheets allows 50,000 characters per cell
LEADS_PATH = ROBOTS_PATHS[1]  # the All Leads list, checked against robots.txt at the start
REPORT_HOST = "telecrm-reports.s3.ap-south-1.amazonaws.com"
IN_PAGE_FILES = ("blob:" + ORIGIN + "/", "data:")
MAX_REPORT_BYTES = 512 * 1024 * 1024
UNEXPECTED_SOURCE = "the export download used an unapproved address"
NOT_CSV = "the export is not a CSV file"
# Stops about the export panel, the report file or the copy into the export Sheet. They switch the export job off until a
# person looks, but not the 30-minute capture, which checks the page and the receiver itself at the start of every run.
# Any other stop (sign-in, CAPTCHA, OTP, access denied, rate limit, another host, robots.txt) switches both off.
EXPORT_ONLY = ("no Download button", "too many ", "more than one new download notice", "a download notice ", "the export ", "the saved export setup",
               "no file arrived", "unexpected report request", "could not verify the export request",
               "the reports server refused", "the report ", "could not download the report file", "the Sheet receiver refused")
REPORT: dict = {"exports": {}}  # counts so far, reported even when a later export stops the run


def stops_capture(reason: str) -> bool:
    return not (reason.startswith(EXPORT_ONLY) or "(page changed)" in reason)


def download_host(url: str) -> str:
    """Only the two exact HTTPS authorities, never credentials, other ports or bucket lookalikes."""
    if "\\" in url or re.search(r"[\x00-\x20\x7f]", url):
        raise Stop(UNEXPECTED_SOURCE)
    try:
        parts = urlsplit(url)
    except ValueError:
        raise Stop(UNEXPECTED_SOURCE) from None
    if parts.scheme == "https":
        for host in (urlsplit(ORIGIN).hostname, REPORT_HOST):
            if parts.netloc.lower() in (host, host + ":443"):
                return host
    raise Stop(UNEXPECTED_SOURCE)


def fetch_report(url: str, path: str) -> None:
    """Use the link exactly once. No browser cookies, login headers, referrer or redirects."""
    if download_host(url) != REPORT_HOST:
        raise Stop(UNEXPECTED_SOURCE)
    parts = urlsplit(url)
    if not parts.path.strip("/"):
        raise Stop(UNEXPECTED_SOURCE)
    target = parts.path + ("?" + parts.query if parts.query else "")
    conn = HTTPSConnection(REPORT_HOST, timeout=DOWNLOAD_WAIT_MS // 1000)
    try:
        conn.request("GET", target)
        with conn.getresponse() as response:
            if response.status != 200:
                raise Stop("the reports server refused the download (HTTP %d)" % response.status)
            name = response.headers.get_filename() or unquote(parts.path)
            mime = response.headers.get_content_type()
            if not name.lower().endswith(".csv") or mime in (
                "text/html", "text/xml", "application/xml", "application/json"
            ):
                raise Stop(NOT_CSV)
            size = response.getheader("Content-Length")
            if not size or not size.isdecimal() or not 0 < int(size) <= MAX_REPORT_BYTES:
                raise Stop("the report size is missing or outside the file limit")
            remaining = int(size)
            with open(path, "wb") as out:
                while remaining:
                    chunk = response.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise Stop("the report download was incomplete")
                    out.write(chunk)
                    remaining -= len(chunk)
    except (OSError, HTTPException, ValueError):
        # Network exceptions can include the signed URL. Never put it in a run log.
        raise Stop("could not download the report file") from None
    finally:
        conn.close()


# What stands in front of a button that could not be clicked: tags and class names only, and which of these words are in it.
# Never its text, which could name a customer: the log is public.
IN_THE_WAY_JS = """(el, words) => {
  const r = el.getBoundingClientRect(), top = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
  if (!top) return 'outside the window';
  if (el.contains(top) || top.contains(el)) return el.closest('[disabled], [aria-disabled=true]') ? 'switched off' : 'nothing';
  const names = [], clean = s => String(s).toLowerCase().replace(/[^a-z_-]+/g, ' ').trim().split(' ').filter(w => w.length > 2 && w.length < 30).slice(0, 3);
  for (let n = top; n && n !== document.body && names.length < 5; n = n.parentElement) names.push([n.tagName.toLowerCase(), ...clean(n.getAttribute('class') || '')].join('.'));
  const box = top.closest('[role=dialog], [role=alert], [class*=toast], [class*=notif], [class*=popup], [class*=modal], [class*=overlay]') || top;
  const text = (box.innerText || '').toLowerCase();
  return names.join(' < ') + ' [' + words.filter(w => text.includes(w)).join(', ') + ']';
}"""
KNOWN_WORDS = ["download file", "in progress", "in queue", "download ready", "failed", "license", "expire", "renew", "upgrade", "payment", "update", "refresh",
               "new version", "maintenance", "notification", "allow", "offer", "survey", "rate us", "loading"]
STEP = {"name": "sign in"}  # where the run is, so that a wait that ended can be named


def press(target, what: str, timeout: int = 8000) -> None:
    STEP["name"] = what
    try:
        target.click(timeout=timeout)
    except Exception:
        try:
            STEP["in_the_way"] = str(target.evaluate(IN_THE_WAY_JS, KNOWN_WORDS))[:400]
        except Exception:  # the button is gone
            STEP["in_the_way"] = "the button is gone"
        raise


def reload_leads(page) -> None:
    """After an export its panel stays open over the list, so start the next export from a freshly loaded list."""
    STEP["name"] = "load the list again"
    page.goto(ORIGIN + LEADS_PATH, wait_until="domcontentloaded", timeout=45000)
    pause(page, 5, 7)
    check_page(page)
    menu = page.get_by_text(re.compile(r"^\s*Filters\s*$"))
    for _ in range(10):  # a slow load can draw the menu late: wait up to ~20 s, then open_leads decides
        if any(menu.nth(i).is_visible() for i in range(min(menu.count(), 5))):
            break
        page.wait_for_timeout(2000)


def click_actions_item(page, item: str) -> None:
    btn = page.locator("button, [role=button]").filter(has_text=re.compile(r"^\s*Actions\s*$"))
    vis = [i for i in range(min(btn.count(), 5)) if btn.nth(i).is_visible()]
    if not vis:
        raise Stop("the Actions button was not found (page changed)")
    press(btn.nth(vis[0]), "the Actions button")
    pause(page, 2, 3)
    entry = page.get_by_text(item, exact=True)
    ev = [i for i in range(min(entry.count(), 5)) if entry.nth(i).is_visible()]
    if not ev:
        page.keyboard.press("Escape")
        raise Stop("'%s' is not in the Actions menu (page changed)" % item)
    press(entry.nth(ev[0]), "the Actions menu")
    pause(page, 4, 6)
    check_page(page)


def open_setup(page, setup: str) -> None:
    cfg = page.get_by_text(setup, exact=True)
    cv = [i for i in range(min(cfg.count(), 5)) if cfg.nth(i).is_visible()]
    if not cv:
        raise Stop("the saved export setup '%s' was not found (page changed)" % setup)
    press(cfg.nth(cv[0]), "the saved setup")
    pause(page, 5, 7)
    check_page(page)


def choose_all_history(page) -> None:
    """Set the activity panel's date range to "All" for this export only; the saved setup is not changed."""
    box = page.locator("p-select [role=combobox]").filter(has_text=RANGE_LABEL).filter(visible=True)
    if box.count() != 1:
        raise Stop("the export date range was not found (page changed)")
    if box.inner_text().strip() != ALL_TIME:
        press(box, "the date range")
        pause(page, 1, 2)
        choice = page.get_by_role("option", name=ALL_TIME, exact=True).filter(visible=True)
        if choice.count() != 1:
            page.keyboard.press("Escape")
            raise Stop("the export date range does not offer '%s' (page changed)" % ALL_TIME)
        press(choice, "the date range, All")
        pause(page, 5, 7)
        check_page(page)
    if box.count() != 1 or box.inner_text().strip() != ALL_TIME:
        raise Stop("the export date range did not change to '%s'" % ALL_TIME)


def day_of(text: str):
    try:
        return datetime.strptime(text[:10], "%d/%m/%Y").date()
    except ValueError:
        return None


def recent_rows(key: str, header: list[str], body: list[list[str]], now: datetime) -> tuple[list[list[str]], bool]:
    """The rows of the last KEEP_DAYS days in their own order, and whether the tab's cell cap cut them further (to the
    newest). A row without a readable date is kept; if many have none, something changed and nothing may be dropped."""
    cols = [header.index(name) for name in RECENT_BY[key]]
    start, kept, unread = now.date() - timedelta(days=KEEP_DAYS), [], 0
    for n, row in enumerate(body):
        newest = max((d for d in (day_of(row[c]) for c in cols) if d), default=None)
        unread += newest is None
        if newest is None or newest >= start:
            kept.append((newest or now.date(), n))
    if unread > len(body) * 0.05:
        raise Stop("the export dates could not be read; the tab was not touched")
    if not kept:
        raise Stop("the export has no rows from the last %d days; the tab was not touched" % KEEP_DAYS)
    most = TAB_CELLS[key] // len(header)
    capped = len(kept) > most
    if capped:
        kept = sorted(sorted(kept, key=lambda k: (-k[0].toordinal(), k[1]))[:most], key=lambda k: k[1])
    return [body[n] for _, n in kept], capped


def zipped(name: str, content: bytes) -> bytes:
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        z.writestr(name + ".csv", content)
    return packed.getvalue()


def zip_parts(name: str, path: str) -> list[bytes]:
    """The export as one zip, byte for byte as downloaded, or when that is large, as several zips that each hold a share
    of the rows under the same header."""
    with open(path, "rb") as fh:
        content = fh.read()
    whole = zipped(name, content)
    if len(whole) <= PART_BYTES:
        return [whole]
    rows = list(csv.reader(io.StringIO(content.decode("utf-8-sig"), newline="")))
    count = len(whole) * 4 // (PART_BYTES * 3) + 1  # aim at three quarters of the limit
    share = -(-(len(rows) - 1) // count)
    parts = []
    for start in range(1, len(rows), share):
        text = io.StringIO(newline="")
        csv.writer(text).writerows([rows[0]] + rows[start:start + share])
        parts.append(zipped("%s part %d" % (name, len(parts) + 1), text.getvalue().encode("utf-8-sig")))
    if len(parts) > MAX_PARTS or max(map(len, parts)) > 2 * PART_BYTES:
        raise Stop("the export file is too large to save; the tab was not touched")
    return parts


def save_file(url: str, secret: str, tab: str, path: str, rows: int, now: datetime):
    """Save the complete export, zipped, in the owner's Drive through the receiver, which reads it back and compares it.
    Returns the file's name, or None when the receiver cannot save files yet: then nothing may be left out of the Sheet."""
    month = now.strftime("%Y-%m")
    parts, names = zip_parts("%s %s" % (tab, month), path), []
    for n, data in enumerate(parts, 1):
        try:
            res = call_receiver(url, secret, {"action": "archive_file", "tab": tab, "month": month, "rows": rows,
                                              "part": n, "parts": len(parts),
                                              "md5": hashlib.md5(data, usedforsecurity=False).hexdigest(),
                                              "data": base64.b64encode(data).decode("ascii")})
        except Stop as e:
            if n == 1 and str(e).endswith(NOT_SET_UP):
                return None
            raise
        if res.get("bytes") != len(data) or not res.get("name"):
            raise Stop("the export file could not be verified in Drive; the tab was not touched")
        names.append(str(res["name"]))
    return names[0] if len(names) == 1 else "%s to part %d" % (names[0], len(names))


def check_history(key: str, header: list[str], body: list[list[str]], now: datetime) -> str:
    """The oldest day in an activity file. A file that covers only recent days must not replace the full history."""
    col = header.index(HISTORY_COLUMN[key])
    days = [d for d in (day_of(row[col]) for row in body) if d]
    if not days or len(days) < len(body) * 0.95:
        raise Stop("the export dates could not be read; the tab was not touched")
    if (now.date() - min(days)).days < MIN_HISTORY_DAYS:
        raise Stop("the export covers only recent days; the tab was not touched")
    return min(days).isoformat()


def save_ready_file(page, link, path: str) -> None:
    """A ready notice can link directly to a file, open a new tab, or start a browser download."""
    href = link.evaluate("el => el.closest('a[href]')?.href")
    if href and not href.startswith(IN_PAGE_FILES) and download_host(href) == REPORT_HOST:
        fetch_report(href, path)
        return

    # A button can reveal the URL only on click. Intercept the first request even in a popup:
    # don't navigate to storage, send browser credentials, or depend on a download event from it.
    reports, downloads, errors = [], [], []

    def intercept(route):
        request = route.request
        url = request.url
        try:
            if download_host(url) != REPORT_HOST:
                # Playwright does not route subsequent hops. Inspect a redirect before following it.
                response = route.fetch(max_redirects=0, timeout=DOWNLOAD_WAIT_MS)
                try:
                    if response.status in (401, 403, 429):
                        raise Stop("access denied or rate limit during export")
                    if response.status not in (301, 302, 303, 307, 308):
                        route.fulfill(response=response)
                        return
                    url = urljoin(url, response.headers.get("location", ""))
                    if download_host(url) != REPORT_HOST:
                        raise Stop(UNEXPECTED_SOURCE)
                finally:
                    response.dispose()
            if request.method != "GET" or reports or request.resource_type not in ("document", "fetch", "xhr", "other"):
                raise Stop("unexpected report request")
            reports.append(url)
            route.fulfill(status=204)
        except Exception as exc:
            errors.append(exc if isinstance(exc, Stop) else Stop("could not verify the export request"))
            route.abort()

    def on_download(file):
        downloads.append(file)

    page.on("download", on_download)
    page.context.route("**/*", intercept)
    STEP["name"] = "the Download File link"
    try:
        link.click(timeout=10000, no_wait_after=True)
        for _ in range(DOWNLOAD_WAIT_MS // 250):
            if reports or downloads or errors:
                break
            page.wait_for_timeout(250)
    finally:
        page.context.unroute("**/*", intercept)
        page.remove_listener("download", on_download)
    if errors:
        raise errors[0]
    check_page(page)
    if reports:
        fetch_report(reports[0], path)
        return
    if not downloads:
        raise Stop("no file arrived after clicking Download File")
    file = downloads[0]
    try:
        if not file.url.startswith(IN_PAGE_FILES):
            download_host(file.url)
        if not file.suggested_filename.lower().endswith(".csv"):
            raise Stop(NOT_CSV)
    except Stop:
        file.cancel()
        raise
    file.save_as(path)


# The notice around one "Download File" button: climb until the text is a sentence, never into another notice.
NOTICE_TEXT_JS = """el => {
  const text = n => (n.innerText || '').replace(/\\s+/g, ' ').trim();
  let n = el;
  while (n.parentElement && text(n).length < 45 && (text(n.parentElement).match(/Download File/g) || []).length < 2) n = n.parentElement;
  return text(n);
}"""
IN_FRONT_JS = """el => {
  const r = el.getBoundingClientRect(), top = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
  return !!top && (el.contains(top) || top.contains(el) && !!top.closest('button, a'));
}"""


def notice_key(handle) -> str:
    """A stable identity for a ready notice. A redrawn page gets new elements, so the link or its text is the identity.
    The value can be a file address, so callers must not print it."""
    try:
        href = handle.evaluate("el => el.closest('a[href]')?.href || ''")
        return "link:" + href if href and not href.startswith("javascript:") else "text:" + handle.evaluate(NOTICE_TEXT_JS)
    except Exception:
        raise Stop("a download notice changed before it could be checked") from None


def choose_new_notice(shown, before_keys, word: str):
    """The button of the one new notice, or None. TeleCRM can show a notice several times, stacked on the same spot (seen
    22 Dec 2026: three copies for one calls report): copies share a key and count as one, and the copy in front is used."""
    new: dict = {}
    for link in shown:
        key = notice_key(link)
        if key not in before_keys:
            new.setdefault(key, []).append(link)
    if not new:
        return None
    if len(new) > 1:  # one ready CSV beside another file type, such as a spreadsheet, is still clear
        csvs = [key for key in new if key.startswith("link:") and key.split("?", 1)[0].lower().endswith(".csv")]
        if len(csvs) != 1:
            raise Stop("more than one new download notice appeared")
        new = {csvs[0]: new[csvs[0]]}
    copies = next(iter(new.values()))
    if "Your %s download (" % word not in copies[0].evaluate(NOTICE_TEXT_JS):
        raise Stop("the export notice does not name a %s download" % word)
    return next((link for link in copies if link.evaluate(IN_FRONT_JS)), copies[-1])


def download(page, tmpdir: str, word: str) -> str:
    """Press Download once. TeleCRM queues the export ("Leads download in Progress ... in queue"), then shows a notice
    "Download Ready ... Download File" (seen 21 Dec 2026, after about 80 s). Wait for that new notice, within a bound,
    then save its CSV to the runner's temporary folder."""
    btn = page.get_by_role("button", name=re.compile(r"^\s*download\s*$", re.I))
    vis = [i for i in range(min(btn.count(), 5)) if btn.nth(i).is_visible()]
    if not vis:
        raise Stop("no Download button on this export panel")
    ready = page.get_by_text(re.compile(r"^\s*Download File\s*$")).filter(visible=True)
    before = ready.element_handles()
    if len(before) >= 10:
        raise Stop("too many previous download notices")
    before_keys = {notice_key(link) for link in before}
    press(btn.nth(vis[0]), "the Download button", 10000)
    STEP["name"] = "wait for the file"
    for _ in range(READY_WAIT_S // 10):
        page.wait_for_timeout(10000)
        check_page(page)
        shown = ready.element_handles()
        if len(shown) > 10:
            raise Stop("too many download notices")
        new = choose_new_notice(shown, before_keys, word)
        if new:
            path = os.path.join(tmpdir, "export.csv")
            save_ready_file(page, new, path)
            return path
    raise Stop("the export was not ready within %d minutes" % (READY_WAIT_S // 60))


def read_csv(path: str) -> tuple[list[str], list[list[str]]]:
    with open(path, newline="", encoding="utf-8-sig") as fh:
        text = fh.read()
    csv.field_size_limit(10_000_000)
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        raise Stop("the export file is empty")
    header, body = rows[0], rows[1:]
    if len(body) > MAX_ROWS:
        raise Stop("the export has more rows than the limit")
    width = len(header)
    body = [(r + [""] * width)[:width] for r in body]
    body = [[c[:MAX_CELL] for c in r] for r in body]
    return header, body


def send(url: str, secret: str, tab: str, header: list[str], body: list[list[str]], exported_at: str, **about) -> dict:
    call_receiver(url, secret, {"action": "export_begin", "tab": tab, "header": header})
    for i in range(0, len(body), CHUNK_ROWS):
        call_receiver(url, secret, {"action": "export_rows", "tab": tab, "start": i, "rows": body[i:i + CHUNK_ROWS]})
    return call_receiver(url, secret, {"action": "export_commit", "tab": tab, "rows": len(body),
                                       "columns": len(header), "exported_at": exported_at, **about})


def lead_keys(header: list[str], rows: list[list[str]]) -> dict[str, str]:
    """Each lead's key exactly as the 30-minute capture makes it, with its TeleCRM ID. TeleCRM's list shows Created On to
    the minute and sometimes to the second, so both are tried. A key that fits two leads proves nothing and is left out."""
    name, created, source, lead_id = (header.index(c) for c in ("Name", "Created On", "Lead Source", "Lead id"))
    owners: dict[str, set[str]] = {}
    for row in rows:
        when = parse_when(row[created])
        if when and row[lead_id].strip():
            for shown in {when.replace(second=0), when}:
                owners.setdefault(lead_key(row[name], shown.isoformat(), row[source]), set()).add(row[lead_id].strip().lower())
    return {key: next(iter(ids)) for key, ids in owners.items() if len(ids) == 1}


def check_lead_ids(url: str, secret: str, header: list[str], rows: list[list[str]]) -> dict:
    """The check the owner chose (21 Dec 2026; every night since 24 Dec): do the IDs in Zenrad_Leads agree with TeleCRM's own export? It only
    reads and counts. A disagreement is for a person to look at; nothing is corrected here, and a check that cannot run
    never stops the export."""
    try:
        expected = lead_keys(header, rows)
        keys, agree, differ = list(expected), 0, 0
        for i in range(0, len(keys), ID_BATCH):
            have = call_receiver(url, secret, {"action": "ids", "keys": keys[i:i + ID_BATCH]}).get("ids") or {}
            for key, lead_id in have.items():
                same = str(lead_id).strip().lower() == expected.get(key)
                agree, differ = agree + same, differ + (not same)
        return {"result": "all agree" if agree and not differ else "look at the differences" if differ else "nothing to compare",
                "agree": agree, "differ": differ}
    except (Stop, ValueError) as e:  # ValueError: a column the key needs is no longer in the export
        return {"result": "not checked", "reason": str(e)[:120] if isinstance(e, Stop) else "a column is missing"}


def feed_zenrad(key: str, header: list[str], body: list[list[str]], recent: list[list[str]], now: datetime) -> dict | None:
    """Send calls and leads (every night) to Zenrad when that is set up. Never stops the export."""
    fields = ZENRAD_LEAD if key == "leads" else ZENRAD_CALLS.get(key)
    if not fields or not zenrad_feed.places():
        return None
    if not set(fields.values()) <= set(header):
        return {"result": "not updated", "reason": "a column Zenrad needs is missing from the export"}
    if key == "leads":
        fields = fields | {name: col for name, col in ZENRAD_MORE.items() if col in header}
        utm = [col for col in header if UTM_CAMPAIGN.match(col)]
        if utm:
            fields = fields | {"utm_campaign": utm[0]}
            here, lead, link = {id(row) for row in recent}, header.index("Lead id"), header.index(utm[0])
            # a campaign that only stands in this field is as good for a lead of months ago
            recent = recent + [row for row in body if id(row) not in here and row[lead] and zenrad_feed.blank(row[link])]
    at = {name: header.index(col) for name, col in fields.items()}
    dates = [name for name in ("created_at", "status_changed_at", "first_call", "call_time", *zenrad_feed.MORE_TIMES) if name in at]
    rows = []
    for row in recent if key == "leads" else body:
        item = {name: row[i] for name, i in at.items()}
        for name in dates:
            moment = parse_when(item[name])
            item[name] = moment.isoformat() if moment else ""
        rows.append(item)
    if key == "leads":
        sends = []
        if BULK <= set(header):  # every lead of the file: who got a WhatsApp message may have had no other activity since
            lead, batches, out = (header.index(col) for col in ("Lead id", "Batch Names", "Last Outgoing WhatsApp On"))
            sends = zenrad_feed.bulk_sends([(row[lead], row[batches], parse_when(row[out])) for row in body], now)
        return zenrad_feed.feed_leads("telecrm_export", rows, clean_name, sends=sends)
    return zenrad_feed.feed_calls("telecrm_export", rows, now)


def deliver(key: str, path: str, url: str, secret: str, now: datetime) -> dict:
    """Check one downloaded export, save the complete file, and only then replace its tab with the recent rows."""
    tab = EXPORTS[key][2]
    header, body = read_csv(path)
    if not MUST_HAVE[key] <= set(header):
        raise Stop("the export file does not have the columns of '%s'; its tab was not touched" % tab)
    oldest = check_history(key, header, body, now) if key in HISTORY_COLUMN else None
    saved = save_file(url, secret, tab, path, len(body), now)
    rows, capped = recent_rows(key, header, body, now) if saved else (body, False)
    note = ("whole export, no file saved" if not saved else
            "size cap reached: only the newest rows" if capped else "last %d days" % KEEP_DAYS)
    res = send(url, secret, tab, header, rows, now.isoformat(timespec="seconds"),
               full_rows=len(body), file=saved or "", note=note)
    # Leads in Zenrad_Leads were all active lately, so compare with the recent rows: an old twin would only blur a key.
    ids = {"lead_id_check": check_lead_ids(url, secret, header, rows)} if key == "leads" else {}
    zenrad = feed_zenrad(key, header, body, rows, now)
    if zenrad:
        ids["zenrad"] = zenrad
    return {"result": "copied", "rows": len(rows), "columns": len(header), "sheet_rows": res.get("rows"),
            "rows_in_file": len(body), "saved_file": saved, "note": note, **({"file_from_day": oldest} if oldest else {}), **ids}


def deliver_history(key: str, path: str, now: datetime) -> dict:
    """What happened to the leads, straight to Zenrad. Nothing is kept anywhere else."""
    kind, columns = HISTORY[key]
    header, body = read_csv(path)
    if not MUST_HAVE[key] <= set(header):
        raise Stop("the export file does not have the columns of '%s'" % EXPORTS[key][1])
    oldest = check_history(key, header, body, now)
    more = {name: col for name, col in HISTORY_MORE.get(key, {}).items() if col in header}
    at = {name: header.index(col) for name, col in {**HISTORY_ALL, **columns, **more}.items()}
    rows = [{**{name: row[i] for name, i in at.items()}, "at": parse_when(row[at["at"]])} for row in body]
    zenrad = zenrad_feed.feed_history(kind, rows, now)
    return {"result": "sent" if zenrad["result"] == "updated" else "not sent", "rows_in_file": len(body), "file_from_day": oldest, "zenrad": zenrad}


def waited_too_long(e: Exception) -> bool:
    return type(e).__name__ == "TimeoutError"


def fetch_one(page, key: str, tmpdir: str, fresh: bool):
    """The file of one export, or None when a click could not be made twice. TeleCRM's page now and then holds a click up (seen on
    26 and 27 Dec 2026): then once more from a freshly loaded list, never more. A stop is never repeated, and nothing here signs in."""
    item, setup, _ = EXPORTS[key]
    held_up = []
    for _ in range(2):
        STEP.pop("in_the_way", None)
        try:
            if not fresh or held_up:
                reload_leads(page)
            STEP["name"] = "open the list"
            open_leads(page)
            click_actions_item(page, item)
            open_setup(page, setup)
            if key in HISTORY_COLUMN:
                choose_all_history(page)
            path = download(page, tmpdir, NOTICE_WORD[item])
            if held_up:
                REPORT.setdefault("held_up", {})[key] = held_up
            return path
        except Exception as e:
            if isinstance(e, Stop) or not waited_too_long(e):
                raise
            held_up.append(dict(STEP))
            check_page(page)  # a login page, a CAPTCHA or a refusal still stops everything
    REPORT.setdefault("held_up", {})[key] = held_up
    REPORT["exports"][key] = {"result": "skipped: waited too long at '%s'" % held_up[-1]["name"]}
    return None


def run(which: list[str]) -> dict:
    from playwright.sync_api import sync_playwright

    user, password = os.environ.get("TELECRM_USER", ""), os.environ.get("TELECRM_PASS", "")
    url, secret = os.environ.get("SHEET_WEBHOOK_URL", ""), os.environ.get("SHEET_SECRET", "")
    if not (user and password and url and secret):
        raise Stop("TELECRM_USER, TELECRM_PASS, SHEET_WEBHOOK_URL and SHEET_SECRET must all be set")
    check_robots()
    report = REPORT
    with tempfile.TemporaryDirectory() as tmpdir, sync_playwright() as pw:
        browser = pw.chromium.launch(headless=os.environ.get("CAPTURE_HEADLESS", "1") == "1")
        context = browser.new_context(viewport={"width": 1600, "height": 900}, accept_downloads=True,
                                      service_workers="block")
        page = context.new_page()
        try:
            sign_in_once(page, user, password)
            del user, password
            for key in which:
                try:
                    path = fetch_one(page, key, tmpdir, fresh=key == which[0])
                    if not path:
                        continue  # said in the report; the other exports go on
                except Stop as e:
                    if str(e).startswith(("no Download button", "the saved export setup", "the export is not", "the export was not ready")):
                        report["exports"][key] = {"result": "skipped: " + str(e)}  # look at it with the owner's yes
                        page.keyboard.press("Escape")
                        continue
                    if key in HISTORY and not stops_capture(str(e)):  # never switches the other exports off
                        report["exports"][key] = {"result": "skipped: " + str(e)}
                        break
                    raise
                try:
                    if key in HISTORY:
                        report["exports"][key] = deliver_history(key, path, datetime.now(IST))
                    else:
                        report["exports"][key] = deliver(key, path, url, secret, datetime.now(IST))
                except Stop as e:
                    if key not in HISTORY or stops_capture(str(e)):
                        raise
                    report["exports"][key] = {"result": "skipped: " + str(e)}
                finally:
                    os.remove(path)  # the file never outlives this step
                page.keyboard.press("Escape")
                pause(page, 3, 5)
        finally:
            context.close()
            browser.close()
    return report


def main() -> int:
    which = GROUPS.get(os.environ.get("EXPORT_WHICH", "all").strip(), GROUPS["all"])
    secrets = [os.environ.get(k) for k in ("TELECRM_USER", "TELECRM_PASS", "SHEET_SECRET", "SHEET_WEBHOOK_URL",
                                           "ZENRAD_KEY", "ZENRAD_URL", "ZENRAD_SITE_KEY", "ZENRAD_SITE")]
    try:
        report, code = {"result": "done", **run(which)}, 0
        if any(r["result"] not in ("copied", "sent") for r in report["exports"].values()):  # a skipped export must not look like success
            report["result"], code = "incomplete", 1
    except Stop as e:
        report, code = {"result": "stopped", "reason": str(e), **REPORT}, 1
        if not str(e).startswith(TRANSIENT):
            report["export_switched_off"] = True
            report["capture_switched_off"] = stops_capture(str(e))
            out = os.environ.get("GITHUB_OUTPUT")
            if out:
                with open(out, "a", encoding="utf-8") as fh:
                    fh.write("pause=true\n")
                    if report["capture_switched_off"]:
                        fh.write("pause_capture=true\n")
    except Exception as e:  # Playwright messages can quote page content, so keep only the error type
        report, code = {"result": "error", "type": type(e).__name__, "at": STEP["name"], **REPORT}, 1
    text = json.dumps(report, indent=2)
    for s in secrets:
        if s and len(s) >= 3:
            text = text.replace(s, "[redacted]")
    print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
