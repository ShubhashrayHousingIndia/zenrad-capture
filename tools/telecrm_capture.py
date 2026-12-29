"""Zenrad stage 3: capture TeleCRM leads that changed since the last run into a Google Sheet (approved 20 Dec 2026).

What it does, once per run:
1. Checks robots.txt, then signs in ONCE with TELECRM_USER / TELECRM_PASS. It stops on a CAPTCHA or other human check,
   an OTP / MFA prompt, a failed login, an access-denied or rate-limit page, a page on another host, or a changed page.
   It never retries a login.
2. Opens the All Leads view from the Filters menu. Column ticks and the sort are for this session only: it never presses
   "Update view" or any save button, so the team's saved view does not change.
3. Pass A and pass B each show 12 columns (TeleCRM's limit), sorted newest first by Last Activity On, and read pages until
   the rows are older than the last run (with an overlap) or the page limit is reached.
   In pass A the time of the customer's last WhatsApp message takes the place of Rating, which the list shows only as a
   picture (approved 23 Dec 2026). It goes to Zenrad alone, not to the Sheet: only when somebody wrote, never what or from where.
   In pass B the time of the last call takes the place of First Successful Call (approved 23 Dec 2026). It goes to Zenrad
   alone too; the Sheet keeps the First Successful Call it has and gets no new ones.
   Pass A also finds each new lead's TeleCRM ID: it opens the lead by clicking its name, reads the ID from the page
   address and closes it again (IDs already in the Sheet are not opened again; at most 40 leads per run).
   Last, a short look at the newest arrivals, sorted by Created On (24 Dec 2026). A lead nobody has touched has no Last
   Activity yet, so the two passes cannot see it: website enquiries showed up only after somebody had called them. It
   looks at the leads of the last 3 hours, at most 3 pages, with the same limits on opening leads. A problem with this
   look never stops the run; a CAPTCHA, login page or block still does.
4. Joins the two passes on a key: SHA-256 of Name + Created On + Lead Source. The lead's name is sent to the Sheet (the
   owner asked for it on 20 Dec 2026), with anything that looks like a phone number or email taken out. Phone, email and
   call recordings are never read as columns.
5. Sends the 19 approved columns and the name to the Google Sheet receiver (tools/sheet_receiver.gs) with a shared secret.
6. Sends the same leads to the owner's Zenrad database (tools/zenrad_feed.py) when that is set up. A problem there never
   stops the capture.

Nothing about a lead is printed: the log and the run summary show counts only. Login values and the secret are never
printed, logged or written.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import zenrad_feed  # noqa: E402

ORIGIN = "https://next.telecrm.in"
ALLOWED_HOSTS = {"next.telecrm.in"}
LOGIN_PATH = "/auth"
ROBOTS_PATHS = ["/auth", "/defaulteid/views/all-leads-v2"]
IST = timezone(timedelta(hours=5, minutes=30))

# The view's saved columns, checked before anything is ticked (a different set means the page changed).
SAVED_COLUMNS = ["Name", "Status", "Rating", "Assignee", "Created On"]
KEY_COLUMNS = ["Name", "Created On", "Lead Source"]
PASS_A_TICK = ["Lead Source", "Last Activity On", "Lead Type", "Interested Project", "Next Follow-up On",
               "Site Visit Schedule Date", "Site Visit Done Date"]
PASS_B_UNTICK = ["Status", "Rating", "Assignee"]
PASS_B_TICK = ["Lead Source", "Last Activity On", "First Call", "First Successful Call", "Calls Count",
               "Connected Call Count", "Total Call Duration", "Facebook Campaign", "Facebook Ad Set Name", "Facebook Ad"]
# The 19 approved columns, in Sheet order. Name is sent separately (see clean_name).
CAPTURE_COLUMNS = ["Status", "Rating", "Assignee", "Lead Source", "Lead Type", "Interested Project", "Created On",
                   "Last Activity On", "Next Follow-up On", "Site Visit Schedule Date", "Site Visit Done Date",
                   "First Call", "First Successful Call", "Calls Count", "Connected Call Count", "Total Call Duration",
                   "Facebook Campaign", "Facebook Ad Set Name", "Facebook Ad"]
DATE_COLUMNS = {"Created On", "Last Activity On", "Next Follow-up On", "Site Visit Schedule Date",
                "Site Visit Done Date", "First Call", "First Successful Call", "Last Incoming WhatsApp On", "Last Call"}
# The time of the last WhatsApp message from the customer: the one column with "WhatsApp" in its name that may be read.
REPLY_COLUMN, REPLY_INSTEAD_OF = "Last Incoming WhatsApp On", "Rating"
CALL_COLUMN, CALL_INSTEAD_OF = "Last Call", "First Successful Call"  # the last call in either direction
ZENRAD_ONLY = (REPLY_COLUMN, CALL_COLUMN)
NEVER_READ = re.compile(r"phone|mobile|e-?mail|recording|whatsapp|address|alternate", re.I)

CHALLENGE_HINTS = ("captcha", "recaptcha", "hcaptcha", "turnstile", "challenges.cloudflare", "arkoselabs", "geetest")
OTP_TEXT = re.compile(r"\b(otp|one[- ]time (pass)?code|verification code|enter (the )?code|two[- ]factor|2fa|"
                      r"authenticator)\b", re.I)
BLOCK_TEXT = re.compile(r"\b(access denied|forbidden|too many requests|rate limit(ed)?|temporarily blocked|"
                        r"unusual (traffic|activity))\b", re.I)
DATE_RX = re.compile(r"(\d{2})/(\d{2})/(\d{4})(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([AaPp][Mm])?)?")
# Created On is shown as "1h ago Dec 20, 2026 · 06:39 PM" (seen 20 Dec 2026).
MONTH_RX = re.compile(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.? (\d{1,2}), (\d{4})"
                      r"(?:\s*\W?\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([AaPp][Mm])?)?")
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
PHONEISH = re.compile(r"[\d][\d\s\-+().]{8,}[\d]")

# Limits. The environment can lower them, never raise them past the hard caps.
HARD_MAX_PAGES = 40
# Backfill (approved 21 Dec 2026): one long run that reads back to a given date at 100 rows per page (the owner said yes
# to switching TeleCRM's page size to 100 and back to 20 at the end). Same pace and stops as every run.
HARD_BACKFILL_PAGES = 500
BACKFILL_PAGE_SIZE, NORMAL_PAGE_SIZE = 100, 20
UPSERT_CHUNK = 1000
PAGER_RX = re.compile(r"(\d+)\s*[\u2013\-]\s*(\d+)\s+of\s+(\d+)")
PAGE_SIZE_SEL = ("[class*=paginat] [role=combobox], [class*=paginat] select, [class*=page-size], [class*=pageSize], "
                 "[class*=paginator] [role=combobox], [class*=paginator] select")
HARD_MAX_OPENS = 60   # most leads opened per run to read their TeleCRM ID
LEAD_ID_RX = re.compile(r"/l/([0-9a-f]{24})(?:[/?#]|$)")
OVERLAP = timedelta(minutes=15)
NEW_LEAD_WINDOW = timedelta(hours=3)  # only leads created this recently are ever opened to read their ID
ARRIVAL_PAGES = 3     # the look at the newest arrivals reads at most this many pages
UPLOADED = "excel"    # leads of an uploaded list are never opened: they can be thousands. The export brings their IDs.
FIRST_RUN_WINDOW = timedelta(hours=24)


# A between-pass reload that does not re-apply the saved view: the start-of-run check already confirmed the view this
# run, so a miss here is a slow/flaky reload, not a changed page. Transient, so the next run retries (see TRANSIENT).
RELOAD_STOP = "the view did not go back to its saved columns after reload"

# Stops that can clear by themselves; every other stop switches the schedule off until a person turns it back on.
TRANSIENT = ("could not reach the Sheet receiver", "the Sheet receiver did not answer", "could not read robots.txt",
             RELOAD_STOP)
# The Sheet's script failed and does not say why. Seen once in eight days (29 Dec 2026), and it was over later. So the same request is made once more
# after a rest; if that fails too, the run ends and the next one tries. The workflow switches the schedule off when it happens four times in a row.
SHEET_ERROR = "the Sheet receiver refused the request: receiver error"
REPEAT_AFTER_S = 20
REPEATABLE = ("watermark", "ids", "upsert")  # reading, and rows that are saved under their own key: twice is the same as once


RUN_NOTES: dict = {}  # facts the report must show even when a run stops (e.g. whether the page size was put back)


class Stop(Exception):
    """A stop condition: the run ends here, writes nothing, and says why."""


def env_int(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.environ.get(name, default))
    except ValueError:
        value = default
    return max(low, min(high, value))


def lead_key(name: str, created_on: str, lead_source: str) -> str:
    raw = "\x1f".join(" ".join(x.split()).lower() for x in (name, created_on, lead_source))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def parse_when(text: str) -> datetime | None:
    """TeleCRM shows "4s ago 20/12/2026 15:53:30" or "1h ago Dec 20, 2026 · 06:39 PM", in India time."""
    m = DATE_RX.search(text or "")
    if m:
        day, month, year, hour, minute, second, ampm = m.groups()
    else:
        m = MONTH_RX.search(text or "")
        if not m:
            return None
        mon, day, year, hour, minute, second, ampm = m.groups()
        month = MONTHS.index(mon) + 1
    h = int(hour or 0)
    if ampm:
        h = h % 12 + (12 if ampm.lower() == "pm" else 0)
    try:
        return datetime(int(year), int(month), int(day), h, int(minute or 0), int(second or 0), tzinfo=IST)
    except ValueError:
        return None


def clean_value(column: str, text: str) -> str:
    text = " ".join((text or "").split())
    if text in {"--", "-", "—"}:
        return ""
    if column in DATE_COLUMNS:
        when = parse_when(text)
        return when.isoformat() if when else ""
    if looks_personal(text):  # never pass on anything that looks like an email or phone number
        return ""
    return text[:200]


def clean_name(text: str) -> str:
    """The lead's name with any email or phone-like run taken out."""
    text = re.sub(r"\S*@\S*", " ", text or "")  # any word with @, even a part of an address such as "name123@"
    text = re.sub(r"(?i)\b(?:https?://|www\.)\S+", " ", text)  # no links in names
    text = re.sub(r"\+?[\d][\d\s\-+().]{8,}[\d]", lambda m: " " if sum(ch.isdigit() for ch in m.group()) >= 10 else m.group(), text)
    return " ".join(text.split())[:120]


