#!/bin/bash
# Build Duely.exe (x64 and arm64) from duely_launcher.c, with the Duely icon and version info.
# Cross-compiles with Zig (run through uvx: nothing is installed), so it works on a Mac.
#
#   tools/packaging/windows/build_exe.sh VERSION [OUT_DIR]
#
# OUT_DIR (default dist/windows) gets Duely.exe (x64), Duely-arm64.exe, Duely.cmd and
# install.ps1: everything install.ps1 needs besides uv.exe and an unpacked release.
set -euo pipefail
VERSION="${1:?give the version, e.g. 1.3.0}"
[[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "VERSION must look like 1.3.0" >&2; exit 2; }
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../../.." && pwd)"
OUT="${2:-$REPO/dist/windows}"
mkdir -p "$OUT"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT

# icon: a compiled .res (Zig's resource compiler doesn't link on recent macOS; its linker
# takes a .res directly). Version info is left out.
uv run --quiet --no-project --with pillow==11.0.0 python "$HERE/make_res.py" "$REPO/assets/app_icon.png" "$TMP/duely.res"
cp "$HERE/duely_launcher.c" "$TMP/"
zigcc() { uvx --from ziglang==0.14.0 python -m ziglang cc "$@"; }
(cd "$TMP" && zigcc -target x86_64-windows-gnu -municode -O2 -s -Wl,--subsystem,windows duely_launcher.c duely.res -o Duely.exe)
(cd "$TMP" && zigcc -target aarch64-windows-gnu -municode -O2 -s -Wl,--subsystem,windows duely_launcher.c duely.res -o Duely-arm64.exe)
cp "$TMP/Duely.exe" "$TMP/Duely-arm64.exe" "$HERE/Duely.cmd" "$HERE/install.ps1" "$OUT/"
echo "Built $OUT/Duely.exe (x64) and Duely-arm64.exe, version $VERSION"
