# /// script
# requires-python = ">=3.11"
# dependencies = ["pycryptodome>=3.20", "pypdf==7.1.1"]
# ///
"""Stable entry point for the installed Gradebook app. Launchers run this file, never a
version folder, so an update needs nothing but a new current.txt.

    uv run <home>/run.py [dashboard_server.py arguments...]

Contract (updater.py copies this file to <home>/run.py on every install):
  * <home> is GRADEBOOK_HOME if set, else the folder this file is in.
  * It reads <home>/current.txt (one line: a version folder name) and runs
    <home>/versions/<v>/scripts/dashboard_server.py in this same process, with the same
    arguments. If that version is missing it falls back to previous.txt.
  * It sets GRADEBOOK_RUN to its own path, so /api/restart re-runs run.py and a restart
    always picks up the newest installed version.
  * Run from a git checkout (no current.txt next to it) it starts the checkout's own
    dashboard_server.py, which is handy for development.
The dependency list above must cover everything dashboard_server.py imports: `uv run` reads
it from this file, not from the version it starts.
"""
from __future__ import annotations

import os
import re
import runpy
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
VERSION_NAME = re.compile(r"\d{1,9}(\.\d{1,9}){0,3}")   # same rule as updater._valid_name


def _pointed(home: Path, which: str) -> Path | None:
    try:
        name = (home / f"{which}.txt").read_text().strip()
    except OSError:
        return None
    server = home / "versions" / name / "scripts" / "dashboard_server.py"
    if not server.is_file():
        server = server.with_suffix(".pyc")             # a compiled (bytecode-only) release
    return server if VERSION_NAME.fullmatch(name) and server.is_file() else None


def target() -> Path:
    home = Path(os.environ["GRADEBOOK_HOME"]).expanduser() if os.environ.get("GRADEBOOK_HOME") else HERE
    if (home / "current.txt").exists():
        found = _pointed(home, "current")
        if found is None and (found := _pointed(home, "previous")) is not None:
            print("Gradebook: the current version is missing; starting the previous one.", file=sys.stderr)
        if found is not None:
            return found
        sys.exit(f"Gradebook: no runnable version in {home} (current.txt and previous.txt are unusable).")
    if (HERE / "dashboard_server.py").is_file():
        return HERE / "dashboard_server.py"                   # a git checkout
    sys.exit(f"Gradebook is not installed: no current.txt in {home}.")


def main() -> None:
    server = target()
    os.environ["GRADEBOOK_RUN"] = str(Path(__file__).resolve())
    sys.argv = [str(server), *sys.argv[1:]]
    runpy.run_path(str(server), run_name="__main__")


if __name__ == "__main__":
    main()
