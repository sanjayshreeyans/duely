"""Automatic updates from GitHub Releases, with the same rules as Crossfield's updater.

Where updates come from: a release carries an UPDATE_FEED file (written by tools/release.py)
holding the URL of the newest release's signed manifest, e.g.
    https://github.com/<owner>/<repo>/releases/latest/download/manifest.json
GitHub redirects that to the newest release's asset. A checkout run by hand has no
UPDATE_FEED, so it never updates itself (use git there). GRADEBOOK_UPDATE_FEED overrides it.

The rules (as in Sparkle, Chrome and Crossfield):
  * quiet checks: 1 minute after the server starts, then every 6 hours. A failed check
    (offline) is not an error the student sees; it tries again later.
  * a new release installs by itself only once it is MIN_AGE_H (24 h) old. That is the
    publisher's window to pull a bad release before it reaches anyone.
  * a version that failed its test-start here, or that the student rolled back from, is
    not installed by itself again ("Update now" still tries).
  * "Update now" installs at once, whatever its age.
Installing never touches the running version: updater.install verifies the signature and
checksum, unpacks beside the current version, test-starts it, then switches current.txt.
The page then shows "Duely was updated · Restart". Every attempt goes to
<home>/updates.json (newest last, 50 kept).
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import updater

FEED_FILE = "UPDATE_FEED"
FIRST_CHECK_S = 60
CHECK_EVERY_S = 6 * 3600
MIN_AGE_H = float(os.environ.get("GRADEBOOK_UPDATE_MIN_AGE_H", "24"))
HISTORY_MAX = 50


def feed_url(release_root: Path) -> str | None:
    """Where this install looks for updates, or None (a checkout, or no feed configured)."""
    url = os.environ.get("GRADEBOOK_UPDATE_FEED", "").strip()
    if not url:
        try:
            url = (release_root / FEED_FILE).read_text().strip()
        except OSError:
            return None
    return url if url and updater._allowed_url(url) else None


# ---------------------------------------------------------------- history
def _history_file(home: Path) -> Path:
    return home / "updates.json"


def read_history(home: Path) -> list[dict]:
    try:
        v = json.loads(_history_file(home).read_text())
        return [e for e in v if isinstance(e, dict) and isinstance(e.get("to"), str)] if isinstance(v, list) else []
    except (OSError, ValueError):
        return []


def append_history(home: Path, entry: dict) -> None:
    items = (read_history(home) + [entry])[-HISTORY_MAX:]
    home.mkdir(parents=True, exist_ok=True)
    tmp = _history_file(home).with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(items, indent=2) + "\n")
    tmp.replace(_history_file(home))


def record_rollback(home: Path, from_version: str, to_version: str) -> None:
    append_history(home, {"from": from_version, "to": to_version, "at": _now_iso(),
                          "result": "rolled-back", "manual": "rollback"})


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- the rule
def auto_decision(manifest: dict, history: list[dict], now: float,
                  min_age_h: float = MIN_AGE_H) -> tuple[bool, str]:
    """May this release install by itself now? (ok, one plain sentence why or why not)."""
    v = manifest["version"]
    for h in reversed(history):
        if h.get("manual") == "rollback" and h.get("from") == v:
            return False, f"You went back from {v}, so it won't install by itself again (Update now still installs it)."
        if h.get("to") == v and h.get("result") == "failed":
            return False, f"{v} didn't pass its start check here, so it won't install by itself again (Update now tries again)."
    try:
        published = datetime.fromisoformat(manifest["published"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return False, f"The release date of {v} is unknown, so it waits for Update now."
    ready = published + max(0.0, min_age_h) * 3600
    if now < ready:
        hours = max(1, round((ready - now) / 3600))
        return False, f"{v} came out recently; it installs by itself in about {hours} h (or click Update now)."
    return True, f"{v} is ready."


# ---------------------------------------------------------------- the checker
class AutoUpdater:
    """One per server. Thread-safe; nothing here raises into the caller."""

    def __init__(self, release_root: Path, home: Path | None = None, public_key_hex: str | None = None,
                 clock=time.time) -> None:
        self.feed = feed_url(release_root)
        self.home = home or updater.HOME
        self.key = public_key_hex or updater.PUBLIC_KEY_HEX
        self.clock = clock
        self.lock = threading.Lock()
        self.state: dict = {"enabled": bool(self.feed), "checked_at": None, "latest": None,
                            "notes": "", "published": None, "available": False,
                            "waiting": None, "error": None, "busy": False}
        self._manifest: dict | None = None

    def snapshot(self) -> dict:
        return dict(self.state)

    def check(self) -> dict:
        """Ask the feed for the newest release. Never raises; offline is not an error."""
        if not self.feed:
            return self.snapshot()
        try:
            m = updater.fetch_manifest(self.feed)
            updater.verify_manifest(m, self.key)
            have = updater.installed_version(self.home)
            newer = not have or updater.parse_version(m["version"]) > updater.parse_version(have)
            self._manifest = m if newer else None
            self.state.update(checked_at=_now_iso(), latest=m["version"], notes=m.get("notes", ""),
                              published=m.get("published"), available=newer, error=None,
                              waiting=None)
        except updater.UpdateError as e:
            self.state.update(checked_at=_now_iso(), error=str(e))      # e.g. a bad signature: shown
        except (OSError, ValueError, KeyError):
            self.state.update(checked_at=_now_iso(), error=None)        # offline: try again later
        return self.snapshot()

    def install(self, manual: bool) -> dict:
        """Install the release found by the last check: by itself only when the rule allows."""
        if not self.lock.acquire(blocking=False):
            return self.snapshot()                                      # already installing
        try:
            m = self._manifest
            if not m:
                return self.snapshot()
            if not manual:
                ok, why = auto_decision(m, read_history(self.home), self.clock())
                if not ok:
                    self.state["waiting"] = why
                    return self.snapshot()
            self.state.update(busy=True, waiting=None)
            started, was = self.clock(), updater.installed_version(self.home) or "?"
            try:
                updater.install(m, home=self.home, public_key_hex=self.key)
                append_history(self.home, {"from": was, "to": m["version"], "at": _now_iso(),
                                           "result": "updated", "auto": not manual,
                                           "seconds": round(self.clock() - started)})
                self._manifest = None
                self.state.update(available=False, error=None)
            except (updater.UpdateError, OSError, ValueError) as e:
                append_history(self.home, {"from": was, "to": m["version"], "at": _now_iso(),
                                           "result": "failed", "error": str(e)[:300], "auto": not manual})
                self.state["error"] = f"Couldn't install {m['version']}: {e}"
            return self.snapshot()
        finally:
            self.state["busy"] = False
            self.lock.release()

    def loop(self, stop: threading.Event, first_s: float = FIRST_CHECK_S, every_s: float = CHECK_EVERY_S) -> None:
        """Runs in a daemon thread: check, maybe install, sleep."""
        if not self.feed or stop.wait(first_s):
            return
        while True:
            self.check()
            if self.state["available"]:
                self.install(manual=False)
            if stop.wait(every_s):
                return


# ---------------------------------------------------------------- what's new
# Each release ships scripts/changelog.json. After an update the page shows one quiet line
# for what changed since the version the student last saw (<home>/seen-version.txt).
SEEN_FILE = "seen-version.txt"
NEWS_MAX = 3                     # at most this many versions in one note


def load_changelog(release_root: Path) -> list[dict]:
    """[{version, date, items}] from the release's changelog.json; bad entries are skipped."""
    try:
        data = json.loads((release_root / "scripts" / "changelog.json").read_text())
    except (OSError, ValueError):
        return []
    out = []
    for e in data.get("versions", []) if isinstance(data, dict) else []:
        try:
            updater.parse_version(e["version"])
            items = [str(i).strip() for i in e["items"] if str(i).strip()]
        except (KeyError, TypeError, updater.UpdateError):
            continue
        if items:
            out.append({"version": e["version"], "date": str(e.get("date", "")), "items": items})
    return out


