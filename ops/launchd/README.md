# Running an instance at login

Use the pinned installation of `sm` from a terminal logged in as the mini's desktop user. Configure the project repository and base branch, authenticate the standalone Claude and Codex CLIs and `gh`, and keep the mini awake for timer firings. LaunchAgents start in the GUI login session.

Stop the manually started MCP server for this instance before switching it to launchd. Allow any active role runs to finish. The installer records the Python executable from this installation and the absolute directories on its PATH. Credentials stay in their usual configuration or keychain.

```sh
sm -i csa install-launchd --render-only /tmp/csa-launchagents
sm -i csa install-launchd
```

The command prints the installed plist paths. Each label includes the instance directory's name and a digest of its absolute path. The agents live in `~/Library/LaunchAgents/`. The server starts at login and restarts if it exits. Dispatch runs every five minutes, harvest every ten, and shaping follows `policy.shaper_interval_hours`. The compactor checks every ten minutes for a request, the batch threshold, or pending work due for the daily pass. A separate job runs the independent wiki comparison weekly. The instance's `runs/launchd-*.log` files hold job output.

Reinstall after changing a schedule, executable location, or tool PATH. An identical loaded definition stays in place. `sm upgrade` installs the newest release when it is newer than this install. It reinstalls each instance's LaunchAgents and restarts each server when its role runs are idle, so the server serves the new MCP handles. To inspect or restart one job, substitute its printed label.

```sh
launchctl print "gui/$(id -u)/$label"
launchctl kickstart -k "gui/$(id -u)/$label"
```

To retire a job, run `launchctl bootout "gui/$(id -u)/$label"`, then move that label's plist out of LaunchAgents. Repeat for this instance's other labels to retire its timers. The store and run history remain in the instance directory.
