# Releasing

Every `vX.Y.Z` GitHub Release includes the Python wheel. Publish the first Mac app, then a
new ZIP and signed Sparkle feed when `macos/`, `src/shape_manipulator/overview.py` (snapshot
and heartbeat) or `src/shape_manipulator/activity.py` (snapshot activity) differ from the
tag in the mini's served feed. Wheel-only releases leave the feed offering the previous app.

App and server release numbers advance independently. Any app that accepts snapshot version N
works with any server emitting N while snapshot and heartbeat changes only add optional fields.
A breaking change to either response requires a snapshot version bump. Publish the matching
app first, then upgrade the server.

Cut a release only on Justin's go. These steps apply to every release, including
wheel-only releases. Stop on any command error. Never ask Justin to perform
or waive a hand check.

1. **Freeze the release.** Bump `version` in `pyproject.toml`, refresh `uv.lock`
   and squash-merge the PR into `main` after normal PR checks. Run the long
   release checks only after the merge. The PR's squash commit is the cut-off.
   An untagged version on `main` is fine. Let other merges continue. They go
   into the next release and never interrupt or restart these checks.

   On the mini, use a clean checkout outside the agent sandbox. Set `pr` to
   the merged PR number and save the full SHA with the release results.

   ```sh
   git fetch origin main
   cutoff=$(gh pr view "$pr" --json mergeCommit --jq '.mergeCommit.oid')
   git switch --detach "$cutoff"
   test "$(git rev-parse HEAD)" = "$cutoff"
   ```

2. **Run the full test suite and Mac recovery check once each on this SHA.**
   Use uv, Xcode Command Line Tools, the Codex CLI and the Codex desktop
   app. Clear any pytest filters. Install Chromium for the phone
   tests, then run the suite in two parts. Leave the two opt-in browser tests
   to their disposable environment and the ten shared recovery cases to the
   recovery runner. Keep the other five tests in `test_mac_recovery.py`.
   Point `artifacts` at the sm-dev project's artifact directory on the mini.
   Adjust the path for a relocated instance. Keep `--release-timing` on
   the ordinary suite only, so its coverage stays distinct from full runs
   and individual recovery checks.

   ```sh
   unset PYTEST_ADDOPTS
   uv run --frozen playwright install chromium --only-shell
   artifacts="$HOME/.shape-manipulator/sm-dev/artifacts"
   SM_RUN_ARTIFACTS="$artifacts" uv run --frozen pytest --release-timing -q -rs -n 4 --dist=loadgroup \
     --ignore=tests/test_browser_mini.py \
     --deselect=tests/test_mac_recovery.py::test_mac_sleep_wake \
     --deselect=tests/test_mac_recovery.py::test_mac_buffered_streams \
     --deselect=tests/test_mac_recovery.py::test_mac_work_during_silent_stream \
     --deselect=tests/test_mac_recovery.py::test_mac_no_stream_body \
     --deselect=tests/test_mac_recovery.py::test_mac_slow_loss \
     --deselect=tests/test_mac_recovery.py::test_mac_stream_silence \
     --deselect=tests/test_mac_recovery.py::test_mac_interrupted_replay \
     --deselect=tests/test_mac_recovery.py::test_mac_network_change \
     --deselect='tests/test_mac_recovery.py::test_mac_upgrade[upgrade]' \
     --deselect='tests/test_mac_recovery.py::test_mac_upgrade[overlap]'
   uv run --frozen python ops/test-research-browser.py --mini-only
   uv run --frozen ops/check-mac-recovery.py
   ```

   Check the new `$artifacts/test-times/timing-*/run.json` against the
   cut-off SHA. Expect both `source` and `coverage` to be `release` and
   `finished` to be true. The selected IDs are in `phases.jsonl`.
   Recording is best effort and does not affect pytest's status.

   Require a passing suite with exactly ten deselections in the first run
   and no skips in either part. Require **11/11 named recovery passes**,
   including the upgrade from the previous release. A failure, skip, crash,
   timeout or missing result blocks tagging and publication.

   **If a check fails**, fix it through a PR to `main`. Keep the same version
   if it was never tagged. Repeat step 1's checkout with the fix PR number.
   Its squash commit is the new cut-off and may include intervening merges.
   Run all of step 2 once on that SHA. Only that passing cut-off can be tagged.

3. **Tag the saved, tested SHA** after both checks pass, even if `main` has
   advanced. Substitute the release version for `vX.Y.Z`. Push only the tag.

   ```sh
   git tag -a vX.Y.Z -m vX.Y.Z "$cutoff"
   test "$(git rev-parse 'vX.Y.Z^{commit}')" = "$cutoff"
   git push origin vX.Y.Z
   ```

4. Build and publish from the `smrelease` account with its Sparkle signing key and `gh` login.
   Run `ssh smrelease@localhost 'cd ~/shape-manipulator && git fetch --tags &&
   git checkout vX.Y.Z && macos/release-on-mini.sh vX.Y.Z'`. The script prints its app decision.
   For a change outside the watched paths that needs a new app, run
   `SM_FORCE_APP=1 macos/release-on-mini.sh vX.Y.Z` inside that SSH command.
   Use the release account for every release. The feed publisher checks the GitHub ZIP byte for
   byte against its cached build, and builds aren't reproducible. Re-running the script is safe.
   If the `gh` token expires, ask Justin to renew it.
5. Justin upgrades live installs and the laptop app himself.

**Mac recovery check.** The runner prints elapsed time per scenario
and total wall time. The sleep and wake
scenario runs first and includes the shared Swift build. Up to three of
the six stream scenarios run together. The command runs network recovery,
both restart sequences and the previous-release upgrade one at a time.
The upgrade downloads the newest stable tag selected by `sm upgrade` from
GitHub. It runs the tagged service and Swift client, then the candidate.

Keep each scenario in its own pytest process with temporary projects,
a test credential store, loopback HTTP and simulated launchd jobs. Pass
each concurrent service its own bound socket. Build the unoptimized
Swift clients only inside the run's short `/tmp` directory. Keep tagged
and candidate builds separate. The runner sets its own build and module
paths and disables pytest plugin autoloading. Keep xdist flags on the
full-suite command and out of global pytest settings.

**Known limits.** The automated check cannot reproduce login Keychain approval
after an app update, real network and VPN switching, or actual system sleep.

`sm upgrade` marks every managed instance as upgrade pending before reinstalling. Each
dispatcher finishes its active runs and leaves new packets, replies and PR turns for the
new release. `sm upgrade --finish` polls all unfinished instances each round. As soon as
an instance's LaunchAgents are refreshed and all six role locks are free, it restarts the
server under those locks, clears that instance's mark and kicks its dispatcher.
It signals the installed version to the chief host once and reports why a handover
must wait. The host retries when idle. Never force-restart the host or wait for a turn or permission.
`sm status` shows the pause. Dispatch ignores marks from exited upgrade processes
and marks older than 24 hours.

One-time setup of the release account and the feed is in [macos/UPDATES.md](../macos/UPDATES.md).