def looks_personal(text: str) -> bool:
    if "@" in text:
        return True
    return any(sum(ch.isdigit() for ch in m.group()) >= 10 for m in PHONEISH.finditer(text))


def header_base(text: str) -> str:
    """Header text without sort hints or counters, e.g. "Created On 1" -> "Created On"."""
    return re.sub(r"\s+\d+$", "", " ".join((text or "").split()))


# ----- browser helpers -------------------------------------------------------------------------------------------

LEAF_TEXTS_JS = """() => {
  const out = new Set();
  const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let n = walk.nextNode(); n; n = walk.nextNode()) {
    const el = n.parentElement;
    if (!el) continue;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) continue;
    const x = (n.textContent || '').replace(/\\s+/g, ' ').trim();
    if (x && x.length <= 50) out.add(x);
  }
  return [...out];
}"""
HEADERS_JS = """() => [...document.querySelectorAll('th, [role=columnheader]')].filter(h => h.getClientRects().length)
    .map(h => (h.innerText || '').replace(/\\s+/g, ' ').trim()).filter(Boolean)"""
ROWS_JS = """(wanted) => {
  const hs = [...document.querySelectorAll('th, [role=columnheader]')].filter(h => h.getClientRects().length);
  const names = hs.map(h => (h.innerText || '').replace(/\\s+/g, ' ').trim().replace(/\\s+\\d+$/, ''));
  const idx = wanted.map(w => names.indexOf(w));
  const all = [...document.querySelectorAll('tbody tr')];
  const rows = all.map((r, i) => [r, i]).filter(([r]) => r.getClientRects().length && r.querySelector('td'));
  const offset = rows.length ? rows[0][0].querySelectorAll('td').length - hs.length : 0;
  return rows.map(([r, i]) => { const tds = r.querySelectorAll('td');
    return {i: i, td: idx.map(j => j + offset), cells: idx.map(j => j < 0 || !tds[j + offset] ? null
      : (tds[j + offset].innerText || '').replace(/\\s+/g, ' ').trim())}; });
}"""
SORT_ICON_JS = """(name) => { const h = [...document.querySelectorAll('th, [role=columnheader]')]
    .find(e => (e.innerText || '').replace(/\\s+/g, ' ').trim().startsWith(name));
  if (!h) return null;
  return [...h.querySelectorAll('[class*=sort], [class*=arrow]')].map(i => i.getAttribute('class') || '').join(' '); }"""
