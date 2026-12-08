#!/usr/bin/env python3
"""Daily assignment/exam truth check. Built 2026-10-25 after the STRAT 392
midterm was missed: the dashboard only knew about Canvas rows, so a 150-point
Testing Center exam that existed only in the syllabus was invisible.

Four checks, run against live sources rather than against each other:
  1. TESTING CENTER  exams with a blank score past their close date (MISSED),
                     and upcoming unscored exams with their real window.
  2. CANVAS          assignments due in the next N days with points > 0 and no
                     submission; flags any that no ledger row covers.
  3. DATE DRIFT      ledger rows whose date disagrees with the source by > 1 day.
  4. ZERO WATCH      items already graded 0 with no submission, so a silent zero
                     never sits unnoticed.

Read-only. Canvas uses the personal token (GET only). The Testing Center read
attaches to the canonical headless Chrome and is skipped if it is not reachable.

Usage: assignment_audit.py [--days 21] [--json PATH] [--strict]
Exit 1 with --strict when anything MISSED or MISSING FROM LEDGER is found.
"""
import argparse
import asyncio
import datetime
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

try:
    from zoneinfo import ZoneInfo
    MTN = ZoneInfo("America/Denver")
except Exception:  # pragma: no cover
    MTN = None


def mtn_day(value):
    """Mountain calendar date from a Canvas UTC timestamp (2026-11-04 fix).

    Every Canvas due_at is UTC, so "11:59pm Mountain" lands on the next UTC
    day. Slicing the UTC date made the audit report (and the Closing soon
    table) one day late, and would also have written the wrong day into
    calendar alerts.
    """
    s = str(value or "")
    if not s:
        return ""
    if "T" not in s:
        return s[:10]
    try:
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return s[:10]
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    if MTN is not None:
        return dt.astimezone(MTN).date().isoformat()
    return dt.date().isoformat()  # pragma: no cover

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DATA = os.path.join(ROOT, "data")
HOME = os.path.expanduser("~")
AGENT = os.path.join(HOME, "Desktop", "school agent")

COURSES = {
    "hrm391-automation": ("HRM 391", 37899, "HRM391001"),
    "is515-automation": ("IS 515", 38674, "IS515002"),
    "pse390-automation": ("PSE 390", 38958, "PSE390009"),
    "rel-c-333-automation": ("REL C 333", 38438, "REL C 333006"),
    "strat392-automation": ("STRAT 392", 39131, "STRAT392002"),
}
# Learning Suite / MyEducator courses keep their schedule in .state/grades.json
LS_COURSES = {"econ110-automation": "ECON 110", "fin201-automation": "FIN 201"}
BASE = os.environ.get("CANVAS_BASE", "https://byu.instructure.com").rstrip("/")
CLOSING_DAYS = 3   # "closing soon" horizon: anything worth points still
                   # unsubmitted inside this many days is reported daily
# Submission types that a person can actually file online. An item whose only
# type is none/on_paper is graded in the room, so it stays "unsubmitted" in
# Canvas forever by design (REL C 333 Padlet and attendance rows do exactly
# this) and must not be reported as an about-to-be-missed online item.
ONLINE_TYPES = {"online_upload", "online_quiz", "online_text_entry",
                "online_url", "external_tool", "basic_lti_launch",
                "student_annotation", "media_recording", "online_discussion"}


def token():
    t = os.environ.get("CANVAS_TOKEN")
    if t:
        return t
    env = os.path.join(AGENT, "mcom", ".env")
    if os.path.exists(env):
        for line in open(env):
            if line.strip().startswith("CANVAS_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def api(path, tok):
    out, url = [], BASE + path
    while url:
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + tok})
        r = urllib.request.urlopen(req, timeout=60)
        d = json.load(r)
        out.extend(d if isinstance(d, list) else [d])
        url = None
        for part in r.headers.get("Link", "").split(","):
            if 'rel="next"' in part:
                url = part.split(";")[0].strip().strip("<>")
    return out


def load_json(name, default=None):
    p = os.path.join(DATA, name)
    if not os.path.exists(p):
        return default
    with open(p) as f:
        return json.load(f)


