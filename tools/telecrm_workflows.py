"""What changed in TeleCRM's workflows and schedules since the last time, for the owner's Zenrad (approved 31 Dec 2026).

Every night it goes through the four lists (workflows and schedules, published and draft): name, start, on or off, and when each was saved
last. It opens the ones that were saved since they were read, the ones Zenrad does not know, and a few others in turn, so that each is read
again about once a week. Of an open one it reads what the preview shows: the blocks, their words and which line joins which. Zenrad compares.

It only looks. It signs in once with the same stops as the capture, clicks nothing but the menu, the pages of a list and the name of a
workflow, and refuses every request of the page that would change something. What it reads goes to Zenrad alone. The log is public: it
shows counts and TeleCRM's own names for kinds of blocks, never a name, a message or a setting. WORKFLOWS_DRY=1 reads and sends nothing.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import zenrad_feed  # noqa: E402
from telecrm_capture import (ALLOWED_HOSTS, CHALLENGE_HINTS, LOGIN_PATH, TRANSIENT, Stop, check_robots, pause, sign_in_once)  # noqa: E402

LISTS = [("TRIGGER", "Workflows", False), ("TRIGGER", "Workflows", True), ("SCHEDULE", "Schedules", False), ("SCHEDULE", "Schedules", True)]
MAX_PAGES, MAX_OPEN, IN_TURN, MAX_MINUTES, REST_HOURS = 30, 80, 9, 40, 12
WRITE_PATH = re.compile(r"publish(?!ed)|delete|remove|update|save|clone|create|duplicate|toggle|enable|disable|archive", re.I)
# These pages say "Access Denied" on a grey button, so only these words are a refusal of the whole page here.
REFUSED = re.compile(r"\b(too many requests|rate limit(ed)?|temporarily blocked|unusual (traffic|activity))\b", re.I)
# Words of TeleCRM's own interface: only these may stand in the log when a dry run shows how the blocks are worded.
WORDS = set("""a action active activity add added after agent ago all and answered any approved at assignee before between body button buttons by call caller calls campaign
category changed changes check click clicked connected contains created creation custom date day days delay delivered distribution duration empty equal equals event exists failed false fields field
filter first followup form from greater hot cold warm hour hours id if image in incoming interested is it language last lead leads less list lists lost matches message messages minute minutes missed modified
more name new no none not note number of off on or outgoing owner page percent phone previous project push read reason received recapture rechurn replied reply seconds select selected send sent set source
stage start status step system tag tags task template text than the time times to true type update updated user value view virtual website when with within working yes includes include exclude excludes notification creator whatsapp facebook ivr google sheet sheets webhook meta conversion api followup followups ends starts previous specific""".split())
NUMBER = re.compile(r"\+?\d(?:[ -]?\d){9,}")
MAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
AGO = re.compile(r"(\d+|[Aa]n?|few)\s*([A-Za-z]+)\s+ago(?:\s+by\s+(.+))?")
# TeleCRM writes "5m ago", "3h ago", "2d ago" and "4M ago": a capital M is a month (seen on 31 Dec 2026)
UNITS = {"M": 43200, "s": 0, "sec": 0, "second": 0, "m": 1, "min": 1, "minute": 1, "h": 60, "hr": 60, "hour": 60, "d": 1440, "day": 1440, "w": 10080, "wk": 10080, "week": 10080, "mo": 43200, "mon": 43200, "mth": 43200, "month": 43200, "y": 525600, "yr": 525600, "year": 525600}
REPORT: dict = {}
SEEN: Counter = Counter()
STEP = {"name": "start"}


def plain(text: str) -> str:
    """One line, without a mail address and with only the end of a long number: the company's own lines are told apart by it."""
    text = MAIL.sub("[mail]", " ".join((text or "").split()))
    return NUMBER.sub(lambda m: "…" + re.sub(r"\D", "", m.group())[-4:], text)


def shape(text: str) -> str:
    """How a line is worded: interface words stay, a number is a 9, and anything that could be a name, a project or a message is a box."""
    return re.sub(r"(□ ?){3,}", "□ □ ", " ".join("9" if w[0].isdigit() else w if w.lower() in WORDS or w in "%-,.:+/()&" else "□" for w in re.findall(r"[A-Za-z]+|\d+|[^\x00-\x7f\s]+|[^\w\s]", text or "")))[:140].strip()


