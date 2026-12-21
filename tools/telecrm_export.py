"""Copy TeleCRM's saved exports into the owner's Google Sheet, every column as exported.

Approved by the owner on 21 Dec 2026: the saved export setups in TeleCRM (All Leads > Actions > Export Leads /
Activity Report) are downloaded as a person would, and each file is written whole, every column, to its own tab in a
separate Google Sheet through the Sheet receiver. The owner chose to keep every column, including CRM Note, in that
Sheet. Nothing from the files is written to this repository, printed or logged: the run reports counts only. The
downloaded file lives only on the temporary runner and is deleted before the run ends.

Same controls as the capture, with one download-only exception: the approved TeleCRM reports bucket.
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import sys
import tempfile
from datetime import datetime
from http.client import HTTPException, HTTPSConnection
from urllib.parse import unquote, urljoin, urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from telecrm_capture import (IST, ORIGIN, TRANSIENT, Stop, call_receiver, check_page, check_robots,  # noqa: E402
                             open_leads, pause, sign_in_once)

# (menu item, saved setup name in TeleCRM, tab in the export Sheet)
EXPORTS = {
    "leads": ("Export Leads", "Zenrad readonly", "Leads export"),
    "calls_sim": ("Activity Report", "Zenrad calls SIM", "Calls SIM export"),
    "calls_cdesk": ("Activity Report", "Zenrad calls CDesk", "Calls CallerDesk export"),
    "notes": ("Activity Report", "Zenrad user notes", "User notes export"),
}
GROUPS = {"all": list(EXPORTS), "leads": ["leads"], "activity": ["calls_sim", "calls_cdesk", "notes"]}
CHUNK_ROWS = 2000          # rows per call to the Sheet receiver
MAX_ROWS = 400_000         # refuse anything larger than this per file
DOWNLOAD_WAIT_MS = 180_000  # once "Download File" is clicked
READY_WAIT_S = 900          # TeleCRM queues the export; wait up to 15 minutes for "Download Ready"
MAX_CELL = 49_000          # Google Sheets allows 50,000 characters per cell
REPORT_HOST = "telecrm-reports.s3.ap-south-1.amazonaws.com"
IN_PAGE_FILES = ("blob:" + ORIGIN + "/", "data:")
MAX_REPORT_BYTES = 512 * 1024 * 1024
UNEXPECTED_SOURCE = "the export download used an unapproved address"
NOT_CSV = "the export is not a CSV file"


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


def click_actions_item(page, item: str) -> None:
    btn = page.locator("button, [role=button]").filter(has_text=re.compile(r"^\s*Actions\s*$"))
    vis = [i for i in range(min(btn.count(), 5)) if btn.nth(i).is_visible()]
    if not vis:
        raise Stop("the Actions button was not found (page changed)")
    btn.nth(vis[0]).click(timeout=8000)
    pause(page, 2, 3)
    entry = page.get_by_text(item, exact=True)
    ev = [i for i in range(min(entry.count(), 5)) if entry.nth(i).is_visible()]
    if not ev:
        page.keyboard.press("Escape")
        raise Stop("'%s' is not in the Actions menu (page changed)" % item)
    entry.nth(ev[0]).click(timeout=8000)
    pause(page, 4, 6)
    check_page(page)


def open_setup(page, setup: str) -> None:
    cfg = page.get_by_text(setup, exact=True)
    cv = [i for i in range(min(cfg.count(), 5)) if cfg.nth(i).is_visible()]
    if not cv:
        raise Stop("the saved export setup '%s' was not found (page changed)" % setup)
    cfg.nth(cv[0]).click(timeout=8000)
    pause(page, 5, 7)
    check_page(page)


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


def notice_key(handle) -> str:
    """A stable identity for a ready notice. A redrawn page gets new elements, so the link or its text is the identity.
    The value can be a file address, so callers must not print it."""
    try:
        return handle.evaluate("""el => {
          const a = el.closest('a[href]');
          const href = a && a.href || '';
          if (href && !href.startsWith('javascript:')) return 'link:' + href;
          const box = el.closest('[role=status], [role=alert], li') || el.parentElement;
          return 'text:' + ((box && box.innerText) || '').replace(/\\s+/g, ' ').trim().slice(0, 120);
        }""")
    except Exception:
        raise Stop("a download notice changed before it could be checked") from None


def choose_new_notice(shown, before_keys):
    new = [link for link in shown if notice_key(link) not in before_keys]
    if len(new) < 2:
        return new
    csvs = [link for link in new if notice_key(link).split("?", 1)[0].lower().endswith(".csv")]
    if len(csvs) == 1:  # one ready CSV beside another file type, such as a spreadsheet
        return csvs
    raise Stop("more than one new download notice appeared")


def download(page, tmpdir: str) -> str:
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
    btn.nth(vis[0]).click(timeout=10000)
    for _ in range(READY_WAIT_S // 10):
        page.wait_for_timeout(10000)
        check_page(page)
        shown = ready.element_handles()
        if len(shown) > 10:
            raise Stop("too many download notices")
        new = choose_new_notice(shown, before_keys)
        if new:
            path = os.path.join(tmpdir, "export.csv")
            save_ready_file(page, new[0], path)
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


def send(url: str, secret: str, tab: str, header: list[str], body: list[list[str]], exported_at: str) -> dict:
    call_receiver(url, secret, {"action": "export_begin", "tab": tab, "header": header})
    for i in range(0, len(body), CHUNK_ROWS):
        call_receiver(url, secret, {"action": "export_rows", "tab": tab, "start": i, "rows": body[i:i + CHUNK_ROWS]})
    return call_receiver(url, secret, {"action": "export_commit", "tab": tab, "rows": len(body),
                                       "columns": len(header), "exported_at": exported_at})


def run(which: list[str]) -> dict:
    from playwright.sync_api import sync_playwright

    user, password = os.environ.get("TELECRM_USER", ""), os.environ.get("TELECRM_PASS", "")
    url, secret = os.environ.get("SHEET_WEBHOOK_URL", ""), os.environ.get("SHEET_SECRET", "")
    if not (user and password and url and secret):
        raise Stop("TELECRM_USER, TELECRM_PASS, SHEET_WEBHOOK_URL and SHEET_SECRET must all be set")
    check_robots()
    report: dict = {"exports": {}}
    with tempfile.TemporaryDirectory() as tmpdir, sync_playwright() as pw:
        browser = pw.chromium.launch(headless=os.environ.get("CAPTURE_HEADLESS", "1") == "1")
        context = browser.new_context(viewport={"width": 1600, "height": 900}, accept_downloads=True,
                                      service_workers="block")
        page = context.new_page()
        try:
            sign_in_once(page, user, password)
            del user, password
            for key in which:
                item, setup, tab = EXPORTS[key]
                open_leads(page)
                try:
                    click_actions_item(page, item)
                    open_setup(page, setup)
                    path = download(page, tmpdir)
                except Stop as e:
                    if str(e).startswith(("no Download button", "the saved export setup", "the export is not", "the export was not ready")):
                        report["exports"][key] = {"result": "skipped: " + str(e)}  # look at it with the owner's yes
                        page.keyboard.press("Escape")
                        continue
                    raise
                try:
                    header, body = read_csv(path)
                finally:
                    os.remove(path)  # the file never outlives this step
                exported_at = datetime.now(IST).isoformat(timespec="seconds")
                res = send(url, secret, tab, header, body, exported_at)
                report["exports"][key] = {"result": "copied", "rows": len(body), "columns": len(header),
                                          "sheet_rows": res.get("rows")}
                del header, body
                page.keyboard.press("Escape")
                pause(page, 3, 5)
        finally:
            context.close()
            browser.close()
    return report


def main() -> int:
    which = GROUPS.get(os.environ.get("EXPORT_WHICH", "all").strip(), GROUPS["all"])
    secrets = [os.environ.get(k) for k in ("TELECRM_USER", "TELECRM_PASS", "SHEET_SECRET", "SHEET_WEBHOOK_URL")]
    try:
        report, code = {"result": "done", **run(which)}, 0
    except Stop as e:
        report, code = {"result": "stopped", "reason": str(e)}, 1
        if not str(e).startswith(TRANSIENT):
            report["schedule_switched_off"] = True
            out = os.environ.get("GITHUB_OUTPUT")
            if out:
                with open(out, "a", encoding="utf-8") as fh:
                    fh.write("pause=true\n")
    except Exception as e:  # Playwright messages can quote page content, so keep only the error type
        report, code = {"result": "error", "type": type(e).__name__}, 1
    text = json.dumps(report, indent=2)
    for s in secrets:
        if s and len(s) >= 3:
            text = text.replace(s, "[redacted]")
    print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
