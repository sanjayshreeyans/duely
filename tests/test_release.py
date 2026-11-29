"""The release tool: what ships, what never ships, and that releases verify."""
from __future__ import annotations

import importlib.util
import io
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("release", REPO / "tools" / "release.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)
import updater  # noqa: E402  (scripts/ is on the path via release.py)


@pytest.fixture
def key(tmp_path, monkeypatch):
    from Crypto.PublicKey import ECC
    k = ECC.generate(curve="ed25519")
    monkeypatch.setattr(release, "KEY_FILE", tmp_path / "ed25519.key")
    release.KEY_FILE.write_text(k.seed.hex())
    return k.seed.hex(), k.public_key().export_key(format="raw").hex()


def names(data: bytes) -> set[str]:
    return set(zipfile.ZipFile(io.BytesIO(data)).namelist())


@pytest.fixture(autouse=True)
def _key_not_required_yet(monkeypatch):
    """These tests build from HEAD, which may predate the release key; the key rule has its own test."""
    monkeypatch.setattr(release, "REQUIRED", [r for r in release.REQUIRED if not r.endswith("release_key.pub")])


def test_an_incomplete_build_is_refused(monkeypatch):
    monkeypatch.setattr(release, "REQUIRED", ["VERSION", "scripts/does_not_exist.py"])
    with pytest.raises(SystemExit, match="missing scripts/does_not_exist.py"):
        release.build_zip("9.9.9", compiled=False, words=[])


def test_only_the_app_ships():
    files = names(release.build_zip("9.9.9", compiled=False, words=[]))
    assert "VERSION" in files and "scripts/dashboard_server.py" in files and "scripts/dashboard.html" in files
    assert not any(f.startswith(("tests/", "tools/", "hooks/")) for f in files), "publisher files must never ship"
    assert not any(f.endswith((".md",)) for f in files), "docs (with personal notes) must never ship"
    assert "scripts/make_hero.py" not in files


def test_compiled_release_has_no_readable_source():
    files = names(release.build_zip("9.9.9", compiled=True, words=[]))
    assert "scripts/dashboard_server.pyc" in files and "scripts/dashboard_server.py" not in files


def test_a_personal_string_blocks_the_release():
    with pytest.raises(SystemExit, match="blocked personal string"):
        release.build_zip("9.9.9", compiled=False, words=["learn.uark.edu"])


def test_signed_manifest_verifies_and_tampering_is_caught(key):
    seed, pub = key
    m = {"app": "gradebook", "version": "1.2.3", "url": "https://x/y.zip", "sha256": "ab" * 32}
    m["signature"] = release.sign(m, seed)
    updater.verify_manifest(m, pub)
    with pytest.raises(updater.UpdateError):
        updater.verify_manifest(dict(m, url="https://evil.example/y.zip"), pub)
    from Crypto.PublicKey import ECC
    other = ECC.generate(curve="ed25519").public_key().export_key(format="raw").hex()
    with pytest.raises(updater.UpdateError):
        updater.verify_manifest(m, other)
