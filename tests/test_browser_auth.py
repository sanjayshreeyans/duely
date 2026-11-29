"""Sign-in through this app's own browser profile (GRADEBOOK_AUTH=profile).

No real browser is ever started and no real sign-in happens: the browser, the DevTools
connection and the file system are all faked. Run with the other tests:
    uv run --with pytest --with freezegun --with pycryptodome pytest -q tests
"""
from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import browser_auth as ba  # noqa: E402
import dashboard_server as ds  # noqa: E402  (imported before the no-processes fixture)
import uark_grades as ug  # noqa: E402


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    """Each test starts signed out, with its own app home and no real browser."""
    monkeypatch.setenv("GRADEBOOK_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("GRADEBOOK_BROWSER", raising=False)
    monkeypatch.delenv("GRADEBOOK_AUTH", raising=False)
    monkeypatch.setattr(ba, "_CACHED", None)
    monkeypatch.setattr(ba, "_last_attempt", 0.0)
    monkeypatch.setattr(ba.subprocess, "Popen",
                        lambda *a, **k: pytest.fail("a test tried to start a real process"))
    ug._LIVE = None
    yield
    ug._LIVE = None


def bbrouter(expires: int) -> str:
    return f"expires:{expires},id:abc,signature:zzz,timeout:10800,xsrf:tok"


def cookies(expires: int | None, domain: str = "learn.uark.edu") -> list[dict]:
    out = [{"name": "JSESSIONID", "value": "j", "domain": domain},
           {"name": "ESTSAUTHPERSISTENT", "value": "idp-secret", "domain": ".login.microsoftonline.com"}]
    if expires is not None:
        out.append({"name": "BbRouter", "value": bbrouter(expires), "domain": domain})
    return out


# --- finding a browser -----------------------------------------------------------------------

def test_mac_prefers_chrome_then_edge(monkeypatch):
    monkeypatch.setattr(ba.sys, "platform", "darwin")
    have = {"/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"}
    monkeypatch.setattr(ba, "_is_file", lambda p: p in have)
    assert ba.find_browser() == ("Google Chrome", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    have.discard("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    assert ba.find_browser()[0] == "Microsoft Edge"


def test_mac_finds_browser_in_home_applications(monkeypatch):
    monkeypatch.setattr(ba.sys, "platform", "darwin")
    want = str(Path.home() / "Applications") + "/Brave Browser.app/Contents/MacOS/Brave Browser"
    monkeypatch.setattr(ba, "_is_file", lambda p: p == want)
    assert ba.find_browser() == ("Brave", want)


def test_windows_paths_program_files_x86_and_localappdata(monkeypatch):
    monkeypatch.setattr(ba.sys, "platform", "win32")
    monkeypatch.setenv("ProgramFiles", r"C:\Program Files")
    monkeypatch.setenv("ProgramFiles(x86)", r"C:\Program Files (x86)")
    monkeypatch.setenv("LOCALAPPDATA", r"C:\Users\s\AppData\Local")
    paths = [p for _n, p in ba.browser_candidates()]
    assert r"C:\Program Files\Google\Chrome\Application\chrome.exe" in paths
    assert r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" in paths
    assert r"C:\Users\s\AppData\Local\Google\Chrome\Application\chrome.exe" in paths
    assert r"C:\Users\s\AppData\Local\BraveSoftware\Brave-Browser\Application\brave.exe" in paths

    # Chrome installed per-user only; Edge where Windows always puts it.
    have = {r"C:\Users\s\AppData\Local\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"}
    monkeypatch.setattr(ba, "_is_file", lambda p: p in have)
    assert ba.find_browser() == ("Google Chrome", r"C:\Users\s\AppData\Local\Google\Chrome\Application\chrome.exe")
    have.discard(r"C:\Users\s\AppData\Local\Google\Chrome\Application\chrome.exe")
    assert ba.find_browser() == ("Microsoft Edge", r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")


def test_windows_defaults_when_env_missing(monkeypatch):
    monkeypatch.setattr(ba.sys, "platform", "win32")
    for var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        monkeypatch.delenv(var, raising=False)
    paths = [p for _n, p in ba.browser_candidates()]
    assert r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" in paths
    assert not any(p.startswith("Google") for p in paths), "an empty LOCALAPPDATA is skipped"


def test_no_browser_and_override(monkeypatch):
    monkeypatch.setattr(ba.sys, "platform", "darwin")
    monkeypatch.setattr(ba, "_is_file", lambda p: p == "/opt/mybrowser")
    assert ba.find_browser() is None
    monkeypatch.setenv("GRADEBOOK_BROWSER", "/opt/mybrowser")
    assert ba.find_browser() == ("custom", "/opt/mybrowser")


def test_app_home_per_platform(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("GRADEBOOK_HOME")
    monkeypatch.setattr(ba.sys, "platform", "darwin")
    assert ba.app_home() == Path.home() / "Library/Application Support/Duely"
    monkeypatch.setattr(ba.sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", "/fake/Local")
    assert ba.app_home() == Path("/fake/Local/Duely")
    monkeypatch.setenv("GRADEBOOK_HOME", "/elsewhere")
    assert ba.profile_dir() == Path("/elsewhere/browser-profile")


def test_command_uses_own_profile_and_nothing_evasive(monkeypatch, tmp_path):
    monkeypatch.setattr(ba.sys, "platform", "win32")
    cmd = ba.browser_command(r"C:\x\msedge.exe", tmp_path / "p", visible=True)
    assert cmd[0] == r"C:\x\msedge.exe" and cmd[-1] == f"--app={ba.SSO_URL}"
    plain = ba.browser_command(r"C:\x\msedge.exe", tmp_path / "p", visible=True, debug=False)
    assert not any("remote-debugging" in a for a in plain), "the student's window is a plain browser"
    assert f"--user-data-dir={tmp_path / 'p'}" in cmd and "--remote-debugging-port=0" in cmd
    assert "--no-first-run" in cmd and "--no-default-browser-check" in cmd
    flat = " ".join(cmd).lower()
    for bad in ("headless", "user-agent", "disable-web-security", "automation", "no-sandbox"):
        assert bad not in flat
    monkeypatch.setattr(ba.sys, "platform", "darwin")
    exe = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    assert ba.browser_command(exe, tmp_path, visible=True)[0] == exe
    bg = ba.browser_command(exe, tmp_path, visible=False)
    assert bg[:6] == ["open", "-j", "-g", "-n", "-a", "/Applications/Google Chrome.app"] and bg[6] == "--args"


# --- the session cookie ----------------------------------------------------------------------

def test_bbrouter_expiry_parsing():
    assert ba.bbrouter_expires("expires:1795918562,id:x,timeout:10800") == 1795918562
    assert ba.bbrouter_expires("id:x, expires:42 ,timeout:1") == 42
    for junk in ("", "id:x", "expires:soon", "expires:", "expires:-5", None):
        assert ba.bbrouter_expires(junk) == 0.0


def test_header_only_for_live_learn_cookies():
    now = 1_800_000_000
    assert ba.learn_cookie_header(cookies(None), now=now) is None, "no BbRouter: not signed in"
    assert ba.learn_cookie_header(cookies(now + 60), now=now) is None, "about to expire"
    assert ba.learn_cookie_header(cookies(now - 1), now=now) is None
    assert ba.learn_cookie_header(cookies(now + 3600, domain="evil.example"), now=now) is None
    header = ba.learn_cookie_header(cookies(now + 3600, domain=".learn.uark.edu"), now=now)
    assert header and "BbRouter=" in header and "JSESSIONID=j" in header
    assert "ESTSAUTHPERSISTENT" not in header, "identity-provider cookies are never used"


# --- waiting for the sign-in -----------------------------------------------------------------

class FakeCDP:
    """Answers Storage.getCookies from a script of cookie lists, one per poll."""
    def __init__(self, script):
        self.script, self.calls = list(script), []

    def call(self, method, params=None):
        self.calls.append(method)
        if method == "Browser.close":
            return {}
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(step, Exception):
            raise step
        return {"cookies": step}

    def close(self):
        self.calls.append("<closed>")


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_wait_returns_once_signed_in():
    later = int(time.time()) + 10800
    cdp = FakeCDP([cookies(None), cookies(None), cookies(later)])
    clk = Clock()
    header = ba.wait_until_signed_in(cdp, timeout=60, poll_s=2, clock=clk, sleep=clk.sleep)
    assert header and f"expires:{later}" in header
    assert cdp.calls == ["Storage.getCookies"] * 3 and clk.t == 4


def test_wait_gives_up_at_the_deadline():
    cdp = FakeCDP([cookies(None)])
    clk = Clock()
    assert ba.wait_until_signed_in(cdp, timeout=10, poll_s=2, clock=clk, sleep=clk.sleep) is None
    assert clk.t <= 10 and len(cdp.calls) >= 5


def test_wait_stops_if_the_window_is_closed():
    cdp = FakeCDP([cookies(None), ba.CDPError("gone")])
    clk = Clock()
    assert ba.wait_until_signed_in(cdp, timeout=60, poll_s=2, clock=clk, sleep=clk.sleep) is None
    assert len(cdp.calls) == 2


def test_devtools_port_file(tmp_path):
    clk = Clock()
    assert ba.read_devtools_port(tmp_path, timeout=1, clock=clk, sleep=clk.sleep) is None
    (tmp_path / "DevToolsActivePort").write_text("51234\n/devtools/browser/abc-123\n")
    assert ba.read_devtools_port(tmp_path, timeout=1) == (51234, "/devtools/browser/abc-123")


class FakeProc:
    def __init__(self):
        self.waited, self.terminated = 0, False

    def wait(self, timeout=None):
        self.waited += 1
        return 0

    def terminate(self):
        self.terminated = True


def _fake_launch(monkeypatch, tmp_path, cdp, platform="win32"):
    monkeypatch.setattr(ba.sys, "platform", platform)
    monkeypatch.setattr(ba, "find_browser", lambda: ("Microsoft Edge", r"C:\x\msedge.exe"))
    launched, proc = [], FakeProc()
    monkeypatch.setattr(ba, "_launch", lambda cmd, visible: launched.append((cmd, visible)) or proc)
    monkeypatch.setattr(ba, "read_devtools_port", lambda profile, timeout: (9222, "/devtools/browser/x"))
    monkeypatch.setattr(ba, "CDP", lambda port, path: cdp)
    def fake_wait(c, timeout, check=None):
        h = ba.learn_cookie_header(c.call("Storage.getCookies")["cookies"])
        return h if h and (check is None or check(h)) else None
    monkeypatch.setattr(ba, "wait_until_signed_in", fake_wait)
    monkeypatch.setattr(ba, "human_sign_in", lambda exe, profile, timeout: True)
    return launched, proc


def test_sign_in_returns_header_and_closes_only_its_browser(monkeypatch, tmp_path):
    later = int(time.time()) + 10800
    cdp = FakeCDP([cookies(later)])
    launched, proc = _fake_launch(monkeypatch, tmp_path, cdp)
    (ba.profile_dir()).mkdir(parents=True)
    (ba.profile_dir() / "DevToolsActivePort").write_text("1\n/old\n")
    assert not ba.has_signed_in_before()
    header = ba.sign_in(visible=True)
    assert header and "BbRouter=" in header
    assert not (ba.profile_dir() / "DevToolsActivePort").exists(), "a stale port file is removed first"
    assert launched[0][0][0] == r"C:\x\msedge.exe"
    assert cdp.calls[-2:] == ["Browser.close", "<closed>"] and proc.waited == 1
    assert ba.has_signed_in_before()
    marker = (ba.app_home() / "last-sign-in").read_text()
    assert "BbRouter" not in marker and "j" not in marker, "no cookie is written to disk"
    assert ba.cookie_header(launch=False) == header, "kept in memory for this process"


def test_sign_in_timeout_still_closes_browser(monkeypatch, tmp_path):
    cdp = FakeCDP([cookies(None)])
    _launched, proc = _fake_launch(monkeypatch, tmp_path, cdp)
    assert ba.sign_in(visible=False) is None
    assert "Browser.close" in cdp.calls and proc.waited == 1
    assert not ba.has_signed_in_before()


def test_cookie_header_launch_visible_first_then_background_and_cooldown(monkeypatch):
    later = int(time.time()) + 10800
    calls = []
    monkeypatch.setattr(ba, "sign_in", lambda visible=True, timeout=None: calls.append(visible))
    assert ba.cookie_header() is None and calls == [True], "first time: a window to sign in"
    ba._marker().parent.mkdir(parents=True, exist_ok=True)
    ba._marker().write_text("1")
    ba._last_attempt = time.time()
    assert ba.cookie_header() is None and calls == [True], "no relaunch inside the cooldown"
    ba._last_attempt = 0.0
    ba.cookie_header()
    assert calls == [True, False], "after that, in the background"
    ba._CACHED = f"BbRouter={bbrouter(later)}"
    assert ba.cookie_header() == ba._CACHED and len(calls) == 2
    ba._last_attempt = time.time()
    assert ba.cookie_header(fresh=True) is None, "fresh drops the cache, cooldown still applies"


def test_no_cookie_values_printed(monkeypatch, tmp_path, capsys):
    later = int(time.time()) + 10800
    _fake_launch(monkeypatch, tmp_path, FakeCDP([cookies(later)]))
    ba.sign_in()
    out = capsys.readouterr()
    assert "abc" not in out.out + out.err and "expires" not in out.out + out.err


# --- the real WebSocket client against a fake browser endpoint -------------------------------

def _serve_once(reply_size: int):
    """A one-shot DevTools endpoint on 127.0.0.1: handshake, one event, then the answer."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    seen = {}

    def run():
        conn, _ = srv.accept()
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += conn.recv(4096)
        key = [ln.split(":", 1)[1].strip() for ln in buf.decode().split("\r\n")
               if ln.lower().startswith("sec-websocket-key")][0]
        acc = base64.b64encode(hashlib.sha1((key + ba.CDP._GUID).encode()).digest()).decode()
        conn.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                      f"Connection: Upgrade\r\nSec-WebSocket-Accept: {acc}\r\n\r\n").encode())
        b0, b1 = conn.recv(2, socket.MSG_WAITALL)
        assert b1 & 0x80, "client frames must be masked"
        n = b1 & 0x7F
        if n == 126:
            n = struct.unpack("!H", conn.recv(2, socket.MSG_WAITALL))[0]
        mask = conn.recv(4, socket.MSG_WAITALL)
        data = bytes(b ^ mask[i % 4] for i, b in enumerate(conn.recv(n, socket.MSG_WAITALL)))
        seen["req"] = json.loads(data)

        def frame(payload: bytes, op=0x1):
            n = len(payload)
            head = bytes([0x80 | op]) + (bytes([n]) if n < 126 else bytes([126]) + struct.pack("!H", n))
            return head + payload
        conn.sendall(frame(b"ping", op=0x9))
        conn.sendall(frame(json.dumps({"method": "Target.someEvent", "params": {}}).encode()))
        body = json.dumps({"id": seen["req"]["id"], "result": {
            "cookies": [{"name": "pad", "value": "x" * reply_size, "domain": "learn.uark.edu"}]}}).encode()
        conn.sendall(frame(body))
        conn.recv(64)        # the pong
        conn.close()
        srv.close()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return srv.getsockname()[1], seen, t


def test_websocket_client_round_trip():
    port, seen, t = _serve_once(reply_size=2000)     # > 125 bytes: 16-bit length frames
    cdp = ba.CDP(port, "/devtools/browser/abc")
    result = cdp.call("Storage.getCookies")
    cdp.close()
    t.join(5)
    assert seen["req"]["method"] == "Storage.getCookies"
    assert len(result["cookies"][0]["value"]) == 2000


# --- mode switching ---------------------------------------------------------------------------

def test_default_mode_uses_chrome_and_never_loads_browser_auth(monkeypatch):
    assert ug.auth_mode() == "chrome"
    monkeypatch.setattr(ug, "blackboard_cookies", lambda: f"BbRouter={bbrouter(int(time.time()) + 3600)}")
    monkeypatch.setattr(ba, "cookie_header", lambda **k: pytest.fail("profile mode used by default"))
    assert ug.session().alive()


def test_profile_mode_never_touches_personal_chrome(monkeypatch):
    monkeypatch.setenv("GRADEBOOK_AUTH", "profile")
    assert ug.auth_mode() == "profile"
    banned = lambda *a, **k: pytest.fail("profile mode touched the personal Chrome cookie store")
    monkeypatch.setattr(ug, "blackboard_cookies", banned)
    monkeypatch.setattr(ug, "_safe_storage_key", banned)
    monkeypatch.setattr(ug, "_decrypt", banned)
    monkeypatch.setattr(ug.sqlite3, "connect", banned)
    monkeypatch.setattr(ug.subprocess, "run", banned)        # the Keychain `security` call
    monkeypatch.setattr(ug, "CHROME_DIR", Path("/nonexistent/should-not-be-read"))
    later = int(time.time()) + 3600
    monkeypatch.setattr(ba, "cookie_header", lambda **k: f"BbRouter={bbrouter(later)}; JSESSIONID=j")
    bb = ug.session()
    assert bb.alive() and bb.jar["JSESSIONID"] == "j"


def test_profile_mode_signed_out_reads_as_signed_out(monkeypatch):
    monkeypatch.setenv("GRADEBOOK_AUTH", "Profile")
    monkeypatch.setattr(ba, "cookie_header", lambda **k: None)
    with pytest.raises(SystemExit) as err:
        ug.session()
    assert "signed out" in str(err.value.code)


def test_silent_login_profile_mode_uses_browser_auth_not_open(monkeypatch):
    monkeypatch.setenv("GRADEBOOK_AUTH", "profile")
    monkeypatch.setattr(ds, "_chrome_tabs", lambda: pytest.fail("osascript used in profile mode"))
    monkeypatch.setattr(ds.subprocess, "Popen", lambda *a, **k: pytest.fail("`open` used in profile mode"))
    later = int(time.time()) + 3600
    asked = []
    monkeypatch.setattr(ba, "has_signed_in_before", lambda: True)
    monkeypatch.setattr(ba, "sign_in", lambda visible=True, timeout=None: asked.append(visible) or f"BbRouter={bbrouter(later)}")
    monkeypatch.setattr(ds.ug, "session", lambda force_new=False: type("S", (), {"alive": lambda self, margin_s=0: True})())
    ds._last_silent = 0.0
    assert ds.silent_login() is True and asked == [False], "background only, never a visible window"
    assert ds.silent_login() is False and len(asked) == 1, "cooldown still applies"
    ds._last_silent = 0.0
    monkeypatch.setattr(ba, "sign_in", lambda **k: None)
    assert ds.silent_login() is False


def test_silent_login_never_opens_a_window_before_the_first_sign_in(monkeypatch):
    """Regression 2026-11-28: a background refresh popped the sign-in window by itself and
    held the server's lock for 5 minutes, so the Log in button seemed to do nothing."""
    monkeypatch.setenv("GRADEBOOK_AUTH", "profile")
    monkeypatch.setattr(ba, "has_signed_in_before", lambda: False)
    monkeypatch.setattr(ba, "sign_in", lambda **k: pytest.fail("silent login opened a browser"))
    ds._last_silent = 0.0
    assert ds.silent_login() is False


def test_a_data_fetch_never_launches_a_browser(monkeypatch):
    monkeypatch.setenv("GRADEBOOK_AUTH", "profile")
    asked = []
    monkeypatch.setattr(ba, "cookie_header", lambda **k: asked.append(k) or None)
    with pytest.raises(SystemExit):
        ug.profile_cookies()
    assert asked == [{"launch": False}]


@pytest.fixture(autouse=True)
def _blackboard_says_yes(monkeypatch):
    """Sign-in confirmation calls Blackboard; tests stand in for its answer."""
    import browser_auth as _ba
    monkeypatch.setattr(_ba, "confirmed", lambda header: True)


def test_sign_in_that_blackboard_does_not_recognise_is_rejected(monkeypatch, tmp_path):
    """A BbRouter cookie alone isn't proof: if "who am I?" fails, there is no session."""
    import browser_auth as _ba
    monkeypatch.setattr(_ba, "confirmed", lambda header: False)
    monkeypatch.setattr(_ba, "find_browser", lambda: ("Chrome", "/x/chrome"))
    monkeypatch.setattr(_ba, "profile_dir", lambda: tmp_path / "p")
    monkeypatch.setattr(_ba, "app_home", lambda: tmp_path)
    monkeypatch.setattr(_ba, "_launch", lambda cmd, visible: object())
    monkeypatch.setattr(_ba, "read_devtools_port", lambda *a, **k: (9222, "/devtools/browser/x"))
    monkeypatch.setattr(_ba, "CDP", lambda *a: type("C", (), {"call": lambda self, *a: {}, "close": lambda self: None})())
    def fake_wait(cdp, timeout, check=None):      # the visitor cookie never gets confirmed
        h = "BbRouter=expires:9999999999,id:x"
        return h if check is None or check(h) else None
    monkeypatch.setattr(_ba, "wait_until_signed_in", fake_wait)
    monkeypatch.setattr(_ba, "_close_browser", lambda *a: None)
    assert _ba.sign_in(visible=False) is None
    assert not (tmp_path / _ba._marker().name).exists(), "an unconfirmed sign-in must not be remembered"


def test_the_window_stays_open_until_blackboard_knows_the_student():
    """Regression 2026-11-28: the login page's visitor BbRouter closed the window at once."""
    import browser_auth as ba
    future = int(time.time()) + 3 * 3600
    jar = [{"domain": "learn.uark.edu", "name": "BbRouter", "value": f"expires:{future},id:visitor"}]

    class FakeCDP:
        calls = 0
        def call(self, method, params=None):
            FakeCDP.calls += 1
            if FakeCDP.calls == 4:         # the student finishes signing in: a new session
                jar[0] = {"domain": "learn.uark.edu", "name": "BbRouter", "value": f"expires:{future},id:student"}
            return {"cookies": list(jar)}

    t = [0.0]
    def clock(): return t[0]
    def sleep(s): t[0] += s
    seen = []
    def check(h):
        seen.append(h)
        return "student" in h
    header = ba.wait_until_signed_in(FakeCDP(), timeout=300, poll_s=2, clock=clock, sleep=sleep,
                                     check=check, check_every_s=5)
    assert header and "student" in header
    assert any("visitor" in h for h in seen)          # the visitor cookie was seen and rejected
    assert FakeCDP.calls == 4                          # it kept polling instead of giving up


def _history(profile, urls_at):
    """A minimal Chrome History file: (url, unix time) rows."""
    import sqlite3
    (profile / "Default").mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(profile / "Default" / "History")
    db.execute("CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, last_visit_time INTEGER)")
    for url, at in urls_at:
        db.execute("INSERT INTO urls (url, last_visit_time) VALUES (?, ?)",
                   (url, int((at + ba._CHROME_EPOCH_S) * 1_000_000)))
    db.commit(); db.close()


def test_reached_blackboard_reads_only_new_visits(tmp_path):
    now = time.time()
    _history(tmp_path, [("https://learn.uark.edu/ultra/course", now - 3600),
                        ("https://learn.uark.edu/", now + 5)])
    assert not ba.reached_blackboard(tmp_path, now), "an old visit or the front page is not a sign-in"
    _history(tmp_path / "b", [("https://learn.uark.edu/ultra/stream", now + 5)])
    assert ba.reached_blackboard(tmp_path / "b", now)
    assert not ba.reached_blackboard(tmp_path / "missing", now)


class _Proc:
    def __init__(self): self.alive, self.terminated = True, False
    def poll(self): return None if self.alive else 0
    def terminate(self): self.terminated, self.alive = True, False
    def wait(self, timeout=None): return 0
    def kill(self): self.alive = False
    pid = 1


def test_human_sign_in_closes_the_window_once_blackboard_opens(monkeypatch, tmp_path):
    proc, t = _Proc(), [0.0]
    monkeypatch.setattr(ba, "_start_plain_browser", lambda exe, profile: ba._Window(proc=proc))
    visits = iter([False, False, True])
    monkeypatch.setattr(ba, "reached_blackboard", lambda profile, since: next(visits))
    monkeypatch.setattr(ba.sys, "platform", "linux")
    ok = ba.human_sign_in("/x/chrome", tmp_path, timeout=60, clock=lambda: t[0],
                          sleep=lambda s: t.__setitem__(0, t[0] + s))
    assert ok and proc.terminated, "closed for the student after Blackboard opened"


def test_human_sign_in_window_closed_early_is_not_a_sign_in(monkeypatch, tmp_path):
    proc, t = _Proc(), [0.0]
    monkeypatch.setattr(ba, "_start_plain_browser", lambda exe, profile: ba._Window(proc=proc))
    monkeypatch.setattr(ba, "reached_blackboard", lambda profile, since: False)
    def sleep(s):
        t[0] += s; proc.alive = False            # the student closes the window
    assert ba.human_sign_in("/x/chrome", tmp_path, timeout=60, clock=lambda: t[0], sleep=sleep) is False


def test_mac_sign_in_window_is_its_own_app_not_a_child(monkeypatch, tmp_path):
    """Regression 2026-11-28: as Duely's child, Chrome's updater triggered macOS "App
    Management" for Duely and Touch ID / passkeys failed. It must go through `open`."""
    monkeypatch.setattr(ba.sys, "platform", "darwin")
    ran = []
    monkeypatch.setattr(ba.subprocess, "run", lambda cmd, **k: ran.append(cmd))
    monkeypatch.setattr(ba, "_launch", lambda *a, **k: pytest.fail("started as a child process"))
    monkeypatch.setattr(ba, "profile_browser_pid", lambda profile: 4242)
    exe = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    win = ba._start_plain_browser(exe, tmp_path / "p")
    assert win.pid == 4242 and win.proc is None
    cmd = ran[0]
    assert cmd[:4] == ["open", "-n", "-a", "/Applications/Google Chrome.app"] and cmd[4] == "--args"
    assert f"--user-data-dir={tmp_path / 'p'}" in cmd
    assert not any("remote-debugging" in a for a in cmd), "no DevTools while a person signs in"
    assert cmd[-1] == f"--app={ba.START_URL}", "the student starts on Blackboard's front page"
    assert not any(x.startswith(("--disable-features", "--disable-sync")) for x in cmd), \
        "stock Chrome: phone passkeys need its nearby-device features"


def test_windows_sign_in_window_is_a_normal_process(monkeypatch, tmp_path):
    monkeypatch.setattr(ba.sys, "platform", "win32")
    proc = _Proc()
    monkeypatch.setattr(ba, "_launch", lambda cmd, visible: proc)
    win = ba._start_plain_browser(r"C:\x\msedge.exe", tmp_path / "p")
    assert win.proc is proc


def test_profile_browser_pid_finds_the_main_process_only(monkeypatch, tmp_path):
    prof = tmp_path / "browser profile"
    ps = (f"  10 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --user-data-dir=/other\n"
          f"  11 /x/Helper --type=renderer --user-data-dir={prof}\n"
          f"  12 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --user-data-dir={prof} --app=x\n")
    monkeypatch.setattr(ba.subprocess, "run", lambda *a, **k: type("R", (), {"stdout": ps})())
    assert ba.profile_browser_pid(prof) == 12


# --- one click: close Chrome, sign in, reopen (macOS) ----------------------------------------

def test_only_the_students_own_chrome_counts(monkeypatch):
    exe = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    ps = (f"  10 {exe}\n"
          f"  11 {exe} --restore-last-session\n"
          f"  12 /Applications/Google Chrome.app/Contents/Frameworks/x/Helper --type=renderer\n"
          f"  13 {exe} --user-data-dir=/Users/x/Library/Application Support/Duely/browser-profile --app=x\n"
          f"  14 /Applications/Safari.app/Contents/MacOS/Safari\n")
    monkeypatch.setattr(ba.subprocess, "run", lambda *a, **k: type("R", (), {"stdout": ps})())
    assert ba.user_browser_pids(exe) == [10, 11]


def test_close_sign_in_reopen_always_reopens(monkeypatch):
    monkeypatch.setattr(ba.sys, "platform", "darwin")
    exe = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    monkeypatch.setattr(ba, "find_browser", lambda: ("Google Chrome", exe))
    monkeypatch.setattr(ba, "user_browser_pids", lambda e: [10])
    steps = []
    monkeypatch.setattr(ba, "_close_user_browser", lambda e: steps.append("close") or True)
    monkeypatch.setattr(ba, "_wait_for_duely_browsers_gone", lambda: steps.append("wait"))
    monkeypatch.setattr(ba, "open_profiles", lambda name: ["Default", "Profile 7"])
    reopened = []
    monkeypatch.setattr(ba, "_reopen_user_browser",
                        lambda e, profiles=None, new_instance=False: steps.append("reopen-now" if new_instance else "reopen") or reopened.append(profiles))

    def ok_sign_in(visible=True, timeout=None, after_human=None):
        steps.append("signed in"); after_human(); steps.append("session saved"); return "BbRouter=x"
    monkeypatch.setattr(ba, "sign_in_once", ok_sign_in)
    assert ba.sign_in_with_browser_closed() == "BbRouter=x"
    assert steps == ["close", "signed in", "reopen-now", "session saved"], "Chrome comes back the moment you're in"
    assert reopened == [["Default", "Profile 7"]], "the profiles that were open come back"
    steps.clear()
    monkeypatch.setattr(ba, "sign_in_once", lambda visible=True, timeout=None, after_human=None: steps.append("sign in") or None)
    assert ba.sign_in_with_browser_closed() is None and steps[-2:] == ["wait", "reopen"], "reopened even when sign-in fails"


def test_chrome_that_wont_quit_is_never_forced(monkeypatch):
    monkeypatch.setattr(ba.sys, "platform", "darwin")
    monkeypatch.setattr(ba, "find_browser", lambda: ("Google Chrome", "/x/Google Chrome"))
    monkeypatch.setattr(ba, "user_browser_pids", lambda e: [10])
    monkeypatch.setattr(ba, "_close_user_browser", lambda e: False)
    monkeypatch.setattr(ba, "sign_in_once", lambda **k: pytest.fail("signed in with Chrome still open"))
    with pytest.raises(ba.BrowserStayedOpen):
        ba.sign_in_with_browser_closed()


def test_windows_and_closed_chrome_skip_the_close_step(monkeypatch):
    monkeypatch.setattr(ba, "_close_user_browser", lambda e: pytest.fail("closed a browser it shouldn't"))
    monkeypatch.setattr(ba, "sign_in_once", lambda visible=True, timeout=None, after_human=None: "ok")
    monkeypatch.setattr(ba, "find_browser", lambda: ("Microsoft Edge", r"C:\x\msedge.exe"))
    monkeypatch.setattr(ba.sys, "platform", "win32")
    assert ba.sign_in_with_browser_closed() == "ok"
    monkeypatch.setattr(ba.sys, "platform", "darwin")
    monkeypatch.setattr(ba, "user_browser_pids", lambda e: [])
    assert ba.sign_in_with_browser_closed() == "ok"


def test_open_profiles_never_reopens_a_duely_profile(monkeypatch, tmp_path):
    import json as _json
    monkeypatch.setattr(ba.Path, "home", lambda: tmp_path)
    ls = tmp_path / "Library/Application Support/Google/Chrome/Local State"
    ls.parent.mkdir(parents=True)
    ls.write_text(_json.dumps({"profile": {"last_active_profiles": ["Duely", "Default", "Gone"],
                                           "info_cache": {"Default": {}, "Duely": {}}}}))
    assert ba.open_profiles("Google Chrome") == ["Default"]
    ls.write_text(_json.dumps({"profile": {"last_used": "Profile 3", "info_cache": {"Profile 3": {}}}}))
    assert ba.open_profiles("Google Chrome") == ["Profile 3"]
    assert ba.open_profiles("Safari") == []


def test_session_file_shows_arrival_quickly(tmp_path):
    now = time.time()
    stamp = lambda t: int((t + ba._CHROME_EPOCH_S) * 1_000_000)   # Chrome names files by time
    s = tmp_path / "Default" / "Sessions"
    s.mkdir(parents=True)
    (s / f"Session_{stamp(now)}").write_bytes(b"...https://learn.uark.edu/auth-saml/...")
    assert not ba._session_shows_blackboard(tmp_path, now - 5)
    # the closed-tabs list and an older launch's file can name Blackboard from before: ignored
    (s / f"Tabs_{stamp(now)}").write_bytes(b"...https://learn.uark.edu/ultra/stream...")
    (s / f"Session_{stamp(now - 3600)}").write_bytes(b"...https://learn.uark.edu/ultra/stream...")
    assert not ba._session_shows_blackboard(tmp_path, now - 5)
    # this launch's tabs (Chrome writes them as Session_ or Apps_)
    (s / f"Apps_{stamp(now + 1)}").write_bytes(b"...https://learn.uark.edu/ultra/stream...")
    assert ba._session_shows_blackboard(tmp_path, now - 5)
    assert not ba._session_shows_blackboard(tmp_path, now + 60), "only files this launch created count"
    (s / "Session_garbage").write_bytes(b"learn.uark.edu/ultra")
    assert not ba._session_shows_blackboard(tmp_path, now + 60)

_REAL_POPEN = __import__("subprocess").Popen      # saved at import, before _clean blocks it


def test_non_mac_sign_in_closes_soon_after_arrival(tmp_path, monkeypatch):
    """Windows/Linux path end to end, with a stand-in browser: a child process (not
    `open`), arrival seen in the tab file it writes, the done page handed to the running
    copy, then a polite close. Must finish within ~3 s of arrival, not History's ~11 s."""
    import stat, subprocess as sp
    fake = tmp_path / "fake-browser"
    fake.write_text(f"""#!{sys.executable}
import os, sys, time, signal
prof = next(a.split("=", 1)[1] for a in sys.argv if a.startswith("--user-data-dir="))
run = os.path.join(prof, "running")
if os.path.exists(run):           # a second launch on a profile in use hands over and exits
    open(os.path.join(prof, "done-page"), "w").write(sys.argv[-1]); sys.exit(0)
open(run, "w").close()
signal.signal(signal.SIGTERM, lambda *a: (os.remove(run), sys.exit(0)))
time.sleep(0.6)                   # the student signs in...
s = os.path.join(prof, "Default", "Sessions"); os.makedirs(s, exist_ok=True)
born = int((time.time() + {ba._CHROME_EPOCH_S}) * 1_000_000)
open(os.path.join(s, f"Apps_{{born}}"), "wb").write(b"..https://learn.uark.edu/ultra/institution-page..")
time.sleep(60)
""")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setattr(ba, "_mac_bundle", lambda exe: None)       # the Windows/Linux launch path
    monkeypatch.setattr(ba.subprocess, "Popen", lambda cmd, **k: _REAL_POPEN(cmd, **k) if cmd[0] == str(fake)
                        else pytest.fail(f"unexpected process: {cmd[0]}"))
    monkeypatch.setattr(ba, "DONE_URL", "http://127.0.0.1:1/signed-in")
    t = time.monotonic()
    assert ba.human_sign_in(str(fake), tmp_path, timeout=20)
    took = time.monotonic() - t
    assert took < 4.5, f"closed {took:.1f}s after start (arrival at ~0.6s)"
    assert (tmp_path / "done-page").read_text().endswith("/signed-in")
    assert not (tmp_path / "running").exists(), "the window was closed politely (SIGTERM)"



def test_background_browser_starts_without_a_window_and_opens_minimized():
    cmd = ba.browser_command("/x/chrome", Path("/p"), visible=False)
    assert "--no-startup-window" in cmd and not any(c.startswith("--app=") for c in cmd)
    assert any(c.startswith("--app=") for c in ba.browser_command("/x/chrome", Path("/p"), visible=True, debug=False))
    calls = []
    class C:
        def call(self, method, params=None):
            calls.append(params)
            if "windowState" in params and len(calls) == 1 and C.old:
                raise ba.CDPError("unknown parameter")        # an older browser
            return {}
    C.old = False
    ba._open_minimized(C(), "https://x/")
    assert calls == [{"url": "https://x/", "newWindow": True, "background": True, "windowState": "minimized"}]
    calls.clear(); C.old = True
    ba._open_minimized(C(), "https://x/")
    assert calls[-1] == {"url": "https://x/", "newWindow": True, "background": True}


def test_saved_session_is_private_reused_and_dropped(monkeypatch):
    import os, stat
    live = f"BbRouter=expires:{int(time.time()) + 3600},id:abc; JSESSIONID=1"
    dead = f"BbRouter=expires:{int(time.time()) - 60},id:abc"
    ba.remember(live)
    f = ba._session_file()
    assert stat.S_IMODE(os.stat(f).st_mode) == 0o600, "only this user can read it"
    monkeypatch.setattr(ba, "sign_in", lambda **k: pytest.fail("must not open a browser"))
    assert ba.cookie_header(launch=True) == live, "a new run reuses the saved session"
    ba._CACHED = None
    ba.remember(dead)
    assert ba._recall() is None and not f.exists(), "an expired one is deleted"
    ba.remember(live)
    ba._CACHED = None
    monkeypatch.setattr(ba, "_last_attempt", time.time())        # no new attempt allowed
    assert ba.cookie_header(launch=True, fresh=True) is None and not f.exists(), "sign-out deletes it"
