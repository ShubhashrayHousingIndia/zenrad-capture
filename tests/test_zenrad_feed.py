"""Offline checks for the Zenrad feed: a stand-in database, invented leads, no network."""
import io
import json
import os
import re
import unittest
import urllib.error
from datetime import datetime
from unittest.mock import patch
from urllib.parse import unquote

from tools import telecrm_export as export
import telecrm_capture as capture
import zenrad_feed as feed

URL, KEY = "https://abcdefghijabcdefghij.supabase.co", "sb_secret_" + "k" * 30
SITE, SITE_KEY = "https://preview.zenrad.pages.dev", "zf_" + "k" * 43
A, B, C = "a" * 24, "b" * 24, "c" * 24
NOW = datetime(2026, 12, 22, 2, 0, tzinfo=capture.IST)
EXACT = "2026-12-20T10:05:30+05:30"  # when the stored leads were created


class FakeZenrad:
    """Answers the few questions the feed asks, and applies imports the way import_batch does."""

    def __init__(self, leads=(), calls=(), fail=None):
        self.leads, self.calls = {x["id"]: dict(x) for x in leads}, {x["id"]: dict(x) for x in calls}
        self.asked, self.synced, self.fail = [], [], fail

    def ask(self, path, body=None, tries=2):
        self.asked.append((path.split("?")[0], body))
        if self.fail and path.startswith(self.fail[0]):
            raise feed.FeedError(self.fail[1])
        query = unquote(path)
        if path.startswith(("sync_state", "rule_config")):
            return [{"id": 1}]
        if path.startswith("leads?select=project"):
            return [{"project": x["project"]} for x in self.leads.values() if "," not in (x.get("project") or ",")]
        if path.startswith("leads?select=id,name,source,created_at&or="):
            spans = re.findall(r"gte\.([^,]+),created_at\.lt\.([^)]+)\)", query)
            last, most = re.search(r"&id=gt\.(\w+)&order=id&limit=(\d+)", query).groups()
            fit = [x for x in self.leads.values() if x["id"] > last and any(a <= feed.stamp(feed.when(x["created_at"])) < b for a, b in spans)]
            return sorted(fit, key=lambda x: x["id"])[:int(most)]
        if path.startswith("leads"):
            ids = re.search(r"in\.\((.*)\)", query).group(1).split(",")
            return [{**{k: v for k, v in self.leads[i].items() if k != "assignee"},
                     "assignees": {"name": self.leads[i].get("assignee")}} for i in ids if i in self.leads]
        if path.startswith("calls?select=call_time"):
            return [{"call_time": max(c["call_time"] for c in self.calls.values())}] if self.calls else []
        if path.startswith("calls"):
            since, last = re.search(r"gte\.([^&]+)&id=gt\.([^&]+)&", query).groups()
            return [c for i, c in sorted(self.calls.items()) if i > last and c["call_time"] >= since][:feed.PAGE]
        if path == "rpc/import_batch":
            for new, table in ((body["p_leads"], self.leads), (body["p_calls"], self.calls)):
                for row in new:
                    table.setdefault(row["id"], {"id": row["id"]}).update(row)
            return {"leads_changed": len(body["p_leads"]), "calls_changed": len(body["p_calls"])}
        if path == "rpc/mark_first_call_seen":
            return len(body["p_marks"])
        self.synced.append(body)

    def sent(self, table):
        return [row for path, body in self.asked if path == "rpc/import_batch" for row in body[table]]


class FakeSite(FakeZenrad):
    """Zenrad's own server on Cloudflare: the same data, asked for in its own way."""
    teams = {"sent": 0}

    def ask(self, path, body=None, tries=2):
        self.asked.append((path, body))
        if path == "check":
            return {"zenrad": 1}
        if path == "leads":
            return [self.leads[i] for i in body["ids"] if i in self.leads]
        if path == "created-in":
            return [x for x in self.leads.values() if feed.stamp(feed.when(x["created_at"]))[:16] in body["minutes"]]
        if path == "projects":
            return [x["project"] for x in self.leads.values()]
        if path == "newest-call":
            return {"at": max((c["call_time"] for c in self.calls.values()), default=None)}
        if path == "calls":
            return [c for i, c in sorted(self.calls.items()) if i > body["after"] and c["call_time"] >= body["since"]][:2]
        if path == "import":
            for new, table in ((body["leads"], self.leads), (body["calls"], self.calls)):
                for row in new:
                    table.setdefault(row["id"], {"id": row["id"]}).update(row)
            return {"leads_changed": len(body["leads"]), "calls_changed": len(body["calls"])}
        if path == "first-calls":
            return {"changed": len(body["marks"])}
        if path == "whatsapp":
            if self.fail and self.fail[0] == path:
                raise feed.FeedError(self.fail[1])
            return {"changed": sum(len(s["ids"]) for s in body["sends"])}
        if path == "teams":
            if isinstance(self.teams, feed.FeedError):
                raise self.teams
            return self.teams
        self.synced.append(body)

    def sent(self, table):
        return [row for path, body in self.asked if path == "import" for row in body[table]]


class FeedCase(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"ZENRAD_URL": URL, "ZENRAD_KEY": KEY}))

    def db(self, **kw):
        fake = FakeZenrad(**kw)
        self.enterContext(patch.object(feed.Zenrad, "ask", side_effect=fake.ask))
        return fake


