# /// script
# requires-python = ">=3.11"
# dependencies = ["pycryptodome>=3.20"]
# ///
"""Dashboard data layer for uark-grades.

Agents: after editing uark_weights.json, verify it with
    uv run ~/.agents/skills/uark-grades/scripts/dashboard_data.py check          # last fetched data
    uv run ~/.agents/skills/uark-grades/scripts/dashboard_data.py check --fresh  # fetch first
It prints every graded item under the category it landed in, any UNMATCHED items,
weight problems, and the grade next to Blackboard's own number.

Two steps, kept apart on purpose:
  collect()     talks to Blackboard (slow, needs the Chrome session)
  build_view()  applies the syllabus weights from uark_weights.json (instant, no network)

So editing weights recomputes every grade without re-fetching. Both the dashboard
server and the CLI (`uark_grades.py --check-weights`) use these functions.
"""
from __future__ import annotations

import json
import urllib.error
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import uark_grades as ug


CONTENT_MAX_AGE_H = 6   # course outlines change rarely; refetch them at most this often


def _content_fresh(entry: dict | None) -> bool:
    if not entry or not entry.get("contents_fetched"):
        return False
    age = datetime.now(timezone.utc) - datetime.fromisoformat(entry["contents_fetched"])
    return age < timedelta(hours=CONTENT_MAX_AGE_H)


def collect_quick(workers: int = 8) -> dict:
    """Only every class's grade columns: no outlines, announcements, calendar or
    submission checks. A few seconds instead of ~20, so the welcome screen can list the
    classes right after a first sign-in. Marked "partial": the full collect() follows."""
    from concurrent.futures import ThreadPoolExecutor

    bb = ug.session()
    me = bb.me()
    uid = me["id"]

    def one(course: dict) -> dict | None:
        try:
            book = bb.gradebook(course["id"], uid)
        except Exception:  # noqa: BLE001  (the full fetch reports it properly)
            return None
        if not book["items"]:
            return None
        return {"name": course.get("displayName") or course.get("name") or course["id"],
                "code": course.get("courseId"), "id": course["id"], **book}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        courses = [c for c in pool.map(one, bb.courses(uid)) if c]
    return {"student": f"{me.get('givenName', '')} {me.get('familyName', '')}".strip(),
            "user_id": uid, "fetched": datetime.now().astimezone().isoformat(),
            "courses": courses, "announcements": [], "blocked": [], "all_courses": [],
            "calendar": [], "calendar_meta": {"fetched": None}, "errors": [],
            "ann_days": 21, "partial": True}


