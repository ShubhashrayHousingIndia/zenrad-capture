"""The timer and its alarm (tools/run_timer.gs), with stand-ins for Google and GitHub. Needs Node; skipped without it."""
import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which("node"), "Node is not installed")
class TimerTests(unittest.TestCase):
    def test_timer_and_alarm(self):
        done = subprocess.run(["node", str(Path(__file__).with_name("run_timer.mjs"))], capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "ok"), done.stderr[-1500:])


if __name__ == "__main__":
    unittest.main()