def words(s):
    return set(re.sub(r"[^a-z0-9 ]+", " ", str(s).lower()).split())


STOP = {"quiz", "week", "class", "reading", "assignment", "assessment", "the",
        "and", "for", "pre", "post", "study", "padlet", "sharing", "check",
        "part", "group", "project", "mid", "term", "final", "exam", "attendance",
        "online", "inclass", "what", "with", "from"}


_ORDINAL_Q = (r"(unit|week|wk|exam|quiz|topic|part|module|milestone|"
              r"checkpoint|chapter|ch|round|set)[\s_\-]*#?[\s_\-]*(\d{1,2})")


def ordinal_conflict(a, b):
    """True when both strings number the same thing differently. words() strips
    digits, so 'Unit 1 Mid-term Checkpoint' and 'Unit 2 Mid-term Checkpoint'
    look identical; the numbers have to be compared explicitly."""
    def nums(t):
        out = {}
        for q, n in re.findall(_ORDINAL_Q, str(t or "").lower()):
            out.setdefault(q, set()).add(int(n))
        return out
    A, B = nums(a), nums(b)
    return any(A[q] != B[q] for q in set(A) & set(B))


_SECTION = r"^\s*(\d{1,2})\.(\d{1,2})\b"


def section_conflict(a, b):
    """Two different "N.M" section numbers are different work (2026-11-12).

    IS 515 names every item "N.M ..."; "7.8 Data Tables and Lists Assessment"
    and "17.9 Importing and Cleaning Data Assessment" share "data" and
    "assessment", which paired them and reported a false 20-point date drift.
    """
    ma, mb = re.match(_SECTION, str(a or "")), re.match(_SECTION, str(b or ""))
    if not ma or not mb:
        return False
    return (int(ma.group(1)), int(ma.group(2))) != (int(mb.group(1)), int(mb.group(2)))


def score_match(ledger_title, ledger_key, name):
    """Distinctive-token overlap. One shared token is not enough: 'Cost Curve'
    once matched 'INDUSTRY_5FORCES' and produced 100 phantom drifts."""
    tw = {w for w in words(str(ledger_title) + " " + str(ledger_key))
          if w not in STOP and not w.isdigit() and len(w) >= 4}
    nw = {w for w in words(name) if w not in STOP and not w.isdigit() and len(w) >= 4}
    common = tw & nw
    strong = {w for w in common if len(w) >= 6}
    score = len(common) + len(strong)
    blob = str(ledger_title) + " " + str(ledger_key)
    m = re.match(r"\s*(\d{1,2})/(\d{1,2})\b", str(name or ""))
    if m:
        a, b = m.group(1), m.group(2)
        if re.search(r"(?<![0-9])(%s)[_/\-. ](%s)(?![0-9])" % (a, b), blob):
            score += 4
    for sec in re.findall(r"\b(\d{1,2}\.\d{1,2})\b", str(name or "")):
        if sec.replace(".", ".") in blob or sec.replace(".", "_") in blob:
            score += 4
    return score


def matches(ledger_title, ledger_key, name):
    return score_match(ledger_title, ledger_key, name) >= 2


def _dashboard_pair(x, row):
    """Mirror build.py's ledger<->Canvas pairing for a single row.

    The narrow score_match above needs a distinctive token, so a Canvas name
    like "Exam 2" or "9/10 - Attendance Check" scored 0 against a row that
    plainly exists (IS_EXAM2, ATTENDANCE_CHECK_0910) and the ledger-gap net
    reported work that was already tracked (2026-11-12). The dashboard's own
    matcher is the authority for "does a row cover this item", so reuse it.
    """
    try:
        import build as B  # same directory, no side effects on import
    except Exception:
        return False
    name = x.get("name") or ""
    title = B.title_from(row.get("key"), row.get("note"))
    blob = str(title) + " " + str(row.get("key") or "")
    if B.ordinal_conflict(name, blob):
        return False
    if getattr(B, "section_conflict", section_conflict)(name, blob):
        return False
    nw, bw = B.words(name), B.words(blob)
    if not nw or not bw:
        return False
    if B.overlap_count(nw, bw) == 0:
        return False
    gday = mtn_day(x.get("due_at") or x.get("lock_at"))
    dbon = B.day_bonus(gday, (row.get("date") or "")[:10])
    if gday and not dbon and (len(str(title).split()) > 6 or
                              B.overlap_count(nw, bw) < 3):
        return False
    return True


