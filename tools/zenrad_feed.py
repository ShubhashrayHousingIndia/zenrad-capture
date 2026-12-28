"""Send captured leads and exported calls to the owner's Zenrad database (approved by the owner on 22 Dec 2026).

It uses Zenrad's own import functions, the ones its upload page uses: import_batch, mark_first_call_seen and record_sync.
It reads what Zenrad already has and sends only what is new or changed. It never deletes anything.

Zenrad is moving from Supabase to Cloudflare, so there can be two databases, and each gets the same updates on its own:
ZENRAD_URL and ZENRAD_KEY for Supabase, ZENRAD_SITE and ZENRAD_SITE_KEY for Zenrad's own server on Cloudflare. The addresses
and keys come from the environment and are never printed. Without them the feed does nothing. A feed problem never stops the capture, the export or the Google Sheet: it is reported, and Zenrad shows by
itself that its data is getting old. Notes are never sent, and names go without phone numbers or emails.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

URL_RX = re.compile(r"https://[a-z]{20}\.supabase\.co")
SITE_RX = re.compile(r"https://(?:[a-z0-9-]+\.)?[a-z0-9-]+\.pages\.dev")
SITE_KEY = re.compile(r"zf_[\w-]{40,100}")
LEAD_ID = re.compile(r"[0-9a-f]{24}")
BLANK = {"", "-", "--", "\u2014", "_", "__empty__"}  # how TeleCRM shows "nothing", in lists and in exports
LEAD_FIELDS = ("name", "source", "project", "assignee", "created_at", "status", "lost_reason", "status_changed_at")
# Only Zenrad on Cloudflare has a place for these. The times among them come last.
MORE_TIMES = ("follow_up_at", "visit_planned_at", "visit_done_at", "enquired_at", "whatsapp_in_at", "live_last_call_at")
MORE_FIELDS = ("lead_type", "rating", "captures", "campaign", "ad_set", "ad", *MORE_TIMES)
READ_LEADS, PAGE = 150, 1000       # leads per question; rows per answer (the database's own limit)
SEND_LEADS, SEND_CALLS = 500, 1500  # rows per import
CALL_DAYS, MAX_CALL_DAYS = 10, 120  # calls are compared this far back, further when Zenrad has fallen behind
FIND_LEADS, FIND_MINUTES = 400, 20   # leads without an ID looked up per run; creation minutes per question
TIMEOUT_S = 60
REST_S = 30
# TeleCRM's name for a WhatsApp message to many: "@<its name>-bulk-messaging-at-<day>-<month>-<year>[-<hour>-<minute>-<second>-<number>]<more>"
BULK_RX = re.compile(r"@?(.*?)[-_ ]*bulk-messaging(?:-at)?-(\d\d)-(\d\d)-(\d{4})(?:-(\d\d)-(\d\d)-(\d\d)-\d+)?(.*)", re.I | re.S)
INDIA = timezone(timedelta(hours=5, minutes=30))
# The past of the leads: how many days before the newest row in Zenrad are sent again. A message can be read days after it went out.
HISTORY_DAYS, SEND_HISTORY = {"status": 4, "owner": 4, "whatsapp": 12}, 4000
DELIVERY = ("", "Sent", "Delivery Failed", "Failed", "Delivered", "Read")  # of two rows about one message the later word counts
PRIVATE = re.compile(r"[^\s@]+@[^\s@]+\.[a-z]{2,}|\d{8,}", re.I)
BULK_DAYS, SEND_IDS = 100, 15000   # how old a message may be to be sent again; leads per question


class FeedError(Exception):
    """Why Zenrad was not updated. Never holds lead data, the address or the key."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def blank(text) -> str:
    text = " ".join(str(text or "").split())
    return "" if text in BLANK else text


def when(value) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None
    except ValueError:
        return None
    return moment.astimezone(timezone.utc).replace(microsecond=0) if moment and moment.tzinfo else None


def stamp(moment: datetime | None) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if moment else ""


