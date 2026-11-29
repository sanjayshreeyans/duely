"""Alerts: each thing is announced once, old grades never flood the first run."""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import alerts as al  # noqa: E402

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone(timedelta(hours=-6)))


def raw(items=(), posts=(), partial=False):
    return {"partial": partial, "announcements": list(posts),
            "courses": [{"id": "_1_1", "name": "CSCE 2014 Programming (Term 1)", "items": list(items)}]}


def item(col, score, possible=100, graded=True, name=None):
    return {"column_id": col, "name": name or f"Project {col}", "score": score, "possible": possible,
            "graded": graded, "exempt": False}


def view(*due, grade=None):
    cards = [{"course_id": "_1_1", "label": "Programming II", "grade": grade, "letter": "A"}] if grade else []
    return {"courses": cards,
            "due": {"due_soon": [{"course": "CSCE", "item": n, "due_local": d.isoformat(), "possible": 25,
                                  "impact": 2.5, "submission": None} for n, d in due]}}


def test_first_run_records_quietly_then_announces_new_and_changed_grades():
    new, st = al.compute(raw([item("a", 90)], [{"id": "p1", "title": "Hi", "course_full": "CSCE"}]), view(), {}, NOW)
    assert new == [] and st["initialised"], "old grades and posts don't flood the first run"
    _, st = al.compute(raw([item("a", 90)]), view(grade=90.8), st, NOW)
    new, st = al.compute(raw([item("a", 90), item("b", 92)]), view(grade=91.2), st, NOW)
    assert [a["kind"] for a in new] == ["grade"]
    assert new[0]["title"] == "92/100 (92%) on Project b", "the score is the headline"
    assert new[0]["subtitle"] == "Programming II · new grade"
    assert new[0]["body"] == "Class grade now 91.2% A (was 90.8%).", "and what it did to the class"
    new, st = al.compute(raw([item("a", 95), item("b", 92)]), view(grade=91.2), st, NOW)
    assert new[0]["title"] == "Project a regraded: 95/100 (95%)" and new[0]["body"].startswith("Was 90/100 (90%)."), "a regrade is announced"
    new, st = al.compute(raw([item("b", 92)]), view(), st, NOW)
    assert new == [], "a class that didn't load this time says nothing"
    new, st = al.compute(raw([item("a", 95), item("b", 92)]), view(), st, NOW)
    assert new == [], "...and nothing when it comes back unchanged"


def test_announcements_once_each():
    _, st = al.compute(raw(), view(), {}, NOW)
    post = {"id": "p2", "title": "Exam moved", "course_full": "MATH 2603 Discrete (Term 1)",
            "body": "<p>The exam is now on <b>Friday</b>&nbsp;at 9 AM.</p>"}
    new, st = al.compute(raw(posts=[post]), view(), st, NOW)
    assert new[0]["title"] == "Exam moved" and new[0]["subtitle"] == "MATH 2603 Discrete · announcement"
    assert new[0]["body"] == "The exam is now on Friday at 9 AM.", "the text itself, no HTML"
    assert al.compute(raw(posts=[post]), view(), st, NOW)[0] == []


def test_due_within_24h_once_even_on_first_run():
    soon, later, past = NOW + timedelta(hours=5), NOW + timedelta(hours=30), NOW - timedelta(hours=1)
    v = view(("Lab 9", soon), ("Essay", later), ("Old", past))
    new, st = al.compute(raw(), v, {}, NOW)
    assert [a["title"] for a in new] == ["Lab 9: due today at 5:00 PM"]
    assert new[0]["body"] == "Not submitted yet · worth 25 points / 2.5% of your grade."
    assert al.compute(raw(), v, st, NOW)[0] == [], "warned once"
    new, _ = al.compute(raw(), v, st, NOW + timedelta(hours=8))
    assert [a["title"] for a in new] == ["Essay: due tomorrow at 6:00 PM"], "the next one comes into the window later"
    assert al.due_soon_count(v, NOW) == 1


def test_quick_partial_fetch_is_ignored_and_ids_increase():
    _, st = al.compute(raw(), view(), {}, NOW)
    assert al.compute(raw([item("z", 1)], partial=True), view(), st, NOW) == ([], st)
    new, st = al.compute(raw([item("c", 50), item("d", 60)]), view(), st, NOW)
    assert [a["id"] for a in new] == [1, 2] and [a["id"] for a in st["queue"]] == [1, 2]


def test_state_file_round_trip(tmp_path):
    f = tmp_path / "alerts.json"
    assert al.load(f) == {}
    al.save(f, {"seq": 3})
    assert al.load(f) == {"seq": 3}
    f.write_text("not json")
    assert al.load(f) == {}


def test_presence_idle_ignores_tabs_that_vanished_without_saying_bye():
    import dashboard_server as ds
    p = ds.Presence()
    assert p.idle(), "no tab ever opened"
    p.hello("abc123")
    assert not p.idle()
    assert p.idle(now=__import__("time").time() + 200), "a tab silent for 150 s counts as gone"
    p.expect_tab(30)
    p.bye("abc123")
    assert not p.idle(), "a tab about to open keeps it busy"
