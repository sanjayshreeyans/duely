# /// script
# requires-python = ">=3.11"
# dependencies = ["pycryptodome>=3.20", "pypdf==7.1.1"]
# ///
"""Local grades dashboard for uark-grades. Runs only on this computer (127.0.0.1), macOS or Windows.

    cd "<semester folder>"            # the folder that holds uark_weights.json
    uv run ~/.agents/skills/uark-grades/scripts/dashboard_server.py
    open http://127.0.0.1:8787

HTTP API (the page uses it; agents can too):
    GET  /api/data            current view (grades weighted by the syllabus, due, announcements)
    POST /api/refresh         fetch fresh data (grades/announcements always; course outlines
                              only when older than 6 h). ?course_id=_123_1 also refetches that
                              course's outline now.
    GET  /api/weights         the weights file as JSON
    PUT  /api/weights         replace the weights file (validated first; 400 + problems if bad)
    GET  /api/feedback?course_id=..&column_id=..   grader comments on one item
    POST /api/whatif {key, scores, added}  your grade with hypothetical scores (never stored)
POST /api/restart          restart this server on the newest committed code (git HEAD)
GET  /api/hello?tab=ID, POST /api/bye   tab presence; with APP_AUTOQUIT=1 the server stops
                          a few seconds after the last dashboard tab closes (the Dock app)
PUT  /api/done {key, done}  mark an item done yourself (key = course|item|due_local), or undo
PUT  /api/ack {key}       dismiss one "New" tag (the page does this when you hover it)
GET  /api/alerts?after=N  new alerts since id N, the due-within-24h count, signed-out state
                          (for the macOS menu bar app, DUELY_MENUBAR=1)
POST /api/check, /api/quit  menu bar app: check Blackboard now / stop the server. Both need
                          the X-Duely header, which a web page can't send without CORS approval.
GET  /api/menubar/wait    menu bar app (X-Duely): waits up to 25 s for a request from the page
POST /api/menubar/state   menu bar app (X-Duely): {notifications: granted|denied|not_determined}
POST /api/mine {action: add|update|delete, ...}  your own due items (my_items.py)
POST /api/notifications {action: ask|settings}  the page asks the menu bar app to show macOS's
                          permission prompt now, or to open Duely's notification settings
    GET  /api/sql?q=SELECT ...  read-only query on the history database (see grades_db.py)

The Blackboard cookie is read from Chrome on each refresh and kept in memory only.
The last fetched data is cached in raw.json in platform_utils.cache_dir() (on macOS
~/.cache/uark-grades) so the page opens instantly; delete that file to clear it.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
from datetime import datetime, timezone
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import dashboard_data as dd  # noqa: E402
import grades_db as gdb  # noqa: E402
import syllabus_audit as sa  # noqa: E402
import health  # noqa: E402
import alerts as al  # noqa: E402
import my_items as mi  # noqa: E402
import autoupdate  # noqa: E402

MENUBAR = os.environ.get("DUELY_MENUBAR") == "1"   # run by the macOS menu bar app
CHECK_EVERY_S = 3600       # menu bar app: check Blackboard hourly while the computer is awake


MINE_LOCK = threading.Lock()


def mine_file() -> Path:
    """Your own due items live next to the grades history (grades_db.DB_PATH)."""
    return gdb.DB_PATH.parent / "my_items.json"


def with_mine(view: dict) -> dict:
    """Add your own items to a view's due lists (see my_items.py)."""
    with MINE_LOCK:
        items = mi.load(mine_file())
    return mi.merge(view, items, datetime.now().astimezone())


def links() -> dict:
    """Maker credit, LinkedIn, the share link and the review form (scripts/links.json)."""
    try:
        d = json.loads((HERE / "links.json").read_text())
        return {k: v for k, v in d.items() if isinstance(v, str)}
    except (OSError, ValueError):
        return {}


def alerts_file() -> Path:
    return pu.app_home() / "alerts.json"


AUTO: "autoupdate.AutoUpdater | None" = None   # set in main(); None while tests import this module
def onboarded_file() -> Path:
    return pu.app_home() / "onboarded"           # the welcome flow was finished once


def setup_status(state) -> dict:
    """What the welcome flow needs: is this a first run, is Blackboard connected, which
    classes exist on Blackboard and which are set up. Never raises."""
    rules = state.rules()
    out = {"onboarded": onboarded_file().exists(), "configured": len(rules.get("courses", {})),
           "auth_mode": ug.auth_mode(), "signed_out": bool(state.auth.get("signed_out")),
           "have_data": state.raw is not None, "courses": [], "browser_open": browser_in_the_way(),
           "signin_stage": signin_stage(), "menubar": menubar_alive(),
           "notifications": MB["notifications"]}
    if out["signin_stage"]:
        return out
    try:
        state.ensure_data()
        out["have_data"] = state.raw is not None
        out["courses"] = dd.suggest_courses(state.raw or {}, rules)
    except (Exception, SystemExit) as err:  # noqa: BLE001
        out["signed_out"] = out["signed_out"] or is_signed_out(err)
    return out
import platform_utils as pu  # noqa: E402
import uark_grades as ug  # noqa: E402

CACHE = pu.cache_dir() / "raw.json"
# Several servers may run at once (the Dock app on 8787, a dev copy on 8788). They share the
# cache and the database, so a file lock makes sure only one of them talks to Blackboard at
# a time, and the cooldown is measured from the shared cache, not per process.
FETCH_LOCK = CACHE.with_name("fetch.lock")
MEM_LIMIT_MB = 800
# Blackboard's idle timeout is 3 h and every call resets it, so one cheap call well inside
# that window keeps the session alive for as long as this server runs.
HEARTBEAT_MIN = 40
# Silent sign-in: when the session has gone, ask Chrome to open Blackboard in a background
# tab and let it do its own normal SSO. Your university sign-in is remembered for ~90 days,
# so no password is typed and nothing is automated except opening a page you already use.
# We only read the result out of Chrome's cookie store, exactly as on any other run.
SILENT_LOGIN_WAIT_S = 30
SILENT_LOGIN_COOLDOWN_S = 120
_last_silent = 0.0        # a dashboard server never needs this much; above it, something leaks
BB_ID = __import__("re").compile(r"_\d+_\d+")   # Blackboard ids look like _525454_1
COOLDOWN_S = 60   # a Refresh within this many seconds of the last fetch reuses it
PAGE = HERE / "dashboard.html"
ASSETS = HERE.parent / "assets"