class Zenrad:
    """The database on Supabase, through its import functions."""
    more: tuple[str, ...] = ()  # fields it takes besides LEAD_FIELDS

    def __init__(self, url: str, key: str):
        url = url.strip().rstrip("/")
        if not URL_RX.fullmatch(url) or len(key.strip()) < 20:
            raise FeedError("ZENRAD_URL or ZENRAD_KEY does not look right")
        self.base, key = url + "/rest/v1/", key.strip()
        self.headers = {"apikey": key, "Content-Type": "application/json", "Accept": "application/json"}
        if key.startswith("eyJ"):  # the older kind of key is also the login token; the newer kind is not
            self.headers["Authorization"] = "Bearer " + key
        self.open = urllib.request.build_opener(NoRedirect).open

    def ask(self, path: str, body: dict | None = None, tries: int = 2):
        """One request, repeated once if the connection or the server failed: every import can safely be repeated."""
        data = None if body is None else json.dumps(body).encode("utf-8")
        problem = ""
        for _ in range(tries):
            req = urllib.request.Request(self.base + path, data=data, headers=self.headers, method="POST" if data else "GET")
            try:
                with self.open(req, timeout=TIMEOUT_S) as resp:
                    text = resp.read().decode("utf-8")
                return json.loads(text) if text.strip() else None
            except urllib.error.HTTPError as e:
                problem = "Zenrad answered HTTP %d" % e.code
                if e.code in (401, 403):
                    raise FeedError("Zenrad refused the key (HTTP %d)" % e.code) from None
                if e.code < 500:
                    break
            except (OSError, ValueError) as e:  # no connection, a timeout, or an answer that is not JSON
                problem = "could not reach Zenrad (%s)" % type(e).__name__
        raise FeedError(problem)

    def check(self) -> None:
        """Refuse any database that is not Zenrad before a single row is sent."""
        try:
            found = self.ask("sync_state?select=id&id=eq.1") and self.ask("rule_config?select=id,stale_sync_minutes&id=eq.1")
        except FeedError as e:
            if "HTTP 404" in str(e) or "HTTP 400" in str(e):
                raise FeedError("this database is not Zenrad") from None
            raise
        if not found:
            raise FeedError("this database is not Zenrad")

    def leads(self, ids: list[str]) -> dict[str, dict]:
        have = {}
        for i in range(0, len(ids), READ_LEADS):
            rows = self.ask("leads?select=id,name,source,project,created_at,status,lost_reason,status_changed_at,first_call_at,"
                            "assignees(name)&id=in.(%s)" % ",".join(ids[i:i + READ_LEADS]))
            for row in rows or []:
                row["assignee"] = (row.pop("assignees", None) or {}).get("name")
                have[row["id"]] = row
        return have

    def created_in(self, minutes: list[datetime]) -> list[dict]:
        """Every lead of these minutes, page by page: thousands can share one minute after a list was uploaded into TeleCRM. With
        some of them missing, a lead could look like the only one of its name and minute, and be taken for another."""
        rows = []
        for i in range(0, len(minutes), FIND_MINUTES):
            spans = ",".join("and(created_at.gte.%s,created_at.lt.%s)" % (stamp(m), stamp(m + timedelta(minutes=1)))
                             for m in minutes[i:i + FIND_MINUTES])
            last = "0"
            while True:
                page = self.ask("leads?select=id,name,source,created_at&or=(%s)&id=gt.%s&order=id&limit=%d"
                                % (quote(spans, safe="(),.:"), last, PAGE)) or []
                rows += page
                if len(page) < PAGE:
                    break
                last = page[-1]["id"]
        return rows

    def projects(self) -> set[str]:
        """Single project names on the newest leads, to tell apart projects that the list shows without a gap."""
        rows = self.ask("leads?select=project&project=not.is.null&project=not.like.*,*&order=created_at.desc&limit=%d" % PAGE)
        return {blank(row["project"]) for row in rows or []} - {""}

    def newest_call(self) -> datetime | None:
        rows = self.ask("calls?select=call_time&call_time=not.is.null&order=call_time.desc&limit=1")
        return when(rows[0]["call_time"]) if rows else None

    def calls(self, since: datetime) -> dict[str, dict]:
        have, last = {}, ""
        while True:
            rows = self.ask("calls?select=id,duration_seconds,outcome&call_time=gte.%s&id=gt.%s&order=id&limit=%d"
                            % (quote(stamp(since)), quote(last or "0", safe=""), PAGE)) or []
            have.update((row["id"], row) for row in rows)
            if len(rows) < PAGE:
                return have
            last = rows[-1]["id"]

    def send(self, leads: list[dict], calls: list[dict]) -> dict:
        done = {"leads": 0, "calls": 0}
        parts = [(leads[i:i + SEND_LEADS], []) for i in range(0, len(leads), SEND_LEADS)]
        parts += [([], calls[i:i + SEND_CALLS]) for i in range(0, len(calls), SEND_CALLS)]
        for some_leads, some_calls in parts:
            res = self.put(some_leads, some_calls) or {}
            done["leads"] += int(res.get("leads_changed") or 0)
            done["calls"] += int(res.get("calls_changed") or 0)
        return done

    def put(self, leads: list[dict], calls: list[dict]) -> dict:
        return self.ask("rpc/import_batch", {"p_leads": leads, "p_calls": calls})

    def mark(self, marks: list[dict]) -> int:
        return int(self.ask("rpc/mark_first_call_seen", {"p_marks": marks}) or 0)

    def record(self, adapter: str, ok: bool, done: dict, error: str | None = None) -> None:
        self.ask("rpc/record_sync", {"p_adapter": adapter, "p_ok": ok, "p_leads": done["leads"], "p_calls": done["calls"],
                                     "p_error": error})

    def messages(self) -> dict:
        return {}  # only Zenrad's own server writes messages


