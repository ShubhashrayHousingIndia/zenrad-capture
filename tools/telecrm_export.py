"""Copy TeleCRM's saved exports into the owner's Google Sheet, every column as exported.

Approved by the owner on 21 Dec 2026: the saved export setups in TeleCRM (All Leads > Actions > Export Leads /
Activity Report) are downloaded as a person would, and each file is written whole, every column, to its own tab in a
separate Google Sheet through the Sheet receiver. The owner chose to keep every column, including CRM Note, in that
Sheet. Nothing from the files is written to this repository, printed or logged: the run reports counts only. The
downloaded file lives only on the temporary runner and is deleted before the run ends.

Same controls as the capture: one sign-in, never retried; stops on CAPTCHA, OTP, access denied, rate limits, other
hosts and changed pages; robots.txt; bounded waits.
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
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from telecrm_capture import (ALLOWED_HOSTS, IST, TRANSIENT, Stop, call_receiver, check_page, check_robots,  # noqa: E402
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


def download(page, tmpdir: str) -> str:
    """Press Download once. TeleCRM queues the export ("Leads download in Progress ... in queue"), then shows a notice
    "Download Ready ... Download File" (seen 21 Dec 2026, after about 80 s). Wait for that new notice, within a bound,
    click its "Download File" link and save the file to the runner's temporary folder. Only same-site or in-page files."""
    btn = page.get_by_role("button", name=re.compile(r"^\s*download\s*$", re.I))
    vis = [i for i in range(min(btn.count(), 5)) if btn.nth(i).is_visible()]
    if not vis:
        # report what the panel offers instead (button labels only), so the next step can be looked at with a yes
        labels = page.evaluate("""() => [...new Set([...document.querySelectorAll('button, [role=button]')]
            .filter(e => e.getClientRects().length && !e.closest('table'))
            .map(e => (e.innerText || e.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim().slice(0, 30))
            .filter(x => x && !/\\d{3}/.test(x)))].slice(-12)""")
        raise Stop("no Download button on this export panel (buttons: %s)" % ", ".join(labels))
    ready = page.get_by_text(re.compile(r"^\s*Download File\s*$"))
    before = sum(1 for i in range(min(ready.count(), 10)) if ready.nth(i).is_visible())
    btn.nth(vis[0]).click(timeout=10000)
    link = None
    for _ in range(READY_WAIT_S // 10):
        page.wait_for_timeout(10000)
        check_page(page)
        shown = [i for i in range(min(ready.count(), 10)) if ready.nth(i).is_visible()]
        if len(shown) > before:
            link = ready.nth(shown[-1])
            break
    if link is None:
        raise Stop("the export was not ready within %d minutes" % (READY_WAIT_S // 60))
    with page.expect_download(timeout=DOWNLOAD_WAIT_MS) as info:
        link.click(timeout=10000)
    d = info.value
    host = urlsplit(d.url).hostname
    if urlsplit(d.url).scheme not in ("blob", "data") and host not in ALLOWED_HOSTS:
        d.cancel()
        raise Stop("the download came from another host (%s); nothing was read" % (host or "?"))
    name = d.suggested_filename or "export"
    if not name.lower().endswith(".csv"):
        d.cancel()
        raise Stop("the export is not a CSV file (%s); nothing was read" % name.rsplit(".", 1)[-1][:8])
    path = os.path.join(tmpdir, "export.csv")
    d.save_as(path)
    return path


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
        context = browser.new_context(viewport={"width": 1600, "height": 900}, accept_downloads=True)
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
