#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
mkdir -p dist
stage=$(mktemp -d dist/.macos-build.XXXXXX)
trap 'rm -rf "$stage"' EXIT
app="$stage/Shape Manipulator.app"
mkdir -p "$app/Contents/MacOS"
for arch in arm64 x86_64; do
    xcrun swiftc -parse-as-library -O -module-cache-path "$stage/cache" -target "${arch}-apple-macosx14.0" \
        macos/Snapshot.swift macos/ShapeMonitor.swift -o "$stage/$arch"
done
lipo -create "$stage/arm64" "$stage/x86_64" -output "$app/Contents/MacOS/ShapeMonitor"
cp macos/Info.plist "$app/Contents/Info.plist"
codesign --force --sign - "$app"
ditto -c -k --keepParent "$app" "$stage/Shape Manipulator.zip"
if [ -d "dist/Shape Manipulator.app" ]; then
    mv "dist/Shape Manipulator.app" "$stage/previous.app"
fi
mv "$app" "$stage/Shape Manipulator.zip" dist/
echo "dist/Shape Manipulator.app"
