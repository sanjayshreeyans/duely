"""tools/stats.py: the numbers it reports from GitHub's download counts."""
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("stats", Path(__file__).resolve().parents[1] / "tools" / "stats.py")
stats = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stats)


def snap(at, dmg, exe, zip_, manifest, stars=0, views=None):
    return {"at": at, "stars": stars, "forks": 0, "watchers": 1,
            "releases": [{"tag": "v1.7.0", "published": "2026-12-01T00:00:00Z",
                          "assets": {"Duely.dmg": dmg, "DuelySetup.exe": exe, "duely-1.7.0.zip": zip_, "manifest.json": manifest}},
                         {"tag": "v1.6.17", "published": "2026-11-29T00:00:00Z",
                          "assets": {"Duely.dmg": 10, "DuelySetup.exe": 2, "duely-1.6.17.zip": 7, "manifest.json": 90}}],
            "traffic": {"views": views or {}, "clones": {}, "referrers": {"linkedin.com": [12, 9], "github.com": [3, 2]}}}


def test_summary_counts_downloads_installs_and_daily_opens():
    old = snap("2026-12-01T00:00:00+00:00", dmg=0, exe=0, zip_=0, manifest=0)
    new = snap("2026-12-08T00:00:00+00:00", dmg=30, exe=5, zip_=20, manifest=280, stars=4)
    hist = stats.merge_history({}, new)
    s = stats.summarize(new, old, hist)
    assert s["downloads_total"] == 30 + 5 + 10 + 2, "every installer download, every release"
    assert s["latest"]["active_installs"] == 20 and s["latest"]["age_days"] == 7
    assert s["since"]["new_downloads"] == 35 and s["since"]["update_checks_per_day"] == 40.0
    assert s["since"]["new_stars"] == 4
    assert s["traffic"]["referrers"][0][0] == "linkedin.com"
    assert "Active installs (≈)      20" in stats.report(s)


def test_traffic_history_outlives_githubs_14_days():
    h = stats.merge_history({}, snap("2026-12-01T00:00:00+00:00", 0, 0, 0, 0, views={"2026-11-20": [5, 3]}))
    h = stats.merge_history(h, snap("2026-12-15T00:00:00+00:00", 0, 0, 0, 0, views={"2026-12-14": [9, 4]}))
    assert set(h["views"]) == {"2026-11-20", "2026-12-14"}, "old days are kept after GitHub drops them"


def test_compares_with_the_snapshot_about_a_week_ago():
    snaps = [{"at": "2026-12-01T00:00:00+00:00"}, {"at": "2026-12-07T12:00:00+00:00"}, {"at": "2026-12-08T09:00:00+00:00"}]
    assert stats.pick_earlier(snaps, "2026-12-08T12:00:00+00:00")["at"] == "2026-12-01T00:00:00+00:00"
    assert stats.pick_earlier(snaps[2:], "2026-12-08T12:00:00+00:00") is None, "a snapshot from hours ago is too fresh"