def collect(ann_days: int = 21, previous: dict | None = None,
            force_contents: set[str] | None = None, workers: int = 4) -> dict:
    """Everything the dashboard needs from Blackboard, fetched in parallel.

    Grades, categories and announcements are fetched every time (that is what changes).
    A course's content outline is reused from `previous` while it is younger than
    CONTENT_MAX_AGE_H hours, unless its id is in `force_contents`.
    """
    from concurrent.futures import ThreadPoolExecutor

    bb = ug.session()
    me = bb.me()
    uid = me["id"]
    since = datetime.now(timezone.utc) - timedelta(days=ann_days)
    old = {c["id"]: c for c in (previous or {}).get("all_courses", [])}
    force = force_contents or set()

    prev_raw = previous or {}
    old_books = {c["id"]: {"blackboard_reported_overall": c.get("blackboard_reported_overall"),
                           "items": c["items"]} for c in prev_raw.get("courses", [])}
    kept_from = prev_raw.get("fetched")

    def one(course: dict) -> dict:
        """One course, three independent parts. A part that fails keeps its last good
        copy and is reported; it never silently becomes empty."""
        name = course.get("displayName") or course.get("name") or course["id"]
        prev = old.get(course["id"])
        errors = []

        def failed(part: str, err: Exception) -> None:
            errors.append({"course": name.split(" (")[0], "part": part,
                           "error": f"{err.__class__.__name__}: {err}"[:200],
                           "showing_data_from": kept_from})

        try:  # course outline (cached; refetched every CONTENT_MAX_AGE_H hours)
            if prev and course["id"] not in force and _content_fresh(prev):
                contents, fetched_at = prev["contents"], prev["contents_fetched"]
            else:
                contents = bb.contents(course["id"])
                fetched_at = datetime.now(timezone.utc).isoformat()
        except Exception as err:  # noqa: BLE001
            failed("course outline", err)
            contents = prev["contents"] if prev else []
            fetched_at = prev.get("contents_fetched") if prev else None
        by_id = {c["id"]: c for c in contents}

        try:  # grades
            book = bb.gradebook(course["id"], uid)
            book = book if book["items"] else None
        except urllib.error.HTTPError as err:
            if err.code in ug.NO_ACCESS:
                book = None  # course has no student gradebook (trainings etc.)
            else:
                failed("grades", err)
                book = old_books.get(course["id"])
        except Exception as err:  # noqa: BLE001
            failed("grades", err)
            book = old_books.get(course["id"])
        if book:   # verify every "NeedsGrading" row against its real attempts
            prev_items = {i.get("column_id"): i for i in (old_books.get(course["id"]) or {}).get("items", [])}
            for i in book["items"]:
                if i["graded"] or (i["status"] or "").lower() != "needsgrading":
                    continue
                before = prev_items.get(i.get("column_id"), {})
                if before.get("submission") == "submitted":      # a submission never un-happens
                    i["submission"], i["submitted_at"] = "submitted", before.get("submitted_at")
                    continue
                if i.get("grading_type") != "Attempts":
                    i["submission"] = "unverified"               # no attempts to check: keep it visible
                    continue
                try:
                    sub = bb.submission(course["id"], i["column_id"])
                    i["submission"], i["submitted_at"] = sub["state"], sub["submitted_at"]
                except Exception as err:  # noqa: BLE001
                    failed(f"submission check: {i['name'][:40]}", err)
                    i["submission"] = "unverified"
            for i in book["items"]:
                found = by_id.get(i.get("content_id") or "", {})
                i["link"] = found.get("link") or i.get("link")
                i["content_type"] = found.get("type") or i.get("content_type")

        try:  # announcements
            posts = bb.announcements(course["id"], since)
        except Exception as err:  # noqa: BLE001
            failed("announcements", err)
            posts = [{k: v for k, v in a.items() if k != "course_full"}
                     for a in prev_raw.get("announcements", []) if a.get("course_full") == name]

        return {"name": name, "id": course["id"], "code": course.get("courseId"),
                "contents": contents, "contents_fetched": fetched_at, "book": book,
                "posts": posts, "errors": errors}

    prev_cal = prev_raw.get("calendar_meta") or {}
    cal_fresh = bool(prev_cal.get("fetched")) and not force and (
        datetime.now(timezone.utc) - datetime.fromisoformat(prev_cal["fetched"])
    ) < timedelta(hours=CONTENT_MAX_AGE_H)

    def calendar() -> tuple[list, str | None, list]:
        if cal_fresh:
            return prev_raw.get("calendar", []), prev_cal["fetched"], []
        now = datetime.now(timezone.utc)
        try:  # due dates come from the gradebooks; keep what they lack (class meetings etc.)
            rows = [e for e in bb.calendar(now - timedelta(days=45), now + timedelta(days=75))
                    if e["type"] != "GradebookColumn"]
            return rows, now.isoformat(), []
        except Exception as err:  # noqa: BLE001
            return prev_raw.get("calendar", []), prev_cal.get("fetched"), [
                {"course": "Calendar", "part": "class meetings", "error": str(err)[:200],
                 "showing_data_from": kept_from}]

    with ThreadPoolExecutor(max_workers=workers) as pool:
        cal = pool.submit(calendar)
        results = list(pool.map(one, bb.courses(uid)))   # keeps Blackboard's course order
    cal_rows, cal_fetched, cal_errors = cal.result()

    courses, posts, blocked, every, errors = [], [], [], [], list(cal_errors)
    for r in results:
        every.append({k: r[k] for k in ("id", "name", "code", "contents", "contents_fetched")})
        errors += r["errors"]
        if r["book"]:
            courses.append({"name": r["name"], "code": r["code"], "id": r["id"], **r["book"]})
        if r["posts"] is None:
            blocked.append(r["name"])
        else:
            posts += [{"course_full": r["name"], **a} for a in r["posts"]]
    posts.sort(key=lambda a: a["posted_local"], reverse=True)
    return {"student": f"{me.get('givenName', '')} {me.get('familyName', '')}".strip(),
            "user_id": uid,
            "fetched": datetime.now().astimezone().isoformat(),
            "courses": courses, "announcements": posts, "blocked": blocked,
            "all_courses": every,
            "calendar": cal_rows, "calendar_meta": {"fetched": cal_fetched},
            "errors": errors,
            "ann_days": ann_days}


