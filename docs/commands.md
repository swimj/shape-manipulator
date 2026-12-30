# sm command examples

These examples use the installed CLI. Some start agents, publish changes or
grant access. Use only for authorized work. For development, follow the
[scratch setup](../AGENTS.md#development-and-tests) and use `uv run --frozen sm`
in that shell. Keep credentials and raw output private.

Single-instance commands use `SM_HOME` (an explicit folder), then `-i`/`--instance`, then
`SM_INSTANCE`, then the only instance under `~/.shape-manipulator` (root overridable with `SM_ROOT`).
The flag and `SM_INSTANCE` accept an exact name or a unique prefix. Exact names win.
An ambiguous prefix lists its matches and an unknown name fails. The chief shell accepts
only its own name or a prefix unique at launch. Generated commands and stored artifacts
use full names. `sm init <project>` takes the new name literally.

## Instance and project commands

```sh
sm -i <project> dispatch --once  # send eligible approved packets out
sm -i <project> config           # show effective implementer settings and their Codex catalog choices
sm -i <project> config policy.handoff_lanes 3  # allow three concurrent review hand-offs
sm -i <project> config policy.chief_live_notices true  # opt in on the next terminal launch or resume
sm -i <project> config policy.chief_permission_mode manual  # start the chief in manual on launch or resume
sm -i <project> config policy.research_agent codex  # default for new background questions
sm -i <project> config policy.research_thread_model MODEL --effort high  # new interactive threads
sm -i <project> config implementer.model MODEL
sm -i <project> efforts --since YYYY-MM-DD --json  # hand-offs by model and effort
sm config --all-instances implementer.service_tier fast --until 23:59  # restore each instance's own pin at 23:59
sm -i <project> harvest --once   # record outcomes, restack review children and check for conflicts after merges
sm -i <project> feedback <handle> "<message>"  # ask about or check a merge, or give feedback on an open PR
sm -i <project> hand-back <handle> # return a joined hand-off after review
sm -i <project> rebase <handle>  # rebase an unjoined hand-off PR or retry a stop
sm -i <project> land <pr> [<pr> ...]  # handles, numbers or links with open parents. Use one for --cancel
sm -i <project> complete-merges  # write pending summaries in merge order
sm -i <project> check-merges     # check recorded merges once, independently of harvest
sm -i <project> dismiss-check <seq>  # dismiss an outstanding check from sm status
sm -i <project> call chief_refresh  # publish the code copy for research and report its commit
sm -i <project> call sync_schedule at=2027-01-08T10:00:00-05:00  # set or move the next sync
sm -i <project> sync             # start a sync or find the open one
sm -i <project> call sync_set_interval days=14  # agree on a two-week interval
sm -i <project> work             # board of open work
sm -i <project> notices --after 0 --json  # read the first Inbox page
sm -i <project> worktree-cleanup --preview  # next batch and reasons
sm -i <project> attach <packet>  # join its recorded thread by handle or full id
sm -i <project> runs             # headless runs and hourly chief usage, including code reads
sm -i <project> spend            # Claude spend trends and merge efficiency (--days N --by day|week)
sm -i <project> chief-tokens     # main chief context and estimated cost (--days N, --calls, --json)
sm -i <project> record-chief     # collect usage and backfill chief transcript measurements
sm -i <project> research-thread open "Storage options" --framing-file question.md --ref index.md
sm -i <project> research-thread open "Storage options" --idle  # start from the terminal
sm -i <project> research-thread open "Analytics" --framing-file question.md --browser
sm -i <project> research-thread browser <id>  # enable on the next terminal join
sm -i <project> research-thread list  # first-turn states, titles and join commands
sm -i <project> research-thread servers [<id>]  # available names and optional thread grants
sm -i <project> research-thread allow <id> notes  # apply at the next terminal join
sm -i <project> research-thread remove <id> notes
sm -i <project> research-thread open "Search notes" --framing-file question.md --allow-server notes --unattended
sm -i <project> research-thread close <id>  # stop and retire an unjoined session
sm -i <project> call research_ask 'question=Which options are supported?' agent=codex
sm -i <project> call research_get id=q-37  # read the question and sourced report
sm -i <project> tick reviewer    # review lessons eligible for a proposal
sm -i <project> wiki-rebuild     # record the same comparison as the weekly job
sm -i <project> wiki-rebuild --apply  # review and apply the diff to compactor-maintained pages
sm -i <project> wiki-rebuild --apply --yes  # add --allow-removals if removing more than half the pages
sm -i <project> wiki-unwrap      # review and unpack a page map stored in index.md (--yes skips the prompt)
sm init <project> [--port N]     # create an instance; ports auto-increment from 8737
sm instances                     # list instances and MCP URLs
sm -i <project> serve            # that instance's MCP server at http://127.0.0.1:<port>/mcp
sm -i <project> rebuild-index    # drop the index and replay the log
sm -i <project> verify           # replay into a scratch DB and compare with the live index
sm -i <project> mcp-config <role> [--name sm-<project>]   # client config (contains the token)
sm -i <project> add "idea"       # intake as the chief role
sm -i <project> handoff --summary "Finding" --body-file brief.md --source "Codex thread"  # hand-in for review
sm -i <project> status           # overview of open work and what needs you (--json for raw)
sm -i <project> collect          # pull approved app lists and confirm saved IDs
sm -i <project> call <handle> k=v   # local handles, --role to pick the role
sm -i <project> events --payload # tail the event log
```

## Working on settings

See [configuration and restart rules](spec.md#config-shape-manipulatorprojectconfigtoml)
and [batch saves](spec.md#saving-a-settings-batch). Keep role pairs together
in `config.ROLE_DEFAULTS`. Record outgoing defaults in
`policy_cleanup.EARLIER_DEFAULTS`. Only clear listed matches on Justin's
word through the approved tool with `config cleanup --if-current REVISION
--remove KEY`, repeating `--remove` for each choice.

Keep public settings in `settings_view.py` and use `settings_view.SHAPER_RULES`
and `config.parse_shaper_rule` for single and batch edits. Use
`Config.may_propose` for both context and enforcement.

## Packet commands

For [execution and landing](spec.md#packet-lifecycle), use
`NEEDS_HANDOFF_LANE` for ordinary capacity checks. For shelving and dropping
take the harvester lock then `implementer.exclusive_thread`. Check the
revision under the writer after external reads.

Use `Restack.recognize_rebase` in harvest, rebase requests, background
landing and new feedback requests. Use `Restack.landing` for restacks,
landing and feedback. Retry a stopped rebase on approval through
`Restack.request` with the approved head. Use `squash.Merge.step` for
head-matched squash and fetched-base confirmation. Pin rewrites to the
inspected SHA with an explicit lease and stop on rejection.

## Client tests

In `macos/`, use `ProjectViewState.openPacket(_:)` for navigation by ID,
`replies.py` for shared blocked states and `SharedSSH` in `Snapshot.swift`
for short commands. Keep Chief separate. Check SSH timings under
`local.shape-manipulator.monitor`, category `ssh`, in the laptop's unified
log. Keep proxy details out of connection logs. Check icon sizes with
`tests/test_mac_icon.py`.

Use `uv run playwright install chromium --only-shell` for the phone browser
tests. Run `uv run pytest tests/test_client_phone.py tests/test_phone_browser.py tests/test_phone_chat.py`
with disposable projects and fake Claude. Set `SM_PHONE_SCREENSHOTS=output/playwright` for
phone-sized light and dark captures. Run `uv run pytest tests/test_client_push.py tests/test_phone_push.py`
for the fake push service, worker and hosted chat. Set `SM_PHONE_SINGLE_PROCESS=1`
if the macOS sandbox blocks Chromium's process rendezvous.

For the Mac service client use the disposable mini in `tests/test_mac_client.py`.
Only its test build accepts HTTP loopback. Exercise slow paths, buffering,
replay and upgrade restarts in `tests/test_mac_recovery.py` and the named
[release checks](releasing.md). Keep the silent-stream Work case in the runner.

Keep temporary paths short for Mac sockets. One pytest run shares only
the Swift build cache, module cache and loopback port allocations under a
private `/tmp` directory. Use a bound socket through startup where possible.
Use `loopback.free_port()` for a configured port that must survive an outage.
Each Mac test has its own home and services. Launch a fresh client process
and wait for service readiness before sending input that requires a connection.