def saved(text: str, now: datetime) -> tuple[datetime | None, str]:
    """"3h ago by A B" -> the latest moment it can mean, and who."""
    m = AGO.search(text or "")
    unit = m.group(2) if m else ""
    minutes = UNITS.get(unit, UNITS.get(unit.lower(), UNITS.get(unit.lower().rstrip("s"))))
    if minutes is None:
        return None, ""
    return now - timedelta(minutes=(int(m.group(1)) if m.group(1).isdigit() else 1) * minutes), plain(m.group(3) or "")


def check(page) -> None:
    if urlsplit(page.url).hostname not in ALLOWED_HOSTS:
        raise Stop("left the allowed host")
    if urlsplit(page.url).path.rstrip("/") == LOGIN_PATH or page.locator("input[type=password]").count():
        raise Stop("login page appeared")
    markup = page.content().lower()
    if any(h in markup for h in CHALLENGE_HINTS):
        raise Stop("CAPTCHA or human check appeared; a person must deal with it in the browser")
    if page.locator("input[autocomplete=one-time-code], input[maxlength='1']").count():
        raise Stop("verification code requested")
    if REFUSED.search(page.locator("body").inner_text(timeout=8000)):
        raise Stop("access denied or rate limit")


def guard(route) -> None:
    """Whatever the page does by itself: nothing that changes something leaves this browser."""
    q = route.request
    refuse = q.method in ("PUT", "PATCH", "DELETE") or (q.method == "POST" and bool(WRITE_PATH.search(urlsplit(q.url).path)))
    SEEN["refused" if refuse else "let through"] += 1
    if refuse:
        route.abort()
    else:
        route.continue_()


def go(page, name: str) -> bool:
    rx = re.compile(rf"^\s*{name}\s*$", re.I)
    for loc in (page.get_by_role("link", name=rx), page.get_by_role("button", name=rx), page.get_by_text(rx)):
        for i in range(min(loc.count(), 6)):
            if loc.nth(i).is_visible():
                loc.nth(i).click(timeout=10000)
                pause(page, 4, 6)
                check(page)
                return True
    return False


ROW = "app-flowchart-table-row"
ROWS_JS = r"""() => [...document.querySelectorAll('app-flowchart-table-row')].map(r => { const t = (s) => { const e = r.querySelector(s); return e ? (e.textContent || '').replace(/\s+/g, ' ').trim() : ''; }, sw = r.querySelector('input[role=switch]');
  const ev = [...r.querySelectorAll('.trigger-events-container > span.flex, .trigger-events-container > .ng-star-inserted')].map(e => (e.textContent || '').replace(/\s+/g, ' ').trim()).filter(Boolean);
  return {name: t('.table-name'), starts: ev.length ? [...new Set(ev)] : [t('.trigger-event')], on: sw ? sw.checked : null, saved: t('.status-update-info') || t('.table-time'), by: (r.querySelector('.table-author [title]') || {getAttribute: () => ''}).getAttribute('title') || '', runs: t('.table-stats')}; })"""
PAGER_JS = r"""() => { const p = document.querySelector('.pagination-container'); if (!p) return null; const m = /(\d+)\s*[-\u2013]\s*(\d+)\s+of\s+(\d+)/.exec(p.textContent || ''), r = p.querySelector('.icon-chevron-right'), l = p.querySelector('.icon-chevron-left');
  return {from: m ? +m[1] : 0, to: m ? +m[2] : 0, all: m ? +m[3] : 0, next: !!r && !r.classList.contains('disabled'), back: !!l && !l.classList.contains('disabled')}; }"""
