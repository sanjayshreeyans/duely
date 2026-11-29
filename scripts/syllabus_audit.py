"""Syllabus audit: every upcoming date in a syllabus must be accounted for.

Blackboard only knows what an instructor has created. A syllabus knows the whole plan:
final exams that are not posted yet, in-class presentations, week-numbered schedules.
This module reads each course's syllabus, finds every date from today to the end of
term, and reports the ones that no Blackboard item, syllabus item or reviewed date
covers. Those "gaps" are shown on the dashboard and fail the `check` command until a
person or agent resolves each one: add it (`syllabus_items`) or mark it reviewed
(`reviewed_dates`).

Config (uark_weights.json):
  "term":  {"start": "2026-08-17", "end": "2026-12-11"}        week 1 starts on `start`
  course:  "syllabus": {"file": "Fall_2026_All_Syllabi_Combined.pdf", "pages": "5-8"}
           "reviewed_dates": [{"date": "2026-12-04", "text": "Reading Day", "decision": "not an assignment"}]
"""
from __future__ import annotations

import re
import shutil
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path

MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
MON = r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?"
ORD = r"(?:st|nd|rd|th)?"
# "Wednesday, December 9", "Dec. 7–11", "December 1st – 3rd", "Nov. 30–Dec. 3", "Dec 9th"
NAMED = re.compile(rf"\b{MON}\s+(\d{{1,2}}){ORD}(?:\s*(?:[–—-]|to)\s*(?:{MON}\s+)?(\d{{1,2}}){ORD})?\b", re.I)
NUMERIC = re.compile(r"(?<![\d/.])(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?(?![\d/])")
CLOCK = re.compile(r"\b(\d{1,2}):(\d{2})\s*([AaPp]\.?[Mm]\.?)?")
WEEK_ROW = re.compile(r"^\s{0,8}(\d{1,2})\s{2,}(\S.*)$")
# Dates that are never work: skip them automatically.
NOT_WORK = re.compile(r"holiday|\bbreak\b|no class|no meeting|thanksgiving|labor day|\bdrop\b|withdraw|"
                      r"reading day|last day of class|classes (start|begin)|first class|office hours|"
                      r"registrar|commencement|grades (are )?due", re.I)

_text_cache: dict[tuple, str] = {}


class UnreadableSyllabus(Exception):
    """This machine has no way to turn the syllabus file into text."""


def _pdf_text_pypdf(path: Path, pages: str | None) -> str:
    """Fallback when pdftotext isn't installed (Windows, a bare Mac): pure-Python pypdf."""
    try:
        from pypdf import PdfReader
    except ImportError:
        raise UnreadableSyllabus("no PDF reader: install poppler's pdftotext or the pypdf package") from None
    reader = PdfReader(str(path))
    first, last = 1, len(reader.pages)
    if pages:
        a, _, b = str(pages).partition("-")
        first, last = int(a), int(b or a)
    out = []
    for i in range(max(first, 1) - 1, min(last, len(reader.pages))):
        try:
            out.append(reader.pages[i].extract_text(extraction_mode="layout") or "")
        except TypeError:                        # older pypdf: no layout mode
            out.append(reader.pages[i].extract_text() or "")
    return "\f".join(out)


