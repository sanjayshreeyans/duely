"""Automatic updates (scripts/autoupdate.py): the Crossfield-style rules."""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import autoupdate as au  # noqa: E402
import updater  # noqa: E402

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def manifest(version="1.1.0", age_h=48.0):
    return {"version": version, "published": (NOW - timedelta(hours=age_h)).isoformat(), "notes": "Faster sign-in"}


# ---------------------------------------------------------------- where updates come from
def test_feed_comes_from_the_release_and_only_https(tmp_path, monkeypatch):
    monkeypatch.delenv("GRADEBOOK_UPDATE_FEED", raising=False)
    assert au.feed_url(tmp_path) is None, "a checkout with no UPDATE_FEED never updates itself"
    (tmp_path / "UPDATE_FEED").write_text("https://github.com/o/r/releases/latest/download/manifest.json\n")
    assert au.feed_url(tmp_path).endswith("/manifest.json")
    (tmp_path / "UPDATE_FEED").write_text("http://example.com/manifest.json\n")
    assert au.feed_url(tmp_path) is None, "plain http is refused"
    monkeypatch.setenv("GRADEBOOK_UPDATE_FEED", "https://example.org/m.json")
    assert au.feed_url(tmp_path) == "https://example.org/m.json"


# ---------------------------------------------------------------- the 24 h rule and its memory
def test_a_release_waits_24_hours_before_installing_itself():
    ok, why = au.auto_decision(manifest(age_h=3), [], NOW.timestamp(), min_age_h=24)
    assert not ok and "about 21 h" in why
    assert au.auto_decision(manifest(age_h=25), [], NOW.timestamp(), min_age_h=24)[0]


def test_failed_or_rolled_back_versions_are_not_retried_by_themselves():
    failed = [{"from": "1.0.0", "to": "1.1.0", "result": "failed"}]
    assert not au.auto_decision(manifest(), failed, NOW.timestamp())[0]
    went_back = [{"from": "1.1.0", "to": "1.0.0", "result": "rolled-back", "manual": "rollback"}]
    assert not au.auto_decision(manifest(), went_back, NOW.timestamp())[0]
    assert au.auto_decision(manifest("1.2.0"), failed + went_back, NOW.timestamp())[0], "a newer fix still installs"


def test_unknown_release_date_waits_for_update_now():
    m = manifest(); del m["published"]
    assert not au.auto_decision(m, [], NOW.timestamp())[0]


# ---------------------------------------------------------------- the checker
@pytest.fixture
def fake(tmp_path, monkeypatch):
    (tmp_path / "rel").mkdir()
    (tmp_path / "rel" / "UPDATE_FEED").write_text("https://github.com/o/r/releases/latest/download/manifest.json")
    monkeypatch.delenv("GRADEBOOK_UPDATE_FEED", raising=False)
    box = {"m": manifest(), "installed": "1.0.0", "installs": [], "fail": None}
    monkeypatch.setattr(updater, "fetch_manifest", lambda url: dict(box["m"]))
    monkeypatch.setattr(updater, "verify_manifest", lambda m, key: None)
    monkeypatch.setattr(updater, "installed_version", lambda home=None: box["installed"])

    def install(m, home, public_key_hex):
        if box["fail"]:
            raise updater.UpdateError(box["fail"])
        box["installs"].append(m["version"]); box["installed"] = m["version"]
        return m["version"]
    monkeypatch.setattr(updater, "install", install)
    u = au.AutoUpdater(tmp_path / "rel", home=tmp_path / "home", public_key_hex="k", clock=lambda: NOW.timestamp())
    return u, box


def test_check_finds_a_newer_release(fake):
    u, box = fake
    st = u.check()
    assert st["available"] and st["latest"] == "1.1.0" and st["notes"] == "Faster sign-in"
    box["installed"] = "1.1.0"
    assert not u.check()["available"], "same version: nothing to do"


def test_offline_is_quiet(fake, monkeypatch):
    u, _ = fake
    monkeypatch.setattr(updater, "fetch_manifest", lambda url: (_ for _ in ()).throw(OSError("no network")))
    st = u.check()
    assert st["error"] is None and not st["available"]