# A block's words the way the preview shows them: hidden menus are left out, a caller is written with the whole name, a field with its value.
GRAPH_JS = r"""() => { const nodes = [...document.querySelectorAll('app-node-summary')], box = nodes.map(n => n.getBoundingClientRect());
  const seen = e => e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden' && getComputedStyle(e).opacity !== '0';
  const words = root => { const out = []; const walk = e => { if (!seen(e) || e.matches('.sr-only, .action-title, .condition-title, .event-title, .trigger-event-label, app-flowchart-node-errors-decorator, .read-more')) return;
      if (e.matches('.teamMemberInitials')) { out.push(e.getAttribute('title') || e.textContent); return; } if (e.tagName === 'INPUT') { if (!['checkbox', 'radio', 'hidden'].includes(e.type) && e.value) out.push(e.value); else if (e.type === 'checkbox' || e.type === 'radio') { if (e.checked) out.push('[x]'); } return; }
      if (e.tagName === 'TEXTAREA') { if (e.value) out.push(e.value); return; } for (const n of e.childNodes) { if (n.nodeType === 3) { const t = n.textContent.replace(/\s+/g, ' ').trim(); if (t) out.push(t); } else if (n.nodeType === 1) walk(n); } }; walk(root); return out.join(' '); };
  const read = n => { const kind = n.firstElementChild ? n.firstElementChild.tagName.toLowerCase().replace(/^app-|-summary$/g, '') : '', title = n.querySelector('.action-title, .condition-title, .event-title');
    const parts = [...n.querySelectorAll('.filter, li, .label-wrapper')].filter(e => seen(e) && !e.parentElement.closest('.filter, li, .label-wrapper') && !e.closest('.dropdown-menu, p-overlay')), taps = [...n.querySelectorAll('app-flowchart-waca-template-button a, app-flowchart-waca-template-button button, [class*=button-card], [class*=interactive] button')].filter(seen);
    const lines = parts.length ? parts.map(words).filter(Boolean) : [], whole = words(n), errors = n.querySelector('app-flowchart-node-errors-decorator');
    return {id: n.id || '', kind, title: title ? (title.textContent || '').replace(/\s+/g, ' ').trim() : '', lines, whole, taps: taps.map(t => (t.textContent || '').replace(/\s+/g, ' ').trim()), error: errors ? (errors.textContent || '').replace(/\s+/g, ' ').trim() : '', tapAt: taps.map(t => { const b = t.getBoundingClientRect(); return b.top + b.height / 2; })}; };
  const blocks = nodes.map(read), far = (p, b) => Math.hypot(Math.max(b.left - p.x, 0, p.x - b.right), Math.max(b.top - p.y, 0, p.y - b.bottom)), near = p => { let k = -1, d = 1e9; box.forEach((b, i) => { const x = far(p, b); if (x < d) { d = x; k = i; } }); return [k, d]; };
  const lines = [...document.querySelectorAll('svg.jtk-connector')].map(v => { const p = [...v.querySelectorAll('path')].find(x => !x.classList.contains('jtk-overlay')); if (!p) return null; const m = p.getScreenCTM(), at = l => { const q = p.getPointAtLength(l).matrixTransform(m); return {x: q.x, y: q.y}; }, s = at(0), e = at(p.getTotalLength()), a = near(s), z = near(e), c = (p.getAttribute('stroke') || '').toUpperCase(), b = box[a[0]];
    let exit = c === '#1CD03F' ? 'yes' : c === '#D16464' ? 'no' : ''; const f = blocks[a[0]], side = b ? (s.x - b.left) / b.width : 1; if (!exit && f && f.taps.length && b && (side < 0.93 || side > 1.01 || a[1] > 12)) { let k = 0; f.tapAt.forEach((y, i) => { if (Math.abs(y - s.y) < Math.abs(f.tapAt[k] - s.y)) k = i; }); exit = 'tap ' + f.taps[k]; }
    return {from: a[0], to: z[0], exit, y: s.y, off: Math.round(Math.max(f && f.taps.length ? 0 : a[1], z[1]))}; }).filter(Boolean);
  blocks.forEach((b, i) => { const own = lines.filter(l => l.from === i && l.exit.startsWith('tap ')).sort((p, q) => p.y - q.y); if (new Set(own.map(l => l.exit)).size < new Set(own.map(l => Math.round(l.y))).size) { const ys = [...new Set(own.map(l => Math.round(l.y)))]; own.forEach(l => { if (ys.length === b.taps.length) l.exit = 'tap ' + b.taps[ys.indexOf(Math.round(l.y))]; else l.off = 99; }); }
    const plain = lines.filter(l => l.from === i && !l.exit).sort((p, q) => p.y - q.y); if (plain.length > 1) plain.forEach((l, n) => { l.exit = 'tap no. ' + (n + 1); }); delete b.tapAt; });  // buttons whose words cannot be read
  return {blocks, lines}; }"""