POPUP = ("[role=dialog], [role=menu], [role=listbox], .ant-popover, .ant-dropdown, [class*=popover], "
         "[class*=dropdown-menu], [class*=modal]")


def pause(page, low: float = 2.5, high: float = 5.0) -> None:
    page.wait_for_timeout(int(random.uniform(low, high) * 1000))  # a person's pace


def check_page(page) -> None:
    """Raise Stop on any stop condition."""
    host = urlsplit(page.url).hostname
    if host not in ALLOWED_HOSTS:
        raise Stop("left the allowed host")
    if urlsplit(page.url).path.rstrip("/") == LOGIN_PATH or page.locator("input[type=password]").count():
        raise Stop("login page appeared")
    markup = page.content().lower()
    if any(h in markup for h in CHALLENGE_HINTS):
        raise Stop("CAPTCHA or human check appeared; a person must deal with it in the browser")
    try:
        body = page.locator("body").inner_text(timeout=5000)
    except Exception:
        body = ""
    if OTP_TEXT.search(body):
        raise Stop("verification code requested")
    if BLOCK_TEXT.search(body):
        raise Stop("access denied or rate limit")


def click_text(page, pattern: str) -> bool:
    rx = re.compile(pattern, re.I)
    loc = page.locator("a, button, [role=button], [role=menuitem], [role=tab], li").filter(has_text=rx)
    for i in range(min(loc.count(), 20)):
        el = loc.nth(i)
        try:
            if el.is_visible() and rx.search((el.inner_text(timeout=2000) or "").strip()):
                el.click(timeout=10000)
                pause(page, 4, 6)
                return True
        except Exception:
            continue
    return False


def sign_in_once(page, user: str, password: str) -> None:
    page.goto(ORIGIN + LOGIN_PATH, wait_until="domcontentloaded", timeout=45000)
    try:  # the login page is an app that can take a while to draw; wait for it, within a bound
        page.wait_for_selector("input[type=password]", state="visible", timeout=20000)
    except Exception:
        pass
    pause(page, 2, 4)
    email = page.locator("input[type=email]")
    pwd = page.locator("input[type=password]")
    button = page.get_by_role("button", name=re.compile(r"^\s*log\s*in\s*$", re.I))
    if not (email.count() and pwd.count() and button.count()):
        if urlsplit(page.url).hostname not in ALLOWED_HOSTS:
            raise Stop("the login page sent the browser to another host")
        markup = page.content().lower()
        if any(h in markup for h in CHALLENGE_HINTS):
            raise Stop("CAPTCHA or human check on the login page; a person must deal with it in the browser")
        body = page.locator("body").inner_text(timeout=5000) if page.locator("body").count() else ""
        if BLOCK_TEXT.search(body):
            raise Stop("access denied or rate limit on the login page")
        raise Stop("login form not found (fields seen: email %d, password %d, Login button %d; path %s)"
                   % (email.count(), pwd.count(), button.count(), urlsplit(page.url).path[:40]))
    email.first.fill(user)
    pwd.first.fill(password)
    button.first.click()
    for _ in range(30):
        page.wait_for_timeout(1000)
        if urlsplit(page.url).path.rstrip("/") != LOGIN_PATH:
            break
    page.wait_for_timeout(4000)
    if urlsplit(page.url).path.rstrip("/") == LOGIN_PATH:
        raise Stop("login failed or needs another step (not retried)")
    if page.locator("input[autocomplete=one-time-code], input[maxlength='1']").count():
        raise Stop("verification code requested")
    check_page(page)


