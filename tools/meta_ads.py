"""Copy what the owner's Meta ads cost, per ad and day, into their own Zenrad (approved by the owner on 23 Dec 2026).

It only reads: the key needs nothing more than Meta's ads_read permission, and this program has no way to change an ad. Without the
settings below it does nothing. The key travels in a header, never in an address, and is never printed. Logs show counts only:
no account, campaign or ad names, and no amounts.

    META_TOKEN                      the read-only key
    META_ACCOUNTS                   the ad accounts, digits only, separated by commas
    META_APP_SECRET                 only if the Meta app asks for it: signs every question (appsecret_proof)
    ZENRAD_SITE, ZENRAD_SITE_KEY    Zenrad on Cloudflare (see zenrad_feed.py)

Every run fetches the last few days. Once a day it fetches the last four weeks again, because Meta may correct its numbers for 28
days. The first run, and every run started by hand, fetches everything since FIRST_DAY.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from urllib.parse import urlencode

import zenrad_feed

API = "https://graph.facebook.com/v27.0/"  # current since 4 Nov 2026; Meta keeps a version for about a year
IST = timezone(timedelta(hours=5, minutes=30))
FIRST_DAY = date(2026, 5, 1)          # the first leads in Zenrad are from this day
RECENT_DAYS, FULL_DAYS, STEP_DAYS = 3, 29, 14
FULL_EVERY = timedelta(hours=20)
REFUSED = "Meta refused the key"      # a refused key is tried again after FULL_EVERY, or at once in a run started by hand
PAGE, MAX_PAGES, SEND_ROWS = 200, 60, 1000
# Keys of this user are for something else and are never used here (the owner, 30 Dec 2026). Fingerprint of how its name begins.
NOT_THIS_USER = (7, "2e2c6b2f5ad98d7d8d22baaf3b6df79298ed3b72db169ff3865400ecdae91972")
TIMEOUT_S, PAUSE_S = 60, 1
BUSY_PERCENT = 75                     # stop well before Meta's own limit
SLOW_DOWN = {4, 17, 32, 613, 80000, 80003, 80004}  # Meta: too many requests
FIELDS = "campaign_name,adset_name,ad_id,ad_name,spend,impressions,inline_link_clicks,actions,account_currency"
ACTIONS = {"calls": "click_to_call_native_call_placed", "chats": "onsite_conversion.messaging_conversation_started_7d"}
FORM_LEADS = ("leadgen.other", "onsite_conversion.lead_grouped")  # people who sent a lead form; Meta has renamed this before
ALL_LEADS, PIXEL_LEADS = "lead", "offsite_conversion.fb_pixel_lead"


class Stop(Exception):
    """Why the costs were not fetched. Never holds the key, an account or a name."""


class NoAccess(Stop):
    """The key may not read this ad account; it may still read the others."""


class TooMuch(Exception):
    """Meta could not answer for this many days at once."""


class Meta:
    def __init__(self, token: str, secret: str = ""):
        if not re.fullmatch(r"[A-Za-z0-9_|-]{40,1000}", token):
            raise Stop("META_TOKEN does not look like a Meta key")
        self.headers = {"Authorization": "Bearer " + token, "Accept": "application/json"}
        self.proof = {"appsecret_proof": hmac.new(secret.encode(), token.encode(), hashlib.sha256).hexdigest()} if secret else {}
        self.open = urllib.request.build_opener(zenrad_feed.NoRedirect).open
        self.requests, self.busy = 0, 0

    def get(self, path: str, **query) -> dict:
        """One question. The address holds no key; an answer that is not Meta's own JSON is an error."""
        if self.requests:
            time.sleep(PAUSE_S)
        self.requests += 1
        req = urllib.request.Request(API + path + "?" + urlencode({**query, **self.proof}), headers=self.headers)
        try:
            with self.open(req, timeout=TIMEOUT_S) as resp:
                self.note(resp.headers)
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                error = json.loads(e.read().decode("utf-8"))["error"]
                code, sub = int(error.get("code") or 0), int(error.get("error_subcode") or 0)
            except (ValueError, KeyError, TypeError, AttributeError, OSError):
                raise Stop("Meta answered HTTP %d" % e.code) from None
            raise self.reason(code, sub, e.code) from None
        except (OSError, ValueError) as e:
            raise Stop("could not reach Meta (%s)" % type(e).__name__) from None

    @staticmethod
    def reason(code: int, sub: int, http: int) -> Exception:
        if code in (102, 190):
            return Stop(REFUSED + ": it was replaced, has expired or was never right")
        if code in SLOW_DOWN:
            return Stop("Meta asked to slow down; the next run tries again")
        if code in (1, 2) or sub == 1487534:
            return TooMuch("Meta could not answer for so many days at once")
        if code in (10, 200, 294) or (code, sub) == (100, 33):
            return NoAccess("the key may not read this ad account (give it access to the account, and the ads_read permission)")
        if code == 100:
            return Stop("Meta did not accept the question (if the Meta app asks for an app secret, save it as META_APP_SECRET)")
        if code == 2635:
            return Stop("this version of Meta's interface is over: the program needs an update")
        return Stop("Meta answered with error %d" % code if code else "Meta answered HTTP %d" % http)

    def check_user(self) -> None:
        """Whose key it is, before anything is read with it. The name is compared and goes nowhere."""
        try:
            name = self.get("me", fields="name").get("name")
        except TooMuch:
            raise Stop("Meta did not answer; the next run tries again") from None
        if not isinstance(name, str) or not name.strip():
            raise Stop("Meta does not say whose key it is, so it is not used")
        start = re.sub(r"[^a-z0-9]", "", name.lower())[:NOT_THIS_USER[0]]
        if hashlib.sha256(start.encode()).hexdigest() == NOT_THIS_USER[1]:
            raise Stop("the saved key belongs to a user that is for something else; Zenrad needs a key of its own")

    def note(self, headers) -> None:
        try:
            use = json.loads(headers.get("x-fb-ads-insights-throttle") or "{}")
            self.busy = max(float(use.get("app_id_util_pct") or 0), float(use.get("acc_id_util_pct") or 0))
        except (ValueError, TypeError, AttributeError):
            self.busy = 0

    def insights(self, account: str, first: date, last: date, level: str, fields: str) -> list[dict]:
        """All rows, one per day. Pages are asked for by cursor: Meta's own "next" address would hold the key."""
        rows, after = [], None
        for _ in range(MAX_PAGES):
            query = {"level": level, "fields": fields, "time_increment": 1, "limit": PAGE, "use_account_attribution_setting": "true",
                     "time_range": json.dumps({"since": first.isoformat(), "until": last.isoformat()})}
            answer = self.get("act_%s/insights" % account, **query, **({"after": after} if after else {}))
            if not isinstance(answer.get("data"), list):
                raise Stop("Meta's answer has changed")
            rows += answer["data"]
            paging = answer.get("paging") or {}
            after = (paging.get("cursors") or {}).get("after") if paging.get("next") else None
            if not after:
                return rows
        raise TooMuch("too many pages")