class OnCloudflare(Zenrad):
    """The same on Cloudflare, through Zenrad's own server. Its key can only ask and import: it cannot delete or sign in."""
    more = MORE_FIELDS

    def __init__(self, url: str, key: str):
        url, key = url.strip().rstrip("/"), key.strip()
        if not SITE_RX.fullmatch(url) or not SITE_KEY.fullmatch(key):
            raise FeedError("ZENRAD_SITE or ZENRAD_SITE_KEY does not look right")
        self.base = url + "/api/feed/"
        self.headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json", "Accept": "application/json",
                        "User-Agent": "zenrad-feed"}  # Cloudflare turns away programs that do not say what they are
        self.open = urllib.request.build_opener(NoRedirect).open

    def check(self) -> None:
        if (self.ask("check", {}) or {}).get("zenrad") != 1:
            raise FeedError("this address is not Zenrad")

    def leads(self, ids: list[str]) -> dict[str, dict]:
        return {row["id"]: row for i in range(0, len(ids), PAGE) for row in self.ask("leads", {"ids": ids[i:i + PAGE]})}

    def created_in(self, minutes: list[datetime]) -> list[dict]:
        return self.ask("created-in", {"minutes": [stamp(m)[:16] for m in minutes]})

    def projects(self) -> set[str]:
        return {blank(name) for name in self.ask("projects", {})} - {""}

    def newest_call(self) -> datetime | None:
        return when(self.ask("newest-call", {})["at"])

    def calls(self, since: datetime) -> dict[str, dict]:
        have, last = {}, ""
        while rows := self.ask("calls", {"since": stamp(since), "after": last}):
            have.update((row["id"], row) for row in rows)
            last = rows[-1]["id"]
        return have

    def put(self, leads: list[dict], calls: list[dict]) -> dict:
        return self.ask("import", {"leads": leads, "calls": calls})

    def mark(self, marks: list[dict]) -> int:
        return int(self.ask("first-calls", {"marks": marks})["changed"])

    def bulk(self, sends: list[dict]) -> int:
        """Who was in the list of which WhatsApp message to many. In parts: a long list goes on in the next question."""
        parts, room = [[]], SEND_IDS
        for one in sends:
            ids = one["ids"]
            while ids:
                if room == 0 or len(parts[-1]) == 200:
                    parts.append([])
                    room = SEND_IDS
                parts[-1].append({**one, "ids": ids[:room]})
                ids, room = ids[room:], room - len(ids[:room])
        return sum(int(self.ask("whatsapp", {"sends": part})["changed"]) for part in parts if part)

    def history(self, kind: str, rows: list[dict]) -> int:
        return sum(int(self.ask("history", {"kind": kind, "rows": rows[i:i + SEND_HISTORY]})["changed"])
                   for i in range(0, len(rows), SEND_HISTORY))

    def record(self, adapter: str, ok: bool, done: dict, error: str | None = None) -> None:
        self.ask("sync", {"adapter": adapter, "ok": ok, "leads": done["leads"], "calls": done["calls"], "error": error})

    def messages(self) -> dict:
        """The update is in: Zenrad may now write to the callers in Teams (new leads, reminders, the evening). Who gets what, and
        whether anything is sent at all, is decided and switched on in Zenrad. Asked once: a problem here is never a failed
        update, and what was not sent is sent after the next one."""
        try:
            sent = int(self.ask("teams", {}, tries=1)["sent"])
        except (FeedError, KeyError, TypeError, ValueError) as e:
            return {"messages": str(e) if isinstance(e, FeedError) else "unexpected answer"}
        return {"messages": sent} if sent else {}


