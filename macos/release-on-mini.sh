#!/bin/sh
# Run in the release account's clean checkout of the selected GitHub tag.
set -eu
tag=${1:?usage: release-on-mini.sh vX.Y.Z [https://host/path/appcast.xml]}
feed_url=${2:-https://mini.tailcd85d4.ts.net/shape-manipulator/appcast.xml}
cd "$(dirname "$0")/.."
version=$(awk -F '"' '/^version = / {print $2; exit}' pyproject.toml)
test "$tag" = "v$version"
test "$(git rev-parse HEAD)" = "$(git rev-parse "$tag^{commit}")"
test -z "$(git status --porcelain)"
keydir="$HOME/.sm-signing"
site="$HOME/Library/Application Support/Shape Manipulator Updates/site"
assets="dist/releases/$tag"
zip="$assets/Shape-Manipulator-macOS.zip"
wheel="$assets/shape_manipulator-$version-py3-none-any.whl"
mkdir -p dist/releases
if [ ! -d "$assets" ]; then
    stage=$(mktemp -d dist/releases/.build.XXXXXX)
    trap 'rm -rf "$stage"' EXIT
    macos/build.sh --updates "$feed_url" "$(cat "$keydir/public.key")"
    codesign --verify --deep --strict 'dist/Shape Manipulator.app'
    cp 'dist/Shape Manipulator.zip' "$stage/Shape-Manipulator-macOS.zip"
    uv build --wheel --out-dir "$stage"
    mv "$stage" "$assets"
fi
if ! gh release view "$tag" --repo swimj/shape-manipulator >/dev/null 2>&1; then
    gh release create "$tag" --repo swimj/shape-manipulator --verify-tag --generate-notes "$wheel" "$zip"
fi
python3 macos/publish_update.py "$tag" "$feed_url" "$site" "$zip" --signing-dir "$keydir"
