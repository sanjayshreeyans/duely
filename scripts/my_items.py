"""Your own due items: things Blackboard doesn't know about (a paper lab report, a study
session, a club deadline). Kept in my_items.json next to the grades history, never sent
anywhere. merge() puts them into a dashboard view's due lists, so every place that shows due
work (Due page, Overview, headline, menu bar, alerts) shows them too, tagged mine=True.
"""
from __future__ import annotations

import json
import os
import secrets
from datetime import datetime
from pathlib import Path

MAX_ITEMS = 500
FIELDS = ("title", "due", "course", "slot", "note", "done")


def load(path: Path) -> list[dict]:
    try:
        items = json.loads(path.read_text())
        return [i for i in items if isinstance(i, dict) and i.get("id")] if isinstance(items, list) else []
    except (OSError, ValueError):
        return []


def save(path: Path, items: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(items[-MAX_ITEMS:], indent=1))
    tmp.replace(path)


def clean(fields: dict) -> dict:
    """Validate what the page sent. Raises ValueError with a message for the student."""
    out: dict = {}
    if "title" in fields:
        title = " ".join(str(fields["title"] or "").split())[:140]
        if not title:
            raise ValueError("Give it a name.")
        out["title"] = title
    if "due" in fields:
        try:
            due = datetime.fromisoformat(str(fields["due"]))
        except ValueError:
            raise ValueError("Pick a date and time.") from None
        out["due"] = (due if due.tzinfo else due.astimezone()).isoformat(timespec="minutes")
    if "course" in fields:
        out["course"] = " ".join(str(fields["course"] or "").split())[:80] or "Personal"
    if "slot" in fields:
        out["slot"] = fields["slot"] if isinstance(fields["slot"], int) and 0 <= fields["slot"] < 50 else None
    if "note" in fields:
        out["note"] = str(fields["note"] or "").strip()[:500]
    if "done" in fields:
        out["done"] = bool(fields["done"])
    return out


def add(items: list[dict], fields: dict) -> dict:
    f = clean({"course": "Personal", "slot": None, "note": "", **fields, "done": False})
    if "title" not in f or "due" not in f:
        raise ValueError("Give it a name and a date.")
    item = {"id": secrets.token_hex(5), **f, "created": datetime.now().astimezone().isoformat(timespec="seconds")}
    items.append(item)
    return item


def update(items: list[dict], item_id: str, fields: dict) -> dict:
    for i in items:
        if i["id"] == item_id:
            i.update(clean({k: v for k, v in fields.items() if k in FIELDS}))
            return i
    raise KeyError(item_id)


def delete(items: list[dict], item_id: str) -> bool:
    before = len(items)
    items[:] = [i for i in items if i["id"] != item_id]
    return len(items) < before


def row(i: dict) -> dict:
    """One item in the shape the dashboard's due lists use."""
    return {"course": i.get("course") or "Personal", "item": i["title"], "due_local": i["due"],
            "url": None, "slot": i.get("slot"), "status": "Yours", "submission": None,
            "impact": None, "possible": None, "from_syllabus": False, "note": i.get("note") or None,
            "column_id": None, "mine": True, "id": i["id"]}


def merge(view: dict, items: list[dict], now: datetime) -> dict:
    """Add your items to view["due"]: open ones into due_soon (or overdue), done ones into
    submitted_waiting. Lists stay sorted by due time."""
    due = view.setdefault("due", {})
    for k in ("due_soon", "overdue_not_submitted", "submitted_waiting"):
        due.setdefault(k, [])
    for i in items:
        try:
            when = datetime.fromisoformat(i["due"])
        except (KeyError, ValueError):
            continue
        when = when if when.tzinfo else when.astimezone()
        r = row(i)
        if i.get("done"):
            due["submitted_waiting"].append({**r, "submitted": True, "marked_done": True})
        elif when < now:
            due["overdue_not_submitted"].append(r)
        else:
            due["due_soon"].append(r)
    for k in ("due_soon", "overdue_not_submitted", "submitted_waiting"):
        due[k].sort(key=lambda r: r.get("due_local") or "")
    return view