def find_ids(rows: list[dict], zenrad: Zenrad, clean_name, taken: set[str]) -> list[dict]:
    """Older leads whose TeleCRM ID the Sheet does not know yet (the Sunday export fills it in). It is the lead Zenrad has
    with the same creation minute, name and source, when there is exactly one. Anything less certain is left alone."""
    def key(row):
        moment, name = when(row.get("created_at")), blank(clean_name(blank(row.get("name")))).lower()
        return (moment.replace(second=0), name, blank(row.get("source")).lower()) if moment and name else None
    wanted = [(key(row), row) for row in rows[:FIND_LEADS]]
    minutes = sorted({k[0] for k, _ in wanted if k})
    owners, asked = {}, {}
    for old in zenrad.created_in(minutes) if minutes else []:
        owners.setdefault(key(old), set()).add(old["id"])
    for k, _ in wanted:
        asked[k] = asked.get(k, 0) + 1
    found = [{**row, "id": next(iter(owners[k]))} for k, row in wanted if k and asked[k] == 1 and len(owners.get(k, ())) == 1]
    return [row for row in found if row["id"] not in taken]


def person(text: str) -> str:
    """The list shows a badge before the name: "AB Asha Bose", "AS Asha". The export has the name alone."""
    badge, _, name = blank(text).partition(" ")
    return name if re.fullmatch(r"[A-Z]{2}", badge) and badge[0] == name[:1].upper() else blank(text)


def split_projects(text: str, known: set[str]) -> list[str]:
    """The list shows several projects without anything between them: "Park OneLake Two"."""
    if text in known:
        return [text]
    for name in sorted(known, key=len, reverse=True):
        rest = split_projects(text[len(name):], known) if name and text.startswith(name) else []
        if rest:
            return [name, *rest]
    parts = re.split(r"(?<=[a-z])(?=[A-Z])", text)
    return parts if known.intersection(parts) else [text]


def as_exported(rows: list[dict], have: dict[str, dict], projects) -> list[dict]:
    """The lead list words a few fields differently from the exports Zenrad was filled with. Put them the export's way."""
    known, out = None, []
    for row in rows:
        row = {**row, "assignee": person(row.get("assignee")), "status": blank(row.get("status")), "project": blank(row.get("project"))}
        if row["status"].startswith("Lost "):  # the list adds the reason to the status
            row["status"], row["lost_reason"] = "Lost", row["status"][5:]
        before = blank((have.get(row["id"]) or {}).get("project"))
        if row["project"] and row["project"] != before:
            known = projects() if known is None else known
            old_parts = [blank(part) for part in before.split(",")]
            parts = split_projects(row["project"], known | set(old_parts) - {""})
            row["project"] = before if set(parts) == set(old_parts) else ",".join(parts)  # another order is not a change
        out.append(row)
    return out


def details(row: dict, old: dict | None, more: tuple[str, ...], now: datetime) -> dict:
    """The extra fields that differ from what Zenrad has. TeleCRM forgets a planned follow-up once its time is over; Zenrad
    keeps that date, so a missed one can be seen. Only a follow-up that was still to come and is gone was taken away."""
    out = {}
    for k in more:
        new, known = blank(row.get(k))[:200], (old or {}).get(k)
        if k in MORE_TIMES:
            new, known = stamp(when(new)), stamp(when(known))
        elif k in ("rating", "captures") and not re.fullmatch(r"\d{1,3}", new):
            new = ""
        if k in ("whatsapp_in_at", "live_last_call_at") and new and known and when(new) < when(known) + timedelta(minutes=1):
            continue  # the last message or call only moves forward; the list shows it to the minute, the export to the second
        if new and new != str("" if known is None else known):
            out[k] = new
    planned = when((old or {}).get("follow_up_at"))
    if "follow_up_at" in more and planned and planned > now and row.get("follow_up_at") == "":
        out["no_follow_up"] = True
    return out