LOGIN_URL = "https://learn.uark.edu/"


@contextlib.contextmanager
def fetch_lock():
    """Cross-process lock: only one dashboard server fetches from Blackboard at a time."""
    with pu.file_lock(FETCH_LOCK):          # released when the file closes, even on a crash
        yield


def code_version(latest: bool = False) -> str:
    """The committed version of this skill (git HEAD). Only committed code counts as a new
    version: commits happen after the tests pass, so a half-finished edit never shows up
    as an update.

    An installed release (unpacked by updater.py) has a VERSION file and no git: it is that
    version, and the newest one is whatever <home>/current.txt points at."""
    release = HERE.parent / "VERSION"
    if release.exists():
        if latest:
            try:
                return (pu.app_home() / "current.txt").read_text().strip() or release.read_text().strip()
            except OSError:
                pass
        return release.read_text().strip()
    try:
        out = subprocess.run(["git", "-C", str(HERE.parent), "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


SERVER = {"pid": os.getpid(), "port": None, "mode": "dev", "started": time.time(),
          "version": code_version()}
_latest = {"at": 0.0, "v": SERVER["version"]}


def latest_version() -> str:
    """git HEAD, checked at most every 10 s (every open tab asks every 5 s)."""
    if time.time() - _latest["at"] > 10:
        _latest.update(at=time.time(), v=code_version(latest=True))
    return _latest["v"]


def rss_mb() -> float:
    """Current memory of this process in MB (no extra packages; see platform_utils)."""
    return pu.process_rss_mb()


def restart_argv() -> list[str]:
    """The command that starts this server again, through run.py when that started it."""
    entry = os.environ.get("GRADEBOOK_RUN")
    argv = [sys.executable, entry, *sys.argv[1:]] if entry and Path(entry).is_file() else [sys.executable, *sys.argv]
    if pu.is_windows():          # Windows execv joins arguments with spaces: quote each one
        argv = [subprocess.list2cmdline([a]) for a in argv]
    return argv


def server_info() -> dict:
    return {**SERVER, "rss_mb": round(rss_mb(), 1), "mem_limit_mb": MEM_LIMIT_MB,
            "threads": threading.active_count(), "uptime_min": round((time.time() - SERVER["started"]) / 60, 1)}


def _chrome_tabs() -> dict[str, str]:
    """{tab id: url} for every open Chrome tab, or {} if Chrome isn't running or macOS
    hasn't been told this app may control it. Never launches Chrome just to look."""
    if not pu.process_running("Google Chrome"):
        return {}
    script = ('tell application "Google Chrome"\n'
              ' set out to ""\n repeat with w in windows\n repeat with t in tabs of w\n'
              '  set out to out & (id of t) & "\t" & (URL of t) & linefeed\n'
              ' end repeat\n end repeat\n return out\nend tell')
    try:
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return {}
    if r.returncode != 0:
        return {}                      # permission not granted: leave tabs alone
    out = {}
    for line in r.stdout.splitlines():
        tab_id, _, url = line.partition("\t")
        if tab_id.strip():
            out[tab_id.strip()] = url
    return out


def _close_tabs(tab_ids: set) -> None:
    """Close exactly these tabs. Only ever called with tabs this process opened."""
    if not tab_ids:
        return
    wanted = "{" + ", ".join(f'"{i}"' for i in sorted(tab_ids)) + "}"
    script = ('tell application "Google Chrome"\n'
              f' set doomed to {wanted}\n'
              ' repeat with w in windows\n'
              '  repeat with i from (count of tabs of w) to 1 by -1\n'
              '   if ((id of tab i of w) as string) is in doomed then close tab i of w\n'
              '  end repeat\n end repeat\nend tell')
    try:
        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass                            # a tab left open is untidy, never harmful


def keep_session(bb) -> None:
    """Profile mode: save the (slid-forward) session so the next start needs no browser."""
    if bb is not None and ug.auth_mode() == "profile":
        import browser_auth
        browser_auth.remember(bb.cookie)


def drop_session() -> None:
    """Profile mode: Blackboard rejected the session, so the saved copy is useless."""
    if ug.auth_mode() == "profile":
        import browser_auth
        browser_auth.forget()


def silent_login() -> bool:
    """Open Blackboard in a background Chrome tab and wait for a usable session.

    Returns True once Chrome has a live Blackboard session again. Never types anything
    and never touches the sign-in itself: Chrome does what it always does. With
    GRADEBOOK_AUTH=profile it uses browser_auth's own browser profile instead.
    """
    global _last_silent
    if time.time() - _last_silent < SILENT_LOGIN_COOLDOWN_S:
        return False                      # don't reopen tabs in a loop
    _last_silent = time.time()
    if ug.auth_mode() == "profile":
        # GRADEBOOK_AUTH=profile: no `open`, no `osascript`, no personal Chrome. browser_auth
        # starts its own browser on its own profile (in the background once it has signed in
        # before, visibly the first time), waits for the session and closes that browser.
        import browser_auth
        if not browser_auth.has_signed_in_before() or browser_auth.signing_in():
            return False                  # first sign-in is the student's, via the Log in button
        try:
            if browser_auth.sign_in(visible=False) and ug.session(force_new=True).alive(margin_s=300):
                print("Signed back in to Blackboard by itself.", flush=True)
                return True
        except SystemExit:
            pass
        except Exception:                 # noqa: BLE001
            pass
        return False
    before = set(_chrome_tabs())        # so we only ever close the tab we open
    try:
        # -g: background, so it never steals what you are doing. -a: the browser whose
        # session we read. No URL of ours, no parameters, just Blackboard's front door.
        subprocess.Popen(["open", "-g", "-a", "Google Chrome", "https://learn.uark.edu/"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return False
    deadline = time.time() + SILENT_LOGIN_WAIT_S
    while time.time() < deadline:
        time.sleep(2)
        try:
            if ug.session(force_new=True).alive(margin_s=300):
                # tidy up: close only Blackboard tabs that appeared since we asked, so a
                # Blackboard tab you had open yourself is never touched.
                _close_tabs({i for i, url in _chrome_tabs().items()
                             if i not in before and url.startswith("https://learn.uark.edu")})
                print("Signed back in to Blackboard by itself.", flush=True)
                return True
        except SystemExit:
            continue                      # still signed out; Chrome may still be working
        except Exception:                 # noqa: BLE001
            return False
    return False


class Presence:
    """Open dashboard tabs, for the Dock app (APP_AUTOQUIT=1): the server stops a few
    seconds after the last tab closes. Each tab says hello every 5 s and bye on close.
    A tab silent for 150 s (background tabs slow their timers) counts as gone; if no tab
    ever opens, the server stops after 120 s."""

    def __init__(self) -> None:
        self.tabs: dict[str, float] = {}
        self.ever, self.last_gone, self.started = False, 0.0, time.time()
        self.grace_until = 0.0
        self.lock = threading.Lock()

    def open_tabs(self) -> int:
        with self.lock:
            return len(self.tabs)

    def expect_tab(self, seconds: float = 30) -> None:
        """A tab is about to open (Duely reopened itself): don't quit meanwhile."""
        with self.lock:
            self.grace_until = time.time() + seconds

    def hello(self, tab: str) -> None:
        with self.lock:
            self.tabs[tab] = time.time()
            self.ever = True

    def bye(self, tab: str) -> None:
        with self.lock:
            self.tabs.pop(tab, None)
            self.last_gone = time.time()

    def should_quit(self, now: float | None = None) -> bool:
        now = now or time.time()
        with self.lock:
            for t, seen in list(self.tabs.items()):
                if now - seen > 150:
                    del self.tabs[t]
                    self.last_gone = now
            if self.tabs or now < self.grace_until:
                return False
            if not self.ever:
                return now - self.started > 120
            return now - self.last_gone > 4

    def idle(self, now: float | None = None) -> bool:
        """No dashboard tab has said hello in the last 150 s (closed tabs that never sent
        bye count as gone), and none is about to open."""
        now = now or time.time()
        with self.lock:
            return now >= self.grace_until and not any(now - seen <= 150 for seen in self.tabs.values())


PRESENCE = Presence()


ALERTS_LOCK = threading.Lock()
# The page and the menu bar app talk through the server: the page queues a request, the app
# (waiting on /api/menubar/wait) gets it at once and reports the permission back.
MB = {"notifications": None, "seen": 0.0}
MB_EVENTS: list[str] = []
MB_COND = threading.Condition()


def menubar_alive() -> bool:
    return MENUBAR and time.time() - MB["seen"] < 60
BG_FETCH = {"on": False}     # True while the full fetch after a sign-in runs in the background
FETCH_STAGE = {"on": False}  # True while the first fetch after a sign-in runs
VISIBLE_GRACE_S = 330      # a sign-in may take up to 5 minutes (browser_auth.VISIBLE_WAIT_S)


def signing_in() -> bool:
    """A Duely sign-in window is open (profile mode). The dashboard tab can close along
    with it (macOS may put the tab in that Chrome when it's the only one running), so
    the server must not stop meanwhile."""
    ba = sys.modules.get("browser_auth")
    return bool(ba and ba.signing_in())


# Shown in the sign-in window the moment the student is in (browser_auth.DONE_URL).
SIGNED_IN_PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Signed in · Duely</title>
<style>
  :root { color-scheme: light dark; --bg:#ecebe5; --card:#fff; --ink:#15151a; --ink2:#4a4a52; --good:#0c7a2c; --tint:#dcf2e1; }
  @media (prefers-color-scheme: dark) { :root { --bg:#0e0e10; --card:#1b1b1f; --ink:#f2f1ee; --ink2:#c4c3be; --good:#3fc26a; --tint:#15301f; } }
  body { margin:0; min-height:100vh; display:grid; place-items:center; background:var(--bg); color:var(--ink);
         font:500 16px/1.5 "Plus Jakarta Sans","Avenir Next","Segoe UI",system-ui,sans-serif; padding:24px; box-sizing:border-box; }
  .c { background:var(--card); border-radius:24px; padding:34px 30px; max-width:380px; text-align:center;
       box-shadow:0 1px 2px rgba(0,0,0,.05),0 12px 30px -14px rgba(0,0,0,.25); }
  .ok { width:72px; height:72px; border-radius:50%; background:var(--good); color:#fff; display:grid; place-items:center;
        margin:0 auto 18px; font-size:38px; font-weight:800; box-shadow:0 0 0 10px var(--tint);
        animation:pop .5s cubic-bezier(.2,.9,.3,1.3) both; }
  h1 { font-size:26px; letter-spacing:-.03em; margin:0 0 8px; }
  p { color:var(--ink2); margin:0; }
  .dots::after { content:""; animation:d 1.2s steps(4) infinite; }
  @keyframes d { 0%{content:""} 25%{content:"."} 50%{content:".."} 75%{content:"..."} }
  @keyframes pop { from { transform:scale(.4); opacity:0 } to { transform:none; opacity:1 } }
  @media (prefers-reduced-motion: reduce) { .ok, .dots::after { animation:none } }
</style>
<div class="c"><div class="ok">✓</div><h1>You're signed in</h1>
<p>Bringing Chrome back with your tabs<span class="dots"></span><br>Duely opens there by itself.</p></div>"""


def full_fetch_after_sign_in(state) -> None:
    """Background: the full fetch that follows a sign-in. The page sees `refreshing`
    while it runs and loads the new data when it ends."""
    try:
        state.refresh()
    except (Exception, SystemExit) as err:  # noqa: BLE001
        sys.stderr.write(f"  fetch after sign-in failed: {str(err)[:200]}\n")
    finally:
        BG_FETCH["on"] = False


def check_now(state) -> None:
    """One check of Blackboard (the menu bar app's hourly check, or "Check now"). A
    signed-out session reconnects through the hidden background sign-in, as any fetch does."""
    try:
        state.refresh()                  # within COOLDOWN_S of the last fetch it reuses that
    except (Exception, SystemExit) as err:  # noqa: BLE001
        sys.stderr.write(f"  check failed: {str(err)[:200]}\n")


def alerts_status(state, after: str) -> dict:
    """For the menu bar app: alerts newer than `after`, the badge count, sign-in state."""
    try:
        after_id = int(after)
    except ValueError:
        after_id = 0
    with ALERTS_LOCK:
        st = al.load(alerts_file())
    out = {"alerts": [a for a in st.get("queue", []) if a.get("id", 0) > after_id],
           "recent": [a for a in st.get("queue", []) if a.get("kind") in ("grade", "announcement")][-3:][::-1],
           "links": links(),
           "upcoming": [],
           "latest": int(st.get("seq", 0)), "checked": st.get("checked"),
           "signed_out": bool(state.auth.get("signed_out")), "due_soon": 0,
           "fetched": (state.raw or {}).get("fetched")}
    if state.raw is not None and not state.raw.get("partial"):
        try:
            conn = gdb.connect()
            try:
                view = with_mine(dd.apply_done(dd.build_view(state.raw, state.rules()), gdb.get_done(conn)))
            finally:
                conn.close()
            now = datetime.now().astimezone()
            out["due_soon"] = al.due_soon_count(view, now)
            out["upcoming"] = al.upcoming(view, now)          # the menu's "due in the next 3 days"
        except Exception:  # noqa: BLE001
            pass
    return out


def signin_stage() -> str | None:
    """Live status for the page: "waiting" (sign-in window open), "saving" (signed in,
    collecting the session), "fetching" (getting the classes), or None."""
    if FETCH_STAGE["on"]:
        return "fetching"
    ba = sys.modules.get("browser_auth")
    return ba.STAGE if ba and ba.signing_in() else None


def browser_in_the_way() -> bool:
    """macOS profile mode: the student's own Chrome is open, so a sign-in needs it closed
    for a moment (passkeys don't reach a second Chrome). Only checked while signed out."""
    if ug.auth_mode() != "profile" or sys.platform != "darwin":
        return False
    try:
        import browser_auth
        return browser_auth.user_browser_open()
    except Exception:  # noqa: BLE001
        return False


def show_dashboard(port: int) -> None:
    """Open the dashboard in the student's browser (Chrome on macOS when installed)."""
    url = f"http://127.0.0.1:{port}"
    PRESENCE.expect_tab(30)
    try:
        if sys.platform == "darwin" and Path("/Applications/Google Chrome.app").exists():
            subprocess.Popen(["open", "-a", "Google Chrome", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            webbrowser.open(url)
    except OSError:
        pass
TAB_ID = __import__("re").compile(r"[a-z0-9]{4,24}")


def is_signed_out(err: BaseException) -> bool:
    text = str(getattr(err, "code", "") or err).lower()
    return "signed out" in text or "no learn.uark.edu cookies" in text


class State:
    def __init__(self, weights: Path) -> None:
        self.weights = weights
        self.lock = threading.Lock()
        self.raw = json.loads(CACHE.read_text()) if CACHE.exists() else None
        self._mtime = CACHE.stat().st_mtime if CACHE.exists() else 0.0
        self.last_fetch: float | None = None   # monotonic time of the last real fetch
        # Set when Blackboard rejects the Chrome cookie; cleared by the next good fetch.
        # The page shows a "Log in" banner while it is set.
        self.auth = {"signed_out": False, "since": None}

    def rules(self) -> dict:
        return dd.load_rules(self.weights)

    def _reload_if_newer(self) -> None:
        """Another server fetched and wrote the shared cache: use its data."""
        try:
            m = CACHE.stat().st_mtime
        except FileNotFoundError:
            return
        if m > self._mtime:
            self.raw, self._mtime = json.loads(CACHE.read_text()), m

    def ensure_data(self) -> None:
        """First run only: fetch once. Requests that arrive meanwhile wait on the lock
        and then find the data already there, instead of each starting a new fetch.
        With data at hand it never waits: a fetch running in the background (after a
        sign-in) must not stall the page's other requests."""
        if self.raw is not None:
            if self.lock.acquire(blocking=False):
                try:
                    self._reload_if_newer()
                finally:
                    self.lock.release()
            return
        with self.lock:
            self._reload_if_newer()
            if self.raw is not None:
                return                     # normal case: never wait on another server
            with fetch_lock():             # first run: one server fetches, the other reuses it
                self._reload_if_newer()
                if self.raw is None:
                    self._fetch_and_store()

    def view(self) -> dict:
        self.ensure_data()
        conn = gdb.connect()
        v = dd.build_view(self.raw, self.rules())
        v["weights_path"] = str(self.weights)
        v["recent"] = gdb.recent_grades(conn)
        v["activity"] = gdb.activity(conn)
        v["snapshots"] = gdb.grade_snapshots(conn)
        v["db"] = {"path": str(gdb.DB_PATH), "fetches": gdb.fetch_count(conn)}
        v["seen"] = gdb.get_seen(conn)
        v["acks"] = gdb.get_acks(conn)
        v["done"] = gdb.get_done(conn)
        dd.apply_done(v, v["done"])
        with_mine(v)
        bb = ug._LIVE
        v["auth"] = {**self.auth, "mode": ug.auth_mode(), "browser_open": browser_in_the_way() if self.auth.get("signed_out") else False, "session_expires":
                     datetime.fromtimestamp(bb.expires(), timezone.utc).isoformat()
                     if bb is not None and bb.expires() else None}
        v["server"] = server_info()
        v["menubar"] = {"on": menubar_alive(), "notifications": MB["notifications"]}
        v["links"] = links()
        v["partial"] = bool(self.raw.get("partial"))      # quick class list; full fetch running
        v["refreshing"] = BG_FETCH["on"]
        v["fetch_errors"] = self.raw.get("errors", [])   # what failed and is showing older data
        try:   # every upcoming syllabus date must be accounted for
            v["syllabus_gaps"] = sa.audit(self.rules(), v, self.weights.parent)
        except Exception as err:  # noqa: BLE001
            v["syllabus_gaps"] = [{"course": "Syllabus audit", "course_key": "", "slot": None, "kind": "error",
                                   "start": "", "end": "", "text": f"The audit failed ({err}); syllabus dates are NOT being checked."}]
        v["health"] = health.checks(v, self.rules(), v["fetch_errors"], v["syllabus_gaps"])

        outlines = [c.get("contents_fetched") for c in self.raw.get("all_courses", []) if c.get("contents_fetched")]
        v["freshness"] = {"grades": self.raw["fetched"],
                          "outlines": min(outlines) if outlines else None,
                          "calendar": (self.raw.get("calendar_meta") or {}).get("fetched"),
                          "cooldown_s": COOLDOWN_S}
        conn.close()
        return v

    def quick_fill(self) -> None:
        """Right after a first sign-in: every class's grades in a few seconds
        (dd.collect_quick), kept in memory only, so the welcome screen can list the classes
        at once. refresh() replaces it with the full fetch."""
        with self.lock:
            if self.raw is None:
                self.raw = dd.collect_quick()

    def refresh(self, force_contents: set[str] | None = None) -> bool:
        """Fetch again unless the last fetch is under COOLDOWN_S old. Returns True if it fetched.

        A refresh that arrives while another is running waits for it and then reuses its
        result, so pressing Refresh five times costs Blackboard one fetch, not five.
        """
        asked_at = time.time()
        with self.lock, fetch_lock():            # this process, then every other server
            self._reload_if_newer()
            fetched = (datetime.fromisoformat(self.raw["fetched"]).timestamp()
                       if self.raw and not self.raw.get("partial") else 0)   # quick data: always fetch
            if fetched >= asked_at:              # someone (maybe another server) fetched while we waited
                return False
            if not force_contents and asked_at - fetched < COOLDOWN_S:
                return False
            self._fetch_and_store(force_contents)
            return True

    def _fetch_and_store(self, force_contents: set[str] | None = None) -> None:  # holds lock
        try:
            raw = dd.collect(previous=self.raw, force_contents=force_contents)
        except SystemExit as err:
            # Signed out: let Chrome sign in again by itself, then try once more. This is
            # what makes opening the app after a few days just work, with nothing to click.
            if is_signed_out(err):
                drop_session()
            if is_signed_out(err) and silent_login():
                raw = dd.collect(previous=self.raw, force_contents=force_contents)
            elif is_signed_out(err):
                if not self.auth["signed_out"]:
                    self.auth = {"signed_out": True, "since": datetime.now(timezone.utc).isoformat()}
                raise
            else:
                raise
        self.auth = {"signed_out": False, "since": None}
        keep_session(ug._LIVE)
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CACHE.with_suffix(f".{os.getpid()}.tmp")   # write then rename: never a half-written cache
        tmp.write_text(json.dumps(raw))
        tmp.replace(CACHE)
        self.raw, self._mtime = raw, CACHE.stat().st_mtime
        self.last_fetch = time.monotonic()
        conn = gdb.connect()
        gdb.record(conn, raw, dd.build_view(raw, self.rules()))
        if MENUBAR:
            try:   # what to tell the student about; never allowed to break a fetch
                view = with_mine(dd.apply_done(dd.build_view(raw, self.rules()), gdb.get_done(conn)))
                with ALERTS_LOCK:
                    _new, st = al.compute(raw, view, al.load(alerts_file()), datetime.now().astimezone())
                    al.save(alerts_file(), st)
            except Exception as err:  # noqa: BLE001
                sys.stderr.write(f"  alerts failed: {str(err)[:200]}\n")
        conn.close()


def make_handler(state: State, port: int):
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # quiet: one line per API call only
            if self.path.startswith("/api/"):
                sys.stderr.write(f"  {self.command} {self.path.split('?')[0]}\n")

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj) -> None:
            self._send(code, json.dumps(obj).encode(), "application/json")

        def _guard(self) -> bool:
            # Only this machine, only by its own name: blocks DNS-rebinding pages.
            if self.headers.get("Host") not in allowed_hosts:
                self._json(403, {"error": "wrong host"})
                return False
            return True

        def _error(self, err: Exception) -> None:
            msg = str(err)
            if isinstance(err, SystemExit):
                msg = str(err.code)
            if is_signed_out(err):   # expected, not a crash: the page shows a Log in banner
                return self._json(401, {"error": msg, "signed_out": True, "login_url": LOGIN_URL,
                                        "mode": ug.auth_mode(), "browser_open": browser_in_the_way()})
            traceback.print_exc()
            self._json(502, {"error": msg or err.__class__.__name__})

        def do_GET(self):  # noqa: N802
            if not self._guard():
                return
            url = urllib.parse.urlparse(self.path)
            try:
                if url.path in ("/", "/index.html"):
                    self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
                elif url.path == "/signed-in":
                    self._send(200, SIGNED_IN_PAGE.encode(), "text/html; charset=utf-8")
                elif url.path == "/assets/maker.jpg" and (ASSETS / "maker.jpg").is_file():
                    self._send(200, (ASSETS / "maker.jpg").read_bytes(), "image/jpeg")
                elif url.path == "/assets/hero.png":
                    self._send(200, (ASSETS / "hero.png").read_bytes(), "image/png")
                elif url.path == "/api/menubar/wait":
                    if self.headers.get("X-Duely") != "1":
                        return self._json(403, {"error": "menu bar app only"})
                    MB["seen"] = time.time()
                    with MB_COND:
                        if not MB_EVENTS:
                            MB_COND.wait(timeout=25)
                        events, MB_EVENTS[:] = list(MB_EVENTS), []
                    MB["seen"] = time.time()
                    self._json(200, {"events": events})
                elif url.path == "/api/alerts":
                    self._json(200, alerts_status(state, urllib.parse.parse_qs(url.query).get("after", ["0"])[0]))
                elif url.path == "/api/hello":
                    tab = urllib.parse.parse_qs(url.query).get("tab", [""])[0]
                    if TAB_ID.fullmatch(tab):
                        PRESENCE.hello(tab)
                    # the page shows "Duely was updated" when these differ, and
                    # "Update available" when a release is out but not installed yet
                    up = AUTO.snapshot() if AUTO else {}
                    self._json(200, {"ok": True, "version": SERVER["version"], "latest": latest_version(),
                                     "menubar": MENUBAR,
                                     "update": {k: up.get(k) for k in ("available", "latest", "notes", "waiting", "busy", "error")}
                                     if up.get("enabled") else None})
                elif url.path == "/api/update":
                    self._json(200, AUTO.snapshot() if AUTO else {"enabled": False})
                elif url.path == "/api/whats-new":
                    self._json(200, autoupdate.whats_new(pu.app_home(), HERE.parent, SERVER["version"],
                                                         first_run=not onboarded_file().exists()) or {"entries": []})
                elif url.path == "/api/setup":
                    self._json(200, setup_status(state))
                elif url.path == "/api/data":
                    self._json(200, state.view())
                elif url.path == "/api/weights":
                    self._json(200, state.rules())
                elif url.path == "/api/sql":
                    q = urllib.parse.parse_qs(url.query).get("q", [""])[0]
                    try:
                        self._json(200, gdb.query(q))
                    except (ValueError, Exception) as err:  # noqa: BLE001
                        self._json(400, {"error": str(err)})
                elif url.path in ("/api/attachments", "/api/download"):
                    q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
                    ids = [q.get("course_id", ""), q.get("content_id", "")]
                    if url.path == "/api/download":
                        ids.append(q.get("attachment_id", ""))
                    if not all(BB_ID.fullmatch(i) for i in ids):
                        return self._json(400, {"error": "bad id"})
                    bb = ug.session()
                    if url.path == "/api/attachments":
                        return self._json(200, {"attachments": bb.attachments(ids[0], ids[1])})
                    self._stream_download(bb, *ids, q.get("inline") == "1")
                elif url.path == "/api/feedback":
                    q = urllib.parse.parse_qs(url.query)
                    bb = ug.session()
                    uid = (state.raw or {}).get("user_id") or bb.me()["id"]
                    self._json(200, bb.feedback(q["course_id"][0], q["column_id"][0], uid))
                else:
                    self._json(404, {"error": "not found"})
            except (Exception, SystemExit) as err:  # noqa: BLE001
                self._error(err)

        def do_POST(self):  # noqa: N802
            if not self._guard():
                return
            url = urllib.parse.urlparse(self.path)
            if url.path == "/api/menubar/state":
                if self.headers.get("X-Duely") != "1":
                    return self._json(403, {"error": "menu bar app only"})
                try:
                    body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 1024)) or b"{}")
                except ValueError:
                    body = {}
                if body.get("notifications") in ("granted", "denied", "not_determined"):
                    MB["notifications"] = body["notifications"]
                MB["seen"] = time.time()
                return self._json(200, {"ok": True})
            if url.path == "/api/mine":
                # Your own due items: {action: add|update|delete, id?, title, due, course, slot, note, done}
                if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                    return self._json(415, {"error": "send JSON"})
                try:
                    body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 20_000)) or b"{}")
                except ValueError:
                    return self._json(400, {"error": "send JSON"})
                action = body.get("action")
                try:
                    with MINE_LOCK:
                        items = mi.load(mine_file())
                        if action == "add":
                            item = mi.add(items, body)
                        elif action == "update":
                            item = mi.update(items, str(body.get("id")), body)
                        elif action == "delete":
                            if not mi.delete(items, str(body.get("id"))):
                                raise KeyError(body.get("id"))
                            item = None
                        else:
                            return self._json(400, {"error": "action must be add, update or delete"})
                        mi.save(mine_file(), items)
                except ValueError as err:
                    return self._json(400, {"error": str(err)})
                except KeyError:
                    return self._json(404, {"error": "That item is gone."})
                return self._json(200, {"ok": True, "item": item})
            if url.path == "/api/notifications":
                # JSON only: a cross-site form can't send this without a CORS preflight.
                if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                    return self._json(415, {"error": "send JSON"})
                try:
                    body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 1024)) or b"{}")
                except ValueError:
                    body = {}
                action = body.get("action")
                if action not in ("ask", "settings"):
                    return self._json(400, {"error": "action must be ask or settings"})
                if not menubar_alive():
                    return self._json(409, {"error": "Duely's menu bar app isn't running. Open Duely from Applications."})
                with MB_COND:
                    MB_EVENTS.append(action)
                    MB_COND.notify_all()
                return self._json(200, {"ok": True})
            if url.path in ("/api/check", "/api/quit"):
                # Only the menu bar app sends X-Duely; a web page can't add it without a CORS
                # preflight, which this server never approves.
                if self.headers.get("X-Duely") != "1":
                    return self._json(403, {"error": "menu bar app only"})
                if url.path == "/api/quit":
                    self._json(200, {"ok": True})
                    threading.Thread(target=lambda: (time.sleep(0.3), self.server.shutdown()), daemon=True).start()
                    return
                threading.Thread(target=check_now, args=(state,), daemon=True).start()
                return self._json(202, {"ok": True})
            if url.path == "/api/signin":
                # Profile mode: open Duely's own browser window so the student can sign in.
                # (Chrome mode signs in through the student's normal browser instead.)
                if ug.auth_mode() != "profile":
                    return self._json(409, {"error": "not in profile sign-in mode"})
                import browser_auth
                # Waits (up to VISIBLE_WAIT_S) while the student signs in in that window, then
                # fetches and answers with the fresh view. A second click joins the first.
                port = self.server.server_address[1]
                try:
                    body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 1024)) or b"{}")
                except ValueError:
                    body = {}
                close_browser = bool(body.get("close_browser"))
                if close_browser:
                    # Chrome (and this page with it) closes for the sign-in: stay up meanwhile.
                    PRESENCE.expect_tab(VISIBLE_GRACE_S)

                def reopen_if_closed() -> None:
                    # After a close-and-reopen, Chrome restores its tabs (this one too); only if
                    # none comes back after a while does Duely open itself again.
                    time.sleep(12 if close_browser else 3)
                    if PRESENCE.open_tabs() == 0:
                        show_dashboard(port)
                try:
                    ok = (browser_auth.sign_in_with_browser_closed() if close_browser
                          else browser_auth.sign_in_once(visible=True))
                except browser_auth.BrowserStayedOpen as err:
                    return self._json(409, {"signed_out": True, "error": str(err)})
                if not ok:
                    if close_browser:
                        threading.Thread(target=reopen_if_closed, daemon=True).start()
                    return self._json(401, {"signed_out": True, "login_url": LOGIN_URL,
                                            "error": "Sign-in didn't finish. Try Log in again."})
                try:
                    FETCH_STAGE["on"] = True
                    ug.session(force_new=True)
                    state.auth = {"signed_out": False, "since": None}
                    threading.Thread(target=reopen_if_closed, daemon=True).start()
                    # Answer in seconds: the class list now (first run) or the data already
                    # here, then the full fetch (outlines, announcements, ~20 s) behind it.
                    state.quick_fill()
                    BG_FETCH["on"] = True
                    threading.Thread(target=full_fetch_after_sign_in, args=(state,), daemon=True).start()
                    return self._json(200, {**state.view(), "refreshed": True})
                except (Exception, SystemExit) as err:  # noqa: BLE001
                    return self._error(err)
                finally:
                    FETCH_STAGE["on"] = False
                    browser_auth._stage(None)
            if url.path == "/api/setup":
                # First-run setup: save the classes the student picked (and any weights), and
                # remember that the welcome flow is done.
                try:
                    body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 200_000)) or b"{}")
                except ValueError:
                    return self._json(400, {"error": "send JSON"})
                picks = body.get("courses") or []
                if picks:
                    rules = dd.apply_setup(state.rules(), picks)
                    problems = dd.check_rules(rules)
                    if problems:
                        return self._json(400, {"problems": problems})
                    state.weights.parent.mkdir(parents=True, exist_ok=True)
                    state.weights.write_text(json.dumps(rules, indent=2, ensure_ascii=False) + "\n")
                if body.get("finish"):
                    onboarded_file().parent.mkdir(parents=True, exist_ok=True)
                    onboarded_file().write_text(datetime.now(timezone.utc).isoformat() + "\n")
                return self._json(200, setup_status(state))
            if url.path == "/api/update":
                # Check now / Update now. Install verifies, unpacks beside the running
                # version and test-starts it; the Restart banner then switches over.
                if not AUTO or not AUTO.feed:
                    return self._json(409, {"error": "This copy doesn't update itself (no update feed)."})
                try:
                    body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 1024)) or b"{}")
                except ValueError:
                    body = {}
                AUTO.check()
                if body.get("action") == "install" and AUTO.state["available"]:
                    AUTO.install(manual=True)
                return self._json(200, {**AUTO.snapshot(), "latest_installed": latest_version()})
            if url.path == "/api/whats-new":       # the student closed (or saw) the note
                try:
                    autoupdate.updater.parse_version(SERVER["version"])
                    autoupdate.mark_seen(pu.app_home(), SERVER["version"])
                except (autoupdate.updater.UpdateError, OSError):
                    pass                            # a git checkout has no release version
                return self._json(200, {"ok": True})
            if url.path == "/api/whatif":
                # Hypothetical scores: computed from the cached data, never stored, never
                # sent to Blackboard. Validated so a typo can't crash anything.
                if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                    return self._json(415, {"error": "send JSON"})
                try:
                    body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 65536)))
                    key = str(body["key"])
                    scores = {str(k): float(v) for k, v in (body.get("scores") or {}).items()}
                    added = [{"name": str(a["name"])[:80] or "What-if", "category": str(a.get("category") or ""),
                              "possible": float(a["possible"]), "score": float(a["score"])}
                             for a in (body.get("added") or [])]
                except (ValueError, KeyError, TypeError):
                    return self._json(400, {"error": "send {key, scores: {column_id: number}, added: []}"})
                if (len(scores) > 500 or len(added) > 30
                        or any(not 0 <= v <= 10000 for v in scores.values())
                        or any(not (0 < a["possible"] <= 10000 and 0 <= a["score"] <= 10000) for a in added)):
                    return self._json(400, {"error": "scores must be between 0 and 10000"})
                state.ensure_data()
                try:
                    return self._json(200, dd.what_if(state.raw, state.rules(), key, scores, added))
                except KeyError:
                    return self._json(404, {"error": f"no course {key}"})
            if url.path == "/api/restart":
                # Load the newest committed code: replace this process with a fresh copy of
                # itself (same pid, port and settings). Waits for a refresh in progress first.
                # Started through run.py (the installed app), re-run run.py, not this file, so
                # the restart picks up the newest installed version.
                def again() -> None:
                    time.sleep(0.3)                       # let this response reach the page
                    with state.lock:
                        sys.stdout.flush(); sys.stderr.flush()
                        os.execv(sys.executable, restart_argv())
                threading.Thread(target=again, daemon=True).start()
                return self._json(200, {"ok": True, "restarting_from": SERVER["version"]})
            if url.path == "/api/bye":            # sent by the page as it closes (sendBeacon)
                tab = self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 64)).decode(errors="ignore")
                if TAB_ID.fullmatch(tab):
                    PRESENCE.bye(tab)
                return self._json(200, {"ok": True})
            if url.path != "/api/refresh":
                return self._json(404, {"error": "not found"})
            cid = urllib.parse.parse_qs(url.query).get("course_id", [None])[0]
            if cid is not None and not BB_ID.fullmatch(cid):
                return self._json(400, {"error": "bad id"})
            try:
                fetched = state.refresh({cid} if cid else None)
                v = state.view()
                v["refreshed"] = fetched   # False = reused a fetch from the last minute
                self._json(200, v)
            except (Exception, SystemExit) as err:  # noqa: BLE001
                self._error(err)

        def _stream_download(self, bb, course_id, content_id, attachment_id, inline):
            """Pass a Blackboard file through to the browser with its real name."""
            name = next((a.get("fileName") for a in bb.attachments(course_id, content_id)
                         if a.get("id") == attachment_id), None) or "download"
            with bb.download(course_id, content_id, attachment_id) as r:
                self.send_response(200)
                self.send_header("Content-Type", r.headers.get("Content-Type") or "application/octet-stream")
                if r.headers.get("Content-Length"):
                    self.send_header("Content-Length", r.headers["Content-Length"])
                safe = urllib.parse.quote(name)
                self.send_header("Content-Disposition",
                                 f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{safe}")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                while chunk := r.read(64 * 1024):
                    self.wfile.write(chunk)

        def do_PUT(self):  # noqa: N802
            if not self._guard():
                return
            if self.path == "/api/ack":
                try:
                    key = str(json.loads(self.rfile.read(int(self.headers["Content-Length"])))["key"])
                except (ValueError, KeyError, TypeError):
                    return self._json(400, {"error": "send {key}"})
                if not 3 <= len(key) <= 400:
                    return self._json(400, {"error": "bad key"})
                conn = gdb.connect()
                gdb.add_ack(conn, key)
                conn.close()
                return self._json(200, {"ok": True})
            if self.path == "/api/done":
                try:
                    body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    key, done = str(body["key"]), bool(body.get("done", True))
                except (ValueError, KeyError, TypeError):
                    return self._json(400, {"error": "send {key, done}"})
                if not 3 <= len(key) <= 400:
                    return self._json(400, {"error": "bad key"})
                conn = gdb.connect()
                gdb.set_done(conn, key, done, *key.split("|")[:2])
                conn.close()
                return self._json(200, {"ok": True})
            if self.path == "/api/seen":
                try:
                    body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    key, value = str(body["key"]), str(body["value"])
                except (ValueError, KeyError, TypeError):
                    return self._json(400, {"error": "send {key, value}"})
                if key not in ("activity", "news", "due") or len(value) > 4000:
                    return self._json(400, {"error": "unknown key"})
                conn = gdb.connect()
                gdb.set_seen(conn, key, value)
                seen = gdb.get_seen(conn)
                conn.close()
                return self._json(200, {"seen": seen})
            if self.path != "/api/weights":
                return self._json(404, {"error": "not found"})
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self._json(415, {"error": "send application/json"})
            try:
                rules = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            except (ValueError, KeyError, TypeError):
                return self._json(400, {"problems": ["Body is not valid JSON."]})
            problems = dd.check_rules(rules)
            if problems:
                return self._json(400, {"problems": problems})
            state.weights.write_text(json.dumps(rules, indent=2, ensure_ascii=False) + "\n")
            self._json(200, state.view())

    return Handler


def main() -> None:
    ap = argparse.ArgumentParser(description="Local grades dashboard (127.0.0.1 only).")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--weights", help="path to uark_weights.json (default: search here and up)")
    ap.add_argument("--open", action="store_true", help="open the page in the browser")
    args = ap.parse_args()

    weights = ug.find_weights(args.weights) or Path.cwd() / "uark_weights.json"
    state = State(weights)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(state, args.port))
    url = f"http://127.0.0.1:{args.port}"
    print(f"Grades dashboard: {url}")
    print(f"Weights file:     {weights}{'' if weights.exists() else '  (missing)'}")
    print(f"Cached data:      {'yes' if state.raw else 'none yet; the first load fetches'}")
    if args.open:
        webbrowser.open(url)
    SERVER.update(port=args.port, mode="app" if os.environ.get("APP_AUTOQUIT") == "1" else "dev")

    def memory_guard() -> None:
        """Check memory every 30 s. Over the limit: the app stops cleanly (the next click
        starts a fresh one); a dev server only warns, so you can look at it."""
        while True:
            time.sleep(30)
            mb = rss_mb()
            if mb > MEM_LIMIT_MB:
                print(f"Memory {mb:.0f} MB is over the {MEM_LIMIT_MB} MB limit.", flush=True)
                if SERVER["mode"] == "app":
                    with state.lock:
                        server.shutdown()
                    return
    threading.Thread(target=memory_guard, daemon=True).start()

    def heartbeat() -> None:
        """Keep the Blackboard session from idling out: one cheap call every HEARTBEAT_MIN.
        Only while a session already exists; it never signs anything in by itself."""
        while True:
            time.sleep(HEARTBEAT_MIN * 60)
            bb = ug._LIVE
            if bb is None or state.auth["signed_out"]:
                continue
            try:
                bb.me()                      # slides BbRouter's expiry forward
                keep_session(bb)
            except Exception as err:         # noqa: BLE001
                if is_signed_out(err):
                    drop_session()
                    state.auth = {"signed_out": True, "since": datetime.now(timezone.utc).isoformat()}
    threading.Thread(target=heartbeat, daemon=True).start()

    try:                                   # the sign-in window shows Duely's page once you're in
        import browser_auth
        browser_auth.DONE_URL = f"http://127.0.0.1:{args.port}/signed-in"
    except Exception:  # noqa: BLE001
        pass

    global AUTO
    AUTO = autoupdate.AutoUpdater(HERE.parent)       # the release folder (has UPDATE_FEED when installed)
    if AUTO.feed:
        threading.Thread(target=AUTO.loop, args=(threading.Event(),), daemon=True).start()

    if MENUBAR:
        def hourly() -> None:
            """Check Blackboard when the last fetch is an hour old. Sleep pauses this loop,
            so a Mac that was asleep checks once right after it wakes, not for every hour missed."""
            while True:
                try:
                    last = datetime.fromisoformat(state.raw["fetched"]).timestamp() if state.raw and not state.raw.get("partial") else 0
                except (KeyError, ValueError, TypeError):
                    last = 0
                if time.time() - last >= CHECK_EVERY_S and not signing_in():
                    check_now(state)
                switch_if_updated()
                time.sleep(60)

        def switch_if_updated() -> None:
            """The menu bar server runs for days, so an update installed in the background
            would wait for a Restart click. While no dashboard tab is open, switch over by
            itself (same pid and port; the menu bar app reconnects). With a tab open, the
            page's "Duely was updated · Restart" banner stays in charge."""
            if (latest_version() == SERVER["version"] or not PRESENCE.idle() or signing_in()
                    or (AUTO and AUTO.state.get("busy"))):
                return
            print(f"Switching to Duely {latest_version()} (installed in the background).", flush=True)
            with state.lock:                     # let a refresh in progress finish first
                sys.stdout.flush(); sys.stderr.flush()
                os.execv(sys.executable, restart_argv())
        threading.Thread(target=hourly, daemon=True).start()

    if os.environ.get("APP_AUTOQUIT") == "1":       # started from the Dock app
        def watchdog() -> None:
            while not PRESENCE.should_quit() or signing_in():
                time.sleep(1)
            print("Last dashboard tab closed: stopping.")
            with state.lock:                     # let a refresh in progress finish first
                server.shutdown()
        threading.Thread(target=watchdog, daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
