"""Offline checks only: synthetic reports, no TeleCRM login, network download or Sheet writes."""
import io
import json
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from http.client import HTTPResponse
from pathlib import Path
from unittest.mock import Mock, patch

from tools import telecrm_export as export
from telecrm_capture import ALLOWED_HOSTS, ORIGIN, Stop


BUCKET = "https://" + export.REPORT_HOST
REPORT = BUCKET + "/folder/test%20file.csv?part=one%2Btwo&part=three"
CSV = b"Category,Count\r\nExample,2\r\n"
NOTICE = "Your Leads download (Leads download-22-12-2026 %s) is ready for download"


def response(status=200, mime="text/csv", size=len(CSV), extra=""):
    sock = Mock()
    headers = f"HTTP/1.1 {status} Test\r\nContent-Type: {mime}\r\nContent-Length: {size}\r\n{extra}\r\n"
    sock.makefile.return_value = io.BytesIO(headers.encode() + CSV)
    result = HTTPResponse(sock)
    result.begin()
    return result


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "export.csv"
        self.connect = self.enterContext(patch.object(export, "HTTPSConnection"))
        self.connection = self.connect.return_value

    def test_download_only_exception_and_original_query(self):
        self.assertEqual(ALLOWED_HOSTS, {"next.telecrm.in"})
        self.connection.getresponse.return_value = response()
        export.fetch_report(REPORT + "#ignored", self.path)
        self.connect.assert_called_once_with(export.REPORT_HOST, timeout=180)
        self.connection.request.assert_called_once_with("GET", "/folder/test%20file.csv?part=one%2Btwo&part=three")
        self.assertEqual(export.read_csv(self.path), (["Category", "Count"], [["Example", "2"]]))
        self.connection.close.assert_called_once()

    def test_filename_from_storage_metadata(self):
        self.connection.getresponse.return_value = response(
            mime="application/octet-stream", extra='Content-Disposition: attachment; filename="test.CSV"\r\n')
        export.fetch_report(BUCKET + ":443/object", self.path)
        self.assertEqual(self.path.read_bytes(), CSV)

    def test_wrong_destinations_never_start_a_get(self):
        for url in (
            ORIGIN + "/file.csv", "http://" + export.REPORT_HOST + "/file.csv", BUCKET + ":8443/file.csv",
            BUCKET + ".example.invalid/file.csv", BUCKET + "@/file.csv", BUCKET + "@example.invalid/file.csv",
            "https://user@" + export.REPORT_HOST + "/file.csv", "https://other.s3.ap-south-1.amazonaws.com/file.csv",
            "https://[", "file:///file.csv", BUCKET + "/?list-type=2", BUCKET + "/file.csv\r\n",
        ):
            with self.subTest(url=url), self.assertRaises(Stop):
                export.fetch_report(url, self.path)
        self.connect.assert_not_called()

    def test_refusals_and_redirects_are_final_and_do_not_expose_urls(self):
        for code in (301, 302, 307, 308, 401, 403, 429, 500):
            with self.subTest(code=code):
                self.connection.reset_mock()
                self.connection.getresponse.return_value = response(code, extra="Location: https://example.invalid/\r\n")
                with self.assertRaises(Stop) as error:
                    export.fetch_report(REPORT, self.path)
                self.connection.request.assert_called_once()
                self.assertNotIn("part=", str(error.exception))
                self.assertFalse(self.path.exists())

    def test_reject_non_csv_and_invalid_sizes(self):
        for opts in ({"mime": "text/html"}, {"mime": "application/xml"}, {"size": 0},
                     {"size": export.MAX_REPORT_BYTES + 1}, {"extra": "Content-Disposition: attachment; filename=x.zip\r\n"}):
            with self.subTest(opts=opts), self.assertRaises(Stop):
                self.connection.getresponse.return_value = response(**opts)
                export.fetch_report(REPORT, self.path)
            self.assertFalse(self.path.exists())

    def test_partial_download_stops_before_import(self):
        self.connection.getresponse.return_value = response(size=len(CSV) + 1)
        with self.assertRaisesRegex(Stop, "incomplete"):
            export.fetch_report(REPORT, self.path)