def open_leads(page) -> None:
    if not click_text(page, r"^\s*filters\s*$"):
        raise Stop("Filters menu not found (page changed)")
    check_page(page)
    headers = [header_base(h) for h in page.evaluate(HEADERS_JS)]
    if headers != SAVED_COLUMNS:
        raise Stop("the All Leads view has different columns than expected (page changed)")


def back_to_saved_view(page) -> None:
    """Between passes, return to the saved columns. Reload, and if the view is slow to redraw or does not
    re-apply, reload once more before giving up. A final miss is treated as transient: the page was not ready
    this run, so the next scheduled run retries instead of the schedule switching off."""
    if LEAD_ID_RX.search(urlsplit(page.url).path):  # never reload while a lead is open
        page.go_back(timeout=20000)
        pause(page, 2, 3)
    for _ in range(2):
        page.reload(wait_until="domcontentloaded", timeout=45000)
        pause(page, 6, 8)
        check_page(page)
        for _ in range(10):  # a slow reload can draw the columns late: wait up to ~20 s more, then decide
            if [header_base(h) for h in page.evaluate(HEADERS_JS)] == SAVED_COLUMNS:
                return
            page.wait_for_timeout(2000)
    raise Stop(RELOAD_STOP)


def set_columns(page, untick: list[str], tick: list[str], expected: list[str], swap: tuple[str, str] | None = None) -> list[str]:
    """Tick the columns of a pass and check that they show; returns them. `swap`: one of its columns for another, only when the
    picker offers the other one. Without it the pass goes on as before."""
    if not (click_text(page, r"^\s*columns\b") or _click_columns_text(page)):
        raise Stop("Columns button not found (page changed)")
    pops = page.locator(POPUP).filter(has=page.get_by_text(re.compile(r"available columns|selected columns", re.I)))
    scope = pops.last if pops.count() else page
    if swap:
        old, new = swap
        other = scope.get_by_text(new, exact=True)
        if other.count() and other.first.is_visible():
            expected = [new if c == old else c for c in expected]
            if old in tick:
                tick = [new if c == old else c for c in tick]
            else:  # it shows now
                untick, tick = untick + [old], tick + [new]
    for name in untick + tick:
        loc = scope.get_by_text(name, exact=True)
        if not (loc.count() and loc.first.is_visible()):
            raise Stop("a column is missing from the picker (page changed)")
        loc.first.click(timeout=5000)
        page.wait_for_timeout(int(random.uniform(600, 1200)))
    page.keyboard.press("Escape")
    pause(page, 2, 3)
    check_page(page)
    headers = [header_base(h) for h in page.evaluate(HEADERS_JS)]
    if sorted(headers) != sorted(expected):
        raise Stop("the columns did not show as expected (page changed or column limit)")
    for h in headers:
        if NEVER_READ.search(h) and not (swap and swap[1] == h == REPLY_COLUMN):
            raise Stop("a column that must never be read is showing")
    return expected


def pager_range(page) -> tuple[int, int, int] | None:
    """(first, last, total) from the pager text such as '1\u2013100 of 33901'."""
    texts = page.evaluate("""() => [...document.querySelectorAll('[class*=paginat], [class*=paginator]')]
        .filter(e => e.getClientRects().length).map(e => (e.innerText || '').replace(/\\s+/g, ' '))""")
    for t in texts:
        m = PAGER_RX.search(t)
        if m:
            return int(m.group(1)), int(m.group(2)), int(m.group(3))
    return None


OPTION_MARK_JS = """(size) => {
  const skip = e => e.closest('table, [class*=paginat], [class*=paginator]');
  const hits = [...document.querySelectorAll('body *')].filter(e => e.children.length === 0 && e.getClientRects().length
    && (e.innerText || '').trim() === String(size) && !skip(e));
  hits.forEach((e, i) => e.setAttribute('data-zenrad-size-option', i === 0 ? 'pick' : 'other'));
  return hits.length;
}"""


def set_page_size(page, size: int) -> None:
    """Choose `size` rows per page in the pager's dropdown, as a person would, and check that the list shows it."""
    now = pager_range(page)
    if now and now[0] == 1 and now[1] == min(size, now[2]):
        return
    ctl = page.locator(PAGE_SIZE_SEL)
    if not ctl.count():
        raise Stop("the rows-per-page control was not found (page changed)")
    ctl.first.click(timeout=8000)
    pause(page, 1.5, 3)
    if not page.evaluate(OPTION_MARK_JS, size):
        page.keyboard.press("Escape")
        raise Stop("the rows-per-page list has no %d (page changed)" % size)
    page.locator("[data-zenrad-size-option=pick]").first.click(timeout=8000)
    pause(page, 5, 7)
    check_page(page)
    now = pager_range(page)
    if not (now and now[0] == 1 and now[1] == min(size, now[2])):
        raise Stop("the list did not switch to %d rows per page (page changed)" % size)


def _click_columns_text(page) -> bool:
    target = page.get_by_text(re.compile(r"^\s*columns\s*\d*\s*$", re.I))
    for i in range(min(target.count(), 5)):
        if target.nth(i).is_visible():
            target.nth(i).click(timeout=10000)
            pause(page, 3, 4)
            return True
    return False


def sort_newest_first(page) -> None:
    header = page.locator("th, [role=columnheader]").filter(has_text=re.compile(r"^\s*Last Activity On"))
    if not header.count():
        raise Stop("Last Activity On header not found")
    header.first.click(timeout=5000)
    pause(page, 3, 5)
    check_page(page)
    if "arrow-down" not in (page.evaluate(SORT_ICON_JS, "Last Activity On") or ""):
        raise Stop("could not sort by Last Activity On newest first (page changed)")


