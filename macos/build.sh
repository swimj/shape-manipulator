#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
if [ "$#" -ne 0 ] && { [ "$#" -ne 3 ] || [ "$1" != --updates ]; }; then
    echo "usage: macos/build.sh [--updates https://host/path/appcast.xml public-key]" >&2
    exit 2
fi
if [ ! -f macos/Tangram.icns ] || [ ! -s macos/Tangram.icns ]; then
    echo "error: macos/Tangram.icns is missing or empty. Restore it or run macos/make_icon.py." >&2
    exit 1
fi
mkdir -p dist
stage=$(mktemp -d dist/.macos-build.XXXXXX)
trap 'rm -rf "$stage"' EXIT
app="$stage/Shape Manipulator.app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
cp macos/Tangram.icns "$app/Contents/Resources/Tangram.icns"
plist="$app/Contents/Info.plist"
cp macos/Info.plist "$plist"
if [ "$#" -eq 3 ]; then
    version=$(awk -F '"' '/^version = / { print $2; exit }' pyproject.toml)
    python3 macos/update_config.py "$plist" "$version" "$2" "$3"
    macos/sparkle.sh "$stage/sparkle"
    mkdir -p "$app/Contents/Frameworks"
    ditto "$stage/sparkle/Sparkle.framework" "$app/Contents/Frameworks/Sparkle.framework"
    cp "$stage/sparkle/LICENSE" "$app/Contents/Resources/Sparkle-LICENSE"
    set -- -D SM_UPDATES -F "$app/Contents/Frameworks" -Xlinker -rpath -Xlinker @executable_path/../Frameworks
fi
for arch in arm64 x86_64; do
    xcrun swiftc -parse-as-library -O -module-cache-path "$stage/cache" -target "${arch}-apple-macosx14.0" \
        "$@" macos/Snapshot.swift macos/ClientService.swift macos/ConnectionLog.swift macos/ClientChanges.swift macos/ReadStore.swift macos/Workspace.swift macos/Inbox.swift macos/ClientUpdates.swift macos/Merges.swift macos/Banners.swift macos/SnapshotRefresh.swift macos/Markdown.swift macos/ChiefAttachments.swift macos/ClientChat.swift macos/ChiefOutbox.swift macos/ChiefChat.swift macos/ProjectSettings.swift macos/ShapeMonitor.swift -o "$stage/$arch"
done
lipo -create "$stage/arm64" "$stage/x86_64" -output "$app/Contents/MacOS/ShapeMonitor"
codesign --force --sign - "$app"
ditto -c -k --keepParent "$app" "$stage/Shape Manipulator.zip"
if [ -d "dist/Shape Manipulator.app" ]; then
    mv "dist/Shape Manipulator.app" "$stage/previous.app"
fi
mv "$app" "$stage/Shape Manipulator.zip" dist/
echo "dist/Shape Manipulator.app"
