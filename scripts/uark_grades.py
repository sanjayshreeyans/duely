#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pycryptodome>=3.20"]
# ///
"""
uark-grades — read your University of Arkansas Blackboard grades from the terminal.

Design note: this tool does NOT trust Blackboard's weighted "Overall Grade". That
number depends on whether the instructor set the gradebook's categories and weights
up correctly, and often they did not. What it gives you instead is every assignment's
raw score and points possible, with its category and due date, so the weighting can
be redone from the actual syllabus. Blackboard's own percentage is still reported,
clearly labelled, so you can see where it disagrees.

Auth: it reuses the Blackboard session already in Chrome. Nothing to type, nothing to
paste. Chrome encrypts its cookie store with a key held in the macOS Keychain, so the
first run shows a Keychain prompt that you approve yourself. The cookie is kept in
memory for the length of the run; it is never written to disk and never printed.

    uv run uark_grades.py                  # per course: category totals
    uv run uark_grades.py --detail         # every assignment
    uv run uark_grades.py --course MATH    # one course
    uv run uark_grades.py --json           # full raw data, for an AI or a script
    uv run uark_grades.py --json > grades.json
    uv run uark_grades.py --course 20104 --feedback project6   # grader comments on an item
    uv run uark_grades.py --due            # what is due in the next 14 days, local time
    uv run uark_grades.py --due 7          # ...or the next 7 days
    uv run uark_grades.py --announcements  # announcements from the last 14 days
    uv run uark_grades.py --announcements 30 --course MATH

If it says you are signed out, open https://learn.uark.edu in Chrome, sign in,
and run it again.
"""

from __future__ import annotations

import argparse
import html
import functools
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from hashlib import pbkdf2_hmac
from pathlib import Path

HOST = "learn.uark.edu"
BASE = f"https://{HOST}"
CHROME_DIR = Path.home() / "Library/Application Support/Google/Chrome"

# Blackboard labels its built-in categories with localisation keys, not words.
BUILTIN_CATEGORIES = {
    "Assignment.name": "Assignment",
    "Survey.name": "Survey",
    "Test.name": "Test",
    "Exam.name": "Exam",
    "Quiz.name": "Quiz",
    "Homework.name": "Homework",
    "Lab.name": "Lab",
    "Project.name": "Project",
    "Presentation.name": "Presentation",
    "SelfAndPeer.name": "Self and Peer",
    "Discussion.name": "Discussion",
    "Journal.name": "Journal",
    "Blog.name": "Blog",
    "Wiki.name": "Wiki",
    "SCORM.name": "SCORM",
    "NotSet.name": "Uncategorised",
}


# ---------------------------------------------------------------- Chrome cookies


@functools.lru_cache(maxsize=1)
def _safe_storage_key() -> bytes:
    """Chrome's cookie-encryption key, from the macOS Keychain.

    `security` shows its own prompt and the user approves it; the Keychain password
    itself never passes through this program.
    """
    try:
        out = subprocess.run(
            ["security", "find-generic-password", "-w",
             "-s", "Chrome Safe Storage", "-a", "Chrome"],
            capture_output=True, text=True, timeout=120,
        )
    except subprocess.TimeoutExpired:
        sys.exit("Timed out waiting for the Keychain prompt. Run again and approve it.")
    if out.returncode != 0:
        sys.exit("Could not read Chrome's cookie key from the Keychain.\n"
                 "If a prompt appeared, choose Allow, then run this again.")
    return pbkdf2_hmac("sha1", out.stdout.strip().encode(), b"saltysalt", 1003, 16)


def _decrypt(value: bytes, key: bytes) -> str:
    from Crypto.Cipher import AES

    if not value.startswith(b"v10"):
        return value.decode(errors="replace")
    plain = AES.new(key, AES.MODE_CBC, IV=b" " * 16).decrypt(value[3:])
    plain = plain[: -plain[-1]] if plain and 1 <= plain[-1] <= 16 else plain
    # Chrome 130+ prefixes the plaintext with a 32-byte hash of the cookie's domain.
    for candidate in (plain, plain[32:]):
        try:
            text = candidate.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if text.isprintable():
            return text
    return plain.decode("utf-8", errors="replace")