def read_pass(page, wanted: list[str], since: datetime, max_pages: int, ids=None, by: str = "Last Activity On") -> tuple[list[list[str | None]], int, bool]:
    """Read rows page by page until they are older than `since`. Returns rows, pages read, and whether it reached
    `since` (False means it hit the page limit first). With `ids`, also reads each new lead's TeleCRM ID."""
    out: list[list[str | None]] = []
    last_col = wanted.index(by)
    for page_no in range(1, max_pages + 1):
        rows = page.evaluate(ROWS_JS, wanted)
        if rows and any(c is None for c in rows[0]["cells"]):
            raise Stop("could not find all columns in the rows (page changed)")
        fresh = []
        for row in rows:
            when = parse_when(row["cells"][last_col] or "")
            if when is not None and when < since:
                break
            fresh.append(row)
        if ids is not None and fresh:
            ids.read_page(page, wanted, fresh)
        out.extend(r["cells"] for r in fresh)
        if len(fresh) < len(rows) or not rows:
            return out, page_no, True
        nxt = page.get_by_role("button", name=re.compile(r"^\s*next page\s*$", re.I))
        if not nxt.count() or not nxt.first.is_enabled():
            return out, page_no, True
        nxt.first.click(timeout=10000)
        pause(page, 3, 6)
        check_page(page)
    return out, max_pages, False


AGO_RX = re.compile(r"^\s*\d+\s*[a-zA-Z]+\s+ago\s*", re.I)


def exact_time(text: str) -> str:
    """'4s ago 20/12/2026 15:53:30' -> '20/12/2026 15:53:30'."""
    return " ".join(AGO_RX.sub("", text or "").split())


class LeadIds:
    """Finds each lead's TeleCRM ID. IDs already in the Sheet are looked up there; for a new lead it opens the lead
    (as a person would, by clicking its name), reads the ID from the page address, and closes it again. Nothing is
    typed or changed. At most `max_opens` leads are opened per run; the rest wait for the next run.

    Since 21 Dec 2026 only brand-new leads are opened (created on or after `new_since`, a few hours back): opening a
    lead moves its Last Activity in TeleCRM, and the owner accepted that only for leads that were just created. Older
    leads without an ID are left alone; the nightly TeleCRM export to Zenrad fills and checks them."""

    def __init__(self, ask, max_opens: int, new_since: datetime | None = None):
        self.ask, self.max_opens, self.new_since = ask, max_opens, new_since
        self.skipped_old = self.uploaded = 0
        self.sorted_by = "Last Activity On"  # the column the list is sorted by, newest first
        self.found: dict[str, str] = {}
        self.known = self.opened = self.pending = 0
        self.side_effect: bool | None = None
        self.broken = False
        self.receiver_too_old = False

    def lookup(self, keys: list[str]) -> dict:
        try:
            return self.ask(keys)
        except Stop as e:
            if "unknown action" in str(e):  # the Sheet receiver has not been updated yet: skip IDs this run
                self.receiver_too_old = True
                return {}
            raise

    def read_page(self, page, wanted: list[str], rows: list[dict]) -> None:
        ni, ci, si, li = (wanted.index(c) for c in ("Name", "Created On", "Lead Source", "Last Activity On"))
        keys = [lead_key(r["cells"][ni] or "", clean_value("Created On", r["cells"][ci] or ""), r["cells"][si] or "")
                for r in rows]
        if self.receiver_too_old:
            return
        have = self.lookup(keys)
        if self.receiver_too_old:
            return
        self.known += sum(1 for k in keys if have.get(k))
        for key, row in zip(keys, rows):
            if have.get(key) or key in self.found:
                continue
            if self.max_opens == 0 or self.new_since is None:  # opening leads is off: no lead waits for it
                continue
            created = parse_when_iso(clean_value("Created On", row["cells"][ci] or ""))
            if created is None or created < self.new_since:  # not a brand-new lead: never opened
                self.skipped_old += 1
                continue
            if (row["cells"][si] or "").strip().lower() == UPLOADED:
                self.uploaded += 1
                continue
            if self.broken or self.opened >= self.max_opens:
                self.pending += 1
                continue
            lead_id = self._open(page, row, ni, li)
            if lead_id:
                self.found[key] = lead_id
            else:
                self.pending += 1

    def _open(self, page, row: dict, name_idx: int, last_idx: int) -> str:
        before_url, before_last = page.url, row["cells"][last_idx]
        cell = page.locator("tbody tr").nth(row["i"]).locator("td").nth(row["td"][name_idx])
        link = cell.locator("a")
        try:
            (link.first if link.count() else cell).click(timeout=8000)
            for _ in range(16):  # up to ~8 s for the lead to open
                page.wait_for_timeout(500)
                m = LEAD_ID_RX.search(urlsplit(page.url).path)
                if m:
                    break
            else:
                m = None
            check_page(page)
            pause(page, 1.5, 3)  # a person glancing at the lead
            page.keyboard.press("Escape")
            page.wait_for_timeout(1500)
            if LEAD_ID_RX.search(urlsplit(page.url).path):
                page.go_back(timeout=20000)
                page.wait_for_timeout(2500)
            check_page(page)
        except Stop:
            raise
        except Exception:
            self.broken = True
            return ""
        self.opened += 1
        # The list must still be the same view, sorted the same way; otherwise stop opening leads this run.
        if LEAD_ID_RX.search(urlsplit(page.url).path) or "arrow-down" not in (page.evaluate(SORT_ICON_JS, self.sorted_by) or ""):
            self.broken = True
        if self.side_effect is None:  # does viewing a lead change its Last Activity? (checked once per run)
            # Compare only the exact time ("20/12/2026 15:53:30"), not the "4s ago" part that moves on its own, and
            # only when the same lead is still in that row (new activity elsewhere can shift the rows).
            try:
                tr = page.locator("tbody tr").nth(row["i"]).locator("td")
                same = " ".join(tr.nth(row["td"][name_idx]).inner_text(timeout=3000).split()) == \
                    " ".join((row["cells"][name_idx] or "").split())
                if same:
                    after = tr.nth(row["td"][last_idx]).inner_text(timeout=3000)
                    self.side_effect = exact_time(after) != exact_time(before_last or "")
            except Exception:
                pass
        return m.group(1) if m else ""