def wait_rows(page) -> None:
    for _ in range(12):
        if page.locator(ROW).count():
            return
        page.wait_for_timeout(1000)


def pager(page) -> dict:
    return page.evaluate(PAGER_JS) or {"from": 1, "to": page.locator(ROW).count(), "all": page.locator(ROW).count(), "next": False, "back": False}


def turn(page, way: str) -> None:
    was = pager(page)["from"]
    page.locator(f".pagination-container .icon-chevron-{way}").first.click(timeout=8000)
    for _ in range(15):
        page.wait_for_timeout(700)
        if pager(page)["from"] != was:
            break
    pause(page, 1.5, 3)
    check(page)


def open_list(page, menu: str, draft: bool) -> None:
    check(page)  # a login or a human check in place of the page has to be called by its name
    if not go(page, menu) and not (go(page, "Automations") and go(page, menu)):
        check(page)
        raise Stop("the menu entry was not found (page changed)")
    if draft and not go(page, "Draft"):
        raise Stop("the list of drafts was not found (page changed)")
    wait_rows(page)


def to_row(page, menu: str, draft: bool, at: int) -> None:
    """Show the page of the list that holds the row with this number. Coming back from a preview can end on the first page, or on the published ones."""
    if not page.locator(ROW).count():
        open_list(page, menu, draft)
    active = page.locator(".flowchart-nav-btn.active-btn")
    if active.count() and (active.first.inner_text().strip().lower() == "draft") != draft:
        if not go(page, "Draft" if draft else "Published"):
            raise Stop("the list of drafts was not found (page changed)")
        wait_rows(page)
    for _ in range(MAX_PAGES):
        p = pager(page)
        if p["from"] <= at <= p["to"] or not p["all"]:
            return
        turn(page, "right" if at > p["to"] else "left")
    raise Stop("a page of the list was not found (page changed)")


def read_list(page, kind: str, menu: str, draft: bool, now: datetime) -> list[dict]:
    open_list(page, menu, draft)
    rows, twice = [], Counter()
    for _ in range(MAX_PAGES):
        for r in page.evaluate(ROWS_JS):
            name = plain(r["name"])[:200]
            twice[name] += 1
            at, who = saved(r["saved"], now)
            rows.append({"list": kind + ("/DRAFT" if draft else ""), "name": name, "nth": twice[name], "starts": [plain(x) for x in r["starts"]], "on": r["on"], "saved": at.isoformat(timespec="minutes") if at else None, "by": who or plain(r["by"]),
                         "runs": int(re.sub(r"\D", "", r["runs"]) or 0) if kind == "TRIGGER" and not draft and re.search(r"\d", r["runs"]) else None, "at": len(rows) + 1})
        if not pager(page)["next"]:
            break
        turn(page, "right")
    want = pager(page)["all"]
    if want and want != len(rows):
        raise Stop("the list was not read to its end (page changed)")
    return rows


def key(r: dict) -> str:
    return f"{r['list']}|{r['name']}|{r['nth']}"


def to_open(rows: list[dict], known: dict[str, dict], now: datetime) -> list[dict]:
    """The ones that were saved since they were read, the unknown ones, then a few of the others, the longest unread first."""
    must, rest = [], []
    for r in rows:
        old = known.get(key(r))
        read = datetime.fromisoformat(old["read_at"].replace("Z", "+00:00")) if old and old.get("read_at") else None
        at = datetime.fromisoformat(r["saved"]) if r["saved"] else None
        if read is None or (at is not None and at >= read - timedelta(minutes=10)) or old.get("starts") != r["starts"]:
            must.append(r)
        else:
            rest.append((read, r))
    rest.sort(key=lambda x: x[0])
    return (must + [r for _, r in rest[:IN_TURN]])[:MAX_OPEN]


