#!/bin/sh
# Extract the verified upstream framework and release tools into the given directory.
set -eu
dest=${1:?usage: sparkle.sh destination}
version=2.10.1
digest=1a856d2a9edb8e628de88121d7be04cf0e2167f8641650b78fca00b14244cf27
cache="$(dirname "$0")/../dist/sparkle"
mkdir -p "$cache" "$dest"
asset="Sparkle-$version.tar.xz"
archive="$cache/$asset"
if [ ! -f "$archive" ]; then
    tmp=$(mktemp "$cache/download.XXXXXX")
    trap 'rm -f "$tmp"' EXIT
    curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
        "https://github.com/sparkle-project/Sparkle/releases/download/$version/$asset" -o "$tmp"
    echo "$digest  $tmp" | shasum -a 256 -c - >/dev/null
    mv "$tmp" "$archive"
fi
echo "$digest  $archive" | shasum -a 256 -c - >/dev/null
tar -xf "$archive" -C "$dest" Sparkle.framework bin LICENSE