def sort_by_arrival(page) -> None:
    """Newest arrival first. The saved view may be sorted this way already."""
    for _ in range(3):
        if "arrow-down" in (page.evaluate(SORT_ICON_JS, "Created On") or ""):
            return
        header = page.locator("th, [role=columnheader]").filter(has_text=re.compile(r"^\s*Created On"))
        if not header.count():
            break
        header.first.click(timeout=5000)
        pause(page, 3, 5)
        check_page(page)
    raise Stop("could not sort by Created On newest first")


def read_arrivals(page, ids: LeadIds, since: datetime, report: dict) -> tuple[list[str], list[list[str | None]]]:
    """Leads created after `since` that have no ID in the Sheet yet: usually leads nobody has touched. Returns the columns
    and the rows of the ones whose ID could be read now. A real stop condition ends the run; anything else only this look."""
    found_before, look = set(ids.found), {"result": "done", "rows": 0, "new": 0}
    report["arrivals"] = look
    try:
        back_to_saved_view(page)
        cols = set_columns(page, [], PASS_A_TICK, SAVED_COLUMNS + PASS_A_TICK, swap=(REPLY_INSTEAD_OF, REPLY_COLUMN))
        sort_by_arrival(page)
        ids.sorted_by = "Created On"
        rows, _, _ = read_pass(page, cols, since, ARRIVAL_PAGES, ids, by="Created On")
        times = [t for t in (parse_when(r[cols.index("Created On")] or "") for r in rows) if t]
        if times != sorted(times, reverse=True):
            raise Stop("the list is not sorted by Created On")
    except Exception as e:  # noqa: BLE001
        try:
            check_page(page)  # a CAPTCHA, a login page, a block: that ends the run
        except Stop:
            raise
        except Exception:  # noqa: BLE001  the page is gone; what the two passes read is kept
            pass
        look["result"] = "left out: " + (str(e) if isinstance(e, Stop) else type(e).__name__)
        return [], []
    ni, ci, si = (cols.index(c) for c in KEY_COLUMNS)
    fresh = [r for r in rows if lead_key(r[ni] or "", clean_value("Created On", r[ci] or ""), r[si] or "") in set(ids.found) - found_before]
    look.update(rows=len(rows), new=len(fresh))
    return cols, fresh


def collect(rows_a, rows_b, cols_a, cols_b, found_ids: dict[str, str] | None = None) -> dict[str, dict[str, str]]:
    found_ids = found_ids or {}
    records: dict[str, dict[str, str]] = {}
    for cols, rows in ((cols_a, rows_a), (cols_b, rows_b)):
        for row in rows:
            cell = dict(zip(cols, row))
            key = lead_key(cell["Name"] or "", clean_value("Created On", cell["Created On"] or ""),
                           cell["Lead Source"] or "")
            rec = records.setdefault(key, {})
            rec["Name"] = clean_name(cell["Name"] or "")
            if key in found_ids:
                rec["TeleCRM ID"] = found_ids[key]
            for col in cols:
                if col in CAPTURE_COLUMNS or col in ZENRAD_ONLY:
                    rec[col] = clean_value(col, cell[col] or "")
    return records


# ----- the receiver -----------------------------------------------------------------------------------------------

def call_receiver(url: str, secret: str, payload: dict) -> dict:
    try:
        return ask_receiver(url, secret, payload)
    except Stop as e:
        if str(e) != SHEET_ERROR or payload.get("action") not in REPEATABLE:
            raise
    RUN_NOTES["sheet_errors"] = RUN_NOTES.get("sheet_errors", 0) + 1
    time.sleep(REPEAT_AFTER_S)
    return ask_receiver(url, secret, payload)


def ask_receiver(url: str, secret: str, payload: dict) -> dict:
    host = urlsplit(url).hostname or ""
    if urlsplit(url).scheme != "https" or host != "script.google.com":
        raise Stop("the receiver address must be an https://script.google.com web app")
    body = json.dumps({"secret": secret, **payload}).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:  # Apps Script answers through one redirect
            final_host = urlsplit(resp.geturl()).hostname or ""
            if final_host not in {"script.google.com", "script.googleusercontent.com"}:
                raise Stop("the receiver redirected to an unexpected host")
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.URLError as e:
        raise Stop("could not reach the Sheet receiver (" + type(e).__name__ + ")") from None
    except TimeoutError:
        raise Stop("the Sheet receiver did not answer within 3 minutes (it may still have saved the rows)") from None
    except json.JSONDecodeError:
        raise Stop("the Sheet receiver did not answer with JSON (check the web app deployment)") from None
    if not data.get("ok"):
        raise Stop("the Sheet receiver refused the request: " + str(data.get("error", "unknown"))[:80])
    return data


