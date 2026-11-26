# Mac app updates

GitHub Releases holds the wheel and Mac ZIP. The mini serves the same ZIP and a signed Sparkle feed over private HTTPS. The laptop checks when Justin chooses **Shape Manipulator → Check for Updates…**. SSH still carries project snapshots. Publishing a laptop update is independent of installing a version of `sm` on the mini.

## Set up the mini once

Choose a dedicated directory outside the dev checkout and all instance directories. The open-source macOS Tailscale client can serve that directory directly. With both Macs on the tailnet, run on the mini:

```sh
site="$HOME/Library/Application Support/Shape Manipulator Updates/site"
mkdir -p "$site"
sudo tailscale serve --bg --set-path /shape-manipulator "$site"
tailscale serve status
```

Use the HTTPS hostname reported by Serve. With the sandboxed macOS Tailscale client, serve the same directory using a loopback static web server and forward its port with Serve instead. See [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve).

From the framework repo, extract the pinned Sparkle tools and generate the dedicated Ed25519 key in the release user's Keychain:

```sh
macos/sparkle.sh dist/sparkle-tools
dist/sparkle-tools/bin/generate_keys --account shape-manipulator
```

Keep a secure backup of the signing key. Installed clients trust its public half. Use the same signing account and feed URL for subsequent releases. See [Sparkle's signing documentation](https://sparkle-project.org/documentation/).

## Build a release

Merge the app changes, bump the project version, and tag the tested commit as described in AGENTS.md. Build from a clean checkout of that tag on the mini. Set `feed_url` to the actual mini URL, including the Serve path. The following shell variables are reused in the publish step.

```sh
tag=$(git describe --exact-match --tags HEAD)
feed_url='https://MINI.TAILNET.ts.net/shape-manipulator/appcast.xml'
site="$HOME/Library/Application Support/Shape Manipulator Updates/site"

macos/sparkle.sh dist/sparkle-tools
public_key=$(dist/sparkle-tools/bin/generate_keys --account shape-manipulator -p)
macos/build.sh --updates "$feed_url" "$public_key"
cp 'dist/Shape Manipulator.zip' dist/Shape-Manipulator-macOS.zip
uv build --wheel
```

The release build embeds Sparkle, the public key, the HTTPS feed URL, and the version from `pyproject.toml`. The app bundle uses the existing ad-hoc macOS signature. Sparkle verifies the feed and the update archive with Ed25519. A plain `macos/build.sh` produces a development app without the update menu.

## Publish to GitHub and the update site

Once the annotated tag is on GitHub, publish the new release with its notes and both artifacts. From the same clean release checkout:

```sh
gh release create "$tag" --verify-tag --generate-notes \
    "dist/shape_manipulator-${tag#v}-py3-none-any.whl" dist/Shape-Manipulator-macOS.zip
python3 macos/publish_update.py "$tag" "$feed_url" "$site" dist/Shape-Manipulator-macOS.zip
```

The publisher downloads the ZIP from the published GitHub Release and compares it byte-for-byte with the local build. It signs and verifies the feed and archive, installs the versioned ZIP, then atomically replaces the feed. Each feed advertises the current release. Older ZIPs stay available for clients with an update in progress. Re-running the publish command with the same artifacts is safe. If publication is interrupted after the GitHub release, resume with the publish command alone.

On a tailnet-connected laptop, `curl -fsS "$feed_url"` should return the signed XML. For the first updater-enabled release, download the GitHub ZIP once, quit the older app, and move the extracted app to Applications. Later releases install through **Check for Updates…**.

## Unattended signing on the mini

Run `macos/setup-release-key.sh` once from Justin's account. It requests administrator authorization, creates the standard `smrelease` account if necessary, and exports the existing signing identity into its private home directory. Enter the new account password at the account-creation prompt. Approve Sparkle's export in Keychain. The installed clients keep trusting the same key.

For unattended publishing, use a checkout owned by `smrelease` and provision GitHub release access for that account. Build from the release tag using `public_key=$(cat "$HOME/.sm-signing/public.key")` in the build command above. Use a site directory owned by the release account. After publishing the GitHub release, run under that account over SSH or from a release job:

```sh
site="$HOME/Library/Application Support/Shape Manipulator Updates/site"
python3 macos/publish_update.py "$tag" "$feed_url" "$site" dist/Shape-Manipulator-macOS.zip \
    --signing-dir "$HOME/.sm-signing"
```

After the first successful publication there, use the administrator account to point the existing Tailscale Serve path at that populated directory. Keep the same HTTPS URL. Keep release credentials and the checkout used for signing under the release account.

For subsequent tagged releases, `macos/release-on-mini.sh "$tag" "$feed_url"` runs the build, GitHub publication, signing and feed publication steps together. Run one release at a time in the release checkout. The script retains the exact build artifacts for retries.
