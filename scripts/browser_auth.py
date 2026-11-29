#!/usr/bin/env python3
"""
Sign in to Blackboard in a browser window this app owns, on macOS and Windows.

Why this exists: the original mode reads the student's own Chrome cookie store. That only
works on macOS, and only for one person's own machine. On Windows, Chrome 127+ App-Bound
Encryption deliberately stops other programs decrypting Chrome's cookies, and getting
round that is what infostealers do. So this mode never opens the student's personal
browser profile at all, on either platform.

Instead it starts an installed Chromium browser (Chrome, Edge, Brave or Chromium) on a
separate profile folder that belongs to this app, opens Blackboard there, and lets the
student sign in like on any website. The browser itself does everything: the university
SSO (idp.uark.edu, then Microsoft Entra), MFA, remembering the sign-in. Microsoft keeps
its own "stay signed in" cookie in that profile for about 90 days, so after the first
time the window normally signs in by itself and closes again.

This code only ever *reads* the result: once the profile holds a Blackboard session it
asks the browser, over the Chrome DevTools Protocol, for the learn.uark.edu cookies,
builds a Cookie header in memory, and closes the browser process it started. It does
not type anything, run headless, change the user agent, turn off browser security, or
touch the identity provider's cookies. Cookie values are never printed or logged.
The Blackboard session (learn.uark.edu cookies only, ~3 h, sliding) is kept in
<app home>/session, readable only by this user, so restarting within its lifetime needs no
browser; it is deleted on sign-out and as soon as Blackboard rejects it.

The background step runs the browser launched hidden with no window (macOS `open -j` plus
--no-startup-window); the page opens in a minimized background window over DevTools.

    GRADEBOOK_AUTH=profile uv run uark_grades.py     # use this mode
    GRADEBOOK_HOME=/some/folder                      # where the profile lives (optional)
    GRADEBOOK_BROWSER=/path/to/chrome                # pick the browser yourself (optional)
"""

from __future__ import annotations

import base64
import hashlib
import json
import ntpath
import os
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

HOST = "learn.uark.edu"
START_URL = f"https://{HOST}/"
# The university sign-in itself (the "Login to Blackboard" button's own link). Opening it
# directly skips the front page, which needs a click and was the slow part.
# Set by the dashboard server: a page shown in the sign-in window once the student is in.
DONE_URL: str | None = None
# Where a sign-in is, for the page's live status: None, "waiting" (window open), "saving"
# (signed in; the background step is collecting the session). The server adds the rest.
STAGE: str | None = None


def _stage(s: str | None) -> None:
    global STAGE
    STAGE = s
SSO_URL = (f"https://{HOST}/auth-saml/saml/login?apId=_156_1"
           "&redirectUrl=https%3A%2F%2Flearn.uark.edu%2Fultra")
# Chrome's History times are microseconds since 1601-01-01.
_CHROME_EPOCH_S = 11644473600

# How long a sign-in may take. Visible: the student may be typing a password and doing
# MFA. Background: the remembered sign-in either completes in seconds or needs a person.
VISIBLE_WAIT_S = 300
BACKGROUND_WAIT_S = 45
POLL_S = 2.0
# A session this close to its expiry is not worth handing over.
MARGIN_S = 120
# After an automatic attempt fails, don't launch the browser again this soon.
RETRY_COOLDOWN_S = 120


# ---------------------------------------------------------------- where things live


def app_home() -> Path:
    """This app's own data folder. Nothing in here belongs to the student's browser.

    GRADEBOOK_HOME wins; otherwise the platform's usual place for per-user app data.
    """
    import platform_utils                      # one answer for every module, incl. the old-name fallback
    return platform_utils.app_home()


def profile_dir() -> Path:
    """The browser profile this app signs in with: separate from every personal profile."""
    return app_home() / "browser-profile"


def _marker() -> Path:
    """Holds only the time of the last successful sign-in. No cookie, no account name."""
    return app_home() / "last-sign-in"


def _session_file() -> Path:
    return app_home() / "session"