def mark_seen(home: Path, version: str) -> None:
    home.mkdir(parents=True, exist_ok=True)
    updater._write_atomic(home / SEEN_FILE, (version + "\n").encode())


def whats_new(home: Path, release_root: Path, current: str, first_run: bool) -> dict | None:
    """What changed since the version the student last saw, or None.

    A first run (welcome flow not finished) has nothing "new": it only records the version.
    An install from before this feature has no seen-version.txt yet; previous.txt (the
    version it updated from) stands in for it, so that update still gets its note."""
    try:
        cur = updater.parse_version(current)
    except updater.UpdateError:
        return None                                   # a git checkout: no releases here
    try:
        seen = (home / SEEN_FILE).read_text().strip()
    except OSError:
        seen = "" if first_run else (updater.read_pointer(home, "previous") or "")
        if not seen:
            mark_seen(home, current)
            return None
    try:
        old = updater.parse_version(seen)
    except updater.UpdateError:
        old = ()
    if old >= cur:
        return None
    entries = sorted((e for e in load_changelog(release_root)
                      if old < updater.parse_version(e["version"]) <= cur),
                     key=lambda e: updater.parse_version(e["version"]), reverse=True)
    if not entries:
        mark_seen(home, current)
        return None
    return {"version": current, "from": seen or None, "entries": entries[:NEWS_MAX]}
