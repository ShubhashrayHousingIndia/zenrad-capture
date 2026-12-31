"""The nightly look at the workflows: what is opened, and what never leaves the robot. Run: python tests/test_telecrm_workflows.py"""
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))
import telecrm_workflows as w  # noqa: E402

NOW = datetime(2027, 1, 2, 21, 0, tzinfo=timezone.utc)
done = 0


def eq(name, got, want):
    global done
    assert got == want, f"{name}\n  got  {got!r}\n  want {want!r}"
    done += 1


eq("only the end of a long number", [w.plain(x) for x in ("CallerDesk 0800 000 0000", "+91-90000 00001", "BI_C4_12_12_2026", "10:00 AM - 12:00 PM", "9.09 %", "2026")], ["CallerDesk …0000", "…0001", "BI_C4_12_12_2026", "10:00 AM - 12:00 PM", "9.09 %", "2026"])
eq("no mail address", w.plain("write to a.b@c.example\n now"), "write to [mail] now")
eq("what a public log may show of a line", [w.shape(x) for x in ("Lead Status Is Lost - Budget Issues", "Interested Project Green Park View", "50 % Asha Bose", "मुझे कॉल करें 12", "secret-name_v2")], ["Lead Status Is Lost - □ □", "Interested Project □ □ View", "9 % □ □", "□ □ 9", "□ - name □ 9"])
ago = lambda text: (lambda at, who: (round((NOW - at).total_seconds() / 3600, 2) if at else None, who))(*w.saved(text, NOW))  # noqa: E731
eq("when it was saved", [ago(x) for x in ("3 hours ago by A B", "3h ago by A B", "12 minutes ago by C", "5m ago", "a day ago", "2 months ago by D E", "2mo ago", "1yr ago", "4M ago by F", "4m ago by F", "just now", "5 parrots ago", "")], [(3, "A B"), (3, "A B"), (0.2, "C"), (0.08, ""), (24, ""), (1440, "D E"), (1440, ""), (8760, ""), (2880, "F"), (0.07, "F"), (None, ""), (None, ""), (None, "")])

row = lambda name, hours, **more: {"list": "TRIGGER", "name": name, "nth": 1, "starts": ["x"], "saved": (NOW - timedelta(hours=hours)).isoformat(), **more}  # noqa: E731
known = lambda hours, **more: {"read_at": (NOW - timedelta(hours=hours)).isoformat().replace("+00:00", "Z"), "starts": ["x"], **more}  # noqa: E731
names = lambda rows, have: [r["name"] for r in w.to_open(rows, {f"TRIGGER|{k}|1": v for k, v in have.items()}, NOW)]  # noqa: E731
eq("unknown, or saved since it was read", names([row("new", 900), row("changed", 3), row("old", 48)], {"changed": known(24), "old": known(24)}), ["new", "changed", "old"])
many = [row(f"n{i}", 900) for i in range(30)]
eq("of the others only a few each night, the longest unread first", names(many, {f"n{i}": known(24 + i) for i in range(30)}), [f"n{i}" for i in range(29, 29 - w.IN_TURN, -1)])
eq("another start counts as a change", names([row("a", 900, starts=["y"])] + many, {"a": known(1), **{f"n{i}": known(24) for i in range(30)}})[0], "a")
eq("a time nobody can read opens it only in turn", names([{**row("a", 0), "saved": None}], {"a": known(1)}), ["a"])
eq("two with the same name are two", len({w.key({"list": "TRIGGER", "name": "a", "nth": n}) for n in (1, 2)}), 2)
eq("what may stop everything", [w.needs_a_person(x) for x in ("login page appeared", "CAPTCHA or human check appeared", "verification code requested", "access denied or rate limit", "the list was not read to its end (page changed)", "the preview did not open (page changed)")], [True, True, True, True, False, False])
eq("what the page may send by itself", [bool(w.WRITE_PATH.search(x)) for x in ("/api/x/published-flowcharts", "/api/x/draft-flowcharts", "/api/x/publish-flowchart", "/api/x/flowchart/update", "/api/x/deleteFlowchart", "/api/lead/search")], [False, False, True, True, True, False])
print(f"telecrm workflows: {done} passed")