def check_robots() -> None:
    rp = RobotFileParser()
    try:
        with urllib.request.urlopen(ORIGIN + "/robots.txt", timeout=20) as resp:
            rp.parse(resp.read().decode("utf-8", "replace").splitlines())
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise Stop("robots.txt is blocked") from None
        rp.parse([])  # no robots.txt: allowed
    except urllib.error.URLError:
        raise Stop("could not read robots.txt") from None
    for path in ROBOTS_PATHS:
        if not rp.can_fetch("*", ORIGIN + path):
            raise Stop("robots.txt disallows " + path)


def feed_zenrad(url: str, secret: str, records: dict[str, dict]) -> dict:
    """Send the captured leads to Zenrad under their TeleCRM IDs, which the Sheet knows. Never stops the capture."""
    if not zenrad_feed.places():
        return {"result": "not set up"}
    keys, known = list(records), {}
    try:
        for i in range(0, len(keys), 500):
            known.update(call_receiver(url, secret, {"action": "ids", "keys": keys[i:i + 500]}).get("ids") or {})
    except Stop as e:
        return {"result": "not updated", "reason": str(e)}
    rows = [{"id": str(known.get(key) or rec.get("TeleCRM ID") or "").strip().lower(), "name": rec.get("Name"),
             "source": rec.get("Lead Source"), "project": rec.get("Interested Project"), "assignee": rec.get("Assignee"),
             "created_at": rec.get("Created On"), "status": rec.get("Status"), "first_call": rec.get("First Call"),
             "lead_type": rec.get("Lead Type"), "campaign": rec.get("Facebook Campaign"), "ad_set": rec.get("Facebook Ad Set Name"),
             "ad": rec.get("Facebook Ad"), "follow_up_at": rec.get("Next Follow-up On"),
             "visit_planned_at": rec.get("Site Visit Schedule Date"), "visit_done_at": rec.get("Site Visit Done Date"),
             "whatsapp_in_at": rec.get(REPLY_COLUMN), "live_last_call_at": rec.get(CALL_COLUMN)}
            for key, rec in records.items()]
    return zenrad_feed.feed_leads("telecrm_capture", rows, clean_name, from_list=True)


