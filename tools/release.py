"""Build and sign a Duely release. Publisher-only: this file never ships to users.

    uv run --with pycryptodome --with pytest --with freezegun python tools/release.py keygen
    uv run --with pycryptodome --with pytest --with freezegun python tools/release.py build 1.0.1 \
        --base-url https://updates.example.com/duely --out dist/

What `build` guarantees before anything is signed:
  * The git tree is clean, so the release is exactly a commit you can look up later.
  * The regression tests pass on that commit (the pre-commit hook already requires this;
    it is checked again because a release is what customers run).
  * The version is newer than the last one in --out, so an update can't go backwards.
  * Only what the app needs ships: scripts/ (minus publisher tools), the page, two images,
    VERSION. Tests, docs, fixtures, hooks and this tool never do.
  * Optionally (--compiled) the Python ships as bytecode only, not readable source.
  * No personal strings leak: every file is checked against a private blocklist
    (~/.config/gradebook-release/blocklist.txt, created by keygen: your username, home
    path, git name and email). The build fails if any appears.

Output in --out: duely-<version>.zip and manifest.json (Ed25519-signed). Upload both
to the update host; installed apps fetch manifest.json from there.

The private key lives in ~/.config/gradebook-release/ed25519.key (0600) and is never in
the repo. Back it up somewhere safe: without it you can't publish updates to existing
installs (they only trust this key), and anyone who has it can.
"""
from __future__ import annotations

import argparse
import re
import getpass
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CONF = Path.home() / ".config" / "gradebook-release"
KEY_FILE = CONF / "ed25519.key"
PUB_FILE = REPO / "scripts" / "release_key.pub"      # public: safe to commit and ship
BLOCKLIST = CONF / "blocklist.txt"
SHIP = ["scripts/", "assets/hero.png", "assets/app_icon.png", "assets/maker.jpg"]
PYTHON_PIN = "3.13"     # the launchers run Python 3.13.x; bytecode only works on the same minor version
REQUIRED = ["VERSION", "scripts/run.py", "scripts/dashboard.html", "scripts/release_key.pub",
            "scripts/dashboard_server", "scripts/updater", "scripts/platform_utils", "scripts/uark_grades"]
NEVER_SHIP = {"scripts/make_hero.py"}
sys.path.insert(0, str(REPO / "scripts"))


def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True, check=True).stdout