def blackboard_cookies() -> str:
    """A Cookie header for learn.uark.edu, read from Chrome's cookie store."""
    if not CHROME_DIR.exists():
        sys.exit(f"Chrome profile folder not found at {CHROME_DIR}")

    key = _safe_storage_key()
    best: dict[str, str] = {}
    for jar in sorted(CHROME_DIR.glob("*/Cookies")):
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "Cookies"
            shutil.copy2(jar, copy)  # the live file is locked while Chrome runs
            try:
                db = sqlite3.connect(f"file:{copy}?immutable=1", uri=True)
                rows = db.execute(
                    "SELECT name, encrypted_value FROM cookies WHERE host_key IN (?, ?)",
                    (HOST, f".{HOST}"),
                ).fetchall()
                db.close()
            except sqlite3.Error:
                continue
        found = {name: _decrypt(blob, key) for name, blob in rows}
        if len(found) > len(best):
            best = found

    if not best:
        sys.exit("No learn.uark.edu cookies found in Chrome.\n"
                 "Open https://learn.uark.edu in Chrome, sign in, then run this again.")
    return "; ".join(f"{k}={v}" for k, v in best.items())


# ---------------------------------------------------------------- Blackboard API


_LIVE: "Blackboard | None" = None


def auth_mode() -> str:
    """Where the Blackboard cookie comes from, set by GRADEBOOK_AUTH.

    "chrome" (the default): decrypt it from your own Chrome profile (macOS only).
    "profile": sign in through this app's own browser profile (browser_auth.py), which
    works on macOS and Windows and never reads your personal browser profile.
    """
    return "profile" if os.environ.get("GRADEBOOK_AUTH", "").strip().lower() == "profile" else "chrome"


def profile_cookies() -> str:
    """A Cookie header from this app's own browser profile (GRADEBOOK_AUTH=profile).

    Exits with a "signed out" message, like `blackboard_cookies`, if no session came back,
    so callers handle both modes the same way.
    """
    import browser_auth   # only in this mode: the default mode never loads it

    # launch=False: a data fetch never opens a browser window. Signing in happens only when
    # the student clicks Log in (visible) or the server's silent_login (background) runs.
    header = browser_auth.cookie_header(launch=False)
    if not header:
        sys.exit("Blackboard says you are signed out.\n"
                 "Sign in in the Gradebook browser window, then run this again.")
    return header


def session(force_new: bool = False) -> "Blackboard":
    """The one Blackboard session this process uses.

    Reusing it is the point: its cookie slides forward on every call, so a long-running
    dashboard keeps the session alive on its own clock rather than re-reading whatever
    Chrome last wrote. A session that has gone stale is replaced from Chrome (or, with
    GRADEBOOK_AUTH=profile, from this app's own browser profile), which is also where a
    fresh sign-in shows up.
    """
    global _LIVE
    if not force_new and _LIVE is not None and getattr(_LIVE, "alive", lambda: False)():
        return _LIVE
    _LIVE = Blackboard(profile_cookies() if auth_mode() == "profile" else blackboard_cookies())
    return _LIVE