class StopScopeTests(unittest.TestCase):
    """An export problem switches off the export only; sign-in and access problems switch off the capture as well."""

    def outcome(self, **run):
        out = Path(self.enterContext(tempfile.TemporaryDirectory())) / "output"
        out.touch()
        printed = io.StringIO()
        with patch.dict("os.environ", {"GITHUB_OUTPUT": str(out), "EXPORT_WHICH": "leads"}), \
                patch.object(export, "run", **run), patch.dict(export.REPORT, {"exports": {}}, clear=True), \
                redirect_stdout(printed):
            code = export.main()
        return code, out.read_text().split(), json.loads(printed.getvalue())

    def test_export_problems_leave_the_capture_on(self):
        for reason in (export.UNEXPECTED_SOURCE, export.NOT_CSV, "more than one new download notice appeared",
                       "the reports server refused the download (HTTP 403)", "no file arrived after clicking Download File",
                       "the Actions button was not found (page changed)", "the Sheet receiver refused the request: bad rows"):
            with self.subTest(reason=reason):
                code, flags, report = self.outcome(side_effect=Stop(reason))
                self.assertEqual((code, flags, report["capture_switched_off"]), (1, ["pause=true"], False))

    def test_account_problems_switch_both_off(self):
        for reason in ("CAPTCHA or human check appeared; a person must deal with it in the browser", "login page appeared",
                       "login failed or needs another step (not retried)", "verification code requested",
                       "access denied or rate limit", "access denied or rate limit during export", "left the allowed host",
                       "robots.txt is blocked", "a stop nobody has classified yet"):
            with self.subTest(reason=reason):
                _, flags, report = self.outcome(side_effect=Stop(reason))
                self.assertEqual((flags, report["capture_switched_off"]), (["pause=true", "pause_capture=true"], True))

    def test_passing_problems_switch_nothing_off(self):
        self.assertEqual(self.outcome(side_effect=Stop("could not reach the Sheet receiver (URLError)"))[:2], (1, []))

    def test_a_skipped_export_is_not_reported_as_success(self):
        code, flags, report = self.outcome(return_value={"exports": {"leads": {"result": "skipped: not ready"}}})
        self.assertEqual((code, flags, report["result"]), (1, [], "incomplete"))
        code, _, report = self.outcome(return_value={"exports": {"leads": {"result": "copied", "rows": 1}}})
        self.assertEqual((code, report["result"]), (0, "done"))


class WrongFileTests(unittest.TestCase):
    """A file with another export's columns must never reach the Sheet."""

    HEADERS = {
        "leads": ["Status", "Name", "Created On", "Lead id"],
        "calls_sim": ["Call Start Time", "Call Type", "Duration(in sec)", "Feedback", "Caller name", "Lead id"],
        "calls_cdesk": ["Caller", "Call Type", "Duration(in sec)", "Feedback", "Action Created At", "Lead id"],
        "notes": ["User Note", "Action Created By name", "Action Created At", "Lead id"],
    }

    def test_each_header_fits_only_its_own_export(self):
        for key, must in export.MUST_HAVE.items():
            self.assertEqual([k for k, header in self.HEADERS.items() if must <= set(header)], [key])


class HistoryTests(unittest.TestCase):
    """An activity copy replaces its tab, so a file with only recent days must never get that far."""

    NOW = datetime(2026, 12, 22, 4, 0)

    def check(self, *dates, key="calls_sim"):
        header = ["Lead id", export.HISTORY_COLUMN[key]]
        return export.check_history(key, header, [["x", d] for d in dates], self.NOW)

    def test_full_history_passes(self):
        for key in export.HISTORY_COLUMN:
            self.assertEqual(self.check("21/12/2026 19:48:58", "01/05/2026 10:00:00", key=key), "2026-05-01")

    def test_recent_days_only_stop(self):
        with self.assertRaisesRegex(Stop, "only recent days") as error:
            self.check("21/12/2026 19:48:58", "15/12/2026 10:00:00")
        self.assertFalse(export.stops_capture(str(error.exception)))

    def test_unreadable_dates_stop(self):
        for dates in ((), ("Dec 21, 2026",), ("01/05/2026 10:00:00", "")):
            with self.subTest(dates=dates), self.assertRaisesRegex(Stop, "could not be read"):
                self.check(*dates)


class DateRangeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        pw = cls.enterClassContext(sync_playwright())
        cls.browser = pw.chromium.launch(executable_path=shutil.which("google-chrome"))
        cls.addClassCleanup(cls.browser.close)

    def choose(self, *choices, shown="Last 7 Days", works=True):
        context = self.browser.new_context(offline=True, service_workers="block")
        self.addCleanup(context.close)
        self.page = context.new_page()
        pick = "document.querySelector('#range').textContent=this.textContent;" if works else ""
        options = "".join(f'<li role="option" aria-label="{c}" onclick="{pick}this.parentElement.hidden=true">{c}</li>' for c in choices)
        self.page.set_content(f"""<p-select><span role="combobox">20</span></p-select>
            <p-select><span id="range" role="combobox" onclick="document.querySelector('ul').hidden=false">{shown}</span></p-select>
            <ul role="listbox" hidden>{options}</ul>""")
        with patch.object(export, "pause"), patch.object(export, "check_page"):
            export.choose_all_history(self.page)
        return self.page.locator("#range").inner_text()

    def test_all_is_chosen(self):
        self.assertEqual(self.choose("All", "Today", "Yesterday", "Last 7 Days", "Custom"), "All")

    def test_already_all_is_left_alone(self):
        self.assertEqual(self.choose("All", "Today", shown="All"), "All")
        self.assertTrue(self.page.locator("ul").is_hidden())

    def test_anything_unexpected_stops_the_export_only(self):
        for opts in ({"choices": ("Today", "Allowed")}, {"choices": ("All", "Today"), "works": False},
                     {"choices": ("All",), "shown": "Last 30 Days"}):
            with self.subTest(**opts), self.assertRaises(Stop) as error:
                self.choose(*opts.pop("choices"), **opts)
            self.assertIn("the export date range", str(error.exception))
            self.assertFalse(export.stops_capture(str(error.exception)))


class ReadyNoticeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        pw = cls.enterClassContext(sync_playwright())
        cls.browser = pw.chromium.launch(executable_path=shutil.which("google-chrome"))
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        from playwright.sync_api import Route
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "export.csv"
        self.fetch = self.enterContext(patch.object(export, "fetch_report", wraps=export.fetch_report))
        self.enterContext(patch.object(export, "HTTPSConnection")).return_value.getresponse.return_value = response()
        self.route_fetch = self.enterContext(patch.object(Route, "fetch"))
        self.enterContext(patch.object(export, "DOWNLOAD_WAIT_MS", 3000))
        context = self.browser.new_context(offline=True, service_workers="block")
        self.addCleanup(context.close)
        context.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<body></body>"))
        self.page = context.new_page()
        self.page.goto(ORIGIN + "/fixture")

    def click(self, html):
        self.page.set_content(html)
        export.save_ready_file(self.page, self.page.get_by_text("Download File"), str(self.path))

    def test_new_notice_above_existing_link(self):
        self.page.set_content(f"""
            <button onclick="document.querySelector('section').hidden=false">Download</button>
            <section hidden><p>{NOTICE % "03:31"}</p><a href="{REPORT}">Download File</a></section>
            <section><p>{NOTICE % "03:25"}</p><a href="{BUCKET}/older.csv">Download File</a></section>
        """)
        with patch.object(self.page, "wait_for_timeout"):
            path = export.download(self.page, str(self.path.parent), "Leads")
        self.fetch.assert_called_once_with(REPORT, str(self.path))
        self.assertEqual(export.read_csv(path), (["Category", "Count"], [["Example", "2"]]))

    def test_redrawn_old_notice_is_not_a_second_file(self):
        old = BUCKET + "/older.csv"
        self.page.set_content(f"""
            <button onclick="document.querySelector('#old').remove();
              this.insertAdjacentHTML('afterend', '<div><p>{NOTICE % "03:25"}</p><a href=&quot;{old}&quot;>Download File</a></div><div><p>{NOTICE % "03:31"}</p><a href=&quot;{REPORT}&quot;>Download File</a></div>')">Download</button>
            <a id="old" href="{old}">Download File</a>
        """)
        with patch.object(self.page, "wait_for_timeout"):
            export.download(self.page, str(self.path.parent), "Leads")
        self.fetch.assert_called_once_with(REPORT, str(self.path))

    def test_csv_is_chosen_when_another_file_type_is_also_ready(self):
        self.page.set_content(f"""
            <button onclick="document.querySelector('section').hidden=false">Download</button>
            <section hidden><div><p>{NOTICE % "03:31"}</p><a href="{REPORT}">Download File</a></div>
            <div><p>{NOTICE % "03:31"}</p><a href="{BUCKET}/sheet.xlsx">Download File</a></div></section>
        """)
        with patch.object(self.page, "wait_for_timeout"):
            export.download(self.page, str(self.path.parent), "Leads")
        self.fetch.assert_called_once_with(REPORT, str(self.path))

    def test_ambiguous_notices_do_not_download_anything(self):
        self.page.set_content(f"""
            <button onclick="document.querySelector('section').hidden=false">Download</button>
            <section hidden><a href="{REPORT}">Download File</a><a href="{BUCKET}/other.csv">Download File</a></section>
        """)
        with patch.object(self.page, "wait_for_timeout"), self.assertRaisesRegex(Stop, "more than one"):
            export.download(self.page, str(self.path.parent), "Leads")
        self.fetch.assert_not_called()

    def stacked(self, *notices):
        """Ready notices drawn on the same spot, as TeleCRM does; the last one is in front."""
        cards = "".join(f'''<div style="position:fixed;left:20px;bottom:20px;background:#fff"><p>{text}</p>
            <button onclick="window.open('{url}')"><span>Download File</span></button></div>''' for text, url in notices)
        self.page.set_content(f"""<button onclick="document.querySelector('section').hidden=false">Download</button>
            <section hidden>{cards}</section>""")
        wait = self.page.wait_for_timeout
        with patch.object(self.page, "wait_for_timeout", side_effect=lambda ms: wait(min(ms, 100))):
            return export.download(self.page, str(self.path.parent), "Report")

    def test_copies_of_one_notice_download_once(self):
        text = (NOTICE % "03:31").replace("Leads", "Report")
        self.stacked((text, REPORT), (text, REPORT), (text, REPORT))
        self.fetch.assert_called_once_with(REPORT, str(self.path))

    def test_stacked_notices_for_different_files_stop(self):
        text = (NOTICE % "03:31").replace("Leads", "Report")
        with self.assertRaisesRegex(Stop, "more than one"):
            self.stacked((text, REPORT), (text.replace("03:31", "03:32"), BUCKET + "/other.csv"))
        self.fetch.assert_not_called()

    def test_notice_for_another_kind_of_export_stops(self):
        with self.assertRaisesRegex(Stop, "does not name a Report"):
            self.stacked((NOTICE % "03:31", REPORT))
        self.fetch.assert_not_called()

    def test_direct_link(self):
        self.click(f'<a href="{REPORT}" target="_blank"><span>Download File</span></a>')
        self.fetch.assert_called_once_with(REPORT, str(self.path))
        self.route_fetch.assert_not_called()

    def test_unapproved_link_is_not_clicked(self):
        with self.assertRaisesRegex(Stop, "unapproved"):
            self.click('<a href="https://example.invalid/file.csv">Download File</a>')
        self.fetch.assert_not_called()
        self.route_fetch.assert_not_called()

    def test_popup_link(self):
        self.click(f"""<button onclick="window.open('{REPORT}')">Download File</button>""")
        self.fetch.assert_called_once_with(REPORT, str(self.path))
        self.route_fetch.assert_not_called()

    def test_same_site_redirect_is_checked_before_following(self):
        self.route_fetch.return_value = Mock(status=302, headers={"location": REPORT})
        self.click('<a href="/report">Download File</a>')
        self.assertEqual(self.route_fetch.call_args.kwargs["max_redirects"], 0)
        self.fetch.assert_called_once_with(REPORT, str(self.path))

    def test_unapproved_redirect(self):
        self.route_fetch.return_value = Mock(status=302, headers={"location": "https://example.invalid/file.csv"})
        with self.assertRaises(Stop):
            self.click('<a href="/report">Download File</a>')
        self.fetch.assert_not_called()

    def test_non_get_to_storage_is_blocked(self):
        with self.assertRaises(Stop):
            self.click(f"""<button onclick="fetch('{REPORT}', {{method:'POST'}})">Download File</button>""")
        self.fetch.assert_not_called()
        self.route_fetch.assert_not_called()

    def test_in_page_download_still_works(self):
        self.click('<a download="sample.csv" href="data:text/csv,Category%2CCount%0AExample%2C2">Download File</a>')
        self.assertEqual(self.path.read_bytes(), b"Category,Count\nExample,2")
        self.fetch.assert_not_called()