def load_rules(path: Path | None) -> dict:
    if path and path.exists():
        return json.loads(path.read_text())
    return {"courses": {}}


# ---------------------------------------------------------------- first-run setup
_COURSE_CODE = __import__("re").compile(r"^\s*([A-Z]{2,5})\s?(\d{3,5}[A-Z0-9]{0,2})\b")
_ROMAN = {"Ii", "Iii", "Iv", "Vi", "Vii", "Viii"}
_SMALL = {"And", "Of", "To", "In", "For", "The", "A", "On"}


def course_code(name: str) -> str | None:
    """'BIOL 10103-001 - PRINCIPLES OF BIOLOGY' -> 'BIOL 10103' (None if no code)."""
    m = _COURSE_CODE.match(name or "")
    return f"{m[1]} {m[2]}" if m else None


def course_title(name: str) -> str:
    """'BIOL 10103-001 - PRINCIPLES OF BIOLOGY II' -> 'Principles of Biology II'."""
    title = name.split(" - ", 1)[1] if " - " in name else name
    words = []
    for i, w in enumerate(title.split(" (")[0].split()):
        t = w.capitalize()
        if t in _ROMAN:
            t = w.upper()
        elif i and t in _SMALL:
            t = w.lower()
        words.append(t)
    return " ".join(words) or name


def suggest_courses(raw: dict, rules: dict) -> list[dict]:
    """Classes found on Blackboard, for the setup screen: one per course code (a merged
    section counts once, the one with the most items), with the categories Blackboard uses."""
    best: dict[str, dict] = {}
    for c in raw.get("courses", []):
        code = course_code(c.get("name", ""))
        if not code or not c.get("items"):
            continue
        if code not in best or len(c["items"]) > len(best[code]["items"]):
            best[code] = c
    out = []
    for code, c in best.items():
        counts: dict[str, int] = {}
        for i in c["items"]:
            cat = i.get("category") or "Uncategorised"
            counts[cat] = counts.get(cat, 0) + 1
        # "set up" exactly the way build_view matches a rule to a course: key inside the name
        done = next((k for k in rules.get("courses", {}) if k.lower() in c["name"].lower()), None)
        out.append({"key": done or code, "label": course_title(c["name"]), "name": c["name"].split(" (")[0],
                    "items": len(c["items"]), "configured": done is not None,
                    "categories": [{"name": n, "count": k} for n, k in sorted(counts.items(), key=lambda x: -x[1])]})
    return sorted(out, key=lambda x: x["key"])


def apply_setup(rules: dict, picks: list[dict]) -> dict:
    """Merge setup choices into the rules. Each pick: {key, label, categories?: [{name, weight}]}.
    No categories (or all weights 0) = count points, which works with no syllabus at hand.
    A class already set up keeps its rules unless new weights are given."""
    out = json.loads(json.dumps(rules or {}))
    out.setdefault("courses", {})
    for p in picks:
        key = str(p.get("key", "")).strip()
        if not key:
            continue
        rule = out["courses"].get(key, {})
        if p.get("label"):
            rule["label"] = str(p["label"]).strip()[:60]
        cats = [c for c in (p.get("categories") or []) if isinstance(c.get("weight"), (int, float)) and c["weight"] > 0]
        if cats:
            rule["categories"] = [{"name": str(c["name"])[:80], "weight": float(c["weight"]), "category": [str(c["name"])]}
                                  for c in cats]
        out["courses"][key] = rule
    return out