def _repo_parents():
    """Folders that may hold the sibling repos, in priority order.

    The Mac keeps the school folder on the Desktop; the self-hosted runner
    keeps every repo under ~/school-repos. Hardcoding only the Desktop path
    left the Testing Center read dead on the runner (2026-11-28: audit.json
    carried testing-center-not-available-here every day), which silently
    disabled the net built after the missed STRAT 392 midterm.
    """
    out = []
    for p in (os.path.dirname(ROOT), os.path.join(HOME, "school-repos"), AGENT):
        if p and p not in out and os.path.isdir(p):
            out.append(p)
    return out


def _healer_scripts():
    for parent in _repo_parents():
        d = os.path.join(parent, "school-healer", "scripts")
        if os.path.isfile(os.path.join(d, "testing_center.py")):
            return d
    return None


PROFILE = (os.environ.get("CHROME_PROFILE_DIR")
           or os.path.expanduser("~/.cache/chrome-devtools-mcp/chrome-profile"))


def _port_alive(port):
    if not port:
        return False
    try:
        urllib.request.urlopen("http://127.0.0.1:%s/json/version" % port,
                               timeout=3).read()
        return True
    except Exception:
        return False


def _profile_port():
    """The debug port a running Chrome on the shared SSO profile chose."""
    try:
        with open(os.path.join(PROFILE, "DevToolsActivePort")) as f:
            return f.read().split()[0].strip()
    except Exception:
        return None


