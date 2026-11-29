"""Your own due items: stored, validated, merged into the due lists."""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import my_items as mi  # noqa: E402

TZ = timezone(timedelta(hours=-6))
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=TZ)


def test_add_update_done_delete_round_trip(tmp_path):
    f = tmp_path / "my_items.json"
    items = mi.load(f)
    a = mi.add(items, {"title": "  Lab report  on paper ", "due": "2026-11-30T23:59", "course": "Digital Design", "slot": 1})
    assert a["title"] == "Lab report on paper" and a["course"] == "Digital Design" and a["slot"] == 1 and not a["done"]
    assert a["due"].startswith("2026-11-30T23:59")
    mi.save(f, items)
    items = mi.load(f)
    mi.update(items, a["id"], {"done": True, "title": "Lab report", "hack": "ignored"})
    assert items[0]["done"] and items[0]["title"] == "Lab report" and "hack" not in items[0]
    assert mi.delete(items, a["id"]) and items == []
    with pytest.raises(KeyError):
        mi.update(items, "nope", {"done": True})


def test_bad_input_is_refused():
    with pytest.raises(ValueError):
        mi.add([], {"title": "  ", "due": "2026-11-30T23:59"})
    with pytest.raises(ValueError):
        mi.add([], {"title": "x", "due": "next tuesday"})
    item = mi.add([], {"title": "x", "due": "2026-11-30T09:00", "slot": 999})
    assert item["slot"] is None and item["course"] == "Personal"


def test_merge_puts_items_in_the_right_lists():
    items = [mi.add([], {"title": "Soon", "due": "2026-11-30T10:00-06:00"}),
             mi.add([], {"title": "Late", "due": "2026-11-28T10:00-06:00"}),
             {**mi.add([], {"title": "Finished", "due": "2026-12-01T10:00-06:00"}), "done": True}]
    view = {"due": {"due_soon": [{"item": "BB", "due_local": "2026-11-29T23:59:00-06:00"}]}}
    mi.merge(view, items, NOW)
    assert [r["item"] for r in view["due"]["due_soon"]] == ["BB", "Soon"], "sorted by due time"
    assert view["due"]["due_soon"][1]["mine"] and view["due"]["due_soon"][1]["url"] is None
    assert [r["item"] for r in view["due"]["overdue_not_submitted"]] == ["Late"]
    assert view["due"]["submitted_waiting"][0]["item"] == "Finished" and view["due"]["submitted_waiting"][0]["submitted"]
