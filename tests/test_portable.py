"""Portability and updater tests. No fixture, no network, no real install: everything runs in
tmp_path with a throwaway Ed25519 key. Windows branches are exercised by faking
sys.platform / env / msvcrt on this Mac, so they check the logic, not the real Win32 calls.
Run:  uv run --with pytest --with freezegun --with pycryptodome pytest -q tests
"""
from __future__ import annotations

import hashlib
import http.server
import io
import json
import os
import subprocess
import sys
import time
import threading
import types
import zipfile
from datetime import date
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import platform_utils as pu  # noqa: E402
import syllabus_audit as sa  # noqa: E402
import updater as up  # noqa: E402


# ---------------------------------------------------------------- platform_utils
def test_paths_on_windows_use_localappdata(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("GRADEBOOK_HOME", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    assert pu.app_home() == tmp_path / "Local" / "Duely"
    assert pu.data_dir() == tmp_path / "Local" / "Duely" / "data"
    assert pu.cache_dir() == tmp_path / "Local" / "Duely" / "cache"


def test_paths_on_macos_keep_the_existing_data(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("GRADEBOOK_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    home = Path.home()
    assert pu.app_home() == home / "Library" / "Application Support" / "Duely"
    assert pu.data_dir() == home / ".local" / "share" / "uark-grades"     # where grades.db already is
    assert pu.cache_dir() == home / ".cache" / "uark-grades"


def test_paths_on_linux(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("GRADEBOOK_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert pu.app_home() == tmp_path / ".local" / "share" / "duely"


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_renamed_from_gradebook_old_folder_is_used_then_moved_once(monkeypatch, tmp_path, platform):
    """Renamed 2026-11-28: an install under the old name keeps working, then moves once."""
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.delenv("GRADEBOOK_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    old = pu.legacy_home()
    (old / "versions").mkdir(parents=True)
    (old / "current.txt").write_text("1.1.0\n")
    assert pu.app_home() == old, "until it moves, the old install is found where it is"
    assert pu.migrate_legacy_home() is True
    new = pu.app_home()
    assert new.name == "Duely" and (new / "current.txt").read_text() == "1.1.0\n" and not old.exists()
    assert pu.migrate_legacy_home() is False, "only once"
    old.mkdir()                                     # a stray old folder never overwrites the new one
    assert pu.migrate_legacy_home() is False and pu.app_home() == new


@pytest.mark.parametrize("platform", ["darwin", "win32", "linux"])
def test_gradebook_home_overrides_everything(monkeypatch, tmp_path, platform):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setenv("GRADEBOOK_HOME", str(tmp_path))
    assert (pu.app_home(), pu.data_dir(), pu.cache_dir()) == (tmp_path, tmp_path / "data", tmp_path / "cache")


def test_file_lock_posix_excludes_other_processes(tmp_path):
    lock = tmp_path / "sub" / "fetch.lock"
    probe = ("import fcntl,sys\nf=open(sys.argv[1],'w')\n"
             "try:\n fcntl.flock(f, fcntl.LOCK_EX|fcntl.LOCK_NB); print('free')\n"
             "except OSError: print('held')\n")
    with pu.file_lock(lock):
        held = subprocess.run([sys.executable, "-c", probe, str(lock)], capture_output=True, text=True).stdout
    free = subprocess.run([sys.executable, "-c", probe, str(lock)], capture_output=True, text=True).stdout
    assert (held.strip(), free.strip()) == ("held", "free")


def test_file_lock_windows_locks_and_unlocks(monkeypatch, tmp_path):
    calls = []
    fake = types.SimpleNamespace(LK_LOCK=1, LK_UNLCK=0)
    tries = iter([OSError("timed out"), None])      # LK_LOCK gives up after ~10 s: keep asking

    def locking(fd, mode, n):
        calls.append((mode, n))
        if mode == fake.LK_LOCK and (err := next(tries)):
            raise err
    fake.locking = locking
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    monkeypatch.setattr(sys, "platform", "win32")
    with pu.file_lock(tmp_path / "fetch.lock"):
        assert calls == [(1, 1), (1, 1)]
    assert calls[-1] == (0, 1)


def test_rss_is_a_real_number_here():
    assert 5 < pu.process_rss_mb() < 4000


def test_rss_on_windows_uses_working_set(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(pu, "_windows_rss", lambda: 50 * 1024 * 1024)
    assert pu.process_rss_mb() == 50
    monkeypatch.setattr(pu, "_windows_rss", lambda: (_ for _ in ()).throw(OSError("no psapi")))
    assert pu.process_rss_mb() == 0.0


def test_process_running_on_windows_reads_tasklist(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    seen = {}

    def run(cmd, **kw):
        seen["cmd"] = cmd
        out = ('"chrome.exe","1234","Console","1","150,000 K"\n' if "chrome.exe" in cmd[2]
               else "INFO: No tasks are running which match the specified criteria.\n")
        return types.SimpleNamespace(stdout=out, returncode=0)
    monkeypatch.setattr(pu.subprocess, "run", run)
    assert pu.process_running("chrome.exe") is True
    assert seen["cmd"][:3] == ["tasklist", "/FI", "IMAGENAME eq chrome.exe"]
    assert pu.process_running("msedge.exe") is False


def test_process_running_on_posix():
    assert pu.process_running("no-such-process-xyz") is False


def test_restart_goes_through_run_py_and_quotes_on_windows(monkeypatch, tmp_path):
    import dashboard_server as ds
    entry = tmp_path / "My Home" / "run.py"
    entry.parent.mkdir()
    entry.write_text("")
    monkeypatch.setenv("GRADEBOOK_RUN", str(entry))
    monkeypatch.setattr(sys, "argv", ["/x/dashboard_server.py", "--port", "8788"])
    assert ds.restart_argv() == [sys.executable, str(entry), "--port", "8788"]
    monkeypatch.setattr(sys, "platform", "win32")
    assert ds.restart_argv()[1] == f'"{entry}"'          # a space in the path survives execv
    monkeypatch.delenv("GRADEBOOK_RUN")
    monkeypatch.setattr(sys, "platform", "darwin")
    assert ds.restart_argv() == [sys.executable, "/x/dashboard_server.py", "--port", "8788"]


# ---------------------------------------------------------------- syllabus readers
def test_pdf_without_pdftotext_uses_pypdf(monkeypatch, tmp_path):
    pdf = tmp_path / "syl.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    sa._text_cache.clear()
    monkeypatch.setattr(sa.shutil, "which", lambda name: None)

    class Page:
        def __init__(self, n): self.n = n
        def extract_text(self, **kw): return f"page {self.n}: Final exam December 9"
    reader = types.SimpleNamespace(pages=[Page(i) for i in range(1, 9)])
    monkeypatch.setitem(sys.modules, "pypdf", types.SimpleNamespace(PdfReader=lambda p: reader))
    text = sa.syllabus_text(tmp_path, {"file": "syl.pdf", "pages": "5-6"})
    assert "page 5" in text and "page 6" in text and "page 7" not in text and "page 4" not in text


def test_word_syllabus_without_textutil_is_reported_not_crashed(monkeypatch, tmp_path):
    (tmp_path / "syl.docx").write_bytes(b"PK fake docx")
    sa._text_cache.clear()
    monkeypatch.setattr(sa.shutil, "which", lambda name: None)
    rules = {"courses": {"bio": {"label": "Bio", "syllabus": {"file": "syl.docx"}}}}
    gaps = sa.audit(rules, {"courses": [], "due_items": []}, tmp_path, today=date(2026, 11, 27))
    assert len(gaps) == 1 and gaps[0]["kind"] == "error"
    assert "only be read on a Mac" in gaps[0]["text"] and "NOT being checked" in gaps[0]["text"]


def test_pdf_with_no_reader_at_all_is_reported(monkeypatch, tmp_path):
    (tmp_path / "syl.pdf").write_bytes(b"%PDF-1.4 fake")
    sa._text_cache.clear()
    monkeypatch.setattr(sa.shutil, "which", lambda name: None)
    monkeypatch.setitem(sys.modules, "pypdf", None)          # import pypdf -> ImportError
    with pytest.raises(sa.UnreadableSyllabus, match="no PDF reader"):
        sa.syllabus_text(tmp_path, {"file": "syl.pdf"})


def test_announcement_time_text_has_no_platform_only_strftime():
    # %-I crashes on Windows; the message must be built without it
    assert "%-" not in (SCRIPTS / "syllabus_audit.py").read_text()
    assert "%-" not in (SCRIPTS / "dashboard_data.py").read_text()


# ---------------------------------------------------------------- updater
@pytest.fixture
def key():
    from Crypto.PublicKey import ECC
    k = ECC.generate(curve="ed25519")
    return k, k.public_key().export_key(format="raw").hex()


FAKE_SERVER = """import argparse, http.server
ap = argparse.ArgumentParser(); ap.add_argument("--port", type=int); a = ap.parse_args()
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"<title>Duely</title>")
    def log_message(self, *a): pass
http.server.HTTPServer(("127.0.0.1", a.port), H).serve_forever()
"""


def make_zip(version: str, server: str = "print('hi')\n", extra: dict | None = None,
             run_py: bool = True, version_file: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("VERSION", (version_file or version) + "\n")
        z.writestr("scripts/dashboard_server.py", server)
        if run_py:
            z.writestr("scripts/run.py", (SCRIPTS / "run.py").read_text())
        for name, data in (extra or {}).items():
            z.writestr(name, data)
    return buf.getvalue()


def sign(k, version: str, data: bytes, **over) -> dict:
    from Crypto.Signature import eddsa
    m = {"app": "gradebook", "version": version, "url": f"https://example.invalid/{version}.zip",
         "sha256": hashlib.sha256(data).hexdigest(), **over}
    m["signature"] = eddsa.new(k, "rfc8032").sign(up.canonical(m)).hex()
    return m


def install(home, key, version, **zip_kw):
    data = make_zip(version, **zip_kw)
    return up.install(sign(key[0], version, data), home, key[1], zip_bytes=data, check_health=False)


def test_install_writes_pointer_files_and_run_py(tmp_path, key):
    assert install(tmp_path, key, "1.0") == "1.0"
    assert (tmp_path / "current.txt").read_text() == "1.0\n"
    assert not (tmp_path / "previous.txt").exists()
    assert (tmp_path / "run.py").read_text() == (SCRIPTS / "run.py").read_text()
    assert up.installed_version(tmp_path) == "1.0"
    assert not any(p.is_symlink() for p in tmp_path.rglob("*"))
    assert not list(tmp_path.glob(".*.tmp"))                 # temp files were renamed, not left


def test_update_rollback_and_prune(tmp_path, key):
    for v in ("1.0", "1.1", "1.2"):
        install(tmp_path, key, v)
    assert up.read_pointer(tmp_path, "current") == "1.2"
    assert up.read_pointer(tmp_path, "previous") == "1.1"
    assert sorted(p.name for p in (tmp_path / "versions").iterdir()) == ["1.1", "1.2"]   # 1.0 pruned
    assert up.rollback(tmp_path) == "1.1"
    assert (up.read_pointer(tmp_path, "current"), up.read_pointer(tmp_path, "previous")) == ("1.1", "1.2")
    assert up.rollback(tmp_path) == "1.2"                    # rollback of a rollback goes forward again


def test_rollback_with_nothing_to_go_back_to(tmp_path, key):
    install(tmp_path, key, "1.0")
    with pytest.raises(up.UpdateError, match="nothing to roll back"):
        up.rollback(tmp_path)


def test_old_or_same_version_is_refused(tmp_path, key):
    install(tmp_path, key, "2.0")
    for v in ("2.0", "1.9"):
        with pytest.raises(up.UpdateError, match="not newer"):
            install(tmp_path, key, v)


def test_forged_signature_is_refused(tmp_path, key):
    from Crypto.PublicKey import ECC
    other = ECC.generate(curve="ed25519")
    data = make_zip("1.0")
    with pytest.raises(up.UpdateError, match="signature"):
        up.install(sign(other, "1.0", data), tmp_path, key[1], zip_bytes=data, check_health=False)
    m = sign(key[0], "1.0", data)
    m["version"] = "9.0"                                     # tampered after signing
    with pytest.raises(up.UpdateError, match="signature"):
        up.install(m, tmp_path, key[1], zip_bytes=data, check_health=False)
    assert not (tmp_path / "current.txt").exists()


def test_checksum_mismatch_is_refused(tmp_path, key):
    data = make_zip("1.0")
    m = sign(key[0], "1.0", data)
    with pytest.raises(up.UpdateError, match="checksum"):
        up.install(m, tmp_path, key[1], zip_bytes=data + b"x", check_health=False)


@pytest.mark.parametrize("name", ["../evil.py", "/abs.py", "scripts/../../evil.py", "a\\..\\evil.py", "C:evil.py"])
def test_zip_slip_is_refused(tmp_path, key, name):
    with pytest.raises(up.UpdateError, match="unsafe path"):
        install(tmp_path / "home", key, "1.0", extra={name: "x"})
    assert not (tmp_path / "evil.py").exists() and not (tmp_path / "home" / "current.txt").exists()
    assert not list((tmp_path / "home" / "versions").iterdir())     # staging cleaned up


def test_symlink_in_zip_is_refused(tmp_path, key):
    buf = io.BytesIO(make_zip("1.0"))
    with zipfile.ZipFile(buf, "a") as z:
        info = zipfile.ZipInfo("scripts/link")
        info.external_attr = (0o120777 << 16)
        z.writestr(info, "/etc/passwd")
    data = buf.getvalue()
    with pytest.raises(up.UpdateError, match="symlink"):
        up.install(sign(key[0], "1.0", data), tmp_path, key[1], zip_bytes=data, check_health=False)


def test_release_without_run_py_or_with_wrong_version_is_refused(tmp_path, key):
    with pytest.raises(up.UpdateError, match="run.py"):
        install(tmp_path, key, "1.0", run_py=False)
    with pytest.raises(up.UpdateError, match="VERSION"):
        install(tmp_path, key, "1.0", version_file="1.1")
    for bad in ("1.0/../x", " 1.0", "1.0\n"):
        data = make_zip("1.0")
        with pytest.raises(up.UpdateError, match="bad version"):
            up.install(sign(key[0], bad, data), tmp_path, key[1], zip_bytes=data, check_health=False)


def test_tampered_pointer_cannot_escape_versions(tmp_path, key):
    install(tmp_path, key, "1.0")
    (tmp_path / "current.txt").write_text("../../etc\n")
    assert up.read_pointer(tmp_path, "current") is None
    assert up.installed_version(tmp_path) is None
    up._prune(tmp_path)                                      # unreadable pointer: delete nothing
    assert (tmp_path / "versions" / "1.0").is_dir()


def test_legacy_symlink_install_is_migrated(tmp_path, key):
    install(tmp_path, key, "1.0")
    (tmp_path / "current.txt").unlink()
    (tmp_path / "current").symlink_to(tmp_path / "versions" / "1.0")
    assert up.installed_version(tmp_path) == "1.0"
    install(tmp_path, key, "1.1")
    assert not (tmp_path / "current").is_symlink()
    assert up.read_pointer(tmp_path, "previous") == "1.0"


def test_health_check_switches_only_a_build_that_serves(tmp_path, key):
    good = make_zip("1.0", server=FAKE_SERVER)
    assert up.install(sign(key[0], "1.0", good), tmp_path, key[1], zip_bytes=good) == "1.0"
    bad = make_zip("1.1", server="raise SystemExit('boom on start')\n")
    with pytest.raises(up.UpdateError, match="crashed on start"):
        up.install(sign(key[0], "1.1", bad), tmp_path, key[1], zip_bytes=bad)
    assert up.installed_version(tmp_path) == "1.0"
    assert sorted(p.name for p in (tmp_path / "versions").iterdir()) == ["1.0"]


def test_apply_over_local_http(tmp_path, key, monkeypatch):
    data = make_zip("1.0")
    served = {"/1.0.zip": data}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = served.get(self.path, b"")
            self.send_response(200 if body else 404); self.end_headers(); self.wfile.write(body)

        def log_message(self, *a):
            pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    served["/manifest.json"] = json.dumps(sign(key[0], "1.0", data, url=f"{base}/1.0.zip")).encode()
    try:
        with pytest.raises(up.UpdateError, match="non-HTTPS"):
            up.check(f"{base}/manifest.json", tmp_path, key[1])
        monkeypatch.setenv("GRADEBOOK_ALLOW_LOCAL_HTTP", "1")
        monkeypatch.setattr(up, "health_check", lambda d: None)
        assert up.apply(f"{base}/manifest.json", tmp_path, key[1]) == "1.0"
        assert up.apply(f"{base}/manifest.json", tmp_path, key[1]) is None      # up to date
    finally:
        srv.shutdown()


# ---------------------------------------------------------------- run.py
PROBE_SERVER = """import json, os, sys
from pathlib import Path
Path(os.environ["PROBE_OUT"]).write_text(json.dumps(
    {"file": __file__, "argv": sys.argv, "run": os.environ.get("GRADEBOOK_RUN"), "name": __name__}))
"""


def run_entry(home: Path, tmp_path: Path, *args: str) -> tuple[subprocess.CompletedProcess, dict]:
    out = tmp_path / "probe.json"
    env = dict(os.environ, GRADEBOOK_HOME=str(home), PROBE_OUT=str(out))
    p = subprocess.run([sys.executable, str(home / "run.py"), *args], env=env, capture_output=True, text=True)
    return p, (json.loads(out.read_text()) if out.exists() else {})


def test_run_py_starts_the_current_version_and_follows_updates(tmp_path, key):
    home = tmp_path / "home"
    install(home, key, "1.0", server=PROBE_SERVER)
    p, seen = run_entry(home, tmp_path, "--port", "8788")
    assert p.returncode == 0, p.stderr
    assert Path(seen["file"]) == home / "versions" / "1.0" / "scripts" / "dashboard_server.py"
    assert seen["argv"][1:] == ["--port", "8788"] and seen["name"] == "__main__"
    assert Path(seen["run"]) == (home / "run.py").resolve()
    install(home, key, "1.1", server=PROBE_SERVER)
    _, seen = run_entry(home, tmp_path)
    assert Path(seen["file"]).parent.parent.name == "1.1"


def test_run_py_falls_back_to_previous_and_explains_missing_install(tmp_path, key):
    home = tmp_path / "home"
    install(home, key, "1.0", server=PROBE_SERVER)
    install(home, key, "1.1", server=PROBE_SERVER)
    import shutil
    shutil.rmtree(home / "versions" / "1.1")
    p, seen = run_entry(home, tmp_path)
    assert Path(seen["file"]).parent.parent.name == "1.0" and "previous" in p.stderr
    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "run.py").write_text((SCRIPTS / "run.py").read_text())
    p, _ = run_entry(empty, tmp_path)
    assert p.returncode != 0 and "not installed" in p.stderr


# ---------------------------------------------------------------- first-run setup
def test_setup_finds_classes_and_makes_valid_rules():
    import dashboard_data as dd
    raw = {"courses": [
        {"name": "BIOL 10103-001 - PRINCIPLES OF BIOLOGY", "items": [{"category": "Exams"}, {"category": "Labs"}, {"category": "Labs"}]},
        {"name": "MERGED_BIOL 10103 - PRINCIPLES OF BIOLOGY", "items": []},
        {"name": "HIST 2003-H01 - HISTORY OF THE AMERICAN PEOPLE II", "items": [{"category": None}]},
        {"name": "Advising Hub", "items": [{"category": "x"}]},
    ]}
    got = dd.suggest_courses(raw, {"courses": {"HIST 2003": {}}})
    assert [c["key"] for c in got] == ["BIOL 10103", "HIST 2003"], "no code, no class; a configured key is reused"
    biol, hist = got
    assert biol["label"] == "Principles of Biology" and not biol["configured"]
    assert biol["categories"][0] == {"name": "Labs", "count": 2}
    assert hist["configured"] and hist["label"] == "History of the American People II"
    rules = dd.apply_setup({"courses": {"HIST 2003": {"label": "US History", "bonus": ["extra"]}}}, [
        {"key": "BIOL 10103", "label": "Biology", "categories": [{"name": "Exams", "weight": 60}, {"name": "Labs", "weight": 40}]},
        {"key": "HIST 2003", "label": "History"},
    ])
    assert dd.check_rules(rules) == []
    assert rules["courses"]["HIST 2003"]["bonus"] == ["extra"], "existing rules are kept"
    assert rules["courses"]["BIOL 10103"]["categories"][1] == {"name": "Labs", "weight": 40.0, "category": ["Labs"]}


def test_presence_waits_for_a_reopened_tab():
    """Regression 2026-11-28: the dashboard tab closed with the sign-in Chrome and Duely
    stopped; after sign-in it reopens itself and must not quit before the tab loads."""
    import dashboard_server as ds
    p = ds.Presence()
    p.hello("abcd"); p.bye("abcd")
    t0 = p.last_gone
    assert p.should_quit(t0 + 5), "normally: quit a few seconds after the last tab"
    p.expect_tab(30)
    assert not p.should_quit(time.time() + 5) and p.open_tabs() == 0