def _ensure_browser():
    """Attach (or start) a headless Chrome before a CDP read.

    Only ever uses ensure_browser.sh, which is idempotent, headless, and
    refuses to put a second Chrome on the shared SSO profile. If a Chrome is
    already on that profile under a different debug port (the runners use
    9240-9246), its DevToolsActivePort file is used instead of fighting it.
    """
    port = os.environ.get("CDP_PORT") or "9222"
    if _port_alive(port):
        return True
    pp = _profile_port()
    if _port_alive(pp):
        os.environ["CDP_PORT"] = pp
        return True
    for parent in _repo_parents():
        try:
            entries = sorted(os.listdir(parent))
        except OSError:
            continue
        for repo in entries:
            sh = os.path.join(parent, repo, "scripts", "ensure_browser.sh")
            if not os.path.isfile(sh):
                continue
            try:
                subprocess.run(["bash", sh], timeout=120,
                               stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
            except Exception:
                continue
            # Chrome needs 10-20s to open DevTools on a loaded host; give it
            # 45s so a busy morning is not read as "no browser".
            for _ in range(45):
                if _port_alive(port):
                    return True
                time.sleep(1)
            pp = _profile_port()
            if _port_alive(pp):
                os.environ["CDP_PORT"] = pp
                return True
            return False
    return False


def testing_center(term="20265"):
    try:
        d = _healer_scripts()
        if not d:
            return {"error": "testing-center-helper-missing (no "
                             "school-healer/scripts/testing_center.py next to "
                             "this repo)"}
        if not _ensure_browser():
            return {"error": "testing-center-no-chrome (could not reach a "
                             "headless DevTools port)"}
        sys.path.insert(0, d)
        import testing_center as tc  # noqa: E402
        return asyncio.run(tc.gather(term, tc.COURSES))
    except ModuleNotFoundError as e:
        # A GitHub-hosted runner has no school folder and no Chrome, so the
        # Testing Center read cannot happen there. Say so plainly: the exam
        # registry fallback below is then the expected path, not a failure.
        return {"error": "testing-center-not-available-here (%s)" % e}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


def parse_date(s):
    m = re.match(r"([A-Z][a-z]{2}) (\d{1,2}), (\d{4})", s or "")
    if not m:
        return None
    try:
        return datetime.datetime.strptime(" ".join(m.groups()), "%b %d %Y").date()
    except ValueError:
        return None


def parse_dt(s):
    m = re.match(r"([A-Z][a-z]{2}) (\d{1,2}), (\d{4}) (\d{1,2}):(\d{2}) (AM|PM)", s or "")
    if not m:
        return None
    dt = datetime.datetime.strptime("%s %s %s %s:%s %s" % m.groups(), "%b %d %Y %I:%M %p")
    return dt


def sync_alerts(windows, extra_missing=None):
    """Any unscored Testing Center exam that has a real window becomes a
    calendar alert, so a syllabus-only exam can never be invisible again."""
    reg = os.path.join(AGENT, "scripts", "in_person_required.json")
    if not os.path.exists(reg):
        return 0
    d = json.load(open(reg))
    items = d.get("items") or []
    added = 0
    for w in list(windows) + list(extra_missing):
        start, end = parse_dt(w.get("opens")), parse_dt(w.get("closes"))
        if not start or not end:
            continue
        dup = False
        for it in items:
            try:
                s0 = datetime.datetime.fromisoformat(it["start"])
            except Exception:
                continue
            if it.get("course") == w["course"] and abs((s0 - start).days) <= 1:
                dup = True
                break
        if dup:
            continue
        slug = re.sub(r"[^a-z0-9]+", "-", (w["course"] + "-" + str(w["test"]))).strip("-")[:40].lower()
        items.append({
            "id": "tc-%s-%s" % (slug, end.date().isoformat()),
            "course": w["course"],
            "title": "%s %s (Testing Center)" % (w["course"], w["test"] or "exam"),
            "points": 0,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "location": "BYU Testing Center",
            "status": "upcoming",
            "note": "Added automatically from the live Testing Center schedule on %s. Closes %s."
                    % (datetime.date.today().isoformat(), w.get("closes")),
            "source": "testing.byu.edu /my-exams (assignment_audit.py --sync-alerts)",
        })
        added += 1
    if added:
        d["items"] = items
        json.dump(d, open(reg, "w"), indent=1)
        subprocess = __import__("subprocess")
        subprocess.run([sys.executable, os.path.join(AGENT, "scripts", "exam_alerts.py"), "sync"],
                       capture_output=True, text=True, timeout=300)
    return added


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=21)
    ap.add_argument("--json", default=os.path.join(DATA, "audit.json"))
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--sync-alerts", action="store_true",
                    help="add any new unscored Testing Center exam to the alert registry")
    a = ap.parse_args()
    today = datetime.date.today()

    findings = {"generated": today.isoformat(), "missed": [], "exam_windows": [],
                "missing_from_ledger": [], "date_drift": [], "zero_watch": [],
                "closing_soon": [], "ledger_gaps": []}

    # 1. Testing Center
    tc = testing_center()
    # Registry of exams that do not live in the Testing Center (Canvas,
    # take-home, syllabus-only). Loaded once so a working Testing Center read
    # cannot hide them, and so a resolved make-up is not reported as missed.
    def load_registry():
        reg = os.path.join(AGENT, "scripts", "in_person_required.json")
        if not os.path.exists(reg):
            reg = os.path.join(DATA, "exam_registry.json")
        try:
            return json.load(open(reg)).get("items") or []
        except Exception:
            return []

    def words(s):
        return {w for w in re.findall(r"[a-z]+", str(s or "").lower())
                if len(w) >= 4 and w not in ("exam", "test", "final", "canvas",
                                             "testing", "center", "part")}

    def resolved_missed(course, test):
        """A blank Testing Center score is not a miss if the registry records
        the sitting as done (the STRAT 392 emailed make-up, 2026-11-02)."""
        tw = words(test)
        for it in registry:
            if it.get("status") != "done" or str(it.get("course")) != str(course):
                continue
            if tw & words((it.get("title") or "") + " " + (it.get("note") or "")):
                return True
        return False

    registry = load_registry()
    reg_windows = []
    for it in registry:
        if it.get("kind") != "exam":
            continue
        try:
            start = datetime.datetime.fromisoformat(it["start"])
            end = datetime.datetime.fromisoformat(it["end"])
        except Exception:
            continue
        if end.date() < today:
            continue
        reg_windows.append((it, start, end))

    if "error" in tc:
        findings["testing_center_error"] = tc["error"]
        findings["exam_windows_source"] = "registry"
        for it, start, end in reg_windows:
            findings["exam_windows"].append({
                "course": it.get("course"),
                "test": it.get("title"),
                "opens": start.strftime("%b %d, %Y %I:%M %p"),
                "closes": end.strftime("%b %d, %Y %I:%M %p"),
                "score": "",
                "source": "registry"})
    else:
        findings["exam_windows_source"] = "testing-center"
        seen = set()
        for course, rows in (tc.get("exams") or {}).items():
            for r in rows:
                name = r.get("test") or "(unnamed, opens %s)" % r.get("opens")
                closes = parse_date(r.get("closes"))
                if name.startswith("(unnamed") and closes:
                    for it, _s, _e in reg_windows:
                        if it.get("course") == course and _e.date() == closes:
                            name = it.get("title") or name
                            break
                score = (r.get("score") or "").strip()
                rec = {"course": course, "test": name,
                       "opens": r.get("opens"), "closes": r.get("closes"),
                       "score": score}
                if score:
                    continue
                if closes and closes < today:
                    if not resolved_missed(course, name):
                        findings["missed"].append(rec)
                elif closes:
                    findings["exam_windows"].append(rec)
                    seen.add((course, closes))
        # Merge registry exams the Testing Center does not carry (Canvas,
        # take-home, syllabus-only) or has not posted yet. Same course + close
        # day means the live row already covers it (FIN 201's row is unnamed).
        for it, start, end in reg_windows:
            if (it.get("course"), end.date()) in seen:
                continue
            findings["exam_windows"].append({
                "course": it.get("course"),
                "test": it.get("title"),
                "opens": start.strftime("%b %d, %Y %I:%M %p"),
                "closes": end.strftime("%b %d, %Y %I:%M %p"),
                "score": "",
                "source": "registry"})
            findings["exam_windows_source"] = "testing-center + registry"

    # 2/3/4. Canvas + ledger
    for repo, (label, cid, _code) in COURSES.items():
        ledger = (load_json(repo + ".json") or {}).get("rows") or []
        try:
            asns = api("/api/v1/courses/%d/assignments?per_page=100&include[]=submission" % cid,
                       token())
        except Exception as e:
            findings.setdefault("canvas_errors", []).append({repo: str(e)[:120]})
            continue
        for x in asns:
            # The real deadline: due_at, falling back to lock_at. HRM 391 Unit 1
            # Mid-term Checkpoints carried due_at=null and only a lock_at, so the
            # old `not due: continue` made them permanently invisible here and
            # they closed unnoticed on 2026-10-07. A lock_at-only quiz closes
            # mid-day, not at 11:59pm.
            due = mtn_day(x.get("due_at"))
            lock = mtn_day(x.get("lock_at"))
            lock_only = not due and bool(lock)
            due = due or lock
            pts = x.get("points_possible") or 0
            sub = x.get("submission") or {}
            state = sub.get("workflow_state")
            score = sub.get("score")
            if not x.get("published", True) or pts <= 0:
                continue
            covered = False
            drift = None
            best = None
            for row in ledger:
                key_s = str(row.get("key") or "")
                if re.search(r"(^|_)(SETUP|RECON)", key_s):
                    continue  # bookkeeping rows never cover a graded item
                # An exact Canvas id in the row note beats any name overlap. The
                # Unit 2 Observation Notebook (1518004) and the Unit 1 one
                # (1505959) share almost every word, so name overlap alone
                # reported a false date drift between them.
                ids = set(re.findall(r"Canvas\s+(\d+)", str(row.get("note") or "")))
                if str(x.get("id")) in ids:
                    best = (100, row)
                    break
                # A row that names a DIFFERENT Canvas id cannot cover this item
                # (2026-11-12). EXAM1's note carries "Canvas 1508899", yet it
                # attached to the Unit 2 Exam (1520006) by name overlap and put a
                # false date drift on the dashboard for an exam already graded.
                if ids:
                    continue
                if ordinal_conflict(x.get("name"),
                                    str(row.get("note") or "") + " " + key_s):
                    continue
                if section_conflict(x.get("name"),
                                    str(row.get("note") or "") + " " + key_s):
                    continue
                sc = score_match(row.get("note"), row.get("key"), x.get("name"))
                if sc >= 2 and (best is None or sc > best[0]):
                    best = (sc, row)
                elif _dashboard_pair(x, row) and (best is None or best[0] < 2):
                    best = (1, row)
            if best is None and due:
                # LEDGER GAP (2026-11-12). missing_from_ledger below only covers
                # items that are still unsubmitted and upcoming, so a graded item
                # with no ledger row was invisible forever: the HRM 391 Unit 2
                # Exam (100 pts, taken Nov 6, 68/100) never existed on the
                # dashboard. Report every dated, points-bearing Canvas item that
                # no ledger row names, whatever its state.
                findings["ledger_gaps"].append({
                    "course": label, "assignment": x.get("name"),
                    "due": due, "points": pts, "canvas_id": x.get("id"),
                    "state": state, "score": score})
            if not due:
                continue
            dd = datetime.date.fromisoformat(due)
            deadline_kind = "locks" if lock_only else "due"
            if best is not None:
                row = best[1]
                covered = True
                rd = (row.get("date") or "")[:10]
                status = str(row.get("status") or "")
                # A graded row cannot drift: there is nothing left to act on.
                # A ledger date EARLIER than the Canvas due date is the
                # day-before convention (the runner must finish 24h early), so
                # it is safe and must not be reported. Only a ledger date that
                # is LATER than the due date, or wildly early (probably a
                # typo), is worth a warning (2026-12-08: abs() flagged the
                # deliberate early scheduling of the STRAT journals).
                if re.match(r"^\d{4}-\d{2}-\d{2}$", rd) and status != "done" \
                        and score is None:
                    off = (datetime.date.fromisoformat(rd) - dd).days
                    if pts >= 20 and (off > 1 or off < -14):
                        drift = {"course": label, "assignment": x.get("name"),
                                 "canvas_due": due, "ledger_date": rd,
                                 "days_off": off,
                                 "ledger_key": row.get("key")}
            if drift:
                findings["date_drift"].append(drift)
            if today <= dd <= today + datetime.timedelta(days=a.days):
                if state in (None, "unsubmitted") and not covered:
                    findings["missing_from_ledger"].append({
                        "course": label, "assignment": x.get("name"),
                        "due": due, "points": pts, "canvas_id": x.get("id"),
                        "deadline_kind": deadline_kind})
                # CLOSING SOON safety net: independent of ledger coverage.
                # A row that is ledgered, or parked as manual, or already marked
                # done can still be unsubmitted in Canvas. Anything worth points
                # that is still unsubmitted with its real deadline inside three
                # days is reported every day until it is actually submitted, so
                # a low-point lock-only quiz cannot slip past again the way the
                # Unit 1 Mid-term Checkpoints did.
                in_person = (best is not None
                             and str(best[1].get("status") or "") == "blocked_inperson")
                online = bool(ONLINE_TYPES & set(x.get("submission_types") or []))
                # An in-person row belongs here too (2026-11-11). The HRM 391
                # Unit 1 Mid-term Checkpoints locked at 11:00am and never once
                # showed up in this list, because they were parked as manual.
                # "The agent cannot do it" is not the same as "nobody has to".
                if state in (None, "unsubmitted") and score is None \
                        and (online or in_person) and \
                        dd <= today + datetime.timedelta(days=CLOSING_DAYS):
                    findings["closing_soon"].append({
                        "course": label, "assignment": x.get("name"),
                        "due": due, "points": pts, "canvas_id": x.get("id"),
                        "deadline_kind": deadline_kind,
                        "owner": "zack" if in_person else "agent",
                        "covered": covered,
                        "ledger_key": (best[1].get("key") if best else None),
                        "ledger_status": (best[1].get("status") if best else None)})
            nm = (x.get("name") or "").lower()
            if re.search(r"attendance|participation|clicker|passoff|check answers", nm):
                continue
            if dd < today and state == "unsubmitted" and pts > 0:
                # REL C 333 "Pre-Class Study and Padlet Sharing" is graded in
                # Padlet, so Canvas shows it unsubmitted forever and the 0 is
                # just "not graded yet". Reporting it as a zero every day is
                # noise that hides real zeros (2026-11-04).
                if re.search(r"(?i)padlet", x.get("name") or ""):
                    continue
                findings["zero_watch"].append({
                    "course": label, "assignment": x.get("name"), "due": due,
                    "points": pts, "score": score})

    # Learning Suite courses: zeros and upcoming uncovered rows come from grades.json
    for repo, label in LS_COURSES.items():
        g = load_json(repo + ".grades.json") or {}
        for r in g.get("rows") or []:
            due = mtn_day(r.get("due"))
            if not due or (r.get("points") or 0) <= 0:
                continue
            dd = datetime.date.fromisoformat(due)
            nm = (r.get("name") or "").lower()
            if re.search(r"attendance|participation|clicker|passoff|check answers|^\d+/\d+", nm):
                continue
            if dd < today and r.get("score") == 0:
                findings["zero_watch"].append({
                    "course": label, "assignment": r.get("name"), "due": due,
                    "points": r.get("points"), "score": r.get("score")})

    # report
    def show(title, rows, fmt):
        print("\n## %s (%d)" % (title, len(rows)))
        for r in rows:
            print("  " + fmt(r))

    print("AUDIT %s" % findings["generated"])
    if findings.get("testing_center_error"):
        print("  testing center unavailable:", findings["testing_center_error"])
    show("MISSED EXAMS", findings["missed"],
         lambda r: "%-10s %-40s closed %s" % (r["course"], r["test"], r["closes"]))
    show("EXAM WINDOWS (upcoming, unscored)", findings["exam_windows"],
         lambda r: "%-10s %-40s %s -> %s" % (r["course"], r["test"], r["opens"], r["closes"]))
    show("MISSING FROM LEDGER", findings["missing_from_ledger"],
         lambda r: "%-10s %-52s %s %s  %spt" % (
             r["course"], r["assignment"][:52],
             r.get("deadline_kind", "due"), r["due"], r["points"]))
    show("CLOSING SOON (unsubmitted, 3 days)", findings["closing_soon"],
         lambda r: "%-10s %-46s %s %s  %spt  ledger=%s/%s" % (
             r["course"], r["assignment"][:46],
             r.get("deadline_kind", "due"), r["due"], r["points"],
             r.get("ledger_status") or "-", r.get("ledger_key") or "none"))
    show("DATE DRIFT", findings["date_drift"],
         lambda r: "%-10s %-40s canvas %s vs ledger %s (%s)" % (
             r["course"], r["assignment"][:40], r["canvas_due"], r["ledger_date"], r["ledger_key"]))
    show("ZERO WATCH", findings["zero_watch"],
         lambda r: "%-10s %-52s due %s  %spt" % (r["course"], r["assignment"][:52], r["due"], r["points"]))

    if a.sync_alerts:
        extra = [{"course": r["course"],
                  "test": r["assignment"] + " due",
                  "opens": datetime.datetime.fromisoformat(r["due"] + "T09:00:00").strftime("%b %d, %Y 9:00 AM"),
                  "closes": datetime.datetime.fromisoformat(r["due"] + "T23:59:00").strftime("%b %d, %Y 11:59 PM")}
                 for r in findings["missing_from_ledger"]]
        added = sync_alerts(findings["exam_windows"], extra)
        print("\nregistry: %d new exam alert(s)" % added)

    with open(a.json, "w") as f:
        json.dump(findings, f, indent=1)
    print("\nwrote", a.json)
    bad = len(findings["missed"]) + len(findings["missing_from_ledger"])
    if a.strict and bad:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
