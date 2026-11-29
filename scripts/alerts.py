"""What Duely tells you about, once each: new or changed grades, work due within 24 hours,
and new announcements.

    new, state = compute(raw, view, state, now)

`raw` is a full fetch (dashboard_data.collect), `view` its build_view() with your "done"
marks applied. `state` (kept in <app home>/alerts.json) remembers what was already seen.
The very first run only records what is there, so you don't get every old grade at once;
due-soon alerts are the exception, they are useful from the first check.

The menu bar app (macOS) reads the queue over /api/alerts and shows each one as a
notification. Nothing here talks to Blackboard: it only compares two snapshots.
"""
from __future__ import annotations

import html
import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path

DUE_WINDOW_H = 24        # warn about work due within this many hours
QUEUE = 50               # alerts kept for the menu bar app to pick up
SEEN_POSTS = 500         # announcement ids remembered


def load(path: Path) -> dict:
    try:
        st = json.loads(path.read_text())
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


def save(path: Path, st: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(st))
    tmp.replace(path)


def _short(course_name: str) -> str:
    return course_name.split(" (")[0]


def _score(score, possible) -> str:
    def num(x):
        return f"{x:g}" if isinstance(x, (int, float)) else str(x)
    if isinstance(score, (int, float)) and isinstance(possible, (int, float)) and possible:
        return f"{num(score)}/{num(possible)} ({score / possible:.0%})"
    return num(score) if possible in (None, 0) else f"{num(score)}/{num(possible)}"


def _plain(text: str, limit: int = 300) -> str:
    """Announcement HTML as one readable line, cut at a word near `limit`."""
    t = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    t = re.sub(r"\s+", " ", t).strip()
    return t if len(t) <= limit else t[:limit].rsplit(" ", 1)[0] + "…"


def _item_url(course_id, content_id) -> str | None:
    """Blackboard's own link to the item (the same one the dashboard uses)."""
    try:
        import uark_grades as ug
        return ug.item_url(course_id, content_id)
    except Exception:  # noqa: BLE001
        return None


def _pct(x) -> str:
    return f"{x:.1f}%" if isinstance(x, (int, float)) else "?"


def _when(due: datetime, now: datetime) -> str:
    day = "today" if due.date() == now.date() else "tomorrow" if due.date() == (now + timedelta(days=1)).date() \
        else due.strftime("%a")
    return f"{day} at {due.strftime('%I:%M %p').lstrip('0')}"