def lead(lead_id, **kw):
    return {"id": lead_id, "name": "Asha Rao", "source": "Website", "project": "P1", "assignee": "Agent One",
            "created_at": "2026-12-20T10:05:00+05:30", "status": "Fresh", **kw}


def stored(lead_id, **kw):
    return {**lead(lead_id), "created_at": "2026-12-20T04:35:30.5+00:00", "lost_reason": None, "status_changed_at": None,
            "first_call_at": None, **kw}


class LeadTests(FeedCase):
    def test_new_lead_goes_whole_and_without_contact_details(self):
        db = self.db()
        report = feed.feed_leads("t", [lead(A, name="Asha 98765 43210 a@b.in", first_call="2026-12-20T10:30:00+05:30")],
                                 capture.clean_name)
        self.assertEqual(db.sent("p_leads"), [{"id": A, "name": "Asha", "source": "Website", "project": "P1",
                                               "assignee": "Agent One", "created_at": "2026-12-20T04:35:00Z", "status": "Fresh"}])
        self.assertIn(("rpc/mark_first_call_seen", {"p_marks": [{"id": A, "at": "2026-12-20T05:00:00Z"}]}), db.asked)
        self.assertEqual((report["result"], report["leads_new_to_zenrad"], report["first_calls_marked"]), ("updated", 1, 1))
        self.assertEqual((db.synced[0]["p_ok"], db.synced[0]["p_leads"]), (True, 2))

    def test_known_lead_sends_only_what_differs(self):
        db = self.db(leads=[stored(A), stored(B, name=None)])
        feed.feed_leads("t", [lead(A, status="Lost", project="--"), lead(B)], capture.clean_name)
        self.assertEqual(db.sent("p_leads"), [{"id": A, "status": "Lost", "created_at": "2026-12-20T04:35:00Z"},
                                              {"id": B, "name": "Asha Rao", "created_at": "2026-12-20T04:35:00Z"}])

    def test_only_an_export_corrects_a_known_creation_time(self):
        have, row = {A: stored(A)}, lead(A, created_at="2026-12-20T10:05:44+05:30")
        self.assertEqual(feed.lead_changes([row], have, capture.clean_name), [{"id": A, "created_at": "2026-12-20T04:35:44Z"}])
        self.assertEqual(feed.lead_changes([row], have, capture.clean_name, from_list=True), [])

    def test_list_wording_is_put_the_way_the_exports_have_it(self):
        self.assertEqual([feed.person(x) for x in ("AB Asha Bose", "AH Asha", "AR Asha Devi Rao", "Asha Bose", "AB Ravi Das",
                                                   "AB", "", None)],
                         ["Asha Bose", "Asha", "Asha Devi Rao", "Asha Bose", "AB Ravi Das", "AB", "", ""])
        names = {"Park One", "Park One Hill", "Lake XYZ"}
        self.assertEqual([feed.split_projects(x, names) for x in ("Park One Hill", "Lake XYZPark One", "Park OneNew Place",
                                                                  "New McPlace", "Park One HillLake XYZPark One")],
                         [["Park One Hill"], ["Lake XYZ", "Park One"], ["Park One", "New Place"], ["New McPlace"],
                          ["Park One Hill", "Lake XYZ", "Park One"]])

    def test_leads_from_the_list_that_did_not_change_send_nothing(self):
        db = self.db(leads=[stored(A, assignee="Asha Bose", status="Lost", lost_reason="Lost to competitor", project="P Two,P One"),
                            stored(B, project="P One")])
        rows = [lead(A, assignee="AB Asha Bose", status="Lost Lost to competitor", project="P OneP Two"), lead(B, project="P One")]
        report = feed.feed_leads("t", rows, capture.clean_name, from_list=True)
        self.assertEqual((report["result"], db.sent("p_leads")), ("updated", []))
        rows = [lead(A, assignee="AR Asha Rao", status="Follow-up", project="P One"),
                lead(B, assignee="AB Asha Bose", status="Lost No budget", project="P OneP Two"), lead(C, status="Lost", project="")]
        feed.feed_leads("t", rows, capture.clean_name, from_list=True)
        self.assertEqual(db.sent("p_leads")[:2], [
            {"id": A, "assignee": "Asha Rao", "status": "Follow-up", "project": "P One"},
            {"id": B, "assignee": "Asha Bose", "status": "Lost", "lost_reason": "No budget", "project": "P One,P Two"}])

    def test_nothing_changed_sends_nothing_but_still_counts_as_a_sync(self):
        db = self.db(leads=[stored(A)])
        report = feed.feed_leads("t", [lead(A, created_at=EXACT)], capture.clean_name)
        self.assertEqual((db.sent("p_leads"), report["leads_changed"]), ([], 0))
        self.assertEqual((db.synced[0]["p_ok"], db.synced[0]["p_leads"]), (True, 0))

    def test_empty_values_and_placeholders_never_replace_anything(self):
        db = self.db(leads=[stored(A, lost_reason="Budget")])
        blanks = {k: "-" for k in ("source", "project", "assignee", "status", "lost_reason")}
        feed.feed_leads("t", [{**lead(A, name="_", created_at=EXACT), **blanks}], capture.clean_name)
        self.assertEqual(db.sent("p_leads"), [])

    def test_lead_without_an_id_is_counted_not_sent(self):
        db = self.db()
        self.assertEqual(feed.feed_leads("t", [lead("")], capture.clean_name)["without_telecrm_id"], 1)
        self.assertEqual(db.sent("p_leads"), [])

    def test_lead_without_an_id_is_found_when_only_one_fits(self):
        twins = [stored(B, name="Twin"), stored(C, name="Twin")]
        db = self.db(leads=[stored(A), *twins])
        rows = [lead("", status="Lost Not Interested"), lead("", name="Twin", status="Follow-up"), lead("", name="_"),
                lead("", source="Google"), lead("", created_at="2026-12-20T10:06:00+05:30"), lead("", created_at="")]
        report = feed.feed_leads("t", rows, capture.clean_name, from_list=True)
        self.assertEqual(db.sent("p_leads"), [{"id": A, "status": "Lost", "lost_reason": "Not Interested"}])
        self.assertEqual((report["found_by_name_and_minute"], report["without_telecrm_id"]), (1, 5))
        for others in ([lead(A)], [lead("")]):  # the same lead is there under its ID, or two rows claim it
            db = self.db(leads=[stored(A)])
            self.assertEqual(feed.feed_leads("t", [lead(""), *others], capture.clean_name, from_list=True)["found_by_name_and_minute"], 0)
        self.assertEqual(feed.feed_leads("t", [lead("")], capture.clean_name)["found_by_name_and_minute"], 0)  # exports have IDs

    def test_thousands_of_leads_in_one_minute_are_all_looked_at(self):
        crowd = [stored("%024x" % k, name="Row %d" % k) for k in range(1, 2300)]
        crowd += [stored("e" * 24, name="Twin"), stored("%024x" % 5000, name="Twin"), stored("f" * 24, name="Last One")]
        db = self.db(leads=crowd)
        rows = [lead("", name="Twin", status="Lost"), lead("", name="Last One", status="Follow-up")]
        report = feed.feed_leads("t", rows, capture.clean_name, from_list=True)
        self.assertEqual(db.sent("p_leads"), [{"id": "f" * 24, "status": "Follow-up"}])  # the twins cannot be told apart
        self.assertEqual((report["found_by_name_and_minute"], report["without_telecrm_id"]), (1, 1))

    def test_a_phone_number_in_a_stored_name_is_taken_out(self):
        have = {A: stored(A, name="Asha9876543210"), B: stored(B, name="asha12345")}
        rows = [lead(A, name="Asha9876543210"), lead(B, name="asha12345")]
        self.assertEqual(feed.lead_changes(rows, have, capture.clean_name, from_list=True), [{"id": A, "name": "Asha"}])

    def test_first_call_rules(self):
        have = {A: stored(A), B: stored(B, first_call_at="2026-12-20T05:00:00+00:00")}
        marks = feed.first_call_marks([
            {"id": A, "first_call": "2026-12-20T10:05:31+05:30"},     # a second after the creation at 10:05:30
            {"id": A, "first_call": "2026-12-20T10:05:29+05:30"},     # the incoming call that created the lead
            {"id": B, "first_call": "2026-12-20T10:10:00+05:30"},     # Zenrad has a first call already
            {"id": C, "first_call": "2026-12-19T09:00:00+05:30", "created_at": "2026-12-20T10:05:00+05:30"}], have)
        self.assertEqual(marks, [{"id": A, "at": "2026-12-20T04:35:31Z"}])


