#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
if [ "$#" -ne 0 ] && { [ "$#" -ne 3 ] || [ "$1" != --updates ]; }; then
    echo "usage: macos/build.sh [--updates https://host/path/appcast.xml public-key]" >&2
    exit 2
fi
mkdir -p dist
stage=$(mktemp -d dist/.macos-build.XXXXXX)
trap 'rm -rf "$stage"' EXIT
app="$stage/Shape Manipulator.app"
mkdir -p "$app/Contents/MacOS"
mkdir -p "$stage/Tangram.iconset" "$app/Contents/Resources"
xcrun swift -module-cache-path "$stage/cache" macos/Tangram.swift "$stage/icon.png"
for size in 16 32 128 256 512; do
    for scale in 1 2; do
        suffix=""
        if [ "$scale" = 2 ]; then suffix="@2x"; fi
        pixels=$((size * scale))
        sips -z "$pixels" "$pixels" "$stage/icon.png" --out "$stage/Tangram.iconset/icon_${size}x${size}${suffix}.png" >/dev/null
    done
done
icon="$app/Contents/Resources/Tangram.icns"
if ! iconutil -c icns "$stage/Tangram.iconset" -o "$icon"; then
    if [ "$#" -eq 3 ]; then
        echo "error: --updates requires the full Tangram icon from iconutil" >&2
        exit 1
    fi
    echo "warning: iconutil failed. Building the development icon from the 1x images." >&2
    # tiff2icns reads the pixel sizes directly, without a LaunchServices iconset lookup.
    tiffutil -catnosizecheck "$stage"/Tangram.iconset/*[0-9].png -out "$stage/Tangram.tiff"
    tiff2icns "$stage/Tangram.tiff" "$icon"
fi
if [ ! -s "$icon" ]; then
    echo "error: no Tangram.icns was produced" >&2
    exit 1
fi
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
        "$@" macos/Snapshot.swift macos/SnapshotRefresh.swift macos/Markdown.swift macos/ChiefChat.swift macos/ProjectSettings.swift macos/ShapeMonitor.swift -o "$stage/$arch"
done
lipo -create "$stage/arm64" "$stage/x86_64" -output "$app/Contents/MacOS/ShapeMonitor"
codesign --force --sign - "$app"
ditto -c -k --keepParent "$app" "$stage/Shape Manipulator.zip"
if [ -d "dist/Shape Manipulator.app" ]; then
    mv "dist/Shape Manipulator.app" "$stage/previous.app"
fi
mv "$app" "$stage/Shape Manipulator.zip" dist/
echo "dist/Shape Manipulator.app"
