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
repo=swimj/shape-manipulator
if published_assets=$(gh release view "$tag" --repo "$repo" --json assets --jq '.assets[].name'); then
    release_exists=true
else
    release_exists=false
fi
has_asset() {
    printf '%s\n' "$published_assets" | grep -Fxq "${1##*/}"
}

set -- "$tag" "$site/appcast.xml"
if [ -f "$zip" ] || has_asset "$zip"; then
    set -- "$@" --resume
fi
app=$(python3 macos/app_release.py "$@")

mkdir -p "$assets"
stage=$(mktemp -d dist/releases/.build.XXXXXX)
trap 'rm -rf "$stage"' EXIT
# Keep the first complete build for this tag if two attempts overlap.
if [ ! -f "$wheel" ]; then
    uv build --wheel --out-dir "$stage"
    mv -n "$stage/${wheel##*/}" "$wheel"
fi
set -- "$wheel"
if [ "$app" = publish ]; then
    if [ ! -f "$zip" ]; then
        macos/build.sh --updates "$feed_url" "$(cat "$keydir/public.key")"
        codesign --verify --deep --strict 'dist/Shape Manipulator.app'
        cp 'dist/Shape Manipulator.zip' "$stage/${zip##*/}"
        mv -n "$stage/${zip##*/}" "$zip"
    fi
    set -- "$@" "$zip"
fi
if [ "$release_exists" = false ]; then
    gh release create "$tag" --repo "$repo" --verify-tag --generate-notes "$@"
else
    for asset do
        if ! has_asset "$asset"; then
            gh release upload "$tag" --repo "$repo" "$asset"
        fi
    done
fi
if [ "$app" = publish ]; then
    python3 macos/publish_update.py "$tag" "$feed_url" "$site" "$zip" --signing-dir "$keydir"
fi