def paise(text) -> int:
    try:
        return int((Decimal(str(text or "0")) * 100).quantize(Decimal(1), ROUND_HALF_UP))
    except InvalidOperation:
        raise Stop("Meta's answer has changed") from None


def count(text) -> int:
    try:
        return max(0, round(float(text or 0)))
    except (TypeError, ValueError):
        raise Stop("Meta's answer has changed") from None


def form_leads(actions: dict) -> int:
    """People who sent a lead form. Meta's own total also counts the website's pixel, so the same person can be in it twice."""
    for name in FORM_LEADS:
        if name in actions:
            return count(actions[name])
    return max(0, count(actions.get(ALL_LEADS)) - count(actions.get(PIXEL_LEADS)))


def ad_row(account: str, row: dict) -> dict:
    actions = {str(a.get("action_type")): a.get("value") for a in row.get("actions") or []}
    return {"day": row["date_start"], "account": account, "ad_id": str(row["ad_id"]),
            "campaign": " ".join(str(row.get("campaign_name") or "").split())[:200], "ad_set": " ".join(str(row.get("adset_name") or "").split())[:200],
            "ad": " ".join(str(row.get("ad_name") or "").split())[:200], "spend": paise(row.get("spend")),
            "impressions": count(row.get("impressions")), "clicks": count(row.get("inline_link_clicks")),
            "leads": form_leads(actions), **{k: count(actions.get(name)) for k, name in ACTIONS.items()}}


def days_of(meta: Meta, account: str, first: date, last: date) -> list[dict]:
    """The ads of some days, and one row per day for what the account spent beyond them (ads that were deleted since)."""
    try:
        ads = meta.insights(account, first, last, "ad", FIELDS)
        whole = meta.insights(account, first, last, "account", "spend,impressions,inline_link_clicks,account_currency")
    except TooMuch as e:
        if first >= last:
            raise Stop("Meta could not answer even for one day") from e
        middle = first + (last - first) // 2
        return days_of(meta, account, first, middle) + days_of(meta, account, middle + timedelta(days=1), last)
    if any(row.get("account_currency") != "INR" for row in ads + whole):
        raise Stop("an ad account is not in rupees")
    try:
        rows = [ad_row(account, row) for row in ads]
        for total in whole:
            mine = [r for r in rows if r["day"] == total["date_start"]]
            rest = {"spend": paise(total.get("spend")), "impressions": count(total.get("impressions")), "clicks": count(total.get("inline_link_clicks"))}
            rest = {k: max(0, v - sum(r[k] for r in mine)) for k, v in rest.items()}
            rows.append({"day": total["date_start"], "account": account, "ad_id": "other", "campaign": None, "ad_set": None, "ad": None,
                         **rest, "leads": 0, "calls": 0, "chats": 0})
    except (KeyError, TypeError) as e:
        raise Stop("Meta's answer has changed") from e
    return rows