def keygen() -> None:
    from Crypto.PublicKey import ECC
    if KEY_FILE.exists():
        sys.exit(f"{KEY_FILE} already exists; refusing to overwrite the key existing installs trust.")
    CONF.mkdir(parents=True, exist_ok=True)
    os.chmod(CONF, 0o700)
    key = ECC.generate(curve="ed25519")
    seed = key.seed
    fd = os.open(KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(seed.hex())
    pub = key.public_key().export_key(format="raw").hex()
    PUB_FILE.write_text(pub + "\n")
    if not BLOCKLIST.exists():
        words = {getpass.getuser(), str(Path.home())}
        for field in ("user.name", "user.email"):
            try:
                v = git("config", field).strip()
                if v:
                    words.add(v)
            except subprocess.CalledProcessError:
                pass
        BLOCKLIST.write_text("\n".join(sorted(w for w in words if len(w) >= 4)) + "\n")
        os.chmod(BLOCKLIST, 0o600)
    print(f"private key: {KEY_FILE} (back it up; never commit it)")
    print(f"public key:  {PUB_FILE} -> {pub}")
    print(f"blocklist:   {BLOCKLIST}")


def sign(manifest: dict, seed_hex: str) -> str:
    from Crypto.Signature import eddsa
    import updater
    key = eddsa.import_private_key(bytes.fromhex(seed_hex))
    return eddsa.new(key, "rfc8032").sign(updater.canonical(manifest)).hex()


def blocked_words() -> list[str]:
    if not BLOCKLIST.exists():
        sys.exit(f"no blocklist at {BLOCKLIST}; run keygen first")
    return [w.strip() for w in BLOCKLIST.read_text().splitlines() if w.strip()]


# The maker's own credit (scripts/links.json) is public on purpose: blocked words that are
# part of its maker / maker_full / linkedin values are allowed in that one file, nowhere else.
MAKER_FILE = "scripts/links.json"


def maker_allowed(words: list[str], data: bytes) -> set[str]:
    import json as _json
    try:
        d = _json.loads(data.decode("utf-8"))
    except ValueError:
        return set()
    public = " ".join(str(d.get(k, "")) for k in ("maker", "maker_full", "linkedin")).lower()
    return {w for w in words if w.lower() in public}


def build_zip(version: str, compiled: bool, words: list[str], feed: str | None = None) -> bytes:
    """Package HEAD's shipped files (+ VERSION) into a zip, checking for leaks."""
    raw = subprocess.run(["git", "-C", str(REPO), "archive", "--format=zip", "HEAD", *SHIP],
                         capture_output=True, check=True).stdout
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw)) as src, tempfile.TemporaryDirectory() as tmp, \
            zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            name = info.filename
            if info.is_dir() or name in NEVER_SHIP or "__pycache__" in name:
                continue
            data = src.read(name)
            if name.endswith((".py", ".html", ".pub", ".txt", ".json", ".md")):
                text = data.decode("utf-8", "replace").lower()
                ok = maker_allowed(words, data) if name == MAKER_FILE else set()
                hits = [w for w in words if w.lower() in text and w not in ok]
                if hits:
                    sys.exit(f"refusing to release: {name} contains a blocked personal string ({len(hits)} hit(s))")
            if compiled and name.endswith(".py") and name != "scripts/run.py":
                src_path = Path(tmp) / name
                src_path.parent.mkdir(parents=True, exist_ok=True)
                src_path.write_bytes(data)
                dst.writestr(name + "c", compile_pinned(src_path))
                continue
            dst.writestr(name, data)
        dst.writestr("VERSION", version + "\n")
        if feed:                                  # where installs look for the next release
            dst.writestr("UPDATE_FEED", feed + "\n")
    shipped = set(zipfile.ZipFile(io.BytesIO(out.getvalue())).namelist())
    missing = [r for r in REQUIRED if r not in shipped and f"{r}.py" not in shipped and f"{r}.pyc" not in shipped]
    if missing:
        sys.exit(f"refusing to release: the build is missing {', '.join(missing)}")
    return out.getvalue()


def compile_pinned(src: Path) -> bytes:
    """Bytecode made by the same Python minor version the installed app runs."""
    pyc = src.with_suffix(".pyc")
    code = f"import py_compile; py_compile.compile({str(src)!r}, cfile={str(pyc)!r}, doraise=True)"
    subprocess.run(["uv", "run", "--no-project", "--python", PYTHON_PIN, "python", "-c", code],
                   check=True, capture_output=True)
    return pyc.read_bytes()


def build(version: str, base_url: str, out: Path, compiled: bool, notes: str, skip_tests: bool,
          feed: str | None = None) -> None:
    import updater
    updater.parse_version(version)
    if git("status", "--porcelain").strip():
        sys.exit("refusing to release: the git tree has uncommitted changes")
    if not KEY_FILE.exists():
        sys.exit("no signing key; run keygen first")
    last = out / "manifest.json"
    if last.exists():
        prev = json.loads(last.read_text())["version"]
        if updater.parse_version(version) <= updater.parse_version(prev):
            sys.exit(f"refusing to release: {version} is not newer than the last release {prev}")
    if not skip_tests:
        r = subprocess.run([sys.executable, "-m", "pytest", "-q", str(REPO / "tests")], cwd=REPO)
        if r.returncode:
            sys.exit("refusing to release: tests failed")
    data = build_zip(version, compiled, blocked_words(), feed)
    name = f"duely-{version}.zip"
    manifest = {
        "app": "duely", "version": version, "channel": "stable",
        "url": f"{base_url.rstrip('/')}/{name}", "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data), "commit": git("rev-parse", "--short", "HEAD").strip(),
        "published": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "compiled": compiled, "notes": notes,
    }
    manifest["signature"] = sign(manifest, KEY_FILE.read_text().strip())
    updater.verify_manifest(manifest, PUB_FILE.read_text().strip())     # never ship one we can't verify
    out.mkdir(parents=True, exist_ok=True)
    (out / name).write_bytes(data)
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"built {name} ({len(data) / 1024:.0f} KB, commit {manifest['commit']}, compiled={compiled}) in {out}")


