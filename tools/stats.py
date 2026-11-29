# /// script
# requires-python = ">=3.11"
# ///
"""How many people download and use Duely, from numbers GitHub already keeps.

    uv run tools/stats.py                 # print the report and save today's snapshot
    uv run tools/stats.py --no-save       # just print
    uv run tools/stats.py --json          # machine-readable

Nothing here touches the app or its users. It reads, through your `gh` login:
  * release asset downloads:
      Duely.dmg + DuelySetup.exe  = people who downloaded Duely (new installs)
      duely-<v>.zip               = installs that auto-updated to <v>: every copy in use
                                    fetches each release once, so this ~ active installs
      manifest.json               = update checks (shortly after Duely starts, then every
                                    6 h while it runs) ~ how often Duely is opened
  * repo traffic (views, unique visitors, clones, referrers), which GitHub keeps for only
    14 days; each run merges it into the saved history so it isn't lost
  * stars, forks, watchers
Snapshots go to ~/.local/share/duely-stats/ (outside the repo, never published), so a
later run can show what changed since an earlier one.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = "sanjayshreeyans/duely"
STORE = Path.home() / ".local" / "share" / "duely-stats"
INSTALLERS = ("Duely.dmg", "DuelySetup.exe")


def gh(path: str):
    out = subprocess.run(["gh", "api", path], capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"gh api {path}: {out.stderr.strip()[:200]}")
    return json.loads(out.stdout)


def collect(repo: str) -> dict:
    """Everything GitHub knows right now, in one dict (the snapshot)."""
    releases = gh(f"repos/{repo}/releases?per_page=100")
    rel = []
    for r in releases:
        if r.get("draft"):
            continue
        assets = {a["name"]: a["download_count"] for a in r.get("assets", [])}
        rel.append({"tag": r["tag_name"], "published": r.get("published_at"), "assets": assets})
    info = gh(f"repos/{repo}")
    snap = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "repo": repo, "releases": rel,
            "stars": info.get("stargazers_count", 0), "forks": info.get("forks_count", 0),
            "watchers": info.get("subscribers_count", 0)}
    try:
        views, clones = gh(f"repos/{repo}/traffic/views"), gh(f"repos/{repo}/traffic/clones")
        snap["traffic"] = {
            "views": {v["timestamp"][:10]: [v["count"], v["uniques"]] for v in views.get("views", [])},
            "clones": {c["timestamp"][:10]: [c["count"], c["uniques"]] for c in clones.get("clones", [])},
            "referrers": {r["referrer"]: [r["count"], r["uniques"]] for r in gh(f"repos/{repo}/traffic/popular/referrers")},
        }
    except RuntimeError:            # traffic needs push access to the repo
        snap["traffic"] = None
    return snap


def summarize(snap: dict, earlier: dict | None, history: dict) -> dict:
    """The numbers worth reading, plus changes since `earlier` (an older snapshot)."""
    def totals(s: dict) -> dict:
        t = {"downloads": 0, "update_checks": 0, "updates": 0}
        for r in s["releases"]:
            a = r["assets"]
            t["downloads"] += sum(a.get(n, 0) for n in INSTALLERS)
            t["update_checks"] += a.get("manifest.json", 0)
            t["updates"] += sum(c for n, c in a.items() if n.startswith("duely-") and n.endswith(".zip"))
        return t

    now = totals(snap)
    latest = snap["releases"][0] if snap["releases"] else None
    out = {"at": snap["at"], "downloads_total": now["downloads"], "stars": snap["stars"],
           "forks": snap["forks"], "watchers": snap["watchers"], "latest": None, "since": None}
    if latest:
        a = latest["assets"]
        zipname = next((n for n in a if n.startswith("duely-") and n.endswith(".zip")), None)
        age = (datetime.fromisoformat(snap["at"]) - datetime.fromisoformat(latest["published"].replace("Z", "+00:00"))).days \
            if latest.get("published") else None
        out["latest"] = {"tag": latest["tag"], "age_days": age,
                         "downloads": {n: a.get(n, 0) for n in INSTALLERS},
                         "active_installs": a.get(zipname, 0) if zipname else None,
                         "update_checks": a.get("manifest.json", 0)}
    if earlier:
        then = totals(earlier)
        days = max((datetime.fromisoformat(snap["at"]) - datetime.fromisoformat(earlier["at"])).total_seconds() / 86400, 1e-9)
        out["since"] = {"at": earlier["at"], "days": round(days, 1),
                        "new_downloads": now["downloads"] - then["downloads"],
                        "update_checks_per_day": round((now["update_checks"] - then["update_checks"]) / days, 1),
                        "new_stars": snap["stars"] - earlier.get("stars", 0)}
    views = history.get("views", {})
    last14 = sorted(views)[-14:]
    out["traffic"] = {"views_14d": sum(views[d][0] for d in last14), "unique_14d_daily_sum": sum(views[d][1] for d in last14),
                      "days_recorded": len(views),
                      "referrers": sorted(((snap.get("traffic") or {}).get("referrers") or {}).items(), key=lambda kv: -kv[1][0])[:5]}
    return out


def merge_history(history: dict, snap: dict) -> dict:
    """Keep every day of traffic GitHub ever showed us (it only shows 14)."""
    t = snap.get("traffic") or {}
    for kind in ("views", "clones"):
        history.setdefault(kind, {}).update(t.get(kind) or {})
    return history


def load_snapshots() -> list[dict]:
    f = STORE / "snapshots.jsonl"
    if not f.exists():
        return []
    return [json.loads(line) for line in f.read_text().splitlines() if line.strip()]


def pick_earlier(snaps: list[dict], now: str, want_days: float = 7) -> dict | None:
    """The snapshot closest to `want_days` before now (at least a few hours old)."""
    t = datetime.fromisoformat(now)
    old = [s for s in snaps if t - datetime.fromisoformat(s["at"]) > timedelta(hours=6)]
    if not old:
        return None
    return min(old, key=lambda s: abs((t - datetime.fromisoformat(s["at"])).total_seconds() - want_days * 86400))


def report(s: dict) -> str:
    L = s.get("latest") or {}
    lines = [f"Duely stats · {s['at'][:16].replace('T', ' ')} UTC", ""]
    lines.append(f"  Downloads (all releases)   {s['downloads_total']}")
    if L:
        d = L["downloads"]
        lines.append(f"  Latest release             {L['tag']} ({L['age_days']} days old)")
        lines.append(f"    Mac DMG / Windows        {d.get('Duely.dmg', 0)} / {d.get('DuelySetup.exe', 0)}")
        lines.append(f"    Active installs (≈)      {L['active_installs']}   installs that auto-updated to {L['tag']}")
        lines.append(f"    Update checks            {L['update_checks']}   (each open, then every 6 h while running)")
    if s.get("since"):
        x = s["since"]
        lines += ["", f"  Since {x['at'][:10]} ({x['days']} days)",
                  f"    New downloads            +{x['new_downloads']}",
                  f"    Opens per day (≈)        {x['update_checks_per_day']}",
                  f"    New stars                +{x['new_stars']}"]
    t = s["traffic"]
    lines += ["", f"  Repo views, last 14 days   {t['views_14d']}  ({t['days_recorded']} days of history saved)",
              f"  Stars / forks / watchers   {s['stars']} / {s['forks']} / {s['watchers']}"]
    if t["referrers"]:
        lines.append("  Top referrers              " + ", ".join(f"{k} {v[0]}" for k, v in t["referrers"]))
    lines += ["", "  Active installs counts copies that updated to the latest release; it fills in over the",
              "  first day or two after a release (installs wait 24 h before updating)."]
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", default=REPO)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--no-save", action="store_true")
    a = ap.parse_args()
    snap = collect(a.repo)
    snaps = load_snapshots()
    hist_file = STORE / "traffic.json"
    history = json.loads(hist_file.read_text()) if hist_file.exists() else {}
    history = merge_history(history, snap)
    summary = summarize(snap, pick_earlier(snaps, snap["at"]), history)
    if not a.no_save:
        STORE.mkdir(parents=True, exist_ok=True)
        with (STORE / "snapshots.jsonl").open("a") as f:
            f.write(json.dumps(snap) + "\n")
        hist_file.write_text(json.dumps(history, indent=1, sort_keys=True))
    print(json.dumps(summary, indent=2) if a.json else report(summary))


if __name__ == "__main__":
    sys.exit(main())
