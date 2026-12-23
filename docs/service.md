# Run a personal app on the mini

A project can opt into one server per instance. Deploys are explicit. Merging
a PR leaves the running app alone. The project owns its build, local listener,
readiness check and data safety procedures.

## 1. Commit a runbook

Ask the chief to file a packet in the project for the runbook. Include
retirement of any existing LaunchAgent, installer or other launcher. Document
how to preserve the app's data and stop the old job before the first managed
deploy so two processes can't compete for the same port.

For example, add `ops/service.toml` and the executable scripts it calls to the
project's base branch. Replace the example commands and port with the app's.

```toml
version = 1
build = ["./bin/build"]
start = ["./bin/server", "--host", "127.0.0.1", "--port", "8110"]
env = { APP_MODE = "local" }

[health]
url = "http://127.0.0.1:8110/ready"
timeout_seconds = 20

[[pre_deploy]]
command = ["./bin/backup"]

[[pre_deploy]]
command = ["./bin/migrate"]
blocking = true
```

- `build` and `start` are required argument arrays. Run the server in the
  foreground and bind only to loopback. launchd supervises this process.
  Use an executable script for pipelines, variable expansion or several commands.
  sm passes arguments literally. Keep secrets out of the repository and logs.
- `env` is an optional table of string values. All commands run as the login
  user in the release directory. sm passes the login's `HOME`, `USER`, `LOGNAME`,
  `TMPDIR`, `LANG` when set, absolute directories from `PATH`, and the runbook
  values. The LaunchAgent gets the PATH captured by `install-launchd`. Use
  explicit paths for tools if the deploy shell's PATH differs.
- sm sets `SM_SERVICE_COMMIT` to the full SHA, `SM_SERVICE_DATA_DIR` to the
  persistent data directory and `SM_SERVICE_LOG_DIR` to the log directory.
  Names beginning with `SM_SERVICE_` are reserved. Use the data directory for
  the database and backups. A release directory is disposable once it ages out.
- Supply exactly one health probe. Use `url` for an HTTP GET on `127.0.0.1`,
  `localhost` (IPv4) or `[::1]`. A 2xx response passes. sm ignores proxies and
  never follows redirects. Or replace `url` with `command = ["./bin/check"]`
  for a command that exits zero when ready. Check the running server, including
  the expected commit where possible. sm retries until the positive
  `timeout_seconds` expires (default 15). The job must also be running.
- Optional `[[pre_deploy]]` commands run in order after the build **while the
  old server is still running**. A failure stops deployment before the switch.
  Only set `blocking = false` for a step whose failure can safely produce a
  warning and continue. Design backups and migrations for concurrent access
  and for the old release to remain usable. A script that changes data must
  handle its own errors. **Rollback switches code only.** sm never restores a
  backup, reverses a migration or runs these steps during rollback.

## 2. Enable the job

In the Mac app, the connection selected in Preferences handles Chief chat, project reads,
packet decisions, hand-in reviews and settings saves, including runbook edits,
resets and the optional restart of the project's `sm serve` process. To use
the [private client service](../README.md#private-client-service), verify the
same mini over SSH. Grant the Mac write access on the mini for settings
changes. Independently, `sm client grant-chat DEVICE_ID` lets this Mac ask
Chief to run commands in every project. Once verified, the Mac can use the
service without SSH. A failed request stays on that connection. The Mac reports
the save and restart results separately. Deploying or restarting the app
described by the runbook is a separate operation.

Check the [project checkout and base branch](onboarding.md). After the
runbook merges, tell the chief to set `service.runbook` and approve the edit.
You can also set **Settings → Managed service → Runbook path** or run

```sh
sm -i demo config service.runbook ops/service.toml
```

Use a nonempty path relative to the repository root with no `..` components.
sm warns if it can't verify a regular file on the last fetched base branch
or its local fallback. If warned, check the path and refresh the base before
deploying. The setting is saved even if verification fails.

The server reads the setting on next use. The chief needs a reload for the
service tools. Hosted Chief reloads them automatically when idle. For the terminal chief, exit
and run `sm -i demo chief --continue`.

Installing the job is a separate step outside the chief's tools. From the
mini's desktop login, use the pinned installation to run

```sh
sm -i demo install-launchd
```

The service job waits for a release. Each deploy fetches the configured branch
from origin and exports the committed files with `git archive`. Include every
build input in that archive. There is no Git working copy metadata or local
untracked content. The runbook must be a regular file without symlinks.
Leave `.sm-runbook.toml` free for sm's copy. Only deploy code you trust to run
with your login's filesystem access.

## 3. Operate and recover

Tell the chief “ship it” for the latest merged code or “deploy 71a224d” for
a specific commit. You can also ask it to restart the current release or
roll back. The chief waits for your explicit word for each change. It can
read status and logs at any time. Both investigators can read the combined
log without access to your app's data or releases.

The chief tells you the deploy commit and short subject. It can schedule a
check for the result while you're waiting. Deploy, restart and rollback outcomes
also appear in the next [catch-up](spec.md#chief-catch-up), even if you used
the CLI. A second change while one is running is refused.
On failure the chief reports the step, reason, any automatic rollback and
the last relevant log lines. You can also use the terminal commands below.

```sh
sm -i demo service deploy
sm -i demo service deploy --commit 71a224d
sm -i demo service status
sm -i demo service logs -n 80
sm -i demo service restart
sm -i demo service rollback
sm -i demo status
```

The optional SHA must be reachable from the fetched tip. Every attempt builds
in its final directory under `<instance>/service/releases/<sha>-<start-seq>/`,
even for a repeat SHA. sm switches `service/current` atomically, restarts only
the service job and checks health. A failed switch to a new version restores
the old pointer, restarts the old server and checks it with its saved runbook.
A failed first start leaves no current release. Failures exit nonzero, appear
in status and invoke `policy.notify_command` when configured.

`logs` tails the combined build, step and server output in
`service/logs/service.log` (default 40 lines). `restart` repeats the launch
and health check. `rollback` swaps the current and previous healthy builds
without fetching. Only one mutating operation can run per instance. A
successful deploy keeps three release directories including current and
previous. It never prunes `service/data/` or `service/logs/`.

If an interrupted switch leaves an unconfirmed release, ask the chief to roll back or run
`sm -i demo service rollback` to return to the last confirmed version.
To retire the server, ask the chief to clear the runbook, clear it in
Settings or run `sm -i demo config service.runbook --clear`. This removes
the entire `[service]` table. Run `sm -i demo install-launchd` to stop and
remove the job while keeping the service directory intact.