def check_rules(rules: dict) -> list[str]:
    """Problems with a weights file, as plain sentences. Empty list means valid."""
    errs = []
    if not isinstance(rules.get("courses"), dict) or not rules["courses"]:
        return ["No courses in the weights file, so grades are not weighted."]
    for key, r in rules["courses"].items():
        if not isinstance(r, dict):
            errs.append(f"{key}: must be an object.")
            continue
        if key.strip().isdigit():
            errs.append(f"{key}: course keys need letters too (for example 'CSCE {key}'); "
                        "browsers reorder all-digit keys.")
        cats = r.get("categories")
        if cats is None:
            if r.get("mode", "points") != "points":
                errs.append(f"{key}: a course with no categories must use mode 'points'.")
            continue
        names = [c.get("name") for c in cats]
        if len(set(names)) != len(names):
            errs.append(f"{key}: category names must be unique.")
        for c in cats:
            if not isinstance(c.get("weight"), (int, float)) or c["weight"] < 0:
                errs.append(f"{key} / {c.get('name')}: weight must be a number of 0 or more.")
            if not (c.get("match") or c.get("category")):
                errs.append(f"{key} / {c.get('name')}: needs 'match' or 'category' text.")
            if c.get("mode", "points") not in ("points", "percent"):
                errs.append(f"{key} / {c.get('name')}: mode must be 'points' or 'percent'.")
        for si in r.get("syllabus_items", []):
            try:
                datetime.fromisoformat(si["due"])
            except (KeyError, TypeError, ValueError):
                errs.append(f"{key} / syllabus item {si.get('name')}: 'due' must be an ISO time with offset, "
                            "e.g. 2026-12-09T12:15:00-06:00.")
            if not si.get("name"):
                errs.append(f"{key}: every syllabus item needs a 'name'.")
        for rr in r.get("recurring", []):
            try:
                assert rr["weekday"].lower() in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
                date.fromisoformat(rr["until"]); rr.get("name") or 1 / 0
            except Exception:  # noqa: BLE001
                errs.append(f"{key} / recurring {rr.get('name')}: needs name, weekday (e.g. 'sunday') and until (YYYY-MM-DD).")
        total = sum(c.get("weight", 0) for c in cats
                    if isinstance(c.get("weight"), (int, float)))
        if abs(total - 100) > 0.01:
            errs.append(f"{key}: weights add up to {total:g}, not 100.")
    return errs


def grade_history(course: dict, rule: dict, courses: list[dict]) -> list[dict]:
    """The weighted grade as it stood after each due date, for a trend line.

    At date d, only graded items due on or before d count; everything later is
    treated as not graded yet. Items with no due date join at the last point.
    """
    def asof(items: list[dict], cutoff: str | None) -> list[dict]:
        out = []
        for i in items:
            later = cutoff is not None and (not i["due"] or i["due"][:10] > cutoff)
            out.append(dict(i, graded=False) if later else i)
        return out

    dates = sorted({i["due"][:10] for i in course["items"] if i["graded"] and i["due"]})
    points = []
    for d in [*dates, None]:
        cs = [dict(c, items=asof(c["items"], d)) for c in courses]
        me = next(c for c in cs if c["name"] == course["name"])
        g = ug.weighted_grade(me, rule, cs)["grade"]
        if g is not None:
            points.append({"date": d or datetime.now().date().isoformat(), "grade": round(g, 2)})
    # one point per date; drop leading points before anything was graded
    return [p for k, p in enumerate(points) if k == 0 or p["date"] != points[k - 1]["date"]]


def grade_impact(course: dict, rule: dict, courses: list[dict]) -> dict[str, float]:
    """How much of the FINAL course grade each item is worth, in percentage points.

    points category:  weight * item_points / all_points_in_category (graded or not)
    percent category: weight / (items in category - dropped)
    whole-course points (no categories): 100 * item_points / course_total_points
    Bonus items get the share their points would have; they only ever add.
    Keyed by column_id.
    """
    res = ug.weighted_grade(course, rule, courses)
    bonus_words = rule.get("bonus", [])
    def poss(i):
        return float(i["possible"]) if ug._num(i["possible"]) and float(i["possible"]) > 0 else 0.0
    def is_bonus(i):
        return ug._has(i["name"], bonus_words) or poss(i) == 0
    items = [i for i in res["items"] if i.get("counts_toward_grade", True)]
    out = {}
    if res["mode"] == "points":
        total = sum(poss(i) for i in items if not is_bonus(i)) or 1
        return {i["column_id"]: 100 * poss(i) / total for i in items if i.get("column_id")}
    for cat in res["categories"]:
        group = [i for i in items if i.get("syllabus_category") == cat["name"]]
        if cat.get("mode") == "percent":
            crule = next(c for c in rule["categories"] if c["name"] == cat["name"])
            # count the items the syllabus promises (expected_count), not just the ones posted so far
            count = max(len([i for i in group if not is_bonus(i)]), crule.get("expected_count", 0))
            n = max(1, count - crule.get("drop_lowest", 0))
            for i in group:
                out[i["column_id"]] = cat["weight"] / n
        else:
            total = sum(poss(i) for i in group if not is_bonus(i))
            for i in group:
                # a bonus in a category with nothing else posted has no meaningful share yet
                out[i["column_id"]] = cat["weight"] * poss(i) / total if total else None
    return out