def read_one(page, r: dict) -> dict:
    """Open it by its name, wait until the picture stands still, and read it."""
    row = page.locator(ROW).nth(r["at"] - max(pager(page)["from"], 1))
    if plain(row.locator(".table-name").first.inner_text(timeout=8000))[:200] != r["name"]:
        raise Stop("the list has moved while it was read")
    row.locator(".table-name").first.click(timeout=8000)
    last, still = (-1, -1), 0
    for i in range(30):
        page.wait_for_timeout(1000)
        now = (page.locator("app-node-summary").count(), page.locator("svg.jtk-connector").count())
        still = still + 1 if now == last else 0
        last = now
        if still >= 3 and (now[0] or i >= 12) and "flowchart-preview" in page.url:
            break
    check(page)
    parts = [p for p in urlsplit(page.url).path.split("/") if p]
    if "flowchart-preview" not in parts:
        raise Stop("the preview did not open (page changed)")
    g = page.evaluate(GRAPH_JS)
    for b in g["blocks"]:
        b.update({k: plain(b[k])[:600] for k in ("title", "whole", "error")}, lines=[plain(x)[:600] for x in b["lines"]][:60], taps=[plain(x)[:60] for x in b["taps"]][:12], id=b["id"][:60])
        if " ".join(b["lines"]) == b["whole"]:  # otherwise it says more than the lines do, like the value beside the name of a field
            b.pop("whole")
    return {"key": key(r), "id": parts[parts.index("flowchart-preview") + 1][:60], "blocks": g["blocks"], "lines": [{"from": x["from"], "to": x["to"], "exit": plain(x["exit"])[:80]} for x in g["lines"]], "off": sum(x["off"] > 14 for x in g["lines"])}


def back(page) -> None:
    page.go_back(timeout=20000)
    pause(page, 2.5, 4)
    check(page)
    wait_rows(page)