def compute(raw: dict, view: dict, st: dict, now: datetime) -> tuple[list[dict], dict]:
    """Compare a fresh fetch with what was seen before. Returns (new alerts, new state).
    A partial (quick) fetch is skipped: it has no submission checks or announcements."""
    if raw.get("partial"):
        return [], st
    first = not st.get("initialised")
    seq = int(st.get("seq", 0))
    out: list[dict] = []

    def add(kind: str, title: str, subtitle: str, body: str, page: str, url: str | None = None) -> None:
        nonlocal seq
        seq += 1
        out.append({"id": seq, "kind": kind, "title": title, "subtitle": subtitle, "body": body,
                    "page": page, "url": url, "at": now.isoformat(timespec="seconds")})

    # Each notification should answer the question by itself: the score and what it did to
    # the class grade; what is due, when, and what it's worth; the announcement's own text.
    cards = {c.get("course_id"): c for c in view.get("courses", [])}
    names = {c.get("name"): c.get("id") for c in raw.get("courses", [])}

    def label(course_id=None, name: str = "") -> str:
        card = cards.get(course_id or names.get(name))
        return (card or {}).get("label") or _short(name)

    old_class = dict(st.get("class_grades", {}))
    new_class = {cid: [c.get("grade"), c.get("letter")] for cid, c in cards.items() if c.get("grade") is not None}

    def class_line(cid) -> str:
        now_g = new_class.get(cid)
        if not now_g:
            return ""
        line = f"Class grade now {_pct(now_g[0])}{' ' + now_g[1] if now_g[1] else ''}"
        before = old_class.get(cid)
        if before and isinstance(before[0], (int, float)) and abs(before[0] - now_g[0]) >= 0.05:
            line += f" (was {_pct(before[0])})"
        return line + "."

    grades = dict(st.get("grades", {}))       # course|column -> "score/possible"; never pruned,
    for c in raw.get("courses", []):          # so a class that failed to load can't re-announce
        for i in c.get("items", []):
            if not i.get("graded") or i.get("score") is None or i.get("exempt"):
                continue
            key = f"{c.get('id')}|{i.get('column_id') or i.get('name')}"
            val = _score(i["score"], i.get("possible"))
            before = grades.get(key)
            cat = i.get("category") if i.get("category") not in (None, "Uncategorised") else ""
            link = i.get("link") or _item_url(c.get("id"), i.get("content_id"))
            if not first and before is None:
                add("grade", f"{val} on {i['name']}", f"{label(c.get('id'), c['name'])} · new grade",
                    " ".join(x for x in (class_line(c.get("id")), f"Category: {cat}." if cat else "") if x), "#/grades", link)
            elif not first and before != val:
                add("grade", f"{i['name']} regraded: {val}", f"{label(c.get('id'), c['name'])} · grade changed",
                    " ".join(x for x in (f"Was {before}.", class_line(c.get("id"))) if x), "#/grades", link)
            grades[key] = val

    seen = list(st.get("posts", []))
    known = set(seen)
    for a in raw.get("announcements", []):
        pid = str(a.get("id") or f"{a.get('course_full')}|{a.get('title')}|{a.get('posted_local')}")
        if pid in known:
            continue
        if not first:
            add("announcement", a.get("title") or "New announcement",
                f"{label(name=a.get('course_full', ''))} · announcement",
                _plain(a.get("body", "")) or "(no text)", "#/announcements")
        known.add(pid)
        seen.append(pid)

    warned = {k: v for k, v in st.get("due", {}).items()
              if datetime.fromisoformat(v) > now - timedelta(days=2)}    # forget long-past ones
    for r in view.get("due", {}).get("due_soon", []):
        try:
            due = datetime.fromisoformat(r["due_local"])
        except (KeyError, TypeError, ValueError):
            continue
        if due.tzinfo is None:
            due = due.astimezone()
        if not (now < due <= now + timedelta(hours=DUE_WINDOW_H)):
            continue
        key = f"{r.get('course')}|{r.get('item')}|{r['due_local']}"
        if key in warned:
            continue
        sub = r.get("submission")
        state = ("Draft saved, not submitted yet" if sub == "draft" else "Not submitted yet")
        worth = []
        if isinstance(r.get("possible"), (int, float)) and r["possible"]:
            worth.append(f"{r['possible']:g} points")
        if isinstance(r.get("impact"), (int, float)) and r["impact"] > 0:
            worth.append(f"{r['impact']:.1f}% of your grade")
        body = state + (f" · worth {' / '.join(worth)}" if worth else "") + "."
        add("due", f"{r.get('item') or 'Assignment'}: due {_when(due, now)}", f"{r.get('course')} · due soon", body, "#/due", r.get("url"))
        warned[key] = due.isoformat()

    new_state = {"initialised": True, "seq": seq, "grades": grades, "class_grades": {**old_class, **new_class}, "posts": seen[-SEEN_POSTS:],
                 "due": warned, "queue": (list(st.get("queue", [])) + out)[-QUEUE:],
                 "checked": now.isoformat(timespec="seconds")}
    return out, new_state


def due_soon_count(view: dict, now: datetime) -> int:
    """How many open items are due within DUE_WINDOW_H hours (the menu bar badge)."""
    n = 0
    for r in view.get("due", {}).get("due_soon", []):
        try:
            due = datetime.fromisoformat(r["due_local"])
        except (KeyError, TypeError, ValueError):
            continue
        due = due if due.tzinfo else due.astimezone()
        n += now < due <= now + timedelta(hours=DUE_WINDOW_H)
    return n


def upcoming(view: dict, now: datetime, hours: int = 72, limit: int = 6) -> list[dict]:
    """Open work due in the next `hours`, soonest first, for the menu bar menu."""
    rows = []
    for r in view.get("due", {}).get("due_soon", []):
        try:
            due = datetime.fromisoformat(r["due_local"])
        except (KeyError, TypeError, ValueError):
            continue
        due = due if due.tzinfo else due.astimezone()
        if now < due <= now + timedelta(hours=hours):
            rows.append((due, {"title": r.get("item") or "Assignment", "course": r.get("course") or "",
                               "when": _when(due, now), "due": due.isoformat(), "url": r.get("url")}))
    return [x for _, x in sorted(rows, key=lambda t: t[0])][:limit]