def syllabus_text(base: Path, spec: dict) -> str:
    """Plain text of a syllabus file: PDF via pdftotext (else pypdf), Word via macOS textutil.
    Raises UnreadableSyllabus when this machine can't read that kind of file."""
    path = (base / spec["file"]).expanduser()
    key = (str(path), spec.get("pages"), path.stat().st_mtime if path.exists() else 0)
    if key in _text_cache:
        return _text_cache[key]
    if not path.exists():
        raise FileNotFoundError(f"syllabus not found: {path}")
    if path.suffix.lower() == ".pdf" and not shutil.which("pdftotext"):
        text = _pdf_text_pypdf(path, spec.get("pages"))
    elif path.suffix.lower() == ".pdf":
        cmd = ["pdftotext", "-layout"]
        if spec.get("pages"):
            first, _, last = str(spec["pages"]).partition("-")
            cmd += ["-f", first, "-l", last or first]
        text = subprocess.run(cmd + [str(path), "-"], capture_output=True, text=True, encoding="utf-8", errors="replace", check=True).stdout
    elif path.suffix.lower() == ".txt":
        text = path.read_text(errors="replace")
    elif not shutil.which("textutil"):
        raise UnreadableSyllabus(f"{path.suffix or 'this'} files can only be read on a Mac (textutil); "
                                 "save the syllabus as PDF and point uark_weights.json at that")
    else:
        text = subprocess.run(["textutil", "-convert", "txt", "-stdout", str(path)],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", check=True).stdout
    _text_cache[key] = text
    return text


def find_dates(text: str, year: int, term_start: date | None) -> list[dict]:
    """Every date mentioned, with the line it came from: {start, end, text, kind}."""
    found, lines = [], text.splitlines()
    for n, raw in enumerate(lines):
        line = " ".join(raw.split())
        if not line:
            continue
        for m in NAMED.finditer(line):
            mon1, d1, mon2, d2 = m.group(1), int(m.group(2)), m.group(3), m.group(4)
            try:
                s = date(year, MONTHS[mon1[:3].lower()], d1)
                e = date(year, MONTHS[(mon2 or mon1)[:3].lower()], int(d2)) if d2 else s
            except ValueError:
                continue
            found.append({"start": s, "end": max(e, s), "text": line, "kind": "date",
                          "prev": " ".join(lines[n - 1].split()) if n else ""})
        for m in NUMERIC.finditer(line):
            mo, d = int(m.group(1)), int(m.group(2))
            if 1 <= mo <= 12 and 1 <= d <= 31:
                try:
                    s = date(year, mo, d)
                except ValueError:
                    continue
                found.append({"start": s, "end": s, "text": line, "kind": "date",
                              "prev": " ".join(lines[n - 1].split()) if n else ""})
        w = WEEK_ROW.match(raw)
        if w and term_start and 1 <= int(w.group(1)) <= 18:
            # a "week N" schedule row: include the lines just above/below (wrapped table cells)
            ctx = " ".join(" ".join(lines[k].split()) for k in range(max(0, n - 1), min(len(lines), n + 2)))
            s = term_start + timedelta(weeks=int(w.group(1)) - 1)
            found.append({"start": s, "end": s + timedelta(days=6), "text": ctx, "kind": "week", "prev": ""})
    return found


def audit(rules: dict, view: dict, base: Path, today: date | None = None) -> list[dict]:
    """Upcoming syllabus dates that nothing on the dashboard accounts for."""
    today = today or date.today()
    term = rules.get("term_dates") or {}
    t_start = date.fromisoformat(term["start"]) if term.get("start") else None
    t_end = date.fromisoformat(term["end"]) if term.get("end") else today + timedelta(days=120)
    by_label = {c["label"]: c for c in view.get("courses", [])}
    due_by_label: dict[str, list[date]] = {}
    planned_by_label: dict[str, list[date]] = {}      # items added on purpose from the syllabus
    times_by_label: dict[str, list[tuple[str, datetime]]] = {}
    for d in view.get("due_items", []):
        day = datetime.fromisoformat(d["due"].replace("Z", "+00:00")).astimezone().date()
        due_by_label.setdefault(d["course"], []).append(day)
        times_by_label.setdefault(d["course"], []).append(
            (d["item"], datetime.fromisoformat(d["due"].replace("Z", "+00:00")).astimezone()))
        if d.get("from_syllabus"):
            planned_by_label.setdefault(d["course"], []).append(day)
    gaps = []
    for key, rule in rules.get("courses", {}).items():
        spec = rule.get("syllabus")
        if not spec:
            continue
        label = rule.get("label") or key
        try:
            text = syllabus_text(base, spec)
        except Exception as err:  # noqa: BLE001
            gaps.append({"course_key": key, "course": label, "slot": by_label.get(label, {}).get("slot"),
                         "start": today.isoformat(), "end": today.isoformat(), "kind": "error",
                         "text": f"Couldn't read the syllabus ({err}). Its dates are NOT being checked."})
            continue
        reviewed = [(date.fromisoformat(r["date"]), r.get("text", "")) for r in rule.get("reviewed_dates", [])]
        dues, planned = due_by_label.get(label, []), planned_by_label.get(label, [])
        seen = set()
        for f in find_dates(text, int((term.get("start") or str(today.year))[:4]), t_start):
            if f["end"] < today or f["start"] > t_end + timedelta(days=7):
                continue
            if f["kind"] == "date" and (NOT_WORK.search(f["text"]) or (
                    f["text"].startswith(("–", "-", "—")) and NOT_WORK.search(f["prev"]))):
                continue      # holiday/break (also when it wraps a line). Week rows mix work and
                              # holidays ("Project Posters · Reading Day"), so they are never skipped.
            lo, hi = f["start"] - timedelta(days=1), f["end"] + timedelta(days=1)
            # A specific date is covered by any assignment due around it. A week-numbered row
            # lists several things, so one unrelated assignment that week doesn't cover it:
            # only an item deliberately added from the syllabus (or a review) does.
            if any(lo <= d <= hi for d in (planned if f["kind"] == "week" else dues)):
                continue
            if any(f["start"] <= r <= f["end"] for r, _ in reviewed):
                continue                                   # someone already decided about it
            k = (f["start"], f["text"][:80])
            if k in seen:
                continue
            seen.add(k)
            gaps.append({"course_key": key, "course": label, "slot": by_label.get(label, {}).get("slot"),
                         "start": f["start"].isoformat(), "end": f["end"].isoformat(),
                         "kind": f["kind"], "text": f["text"][:220]})
    # Announcements are a source of obligations too ("the final will be Monday Dec 7th at 12:45").
    key_of = {(r.get("label") or k): k for k, r in rules.get("courses", {}).items()}
    year = int((term.get("start") or str(today.year))[:4])
    for a in view.get("announcements", []):
        label = a.get("course")
        if label not in key_of:
            continue
        rule = rules["courses"][key_of[label]]
        reviewed = [date.fromisoformat(r["date"]) for r in rule.get("reviewed_dates", [])]
        dues = due_by_label.get(label, [])
        for f in find_dates(a.get("title", "") + "\n" + a.get("body", ""), year, None):
            if f["end"] < today or f["start"] > t_end + timedelta(days=7) or NOT_WORK.search(f["text"]):
                continue
            lo, hi = f["start"] - timedelta(days=1), f["end"] + timedelta(days=1)
            # Same day, different clock time? ("final exam ... Dec 7th at 12:45" vs a 11:59 PM due)
            t = CLOCK.search(f["text"])
            if t and f["start"] == f["end"]:
                h, m, ap = int(t.group(1)), int(t.group(2)), (t.group(3) or "").lower()[:1]
                if ap == "p" and h != 12:
                    h += 12
                elif ap == "a" and h == 12:
                    h = 0                          # 12:xx AM = just after midnight
                elif not ap and 1 <= h <= 7:
                    h += 12                        # "3:30" with no am/pm in a class context = afternoon
                said = datetime.combine(f["start"], datetime.min.time()).replace(hour=h % 24, minute=m)
                for name, when in times_by_label.get(label, []):
                    if when.date() == f["start"] and abs((when.replace(tzinfo=None) - said).total_seconds()) > 3600:
                        gaps.append({"course_key": key_of[label], "course": label,
                                     "slot": by_label.get(label, {}).get("slot"),
                                     "start": f["start"].isoformat(), "end": f["end"].isoformat(), "kind": "time",
                                     "text": f"An announcement says {t.group(0).strip()}, but “{name}” shows "
                                             f"{when.hour % 12 or 12}:{when:%M %p}. Quote: {f['text'][:150]}",
                                     "source": f"announcement “{a.get('title', '')[:60]}”"})
            if any(lo <= d <= hi for d in dues) or any(f["start"] <= r <= f["end"] for r in reviewed):
                continue
            gaps.append({"course_key": key_of[label], "course": label, "slot": by_label.get(label, {}).get("slot"),
                         "start": f["start"].isoformat(), "end": f["end"].isoformat(), "kind": "announcement",
                         "text": f["text"][:220], "source": f"announcement “{a.get('title', '')[:60]}”"})
    uniq, out = set(), []
    for g in sorted(gaps, key=lambda g: g["start"]):
        k = (g["course"], g["start"], g["text"][:60])
        if k not in uniq:
            uniq.add(k); out.append(g)
    return out
