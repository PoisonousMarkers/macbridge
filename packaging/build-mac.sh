#!/bin/bash
# Builds MacBridge.app and MacBridge.dmg on a Mac (GitHub's build runs this).
# Needs Xcode's command line tools and:  pip install -r requirements-mac.txt pyinstaller
# It deletes nothing: start from a clean checkout, or clear build/ and dist/
# yourself before building again.
set -euo pipefail
cd "$(dirname "$0")/.."
PY="${PYTHON:-python3}"
mkdir -p build dist

# Without a stated target the compilers stamp the helpers for the macOS of the
# build machine, and they then refuse to start on anything older. macOS 14 is
# the oldest that capture.swift and the bundled Python both support.
echo "== native helpers"
xcrun swiftc -O -swift-version 5 -target arm64-apple-macos14.0 capture.swift -o build/mbcapture
xcrun clang -fobjc-arc -O2 -mmacosx-version-min=14.0 -framework Foundation -framework CoreGraphics display.m -o build/mbdisplay

echo "== icon"
ICONSET=build/MacBridge.iconset
mkdir -p "$ICONSET"
for size in 16 32 128 256 512; do
  sips -z $size $size macbridge.png --out "$ICONSET/icon_${size}x${size}.png" >/dev/null
  sips -z $((size * 2)) $((size * 2)) macbridge.png --out "$ICONSET/icon_${size}x${size}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET" -o build/MacBridge.icns

echo "== app"
"$PY" -m PyInstaller --noconfirm --distpath dist --workpath build/pyinstaller packaging/mac.spec

# Without a paid Apple developer certificate the app can only be signed "ad
# hoc". That is enough for macOS to remember its permissions between launches
# of the same build, but Gatekeeper still warns on first open.
echo "== sign (ad hoc)"
# A checkout inside an iCloud-synced folder (Documents, Desktop) gets Finder
# attributes on the bundle, and codesign refuses to sign over them.
xattr -cr dist/MacBridge.app
codesign --force --deep --sign - dist/MacBridge.app
codesign --verify --deep dist/MacBridge.app

echo "== disk image"
STAGE="$(mktemp -d)/MacBridge"
mkdir -p "$STAGE"
cp -R dist/MacBridge.app "$STAGE/"
ln -s /Applications "$STAGE/Applications"
hdiutil create -volname MacBridge -srcfolder "$STAGE" -ov -format UDZO dist/MacBridge.dmg >/dev/null
ls -lh dist/MacBridge.dmg
