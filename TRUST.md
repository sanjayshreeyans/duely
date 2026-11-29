# Can you trust the dashboard?

The dashboard exists so you don't miss work. It fails in one way that matters: it shows
a calm, complete-looking page while something real is missing. Every rule below comes
from a time that happened.

## The four rules

1. **Never hide work without proof.** An item leaves the Due list only when its real
   attempts show a submission (`state: submitted`). Blackboard's row status
   ("NeedsGrading") is not proof. If we can't check, the item stays visible as
   "Can't confirm".
2. **Audit every source of deadlines.** The gradebook only knows what an instructor has
   created. Each course's syllabus, its announcements and its content tree are checked
   too. Every upcoming date has to be covered by a due item, or a person has to decide
   about it ("Add to my calendar" or "Not an assignment"). Until then it is a gap, and
   `check` fails.
3. **Failures and blind spots are visible.** A failed request keeps the last good copy
   and says so. Old data says how old it is. Platforms we can't read (Packback, zyBooks,
   clickers) are listed by name.
4. **Every bug becomes a test.** When the dashboard is wrong, first add a test that
   fails on the bug, then fix it. The tests run against frozen real data. The git
   pre-commit hook runs them, so a failing version can't be committed, and the Dock app
   only offers committed versions.

## Where each rule is enforced

| Rule | Code | Shown to you |
|---|---|---|
| 1 | `Blackboard.submission`, `due_report`, `dashboard_data.collect` | "Draft", "Can't confirm" pills; health check |
| 2 | `syllabus_audit.audit`, `with_syllabus_items`, `with_content_dues` | Needs attention gaps; `check` exit code |
| 3 | `collect` fallbacks, `health.checks`, `blind_spots` | Warning banner; "Can you trust this page?" card |
| 4 | `tests/test_regressions.py` | run the tests (below) |

## Failure log

| Date found | What went wrong | Root cause | Guard now |
|---|---|---|---|
| 2026-11-27 | Poster upload (0 attempts), LinkedIn survey (draft), DD EC (draft) hidden as "submitted" | Trusted row status `NeedsGrading` | Verify from attempts; 4 tests |
| 2026-11-27 | A final exam and a midterm missing | Only in the syllabus | Syllabus audit + `syllabus_items`; test |
| 2026-11-27 | Last two weeks of in-class work missing | Week rows skipped as "holiday" | Week rows never skipped, need planned coverage; test |
| 2026-11-27 | PF2 final at the wrong time | Real time only in an announcement | Announcement audit with time check; test |
| 2026-11-27 | A failed request could look like "no items" | Errors became empty lists | Only 403/404 count as empty; last good copy kept; test |
| 2026-11-27 | Peer mentoring counted under Engineering skills | Category matched across courses | Categories scoped by course; test |
| 2026-11-27 | Chart in raw points, EC at 125% | Wrong measure | Share of final grade, None for empty categories; tests |
| 2026-11-27 | "Due in 3 days" missed Mon 11:59 PM | Hours, not calendar days | Whole local days; test |
| 2026-11-27 | Weekly Packback post invisible | A repeating deadline has no single date, and Blackboard only shows it after grading | `recurring` rule per course; retires when Blackboard posts that week; 3 tests |
| 2026-11-27 | Finished zyBooks/Packback work stayed on Due until sync or grading | Blackboard can't confirm it yet | Hold a card to mark it done (`done` table, keyed on due time, so a rescheduled item comes back); counted in health; test |
| 2026-11-27 | Expired sign-in showed a toast, then the page looked live | Sign-in state wasn't kept | Server keeps `auth.signed_out`; banner with Log in that stays; auto-reconnect on return; test |
| 2026-11-27 | Dock app and dev server could both hit Blackboard and write the same files | Each server had its own cooldown | Cross-process fetch lock, cooldown from the shared cache, WAL database; test (live: 2 refreshes → 1 fetch) |
| 2026-11-27 | Read-only SQL failed while another server held the database | `mode=ro` can't open a busy WAL database | `PRAGMA query_only` connection |
| 2026-11-28 | Signed out every few hours | Blackboard re-issues a sliding session cookie on every call; the tool discarded it and re-read Chrome's stale copy | One sliding session per process (`ug.session`), re-issued cookies absorbed, 40-min heartbeat; 2 tests |
| 2026-11-28 | Reopening the app after a long gap meant a manual Log in | The app's server stops with the tab, losing the live session | `silent_login()` lets Chrome re-auth in a background tab, then retries once; cooldown stops tab loops; 2 tests |
| 2026-11-27 | Course colours reshuffled | All-digit JSON keys reorder in JS | `check_rules` rejects them; test |
| 2026-11-29 | Opening Duely flashed a dark Chrome window for a few seconds | The background sign-in ran in a visible window, every start (the session was only in memory) | Browser launched hidden with no window, page minimized over DevTools (0 frames on screen, measured); session saved to a user-only file and reused for its ~3 h life, deleted when rejected; 3 tests |

Proof the tests work: with bugs 1 and 2 put back into a copy of the code, 4 tests fail.

## What this still can't catch

- Work that appears in none of: gradebook, syllabus, announcements, course content
  (for example, said only out loud in class or sent by email).
- Platforms listed under `blind_spots`.
- A syllabus written in a date format the audit doesn't parse. The audit reports dates
  it found; it can't report dates it couldn't read.
- Data older than the last refresh. The page says how old it is.

## Commands

```sh
S=~/.agents/skills/uark-grades
uv run $S/scripts/dashboard_data.py check            # audit + health; exit 1 on gaps or problems
uv run --with pytest --with freezegun --with pycryptodome pytest -q $S/tests
```