class Blackboard:
    """The endpoints Blackboard Ultra's own web UI calls, used with your session."""

    # Cookies Blackboard re-issues on each reply. Keeping them is what makes the session
    # slide: Blackboard's idle timeout (BbRouter "timeout", 3 h by default) is reset on every
    # authenticated call, and it hands back a BbRouter with a later "expires". Throwing that
    # away meant every run started from whatever Chrome last saved, so the session died on
    # Chrome's clock instead of ours. These stay in memory only; nothing is ever written out.
    KEEP = ("BbRouter", "JSESSIONID", "AWSALB", "AWSALBCORS")

    def __init__(self, cookie: str) -> None:
        self.jar: dict[str, str] = {}
        for part in cookie.split(";"):
            name, _, value = part.strip().partition("=")
            if name:
                self.jar[name] = value

    @property
    def cookie(self) -> str:
        return "; ".join(f"{k}={v}" for k, v in self.jar.items())

    def expires(self) -> float:
        """Unix time this session goes stale, from BbRouter's own signed `expires` field."""
        for part in self.jar.get("BbRouter", "").split(","):
            key, _, value = part.partition(":")
            if key == "expires" and value.isdigit():
                return float(value)
        return 0.0

    def alive(self, margin_s: int = 120) -> bool:
        return self.expires() > time.time() + margin_s

    def _absorb(self, resp) -> None:
        """Take Blackboard's refreshed session cookies from a reply."""
        for raw in resp.headers.get_all("Set-Cookie") or []:
            name, _, rest = raw.partition("=")
            if name.strip() in self.KEEP:
                self.jar[name.strip()] = rest.split(";")[0]

    def get(self, path: str, **params) -> dict:
        url = f"{BASE}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={
            "Cookie": self.cookie,
            "Accept": "application/json",
            "User-Agent": "uark-grades (personal grade reader)",
        })
        last: Exception | None = None
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    body = json.loads(resp.read().decode())
                    self._absorb(resp)
                    req.add_unredirected_header("Cookie", self.cookie)   # retries use the newest
                    return body
            except urllib.error.HTTPError as err:
                # 429 = slow down; 5xx = Blackboard hiccup. Back off and retry, honouring
                # Retry-After. Anything else (401/403/404) is a real answer: raise it.
                if err.code not in (429, 500, 502, 503, 504) or attempt == 3:
                    raise
                last = err
                wait = err.headers.get("Retry-After") if err.headers else None
                time.sleep(min(float(wait), 30) if wait and wait.isdigit() else 2 ** (attempt + 1))
            except (urllib.error.URLError, TimeoutError, OSError) as err:
                last = err  # flaky network or TLS handshake: worth retrying
                time.sleep(2 * (attempt + 1))
        raise last  # type: ignore[misc]

    def paged(self, path: str, **params) -> list[dict]:
        """Every result across pages. The public API caps `limit` at 200."""
        out: list[dict] = []
        offset = 0
        while True:
            page = self.get(path, limit=200, offset=offset, **params)
            results = page.get("results", [])
            out.extend(results)
            if not results or not page.get("paging", {}).get("nextPage"):
                return out
            offset += len(results)

    def me(self) -> dict:
        """Who Blackboard thinks we are — the call that proves we are signed in."""
        try:
            return self.get("/learn/api/v1/users/me")
        except urllib.error.HTTPError as err:
            if err.code in (401, 403):
                sys.exit("Blackboard says you are signed out.\n"
                         "Open https://learn.uark.edu in Chrome, sign in, then run again.")
            raise

    def courses(self, user_id: str) -> list[dict]:
        out = []
        for m in self.paged(f"/learn/api/v1/users/{user_id}/memberships", expand="course"):
            course = m.get("course") or {}
            if course.get("isAvailable") and not course.get("isOrganization"):
                out.append(course)
        return out

    def categories(self, course_id: str) -> dict[str, str]:
        try:
            rows = self.paged(f"/learn/api/v1/courses/{course_id}/gradebook/categories")
        except urllib.error.HTTPError as err:
            if err.code in NO_ACCESS:
                return {}
            raise
        names = {}
        for c in rows:
            title = c.get("title") or ""
            names[c["id"]] = BUILTIN_CATEGORIES.get(title, title)
        return names

    def gradebook(self, course_id: str, user_id: str) -> dict:
        """Every column in the course joined to this student's score on it."""
        columns = self.paged(f"/learn/api/public/v2/courses/{course_id}/gradebook/columns")
        rows = {
            r.get("columnId"): r
            for r in self.paged(
                f"/learn/api/public/v2/courses/{course_id}/gradebook/users/{user_id}")
        }
        cats = self.categories(course_id)

        reported_overall = None
        items: list[dict] = []
        for col in columns:
            row = rows.get(col["id"], {})
            display = row.get("displayGrade") or {}
            score = display.get("score", row.get("score"))
            possible = display.get("possible")
            if possible is None:
                possible = (col.get("score") or {}).get("possible")
            calculated = (col.get("grading") or {}).get("type") == "Calculated"
            name = col.get("name") or col["id"]

            if calculated and name.strip().lower() == "overall grade":
                reported_overall = score
                continue
            if calculated:
                continue  # other running totals would double-count real assignments

            items.append({
                "name": name,
                "category": cats.get(col.get("gradebookCategoryId")) or "Uncategorised",
                "score": score,
                "possible": possible,
                "status": row.get("status") or "Not graded",
                "graded": score is not None and not row.get("exempt"),
                "exempt": bool(row.get("exempt")),
                "due": (col.get("grading") or {}).get("due"),
                "counts_toward_grade": col.get("includeInCalculations", True),
                "column_id": col["id"],
                "grading_type": (col.get("grading") or {}).get("type"),
                "content_id": col.get("contentId"),  # for a link that opens the item
                # Blackboard's own timestamps: when this grade row last changed
                # (graded, regraded, submitted) and when activity on it began.
                "updated": row.get("lastRelevantDate"),
                "first_activity": row.get("firstRelevantDate"),
            })

        items.sort(key=lambda i: (i["category"], i["due"] or "", i["name"]))
        return {"blackboard_reported_overall": reported_overall, "items": items}

    def announcements(self, course_id: str, since: datetime) -> list[dict] | None:
        """Announcements posted on or after `since`, newest first.

        Returns None when the course does not let students read them (HTTP 403).
        """
        try:
            rows = self.paged(f"/learn/api/public/v1/courses/{course_id}/announcements")
        except urllib.error.HTTPError as err:
            if err.code in NO_ACCESS:
                return None  # this course hides announcements from students
            raise
        out = []
        for a in rows:
            when = a.get("created") or a.get("modified")
            if not when:
                continue
            posted = datetime.fromisoformat(when.replace("Z", "+00:00"))
            if posted >= since:
                out.append({"posted_local": posted.astimezone().isoformat(),
                            "id": a.get("id"),
                            "title": a.get("title"),
                            "body": _plain(a.get("body")) or ""})
        return sorted(out, key=lambda a: a["posted_local"], reverse=True)

    def content_links(self, course_id: str) -> dict[str, dict]:
        """contentId -> Blackboard's own "User Interface View" link and content type.

        One recursive listing per course. The link is the same /ultra/redirect URL that
        Blackboard's notifications use, so it opens the item itself (test, assignment,
        zyBooks/LTI launch, document) rather than the course page.
        """
        return {r["id"]: r for r in self.contents(course_id)}

    def contents(self, course_id: str) -> list[dict]:
        """Every content item in a course (folders, files, tests, links...), flattened.

        parent is None for top-level items (Blackboard's hidden ROOT folder is not listed).
        """
        try:
            rows = self.paged(f"/learn/api/public/v1/courses/{course_id}/contents",
                              recursive="true")
        except urllib.error.HTTPError as err:
            if err.code in NO_ACCESS:
                return []
            raise
        ids = {r["id"] for r in rows}
        out = []
        for r in rows:
            h = r.get("contentHandler") or {}
            href = next((l.get("href") for l in r.get("links") or []
                         if l.get("rel") == "alternate" and l.get("href")), None)
            avail = (r.get("availability") or {}).get("available")
            out.append({
                "id": r["id"], "parent": r.get("parentId") if r.get("parentId") in ids else None,
                "title": r.get("title"), "type": h.get("id"), "position": r.get("position", 0),
                "link": f"{BASE}{href}" if href and "contentId=" in href else None,
                "file": (h.get("file") or {}).get("fileName"),
                "mime": (h.get("file") or {}).get("mimeType"),
                "url": h.get("url") if h.get("id") == "resource/x-bb-externallink" else None,
                "due": (h.get("grading") or {}).get("due"),
                "hidden": avail not in (None, "Yes"),
                "body": _short_html(r.get("body")),
            })
        return out

    def attachments(self, course_id: str, content_id: str) -> list[dict]:
        try:
            return self.get(f"/learn/api/public/v1/courses/{course_id}/contents/"
                            f"{content_id}/attachments").get("results", [])
        except urllib.error.HTTPError:
            return []

    def download(self, course_id: str, content_id: str, attachment_id: str):
        """Open a file download stream (caller reads and closes it)."""
        req = urllib.request.Request(
            f"{BASE}/learn/api/public/v1/courses/{course_id}/contents/{content_id}"
            f"/attachments/{attachment_id}/download",
            headers={"Cookie": self.cookie, "User-Agent": "uark-grades (personal grade reader)"})
        return urllib.request.urlopen(req, timeout=120)

    def calendar(self, since: datetime, until: datetime) -> list[dict]:
        """Blackboard calendar items (class meetings, due dates, office hours, personal)."""
        fmt = "%Y-%m-%dT%H:%M:%S.000Z"
        rows, start = [], since
        while start < until:   # Blackboard rejects ranges over ~16 weeks; ask in 8-week steps
            end = min(start + timedelta(weeks=8), until)
            try:
                rows += self.paged("/learn/api/public/v1/calendars/items",
                                   since=start.astimezone(timezone.utc).strftime(fmt),
                                   until=end.astimezone(timezone.utc).strftime(fmt))
            except urllib.error.HTTPError as err:
                if err.code not in NO_ACCESS:
                    raise  # the caller keeps the last good calendar
            start = end
        return [{"type": r.get("type"), "course_id": r.get("calendarId"),
                 "title": r.get("title"), "start": r.get("start"), "end": r.get("end"),
                 "location": r.get("location"), "description": _short_html(r.get("description"))}
                for r in rows]

    def submission(self, course_id: str, column_id: str) -> dict:
        """Did the student actually submit? Ask the attempts, not the grade row.

        The grade row's status says "NeedsGrading" even with zero attempts, or with only
        an unsubmitted draft. An attempt that has a submission receipt, or any status other
        than InProgress, is a real submission.
        Returns {"state": "submitted" | "draft" | "none", "submitted_at": iso | None}.
        """
        rows = self.paged(f"/learn/api/public/v2/courses/{course_id}"
                          f"/gradebook/columns/{column_id}/attempts")
        done = [a for a in rows if (a.get("attemptReceipt") or {}).get("submissionDate")
                or (a.get("status") not in (None, "InProgress"))]
        if done:
            when = max(((a.get("attemptReceipt") or {}).get("submissionDate") or a.get("created") or "")
                       for a in done)
            return {"state": "submitted", "submitted_at": when or None}
        return {"state": "draft" if rows else "none", "submitted_at": None}

    def feedback(self, course_id: str, column_id: str, user_id: str) -> dict:
        """The grader's written comments on one item, plus each submission attempt.

        The overall comment lives on the grade row; per-attempt comments live on the
        attempts. Either may be empty or unreadable for a given course setup.
        """
        out: dict = {"grade_feedback": None, "attempts": []}
        try:
            row = self.get(f"/learn/api/public/v2/courses/{course_id}"
                           f"/gradebook/columns/{column_id}/users/{user_id}")
            out["grade_feedback"] = _plain(row.get("feedback"))
        except urllib.error.HTTPError:
            pass
        try:
            for a in self.paged(f"/learn/api/public/v2/courses/{course_id}"
                                f"/gradebook/columns/{column_id}/attempts"):
                out["attempts"].append({
                    "submitted": a.get("created"),
                    "status": a.get("status"),
                    "score": a.get("score"),
                    "feedback": _plain(a.get("feedback")),
                    "your_comment": _plain(a.get("studentComments")),
                })
        except urllib.error.HTTPError:
            pass
        return out


