# Running an instance at login

Use the pinned installation of `sm` from a terminal logged in as the mini's desktop user. Configure the project repository and base branch, authenticate the standalone Claude and Codex CLIs and `gh`, and keep the mini awake for timer firings. LaunchAgents start in the GUI login session.

Stop the manually started MCP server for this instance before switching it to launchd. Allow any active role runs to finish. The installer records the Python executable and the absolute directories on its PATH in the instance's `launchd-sm` script. New plists invoke that script. Credentials stay in their usual configuration or keychain.

```sh
sm -i csa install-launchd --render-only /tmp/csa-launchagents
sm -i csa install-launchd
```

The command prints the installed plist paths. Each label includes the instance directory's name and a digest of its absolute path. The agents live in `~/Library/LaunchAgents/`. The server starts at login and restarts if it exits.

### Optional private client service

Use the desktop user's pinned install. Stop a foreground `sm client serve`
before installing. These commands manage one job for the whole project root.

```sh
sm client install --render-only /tmp/sm-client-preview
sm client install
sm client status
sm client restart
```

The `.client` job uses the root's path digest, sets `SM_ROOT` and invokes
the launcher under `$SM_ROOT/.client/`. Its default log is
`~/.shape-manipulator/.client/launchd.log`. If status fails, check the log,
the configured loopback port and the plist path printed by the installer.
Reinstall after changing the Python or tool paths. `sm upgrade --finish`
refreshes the installed job once, independently of per-project role locks.
Device hashes, grants, request receipts and update history stay in place. See the
[private HTTPS setup](../../README.md#private-client-service) for Serve and device access.

### Project jobs

An optional [managed project service](../../docs/service.md) has its own
`.service` label. The job uses `service/launch` and stays alive while
`service/current` points at a release. Run `sm -i <project> service deploy`
to build and start the first release. Use `sm -i <project> service restart`
to restart the app and check its health. Its output goes to
`service/logs/service.log` under the instance. Restarting `sm serve` leaves
the app running.

A go wakes dispatch immediately, with a five-minute timer as fallback. Harvest runs every 60 seconds by default. To change it, set `harvest_interval_seconds` under `[policy]` in the instance's `config.toml` to a whole number of at least 30. Run `sm -i <project> install-launchd` to apply the setting. `sm upgrade --finish` also reloads a changed timer.

The separate `check-merges` job runs every minute. It follows checks on
recorded merges and looks for passes that resolve failures. It uses its own
lock and needs the same project `gh` login as harvest. Run
`sm -i <project> check-merges` for a manual pass.

The `collect` job checks [approved app collections](../../docs/collections.md)
every five minutes. Run `sm -i <project> collect` for a manual pass. Both paths
lock each list independently and confirm saved entries with the app.

The shaper checks for signals every minute and after server writes. Its custodial pass runs daily. Upgrading an instance with the old three-hour default installs the daily job. A custom legacy interval carries over. Set `policy.shaper_custodial_interval_hours` to override it.

The same minute job checks the chief's next sync time. An elapsed appointment sends one
“Sync due” notice to the connected chief, even when the project has no shaping work.

The compactor checks every ten minutes for a request, the batch threshold, or pending work due for the daily pass. A separate job runs the independent wiki comparison weekly. The instance's `runs/launchd-*.log` files hold job output.

The `research` job checks the chief’s question queue every minute. It runs one question
under the instance’s research lock. Read the outcome with `sm call research_get id=q-37`
using the ID from `sm status`.

The weekly `reviewer` job runs `sm tick reviewer` under its own role lock. It starts Claude
only when there is an active lesson eligible for a proposal. Setup and upgrade provision its
private MCP token. Review pending proposals with the chief or `sm status`.

The `chief-usage` job runs `sm record-chief` hourly. It picks up open and resumed chief sessions. If you keep Claude Code history in a custom `CLAUDE_CONFIG_DIR`, install the jobs with that variable set. Run `sm -i <project> runs` to see each interval's tokens, estimated cost and code reads.

The chief host LaunchAgent (`chief-host`) uses the same Claude configuration directory
and the desktop login's Keychain. Start the first conversation in Chief. From then on
the project's `sm serve` checks at login and every five seconds for a missing host.
It kickstarts the same job after a crash or an idle reload, including an upgrade.
Reload waits for the turn and any pending approvals to finish. A detached host
stays running unless you set a timeout. Stop and timeout expiry leave it down.
Use `sm -i <project> chief-host --status` to inspect the running version, session
and readiness or the last stop. After three failed attempts, check the reason
in chat or status, correct the problem and choose **Resume**.

A forced kickstart would terminate the conversation. If an upgrade defers a changed
chief host job definition, press **Stop** in the Mac app when the chat is idle
and run `sm -i <project> install-launchd` to load that definition.

Reinstall after changing a schedule, executable location, or tool PATH. A schedule change reloads the affected job. A path change takes effect the next time a job starts through the launcher. `sm upgrade` also restarts each server after active role runs finish.

macOS can announce new LaunchAgents at first install. Older plists with Python in `ProgramArguments` stay registered while they still match the installation. Each switches to the launcher the next time it needs reloading, which macOS may announce. Subsequent interpreter or PATH changes only update the instance script.

Route edits take effect on next use. To restart the managed server after a change
to a startup setting such as a role token, add `--restart` to any `sm config` key.
For example, `sm -i <project> config implementer.model --restart` waits for active work to
finish, restarts the server and wakes the dispatcher.
To inspect a job or restart an idle timer, substitute its printed label.

```sh
launchctl print "gui/$(id -u)/$label"
launchctl kickstart -k "gui/$(id -u)/$label"
```

To retire a job, run `launchctl bootout "gui/$(id -u)/$label"`, then move that label's plist out of LaunchAgents. Repeat for this instance's other labels to retire its timers. The store and run history remain in the instance directory.