def call(lead_id=A, at="2026-12-21T10:00:00+05:30", agent="Agent One", duration="42", outcome="CONNECTED"):
    return {"lead_id": lead_id, "call_time": at, "agent": agent, "duration": duration, "outcome": outcome,
            "direction": "Outgoing Call"}


def known(row, **kw):
    c = {"lead_id": row["lead_id"], "call_time": feed.stamp(feed.when(row["call_time"])), "agent": feed.blank(row["agent"])}
    return {"id": feed.call_id(c), "call_time": c["call_time"], "duration_seconds": 42, "outcome": "CONNECTED", **kw}


class CallTests(FeedCase):
    def feed(self, rows, **kw):
        db = self.db(**kw)
        return feed.feed_calls("t", rows, NOW), db.sent("p_calls"), db

    def test_new_call_gets_the_id_the_upload_page_would_give(self):
        _, sent, _ = self.feed([call(outcome="-", duration="-")])
        self.assertEqual(sent, [{"id": "auto|%s|2026-12-21T04:30:00.000Z|agent one" % A, "lead_id": A, "agent": "Agent One",
                                 "call_time": "2026-12-21T04:30:00Z", "direction": "Outgoing Call", "duration_seconds": "0"}])

    def test_known_calls_are_not_sent_again(self):
        report, sent, _ = self.feed([call(), call()], calls=[known(call())])
        self.assertEqual((sent, report["new"], report["changed"]), ([], 0, 0))

    def test_renamed_agent_does_not_double_a_call(self):
        report, sent, _ = self.feed([call(agent="Agent One Senior")], calls=[known(call())])
        self.assertEqual((sent, report["new"]), ([], 0))

    def test_feedback_added_later_updates_the_same_call(self):
        report, sent, _ = self.feed([call(agent="Agent One Senior")], calls=[known(call(), outcome=None)])
        self.assertEqual((report["new"], report["changed"], sent[0]["id"], sent[0]["outcome"]),
                         (0, 1, known(call())["id"], "CONNECTED"))

    def test_call_moved_to_a_merged_lead_is_not_doubled(self):
        report, sent, _ = self.feed([call(lead_id=B)], calls=[known(call())])
        self.assertEqual((sent, report["under_another_lead"]), ([], 1))

    def test_catches_up_after_a_gap_but_not_without_limit(self):
        rows = [call(at="2026-11-20T10:00:00+05:30"), call(at="2026-06-01T10:00:00+05:30")]
        report, sent, _ = self.feed(rows, calls=[known(call(at="2026-11-19T10:00:00+05:30"))])
        self.assertEqual((len(sent), report["compared"]), (1, 1))

    def test_pages_through_many_known_calls(self):
        rows = [call(at="2026-12-21T10:%02d:%02d+05:30" % (n // 60, n % 60)) for n in range(25)]
        with patch.object(feed, "PAGE", 10):
            self.assertEqual(self.feed(rows, calls=[known(r) for r in rows])[1], [])


class SafetyTests(FeedCase):
    def test_not_set_up_does_nothing(self):
        with patch.dict(os.environ, {"ZENRAD_KEY": ""}):
            self.assertEqual(feed.feed_leads("t", [lead(A)], capture.clean_name), {"result": "not set up"})

    def test_a_failure_is_reported_and_never_raised(self):
        db = self.db(fail=("rpc/import_batch", "Zenrad answered HTTP 500"))
        report = feed.feed_leads("t", [lead(A)], capture.clean_name)
        self.assertEqual(report, {"result": "not updated", "reason": "Zenrad answered HTTP 500"})
        self.assertEqual((db.synced[0]["p_ok"], db.synced[0]["p_error"]), (False, "Zenrad answered HTTP 500"))

    def test_both_databases_get_the_same_and_do_not_disturb_each_other(self):
        old, new = FakeZenrad(leads=[stored(A)]), FakeSite(leads=[stored(A), stored(B, name="Only here")], calls=[known(call())])
        rows = [lead(A, status="Lost Not Interested", assignee="AB Asha Bose", first_call="2026-12-20T10:30:00+05:30"), lead("", name="Only here", status="Follow-up")]
        with patch.dict(os.environ, {"ZENRAD_SITE": SITE, "ZENRAD_SITE_KEY": SITE_KEY}), \
                patch.object(feed.Zenrad, "ask", autospec=True, side_effect=lambda z, path, body=None, tries=2: (new if isinstance(z, feed.OnCloudflare) else old).ask(path, body)):
            report = feed.feed_leads("t", rows, capture.clean_name, from_list=True)
            calls = feed.feed_calls("t", [call(), call(at="2026-12-21T11:00:00+05:30")], NOW)
            self.assertEqual([(r["result"], r["new"]) for r in (calls["supabase"], calls["cloudflare"])], [("updated", 2), ("updated", 1)])
            old.fail = ("sync_state", "Zenrad answered HTTP 503")
            again = feed.feed_leads("t", rows, capture.clean_name, from_list=True)
        change = {"id": A, "assignee": "Asha Bose", "status": "Lost", "lost_reason": "Not Interested"}
        self.assertEqual((old.sent("p_leads"), new.sent("leads")), ([change], [change, {"id": B, "status": "Follow-up"}]))
        self.assertEqual([(r["result"], r["first_calls_marked"], r["found_by_name_and_minute"]) for r in report.values()], [("updated", 1, 0), ("updated", 1, 1)])
        self.assertIn(("first-calls", {"marks": [{"id": A, "at": "2026-12-20T05:00:00Z"}]}), new.asked)
        self.assertEqual((again["supabase"], again["cloudflare"]["result"], again["cloudflare"]["leads_changed"]),
                         ({"result": "not updated", "reason": "Zenrad answered HTTP 503"}, "updated", 1))
        self.assertEqual([(s["ok"], s["adapter"]) for s in new.synced], [(True, "t")] * 3)

    def test_messages_go_after_the_update_and_never_fail_it(self):
        for answer, told in (({"sent": 0}, {}), ({"sent": 3}, {"messages": 3}), (None, {"messages": "unexpected answer"}), ({}, {"messages": "unexpected answer"}),
                             (feed.FeedError("Zenrad answered HTTP 502"), {"messages": "Zenrad answered HTTP 502"})):
            site = FakeSite(leads=[stored(A)])
            site.teams = answer
            with self.subTest(answer=answer), patch.dict(os.environ, {"ZENRAD_URL": "", "ZENRAD_SITE": SITE, "ZENRAD_SITE_KEY": SITE_KEY}), \
                    patch.object(feed.OnCloudflare, "ask", side_effect=site.ask):
                report = feed.feed_leads("t", [lead(A, status="Follow-up")], capture.clean_name)
                self.assertEqual((report["result"], {k: v for k, v in report.items() if k == "messages"}), ("updated", told))
                self.assertEqual([path for path, _ in site.asked][-2:], ["sync", "teams"])
                self.assertEqual([s["ok"] for s in site.synced], [True])

    def test_no_messages_after_a_failed_update(self):
        site = FakeSite(leads=[stored(A)])
        with patch.dict(os.environ, {"ZENRAD_URL": "", "ZENRAD_SITE": SITE, "ZENRAD_SITE_KEY": SITE_KEY}), patch.object(feed.OnCloudflare, "ask", side_effect=site.ask), \
                patch.object(feed.OnCloudflare, "put", side_effect=feed.FeedError("Zenrad answered HTTP 500")):
            self.assertEqual(feed.feed_leads("t", [lead(A, status="Follow-up")], capture.clean_name)["result"], "not updated")
        self.assertNotIn("teams", [path for path, _ in site.asked])
        self.assertEqual([s["ok"] for s in site.synced], [False])

    def test_a_message_is_asked_for_once_only(self):
        site, seen = self.answers(503, zenrad=feed.OnCloudflare(SITE, SITE_KEY))
        self.assertEqual((site.messages(), len(seen)), ({"messages": "Zenrad answered HTTP 503"}, 1))

    def test_only_our_own_kind_of_site_and_key_is_accepted(self):
        for url, key in ((SITE.replace("https", "http"), SITE_KEY), ("https://zenrad.pages.dev.evil.example", SITE_KEY), (SITE + "/x", SITE_KEY),
                         ("https://evil.example", SITE_KEY), (SITE, KEY), (SITE, "zf_short")):
            with self.subTest(url=url), self.assertRaises(feed.FeedError):
                feed.OnCloudflare(url, key)
        site, seen = self.answers({"zenrad": 1}, zenrad=feed.OnCloudflare(SITE, SITE_KEY))
        site.check()
        self.assertEqual((seen[0].full_url, seen[0].get_method(), seen[0].get_header("Authorization"), seen[0].get_header("Apikey"), seen[0].get_header("User-agent")),
                         (SITE + "/api/feed/check", "POST", "Bearer " + SITE_KEY, None, "zenrad-feed"))
        with self.assertRaisesRegex(feed.FeedError, "not Zenrad"):
            self.answers({"hello": 1}, zenrad=feed.OnCloudflare(SITE, SITE_KEY))[0].check()

    def test_another_database_is_refused_before_anything_is_sent(self):
        db = self.db(fail=("sync_state", "Zenrad answered HTTP 404"))
        self.assertEqual(feed.feed_leads("t", [lead(A)], capture.clean_name)["reason"], "this database is not Zenrad")
        self.assertEqual([p for p, _ in db.asked], ["sync_state"])

    def test_only_a_supabase_address_is_accepted(self):
        for url in ("http://abcdefghijabcdefghij.supabase.co", URL + ".evil.example", "https://evil.example", URL + "/x", ""):
            with self.subTest(url=url), self.assertRaises(feed.FeedError):
                feed.Zenrad(url, KEY)

    def answers(self, *replies, key=KEY, zenrad=None):
        zenrad, seen = zenrad or feed.Zenrad(URL, key), []

        def opened(req, timeout):
            seen.append(req)
            reply = replies[min(len(seen), len(replies)) - 1]
            if isinstance(reply, int):
                raise urllib.error.HTTPError(req.full_url, reply, "x", {}, io.BytesIO(b"secret details"))
            if isinstance(reply, Exception):
                raise reply
            return io.BytesIO(json.dumps(reply).encode())
        zenrad.open = opened
        return zenrad, seen

    def test_keys_travel_in_the_right_header(self):
        for key, bearer in ((KEY, None), ("eyJ" + "k" * 40, "Bearer eyJ" + "k" * 40)):
            zenrad, seen = self.answers([], key=key)
            zenrad.ask("x")
            self.assertEqual((seen[0].get_header("Apikey"), seen[0].get_header("Authorization")), (key, bearer))

    def test_retries_once_and_errors_stay_silent_about_details(self):
        zenrad, seen = self.answers(503, [{"id": 1}])
        self.assertEqual((zenrad.ask("x"), len(seen)), ([{"id": 1}], 2))
        for reply, times, text in ((401, 1, "Zenrad refused the key (HTTP 401)"), (400, 1, "Zenrad answered HTTP 400"),
                                   (500, 2, "Zenrad answered HTTP 500"), (302, 1, "Zenrad answered HTTP 302"),
                                   (OSError("https://secret"), 2, "could not reach Zenrad (OSError)")):
            zenrad, seen = self.answers(reply)
            with self.subTest(reply=reply), self.assertRaises(feed.FeedError) as error:
                zenrad.ask("x")
            self.assertEqual((str(error.exception), len(seen)), (text, times))


class DetailTests(FeedCase):
    """Lead type, campaign, follow-up and site visits: only for Zenrad on Cloudflare."""
    HAS = {"lead_type": "Hot", "rating": 4, "captures": 2, "campaign": "Camp A", "ad_set": "Set A", "ad": "Ad A",
           "follow_up_at": "2026-12-23T04:30:00.000Z", "visit_planned_at": None, "visit_done_at": None,
           "enquired_at": "2026-12-20T04:30:00.000Z", "whatsapp_in_at": None}
    SAME = {"lead_type": "Hot", "rating": "4", "captures": "2", "campaign": " Camp  A", "ad_set": "Set A", "ad": "Ad A",
            "follow_up_at": "2026-12-23T10:00:00+05:30", "visit_planned_at": "", "visit_done_at": "",
            "enquired_at": "2026-12-20T10:00:00+05:30", "whatsapp_in_at": ""}

    def changes(self, row, old):
        return feed.details({**self.SAME, **row}, None if old is None else {**self.HAS, **old}, feed.MORE_FIELDS, NOW)

    def test_only_what_differs(self):
        self.assertEqual(self.changes({}, {}), {})
        self.assertEqual(self.changes({"lead_type": "Cold", "rating": "5", "visit_done_at": "2026-12-21T12:30:00+05:30"}, {}),
                         {"lead_type": "Cold", "rating": "5", "visit_done_at": "2026-12-21T07:00:00Z"})
        self.assertEqual(self.changes({"enquired_at": "2026-12-21T10:00:00+05:30", "whatsapp_in_at": "2026-12-21T12:30:00+05:30"}, {}),
                         {"enquired_at": "2026-12-21T04:30:00Z", "whatsapp_in_at": "2026-12-21T07:00:00Z"})
        self.assertEqual(self.changes({}, None)["campaign"], "Camp A")

    def test_blanks_and_nonsense_never_replace_anything(self):
        empty = {k: "_" for k in feed.MORE_FIELDS}
        self.assertEqual(self.changes(empty, {}), {})
        self.assertEqual(self.changes({"rating": "five", "captures": "2.5"}, {}), {})
        self.assertEqual(feed.details({}, self.HAS, feed.MORE_FIELDS, NOW), {})

    def test_a_follow_up_is_taken_away_only_while_it_was_still_to_come(self):
        self.assertEqual(self.changes({"follow_up_at": ""}, {}), {"no_follow_up": True})
        self.assertEqual(self.changes({"follow_up_at": ""}, {"follow_up_at": "2026-12-21T04:30:00.000Z"}), {})  # over: kept, to see a missed one
        self.assertEqual(self.changes({"follow_up_at": None}, {}), {})  # the list did not show this column

    def test_supabase_is_never_sent_them(self):
        old, new = FakeZenrad(leads=[stored(A)]), FakeSite(leads=[stored(A, **self.HAS)])
        with patch.dict(os.environ, {"ZENRAD_SITE": SITE, "ZENRAD_SITE_KEY": SITE_KEY}), \
                patch.object(feed.Zenrad, "ask", autospec=True, side_effect=lambda z, path, body=None, tries=2: (new if isinstance(z, feed.OnCloudflare) else old).ask(path, body)):
            feed.feed_leads("t", [lead(A, **{**self.SAME, "lead_type": "Warm"}), lead(B, **self.SAME)], capture.clean_name, from_list=True)
        self.assertEqual(new.sent("leads")[0], {"id": A, "lead_type": "Warm"})
        self.assertEqual((new.sent("leads")[1]["campaign"], len(old.sent("p_leads"))), ("Camp A", 1))
        self.assertFalse(set(feed.MORE_FIELDS) & set(old.sent("p_leads")[0]))


class HookTests(FeedCase):
    def test_details_come_from_the_list_and_from_the_export(self):
        site = FakeSite()
        self.enterContext(patch.dict(os.environ, {"ZENRAD_URL": "", "ZENRAD_SITE": SITE, "ZENRAD_SITE_KEY": SITE_KEY}))
        self.enterContext(patch.object(feed.Zenrad, "ask", side_effect=site.ask))
        records = {"k1": {"Name": "Asha", "Status": "Fresh", "Created On": "2026-12-20T10:05:00+05:30", "TeleCRM ID": A, "Lead Type": "Hot",
                          "Facebook Campaign": "Camp A", "Next Follow-up On": "2026-12-23T10:00:00+05:30", "Site Visit Done Date": "",
                          "Last Incoming WhatsApp On": "2026-12-21T12:31:00+05:30", "Last Call": "2026-12-21T13:00:05+05:30"}}
        with patch.object(capture, "call_receiver", return_value={"ok": True, "ids": {"k1": A}}):
            capture.feed_zenrad("url", "secret", records)
        header = [*export.ZENRAD_LEAD.values(), "Rating", "Capture Frequency", "Next Follow-up On", "Site Visit Done Date", "Captured On", "Last Incoming WhatsApp On"]
        row = [{"Lead id": A, "Created On": "20/12/2026 10:05:30", "Rating": "3", "Capture Frequency": "_", "Next Follow-up On": "-",
                "Site Visit Done Date": "21/12/2026 05:40 pm", "Captured On": "21/12/2026 09:00:00", "Last Incoming WhatsApp On": "_"}.get(col, "") for col in header]
        self.assertEqual(export.feed_zenrad("leads", header, [row], [row], NOW)["result"], "updated")
        first, second = site.sent("leads")
        self.assertEqual({k: first[k] for k in ("lead_type", "campaign", "follow_up_at", "whatsapp_in_at", "live_last_call_at")},
                         {"lead_type": "Hot", "campaign": "Camp A", "follow_up_at": "2026-12-23T04:30:00Z", "whatsapp_in_at": "2026-12-21T07:01:00Z",
                          "live_last_call_at": "2026-12-21T07:30:05Z"})
        self.assertEqual((second["rating"], second["visit_done_at"], "captures" in second), ("3", "2026-12-21T12:10:00Z", False))
        self.assertEqual((second["enquired_at"], "whatsapp_in_at" in second), ("2026-12-21T03:30:00Z", False))

    def test_the_last_whatsapp_message_only_moves_forward(self):
        for new, sent in (("12:31:40", None), ("12:31:00", None), ("09:00:00", None), ("12:32:20", "2026-12-21T07:02:20Z"), ("", None)):
            row = {"whatsapp_in_at": "2026-12-21T%s+05:30" % new if new else ""}
            self.assertEqual(feed.details(row, {"whatsapp_in_at": "2026-12-21T07:01:20.000Z"}, feed.MORE_FIELDS, NOW).get("whatsapp_in_at"), sent, new)

    def test_whatsapp_messages_to_many_go_to_the_site_only(self):
        header = [*export.ZENRAD_LEAD.values(), "Batch Names", "Last Outgoing WhatsApp On"]
        rows = [[{"Lead id": i, "Created On": "20/12/2026 10:05:30", "Batch Names": "Some form,@big_day-bulk-messaging-at-10-12-2026-08-01-30-221",
                  "Last Outgoing WhatsApp On": "10/12/2026 08:01:33"}.get(col, "") for col in header] for i in (A, B)]
        for fail, added in ((None, 2), (("whatsapp", "Zenrad answered HTTP 500"), "Zenrad answered HTTP 500")):
            site, old = FakeSite(fail=fail), FakeZenrad()
            with patch.dict(os.environ, {"ZENRAD_SITE": SITE, "ZENRAD_SITE_KEY": SITE_KEY}), patch.object(
                    feed.Zenrad, "ask", autospec=True, side_effect=lambda z, path, body=None: (site if isinstance(z, feed.OnCloudflare) else old).ask(path, body)):
                report = export.feed_zenrad("leads", header, rows, rows[:1], NOW)
            self.assertEqual((report["cloudflare"]["result"], report["cloudflare"]["whatsapp_lists_added"]), ("updated", added))
            self.assertNotIn("whatsapp_lists_added", report["supabase"])
            self.assertEqual([body for path, body in site.asked if path == "whatsapp"], [{"sends": [
                {"batch": "@big_day-bulk-messaging-at-10-12-2026-08-01-30-221", "name": "big_day", "part": None, "sent_at": "2026-12-10T02:31:30Z", "ids": [A, B]}]}])

    def test_names_of_messages_and_when_they_went_out(self):
        ids = ["%024x" % i for i in range(40)]
        noon = datetime(2026, 12, 3, 12, 0, tzinfo=feed.INDIA)
        rows = [(i, "@bulk-messaging-at-03-12-2026-again-2", noon.replace(minute=k % 20, hour=9 if k == 0 else 12)) for k, i in enumerate(ids)]
        rows += [(A, "after_visit-bulk-messaging-at-31-02-2026,bulk-messaging-at-03-12-2020,A form,, ", None), ("x", "@y-bulk-messaging-at-03-12-2026", None), (B, None, None)]
        rows += [(A, "@bulk-messaging-03-12-2026-one", None)]
        found = feed.bulk_sends(rows, NOW)
        self.assertEqual([(s["name"], s["part"], s["sent_at"], len(s["ids"])) for s in found], [(None, "-one", "2026-12-02T18:30:00Z", 1), (None, "-again-2", "2026-12-03T06:31:00Z", 40)])

    def test_a_long_list_goes_in_parts(self):
        site = feed.OnCloudflare(SITE, SITE_KEY)
        with patch.object(feed, "SEND_IDS", 3), patch.object(site, "ask", side_effect=lambda path, body: {"changed": sum(len(s["ids"]) for s in body["sends"])}) as ask:
            self.assertEqual(site.bulk([{"batch": "a", "ids": [1, 2]}, {"batch": "b", "ids": [3, 4, 5, 6]}]), 6)
        self.assertEqual([[(s["batch"], s["ids"]) for s in call.args[1]["sends"]] for call in ask.call_args_list], [[("a", [1, 2]), ("b", [3])], [("b", [4, 5, 6])]])

    def test_capture_uses_the_ids_the_sheet_knows(self):
        db = self.db()
        records = {"k1": {"Name": "Asha", "Status": "Fresh", "Lead Source": "Website", "Created On": "2026-12-20T10:05:00+05:30",
                          "Assignee": "Agent One", "TeleCRM ID": A}, "k2": {"Name": "Ravi", "Status": "Fresh"}}
        with patch.object(capture, "call_receiver", return_value={"ok": True, "ids": {"k1": A}}):
            report = capture.feed_zenrad("url", "secret", records)
        self.assertEqual(([r["id"] for r in db.sent("p_leads")], report["without_telecrm_id"]), ([A], 1))

    def test_capture_survives_a_receiver_problem(self):
        with patch.object(capture, "call_receiver", side_effect=capture.Stop("could not reach the Sheet receiver (X)")):
            self.assertEqual(capture.feed_zenrad("url", "secret", {"k": {}})["result"], "not updated")

    def test_export_rows_reach_zenrad(self):
        db = self.db()
        header = ["Call Start Time", "Call Type", "Duration(in sec)", "Feedback", "Caller name", "Lead id"]
        body = [["21/12/2026 10:00:00", "Outgoing Call", "42", "CONNECTED", "Agent One", A]]
        self.assertEqual(export.feed_zenrad("calls_sim", header, body, body, NOW)["new"], 1)
        self.assertEqual(db.sent("p_calls")[0]["id"], known(call())["id"])
        self.assertIsNone(export.feed_zenrad("notes", ["User Note"], [["x"]], [["x"]], NOW))
        self.assertEqual(export.feed_zenrad("calls_sim", ["Lead id"], [], [], NOW)["result"], "not updated")


class PastSite(FakeSite):
    def __init__(self, newest=None, fail=None):
        super().__init__(fail=fail)
        self.newest = newest or {}

    def ask(self, path, body=None, tries=2):
        if path in ("history-state", "history", "history-done"):
            self.asked.append((path, body))
            if self.fail and self.fail[0] == path:
                raise feed.FeedError(self.fail[1])
            return self.newest if path == "history-state" else {"ok": True} if path == "history-done" else {"changed": len(body["rows"])}
        return super().ask(path, body)


class PastTests(unittest.TestCase):
    """What happened to the leads goes to Zenrad's own server alone: everything once, then the last days."""

    def test_a_busy_database_is_asked_once_more_a_little_later(self):
        rows = [{"lead": A, "at": NOW, "old_owner": "One", "new_owner": "Two", "who": "Three"}]
        busy = PastSite()
        plain, left = busy.ask, [feed.FeedError("Zenrad answered HTTP 500")]
        busy.ask = lambda path, body=None: (_ for _ in ()).throw(left.pop()) if path == "history-done" and left else plain(path, body)
        with patch.object(feed.time, "sleep") as rest:
            self.assertEqual(self.go("owner", rows, busy)[0]["result"], "updated")
            rest.assert_called_once_with(feed.REST_S)
            self.assertEqual(self.go("owner", rows, PastSite(fail=("history-done", "Zenrad answered HTTP 500")))[0]["result"], "not updated")

    def go(self, kind, rows, site, env=None):
        with patch.dict(os.environ, env or {"ZENRAD_URL": URL, "ZENRAD_KEY": KEY, "ZENRAD_SITE": SITE, "ZENRAD_SITE_KEY": SITE_KEY}, clear=True), \
                patch.object(feed.Zenrad, "ask", autospec=True, side_effect=lambda z, path, body=None: site.ask(path, body)) as asked:
            report = feed.feed_history(kind, rows, NOW)
        self.assertTrue(all(isinstance(call.args[0], feed.OnCloudflare) for call in asked.call_args_list))  # never the old database
        return report, [row for path, body in site.asked if path == "history" for row in body["rows"]]

    @staticmethod
    def owner(day, lead=A, **more):
        return {"lead": lead, "at": datetime(2026, 12, day, 1, 0, tzinfo=capture.IST), "old_owner": "One", "new_owner": "Two", "who": "-", **more}

    def test_everything_the_first_time_then_the_last_days(self):
        rows = [self.owner(1), self.owner(17), self.owner(18), self.owner(21), self.owner(21)]
        report, sent = self.go("owner", rows, PastSite())
        self.assertEqual((report, len(sent)), ({"result": "updated", "usable": 4, "sent": 4, "new_or_changed": 4}, 4))
        self.assertEqual(self.go("owner", rows, site := PastSite()) and [path for path, _ in site.asked], ["check", "history-state", "history", "history-done"])
        self.assertEqual(sent[0], {"lead": A, "at": "2026-11-30T19:30:00Z", "old_owner": "One", "new_owner": "Two", "who": ""})
        report, sent = self.go("owner", rows, PastSite({"owner": "2026-12-20T19:30:00.000Z"}))
        self.assertEqual([row["at"] for row in sent], ["2026-12-16T19:30:00Z", "2026-12-17T19:30:00Z", "2026-12-20T19:30:00Z"])

    def test_rows_that_say_nothing_are_left_out(self):
        rows = [self.owner(1, lead="not an id"), self.owner(1, lead=""), {**self.owner(1), "at": None}, self.owner(23), self.owner(2, lead=B.upper())]
        self.assertEqual([(row["lead"], row["at"]) for row in self.go("owner", rows, PastSite())[1]], [(B, "2026-12-01T19:30:00Z")])

    def test_no_number_and_no_address(self):
        rows = [self.owner(1, old_owner="One 9812345678", new_owner="one@example.com", who="x" * 300)]
        row = self.go("owner", rows, PastSite())[1][0]
        self.assertEqual((row["old_owner"], row["new_owner"], len(row["who"])), ("", "", 200))

    def test_a_message_listed_twice_counts_once_with_the_later_word(self):
        batch = "@big_day-bulk-messaging-at-10-12-2026-08-01-30-221"
        def message(status, incoming="Outgoing WhatsApp", template="big_day", day=10):
            return {"lead": A, "at": datetime(2026, 12, day, 8, 1, 30, tzinfo=capture.IST), "who": "", "incoming": incoming, "template": template, "campaign": batch, "status": status}
        rows = [message("Delivered"), message("Read"), message("Sent"), message("-", "Incoming WhatsApp", "-"), message("Failed", template="other")]
        sent = self.go("whatsapp", rows, PastSite())[1]
        self.assertEqual([(row["incoming"], row["template"], row["campaign"], row["status"]) for row in sent],
                         [(False, "big_day", batch, "Read"), (True, "", batch, ""), (False, "other", batch, "Failed")])
        old = [message("Read", day=8), message("Read", day=9)]  # read again for 12 days, because a message can be read late
        self.assertEqual(len(self.go("whatsapp", old, PastSite({"whatsapp": "2026-12-20T20:00:00Z"}))[1]), 1)

    def test_a_long_list_goes_in_parts(self):
        site = PastSite()
        with patch.object(feed, "SEND_HISTORY", 2):
            report, sent = self.go("owner", [self.owner(day) for day in range(1, 6)], site)
        self.assertEqual((report["new_or_changed"], len(sent), sum(path == "history" for path, _ in site.asked)), (5, 5, 3))

    def test_a_problem_is_told_and_never_raised(self):
        report, _ = self.go("owner", [self.owner(1)], PastSite(fail=("history", "Zenrad answered HTTP 500")))
        self.assertEqual(report, {"result": "not updated", "reason": "Zenrad answered HTTP 500"})
        self.assertEqual(self.go("owner", [{"lead": A}], PastSite({"owner": 5}))[0]["result"], "updated")  # nothing usable, nothing sent
        self.assertEqual(self.go("whatsapp", [self.owner(1)], PastSite())[0], {"result": "not updated", "reason": "unexpected problem (KeyError)"})
        self.assertEqual(self.go("owner", [self.owner(1)], PastSite(), {"ZENRAD_URL": URL, "ZENRAD_KEY": KEY})[0], {"result": "not set up"})


if __name__ == "__main__":
    unittest.main()