def look(page, known: dict[str, dict], send) -> None:
    began, now = time.monotonic(), datetime.now(timezone.utc)
    pause(page, 4, 6)
    rows: list[dict] = []
    for kind, menu, draft in LISTS:
        STEP["name"] = "list " + kind + (" draft" if draft else "")
        rows += read_list(page, kind, menu, draft, now)
    REPORT["in the lists"] = Counter(r["list"] for r in rows)
    want = to_open(rows, known, now)
    most = int(os.environ.get("WORKFLOWS_MOST") or MAX_OPEN)
    REPORT["to open"], opened, kinds = len(want), [], Counter()
    want = want[::max(1, -(-len(want) // most))][:most]  # a smaller look takes some of every list
    for kind, menu, draft in LISTS:
        mine = [r for r in want if r["list"] == kind + ("/DRAFT" if draft else "")]
        if not mine:
            continue
        STEP["name"] = "open " + kind + (" draft" if draft else "")
        open_list(page, menu, draft)
        for r in mine:
            if time.monotonic() - began > MAX_MINUTES * 60:
                REPORT["time was up"] = True
                break
            to_row(page, menu, draft, r["at"])
            one = read_one(page, r)
            opened.append(one)
            kinds.update(b["kind"] for b in one["blocks"])
            back(page)
    REPORT.update({"opened": len(opened), "blocks": sum(len(o["blocks"]) for o in opened), "lines": sum(len(o["lines"]) for o in opened), "lines unsure": sum(o["off"] for o in opened), "empty ones": sum(not o["blocks"] for o in opened), "biggest": max([len(o["blocks"]) for o in opened] + [0]),
                   "kinds": kinds.most_common(), "without words": Counter(b["kind"] for o in opened for b in o["blocks"] if not b["lines"] and not b.get("whole")).most_common(), "exits": Counter("tap" if x["exit"].startswith("tap") else x["exit"] or "next" for o in opened for x in o["lines"]).most_common(),
                   "same kind of IDs": sum(bool(b["id"]) for o in opened for b in o["blocks"]), "minutes": round((time.monotonic() - began) / 60, 1)})
    if os.environ.get("WORKFLOWS_DRY") == "1":
        worded: dict[str, Counter] = {}
        for b in (b for o in opened for b in o["blocks"]):
            worded.setdefault(b["kind"], Counter()).update({"title: " + shape(b["title"]), *("line: " + shape(x) for x in b["lines"]), *(["whole: " + shape(b["whole"])] if b.get("whole") else []), *(["error: " + shape(b["error"])] if b["error"] else [])})
        REPORT["worded"] = {k: [f"{n}x {x}" for x, n in c.most_common(14)] for k, c in worded.items()}
        REPORT["on"] = Counter(f"{r['list']} {r['on']}" for r in rows)
        REPORT["saved unknown"] = Counter(r["list"] for r in rows if not r["saved"])
        many = Counter((i, x["from"]) for i, o in enumerate(opened) for x in o["lines"] if not x["exit"])
        REPORT["several ways on"] = Counter(opened[i]["blocks"][f]["kind"] for (i, f), n in many.items() if n > 1)
        REPORT["starts"] = Counter(shape(x) for r in rows for x in r["starts"]).most_common(30)
    for x in rows + opened:
        for extra in ("at", "off"):
            x.pop(extra, None)
    STEP["name"] = "send"
    REPORT["sent"] = send(rows, opened)


def needs_a_person(reason: str) -> bool:
    """The same stops that switch the capture off, too, when they happen there."""
    return reason.startswith(("login", "CAPTCHA", "verification code", "access denied", "the login page", "left the allowed host", "robots.txt"))


def zenrad():
    """Zenrad on Cloudflare; None in a dry run or when it is not set up."""
    if os.environ.get("WORKFLOWS_DRY") == "1":
        return None
    for _, kind, url, secret in zenrad_feed.places():
        if kind is not zenrad_feed.Zenrad:
            return kind(url, secret)
    return None


def run() -> None:
    from playwright.sync_api import sync_playwright

    user, password = os.environ.get("TELECRM_USER", ""), os.environ.get("TELECRM_PASS", "")
    if not (user and password):
        raise Stop("TELECRM_USER and TELECRM_PASS must be set")
    place = zenrad()
    if not place and os.environ.get("WORKFLOWS_DRY") != "1":
        raise zenrad_feed.FeedError("Zenrad is not set up here")  # before the sign-in: nobody would get what is read
    state = (place.ask("workflows-state", {}) or {}) if place else {}
    if state.get("at") and datetime.now(timezone.utc) - datetime.fromisoformat(state["at"].replace("Z", "+00:00")) < timedelta(hours=REST_HOURS):
        REPORT["note"] = "read already tonight"  # it starts more than once a night, in case the capture was in its way
        return
    known = {w["key"]: w for w in state.get("known", [])}

    def send(rows: list[dict], opened: list[dict]) -> str:
        if not place:
            return "nothing: a dry run"
        done: Counter = Counter()
        for i in range(0, max(len(opened), 1), 6):  # in parts; the last one closes the night, and only then something can be gone
            done.update(place.ask("workflows", {"opened": opened[i:i + 6], "rows": rows, "last": i + 6 >= len(opened), "read": len(opened)}) or {})
        return ", ".join(f"{k} {v}" for k, v in sorted(done.items()))

    check_robots()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1600, "height": 900}, accept_downloads=False, service_workers="block")
        page = context.new_page()
        try:
            sign_in_once(page, user, password)
            del user, password
            context.route("**/*", guard)
            look(page, known, send)
        finally:
            context.close()
            browser.close()


def tell(reason: str) -> None:
    """Zenrad says on its page since when nothing new came, and why."""
    try:
        place = zenrad()
        if place:
            place.ask("workflows-failed", {"error": reason})
    except zenrad_feed.FeedError:
        pass


def main() -> int:
    """Only a stop that needs a person makes the run red (GitHub sends a mail then). After anything else it is tried again in an hour or the next
    night, Zenrad's page says so, and Zenrad's own watch speaks up after three days."""
    dry = os.environ.get("WORKFLOWS_DRY") == "1"
    code = 0
    try:
        run()
        REPORT["result"] = "read"
    except Stop as e:
        REPORT.update(result="stopped", reason=str(e), at=STEP["name"])
        person = needs_a_person(str(e)) and not str(e).startswith(TRANSIENT)
        code = int(dry or person)
        tell(str(e))
        out = os.environ.get("GITHUB_OUTPUT")
        if out and person:
            with open(out, "a", encoding="utf-8") as fh:
                fh.write("pause_capture=true\n")
    except zenrad_feed.FeedError as e:
        REPORT.update(result="not sent", reason=str(e), at=STEP["name"])
        code = int(dry)
    except Exception as e:  # a message of the browser can quote the page, so only its kind
        REPORT.update(result="error", type=type(e).__name__, at=STEP["name"])
        code = int(dry)
        tell("the page was not as expected")
    REPORT["requests"] = dict(SEEN)
    print(json.dumps(REPORT, indent=1, ensure_ascii=False))
    if REPORT["result"] != "read" and not code:
        print("::warning::The workflows were not read this time.")
    return code


if __name__ == "__main__":
    sys.exit(main())