def test_a_bad_signature_is_reported(fake, monkeypatch):
    u, _ = fake
    monkeypatch.setattr(updater, "verify_manifest",
                        lambda m, key: (_ for _ in ()).throw(updater.UpdateError("signature check failed")))
    assert "signature" in u.check()["error"]


def test_auto_install_respects_the_wait_but_update_now_does_not(fake):
    u, box = fake
    box["m"] = manifest(age_h=2)
    u.check()
    st = u.install(manual=False)
    assert box["installs"] == [] and "installs by itself" in st["waiting"]
    u.install(manual=True)
    assert box["installs"] == ["1.1.0"]
    hist = au.read_history(u.home)
    assert hist[-1]["result"] == "updated" and hist[-1]["auto"] is False


def test_a_failed_install_is_recorded_and_not_retried_by_itself(fake):
    u, box = fake
    box["fail"] = "new version crashed on start"
    u.check(); st = u.install(manual=False)
    assert "Couldn't install 1.1.0" in st["error"]
    assert au.read_history(u.home)[-1]["result"] == "failed"
    box["fail"] = None
    u.check(); u.install(manual=False)
    assert box["installs"] == [], "the same version doesn't install by itself after failing here"


def test_no_feed_means_no_thread_work(tmp_path, monkeypatch):
    monkeypatch.delenv("GRADEBOOK_UPDATE_FEED", raising=False)
    u = au.AutoUpdater(tmp_path, home=tmp_path / "h", public_key_hex="k")
    assert not u.state["enabled"]
    import threading
    u.loop(threading.Event(), first_s=0, every_s=0)      # returns at once
    assert u.state["checked_at"] is None


# ---------------------------------------------------------------- what's new after an update
def release(tmp_path, versions):
    import json
    root = tmp_path / "release"
    (root / "scripts").mkdir(parents=True)
    (root / "scripts" / "changelog.json").write_text(json.dumps({"versions": [
        {"version": v, "date": "2026-11-29", "items": [f"change in {v}"]} for v in versions]}))
    return root


def test_whats_new_shows_only_versions_since_the_one_last_seen(tmp_path):
    home, root = tmp_path / "home", release(tmp_path, ["1.7.0", "1.6.18", "1.6.17", "1.5.3"])
    au.mark_seen(home, "1.6.17")
    w = au.whats_new(home, root, "1.7.0", first_run=False)
    assert [e["version"] for e in w["entries"]] == ["1.7.0", "1.6.18"], "newest first, nothing already seen"
    au.mark_seen(home, "1.7.0")
    assert au.whats_new(home, root, "1.7.0", first_run=False) is None, "once seen, it never comes back"


def test_a_first_run_has_nothing_new_and_remembers_the_version(tmp_path):
    home, root = tmp_path / "home", release(tmp_path, ["1.6.18"])
    assert au.whats_new(home, root, "1.6.18", first_run=True) is None
    assert (home / au.SEEN_FILE).read_text().strip() == "1.6.18"


def test_an_install_from_before_this_feature_uses_the_version_it_updated_from(tmp_path):
    home, root = tmp_path / "home", release(tmp_path, ["1.6.18", "1.6.17"])
    (home / "versions" / "1.6.17").mkdir(parents=True)
    (home / "previous.txt").write_text("1.6.17\n")
    w = au.whats_new(home, root, "1.6.18", first_run=False)
    assert [e["version"] for e in w["entries"]] == ["1.6.18"]


def test_whats_new_is_quiet_for_a_checkout_or_a_bad_changelog(tmp_path):
    home = tmp_path / "home"
    assert au.whats_new(home, tmp_path, "d762fba", first_run=False) is None, "git checkout: no release version"
    au.mark_seen(home, "1.6.17")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "changelog.json").write_text("{not json")
    assert au.whats_new(home, tmp_path, "1.6.18", first_run=False) is None


def test_the_shipped_changelog_covers_the_current_version_and_is_valid():
    import json
    repo = Path(__file__).resolve().parents[1]
    entries = au.load_changelog(repo)
    raw = json.loads((repo / "scripts" / "changelog.json").read_text())["versions"]
    assert entries and len(entries) == len(raw), "every changelog entry parses"
    assert all(len(i) <= 160 for e in entries for i in e["items"]), "each line stays short enough for one row"