def with_syllabus_items(courses: list[dict], rules: dict) -> list[dict]:
    """Copies of the courses with the syllabus's not-yet-posted items added.

    A rule may list `syllabus_items` (e.g. a final exam Blackboard hasn't created yet).
    Each one is added as an ungraded item unless Blackboard already has an item whose
    name contains it, so nothing ever shows twice. The raw data is never modified, so
    these never reach the history database.
    """
    out = []
    for c in courses:
        c2 = dict(c, items=list(c["items"]))
        for key, rule in rules.get("courses", {}).items():
            if key.lower() not in c["name"].lower():
                continue
            overrides = {k.lower(): v for k, v in rule.get("due_overrides", {}).items()}
            if overrides:   # a real time the gradebook gets wrong (e.g. final exam start time)
                c2["items"] = [dict(i, due=datetime.fromisoformat(overrides[i["name"].lower()])
                                    .astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"))
                               if i["name"].lower() in overrides else i for i in c2["items"]]
            have = [i["name"].lower() for i in c["items"]]
            for si in rule.get("syllabus_items", []):
                if any(si["name"].lower() in h or h in si["name"].lower() for h in have):
                    continue  # Blackboard has posted it: use the real one
                due = datetime.fromisoformat(si["due"]).astimezone(timezone.utc)
                c2["items"].append({
                    "name": si["name"], "category": si.get("bb_category", "Syllabus"),
                    "score": None, "possible": si.get("points", 100), "status": "Not graded",
                    "graded": False, "exempt": False,
                    "due": due.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "counts_toward_grade": True,
                    "column_id": "syllabus-" + "".join(ch for ch in si["name"].lower() if ch.isalnum()),
                    "content_id": None, "link": None, "from_syllabus": True,
                    "note": si.get("note"),
                })
            c2["items"] += recurring_items(c["items"], rule)
        out.append(c2)
    return out


def recurring_items(posted: list[dict], rule: dict, today: date | None = None) -> list[dict]:
    """Upcoming occurrences of a repeating deadline ("Packback post every Sunday 11:59 PM").

    Blackboard only creates a column after each one is graded, so without this a weekly
    obligation is invisible. Config, per course:
      "recurring": [{"name": "Packback discussion post", "weekday": "sunday", "time": "23:59",
                     "until": "2026-12-06", "category": "discussion", "points": 5,
                     "skip": ["2026-11-22"], "note": "..."}]
    An occurrence retires when Blackboard has an item in that category due within a day.
    """
    today = today or datetime.now().date()
    days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
    out = []
    for rr in rule.get("recurring", []):
        want = days.index(rr["weekday"].lower())
        hh, mm = (int(x) for x in rr.get("time", "23:59").split(":"))
        until = date.fromisoformat(rr["until"])
        skip = set(rr.get("skip", []))
        cat = rr.get("category", "").lower()
        real = []
        for i in posted:
            if i.get("due") and cat and (cat in (i.get("category") or "").lower() or cat in i["name"].lower()):
                real.append(datetime.fromisoformat(i["due"].replace("Z", "+00:00")).astimezone().date())
        d = today + timedelta(days=(want - today.weekday()) % 7)
        while d <= until:
            if d.isoformat() not in skip and not any(abs((d - r).days) <= 1 for r in real):
                due = datetime.combine(d, datetime.min.time()).replace(hour=hh, minute=mm).astimezone()
                out.append({
                    "name": f"{rr['name']} ({d:%b} {d.day})", "category": rr.get("bb_category", cat.title() or "Syllabus"),
                    "score": None, "possible": rr.get("points", 0), "status": "Not graded",
                    "graded": False, "exempt": False,
                    "due": due.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "counts_toward_grade": True,
                    "column_id": "recurring-" + "".join(ch for ch in rr["name"].lower() if ch.isalnum()) + d.strftime("%m%d"),
                    "content_id": None, "link": None, "from_syllabus": True, "recurring": True,
                    "note": rr.get("note"),
                })
            d += timedelta(days=7)
    return out


def with_content_dues(courses: list[dict], raw: dict) -> list[dict]:
    """Add Blackboard content that has a due date but no gradebook column.

    Instructors sometimes post a dated assignment that never gets a grade column (or gets
    one late). Without this it would be invisible. Copies only; raw is never modified.
    """
    contents = {c["id"]: c["contents"] for c in raw.get("all_courses", [])}
    out = []
    for c in courses:
        linked = {i.get("content_id") for i in c["items"] if i.get("content_id")}
        extra = [{"name": x["title"], "category": "Content", "score": None, "possible": None,
                  "status": "Not graded", "graded": False, "exempt": False, "due": x["due"],
                  "counts_toward_grade": False, "column_id": "content-" + x["id"],
                  "content_id": x["id"], "link": x.get("link"), "from_content": True}
                 for x in contents.get(c["id"], []) if x.get("due") and x["id"] not in linked]
        out.append(dict(c, items=c["items"] + extra) if extra else c)
    return out


def build_view(raw: dict, rules: dict, days: int = 14) -> dict:
    """Apply the syllabus weights to collected data. Fast; no network."""
    keys = list(rules.get("courses", {}))
    courses = with_content_dues(with_syllabus_items(raw["courses"], rules), raw)
    cards, label_of, impact_of = [], {}, {}
    for n, key in enumerate(keys):
        rule = rules["courses"][key]
        matches = [c for c in courses if key.lower() in c["name"].lower()]
        if not matches:
            continue
        course = max(matches, key=lambda c: len(c["items"]))  # merged sections
        res = ug.weighted_grade(course, rule, courses)
        impact = grade_impact(course, rule, courses)
        for i in course["items"]:
            impact_of[(course["name"], i.get("column_id"))] = impact.get(i.get("column_id"))
        label = rule.get("label") or key
        label_of[course["name"]] = (label, n)
        bb_pct = course.get("blackboard_reported_overall")
        cards.append({
            "key": key, "label": label, "slot": n, "course_id": course["id"],
            "name": course["name"].split(" (")[0], "source": rule.get("source", ""),
            "rule": rule,
            "blackboard": float(bb_pct) if ug._num(bb_pct) else None,
            "grade": res["grade"],
            "letter": ug.letter(res["grade"]) if res["grade"] is not None else None,
            "graded_weight": res["graded_weight"], "mode": res["mode"],
            "categories": res["categories"], "unmatched": res["unmatched"],
            "history": grade_history(course, rule, courses),
            "course_url": ug.item_url(course["id"], None),
            "items": [{"name": i["name"],
                       "category": i.get("syllabus_category")
                       or ("All graded work" if res["mode"] == "points" else None),
                       "score": i["score"], "possible": i["possible"],
                       "bb_category": i.get("category"),   # Blackboard's own category label
                       "status": i["status"], "due": i["due"], "graded": i["graded"],
                       "counts": i["counts_toward_grade"],
                       "course_id": next((c["id"] for c in courses
                                          if c["name"] == i.get("course")), course["id"]),
                       "column_id": i.get("column_id"),
                       "updated": i.get("updated"),
                       "impact": impact.get(i.get("column_id")),
                       "from_syllabus": i.get("from_syllabus", False), "note": i.get("note"),
                       "content_type": i.get("content_type"),
                       "url": i.get("link") or ug.item_url(next((c["id"] for c in courses
                                                if c["name"] == i.get("course")), course["id"]),
                                          i.get("content_id"))}
                      for i in res["items"]],
        })

    def tag(full: str) -> dict:
        lab, slot = label_of.get(full, (full.split(" (")[0].split(" - ")[0], None))
        return {"course": lab, "slot": slot}

    groups = ug.due_report(courses, days)
    due = {k: [{**{x: y for x, y in r.items() if x not in ("_due", "course")},
                **tag(r["course"]), "impact": impact_of.get((r["course"], r.get("column_id")))}
               for r in v] for k, v in groups.items()}
    posts = [{**{k: v for k, v in a.items() if k != "course_full"}, **tag(a["course_full"])}
             for a in raw["announcements"]]
    # ---- classes: every enrolled course with its content outline ----
    card_by_id = {c["course_id"]: c for c in cards}
    id_to_name = {c["id"]: c["name"] for c in raw.get("all_courses", [])}
    classes = []
    for c in raw.get("all_courses", []):
        card = card_by_id.get(c["id"])
        classes.append({"course_id": c["id"], "name": c["name"].split(" (")[0], "code": c["code"],
                        "label": card["label"] if card else tag(c["name"])["course"],
                        "slot": card["slot"] if card else None,
                        "grade": card["grade"] if card else None,
                        "academic": bool(card),
                        "course_url": f"{ug.BASE}/ultra/courses/{c['id']}/outline",
                        "contents": c["contents"]})
    classes.sort(key=lambda k: (not k["academic"], k["slot"] if k["slot"] is not None else 99, k["label"]))

    # ---- calendar: Blackboard events (class meetings etc.) + every dated assignment ----
    calendar = [{**e, **tag(id_to_name.get(e["course_id"], e["course_id"] or ""))}
                for e in raw.get("calendar", [])]
    due_items = []
    for c in courses:
        for i in c["items"]:
            if i["due"]:
                due_items.append({**tag(c["name"]), "item": i["name"], "due": i["due"],
                                  "url": i.get("link") or ug.item_url(c["id"], i.get("content_id")),
                                  "status": i["status"], "graded": i["graded"],
                                  "score": i["score"], "possible": i["possible"],
                                  "impact": impact_of.get((c["name"], i.get("column_id"))),
                                  "from_syllabus": i.get("from_syllabus", False), "note": i.get("note")})

    return {"student": raw["student"], "term": rules.get("term", ""),
            "fetched": raw["fetched"], "days": days, "ann_days": raw["ann_days"],
            "weights_problems": check_rules(rules),
            "courses": cards, "due": due, "announcements": posts,
            "announcements_blocked": [b.split(" (")[0] for b in raw["blocked"]],
            "classes": classes, "calendar": calendar, "due_items": due_items}


def what_if(raw: dict, rules: dict, key: str, scores: dict, added: list[dict]) -> dict:
    """Your grade if some scores were different. Nothing is stored.

    `scores` maps column_id -> a hypothetical score (any item: graded, submitted and
    waiting, or not done yet; a syllabus-only final works too). `added` are made-up
    assignments: {name, category, possible, score}. Runs the exact same weighting as the
    real grade, so a what-if can never disagree with how the real grade is computed.
    """
    rule = rules["courses"][key]
    courses = with_content_dues(with_syllabus_items(raw["courses"], rules), raw)
    matches = [c for c in courses if key.lower() in c["name"].lower()]
    if not matches:
        raise KeyError(key)
    course = max(matches, key=lambda c: len(c["items"]))
    real = ug.weighted_grade(course, rule, courses)

    items, changed = [], []
    for i in course["items"]:
        col = i.get("column_id")
        if col in scores and i.get("counts_toward_grade"):
            v = scores[col]
            items.append(dict(i, score=float(v), graded=True, exempt=False, whatif=True))
            changed.append(col)
        else:
            items.append(i)
    for n, a in enumerate(added):
        items.append({"name": a["name"], "category": "What-if", "force_category": a.get("category"),
                      "score": float(a["score"]), "possible": float(a["possible"]),
                      "status": "What-if", "graded": True, "exempt": False, "due": None,
                      "counts_toward_grade": True, "column_id": f"whatif-{n}", "whatif": True,
                      "content_id": None, "link": None})
    hypo = dict(course, items=items)
    res = ug.weighted_grade(hypo, rule, [hypo if c is course else c for c in courses])
    by_col = {i.get("column_id"): i for i in res["items"]}
    return {
        "key": key, "real": real["grade"], "real_letter": ug.letter(real["grade"]) if real["grade"] is not None else None,
        "grade": res["grade"], "letter": ug.letter(res["grade"]) if res["grade"] is not None else None,
        "graded_weight": res["graded_weight"], "categories": res["categories"],
        "real_categories": real["categories"], "changed": changed,
        "added": [{"column_id": f"whatif-{n}", **a,
                   "category": by_col.get(f"whatif-{n}", {}).get("syllabus_category") or a.get("category")}
                  for n, a in enumerate(added)],
    }


def done_key(r: dict) -> str:
    return f"{r['course']}|{r['item']}|{r['due_local']}"


def apply_done(view: dict, done: dict[str, str]) -> dict:
    """Move items you marked done out of the to-do lists into 'submitted, waiting'.

    Only for work Blackboard can't confirm yet. The mark is keyed on course, item and due
    time, so if the due date moves, the item comes back on its own.
    """
    due = view["due"]
    for k in ("due_soon", "overdue_not_submitted"):
        keep = []
        for r in due[k]:
            if done_key(r) in done:
                due["submitted_waiting"].append(dict(r, marked_done=done[done_key(r)], submitted=True))
            else:
                keep.append(r)
        due[k] = keep
    return view


def print_check(view: dict) -> None:
    """Where every graded item landed. For an agent (or a person) to verify weights."""
    for p in view["weights_problems"]:
        print(f"  PROBLEM: {p}")
    for c in view["courses"]:
        g = f"{c['grade']:.2f}%" if c["grade"] is not None else "-"
        bb = f"{c['blackboard']:.2f}%" if c["blackboard"] is not None else "none"
        gw = (f"{c['graded_weight']:g}% of course weight graded"
              if c["graded_weight"] else "graded on total points")
        print(f"\n  {c['label']}  [key: {c['key']}]   grade {g}   ({gw})   Blackboard: {bb}")
        for cat in c["categories"]:
            pct = f"{cat['pct']:.2f}%" if cat["pct"] is not None else "not graded yet"
            extra = f"  +{cat['bonus']:g} bonus" if cat["bonus"] else ""
            drop = f"  dropped: {', '.join(cat['dropped'])}" if cat.get("dropped") else ""
            print(f"    {cat['name']:<28} weight {cat['weight']:<4g} {pct:<16}"
                  f"{cat['graded']}/{cat['total']} graded{extra}{drop}")
            for i in c["items"]:
                if i["category"] == cat["name"] and i["graded"]:
                    s = (f"{float(i['score']):g} / {float(i['possible']):g}"
                         if ug._num(i["score"]) and ug._num(i["possible"]) else i["status"])
                    print(f"        {i['name'][:54]:<56}{s}")
        if c["unmatched"]:
            print(f"    UNMATCHED (graded, but in no category): {', '.join(c['unmatched'])}")
    print()


if __name__ == "__main__":
    import argparse
    import sys

    ap = argparse.ArgumentParser(description="Check uark_weights.json against your grades.")
    ap.add_argument("command", choices=["check"])
    ap.add_argument("--fresh", action="store_true", help="fetch from Blackboard first")
    ap.add_argument("--weights", help="path to uark_weights.json (default: search here and up)")
    args = ap.parse_args()
    import platform_utils
    cache = platform_utils.cache_dir() / "raw.json"
    if args.fresh or not cache.exists():
        raw = collect()
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(raw))
    else:
        raw = json.loads(cache.read_text())
    path = ug.find_weights(args.weights)
    if not path:
        sys.exit("No uark_weights.json here or in a parent folder; pass --weights PATH.")
    print(f"Weights: {path}\nData fetched: {raw['fetched']}")
    rules = load_rules(path)
    view = build_view(raw, rules)
    print_check(view)
    import syllabus_audit
    gaps = syllabus_audit.audit(rules, view, path.parent)
    print(f"  SYLLABUS AUDIT: {len(gaps)} upcoming syllabus date(s) not accounted for")
    for g in gaps:
        print(f"    {g['start']}  {g['course']:<20} {g['text'][:100]}")
    if gaps:
        print("  Resolve each: add it to 'syllabus_items', or add {date, text, decision} to 'reviewed_dates'.")
    sys.exit(1 if view["weights_problems"] or gaps else 0)
