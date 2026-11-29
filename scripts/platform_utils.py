"""Where Duely keeps things, and the few OS calls that differ between macOS and Windows.

Everything platform-specific lives here so the rest of the code never branches on the OS.

Folders (GRADEBOOK_HOME overrides all of them):
  app_home()   installed releases (the updater's versions/, current.txt, run.py)
               macOS   ~/Library/Application Support/Duely
               Windows %LOCALAPPDATA%\\Duely
               Linux   ~/.local/share/gradebook
  data_dir()   the history database and fixtures
  cache_dir()  the last fetched Blackboard data and the fetch lock
On macOS and Linux data_dir/cache_dir stay where they have always been
(~/.local/share/uark-grades, ~/.cache/uark-grades), so an existing install keeps its data.
With GRADEBOOK_HOME set they are <home>/data and <home>/cache.
"""
from __future__ import annotations

import contextlib
import os
import subprocess
import sys
from pathlib import Path


def is_windows() -> bool:
    return sys.platform == "win32"


def _home_override() -> Path | None:
    v = os.environ.get("GRADEBOOK_HOME")
    return Path(v).expanduser() if v else None


def _local_appdata() -> Path:
    v = os.environ.get("LOCALAPPDATA")
    return Path(v) if v else Path.home() / "AppData" / "Local"


def _home_for(name: str) -> Path:
    if is_windows():
        return _local_appdata() / name
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / name
    return Path.home() / ".local" / "share" / name.lower()


def legacy_home() -> Path:
    """Where the app lived before it was renamed from Gradebook to Duely (2026-11-28)."""
    return _home_for("Gradebook")


def app_home() -> Path:
    """Where installed releases live. Until migrate_legacy_home() has run, an install made
    under the old name is still found where it is, so nothing breaks in between."""
    if (h := _home_override()) is not None:
        return h
    new, old = _home_for("Duely"), legacy_home()
    if not new.exists() and old.is_dir():
        return old
    return new


def migrate_legacy_home() -> bool:
    """Move the old Gradebook folder to the Duely one, once. Run only before the server
    starts (the launchers and run.py do). True when it moved something."""
    if _home_override() is not None:
        return False
    new, old = _home_for("Duely"), legacy_home()
    if new.exists() or not old.is_dir():
        return False
    try:
        old.rename(new)
        return True
    except OSError:
        return False                           # in use or no permission: keep using the old one


def data_dir() -> Path:
    """The history database (and private test fixtures)."""
    if (h := _home_override()) is not None:
        return h / "data"
    if is_windows():
        return app_home() / "data"
    return Path.home() / ".local" / "share" / "uark-grades"


def cache_dir() -> Path:
    """The last fetched data. Safe to delete."""
    if (h := _home_override()) is not None:
        return h / "cache"
    if is_windows():
        return app_home() / "cache"
    return Path.home() / ".cache" / "uark-grades"


# ---------------------------------------------------------------- locking
@contextlib.contextmanager
def file_lock(path: Path):
    """Exclusive lock shared by every process on this machine. Blocks until it is free.
    The OS drops it when the holder exits, even after a crash."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if is_windows():
        import msvcrt
        with open(path, "a+b") as f:
            f.seek(0)
            # LK_LOCK gives up after ~10 s, so keep asking: a fetch can take longer than that.
            while True:
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    continue
            try:
                yield
            finally:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        with open(path, "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield


# ---------------------------------------------------------------- processes
def process_rss_mb() -> float:
    """Current memory of this process in MB, or 0.0 if it can't be read. No extra packages."""
    try:
        if is_windows():
            return _windows_rss() / (1024 * 1024)
        if sys.platform.startswith("linux"):
            with open("/proc/self/statm") as f:
                return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / (1024 * 1024)
        out = subprocess.run(["ps", "-o", "rss=", "-p", str(os.getpid())],
                             capture_output=True, text=True, timeout=5).stdout.strip()
        if out:
            return int(out) / 1024                       # ps reports KB
        import resource                                  # peak, not current: better than nothing
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 * 1024)  # bytes on macOS
    except (ValueError, OSError, subprocess.SubprocessError, AttributeError):
        return 0.0


def _windows_rss() -> int:
    """WorkingSetSize of this process via psapi GetProcessMemoryInfo."""
    import ctypes
    from ctypes import wintypes

    class PROCESS_MEMORY_COUNTERS(ctypes.Structure):  # noqa: N801
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]

    counters = PROCESS_MEMORY_COUNTERS()
    counters.cb = ctypes.sizeof(counters)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), wintypes.DWORD]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    if not psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
        raise OSError(ctypes.get_last_error(), "GetProcessMemoryInfo failed")
    return counters.WorkingSetSize


def process_running(name: str) -> bool:
    """Is a process with exactly this name running? ("Google Chrome" on macOS, "chrome.exe"
    on Windows.) False when it can't be told."""
    try:
        if is_windows():
            out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {name}", "/FO", "CSV", "/NH"],
                                 capture_output=True, text=True, timeout=10,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            # No match prints an INFO line, not CSV; a match starts with "name",
            return out.stdout.lower().lstrip().startswith(f'"{name.lower()}"')
        return subprocess.run(["pgrep", "-x", name], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
