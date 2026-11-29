#!/bin/bash
# Build Duely.dmg from a built Duely.app: open it, drag Duely to Applications.
# Uses only macOS's own hdiutil.
#
#   tools/packaging/build_dmg.sh path/to/Duely.app path/to/Duely.dmg
set -euo pipefail
APP="${1:?give the Duely.app to package}"
DMG="${2:?give the .dmg to write}"
[ -d "$APP/Contents/MacOS" ] || { echo "$APP is not an app bundle" >&2; exit 2; }
STAGE="$(mktemp -d)/Duely"
mkdir -p "$STAGE"
ditto "$APP" "$STAGE/Duely.app"
ln -s /Applications "$STAGE/Applications"
rm -f "$DMG"
hdiutil create -quiet -volname "Duely" -srcfolder "$STAGE" -fs HFS+ -format UDZO -imagekey zlib-level=9 "$DMG"
rm -rf "$(dirname "$STAGE")"
echo "Built $DMG ($(du -h "$DMG" | cut -f1))"