def spans(state: dict, now: datetime, everything: bool = False) -> tuple[list[tuple[date, date]], bool]:
    """Which days to fetch, the newest first, and whether that covers everything Meta may still correct."""
    today = now.astimezone(IST).date()
    full_at = None if everything else zenrad_feed.when(state.get("full_at"))
    if full_at and now - full_at < FULL_EVERY:
        return [(today - timedelta(days=RECENT_DAYS - 1), today)], False
    first = FIRST_DAY if not full_at else min(today - timedelta(days=FULL_DAYS), full_at.astimezone(IST).date() - timedelta(days=FULL_DAYS))
    first, last, out = max(first, FIRST_DAY), today, []
    while last >= first:
        out.append((max(first, last - timedelta(days=STEP_DAYS - 1)), last))
        last = out[-1][0] - timedelta(days=1)
    return out, True


def run(now: datetime | None = None, by_hand: bool = False) -> dict:
    now = now or datetime.now(timezone.utc)
    token, accounts = os.environ.get("META_TOKEN", "").strip(), os.environ.get("META_ACCOUNTS", "")
    site, key = os.environ.get("ZENRAD_SITE", ""), os.environ.get("ZENRAD_SITE_KEY", "")
    if not (token and accounts.strip() and site and key):
        return {"result": "not set up"}
    zenrad, done = None, {"requests": 0, "ad_days": 0, "changed": 0}
    try:
        ids = [a.strip().removeprefix("act_") for a in accounts.split(",") if a.strip()]
        if not all(re.fullmatch(r"\d{5,25}", a) for a in ids):
            raise Stop("META_ACCOUNTS does not look right")
        place = zenrad_feed.OnCloudflare(site, key)
        place.check()
        zenrad = place
        state = zenrad.ask("ads-state", {}) or {}
        failed_at = zenrad_feed.when(state.get("failed_at"))
        if not by_hand and failed_at and now - failed_at < FULL_EVERY and str(state.get("error") or "").startswith(REFUSED):
            return {"result": "waiting for a new key"}
        meta = Meta(token, os.environ.get("META_APP_SECRET", "").strip())
        meta.check_user()
        todo, full = spans(state, now, by_hand)
        closed = []  # accounts the key may not read: the others are fetched all the same, and Zenrad says that some are missing
        try:
            for first, last in todo:
                for account in [a for a in ids if a not in closed]:
                    if meta.busy > BUSY_PERCENT:
                        raise Stop("Meta asked to slow down; the next run tries again")
                    try:
                        rows = days_of(meta, account, first, last)
                    except NoAccess:
                        closed.append(account)
                        if len(closed) == len(ids):
                            raise
                        continue
                    for i in range(0, len(rows), SEND_ROWS):
                        done["changed"] += int(zenrad.ask("ads", {"rows": rows[i:i + SEND_ROWS]})["changed"])
                    done["ad_days"] += len(rows)
        finally:
            done["requests"] = meta.requests
        missing = {"error": "The key may not read %d of the %d ad accounts, so their costs are missing" % (len(closed), len(ids))} if closed else {}
        zenrad.ask("ads-done", {"ok": True, "full": full, "changed": done["changed"], **missing})
        return {"result": "updated", "days_since": todo[-1][0].isoformat(), **done, **({"accounts_closed": len(closed)} if closed else {})}
    except Exception as e:  # anything unexpected is named by its kind only: its text could hold what Meta sent
        reason = str(e) if isinstance(e, (Stop, zenrad_feed.FeedError)) else "unexpected problem (%s)" % type(e).__name__
        if zenrad is not None:
            try:
                zenrad.ask("ads-done", {"ok": False, "error": reason, "changed": done["changed"]})
            except zenrad_feed.FeedError:
                pass
        return {"result": "not updated", "reason": reason, **done}


if __name__ == "__main__":
    started_by_hand = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    report = run(by_hand=started_by_hand)
    print(json.dumps(report, indent=2))
    if report["result"] == "not updated":
        print("::warning::The ad costs were not updated: " + report["reason"])  # Zenrad shows it too; no mail every half hour
        sys.exit(1 if started_by_hand else 0)