def _short_html(text: str | None, limit: int = 600) -> str | None:
    """Plain-text preview of an HTML body, capped so payloads stay small."""
    t = _plain(text)
    return (t[:limit] + "…") if t and len(t) > limit else t


def _plain(text: str | None) -> str | None:
    """Blackboard feedback is HTML; turn it into readable plain text."""
    if not text:
        return None
    text = re.sub(r"<\s*(br|/p|/li|/div)\s*/?>", "\n", text, flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip() or None


# ---------------------------------------------------------------- presentation


def _num(v) -> bool:
    try:
        float(v)
        return True
    except (TypeError, ValueError):
        return False


def totals(items: list[dict]) -> tuple[float, float]:
    """Earned and possible across graded items only."""
    earned = sum(float(i["score"]) for i in items if i["graded"] and _num(i["score"]))
    possible = sum(float(i["possible"]) for i in items
                   if i["graded"] and _num(i.get("possible")))
    return earned, possible


def letter(pct: float) -> str:
    return ("A" if pct >= 90 else "B" if pct >= 80 else
            "C" if pct >= 70 else "D" if pct >= 60 else "F")


def report(course: dict, detail: bool) -> None:
    items = course["items"]
    print(f"\n  {course['name']}")

    reported = course["blackboard_reported_overall"]
    if reported is not None:
        print(f"      Blackboard says : {float(reported):.2f}%   "
              f"(instructor's own weighting — verify against the syllabus)")

    earned, possible = totals(items)
    if possible:
        pct = 100 * earned / possible
        print(f"      raw points      : {earned:g} / {possible:g}  "
              f"({pct:.2f}%  {letter(pct)})   [unweighted]")

    by_cat: dict[str, list[dict]] = {}
    for i in items:
        by_cat.setdefault(i["category"], []).append(i)

    print("      by category:")
    for cat, group in sorted(by_cat.items()):
        e, p = totals(group)
        pending = sum(1 for i in group if not i["graded"])
        pct = f"{100 * e / p:6.2f}%" if p else "     —"
        extra = f"   ({pending} not graded yet)" if pending else ""
        print(f"        {cat:<24}{e:>8g} /{p:>8g}  {pct}{extra}")
        if detail:
            for i in group:
                if i["graded"]:
                    poss = f" / {float(i['possible']):g}" if _num(i.get("possible")) else ""
                    val = f"{float(i['score']):g}{poss}"
                else:
                    val = f"— ({i['status']})"
                print(f"          {i['name'][:44]:<46}{val}")


# ---------------------------------------------------------------- syllabus weighting


def find_weights(explicit: str | None) -> Path | None:
    """--weights PATH, else uark_weights.json in this folder or up to 3 parents."""
    if explicit:
        return Path(explicit)
    here = Path.cwd()
    for d in [here, *list(here.parents)[:3]]:
        if (d / "uark_weights.json").exists():
            return d / "uark_weights.json"
    return None


def rule_for(course_name: str, rules: dict) -> tuple[str, dict] | None:
    for key, rule in rules.get("courses", {}).items():
        if key.lower() in course_name.lower():
            return key, rule
    return None


def _has(text: str, needles: list[str]) -> bool:
    t = (text or "").lower()
    return any(n.lower() in t for n in needles)


def weighted_grade(course: dict, rule: dict, all_courses: list[dict]) -> dict:
    """Grade over the portion graded so far, weighted the way the syllabus says.

    Bonus items (name matches rule["bonus"], or 0 points possible) add to the earned
    points of their category but not to its total, so extra credit is never capped.
    """
    bonus_words = rule.get("bonus", [])

    def usable(i: dict) -> bool:
        return i["graded"] and i["counts_toward_grade"] and _num(i["score"])

    def is_bonus(i: dict) -> bool:
        return _has(i["name"], bonus_words) or not (_num(i["possible"]) and float(i["possible"]) > 0)

    items = [dict(i, course=course["name"]) for i in course["items"]]
    cats = rule.get("categories")

    if not cats:  # whole course on total points
        g = [i for i in items if usable(i)]
        e = sum(float(i["score"]) for i in g)
        p = sum(float(i["possible"]) for i in g if not is_bonus(i))
        pct = 100 * e / p if p else None
        return {"grade": pct, "graded_weight": None, "mode": "points",
                "categories": [{"name": "All graded work", "weight": 100, "pct": pct,
                                "earned": e, "possible": p,
                                "bonus": sum(float(i["score"]) for i in g if is_bonus(i)),
                                "graded": len(g),
                                "total": sum(1 for i in items if i["counts_toward_grade"])}],
                "items": items, "unmatched": []}

    for c in cats:  # categories can pull items from another course (e.g. FEP page)
        if c.get("from_course"):
            for other in all_courses:
                if c["from_course"].lower() in other["name"].lower() and other is not course:
                    items += [dict(i, course=other["name"]) for i in other["items"]
                              if _has(i["name"], c.get("match", []))]

    buckets: dict[str, list[dict]] = {c["name"]: [] for c in cats}
    unmatched = []
    for i in items:
        if i.get("force_category") in buckets:   # a what-if item you placed in a category yourself
            buckets[i["force_category"]].append(i)
            i["syllabus_category"] = i["force_category"]
            continue
        for c in cats:
            if c.get("from_course"):
                if c["from_course"].lower() not in i["course"].lower():
                    continue
            elif i["course"] != course["name"]:
                continue  # items pulled in for another category never land here
            if _has(i["name"], c.get("match", [])) or _has(i["category"], c.get("category", [])):
                buckets[c["name"]].append(i)
                i["syllabus_category"] = c["name"]
                break
        else:
            if usable(i) and _num(i["possible"]) and float(i["possible"]) > 0:
                unmatched.append(i["name"])

    out_cats, wsum, total = [], 0.0, 0.0
    for c in cats:
        group = buckets[c["name"]]
        g = [i for i in group if usable(i)]
        mode = c.get("mode", "points")
        e = sum(float(i["score"]) for i in g)
        p = sum(float(i["possible"]) for i in g if not is_bonus(i))
        b = sum(float(i["score"]) for i in g if is_bonus(i))
        dropped = []
        if mode == "percent":
            pcts = sorted(((100 * float(i["score"]) / float(i["possible"]), i["name"])
                           for i in g if not is_bonus(i)))
            n = c.get("drop_lowest", 0)
            if len(pcts) > n:
                dropped = [name for _, name in pcts[:n]]
                pcts = pcts[n:]
            pct = sum(x for x, _ in pcts) / len(pcts) if pcts else None
        else:
            pct = 100 * e / p if p else None
        if pct is not None:
            wsum += c["weight"]
            total += c["weight"] * pct
        out_cats.append({"name": c["name"], "weight": c["weight"], "pct": pct, "earned": e,
                         "possible": p, "bonus": b, "graded": len(g), "total": len(group),
                         "dropped": dropped, "mode": mode})
    return {"grade": total / wsum if wsum else None, "graded_weight": wsum,
            "mode": "weighted", "categories": out_cats, "items": items,
            "unmatched": unmatched}


NO_ACCESS = (403, 404)   # a real "you can't see this", not a failure worth retrying

SUBMITTED = {"needsgrading", "needs_grading", "submitted", "inprogress_submitted"}


def item_url(course_id: str | None, content_id: str | None) -> str | None:
    """A Blackboard Ultra link that opens one assignment (or the course, if no content).

    Signed-out visitors are sent to sign in and then on to the same page.
    """
    if not course_id:
        return None
    if content_id:
        return (f"{BASE}/ultra/courses/{course_id}/outline/assessment/{content_id}"
                f"/overview?courseId={course_id}")
    # No content behind it (paper quiz, clicker, participation): the course's grades page.
    return f"{BASE}/ultra/courses/{course_id}/grades"


def due_report(courses: list[dict], days: int, lookback: int = 30) -> dict:
    """Split every item into: due soon, overdue and unsubmitted, and suspicious zeros.

    Blackboard stores due dates in UTC (11:59 PM Central comes back as 05:59 next day),
    so every date is converted to this machine's local time before it is shown.
    "NeedsGrading" means it was turned in and is waiting on the grader: not a to-do.
    """
    now = datetime.now(timezone.utc)
    soon, overdue, zeros, waiting = [], [], [], []
    for c in courses:
        for i in c["items"]:
            if not i["due"]:
                continue
            due = datetime.fromisoformat(i["due"].replace("Z", "+00:00"))
            row = {"course": c["name"], "item": i["name"], "possible": i["possible"],
                   "status": i["status"], "due_local": due.astimezone().isoformat(),
                   "url": i.get("link") or item_url(c.get("id"), i.get("content_id")),
                   "column_id": i.get("column_id"),
                   "from_syllabus": i.get("from_syllabus", False), "note": i.get("note"),
                   "_due": due}
            state = i.get("submission")          # set by dashboard_data.collect when it verified attempts
            # Only a verified submission counts. The row status alone ("NeedsGrading") is not
            # proof: Blackboard sets it with zero attempts or an unsubmitted draft.
            submitted = state == "submitted"
            row["submission"] = state or ("unverified" if (i["status"] or "").lower() in SUBMITTED else None)
            if i["graded"]:
                if (_num(i["score"]) and float(i["score"]) == 0 and _num(i["possible"])
                        and float(i["possible"]) > 0 and now - due < timedelta(days=lookback)):
                    zeros.append(row)
            elif submitted:
                waiting.append(row)
            elif now <= due and (due.astimezone().date()
                                 <= now.astimezone().date() + timedelta(days=days)):
                soon.append(row)  # whole local days, so "3 days" includes day 3 at 11:59 PM
            elif now - timedelta(days=lookback) <= due < now:
                overdue.append(row)
    key = lambda r: r["_due"]
    return {k: sorted(v, key=key) for k, v in
            (("due_soon", soon), ("overdue_not_submitted", overdue),
             ("scored_zero", zeros), ("submitted_waiting", waiting))}


def print_due(groups: dict, days: int) -> None:
    def line(r: dict) -> str:
        when = datetime.fromisoformat(r["due_local"]).strftime("%a %b %d %I:%M %p")
        pts = f"{float(r['possible']):g} pts" if _num(r["possible"]) else ""
        course = r["course"].split(" (")[0][:34]
        return f"    {when:<22}{course:<36}{r['item'][:46]:<48}{pts}"

    sections = [
        ("due_soon", f"Due in the next {days} days"),
        ("overdue_not_submitted", "Overdue and not submitted (last 30 days)"),
        ("scored_zero", "Scored 0 (last 30 days) - did you do it? may be a sync failure"),
    ]
    for key, title in sections:
        print(f"\n  {title}:")
        rows = groups[key]
        if not rows:
            print("    (none)")
            continue
        last_day = None
        for r in rows:
            day = datetime.fromisoformat(r["due_local"]).date()
            if last_day and day != last_day:
                print()
            last_day = day
            print(line(r))
    n = len(groups["submitted_waiting"])
    if n:
        print(f"\n  ({n} submitted item{'s' if n != 1 else ''} waiting to be graded, not shown)")
    print()


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Read your UARK Blackboard grades, assignment by assignment.")
    ap.add_argument("--detail", action="store_true", help="list every assignment")
    ap.add_argument("--course", help="only courses whose name contains this text")
    ap.add_argument("--json", action="store_true", dest="as_json",
                    help="full raw data as JSON, for an AI or a script")
    ap.add_argument("--all", action="store_true",
                    help="include training modules and organisations too")
    ap.add_argument("--feedback", metavar="ITEM",
                    help="show the grader's comments on items whose name contains ITEM "
                         "(spaces ignored, so 'project 6' matches 'Project6')")
    ap.add_argument("--due", nargs="?", const=14, type=int, metavar="DAYS",
                    help="list unsubmitted work due in the next DAYS days (default 14), "
                         "plus overdue items and suspicious zeros, in local time")
    ap.add_argument("--announcements", nargs="?", const=14, type=int, metavar="DAYS",
                    help="announcements from every course in the last DAYS days (default 14)")
    args = ap.parse_args()

    bb = session()
    me = bb.me()
    user_id = me["id"]

    if args.announcements is not None:
        # Every course, not only ones with grades: program-wide courses (like a
        # first-year engineering hub) post announcements but have no gradebook.
        since = datetime.now(timezone.utc) - timedelta(days=args.announcements)
        posts, blocked = [], []
        for course in bb.courses(user_id):
            name = course.get("displayName") or course.get("name") or course["id"]
            if args.course and args.course.lower() not in name.lower():
                continue
            found = bb.announcements(course["id"], since)
            if found is None:
                blocked.append(name)
                continue
            posts += [{"course": name, **a} for a in found]
        posts.sort(key=lambda a: a["posted_local"], reverse=True)
        if args.as_json:
            print(json.dumps({"announcements": posts, "not_readable": blocked}, indent=2))
            return
        print(f"\nAnnouncements from the last {args.announcements} days "
              f"({len(posts)} found, newest first)")
        for a in posts:
            when = datetime.fromisoformat(a["posted_local"]).strftime("%a %b %d %I:%M %p")
            print(f"\n  ── {when} · {a['course'].split(' (')[0]}")
            print(f"     {a['title']}")
            for ln in a["body"].splitlines():
                print(f"       {ln}")
        if blocked:
            print("\n  Could not read announcements for: "
                  + "; ".join(b.split(" (")[0] for b in blocked))
        print()
        return

    courses = []
    for course in bb.courses(user_id):
        name = course.get("displayName") or course.get("name") or course["id"]
        if args.course and args.course.lower() not in name.lower():
            continue
        try:
            book = bb.gradebook(course["id"], user_id)
        except urllib.error.HTTPError:
            continue  # no gradebook access for this course
        if not book["items"]:
            continue
        graded = [i for i in book["items"] if i["graded"]]
        if not args.all and not graded:
            continue
        courses.append({
            "name": name,
            "code": course.get("courseId"),
            "id": course["id"],
            **book,
        })

    if args.due is not None:
        groups = due_report(courses, args.due)
        if args.as_json:
            print(json.dumps({k: [{x: y for x, y in r.items() if x != "_due"} for r in v]
                              for k, v in groups.items()}, indent=2))
        else:
            print_due(groups, args.due)
        return

    if args.feedback:
        want = args.feedback.lower().replace(" ", "")
        found = []
        for course in courses:
            for i in course["items"]:
                if want in i["name"].lower().replace(" ", ""):
                    fb = bb.feedback(course["id"], i["column_id"], user_id)
                    found.append({"course": course["name"], "item": i["name"],
                                  "score": i["score"], "possible": i["possible"],
                                  "status": i["status"], **fb})
        if args.as_json:
            print(json.dumps(found, indent=2))
            return
        if not found:
            print(f"No item matching '{args.feedback}'. Run with --detail to see item names.")
        for f in found:
            score = (f"{float(f['score']):g} / {float(f['possible']):g}"
                     if _num(f["score"]) and _num(f["possible"]) else f["status"])
            print(f"\n  {f['course']}\n  {f['item']}: {score}")
            pad = lambda t: (t or "(none)").replace("\n", "\n      ")
            print(f"    Grader feedback:\n      {pad(f['grade_feedback'])}")
            for n, a in enumerate(f["attempts"], 1):
                print(f"    Attempt {n} ({(a['submitted'] or '')[:10]}, {a['status']})")
                if a["feedback"]:
                    print(f"      feedback: {pad(a['feedback'])}")
                if a["your_comment"]:
                    print(f"      your comment: {pad(a['your_comment'])}")
        print()
        return

    if args.as_json:
        print(json.dumps({
            "student": {
                "name": f"{me.get('givenName','')} {me.get('familyName','')}".strip(),
                "id": user_id,
            },
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "note": "blackboard_reported_overall is the instructor's weighting and may be "
                    "wrong; recompute from per-item score/possible using the syllabus.",
            "courses": courses,
        }, indent=2))
        return

    if not courses:
        print("No graded courses found.")
        return

    print(f"\nGrades for {me.get('givenName','')} {me.get('familyName','')}")
    for course in courses:
        report(course, args.detail)
    print()


if __name__ == "__main__":
    main()
