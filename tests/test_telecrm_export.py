"""Offline checks only: synthetic reports, no TeleCRM login, network download or Sheet writes."""
import base64
import hashlib
import io
import json
import shutil
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from datetime import datetime
from http.client import HTTPResponse
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from tools import telecrm_export as export
from telecrm_capture import ALLOWED_HOSTS, ORIGIN, Stop, lead_key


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
        code, _, report = self.outcome(return_value={"exports": {"leads": {"result": "copied"}, "past_owner": {"result": "sent"}}})
        self.assertEqual((code, report["result"]), (0, "done"))
        code, flags, report = self.outcome(return_value={"exports": {"past_owner": {"result": "not sent"}}})
        self.assertEqual((code, flags, report["result"]), (1, [], "incomplete"))


class PastTests(unittest.TestCase):
    """The past of the leads comes last. Whatever goes wrong with it, the other exports and the schedule stay as they are."""

    ENV = {"TELECRM_USER": "u", "TELECRM_PASS": "p", "SHEET_WEBHOOK_URL": "w", "SHEET_SECRET": "s"}

    after_waiting = None  # what the page shows after a click that was held up

    def go(self, which, past=None, download=None):
        def fetch(page, tmpdir, word):
            step = next(steps)
            if isinstance(step, Exception):
                raise step
            path = Path(tmpdir) / "export.csv"
            path.write_text("x")
            self.paths.append(path)
            return str(path)
        self.paths, steps = [], iter(download or [None] * len(which))
        done = {"result": "sent"} if past is None else past
        with patch.dict("os.environ", self.ENV), patch.dict("sys.modules", {"playwright": Mock(), "playwright.sync_api": MagicMock()}), \
                patch.dict(export.REPORT, {"exports": {}}, clear=True), patch.multiple(
                    export, check_robots=Mock(), sign_in_once=Mock(), open_leads=Mock(), reload_leads=Mock(), click_actions_item=Mock(), open_setup=Mock(),
                    choose_all_history=Mock(), pause=Mock(), download=fetch, deliver=Mock(return_value={"result": "copied"}), check_page=Mock(side_effect=self.after_waiting),
                    deliver_history=Mock(side_effect=done if isinstance(done, Exception) else None, return_value=done)):
            try:
                return {key: one["result"] for key, one in export.run(which)["exports"].items()}
            finally:
                self.assertFalse([p for p in self.paths if p.exists()])  # no file outlives its step

    def test_the_order_of_the_night(self):
        self.assertEqual(export.GROUPS["all"], ["calls_sim", "calls_cdesk", "notes", "leads", "past_status", "past_owner", "past_whatsapp"])
        self.assertEqual(self.go(["leads", *export.GROUPS["history"]]), {"leads": "copied", "past_status": "sent", "past_owner": "sent", "past_whatsapp": "sent"})

    def test_a_problem_with_its_page_or_file_stops_nothing_else(self):
        for reason in ("too many download notices", "the export date range was not found (page changed)", "the reports server refused the download (HTTP 403)"):
            with self.subTest(reason=reason):
                self.assertEqual(self.go(["leads", "past_status", "past_owner"], download=[None, Stop(reason)]), {"leads": "copied", "past_status": "skipped: " + reason})
        self.assertEqual(self.go(["leads", "past_status"], past=Stop("the export covers only recent days; the tab was not touched"))["leads"], "copied")

    def test_a_click_that_is_held_up_is_tried_once_more(self):
        late = type("TimeoutError", (Exception,), {})("names a customer")
        self.assertEqual(self.go(["leads", "past_whatsapp"], download=[late, None, None]), {"leads": "copied", "past_whatsapp": "sent"})
        self.assertEqual(self.go(["leads", "past_whatsapp"], download=[None, late, None]), {"leads": "copied", "past_whatsapp": "sent"})
        got = self.go(["calls_sim", "leads", "past_whatsapp"], download=[late, late, None, None])  # the others go on
        self.assertTrue(got.pop("calls_sim").startswith("skipped: waited too long at"))
        self.assertEqual(got, {"leads": "copied", "past_whatsapp": "sent"})
        with self.assertRaises(ValueError):  # anything else is not repeated
            self.go(["leads"], download=[ValueError("x"), None])
        with patch.object(PastTests, "after_waiting", Stop("login page appeared")), self.assertRaisesRegex(Stop, "login page"):
            self.go(["leads"], download=[late, None])

    def test_account_problems_stop_everything_as_before(self):
        for reason in ("login page appeared", "access denied or rate limit", "CAPTCHA or human check appeared; a person must deal with it in the browser"):
            with self.subTest(reason=reason), self.assertRaisesRegex(Stop, reason.split(";")[0]):
                self.go(["leads", "past_status"], download=[None, Stop(reason)])
        with self.assertRaisesRegex(Stop, "too many download notices"):  # the other exports stop as they always did
            self.go(["calls_sim", "past_status"], download=[Stop("too many download notices")])

    def test_rows_go_to_zenrad_with_their_own_names(self):
        header = WrongFileTests.HEADERS["past_owner"]
        body = [["One", "Two", "Three", "01/05/2026 10:00:05", "A" * 24], ["-", "Two", "Three", "22/12/2026 09:00:00", "b" * 24]]
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "export.csv"
        path.write_text("\n".join(",".join(r) for r in [header, *body]))
        now = datetime(2026, 12, 22, 12, 0, tzinfo=export.IST)
        with patch.object(export.zenrad_feed, "feed_history", return_value={"result": "updated", "sent": 2}) as fed:
            self.assertEqual(export.deliver_history("past_owner", path, now), {"result": "sent", "rows_in_file": 2, "file_from_day": "2026-05-01", "zenrad": {"result": "updated", "sent": 2}})
        kind, rows, _ = fed.call_args.args
        self.assertEqual((kind, rows[0]), ("owner", {"lead": "A" * 24, "at": datetime(2026, 5, 1, 10, 0, 5, tzinfo=export.IST), "who": "Three", "old_owner": "One", "new_owner": "Two"}))
        with patch.object(export.zenrad_feed, "feed_history", return_value={"result": "not updated", "reason": "x"}):
            self.assertEqual(export.deliver_history("past_owner", path, now)["result"], "not sent")
        with self.assertRaisesRegex(Stop, "does not have the columns"):
            export.deliver_history("past_status", path, now)

    def test_the_error_code_goes_along_when_the_export_has_it(self):
        header, now = WrongFileTests.HEADERS["past_whatsapp"], datetime(2026, 12, 25, 12, 0, tzinfo=export.IST)
        row = ["Outgoing WhatsApp", "-", "-", "01/05/2026 10:00:05", "hello", "Failed", "a" * 24]
        for more, code, wanted in (([], [], None), (["Error Code"], ["131049"], "131049")):
            path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "export.csv"
            path.write_text("\n".join(",".join(r) for r in ([*header, *more], [*row, *code])))
            with patch.object(export.zenrad_feed, "feed_history", return_value={"result": "updated", "sent": 1}) as fed:
                self.assertEqual(export.deliver_history("past_whatsapp", path, now)["result"], "sent")
            self.assertEqual(fed.call_args.args[1][0].get("error"), wanted)
            self.assertEqual(export.zenrad_feed.history_rows("whatsapp", fed.call_args.args[1], now)[0].get("error"), wanted)