def remember(header: str) -> None:
    """Keep the Blackboard session (learn.uark.edu cookies only) in a file only this user can
    read, so the next start within its lifetime needs no browser at all. Replaced on every
    sign-in and fetch (the session slides forward), deleted on sign-out or once rejected."""
    f = _session_file()
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_name(f".session.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as out:
            out.write(json.dumps({"cookie": header, "saved": int(time.time())}))
        os.replace(tmp, f)
    except OSError:
        pass                                     # only a convenience: never fail over it


def forget() -> None:
    """Delete the saved session (signed out, or Blackboard no longer accepts it)."""
    try:
        _session_file().unlink()
    except OSError:
        pass


def _recall() -> str | None:
    """The saved session, if its BbRouter is still live; an expired one is deleted."""
    try:
        header = json.loads(_session_file().read_text()).get("cookie") or ""
    except (OSError, ValueError, AttributeError):
        return None
    if header and bbrouter_expires(_bbrouter(header)) > time.time() + MARGIN_S:
        return header
    forget()
    return None


def has_signed_in_before() -> bool:
    """True once a sign-in in this profile has worked, so a background attempt can succeed."""
    return _marker().is_file()


# ---------------------------------------------------------------- finding a browser


# (name, macOS .app bundle, executable inside it)
_MAC_BROWSERS = [
    ("Google Chrome", "Google Chrome.app", "Google Chrome"),
    ("Microsoft Edge", "Microsoft Edge.app", "Microsoft Edge"),
    ("Brave", "Brave Browser.app", "Brave Browser"),
    ("Chromium", "Chromium.app", "Chromium"),
]
# (name, path under Program Files / Program Files (x86) / %LOCALAPPDATA%)
_WIN_BROWSERS = [
    ("Google Chrome", r"Google\Chrome\Application\chrome.exe"),
    ("Microsoft Edge", r"Microsoft\Edge\Application\msedge.exe"),
    ("Brave", r"BraveSoftware\Brave-Browser\Application\brave.exe"),
    ("Chromium", r"Chromium\Application\chrome.exe"),
]


def _is_file(path: str) -> bool:
    """Separate so tests can say which files "exist" without a real install."""
    return os.path.isfile(path)


def browser_candidates() -> list[tuple[str, str]]:
    """Every place a supported browser is normally installed, in order of preference.

    Chrome first because most students use it, then Edge (always present on Windows),
    then Brave and Chromium. Windows paths are built with `ntpath` so this also gives
    the right answer when tested on a Mac.
    """
    if sys.platform == "darwin":
        roots = ["/Applications", str(Path.home() / "Applications")]
        return [(name, f"{root}/{bundle}/Contents/MacOS/{exe}")
                for name, bundle, exe in _MAC_BROWSERS for root in roots]
    if sys.platform == "win32":
        env = os.environ
        roots = [env.get("ProgramFiles") or r"C:\Program Files",
                 env.get("ProgramFiles(x86)") or r"C:\Program Files (x86)",
                 env.get("LOCALAPPDATA") or ""]
        return [(name, ntpath.join(root, rel))
                for name, rel in _WIN_BROWSERS for root in roots if root]
    return [(name, f"/usr/bin/{exe}") for name, exe in
            (("Google Chrome", "google-chrome"), ("Chromium", "chromium"),
             ("Chromium", "chromium-browser"), ("Microsoft Edge", "microsoft-edge"))]


def find_browser() -> tuple[str, str] | None:
    """(name, executable path) of the first installed browser, or None.

    GRADEBOOK_BROWSER, if set to an existing file, is used as is.
    """
    override = os.environ.get("GRADEBOOK_BROWSER")
    if override and _is_file(override):
        return ("custom", override)
    for name, path in browser_candidates():
        if _is_file(path):
            return (name, path)
    return None


def _mac_bundle(exe: str) -> str | None:
    """The .app folder around a macOS browser executable, for `open -a`."""
    marker = ".app/Contents/MacOS/"
    return exe[: exe.index(marker) + 4] if marker in exe else None


# ---------------------------------------------------------------- the session cookie


def bbrouter_expires(value: str) -> float:
    """Unix time Blackboard's own signed `expires` field says this session goes stale.

    BbRouter is comma-separated key:value pairs, e.g. `expires:1795918562,id:...,timeout:10800`.
    Anything unreadable counts as already expired (0).
    """
    for part in (value or "").split(","):
        key, _, val = part.strip().partition(":")
        if key == "expires" and val.isdigit():
            return float(val)
    return 0.0


def learn_cookie_header(cookies: list[dict], now: float | None = None,
                        margin_s: int = MARGIN_S) -> str | None:
    """A Cookie header for learn.uark.edu, or None while there is no live session yet.

    `cookies` is the list the DevTools Protocol returns. Only cookies set for
    learn.uark.edu itself are used; identity-provider cookies are ignored.
    """
    jar = {c.get("name", ""): c.get("value", "") for c in cookies
           if c.get("domain", "").lstrip(".").lower() == HOST and c.get("name")}
    now = time.time() if now is None else now
    if bbrouter_expires(jar.get("BbRouter", "")) <= now + margin_s:
        return None
    return "; ".join(f"{k}={v}" for k, v in jar.items())


# ---------------------------------------------------------------- DevTools Protocol


class CDPError(RuntimeError):
    """The browser refused a DevTools command, or the connection to it broke."""


class CDP:
    """A minimal DevTools Protocol client over a plain WebSocket to 127.0.0.1.

    Standard library only, on purpose: the connection never leaves this computer, is
    never encrypted (ws://, not wss://), and needs only text frames, so a small RFC 6455
    client is less to trust than a new dependency. It speaks to the browser process this
    module started, on the port that browser chose itself.
    """

    _GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

    def __init__(self, port: int, path: str, timeout: float = 10.0) -> None:
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        self._buf = b""
        self._next_id = 0
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                           "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                           f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        while b"\r\n\r\n" not in self._buf:
            self._fill()
        head, _, self._buf = self._buf.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        want = base64.b64encode(hashlib.sha1((key + self._GUID).encode()).digest()).decode()
        headers = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:])}
        if " 101 " not in lines[0] + " " or headers.get("sec-websocket-accept") != want:
            self.sock.close()
            raise CDPError("browser did not accept the DevTools connection")

    def _fill(self) -> None:
        chunk = self.sock.recv(65536)
        if not chunk:
            raise CDPError("browser closed the DevTools connection")
        self._buf += chunk

    def _take(self, n: int) -> bytes:
        while len(self._buf) < n:
            self._fill()
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        """Client frames must be masked (RFC 6455 section 5.3)."""
        head = bytes([0x80 | opcode])
        n = len(payload)
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 1 << 16:
            head += bytes([0x80 | 126]) + struct.pack("!H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack("!Q", n)
        mask = os.urandom(4)
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def _recv_message(self) -> str:
        """One whole text message, answering pings and joining fragments on the way."""
        parts: list[bytes] = []
        while True:
            b0, b1 = self._take(2)
            opcode, n = b0 & 0x0F, b1 & 0x7F
            if n == 126:
                n = struct.unpack("!H", self._take(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._take(8))[0]
            mask = self._take(4) if b1 & 0x80 else b""
            data = self._take(n)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 0x8:
                raise CDPError("browser closed the DevTools connection")
            if opcode == 0x9:
                self._send_frame(0xA, data)
                continue
            if opcode in (0x0, 0x1, 0x2):
                parts.append(data)
                if b0 & 0x80:
                    return b"".join(parts).decode("utf-8")

    def call(self, method: str, params: dict | None = None) -> dict:
        """Send one command and return its result, skipping unrelated events."""
        self._next_id += 1
        my_id = self._next_id
        self._send_frame(0x1, json.dumps({"id": my_id, "method": method,
                                          "params": params or {}}).encode())
        while True:
            msg = json.loads(self._recv_message())
            if msg.get("id") != my_id:
                continue                          # an event, not our answer
            if "error" in msg:
                raise CDPError(f"{method} failed: {msg['error'].get('message', '?')}")
            return msg.get("result", {})

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def read_devtools_port(profile: Path, timeout: float,
                       clock=time.monotonic, sleep=time.sleep) -> tuple[int, str] | None:
    """(port, browser websocket path) the browser wrote to `<profile>/DevToolsActivePort`.

    With --remote-debugging-port=0 the browser picks a free port itself and writes it
    there: first line the port, second line the path of its browser-level endpoint.
    """
    path = profile / "DevToolsActivePort"
    deadline = clock() + timeout
    while clock() < deadline:
        try:
            lines = path.read_text().split()
            if len(lines) >= 2 and lines[0].isdigit():
                return int(lines[0]), lines[1]
        except OSError:
            pass
        sleep(0.25)
    return None


def wait_until_signed_in(cdp, timeout: float, poll_s: float = POLL_S,
                         clock=time.monotonic, sleep=time.sleep,
                         now=time.time, check=None, check_every_s: float = 5.0) -> str | None:
    """Poll the profile's cookies until Blackboard has a live session; return its header.

    Blackboard gives every visitor a BbRouter cookie on the login page, before anyone has
    signed in, so a cookie alone is not a session. With `check` (e.g. `confirmed`), a
    header is only returned once `check(header)` says Blackboard knows the user; until
    then the window stays open and polling goes on. `check` runs at most every
    `check_every_s` seconds for the same cookies (it is a network call).

    Returns None if `timeout` passes first, or if the browser goes away (the student
    closed the window). Only the browser's cookie list is read; nothing on the page is
    touched.
    """
    deadline = clock() + timeout
    last_checked: tuple[str, float] | None = None
    while True:
        try:
            cookies = cdp.call("Storage.getCookies").get("cookies", [])
        except (CDPError, OSError, ValueError):
            return None
        header = learn_cookie_header(cookies, now=now())
        if header and check is None:
            return header
        if header and (last_checked is None or last_checked[0] != header
                       or clock() - last_checked[1] >= check_every_s):
            if check(header):
                return header
            last_checked = (header, clock())
        if clock() + poll_s > deadline:
            return None
        sleep(poll_s)


# ---------------------------------------------------------------- launching and closing


def browser_command(exe: str, profile: Path, visible: bool, debug: bool = True, url: str | None = None) -> list[str]:
    """The command that starts the browser on this app's profile.

    `visible=False` only means "don't take focus": on macOS it goes through `open -g`
    (background, like the original mode's tab), on Windows it starts minimised (see
    `_launch`). The browser is the same normal, headed browser either way.
    """
    # debug=False is the window a student signs in with: a plain browser, no DevTools
    # port, so sites see an ordinary browser (navigator.webdriver is false) because it is
    # one. The DevTools port is only used for the short background step afterwards.
    args = [f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
            *(["--remote-debugging-port=0"] if debug else []),
            # A small window with no tabs or toolbar. Otherwise stock Chrome: no features
            # switched off. (Turning off MediaRouter & co. was tried and is suspected of
            # breaking phone passkeys, which need Chrome's nearby-device support.)
            *(["--window-size=520,760", f"--app={url or SSO_URL}"] if visible
              # background: no window at start; background_session opens the page minimized
              else ["--no-startup-window"])]
    bundle = _mac_bundle(exe) if sys.platform == "darwin" else None
    if bundle and not visible:
        # -n: a new instance even if the student's own copy of this browser is running.
        # -j -g: launched hidden, without focus. With --no-startup-window there is no window
        # at launch, so macOS keeps the whole app hidden: measured 2026-11-29, 0 frames on
        # screen (vs the full 520x760 window before, and a 0.3 s flash when only minimized).
        return ["open", "-j", "-g", "-n", "-a", bundle, "--args", *args]
    return [exe, *args]


def _launch(cmd: list[str], visible: bool) -> subprocess.Popen:
    kwargs: dict = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                    "stdin": subprocess.DEVNULL}
    if sys.platform == "win32" and not visible:
        si = subprocess.STARTUPINFO()          # type: ignore[attr-defined]
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW   # type: ignore[attr-defined]
        si.wShowWindow = 7                     # SW_SHOWMINNOACTIVE: minimised, no focus
        kwargs["startupinfo"] = si
    return subprocess.Popen(cmd, **kwargs)


def _close_browser(cdp, proc: subprocess.Popen | None, owns_browser: bool) -> None:
    """Close only the browser this module started.

    First politely over DevTools (`Browser.close` closes exactly the instance on our
    profile and lets it save the profile). If that doesn't work and `proc` is the
    browser itself (not the short-lived `open` helper), end that one process.
    """
    if cdp is not None:
        try:
            cdp.call("Browser.close")
        except (CDPError, OSError, ValueError):
            pass
        cdp.close()
    if proc is None or not owns_browser:
        return
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


_LOCK = threading.Lock()
_CACHED: str | None = None
_last_attempt = 0.0


def _session_file_born(name: str) -> float | None:
    """Unix time a session file was created, from its name (Session_<microseconds since 1601>)."""
    try:
        return int(name.split("_", 1)[1]) / 1_000_000 - _CHROME_EPOCH_S
    except (IndexError, ValueError):
        return None


def _session_shows_blackboard(profile: Path, since: float) -> bool:
    """Chrome saves the open tabs (Default/Sessions) about 2.5 s after a page change, much
    sooner than History (~11 s; measured). True if a session file this browser launch
    created mentions Blackboard's signed-in pages.

    Only Session_ and Apps_ files (Chrome uses either for the window's tabs) created after
    `since`: a new launch starts a new file, so nothing in it is from an earlier visit.
    Tabs_ is the recently-closed list and can name an old Blackboard tab, so it is skipped.
    Only looks for that address; reads nothing else."""
    folder = profile / "Default" / "Sessions"
    try:
        files = [f for f in folder.iterdir() if f.name.startswith(("Session_", "Apps_"))]
    except OSError:
        return False
    for f in files:
        born = _session_file_born(f.name)
        if born is None or born < since - 2:          # 2 s: file-name clock vs ours
            continue
        try:
            if f"{HOST}/ultra".encode() in f.read_bytes():
                return True
        except OSError:
            continue
    return False


def reached_blackboard(profile: Path, since: float) -> bool:
    """Has this profile's window arrived on Blackboard (signed in) since `since` (unix time)?

    Reads only the profile's own History file, as a read-only snapshot (Chrome keeps it
    open; committed visits are in the main file). No cookie is read here.
    """
    import sqlite3
    if _session_shows_blackboard(profile, since):
        return True
    hist = profile / "Default" / "History"
    if not hist.is_file():
        return False
    after = int((since + _CHROME_EPOCH_S) * 1_000_000)
    try:
        db = sqlite3.connect(f"file:{hist}?mode=ro&immutable=1", uri=True)
        try:
            row = db.execute("SELECT 1 FROM urls WHERE url LIKE ? AND last_visit_time > ? LIMIT 1",
                             (f"https://{HOST}/ultra%", after)).fetchone()
        finally:
            db.close()
    except sqlite3.Error:
        return False
    return row is not None


def _close_gracefully(proc: subprocess.Popen) -> None:
    """Ask the browser we started to quit normally, so it saves the sign-in to disk."""
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/PID", str(proc.pid)], capture_output=True, timeout=10,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            proc.terminate()                    # SIGTERM: Chrome shuts down cleanly
        proc.wait(timeout=15)
    except (OSError, subprocess.SubprocessError):
        try:
            proc.kill()
        except OSError:
            pass


class _Window:
    """The plain sign-in window: is it still open, and close it politely.

    macOS: started through LaunchServices (`open -n -a Chrome`), so Chrome is its own app
    and not a child of Duely. As a child, macOS holds Duely responsible for what Chrome
    does: Chrome's updater then shows up as "Duely wants to modify apps" (App Management),
    and Touch ID / passkeys are asked for on Duely's behalf and fail. The window is found
    again by its own profile folder, which only this browser uses.
    Windows and Linux: a normal child process, which has none of those side effects.
    """

    def __init__(self, proc: subprocess.Popen | None = None, pid: int | None = None) -> None:
        self.proc, self.pid = proc, pid

    def poll(self):
        if self.proc is not None:
            return self.proc.poll()
        return None if self.pid and _pid_alive(self.pid) else 0

    def close(self) -> None:
        if self.proc is not None:
            _close_gracefully(self.proc)
            return
        if not self.pid:
            return
        try:
            os.kill(self.pid, 15)                    # SIGTERM: Chrome saves and quits
        except OSError:
            return
        for _ in range(60):
            if not _pid_alive(self.pid):
                return
            time.sleep(0.25)
        try:
            os.kill(self.pid, 9)
        except OSError:
            pass


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def profile_browser_pid(profile: Path) -> int | None:
    """The main browser process using this app's own profile folder, if one is running."""
    try:
        out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    flag = f"--user-data-dir={profile}"
    for line in out.splitlines():
        pid, _, cmd = line.strip().partition(" ")
        if flag in cmd and "--type=" not in cmd and pid.isdigit():   # helpers carry --type=
            return int(pid)
    return None


def _start_plain_browser(exe: str, profile: Path) -> _Window | None:
    # The student starts on Blackboard's own front page and clicks "Login to Blackboard",
    # the same way as in their own browser. (The background step uses SSO_URL: no one clicks.)
    cmd = browser_command(exe, profile, visible=True, debug=False, url=START_URL)
    bundle = _mac_bundle(exe) if sys.platform == "darwin" else None
    try:
        if bundle:
            subprocess.run(["open", "-n", "-a", bundle, "--args", *cmd[1:]], capture_output=True, timeout=30)
            for _ in range(60):                      # up to 15 s for it to appear
                pid = profile_browser_pid(profile)
                if pid:
                    return _Window(pid=pid)
                time.sleep(0.25)
            return None
        return _Window(proc=_launch(cmd, True))
    except (OSError, subprocess.SubprocessError):
        return None


def _show_done_page(exe: str, profile: Path) -> None:
    """Open Duely's "You're signed in" page in the sign-in window (the running browser on
    this profile takes the address over; nothing new keeps running)."""
    if not DONE_URL:
        return
    try:
        subprocess.Popen([exe, f"--user-data-dir={profile}", DONE_URL], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
    except OSError:
        pass


def human_sign_in(exe: str, profile: Path, timeout: float, poll_s: float = 0.25,
                  clock=time.monotonic, sleep=time.sleep, now=time.time) -> bool:
    """The student signs in in a plain browser window. True once they reach Blackboard.

    Returns when History shows Blackboard's home page (then the window is closed for
    them), or when the student closes the window themselves (True only if they got
    there first), or after `timeout`.
    """
    (profile / "DevToolsActivePort").unlink(missing_ok=True)
    started = now()
    _stage("waiting")
    win = _start_plain_browser(exe, profile)
    if win is None:
        return False
    deadline = clock() + timeout
    while clock() < deadline:
        if win.poll() is not None:               # the student closed the window
            return reached_blackboard(profile, started)
        if reached_blackboard(profile, started):
            _show_done_page(exe, profile)
            sleep(1.0)                           # a moment to see it; quitting saves the profile
            win.close()
            return True
        sleep(poll_s)
    win.close()
    return False


def _open_minimized(cdp, url: str) -> None:
    """Open `url` in a new background window that starts minimized: the background step's
    page. On macOS the app was launched hidden, so nothing shows at all; minimized is the
    fallback if it ever un-hides (macOS pulls off-screen windows back onto the screen, so
    that doesn't work). Older browsers without windowState get a normal background window."""
    params = {"url": url, "newWindow": True, "background": True}
    try:
        cdp.call("Target.createTarget", {**params, "windowState": "minimized"})
    except CDPError:
        cdp.call("Target.createTarget", params)


def background_session(exe: str, profile: Path, timeout: float) -> str | None:
    """Get a Blackboard session without the student: open the university sign-in link in
    the background; the profile's remembered Microsoft sign-in completes it (about 3 s).
    Reads the session over DevTools, confirms it with Blackboard, closes the browser."""
    (profile / "DevToolsActivePort").unlink(missing_ok=True)
    cmd = browser_command(exe, profile, visible=False)
    try:
        proc = _launch(cmd, False)
    except OSError:
        return None
    owns_browser = cmd[0] != "open"
    cdp, header = None, None
    try:
        started = time.monotonic()
        port = read_devtools_port(profile, timeout=min(30.0, timeout))
        if port:
            cdp = CDP(*port)
            _open_minimized(cdp, SSO_URL)
            left = max(0.0, timeout - (time.monotonic() - started))
            header = wait_until_signed_in(cdp, timeout=left, check=confirmed)
    except (CDPError, OSError):
        header = None
    finally:
        _close_browser(cdp, proc, owns_browser)
    return header


def sign_in(visible: bool = True, timeout: float | None = None, after_human=None) -> str | None:
    """Get a Blackboard session in this app's own browser profile.

    visible=True (the Log in button): the student signs in in a plain window first, then
    the background step collects the session. visible=False: only the background step,
    which works while the profile's Microsoft sign-in is remembered (about 90 days).
    Returns the Cookie header (memory only), or None.
    """
    global _CACHED, _last_attempt
    found = find_browser()
    if not found:
        print("No Chrome, Edge, Brave or Chromium found to sign in with.", file=sys.stderr)
        return None
    _name, exe = found
    profile = profile_dir()
    with _LOCK:
        _last_attempt = time.time()
        profile.mkdir(parents=True, exist_ok=True)
        if sys.platform != "win32":
            os.chmod(profile, 0o700)
        if visible and not human_sign_in(exe, profile, timeout or VISIBLE_WAIT_S):
            _stage(None)
            return None
        if visible:
            _stage("saving")
            if after_human:
                after_human()                    # e.g. bring the student's Chrome back now
        header = background_session(exe, profile, BACKGROUND_WAIT_S if visible or timeout is None else timeout)
        if header:
            _CACHED = header
            remember(header)
            app_home().mkdir(parents=True, exist_ok=True)
            _marker().write_text(str(int(time.time())))
        return header


# ---------------------------------------------------------------- one click: close Chrome, sign in, reopen (macOS)
#
# Measured 2026-11-28: with the student's own Chrome running, macOS treats Duely's sign-in
# Chrome as a background copy of the same app (bluetoothd FG:0), so phone-QR passkeys hang
# and Touch ID isn't offered. With their Chrome closed it works at once. So, about four
# times a year, Duely asks Chrome to quit normally (SIGTERM = the same clean shutdown as
# Cmd+Q, which saves the session), signs in, then reopens Chrome with its last session.

def user_browser_pids(exe: str) -> list[int]:
    """Main processes of the student's own browser (default profile folder), not Duely's."""
    try:
        out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    pids = []
    for line in out.splitlines():
        pid, _, cmd = line.strip().partition(" ")
        if pid.isdigit() and cmd.startswith(exe) and "--type=" not in cmd and "--user-data-dir=" not in cmd:
            pids.append(int(pid))
    return pids


def user_browser_open() -> bool:
    """Is the student's own browser running in a way that blocks passkeys (macOS only)?"""
    if sys.platform != "darwin":
        return False
    found = find_browser()
    return bool(found and user_browser_pids(found[1]))


def _close_user_browser(exe: str, timeout: float = 20.0) -> bool:
    pids = user_browser_pids(exe)
    for pid in pids:
        try:
            os.kill(pid, 15)                      # a normal quit; never SIGKILL their browser
        except OSError:
            pass
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not user_browser_pids(exe):
            return True
        time.sleep(0.25)
    return False


def _wait_for_duely_browsers_gone(timeout: float = 15.0) -> None:
    """Before reopening the student's browser: none of Duely's own may be running, or macOS
    would hand the reopen to Duely's copy instead."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and profile_browser_pid(profile_dir()):
        time.sleep(0.25)


_MAC_DATA_DIRS = {"Google Chrome": "Google/Chrome", "Microsoft Edge": "Microsoft Edge",
                  "Brave": "BraveSoftware/Brave-Browser", "Chromium": "Chromium"}


def open_profiles(name: str) -> list[str]:
    """The profile folders open in the student's browser right now (from its Local State),
    without any profile named for Duely. Empty if it can't be told."""
    sub = _MAC_DATA_DIRS.get(name)
    if not sub:
        return []
    try:
        state = json.loads((Path.home() / "Library" / "Application Support" / sub / "Local State").read_text())
    except (OSError, ValueError):
        return []
    prof = state.get("profile", {})
    names = prof.get("last_active_profiles") or ([prof["last_used"]] if prof.get("last_used") else [])
    cache = prof.get("info_cache", {})
    return [p for p in names if isinstance(p, str) and p != "Duely" and p in cache][:6]


def _reopen_user_browser(exe: str, profiles: list[str] | None = None, new_instance: bool = False) -> None:
    """Start the student's browser again with their last session, in the profile(s) they had
    open (the first through LaunchServices, the rest handed to it). `new_instance`: Duely's
    background copy may still be running, so ask LaunchServices for a separate instance
    (`open -n`) rather than handing the request to Duely's copy."""
    bundle = _mac_bundle(exe)
    if not bundle:
        return
    profiles = profiles or []
    first = [f"--profile-directory={profiles[0]}"] if profiles else []
    try:
        subprocess.run(["open", *(["-n"] if new_instance else []), "-a", bundle, "--args", *first,
                        "--restore-last-session"], capture_output=True, timeout=30)
        for p in profiles[1:]:
            time.sleep(1.5)
            subprocess.Popen([exe, f"--profile-directory={p}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        pass


class BrowserStayedOpen(RuntimeError):
    """The student's browser didn't quit when asked; nothing was forced."""


def sign_in_with_browser_closed(timeout: float | None = None) -> str | None:
    """macOS: close the student's browser for the moment of sign-in, then reopen it with its
    tabs. Elsewhere, or when it isn't running, this is just sign_in_once()."""
    found = find_browser()
    if sys.platform != "darwin" or not found or not user_browser_pids(found[1]):
        return sign_in_once(visible=True, timeout=timeout)
    name, exe = found
    profiles = open_profiles(name)                 # read before closing: Chrome rewrites it on quit
    if not _close_user_browser(exe):
        raise BrowserStayedOpen("Chrome didn't close. Quit it yourself (Cmd+Q), then click Log in again.")
    reopened = []

    def bring_back() -> None:
        # The student is in: give them their Chrome back now, while the ~3 s background
        # step finishes in Duely's own copy (a separate instance, so neither steals the other).
        _reopen_user_browser(exe, profiles, new_instance=True)
        reopened.append(True)
    try:
        return sign_in_once(visible=True, timeout=timeout, after_human=bring_back)
    finally:
        if not reopened:
            _wait_for_duely_browsers_gone()
            _reopen_user_browser(exe, profiles)


def signing_in() -> bool:
    """True while a sign-in window (or background attempt) is open."""
    return _LOCK.locked()


def sign_in_once(visible: bool = True, timeout: float | None = None, after_human=None) -> str | None:
    """Like sign_in, but if an attempt is already running, wait for it and use its result
    instead of starting a second browser on the same profile (which Chrome would hand to
    the first window and exit, looking like the window "died")."""
    if _LOCK.locked():
        with _LOCK:
            pass
        if _CACHED and bbrouter_expires(_bbrouter(_CACHED)) > time.time() + MARGIN_S:
            return _CACHED
        return None
    return sign_in(visible=visible, timeout=timeout, after_human=after_human)


def confirmed(header: str) -> bool:
    """True only if Blackboard answers "who am I?" with this session.

    A BbRouter cookie can exist before sign-in has finished (Blackboard hands visitors one
    too), so its presence alone is not proof. The cookie is sent only to learn.uark.edu.
    """
    import urllib.request
    req = urllib.request.Request(f"https://{HOST}/learn/api/v1/users/me",
                                 headers={"Cookie": header, "Accept": "application/json",
                                          "User-Agent": "Duely (sign-in check)"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status == 200
    except OSError:
        return False


def cookie_header(launch: bool = True, fresh: bool = False) -> str | None:
    """The Blackboard Cookie header for this process, signing in only when needed.

    A header from an earlier sign-in in this process is reused while its BbRouter is
    still live. Otherwise, if `launch`, the browser is opened: visibly the very first
    time (the student has to type), in the background after that. `fresh` discards the
    remembered header first. An automatic attempt that just failed is not repeated for
    RETRY_COOLDOWN_S, so a signed-out dashboard can't open windows in a loop.
    """
    global _CACHED
    if fresh:
        _CACHED = None
        forget()
    if _CACHED and bbrouter_expires(_bbrouter(_CACHED)) > time.time() + MARGIN_S:
        return _CACHED
    _CACHED = _recall()                          # saved by an earlier run, still live?
    if _CACHED:
        return _CACHED
    if not launch or time.time() - _last_attempt < RETRY_COOLDOWN_S:
        return None
    return sign_in(visible=not has_signed_in_before())


def _bbrouter(header: str) -> str:
    for part in header.split(";"):
        name, _, value = part.strip().partition("=")
        if name == "BbRouter":
            return value
    return ""


if __name__ == "__main__":
    # Sign in once by hand, e.g. to set up a new computer. Prints no cookie.
    ok = sign_in(visible=True)
    print("Signed in to Blackboard." if ok else "No Blackboard session; nothing saved.")
    sys.exit(0 if ok else 1)
