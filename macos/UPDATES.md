# Mac app updates: one-time setup

The mini serves the Mac app ZIP and a signed Sparkle feed over private HTTPS (Tailscale Serve). The app reads project snapshots through the private client service or SSH. Publishing an app update is independent of installing a version of `sm` on the mini. The release procedure is in [the release guide](../docs/releasing.md). Everything below is already set up on the current mini.

## Signing key

Sparkle verifies the feed and each archive with an Ed25519 key. Installed apps trust its public half, so keep the same key for good and keep a secure backup. To create it the first time, from Justin's account:

```sh
macos/sparkle.sh dist/sparkle-tools
dist/sparkle-tools/bin/generate_keys --account shape-manipulator
```

See [Sparkle's signing documentation](https://sparkle-project.org/documentation/).

## Release account

Releases run as the standard account `smrelease`, so the signing key stays out of Justin's Keychain.

1. From Justin's account, run `macos/setup-release-key.sh`. It asks for administrator authorization, creates `smrelease` if needed (enter its new password when asked) and exports the signing key to `~smrelease/.sm-signing`. Approve Sparkle's Keychain export.
2. Allow `ssh smrelease@localhost` from Justin's account with an authorized key, and enable Remote Login for it.
3. As `smrelease`: clone this repo to `~/shape-manipulator`, install `uv`, and log `gh` in with `gh auth login --with-token` using a fine-grained token for this repo with contents write access. Renew the token the same way when it expires.

## Update site

Keep the feed and ZIPs at their existing address under `/shape-manipulator/`
on the mini when you [give the client service its own Tailscale name](../README.md#private-https-from-another-device).
Installed apps have the feed URL built in.

The feed and ZIPs live in `smrelease`'s `~/Library/Application Support/Shape Manipulator Updates/site`. From an administrator account, serve that directory at the path the apps are built with:

```sh
sudo tailscale serve --bg --set-path /shape-manipulator "/Users/smrelease/Library/Application Support/Shape Manipulator Updates/site"
tailscale serve status
```

With the sandboxed macOS Tailscale client, serve the directory with a loopback static web server and forward its port with Serve instead. See [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve). The feed URL is the default in `macos/release-on-mini.sh`; changing it means existing apps must be reinstalled by hand. From the laptop on the tailnet, `curl -fsS <feed url>` should return the signed XML.

## Laptop

To install the first updater-enabled release, download the ZIP from its GitHub Release, quit any older app, and move the extracted app to Applications.

At launch and every four hours, the running app quietly asks Sparkle to check the feed. A newer eligible release shows an **Update available** button in the toolbar. If the feed is unreachable or the app is current, the button stays hidden. Click the button to review the release and choose whether to download and install it. To check manually, choose **Shape Manipulator → Check for Updates…** while on the tailnet.