class WrongFileTests(unittest.TestCase):
    """A file with another export's columns must never reach the Sheet."""

    HEADERS = {
        "leads": ["Status", "Name", "Created On", "Last Activity On", "Lead id"],
        "calls_sim": ["Call Start Time", "Call Type", "Duration(in sec)", "Feedback", "Caller name", "Lead id"],
        "calls_cdesk": ["Caller", "Call Type", "Duration(in sec)", "Feedback", "Action Created At", "Lead id"],
        "notes": ["User Note", "Action Created By name", "Action Created At", "Lead id"],
        "past_status": ["From status", "To status", "From Lost reason", "To Lost reason", "Action Created By name", "Action Created At", "Lead id"],
        "past_owner": ["Assigned From name", "Assigned To name", "Action Created By name", "Action Created At", "Lead id"],
        "past_whatsapp": ["WhatsApp Message Type", "Campaign Name", "Action Created By name", "Action Created At", "Template Name", "Message Status", "Lead id"],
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


class FixedSizeTests(unittest.TestCase):
    """The complete file is saved and checked first; only then may the tab keep just the recent rows."""

    NOW = datetime(2026, 12, 22, 4, 0)
    CALLS = ("Lead id,Call Start Time,Caller name\r\na,21/12/2026 10:00:00,X\r\nb,23/09/2026 00:00:01,X\r\n"
             "c,22/09/2026 23:59:59,X\r\nd,01/05/2026 10:00:00,X\r\n")

    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "export.csv"
        self.sent = []

    def deliver(self, text, key="calls_sim", archive=None):
        """Run the step after the download against a receiver that records what it is sent."""
        self.path.write_text(text, newline="")

        def receiver(url, secret, payload):
            self.sent.append(payload)
            if payload["action"] == "archive_file":
                if isinstance(archive, str):
                    raise Stop("the Sheet receiver refused the request: " + archive)
                return archive or {"ok": True, "name": "saved.zip", "bytes": len(base64.b64decode(payload["data"]))}
            return {"ok": True, "rows": payload.get("rows")}
        with patch.object(export, "call_receiver", side_effect=receiver):
            return export.deliver(key, str(self.path), "url", "secret", self.NOW)

    def actions(self):
        return [p["action"] for p in self.sent]

    def test_file_is_saved_whole_before_the_tab_is_cut_to_90_days(self):
        report = self.deliver(self.CALLS)
        self.assertEqual(self.actions(), ["archive_file", "export_begin", "export_rows", "export_commit"])
        saved = self.sent[0]
        data = base64.b64decode(saved["data"])
        self.assertEqual((saved["tab"], saved["month"], saved["rows"]), ("Calls SIM export", "2026-12", 4))
        self.assertEqual(saved["md5"], hashlib.md5(data).hexdigest())
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            self.assertEqual(z.read("Calls SIM export 2026-12.csv").decode(), self.CALLS)
        self.assertEqual([r[0] for r in self.sent[2]["rows"]], ["a", "b"])  # 90 days back is 23 Sep
        self.assertEqual((self.sent[3]["rows"], self.sent[3]["full_rows"], self.sent[3]["file"]), (2, 4, "saved.zip"))
        self.assertEqual((report["rows"], report["rows_in_file"], report["note"]), (2, 4, "last 90 days"))

    def test_a_large_export_is_saved_in_parts_that_add_up(self):
        header = "Lead id,Call Start Time,Caller name\r\n"
        lines = ['id%d,%s,"X, ""%d"""\r\n' % (n, "21/12/2026 10:00:00" if n else "01/05/2026 10:00:00", n) for n in range(2000)]
        with patch.object(export, "PART_BYTES", 4000):
            report = self.deliver(header + "".join(lines))
        saved = [p for p in self.sent if p["action"] == "archive_file"]
        self.assertGreater(len(saved), 2)
        self.assertEqual([(p["part"], p["parts"], p["rows"]) for p in saved], [(n + 1, len(saved), 2000) for n in range(len(saved))])
        rows = []
        for p in saved:
            with zipfile.ZipFile(io.BytesIO(base64.b64decode(p["data"]))) as z:
                text = z.read(z.namelist()[0]).decode("utf-8-sig")
            self.assertTrue(text.startswith(header))
            rows.append(text[len(header):])
        self.assertEqual("".join(rows), "".join(lines))
        self.assertEqual(self.actions()[len(saved)], "export_begin")  # the tab waits for the last part
        self.assertEqual(report["rows"], 1999)

    def test_nothing_is_left_out_when_no_file_can_be_saved(self):
        for answer in ("unknown action", "archive not set up: run setupArchive"):
            with self.subTest(answer=answer):
                self.sent.clear()
                report = self.deliver(self.CALLS, archive=answer)
                self.assertEqual(len(self.sent[2]["rows"]), 4)
                self.assertEqual((report["saved_file"], report["note"]), (None, "whole export, no file saved"))

    def test_a_file_that_did_not_save_correctly_leaves_the_tab_alone(self):
        for answer in ("the file arrived damaged", "far fewer rows than the last saved file: 4, was 900",
                       {"ok": True, "name": "saved.zip", "bytes": 1}, {"ok": True}):
            with self.subTest(answer=answer), self.assertRaises(Stop) as error:
                self.sent.clear()
                self.deliver(self.CALLS, archive=answer)
            self.assertEqual(self.actions(), ["archive_file"])
            self.assertFalse(export.stops_capture(str(error.exception)))

    def test_short_or_wrong_files_are_never_saved(self):
        for text in ("Lead id,Call Start Time,Caller name\r\na,21/12/2026 10:00:00,X\r\n", "Lead id,Name\r\na,X\r\n"):
            with self.subTest(text=text), self.assertRaises(Stop):
                self.deliver(text)
        self.assertEqual(self.sent, [])

    def test_leads_stay_by_activity_or_creation(self):
        header = "Lead id,Name,Status,Created On,Last Activity On\r\n"
        rows = ["active,N,S,01/05/2026,20/12/2026 09:00:00", "new,N,S,21/12/2026,", "old,N,S,01/05/2026,02/06/2026 09:00:00",
                "never,N,S,01/05/2026,"]
        self.deliver(header + "\r\n".join(rows) + "\r\n", key="leads")
        self.assertEqual([r[0] for r in self.sent[2]["rows"]], ["active", "new"])

    def test_cap_keeps_the_newest_rows_in_their_order(self):
        header = ["Lead id", "Call Start Time"]
        body = [[str(n), "%02d/12/2026 10:00:00" % (1 + n % 20)] for n in range(40)]
        with patch.dict(export.TAB_CELLS, {"calls_sim": 10}):  # five rows of two columns
            rows, capped = export.recent_rows("calls_sim", header, body, self.NOW)
        self.assertEqual(([r[0] for r in rows], capped), (["17", "18", "19", "38", "39"], True))

    def test_caps_leave_room_whatever_the_growth(self):
        total = sum(export.TAB_CELLS.values())
        self.assertLessEqual(total, 4_000_000)
        self.assertLess(total + max(export.TAB_CELLS.values()), 7_000_000)  # both copies of the largest tab at once
        tabs = {key for key, (_, _, tab) in export.EXPORTS.items() if tab}
        self.assertEqual((set(export.TAB_CELLS), set(export.RECENT_BY)), (tabs, tabs))

    def test_unreadable_dates_drop_nothing(self):
        header, good = ["Lead id", "Call Start Time"], ["a", "21/12/2026 10:00:00"]
        rows, _ = export.recent_rows("calls_sim", header, [good] * 30 + [["b", ""]], self.NOW)
        self.assertEqual(len(rows), 31)
        with self.assertRaisesRegex(Stop, "could not be read"):
            export.recent_rows("calls_sim", header, [good, ["b", "Dec 1"]], self.NOW)
        with self.assertRaisesRegex(Stop, "no rows from the last 90 days"):
            export.recent_rows("calls_sim", header, [["a", "01/05/2026 10:00:00"]], self.NOW)


class LeadIdCheckTests(unittest.TestCase):
    """The weekly check counts agreements and differences; it never writes and never stops the export."""

    HEADER = ["Name", "Lead Source", "Created On", "Lead id"]
    ROWS = [["Asha  Rao", "Facebook", "20/12/2026 18:39:41", "a" * 24], ["Ravi", "Website", "19/12/2026 09:05:07", "b" * 24],
            ["Twin", "Facebook", "18/12/2026 10:00:05", "c" * 24], ["twin", "facebook", "18/12/2026 10:00:55", "d" * 24]]

    def check(self, sheet, header=None):
        asked = []

        def receiver(url, secret, payload):
            asked.append(payload)
            if isinstance(sheet, Exception):
                raise sheet
            return {"ok": True, "ids": {k: sheet[k] for k in payload["keys"] if k in sheet}}
        with patch.object(export, "call_receiver", side_effect=receiver), patch.object(export, "ID_BATCH", 2):
            return export.check_lead_ids("url", "secret", header or self.HEADER, self.ROWS), asked

    MINUTE = lead_key("Asha Rao", "2026-12-20T18:39:00+05:30", "Facebook")   # as the capture reads the list
    SECOND = lead_key("Ravi", "2026-12-19T09:05:07+05:30", "Website")

    def test_same_ids_agree(self):
        report, asked = self.check({self.MINUTE: "a" * 24, self.SECOND: "B" * 24})
        self.assertEqual(report, {"result": "all agree", "agree": 2, "differ": 0})
        self.assertTrue(all(p["action"] == "ids" and len(p["keys"]) <= 2 for p in asked))

    def test_a_different_id_is_reported(self):
        self.assertEqual(self.check({self.MINUTE: "a" * 24, self.SECOND: "e" * 24})[0],
                         {"result": "look at the differences", "agree": 1, "differ": 1})

    def test_a_key_that_fits_two_leads_is_not_judged(self):
        twin = lead_key("Twin", "2026-12-18T10:00:00+05:30", "Facebook")
        self.assertEqual(self.check({twin: "c" * 24})[0]["result"], "nothing to compare")

    def test_a_check_that_cannot_run_does_not_stop_the_export(self):
        self.assertEqual(self.check(Stop("could not reach the Sheet receiver (URLError)"))[0]["result"], "not checked")
        self.assertEqual(self.check({}, header=["Name", "Created On", "Lead id", "Other"])[0]["result"], "not checked")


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

    def test_what_stands_in_front_is_named_without_its_text(self):
        self.page.set_content("""<button>Download</button><div class="toast Asha98765 p-2" role="alert" style="position:fixed;inset:0">Call Asha on 98765 43210. Renew your license</div>""")
        with self.assertRaises(Exception):
            export.press(self.page.get_by_role("button", name="Download"), "the Download button", 300)
        self.assertEqual(export.STEP["name"], "the Download button")
        seen = export.STEP["in_the_way"]
        self.assertIn("div.toast", seen)
        self.assertIn("license", seen)
        self.assertNotRegex(seen, r"\d|Call|on 9")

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
