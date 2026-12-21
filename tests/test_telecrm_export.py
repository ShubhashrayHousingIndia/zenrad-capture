"""Offline checks only: synthetic reports, no TeleCRM login, network download or Sheet writes."""
import io
import shutil
import tempfile
import unittest
from http.client import HTTPResponse
from pathlib import Path
from unittest.mock import Mock, patch

from tools import telecrm_export as export
from telecrm_capture import ALLOWED_HOSTS, ORIGIN, Stop


BUCKET = "https://" + export.REPORT_HOST
REPORT = BUCKET + "/folder/test%20file.csv?part=one%2Btwo&part=three"
CSV = b"Category,Count\r\nExample,2\r\n"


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
            <section hidden><a href="{REPORT}">Download File</a></section>
            <a href="{BUCKET}/older.csv">Download File</a>
        """)
        with patch.object(self.page, "wait_for_timeout"):
            path = export.download(self.page, str(self.path.parent))
        self.fetch.assert_called_once_with(REPORT, str(self.path))
        self.assertEqual(export.read_csv(path), (["Category", "Count"], [["Example", "2"]]))

    def test_redrawn_old_notice_is_not_a_second_file(self):
        old = BUCKET + "/older.csv"
        self.page.set_content(f"""
            <button onclick="document.querySelector('#old').remove();
              this.insertAdjacentHTML('afterend', '<a href=&quot;{old}&quot;>Download File</a><a href=&quot;{REPORT}&quot;>Download File</a>')">Download</button>
            <a id="old" href="{old}">Download File</a>
        """)
        with patch.object(self.page, "wait_for_timeout"):
            export.download(self.page, str(self.path.parent))
        self.fetch.assert_called_once_with(REPORT, str(self.path))

    def test_csv_is_chosen_when_another_file_type_is_also_ready(self):
        self.page.set_content(f"""
            <button onclick="document.querySelector('section').hidden=false">Download</button>
            <section hidden><a href="{REPORT}">Download File</a><a href="{BUCKET}/sheet.xlsx">Download File</a></section>
        """)
        with patch.object(self.page, "wait_for_timeout"):
            export.download(self.page, str(self.path.parent))
        self.fetch.assert_called_once_with(REPORT, str(self.path))

    def test_ambiguous_notices_do_not_download_anything(self):
        self.page.set_content(f"""
            <button onclick="document.querySelector('section').hidden=false">Download</button>
            <section hidden><a href="{REPORT}">Download File</a><a href="{BUCKET}/other.csv">Download File</a></section>
        """)
        with patch.object(self.page, "wait_for_timeout"), self.assertRaisesRegex(Stop, "more than one"):
            export.download(self.page, str(self.path.parent))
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
