"""Offline checks for the ad costs: a stand-in for Meta and for Zenrad, invented ads, no network."""
import io
import json
import os
import sys
import unittest
import urllib.error
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import meta_ads as ads
import zenrad_feed

TOKEN, SITE, SITE_KEY = "EAA" + "x" * 60, "https://preview.zenrad.pages.dev", "zf_" + "k" * 43
NOW = datetime(2026, 12, 23, 5, 0, tzinfo=timezone.utc)
ENV = {"META_TOKEN": TOKEN, "META_ACCOUNTS": "act_1111111, 2222222", "ZENRAD_SITE": SITE, "ZENRAD_SITE_KEY": SITE_KEY}


class Answer(io.BytesIO):
    def __init__(self, body, headers=None):
        super().__init__(json.dumps(body).encode())
        self.headers = headers or {}


def refusal(code, sub=0, http=400):
    return urllib.error.HTTPError("x", http, "x", {}, io.BytesIO(json.dumps({"error": {"code": code, "error_subcode": sub, "message": "secret " + TOKEN}}).encode()))


def ad(day, ad_id="77", **kw):
    return {"date_start": day, "ad_id": ad_id, "campaign_name": " Camp  A ", "adset_name": "Set", "ad_name": "Ad", "spend": "100.255", "impressions": "1000",
            "inline_link_clicks": "12", "account_currency": "INR", "actions": [{"action_type": "lead", "value": "3"}, {"action_type": "link_click", "value": "12"}], **kw}


class FakeMeta:
    """Answers insights questions from a list of ads, two per page, and notes every request."""

    def __init__(self, rows=(), spent=None, fail=None, throttle=0, name="Somebody"):
        self.name = name
        self.rows, self.spent, self.fail, self.throttle, self.asked = list(rows), spent or {}, fail, throttle, []

    def __call__(self, req, timeout):
        url = urlsplit(req.full_url)
        if url.path.endswith("/me"):
            return Answer({"id": "1", **({"name": self.name} if self.name else {})})
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        self.asked.append((url, q, dict(req.header_items())))
        span = json.loads(q["time_range"])
        if self.fail and (error := self.fail(span, q)):
            raise error
        inside = [r for r in self.rows if span["since"] <= r["date_start"] <= span["until"]] if "1111111" in url.path else []
        headers = {"x-fb-ads-insights-throttle": json.dumps({"app_id_util_pct": self.throttle, "acc_id_util_pct": 0})}
        if q["level"] == "account":
            days = sorted({r["date_start"] for r in inside})
            return Answer({"data": [{"date_start": d, "spend": self.spent.get(d, "100.255"), "impressions": "1000", "inline_link_clicks": "12", "account_currency": "INR"} for d in days]}, headers)
        start = int(q.get("after") or 0)
        more = {"next": "https://graph.facebook.com/x?access_token=" + TOKEN} if start + 2 < len(inside) else {}
        return Answer({"data": inside[start:start + 2], "paging": {"cursors": {"after": str(start + 2)}, **more}}, headers)


class FakeZenrad:
    def __init__(self, state=None):
        self.state, self.rows, self.done = state or {}, {}, []

    def __call__(self, path, body=None):
        if path == "check":
            return {"zenrad": 1}
        if path == "ads-state":
            return self.state
        if path == "ads":
            for row in body["rows"]:
                self.rows[row["day"], row["account"], row["ad_id"]] = row
            return {"changed": len(body["rows"])}
        self.done.append(body)


