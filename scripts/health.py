"""Health checks: can the dashboard be trusted right now?

Each check guards one failure class found in practice (see TRUST.md). They run on every
page load and come back as a list of {level, title, detail}; level is "ok", "info",
"warn" or "bad". The page shows them under "Can you trust this page?". `check` prints them.
"""
from __future__ import annotations

from datetime import datetime, timezone


def checks(view: dict, rules: dict, fetch_errors: list, gaps: list) -> list[dict]:
    out: list[dict] = []
    add = lambda level, title, detail="": out.append({"level": level, "title": title, "detail": detail})  # noqa: E731

    # 1. Freshness: old data looks exactly like current data unless we say so.
    age_h = (datetime.now(timezone.utc) - datetime.fromisoformat(view["fetched"])).total_seconds() / 3600
    if age_h > 48:
        add("bad", f"Data is {age_h / 24:.0f} days old", "Press Refresh. Anything posted since then is missing.")
    elif age_h > 12:
        add("warn", f"Data is {age_h:.0f} hours old", "Press Refresh to pick up new grades and posts.")
    else:
        add("ok", "Data is fresh", f"Fetched {age_h * 60:.0f} minutes ago." if age_h < 1 else f"Fetched {age_h:.0f} h ago.")

    # 2. Fetch failures: never silent.
    for e in fetch_errors:
        add("bad", f"{e['course']}: {e['part']} didn't update", f"Showing older data. {e['error'][:120]}")

    # 3. Every course's syllabus must be audited, and every upcoming date accounted for.
    for key, r in rules.get("courses", {}).items():
        if not r.get("syllabus"):
            add("bad", f"{r.get('label', key)}: syllabus not audited",
                "Add 'syllabus': {file, pages} in uark_weights.json, or its exams and deadlines can be missed.")
    if gaps:
        add("warn", f"{len(gaps)} syllabus/announcement date(s) need a decision",
            "See Needs attention: add each to your calendar or mark it not an assignment.")
    else:
        add("ok", "Every upcoming syllabus and announcement date is accounted for")

    # 4. Submissions we couldn't verify stay visible, but say so.
    unverified = [r for k in ("due_soon", "overdue_not_submitted") for r in view["due"][k]
                  if r.get("submission") == "unverified"]
    if unverified:
        add("warn", f"{len(unverified)} submission(s) can't be confirmed",
            "Shown as still to do: " + ", ".join(r["item"][:40] for r in unverified[:4]))
    else:
        add("ok", "Every 'submitted' item was verified from its real attempts")

    mine = [r for r in view["due"].get("submitted_waiting", []) if r.get("marked_done")]
    if mine:
        add("info", f"{len(mine)} item(s) marked done by you, not yet confirmed by Blackboard",
            ", ".join(r["item"][:40] for r in mine[:4]) + ". Hold a card on Due to undo.")

    # 5. Weights: problems, unmatched items, totals that don't add up, big gaps vs Blackboard.
    for p in view.get("weights_problems", []):
        add("bad", "Weights file problem", p)
    for c in view["courses"]:
        if c["unmatched"]:
            add("warn", f"{c['label']}: {len(c['unmatched'])} graded item(s) count toward nothing",
                ", ".join(c["unmatched"][:4]) + ". Fix the matching on the Weights page.")
        total = sum(i.get("impact") or 0 for i in c["items"]
                    if i["counts"] and "extra credit" not in i["name"].lower() and not i.get("from_content"))
        if total > 102:
            add("bad", f"{c['label']}: items add up to {total:.0f}% of the grade",
                "Something is counted twice. Check the categories on the Weights page.")
        elif total < 99:
            add("info", f"{c['label']}: {100 - total:.0f}% of the grade isn't posted yet",
                "Normal before finals. If it should exist now, add it as a syllabus item.")
        if c["blackboard"] is not None and c["grade"] is not None and abs(c["grade"] - c["blackboard"]) > 3:
            add("warn", f"{c['label']}: {c['grade']:.1f}% here vs {c['blackboard']:.1f}% on Blackboard",
                "A gap this size usually means extra credit or a weight Blackboard set differently. Worth a look.")

    # 6. Blind spots: platforms whose grades/deadlines we can't see at all.
    for key, r in rules.get("courses", {}).items():
        for b in r.get("blind_spots", []):
            add("info", f"{r.get('label', key)}: can't see {b}", "Check it there directly.")

    # 6b. Blackboard sign-in: how long the session is good for.
    auth = view.get("auth") or {}
    if auth.get("signed_out"):
        add("bad", "Signed out of Blackboard", "Press Log in on the banner. Nothing can update until then.")
    elif auth.get("session_expires"):
        # No countdown on purpose: a ticking "expires in..." worries people for no reason,
        # and using the dashboard extends the session anyway. Only claim this once a live
        # session actually exists; before the first fetch we simply don't know.
        add("ok", "Signed in to Blackboard", "Kept signed in while you use this.")

    # 7. The server itself: memory well under its limit.
    srv = view.get("server") or {}
    if srv.get("rss_mb") and srv["rss_mb"] > 0.75 * srv["mem_limit_mb"]:
        add("warn", f"Dashboard server is using {srv['rss_mb']:.0f} MB",
            f"Limit is {srv['mem_limit_mb']} MB. Close and reopen Gradebook to start fresh.")

    rank = {"bad": 0, "warn": 1, "info": 2, "ok": 3}
    return sorted(out, key=lambda x: rank[x["level"]])