def lead_changes(rows: list[dict], have: dict[str, dict], clean_name, from_list: bool = False,
                 more: tuple[str, ...] = (), now: datetime | None = None) -> list[dict]:
    """Whole rows for leads Zenrad does not have; for the others only the fields that differ. An empty value never
    replaces one Zenrad has. The list shows creation times to the minute, so only an export may correct a known one."""
    out = []
    for row in rows:
        new = {"id": row["id"], **{k: blank(row.get(k)) for k in LEAD_FIELDS}}
        new["name"] = blank(clean_name(new["name"]))
        for k in ("created_at", "status_changed_at"):
            new[k] = stamp(when(new[k]))
        old = have.get(row["id"])
        if old:
            for k in ("source", "project", "assignee", "status", "lost_reason"):
                if new[k] == blank(old.get(k)):
                    new[k] = ""
            if new["name"] == blank(old.get("name")):  # the name as stored: an older one may still hold a phone number
                new["name"] = ""
            if old.get("created_at") and (from_list or new["created_at"] == stamp(when(old["created_at"]))):
                new["created_at"] = ""
            if new["status_changed_at"] == stamp(when(old.get("status_changed_at"))):
                new["status_changed_at"] = ""
        changed = {k: v for k, v in new.items() if v} | details(row, old, more, now or datetime.now(timezone.utc))
        if len(changed) > 1:
            out.append(changed)
    return out


def first_call_marks(rows: list[dict], have: dict[str, dict]) -> list[dict]:
    """TeleCRM already shows a first call that Zenrad's own calls do not have yet (they arrive once a night). As in Zenrad,
    a call from before the lead existed (the incoming call that created it) is not a first call to the lead."""
    out = []
    for row in rows:
        old = have.get(row["id"]) or {}
        called, created = when(row.get("first_call")), when(old.get("created_at") or row.get("created_at"))
        if not called or not created or old.get("first_call_at"):
            continue
        if called >= created:
            out.append({"id": row["id"], "at": stamp(called)})
    return out


def call_id(call: dict) -> str:
    """The id Zenrad's own upload page gives a call, so the same call is never stored twice."""
    return "auto|%s|%s.000Z|%s" % (call["lead_id"], call["call_time"][:-1], call["agent"].lower())


def call_changes(rows: list[dict], have: dict[str, dict]) -> tuple[list[dict], dict]:
    """New calls, and known calls whose result or length changed. Someone renamed in TeleCRM comes back under the new
    name for old calls too: the same lead and second is the same call, and keeps the id it has."""
    same_call, same_agent, out, seen = {}, {}, [], set()
    for known in have:
        parts = known.split("|", 3)
        if len(parts) == 4:
            same_call.setdefault((parts[1], parts[2]), known)
            same_agent.setdefault((parts[2], parts[3]), known)
    counts = {"new": 0, "changed": 0, "under_another_lead": 0}
    for row in rows:
        call = {"lead_id": row["lead_id"], "call_time": stamp(when(row["call_time"])), "agent": blank(row.get("agent")),
                "outcome": blank(row.get("outcome")), "direction": blank(row.get("direction")),
                "duration_seconds": str(int(float(blank(row.get("duration")) or 0)))}
        if not call["call_time"] or not LEAD_ID.fullmatch(call["lead_id"]):
            continue
        cid = call_id(call)
        _, lead, moment, agent = cid.split("|", 3)
        if cid not in have:
            cid = same_call.get((lead, moment), cid)
        if cid in seen:
            continue
        seen.add(cid)
        old = have.get(cid)
        if old:
            if int(old["duration_seconds"] or 0) == int(call["duration_seconds"]) and call["outcome"] in ("", blank(old["outcome"])):
                continue
            counts["changed"] += 1
        elif agent and (moment, agent) in same_agent:  # two leads were merged: the call is already there under the other one
            counts["under_another_lead"] += 1
            continue
        else:
            counts["new"] += 1
        out.append({"id": cid, **{k: v for k, v in call.items() if v}})
    return out, counts