class Case(unittest.TestCase):
    def go(self, meta, zenrad, env=ENV, **kw):
        with patch.dict(os.environ, env, clear=True), patch.object(ads, "PAUSE_S", 0), patch.object(zenrad_feed.Zenrad, "ask", side_effect=zenrad), \
                patch("urllib.request.OpenerDirector.open", side_effect=meta):
            return ads.run(NOW, **kw)

    RECENT = {"full_at": "2026-12-23T00:00:00.000Z"}

    def test_costs_arrive_with_deleted_ads_as_one_rest(self):
        meta, zenrad = FakeMeta([ad("2026-12-22"), ad("2026-12-22", "78"), ad("2026-12-23", "79", actions=None)], {"2026-12-22": "250.00"}), FakeZenrad(self.RECENT)
        report = self.go(meta, zenrad)
        self.assertEqual((report["result"], report["days_since"], report["ad_days"]), ("updated", "2026-12-21", 5))
        self.assertEqual(zenrad.rows["2026-12-22", "1111111", "77"], {"day": "2026-12-22", "account": "1111111", "ad_id": "77", "campaign": "Camp A", "ad_set": "Set", "ad": "Ad",
                         "spend": 10026, "impressions": 1000, "clicks": 12, "leads": 3, "calls": 0, "chats": 0})
        self.assertEqual((zenrad.rows["2026-12-22", "1111111", "other"]["spend"], zenrad.rows["2026-12-23", "1111111", "other"]["spend"]), (4948, 0))
        self.assertEqual(zenrad.done, [{"ok": True, "full": False, "changed": 5}])

    def test_only_people_who_sent_a_form_count_as_leads(self):
        def leads(**actions):
            return ads.ad_row("1", ad("2026-12-22", actions=[{"action_type": k.replace("__", "."), "value": v} for k, v in actions.items()]))["leads"]
        self.assertEqual(leads(leadgen__other="4", lead="9", offsite_conversion__fb_pixel_lead="5"), 4)
        self.assertEqual(leads(onsite_conversion__lead_grouped="4", lead="9"), 4)
        self.assertEqual(leads(lead="9", offsite_conversion__fb_pixel_lead="5"), 4)  # Meta renamed the form leads: its total without the pixel
        self.assertEqual(leads(offsite_conversion__fb_pixel_lead="5"), 0)

    def test_an_app_secret_signs_the_questions_and_stays_here(self):
        meta = FakeMeta([ad("2026-12-22")])
        self.go(meta, FakeZenrad(self.RECENT), env={**ENV, "META_APP_SECRET": "s3cret"})
        self.assertTrue(all(len(q["appsecret_proof"]) == 64 and "s3cret" not in url.geturl() for url, q, _ in meta.asked))

    def test_an_account_the_key_may_not_read_does_not_stop_the_others(self):
        class Half(FakeMeta):
            def __call__(self, req, timeout):
                if "2222222" in req.full_url:
                    raise refusal(100, 33)
                return super().__call__(req, timeout)
        zenrad = FakeZenrad(self.RECENT)
        report = self.go(Half([ad("2026-12-22")]), zenrad)
        self.assertEqual((report["result"], report["accounts_closed"], len(zenrad.rows)), ("updated", 1, 2))
        self.assertEqual((zenrad.done[0]["ok"], zenrad.done[0]["error"]), (True, "The key may not read 1 of the 2 ad accounts, so their costs are missing"))
        report = self.go(FakeMeta(fail=lambda *_: refusal(200)), FakeZenrad(self.RECENT))
        self.assertEqual((report["result"], "may not read this ad account" in report["reason"]), ("not updated", True))

    def test_a_run_by_hand_fetches_everything(self):
        report = self.go(FakeMeta([ad("2026-12-22")]), FakeZenrad(self.RECENT), by_hand=True)
        self.assertEqual((report["result"], report["days_since"]), ("updated", ads.FIRST_DAY.isoformat()))

    def test_the_key_is_only_ever_in_the_header(self):
        meta = FakeMeta([ad("2026-12-2%d" % d, str(n)) for d in (1, 2, 3) for n in range(3)])
        with patch("builtins.print") as said:
            report = self.go(meta, FakeZenrad(self.RECENT))
        self.assertGreater(len(meta.asked), 4)
        for url, _, headers in meta.asked:
            self.assertEqual((url.scheme, url.hostname, TOKEN in url.geturl(), headers["Authorization"]), ("https", "graph.facebook.com", False, "Bearer " + TOKEN))
        self.assertNotIn(TOKEN, json.dumps(report) + str(said.mock_calls))

    def test_first_run_fetches_everything_then_only_what_can_change(self):
        first, full = ads.spans({}, NOW)
        self.assertEqual((first[0][1], first[-1][0], full), (date(2026, 12, 23), ads.FIRST_DAY, True))
        self.assertTrue(all(b[1] == a[0] - timedelta(days=1) for a, b in zip(first, first[1:])))
        self.assertEqual(ads.spans({"full_at": "2026-12-23T00:00:00Z"}, NOW), ([(date(2026, 12, 21), date(2026, 12, 23))], False))
        self.assertEqual(ads.spans({"full_at": "2026-12-22T00:00:00Z"}, NOW)[0][-1][0], date(2026, 11, 23))
        self.assertEqual(ads.spans({"full_at": "2026-12-01T00:00:00Z"}, NOW)[0][-1][0], date(2026, 11, 2))  # after a break nothing stays half corrected

    def test_too_much_at_once_is_split(self):
        def fail(span, q):
            return refusal(100, 1487534) if span["since"] != span["until"] else None
        zenrad = FakeZenrad(self.RECENT)
        self.assertEqual(self.go(FakeMeta([ad("2026-12-22"), ad("2026-12-23")], fail=fail), zenrad)["result"], "updated")
        self.assertEqual(len(zenrad.rows), 4)

    def test_problems_are_named_without_details(self):
        # an account that may not be read is no reason not to try the other one
        for error, words, asked in ((lambda: refusal(190, http=401), "refused the key", 1), (lambda: refusal(200, http=403), "may not read", 2), (lambda: refusal(4), "slow down", 1),
                                    (lambda: refusal(613), "slow down", 1), (lambda: refusal(2635), "needs an update", 1), (lambda: refusal(100), "META_APP_SECRET", 1),
                                    (lambda: refusal(368), "error 368", 1), (lambda: OSError(TOKEN), "could not reach Meta (OSError)", 1)):
            zenrad = FakeZenrad(self.RECENT)
            report = self.go(FakeMeta([ad("2026-12-22")], fail=lambda s, q, e=error: e()), zenrad)
            with self.subTest(words=words):
                self.assertEqual((report["result"], words in report["reason"], report["requests"]), ("not updated", True, asked + 1))  # one more: whose key it is
                self.assertEqual((zenrad.done[0]["ok"], TOKEN in json.dumps([report, zenrad.done])), (False, False))

    def test_a_key_of_the_wrong_user_reads_nothing(self):
        def tried(name):
            meta, zenrad = FakeMeta([ad("2026-12-22")], name=name), FakeZenrad(self.RECENT)
            return self.go(meta, zenrad), meta.asked, zenrad.rows, zenrad.done
        for name in ("PowerBI_SystemUser", "power bi system user", "Power-BI 2"):
            report, asked, rows, done = tried(name)
            self.assertEqual((report["result"], asked, rows, done[0]["ok"]), ("not updated", [], {}, False))
            self.assertIn("a key of its own", report["reason"])
            self.assertNotIn(name, json.dumps([report, done]))
        for name in ("", None):
            self.assertIn("whose key", tried(name)[0]["reason"])
        for name in ("Zenrad", "A Person", "Powerful"):
            self.assertEqual(tried(name)[0]["result"], "updated")

    def test_meta_refuses_to_say_whose_key_it_is(self):
        for error, words in ((refusal(190, http=401), "refused the key"), (refusal(2), "did not answer")):
            with self.subTest(words=words):
                report = self.go(lambda req, timeout, e=error: (_ for _ in ()).throw(e), FakeZenrad(self.RECENT))
                self.assertEqual((report["result"], words in report["reason"], report["ad_days"]), ("not updated", True, 0))

    def test_a_refused_key_is_not_tried_again_and_again(self):
        state = {**self.RECENT, "error": "Meta refused the key: x", "failed_at": "2026-12-23T04:30:00.000Z"}
        meta = FakeMeta([ad("2026-12-22")])
        self.assertEqual((self.go(meta, FakeZenrad(state))["result"], meta.asked), ("waiting for a new key", []))
        self.assertEqual(self.go(meta, FakeZenrad(state), by_hand=True)["result"], "updated")
        self.assertEqual(self.go(meta, FakeZenrad({**state, "failed_at": "2026-12-22T04:30:00.000Z"}))["result"], "updated")

    def test_stops_before_metas_limit(self):
        meta = FakeMeta([ad("2026-12-22")], throttle=90)
        self.assertIn("slow down", self.go(meta, FakeZenrad(self.RECENT))["reason"])
        self.assertEqual(len(meta.asked), 2)

    def test_another_currency_or_shape_is_refused(self):
        for row in (ad("2026-12-22", account_currency="USD"), ad("2026-12-22", spend="abc"), {"date_start": "2026-12-22", "account_currency": "INR"}):
            zenrad = FakeZenrad(self.RECENT)
            self.assertEqual((self.go(FakeMeta([row]), zenrad)["result"], zenrad.rows), ("not updated", {}))

    def test_nothing_happens_until_it_is_set_up(self):
        for name in ENV:
            meta = FakeMeta()
            self.assertEqual((self.go(meta, FakeZenrad(), env={**ENV, name: ""})["result"], meta.asked), ("not set up", []))
        self.assertIn("META_ACCOUNTS", self.go(FakeMeta(), FakeZenrad(), env={**ENV, "META_ACCOUNTS": "my account"})["reason"])
        self.assertIn("META_TOKEN", self.go(FakeMeta(), FakeZenrad(), env={**ENV, "META_TOKEN": "hello"})["reason"])


if __name__ == "__main__":
    unittest.main()