def install_local(out: Path) -> None:
    """Install the built release on this computer without an update server.

    Goes through updater.install, so it gets exactly the checks a customer's update gets:
    signature, checksum, safe unzip, test-start, then the switch. A running app shows its
    "Duely was updated" banner afterwards.
    """
    if sys.version_info[:2] != tuple(int(x) for x in PYTHON_PIN.split(".")):
        # the test-start must run the same Python the app runs, or compiled releases fail it
        os.execvp("uv", ["uv", "run", "--no-project", "--python", PYTHON_PIN, "--with", "pycryptodome",
                         "python", __file__, "install", "--out", str(out)])
    import updater
    m = json.loads((out / "manifest.json").read_text())
    data = (out / Path(m["url"]).name).read_bytes()
    home = updater.HOME
    have = updater.installed_version(home)
    if have and updater.parse_version(m["version"]) <= updater.parse_version(have):
        sys.exit(f"{home} already has {have}; build a newer version first")
    print(f"installed {updater.install(m, home=home, public_key_hex=PUB_FILE.read_text().strip(), zip_bytes=data)} into {home}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Build and sign a Duely release.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("keygen")
    b = sub.add_parser("build")
    b.add_argument("version")
    b.add_argument("--base-url", help="where the zip will be downloaded from (folder URL)")
    b.add_argument("--github", metavar="OWNER/REPO",
                   help="publish as a GitHub Release: sets --base-url and the update feed for you")
    b.add_argument("--feed", help="manifest URL installs check for the next release (UPDATE_FEED)")
    b.add_argument("--out", type=Path, default=REPO / "dist")
    b.add_argument("--compiled", action="store_true", help="ship bytecode only, not readable source")
    b.add_argument("--notes", default="")
    b.add_argument("--skip-tests", action="store_true", help="only for the release tool's own tests")
    i = sub.add_parser("install", help="install the release in --out into this computer's Duely")
    i.add_argument("--out", type=Path, default=REPO / "dist")
    a = ap.parse_args()
    if a.cmd == "keygen":
        keygen()
    elif a.cmd == "install":
        install_local(a.out)
    else:
        base, feed = a.base_url, a.feed
        if a.github:
            if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+", a.github):
                sys.exit("--github must look like owner/repo")
            gh = f"https://github.com/{a.github}/releases"
            base = base or f"{gh}/download/v{a.version}"
            feed = feed or f"{gh}/latest/download/manifest.json"
        if not base:
            sys.exit("give --github OWNER/REPO or --base-url URL")
        build(a.version, base, a.out, a.compiled, a.notes, a.skip_tests, feed)
        if a.github:
            print("\nTo publish it (nothing has been uploaded):")
            print(f"  gh release create v{a.version} {a.out}/duely-{a.version}.zip {a.out}/manifest.json "
                  f"--repo {a.github} --title 'Duely {a.version}' --notes {json.dumps(a.notes or 'Updates and fixes')} --latest")
            print("Installs pick it up within 6 h and install it by themselves once it is 24 h old.")
            print(f"To pull a bad release in that day:  gh release delete v{a.version} --repo {a.github} --cleanup-tag")
