"""SQLite history for uark-grades: every refresh is a timestamped snapshot.

Database: grades.db in platform_utils.data_dir(): ~/.local/share/uark-grades on macOS,
%LOCALAPPDATA%\\Gradebook\\data on Windows (kept out of cloud-synced folders on purpose).

Tables (all times are ISO 8601 with a UTC offset):
  fetches        one row per refresh: id, fetched_at, student
  courses        Blackboard course id -> name, code, dashboard label and colour slot
  items          one row per gradebook column: name, categories, points, due, link
  scores         snapshot of every item's score/status at every fetch
  events         what changed: kind = graded | regraded | submitted
                 'at' is Blackboard's own lastRelevantDate when it has one, else the fetch time
  announcements  every announcement ever seen, with the fetch that first saw it
  acks           "New" tags you dismissed by hovering (key = kind|course|title|time)
  seen           when each tab's badge was last dismissed
  done           items you marked done by holding a card (key = course|item|due_local),
                 for work Blackboard can't confirm yet (zyBooks before sync, Packback)
  course_grades  the syllabus-weighted grade of each course at each fetch

Agents can read it directly:
  sqlite3 ~/.local/share/uark-grades/grades.db "PRAGMA query_only=ON; SELECT * FROM events ORDER BY at DESC LIMIT 20"
or through the dashboard: GET /api/sql?q=SELECT...  (read-only connection, SELECT/WITH only)
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import platform_utils  # noqa: E402  (same folder; every entry point puts it on sys.path)

DB_PATH = platform_utils.data_dir() / "grades.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS fetches (
  id INTEGER PRIMARY KEY, fetched_at TEXT NOT NULL, student TEXT);
CREATE TABLE IF NOT EXISTS courses (
  course_id TEXT PRIMARY KEY, name TEXT, code TEXT, label TEXT, slot INTEGER);
CREATE TABLE IF NOT EXISTS items (
  course_id TEXT, column_id TEXT, name TEXT, bb_category TEXT, syllabus_category TEXT,
  possible REAL, due TEXT, content_id TEXT, url TEXT, counts INTEGER,
  PRIMARY KEY (course_id, column_id));
CREATE TABLE IF NOT EXISTS scores (
  fetch_id INTEGER, course_id TEXT, column_id TEXT, score REAL, possible REAL,
  status TEXT, graded INTEGER, bb_updated TEXT,
  PRIMARY KEY (fetch_id, course_id, column_id));
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY, fetch_id INTEGER, at TEXT, kind TEXT,
  course_id TEXT, column_id TEXT, item TEXT,
  old_score REAL, new_score REAL, possible REAL, old_status TEXT, new_status TEXT);
CREATE TABLE IF NOT EXISTS announcements (
  ann_key TEXT PRIMARY KEY, course_id TEXT, title TEXT, body TEXT,
  posted_at TEXT, first_seen_fetch INTEGER);
CREATE TABLE IF NOT EXISTS course_grades (
  fetch_id INTEGER, course_id TEXT, label TEXT, grade REAL, blackboard REAL,
  graded_weight REAL, PRIMARY KEY (fetch_id, course_id));
CREATE TABLE IF NOT EXISTS acks (
  key TEXT PRIMARY KEY, at TEXT);
CREATE TABLE IF NOT EXISTS done (
  key TEXT PRIMARY KEY, course TEXT, item TEXT, at TEXT);
CREATE TABLE IF NOT EXISTS seen (
  key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
CREATE INDEX IF NOT EXISTS events_at ON events (at DESC);
CREATE INDEX IF NOT EXISTS scores_item ON scores (course_id, column_id, fetch_id DESC);
"""


