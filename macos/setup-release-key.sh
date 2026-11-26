#!/bin/sh
# Run from Justin's account so Sparkle can request the existing login Keychain item.
set -eu
cd "$(dirname "$0")/.."
sudo -v
if ! id smrelease >/dev/null 2>&1; then
    sudo sysadminctl -addUser smrelease -fullName 'Shape Manipulator Releases' -password -
fi
dest=/Users/smrelease/.sm-signing
sudo install -d -o smrelease -g staff -m 700 "$dest"
if sudo test -e "$dest/ed25519.key"; then
    echo "The release account already has a signing key; refusing to replace it." >&2
    exit 1
fi
umask 077
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
macos/sparkle.sh "$tmp/sdk"
keys="$tmp/sdk/bin/generate_keys"
"$keys" --account shape-manipulator -p > "$tmp/public.key"
"$keys" --account shape-manipulator -x "$tmp/ed25519.key"
sudo install -o smrelease -g staff -m 600 "$tmp/public.key" "$dest/public.key"
sudo install -o smrelease -g staff -m 600 "$tmp/ed25519.key" "$dest/ed25519.key"