def run() -> dict:
    from playwright.sync_api import sync_playwright

    user, password = os.environ.get("TELECRM_USER", ""), os.environ.get("TELECRM_PASS", "")
    url, secret = os.environ.get("SHEET_WEBHOOK_URL", ""), os.environ.get("SHEET_SECRET", "")
    if not (user and password and url and secret):
        raise Stop("TELECRM_USER, TELECRM_PASS, SHEET_WEBHOOK_URL and SHEET_SECRET must all be set")
    backfill = None
    if os.environ.get("CAPTURE_BACKFILL_SINCE"):
        try:
            backfill = datetime.strptime(os.environ["CAPTURE_BACKFILL_SINCE"].strip()[:10], "%Y-%m-%d").replace(tzinfo=IST)
        except ValueError:
            raise Stop("CAPTURE_BACKFILL_SINCE must be a date like 2026-11-17") from None
    if backfill:
        max_pages = env_int("CAPTURE_MAX_PAGES", 400, 1, HARD_BACKFILL_PAGES)
    else:
        max_pages = env_int("CAPTURE_MAX_PAGES", 15, 1, HARD_MAX_PAGES)
    # Opening a lead in TeleCRM updates its Last Activity (seen 21 Dec 2026: 33 leads got a new Last Activity at the
    # exact seconds they were opened). The owner said yes to opening only brand-new leads (created in the last
    # NEW_LEAD_WINDOW), a few per run, to read their ID. A backfill never opens leads.
    max_opens = 0 if backfill else env_int("CAPTURE_MAX_OPENS", 10, 0, HARD_MAX_OPENS)
    started = datetime.now(IST)

    state = call_receiver(url, secret, {"action": "watermark"})
    mark = parse_when_iso(state.get("watermark"))
    since = (mark - OVERLAP) if mark else (started - FIRST_RUN_WINDOW)
    redo_hours = env_int("CAPTURE_SINCE_HOURS", 0, 0, 72)  # one-off re-read, e.g. to fill a new column
    if redo_hours:
        since = started - timedelta(hours=redo_hours)
    if backfill:
        if backfill > started or started - backfill > timedelta(days=120):
            raise Stop("the backfill date must be within the last 120 days")
        since = backfill

    check_robots()
    report: dict = {"since": since.isoformat(timespec="minutes"), "max_pages": max_pages, "backfill": bool(backfill)}
    size_changed = False
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=os.environ.get("CAPTURE_HEADLESS", "1") == "1")
        context = browser.new_context(viewport={"width": 1600, "height": 900}, accept_downloads=False)
        page = context.new_page()
        try:
            sign_in_once(page, user, password)
            del user, password
            open_leads(page)
            cols_a = set_columns(page, [], PASS_A_TICK, SAVED_COLUMNS + PASS_A_TICK, swap=(REPLY_INSTEAD_OF, REPLY_COLUMN))
            sort_newest_first(page)
            if backfill:
                size_changed = True
                set_page_size(page, BACKFILL_PAGE_SIZE)
            ids = LeadIds(lambda keys: call_receiver(url, secret, {"action": "ids", "keys": keys}).get("ids") or {},
                          max_opens, started - NEW_LEAD_WINDOW)
            rows_a, pages_a, done_a = read_pass(page, cols_a, since, max_pages, ids)
            waiting = ids.pending

            back_to_saved_view(page)
            cols_b = [c for c in SAVED_COLUMNS if c not in PASS_B_UNTICK] + PASS_B_TICK
            cols_b = set_columns(page, PASS_B_UNTICK, PASS_B_TICK, cols_b, swap=(CALL_INSTEAD_OF, CALL_COLUMN))
            sort_newest_first(page)
            if backfill:
                set_page_size(page, BACKFILL_PAGE_SIZE)
            rows_b, pages_b, done_b = read_pass(page, cols_b, since, max_pages)
            cols_c, rows_c = read_arrivals(page, ids, started - NEW_LEAD_WINDOW, report) if max_opens and not ids.receiver_too_old else ([], [])
        finally:
            if size_changed:  # put TeleCRM's page size back to 20, unless the page is a stop page
                try:
                    check_page(page)
                    set_page_size(page, NORMAL_PAGE_SIZE)
                    RUN_NOTES["page_size_back_to_20"] = True
                except Exception:
                    RUN_NOTES["page_size_back_to_20"] = False
            context.close()
            browser.close()

    records = collect(rows_a, rows_b, cols_a, cols_b, ids.found)
    newest = max((parse_when_iso(r.get("Last Activity On")) for r in records.values() if r.get("Last Activity On")),
                 default=None)
    # The leads of the look at the arrivals come on top. They do not move the watermark: opening them gave them a Last
    # Activity, so the next run reads them completely.
    records = {**collect(rows_c, [], cols_c, [], ids.found), **records}
    rows = [{"lead_key": k, **{col: v for col, v in r.items() if col not in ZENRAD_ONLY}} for k, r in records.items()]
    # If a pass hit the page limit, keep the old watermark so the next run catches up instead of skipping leads.
    # The first run has no old watermark: it starts from what it read (older leads are not backfilled).
    # Leads still waiting for their ID are read again next run: keep the watermark until none are left.
    moved = bool(newest and not waiting and ((done_a and done_b) or not mark or redo_hours) and not backfill)
    if moved and mark and newest < mark:
        moved = False  # never move the watermark backwards
    watermark = newest.isoformat() if moved else (mark.isoformat() if mark else None)
    result: dict = {"added": 0, "updated": 0}
    for i in range(0, max(len(rows), 1), UPSERT_CHUNK):  # big backfills go in parts the receiver can take
        part = call_receiver(url, secret, {"action": "upsert", "columns": CAPTURE_COLUMNS, "rows": rows[i:i + UPSERT_CHUNK],
                                           "watermark": watermark, "captured_at": started.isoformat(timespec="seconds"),
                                           "backfill": bool(backfill)})
        for k in ("added", "updated", "call_activity", "status_changes"):
            result[k] = (result.get(k) or 0) + (part.get(k) or 0)
    report.update({"pass_a": {"rows": len(rows_a), "pages": pages_a, "reached_last_run": done_a},
                   "pass_b": {"rows": len(rows_b), "pages": pages_b, "reached_last_run": done_b},
                   "leads_sent": len(rows), "added": result.get("added"), "updated": result.get("updated"),
                   "call_activity_rows": result.get("call_activity"), "status_log_rows": result.get("status_changes"),
                   "watermark_moved": moved, "whatsapp_times_read": REPLY_COLUMN in cols_a, "last_call_read": CALL_COLUMN in cols_b,
                   "lead_ids": {"already_known": ids.known, "opened": ids.opened, "new_found": len(ids.found),
                                "waiting": ids.pending, "stopped_opening": ids.broken,
                                "older_without_id_left_alone": ids.skipped_old, "uploaded_left_for_the_export": ids.uploaded,
                                "viewing_changed_last_activity": ids.side_effect,
                                "sheet_receiver_needs_update": ids.receiver_too_old}})
    if not backfill:
        report["zenrad"] = feed_zenrad(url, secret, records)
    return report


def parse_when_iso(value) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def main() -> int:
    secrets = [os.environ.get(k) for k in ("TELECRM_USER", "TELECRM_PASS", "SHEET_SECRET", "SHEET_WEBHOOK_URL",
                                           "ZENRAD_KEY", "ZENRAD_URL", "ZENRAD_SITE_KEY", "ZENRAD_SITE")]
    try:
        report, code = {"result": "done", **run()}, 0
        report.update(RUN_NOTES)
    except Stop as e:
        report, code = {"result": "stopped", "reason": str(e), **RUN_NOTES}, 1
        if not str(e).startswith(TRANSIENT):  # needs a person: tell the workflow to switch the schedule off
            flag = "sheet_error" if str(e) == SHEET_ERROR else "pause"  # sheet_error: only when it goes on
            if flag == "pause":
                report["schedule_switched_off"] = True
            out = os.environ.get("GITHUB_OUTPUT")
            if out:
                with open(out, "a", encoding="utf-8") as fh:
                    fh.write(flag + "=true\n")
    except Exception as e:  # Playwright messages can quote page content, so keep only the error type
        report, code = {"result": "error", "type": type(e).__name__, **RUN_NOTES}, 1
    text = json.dumps(report, indent=2)
    for s in secrets:
        if s and len(s) >= 3:
            text = text.replace(s, "[redacted]")
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("# TeleCRM capture\n\nCounts only; no lead details are shown.\n\n```json\n" + text + "\n```\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
