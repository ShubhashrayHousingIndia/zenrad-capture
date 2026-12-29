"""Offline checks for the Sheet receiver's own errors: one passes by itself, a refused secret or a login problem never does."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tools import telecrm_export as export  # noqa: F401  (puts tools/ on the path)
import telecrm_capture as capture

URL, SECRET = "https://script.google.com/macros/s/x/exec", "s" * 30


class ReceiverTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(capture.RUN_NOTES, {}, clear=True))
        self.rest = self.enterContext(patch.object(capture.time, "sleep"))

    def ask(self, *answers, action="upsert"):
        """What the caller gets, and how often the receiver was asked. The answers are what it says, one after the other."""
        said = iter(answers)

        def opened(req, timeout):
            reply = io.BytesIO(json.dumps(next(said)).encode())
            reply.geturl = lambda: "https://script.googleusercontent.com/x"
            return reply
        with patch.object(capture.urllib.request, "urlopen", side_effect=opened) as asked:
            try:
                got = capture.call_receiver(URL, SECRET, {"action": action})
            except capture.Stop as e:
                got = str(e)
        return got, asked.call_count

    def test_an_error_of_the_script_is_asked_once_more_after_a_rest(self):
        broken, fine = {"ok": False, "error": "receiver error"}, {"ok": True, "added": 1}
        for action in ("watermark", "ids", "upsert"):
            with self.subTest(action=action):
                self.assertEqual(self.ask(broken, fine, action=action), (fine, 2))
        self.rest.assert_called_with(capture.REPEAT_AFTER_S)
        self.assertEqual(capture.RUN_NOTES, {"sheet_errors": 3})
        self.assertEqual(self.ask(broken, broken), (capture.SHEET_ERROR, 2))

    def test_everything_else_is_asked_once(self):
        for error in ("unauthorised", "column list changed", "too many rows", "SHARED_SECRET is not set (24+ characters)"):
            with self.subTest(error=error):
                self.assertEqual(self.ask({"ok": False, "error": error}), ("the Sheet receiver refused the request: " + error, 1))
        for action in ("export_begin", "export_rows", "export_commit", "archive_file"):
            with self.subTest(action=action):
                self.assertEqual(self.ask({"ok": False, "error": "receiver error"}, action=action), (capture.SHEET_ERROR, 1))
        self.rest.assert_not_called()

    def outcome(self, reason):
        out = Path(self.enterContext(tempfile.TemporaryDirectory())) / "output"
        out.touch()
        printed = io.StringIO()
        with patch.dict("os.environ", {"GITHUB_OUTPUT": str(out)}), patch.object(capture, "run", side_effect=capture.Stop(reason)), redirect_stdout(printed):
            code = capture.main()
        return code, out.read_text().split(), json.loads(printed.getvalue()).get("schedule_switched_off", False)

    def test_what_switches_the_schedule_off(self):
        self.assertEqual(self.outcome(capture.SHEET_ERROR), (1, ["sheet_error=true"], False))
        self.assertEqual(self.outcome("could not reach the Sheet receiver (URLError)"), (1, [], False))
        for reason in ("the Sheet receiver refused the request: unauthorised", "login failed or needs another step (not retried)", "access denied or rate limit",
                       "CAPTCHA or human check appeared; a person must deal with it in the browser", "a stop nobody has classified yet"):
            with self.subTest(reason=reason):
                self.assertEqual(self.outcome(reason), (1, ["pause=true"], True))


if __name__ == "__main__":
    unittest.main()