def bulk_sends(rows: list[tuple[str, str, datetime | None]], now: datetime) -> list[dict]:
    """The WhatsApp messages to many of the last weeks, from (lead ID, its batch names, its last outgoing WhatsApp message). A name
    without a time: the message went out when the first of its leads (after the earliest 5%) got one on that day."""
    ids, outs, about = {}, {}, {}
    for lead_id, batches, out in rows:
        if not LEAD_ID.fullmatch(lead_id or ""):
            continue
        for batch in {" ".join(part.split()) for part in str(batches or "").split(",")}:
            if batch not in about:
                found, about[batch] = BULK_RX.fullmatch(batch), None
                if found and len(batch) <= 300:
                    name, day, month, year, hour, minute, second, more = found.groups()
                    try:
                        sent = datetime(int(year), int(month), int(day), int(hour or 0), int(minute or 0), int(second or 0), tzinfo=INDIA)
                    except ValueError:
                        continue
                    if now - timedelta(days=BULK_DAYS) <= sent <= now:
                        about[batch] = {"batch": batch, "name": name.strip()[:200] or None, "part": more.strip()[:200] or None, "sent": sent, "timed": bool(hour)}
            if about[batch]:
                ids.setdefault(batch, set()).add(lead_id)
                if out and out.astimezone(INDIA).date() == about[batch]["sent"].date():
                    outs.setdefault(batch, []).append(out)
    result = []
    for batch, members in ids.items():
        one = about[batch]
        times = sorted(outs.get(batch, []))
        if not one["timed"] and len(times) >= 20:
            one["sent"] = times[len(times) // 20]
        result.append({"batch": batch, "name": one["name"], "part": one["part"], "sent_at": stamp(one["sent"]), "ids": sorted(members)})
    return sorted(result, key=lambda one: (one["sent_at"], one["batch"]))


def places() -> list[tuple[str, type[Zenrad], str, str]]:
    """The databases that are set up: name, kind, address, key."""
    kinds = (("supabase", Zenrad, "ZENRAD_URL", "ZENRAD_KEY"), ("cloudflare", OnCloudflare, "ZENRAD_SITE", "ZENRAD_SITE_KEY"))
    found = [(name, kind, os.environ.get(url, ""), os.environ.get(key, "")) for name, kind, url, key in kinds]
    return [place for place in found if place[2] and place[3]]


def feed(adapter: str, work) -> dict:
    """Run one update for each database and tell it how it went. Always returns reports with counts only; never raises. A
    problem with one does not touch the other."""
    reports = {name: feed_one(adapter, work, kind, url, key) for name, kind, url, key in places()}
    return {"result": "not set up"} if not reports else next(iter(reports.values())) if len(reports) == 1 else reports


def feed_one(adapter: str, work, kind: type[Zenrad], url: str, key: str) -> dict:
    zenrad = None
    try:
        place = kind(url, key)
        place.check()
        zenrad = place  # from here on it is known to be Zenrad, and hears how it went
        done, report = work(zenrad)
        zenrad.record(adapter, True, done)
        return {"result": "updated", "leads_changed": done["leads"], "calls_changed": done["calls"], **report, **zenrad.messages()}
    except Exception as e:
        reason = str(e) if isinstance(e, FeedError) else "unexpected problem (%s)" % type(e).__name__
        if zenrad is not None:
            try:
                zenrad.record(adapter, False, {"leads": 0, "calls": 0}, reason)
            except FeedError:
                pass
        return {"result": "not updated", "reason": reason}


def feed_leads(adapter: str, rows: list[dict], clean_name, from_list: bool = False, sends: list[dict] | None = None) -> dict:
    def work(zenrad: Zenrad):
        usable = {row["id"]: row for row in rows if LEAD_ID.fullmatch(row.get("id") or "")}
        no_id = [row for row in rows if not LEAD_ID.fullmatch(row.get("id") or "")]
        found = find_ids(no_id, zenrad, clean_name, set(usable)) if from_list and no_id else []
        usable.update((row["id"], row) for row in found)
        have = zenrad.leads(list(usable))
        leads = as_exported(list(usable.values()), have, zenrad.projects) if from_list else list(usable.values())
        done = zenrad.send(lead_changes(leads, have, clean_name, from_list, zenrad.more), [])
        marks = first_call_marks(leads, have)
        for i in range(0, len(marks), SEND_LEADS):
            done["leads"] += zenrad.mark(marks[i:i + SEND_LEADS])
        report = {"leads_new_to_zenrad": len(usable) - len(have), "first_calls_marked": len(marks),
                  "without_telecrm_id": len(no_id) - len(found), "found_by_name_and_minute": len(found)}
        if sends and isinstance(zenrad, OnCloudflare):
            try:  # the leads are in: a problem here must not turn that into a failed update
                report["whatsapp_lists_added"] = zenrad.bulk(sends)
            except (FeedError, KeyError, TypeError, ValueError) as e:
                report["whatsapp_lists_added"] = str(e) if isinstance(e, FeedError) else "unexpected answer"
        return done, report
    return feed(adapter, work)


def feed_calls(adapter: str, rows: list[dict], now: datetime) -> dict:
    def work(zenrad: Zenrad):
        newest = zenrad.newest_call()
        since = now - timedelta(days=CALL_DAYS)
        if newest:
            since = min(since, newest - timedelta(days=3))
        since = max(since, now - timedelta(days=MAX_CALL_DAYS)).astimezone(timezone.utc).replace(microsecond=0)
        recent = [row for row in rows if (when(row["call_time"]) or since) >= since]
        calls, counts = call_changes(recent, zenrad.calls(since))
        return zenrad.send([], calls), {"compared": len(recent), **counts}
    return feed(adapter, work)


def history_rows(kind: str, rows: list[dict], now: datetime) -> list[dict]:
    """The rows as Zenrad takes them. Without a lead, or without a time that can be, a row says nothing. An email address or a
    long number in a name or a title is left out. TeleCRM lists some messages twice: they count once, with the later word."""
    out: dict = {}
    for row in rows:
        lead, at = str(row.get("lead") or "").strip().lower(), row.get("at")
        if not LEAD_ID.fullmatch(lead) or not at or at > now:
            continue
        words = {key: "" if PRIVATE.search(blank(value)) else blank(value)[:200] for key, value in row.items() if key not in ("lead", "at", "incoming")}
        one = {"lead": lead, "at": stamp(at), **words}
        if kind == "whatsapp":
            one["incoming"] = str(row["incoming"]).strip().lower().startswith("incoming")
            key = (lead, one["at"], one["incoming"], one["template"], one["campaign"])
            if key in out and rank(out[key]["status"]) >= rank(one["status"]):
                continue
        else:
            key = tuple(one.values())
        out[key] = one
    return list(out.values())


def rank(status: str) -> int:
    return DELIVERY.index(status) if status in DELIVERY else 0


def feed_history(kind: str, rows: list[dict], now: datetime) -> dict:
    """Send what happened to the leads to Zenrad's own server: everything the first time, then the last days. Never raises."""
    place = next((p for p in places() if p[1] is OnCloudflare), None)
    if not place:
        return {"result": "not set up"}
    try:
        zenrad = place[1](place[2], place[3])
        zenrad.check()
        newest = when(zenrad.ask("history-state", {}).get(kind))
        clean = history_rows(kind, rows, now)
        since = stamp(newest - timedelta(days=HISTORY_DAYS[kind])) if newest else ""
        recent = [row for row in clean if row["at"] >= since]
        changed = zenrad.history(kind, recent)
        try:
            zenrad.ask("history-done", {})  # Zenrad works out its history screen now, so that nobody waits for it
        except FeedError:  # right after a long list its database can be busy (seen 27 Dec 2026): once more, a little later
            time.sleep(REST_S)
            zenrad.ask("history-done", {})
        return {"result": "updated", "usable": len(clean), "sent": len(recent), "new_or_changed": changed}
    except Exception as e:
        return {"result": "not updated", "reason": str(e) if isinstance(e, FeedError) else "unexpected problem (%s)" % type(e).__name__}