def connect(path: Path = DB_PATH) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Two servers may write at once (Dock app + dev copy). WAL lets readers and one writer
    # work together; the timeout waits for a busy lock instead of failing.
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.executescript(SCHEMA)
    return conn


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def record(conn: sqlite3.Connection, raw: dict, view: dict) -> int:
    """Store one fetch: snapshot every score and log what changed since the last one."""
    with conn:
        fid = conn.execute("INSERT INTO fetches (fetched_at, student) VALUES (?, ?)",
                           (raw["fetched"], raw["student"])).lastrowid
        card_of = {c["course_id"]: c for c in view["courses"]}
        syl = {(i["course_id"], i["column_id"]): (i["category"], i.get("url"))
               for c in view["courses"] for i in c["items"]}
        due_urls = {}
        for c in raw["courses"]:
            card = card_of.get(c["id"])
            conn.execute(
                "INSERT INTO courses VALUES (?,?,?,?,?) ON CONFLICT(course_id) DO UPDATE SET "
                "name=excluded.name, code=excluded.code, label=COALESCE(excluded.label, label), "
                "slot=COALESCE(excluded.slot, slot)",
                (c["id"], c["name"], c.get("code"), card and card["label"], card and card["slot"]))
            for i in c["items"]:
                col = i.get("column_id")
                if not col:
                    continue
                cat, url = syl.get((c["id"], col), (None, None))
                conn.execute(
                    "INSERT INTO items VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO UPDATE SET "
                    "name=excluded.name, bb_category=excluded.bb_category, "
                    "syllabus_category=COALESCE(excluded.syllabus_category, syllabus_category), "
                    "possible=excluded.possible, due=excluded.due, content_id=excluded.content_id, "
                    "url=COALESCE(excluded.url, url), counts=excluded.counts",
                    (c["id"], col, i["name"], i["category"], cat, _f(i["possible"]), i["due"],
                     i.get("content_id"), url, int(bool(i["counts_toward_grade"]))))
                score, graded = _f(i["score"]), int(bool(i["graded"]))
                # store the verified state, not Blackboard's misleading row status
                status = {"submitted": "Submitted", "draft": "Draft", "none": "Not submitted"}.get(
                    i.get("submission"), i["status"])
                updated = i.get("updated") or i.get("submitted_at")
                prev = conn.execute(
                    "SELECT score, status, graded FROM scores WHERE course_id=? AND column_id=? "
                    "ORDER BY fetch_id DESC LIMIT 1", (c["id"], col)).fetchone()
                conn.execute("INSERT INTO scores VALUES (?,?,?,?,?,?,?,?)",
                             (fid, c["id"], col, score, _f(i["possible"]), status, graded, updated))
                kind = None
                if graded and (prev is None or not prev["graded"]):
                    kind = "graded"
                elif graded and prev and prev["score"] != score:
                    kind = "regraded"
                elif status == "Submitted" and (
                        (prev is None and updated) or (prev is not None and prev["status"] != status)):
                    # Only when the time is known: Blackboard's timestamp, or a later
                    # refresh actually seeing the change. Never "first seen = now".
                    kind = "submitted"
                if kind:
                    conn.execute(
                        "INSERT INTO events (fetch_id, at, kind, course_id, column_id, item, old_score, "
                        "new_score, possible, old_status, new_status) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (fid, updated or raw["fetched"], kind, c["id"], col, i["name"],
                         prev["score"] if prev else None, score, _f(i["possible"]),
                         prev["status"] if prev else None, status))
        names = {c["name"]: c["id"] for c in raw["courses"]}
        for a in raw["announcements"]:
            key = a.get("id") or f"{a['course_full']}|{a['posted_local']}|{a['title']}"
            conn.execute("INSERT OR IGNORE INTO announcements VALUES (?,?,?,?,?,?)",
                         (key, names.get(a["course_full"], a["course_full"]), a["title"],
                          a["body"], a["posted_local"], fid))
        for c in view["courses"]:
            conn.execute("INSERT INTO course_grades VALUES (?,?,?,?,?,?)",
                         (fid, c["course_id"], c["label"], c["grade"], c["blackboard"],
                          c["graded_weight"]))
    return fid


def get_seen(conn: sqlite3.Connection) -> dict[str, str]:
    """What the badges were last dismissed at, per tab (activity, news, calendar)."""
    return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM seen")}


def set_seen(conn: sqlite3.Connection, key: str, value: str) -> None:
    with conn:
        conn.execute("INSERT INTO seen VALUES (?, ?, datetime('now')) ON CONFLICT(key) DO UPDATE "
                     "SET value=excluded.value, updated_at=excluded.updated_at", (key, value))


def get_acks(conn: sqlite3.Connection, limit: int = 2000) -> list[str]:
    """Items whose "New" tag was dismissed by hovering (newest first)."""
    return [r[0] for r in conn.execute("SELECT key FROM acks ORDER BY at DESC LIMIT ?", (limit,))]


def add_ack(conn: sqlite3.Connection, key: str) -> None:
    with conn:
        conn.execute("INSERT OR IGNORE INTO acks VALUES (?, datetime('now'))", (key,))


def get_done(conn: sqlite3.Connection) -> dict[str, str]:
    """Items you marked done yourself: key -> when."""
    return {r["key"]: r["at"] for r in conn.execute("SELECT key, at FROM done")}


def set_done(conn: sqlite3.Connection, key: str, done: bool, course: str = "", item: str = "") -> None:
    with conn:
        if done:
            conn.execute("INSERT OR REPLACE INTO done VALUES (?, ?, ?, datetime('now'))", (key, course, item))
        else:
            conn.execute("DELETE FROM done WHERE key=?", (key,))


def fetch_count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM fetches").fetchone()[0]


def recent_grades(conn: sqlite3.Connection, limit: int = 40) -> list[dict]:
    """Grades in the order Blackboard posted them, newest first."""
    first = conn.execute("SELECT MIN(id) FROM fetches").fetchone()[0]
    rows = conn.execute("""
        SELECT e.at, e.kind, e.item, e.old_score, e.new_score, e.possible, e.fetch_id,
               c.label, c.slot, i.url, i.syllabus_category
        FROM events e JOIN courses c USING (course_id)
        LEFT JOIN items i ON i.course_id = e.course_id AND i.column_id = e.column_id
        WHERE e.kind IN ('graded', 'regraded') AND c.label IS NOT NULL
        ORDER BY e.at DESC LIMIT ?""", (limit,)).fetchall()
    return [dict(r, since_last_refresh=(r["fetch_id"] != first)) for r in rows]


def activity(conn: sqlite3.Connection, limit: int = 150) -> list[dict]:
    """One timeline: grades posted, regrades, submissions and announcements."""
    rows = conn.execute("""
        SELECT e.at AS at, e.kind AS kind, e.item AS title, e.old_score, e.new_score, e.possible,
               c.label AS course, c.slot AS slot, i.url AS url, NULL AS body
        FROM events e JOIN courses c USING (course_id)
        LEFT JOIN items i ON i.course_id = e.course_id AND i.column_id = e.column_id
        UNION ALL
        SELECT a.posted_at, 'announcement', a.title, NULL, NULL, NULL,
               COALESCE(c.label, c.name, a.course_id), c.slot, NULL, a.body
        FROM announcements a LEFT JOIN courses c ON c.course_id = a.course_id
        ORDER BY at DESC LIMIT ?""", (limit,)).fetchall()
    return [dict(r) for r in rows]


def grade_snapshots(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("""SELECT f.fetched_at, g.course_id, g.label, g.grade, g.blackboard
                           FROM course_grades g JOIN fetches f ON f.id = g.fetch_id
                           ORDER BY f.id""").fetchall()
    return [dict(r) for r in rows]


def query(sql: str, path: Path = DB_PATH, limit: int = 1000) -> dict:
    """Run one read-only SELECT for an agent. The connection itself cannot write."""
    head = sql.lstrip().split(None, 1)[0].lower() if sql.strip() else ""
    if head not in ("select", "with") or ";" in sql.strip().rstrip(";"):
        raise ValueError("Only a single SELECT (or WITH ... SELECT) statement is allowed.")
    # query_only makes SQLite refuse any write on this connection. (A mode=ro URI can't
    # open a WAL database while another server holds it, so it isn't used.)
    conn = sqlite3.connect(path, timeout=15)
    conn.execute("PRAGMA query_only=ON")
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.execute(sql)
        rows = cur.fetchmany(limit)
        return {"columns": [d[0] for d in cur.description or []],
                "rows": [list(r) for r in rows], "truncated": len(rows) == limit}
    finally:
        conn.close()
