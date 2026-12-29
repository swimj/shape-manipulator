# shape-manipulator

An event-sourced control plane that shapes intake into work packets for coding agents. See [AGENTS.md](AGENTS.md), [docs/vision.md](docs/vision.md) and [docs/spec.md](docs/spec.md).

The Chief is the project's general intelligence. You work with the same
Chief in Terminal, in a hosted chat shared by the Mac and phone apps, in
the review chat beside a proposal in Work, and in a sync in Codex.
The tools vary by interface.
The Chief records decisions only on your explicit word. Records and sync
gists help the other chats catch up without authorizing further action.

## Releases

Every `vX.Y.Z` release includes a Python wheel. Releases that update the Mac app or its snapshot and heartbeat sources also include the app ZIP. The mini runs the release Justin selects. Development and tests use the source checkout with a scratch instance. [GitHub Releases](https://github.com/swimj/shape-manipulator/releases) · [Release procedure](AGENTS.md#releasing)

## On the mini

To install a release on the mini, pin its tag explicitly. For example, `uv tool install git+https://github.com/swimj/shape-manipulator@v0.8.0` installs 0.8.0. To upgrade, run `sm upgrade`. It installs the newest release tag only if it is newer than the installed one. Then it refreshes every instance's LaunchAgents and restarts each server once its role runs are idle.

The pinned `sm` installation runs one instance per project. [Onboard an existing project](docs/onboarding.md) to configure its checkout, start the server and timers, seed the wiki and verify the instance.

Use a full name or a unique prefix with `-i`, `--instance` or `SM_INSTANCE`. If `csa` is the
only name starting with `c`, both `sm -i c status` and `SM_INSTANCE=c sm status` select it.
An exact name wins. Run `sm instances` to see the full names.

`sm -i <project> install-launchd` installs the server and timers. The hourly chief recorder adds tokens, estimated cost and code reads to `sm -i <project> runs` while the session is open. See [Operating the LaunchAgents](ops/launchd/README.md) for login, inspection, and upgrade steps.

The optional [private client service](#private-client-service) lets paired devices read every project. The [iPhone web app](#iphone-home-screen-app) shows what needs you and supports Chief chat, packet decisions, hand-in reviews and [Lock Screen notifications](#iphone-notifications). The Mac app uses the connection selected in Preferences for Chief chat, reads, live updates, packet decisions, hand-in reviews and settings saves.

The terminal chief (`sm -i <project> chief`) starts in `<instance>/chief-code/.shell/`
with links to the chief's writable `memory/` and the read-only published checkout at `current/`.
Without Bash it starts in `<instance>/chief-code/`. Trust the launch folder once.
On launch, sm moves an existing `chief-memory/` into `chief-code/memory/`.
If both contain files, sm keeps the active memory index and prints the path to the imported
tree beneath `memory/`. `chief --continue` also finds conversations
started from `chief-memory/`.

Project events leave an idle chief alone by default. When you next write in
Terminal or Mac Chief, even with an attachment, sm gives Claude a private
[catch-up](docs/spec.md#chief-catch-up) if anything changed. It takes no
separate model turn. Each conversation keeps its place through resume and
compaction. When you decide something in one of these chats, the other
picks up the decision and your reason the next time you write there. The catch-up
lists what needs you first, includes one-line merge summaries and counts
anything left out of its 4 KiB or 20 entries. Ask for
status whenever you want more. The chief keeps routine news quiet, checks
whether questions still need you and can schedule a check for a PR reply
or deployment you're waiting for.

To let project events start turns in the terminal, choose **Project Settings →
Chief → Live notices in the terminal** or run
`sm -i <project> config policy.chief_live_notices true`. Relaunch or resume
the terminal chief and accept Claude Code's channel prompt. Set it to `false`
to restore full catch-ups. Decisions from the other chat always wait for your
next message. Mac Chief always uses full catch-ups. Mac banners and Inbox
work independently.

Terminal and Mac chats start in Claude Code's auto mode on every launch and resume.
Choose **Project Settings → Chief → Starting permission mode** or run
`sm -i <project> config policy.chief_permission_mode manual` to start in manual.
Set it to `auto` to restore the default. If auto is unavailable, Claude Code
starts in manual. Settings changes and extra network hosts still need your approval.

Both the terminal chief and the chief host can run tests, builds, project CLIs,
Git reads and pipelines without approval. Bash and Monitor require Claude Code's
sandbox. Each launch gets a private `$SM_CHIEF_SCRATCH` directory with a detached
copy of the published commit, or an empty directory if there's no repo. For
example, the chief can run `cd "$SM_CHIEF_SCRATCH" && uv run pytest`. Refreshing
`current/` leaves the test copy pinned. Stopping the chief host or exiting the
terminal chief removes scratch and its caches. A resume starts clean.

The chief leaves source code alone, even in scratch. Code changes go through
packets. The shell can't write to the project, packet worktrees, published copies,
attachments or live instance state. Private settings and role credentials stay
unreadable. The shell pre-allows `pypi.org` and `files.pythonhosted.org` for fresh
Python installs and blocks GitHub. In auto mode, review the extra hosts requested
for each command. In manual mode the sandbox asks when the command connects.
Use `sm -i <project> chief --no-bash`
for one session or `sm -i <project> config policy.chief_shell false` for the
next terminal launch and the automatic hosted reload when idle.
Use `--allow-bash` to enable the shell for one launch or set the key to `true`.

You can ask the chief to change this instance's packet routes, service tier,
merge policy or hand-off lane count. The shell can inspect state with `sm status`
and read settings with `sm config KEY`. On your explicit word the chief requests
approval for a separate settings tool that runs `sm config`. It reads the setting
back and reports `old -> new`. Decisions stay with the chief's MCP tools. Run
`sm -i <project> call command_history command=config` to review the commands.
Chief shell entries include `"caller": "chief"`.

Ask the chief “How were you launched?” to see its versions, binaries, session, terminal,
flags and code access at startup. It can compare boots of a resumed conversation.
To inspect the most recent attempt from a terminal, including a failed code publish,
run `sm -i <project> call chief_launch`. Use `chief_refresh` for the current base commit.

Ask the Chief in Terminal or the Mac app for a sync. You can mention topics or
just say “Let's sync.” Agree on the first appointment with the Chief. The
default interval is seven days. When it's due, the Chief nudges you once at
the next catch-up. You can sync, skip or pick another time. `sm status`
shows the next appointment.

The Chief opens a **Sync** thread in Codex on the mini. You can also use
`sm -i <project> sync`. Asking again returns the open thread. Once preparation
finishes, open the returned `codex://threads/<id>` link **on the mini** or find
the title in Codex. The bundled runtime lists and resumes the thread directly.
Automatic sidebar placement and opening the link in the graphical app still
need a check. If neither works, run `sm -i <project> research-thread join <id>`
on the mini. Type `/app` in that session and exit terminal Codex to give the
app control.

In Codex the Chief reviews current state and work since your last sync, gives a short
agenda and asks what's top of mind. Steer the order. Discuss one topic at a
time, usually starting with possible changes to project context or
`direction.md`. Adopt, reword, keep or drop each. Review design questions,
patterns and due experiments, then take the remaining due ideas together.
If you have an arc, the Chief checks for overlooked ideas, new scope and
finished work that didn't help the goal.
For packet decisions, fast-track, recording answers to open questions, settings
changes or deployments, use another Chief chat in Terminal or the Mac app.

Preparation can't change sm. Once you join, the Chief acts on your explicit word.
You can pause and return with edits intact. After a recap and your final
thoughts, the Chief saves a short gist and schedules the next sync. Other
Chief chats catch up on your next message. There's no hand-in to review.
Ask in Terminal or the Mac app to close the thread when done, or use
`sm -i <project> research-thread close <id>`. This revokes access and frees the
slot for a new sync. Closing an unfinished sync doesn't mark it held.
The gist stays available through `sm -i <project> call status notice_seq=<seq>`.

**Give a project an arc.** Tell the Chief what's in and out, the stages
in order and where you are. Later stages can be just a few words. If you
have a release vision, say whether the arc delivers it all or describe the
part it covers. The vision sets the bar. When you edit it, the Chief will
review scope and stages with you. Without a release vision, give the arc
its own goal. The private plan follows you across chats and in `sm status`.

Say “We should let people expire a link” while you're building albums.
The Chief can save it for Sharing and add further thoughts to the same
idea. Saved ideas need no date and stay out of Backlog and ordinary shaping,
even when you ask for a pass. Everyday fixes that only need a quick go keep moving.
Ask what's saved for any stage or after the arc. You can move, start or drop
an idea. The shaper can propose one early if it's useful now, independent
and needs little from you. A rejected attempt returns to its place.

**One hands-on piece at a time.** With an arc, the Chief saves ideas that
need your input while you're already working on something hands-on.
An attached packet counts from go. Tell the Chief when you're doing design
work outside a packet and when you're done. On your next message after a
place opens up, the Chief suggests one next step across your chats. You can
correct the call or say “start this too” at any time. Ask the Chief to
raise the hands-on limit, or set it to `none` to remove it. If side fixes
seem to be taking over, the Chief points out what's waiting.

When a stage looks done the Chief tells you why, what's uncertain and what's
waiting for the next stage. Confirm to bring those ideas into shaping, naming
any you want kept back. You decide when the arc or release is done and where
remaining ideas go. See [project arcs](docs/spec.md#project-arc).

When an idea needs other work first, tell the chief which packets or intake items
to wait for. A packet tracks one attempt. An item follows its deliveries, retries
and any item it gets folded into. The shaper reconsiders the idea when those waits
end or after 30 days by default. The chief tells you if work ended without merging
or what's still open at the deadline. Time alone defaults to 10 days. Give the
chief a specific date to keep the idea parked until then.

After `sm upgrade`, the terminal chief checks its guidance on its next `status` call. If the
instructions changed, it calls `chief_reload`, tells you briefly and carries on in the
same conversation. Startup and reload use the same chief prompt and server instructions.
If a chief tool was added, removed or changed, the chief asks you to exit and run
`sm -i <project> chief --continue` to reopen the conversation with the current tools.
A terminal session whose chief tool descriptions lack a version stamp also needs
this command. The mini reloads the hosted conversation automatically when idle.

Ask the chief a focused question about code, a public source or the history of a packet.
It can send a read-only investigator and bring the answer and its sources back into the
conversation. Ask why a recorded PR failed checks and the chief can read the current
results and failed GitHub Actions steps directly, using the server's `gh` login.
It uses the investigator for independent PR reviews and active packet worktree reads.
Questions for an unjoined Codex hand-off's implementer can reach it even after merge.
With `project.repo_path` set, the chief and shaper use the wiki for orientation and project context for intent
and read the published base for precise details. The chief reads `current/` and the shaper
gets a checkout pinned for each pass. Both report missing project facts for the wiki.
Investigator usage appears under `chief` with subject `investigator` in `sm runs`. Use
`sm -i <project> chief --dry-run` to inspect the agent definitions and tool lists.

For a report to read later, ask the chief to research a question in the background.
Say “have Codex research this” or name Claude to choose the agent for one question.
Local questions and questions from other projects default to Codex with
`gpt-6.3-astra` at medium effort. Choose **Project Settings → Lessons and research** or run
`sm -i <project> config policy.research_agent claude` to use Claude with `opus` at medium.
If Codex is missing, signed out or lacks the model, sm reports the problem and leaves
the choice of agent to you. `sm status` shows the agent
beside each question. Use `sm -i <project> call research_get id=q-37` to read a report.
`sm runs` shows Claude costs and Codex token counts.

For live app data, ask the chief to file a project packet for
[read-only diagnostics](docs/diagnostics.md). You approve the origins and
credential bindings privately on the mini. The chief, investigator and your
own research can then list and query those endpoints through sm.

To drive an investigation in Codex, give the chief your framing or run
`sm -i <project> research-thread open "Storage options" --framing-file question.md --ref q-37`.
Use a short title and supply the exact prompt in a UTF-8 file or with
`--framing-file -` for stdin. Repeat `--ref` for answered questions, accepted
hand-ins, filed references, items, tensions, packets or wiki pages.

Codex starts investigating immediately. Run the printed join command on the mini
to watch and steer the turn, read its findings or continue after a failure.
Use `--idle` to wait for your first message. The framing file is optional then.
`research-thread list` shows progress and the join commands. The chief hears
when the first turn finishes or fails. The unattended limit defaults to 30
minutes and ends when you join.
The checkout stays at its opening commit. Codex can look up current sm records,
including ones you didn't name, while `sm serve` is running. It can read hand-in
text and attachment metadata. Ask the thread to submit a hand-in for review with the chief.

To inspect a rendered page, [set up the app browser](docs/research-browser.md)
and ask the chief to look at the deployed app in an interactive thread. Use
`--browser` at open or `research-thread browser <id>` before a terminal rejoin.
The headless browser starts fresh on the mini and can reach only approved
sites. Use a deployment that needs no interactive login.

You can name an ordinary file on the mini in the framing or upload it later.
Research threads can read most local files. Common credential paths are blocked.
Codex can write and run scripts in its scratch folder and give you the full path
to an HTML page or picture. Save anything you need before closing the thread.

An unattended turn reports what needs your approval. After you join, ask Codex
to request approval for a blocked command, such as a write outside scratch or
a shell website request. A 403 alone won't prompt. Ask for network access for
that command. **Yes, proceed** allows it once, with access to any host if you
grant network. **No** or Escape blocks it and can interrupt the turn.
Choosing **Don’t ask again** for a command prefix can carry your approval into
other threads and future sessions.

Personal MCP servers are off by default. Ask the chief to allow a named server
from your Codex settings for one thread, or use the CLI.

```sh
sm -i demo research-thread servers <thread-id>
sm -i demo research-thread allow <thread-id> notes
sm -i demo research-thread join <thread-id>
sm -i demo research-thread remove <thread-id> notes
```

Exit the current session and rejoin in a terminal to apply either change.
If access needs to change during the first turn, join waits for that turn to
finish. A fresh desktop or phone session on the mini uses the last applied
settings. To allow a server at open, add `--allow-server notes`. Include
`--unattended` only if you want sm to approve its tools during the first turn.

**Personal servers run outside Codex’s file block list and read-only rules.**
They can write files or reach private accounts. Codex prompts for tool calls
when joined. Server startup and resource discovery can happen without asking.

Exit terminal Codex before closing the thread with
`sm -i <project> research-thread close <thread-id>`. Closing revokes both reads and
hand-ins. See [interactive research](docs/spec.md#interactive-research-threads)
for app handoff and verification limits.

### Following sm defaults

New instances inherit policy defaults from the installed release. Run
`sm -i demo config` or open **Project Settings**. A **default** value follows
future releases. A **saved** value stays put, even if it equals today’s default.
An older instance may have copied it at setup.

Choose **Reset to default** on a saved, editable policy row and save the draft,
or run `sm -i demo config policy.max_pending_proposals --clear`. This restores
the default limit. Choosing `none` saves an unlimited setting. Each reset
removes one key. If the remaining role settings would conflict, resolve them
together in one draft.

To review possible copies, including read-only settings, run

```sh
sm -i demo config cleanup
sm -i demo config cleanup --if-current REVISION --remove policy.sync_interval_days --remove policy.chief_shell
```

Use the revision from the list and name only the settings you want to inherit.
The list compares saved values with current and earlier defaults. A match
might be intentional. You can also ask the chief to show the list and approve
a command for your picks. Upgrade mentions the list once per instance and
leaves your choices alone. After clearing a harvest or custodial timer, run
`sm -i demo install-launchd` to apply the schedule.

### Choosing an agent, model and effort

Run `sm -i demo config` or open **Project Settings**. Each role has three independent
keys under `policy`. You can also ask the chief to change one and approve the command.

```sh
sm -i demo config policy.shaper_model sonnet
sm -i demo config policy.shaper_effort high
sm -i demo config policy.compactor_agent codex
sm -i demo config policy.completion_agent codex
sm -i demo config policy.research_agent codex
sm -i demo config policy.research_model
```

| Role key | Default agent | Model | Effort |
| --- | --- | --- | --- |
| `chief`, `shaper` | Claude | `opus` | medium |
| `compactor`, `completion`, `reviewer` | Claude | `claude-opus-5-5` | medium |
| `compactor`, `completion` when you choose Codex | Codex | `gpt-6.3-astra` | low |
| `research` | Codex | `gpt-6.3-astra` | medium |
| `research` when you choose Claude | Claude | `opus` | medium |

Choose the wiki compactor and completion writer independently. Setting a different agent resets
that role’s model and effort. Clearing the agent alone keeps saved model and effort choices. Use `policy.compactor_model` and `policy.compactor_effort`
for wiki updates, or `policy.completion_model` and `policy.completion_effort` for merge
records. Set the corresponding agent back to `claude` to restore its Claude defaults.
sm checks the Codex login, catalog and permissions before saving these choices and
again before each run. It never switches agents on failure.

A question keeps its agent while queued. Asking for the other agent uses its defaults
for that question. A saved background research model or effort without an agent
keeps the project on Claude. Choose Codex explicitly to switch. When you edit the
model or effort on a fresh project, sm saves Codex alongside it.
In Project Settings, choose a research model to see the efforts
it supports. A model change uses the model’s default effort. To choose another
level, edit effort in the same draft or use `--effort` with the model.

```sh
sm -i demo config --json --catalog policy.research_model
sm -i demo config policy.research_agent claude
sm -i demo config policy.research_model claude-opus-4-7
sm -i demo config policy.research_model claude-opus-4-6 --effort high
```

Interactive research threads always use Codex. They start with the saved
default hand-off model and effort, using Codex catalog defaults for missing
values. The two settings then stay independent of hand-offs and background
research. New threads use the saved service tier and ignore temporary overrides.
Open threads keep the settings they started with.

```sh
sm -i demo config --json --catalog policy.research_thread_model
sm -i demo config policy.research_thread_model gpt-6.1-terra --effort high
sm -i demo config policy.research_thread_effort medium
sm -i demo config policy.research_thread_timeout_seconds 1800
```

For a model with no effort setting, leave effort out. When a model supports
effort but has no default, supply a level. sm lists valid alternatives when a
choice is unavailable. Other Claude roles accept a model ID or `opus`, `sonnet`
or `haiku` and the levels `low`, `medium`, `high`, `xhigh` or `max`.
A whole command in `[agents]` appears as **custom** and controls that role directly.

Hosted Chief reloads automatically when idle. Terminal Chief uses changes at launch or resume.
Other roles pick up settings at their next run. Check `sm -i demo runs` or Recent
activity for the recorded agent, model and effort. `sm runs` also shows token counts.

With `policy.completion_agent=codex`, the completion writer remembers recent merges
in one Codex conversation per project. Each merge takes one turn. The brief,
guidance and merged PRs determine the factual record. Recent history and changes
in outstanding work help the writer connect the blurb to what else is happening.
Claude writes each merge independently. If the saved conversation fails, sm
tries a fresh Codex run. If the writer fails, sm uses the PR titles
as the summary and marks the assessment unavailable. The Codex compactor can only read the wiki and pending
sources and submit one publication. A failed run leaves the changes pending.
Neither worker gets shell, file or web access.

### Project context and shaping

Give every agent the same product background by approving a short `DIGEST.md` with the chief.
Keep release vision, architecture direction and feel in separate documents as needed.
sm publishes these and an index to a read-only folder beside the checkout.
Follow the [optional binding step](docs/onboarding.md) to make it discoverable from
the clone and all its worktrees. `sm -i <project> context publish` regenerates the
folder from state. See [project context](docs/spec.md#project-context) for details.

The shaper can propose separate deliveries for one idea. For example, you can approve
offline reading and defer chat reconnection. Each rationale explains its part. A no-go
on one leaves the others alone. When the last live part ends, the idea returns to
intake with its packet history. The shaper checks what landed and proposes any
missing parts from that same idea. Once the merged work covers the whole request,
the shaper can record completion with a reason. You can also ask the chief to do
this. Other ideas waiting for the whole request keep waiting until completion,
drop or their deadline.

Ask the chief to record your preferences for working with sm and time-boxed experiments in `direction.md`. The first write links it from the wiki index. The shaper consults it when judging work. An experiment's end date brings it back to you through a timed hold for a keep, extend or scrap decision.

`sm -i <project> tick compactor` folds pending completions and wiki gaps into the project wiki. The compactor can delete an obsolete page and remove its index line in the same publish. The index page is permanent. On your explicit word the Chief can edit `direction.md`, including during a sync.

`sm -i <project> wiki-rebuild` compares a fresh reading of the merged base branch and decision history with the stored wiki. The weekly job runs this comparison, and the Mac app shows the diff. Rebuilds use Claude for source access. With Codex selected for compaction they use the compactor’s Claude defaults, `claude-opus-5-5` and `medium`. The rebuild returns one entry per page, including `index.md`. A page containing an entire JSON page map invalidates the candidate.

To apply the comparison, run `sm -i <project> wiki-rebuild --apply`. It prints the full diff and asks for confirmation. A yes replaces the compactor-maintained pages and acknowledges the pending sources included in the rebuild. Comparison and application preserve your stored direction page. If more than half of the existing pages would be removed, a warning lists their paths before the prompt. For noninteractive use, pass `--apply --yes` and add `--allow-removals` to authorize a removal of that size.

If `index.md` contains the whole wiki as a JSON page map, run `sm -i <project> wiki-unwrap`. Review the diff and confirm to publish the unpacked pages in one batch, or use `--yes` for noninteractive repair. Running it on an ordinary wiki reports that there is nothing to unwrap.

`sm -i <project> spend` shows 30 days of Claude spend by role, cache-hit rates and cost per
merge. Use `sm -i <project> spend --days 90 --by week` for weekly totals. The report also
compares spend with wiki and backlog sizes, groups packet-linked costs by S/M/L, and shows
how much context each measured shaper run received.

Use `sm -i <project> chief-tokens --days 30` to see the main chief’s largest tool
results in bytes, input tokens per call, estimated cost and compactions. The report
groups large likely cache rewrites by UTC day and gap length and counts how many
occurred at the Claude usage limit, below it or with unknown status. The timeline
puts limit changes beside likely expiries, cache lifetime switches and rapid
second writes. Timing alone can't explain a rewrite. Add `--calls` for every call
or `--json` for all measurements.

The terminal chief uses a silent, session-only status line to read five-hour and
seven-day usage after a subscription response. The Mac chief host uses Claude
Agent SDK limit events. Only an explicit SDK flag confirms usage credits are in
use. sm records changes in available windows, resets, status, overage and usage
bands (below 80%, near from 80%, full at 100%). An SDK warning also counts as near.

Each reading applies to that client until the next change, the first reset or
one hour, whichever comes first. A fresh observation can then renew it. Gaps and
past days without readings stay unknown. sm never polls for limits. The hourly
recorder can backfill calls from surviving transcripts. Run `sm -i <project> record-chief`
to refresh those now. See [Chief context and cost](docs/spec.md#chief-context-and-cost).

### Shaper and hold rules

By default, the shaper can have five packets waiting for your decision. Proposals
and discussions count. Deferred packets free a slot. Ask the chief to change the
limit, edit **Proposal limit** under **Shaper** in Project Settings, or run one
of these commands.

```sh
sm -i <project> config policy.max_pending_proposals 8
sm -i <project> config policy.max_pending_proposals none
```

Use `none` for no limit. Any positive whole number restores a cap. Lowering the
cap keeps every waiting packet and blocks new proposals until the count falls
below it. Omit the value to read the current setting. Use `--all-instances`
instead of `-i <project>` to read or set a rule across projects.

The same controls work for these rules. Changes apply on next use without a restart.

| Setting | Accepted value | Effect |
| --- | --- | --- |
| `policy.max_hands_on` | Positive whole number or `none` | With an arc, pace hands-on work and proposals together. Defaults to one. |
| `policy.build_bias_hours` | Whole hours from 0 | Age at which small items with no open question should become proposals |
| `policy.shaper_quiet_minutes` | Whole minutes from 0 | Minimum age for ordinary intake to trigger shaping |
| `policy.shaper_min_spacing_minutes` | Whole minutes from 0 | Minimum time between ordinary shaping runs |
| `policy.shape_on_request` | `true` or `false` | Check for shaping work after server writes. The minute check still runs. |
| `policy.hold_revisit_days` | Positive whole days | Default duration for a time-based hold |
| `policy.hold_safety_net_days` | Positive whole days | Default deadline when waiting on other work |

The two hold settings are under **Chief**. They apply when placing or renewing
a hold. Existing deadlines stay fixed.

### Packet routes

The shaper can choose a route for hand-offs and attached work, including items
labelled `attached`. Ask the chief to change the route or pin a model or effort
before or at go. Switching to attached at go keeps the choice unless you override it.
For hand-offs and attached plans, `sm attach` resumes the settings saved in the
Codex thread, even if the project's route has changed.
If the terminal fails to open and sm says the plan is still waiting, retry
with the join command in **Needs you**. The retry uses the planning settings.
When you rejoin, Codex keeps the thread’s own settings, including changes you made
with `/model`. Work shows the settings used for planning.

Every project starts with three routes. Built-in settings follow sm releases.

| Route | Codex model | Effort |
| --- | --- | --- |
| `default` | `gpt-6.3-astra` | high |
| `light` | `gpt-6.2-sol` | high |
| `complex` | `gpt-6.3-astra` | max |

Run `sm -i <project> config routes` to see each pair and whether it’s built-in or saved.
Upgrade keeps saved choices, including any default copied from Codex. To follow releases
again, run `sm -i <project> config routes.default --clear`. Substitute `light` or `complex`
to reset either of those. To save a pair, use `sm -i <project> config routes.light MODEL --effort high`.
Omit `--effort` to save the model’s catalog default. Service tier applies to all three.

If Codex on the mini lacks a requested model or effort, Work and Chief status show
why that packet is waiting. This also applies to packet pins. Other work can start
and sm retries automatically. Existing packets can still use a saved custom route.
Once they’ve started, use the removal command shown by `sm config` or `sm upgrade`.

Editing the default route preserves temporary overrides. Read `sm config routes.default`
to see the effective pair, each override’s expiry and the saved value it returns to.
The aliases `implementer.model` and `implementer.reasoning_effort` read or set one field.
Use `sm config implementer.reasoning_effort high --until 23:59` for a temporary effort
and `sm config implementer.reasoning_effort --clear-override` to restore the saved effort
early. A plain alias edit clears that field’s override. Service tier accepts the same options.

The next shaping context, proposal check and packet kickoff use the saved routes
without a restart. Any `sm config` key accepts `--restart` if you want to restart
the managed server after active work finishes.

Use `sm -i <project> routes --since YYYY-MM-DD` to compare hand-offs by route and
kickoff settings. The report shows token usage, blocked stops, PR feedback turns,
automatic check fixes, steer requests and outcomes. Each combination
has its own total, such as `default · gpt-6.3-astra/high`. Answers that need no change
and all post-merge questions contribute tokens but don't count as rework. A missing model or effort appears
as `unverified`. Add `--json` for packet-level data and totals.

### Hand-ins

**Hand-ins** are briefs you can accept, dismiss or file as references with the
chief. The Mac **Inbox** is the feed of notices across projects. You can also
accept or dismiss a pending hand-in there.

A hosted app can offer [entries and screenshots](docs/collections.md) directly.
The mini checks each approved list about every five minutes and confirms each
entry after saving it. Check `sm status` for the last successful check, most
recent entry and any problem.

When a PR merges, sm checks the result against the brief and your guidance.
Implementers and merge reviewers flag problems you'd likely notice in normal
use, realistic risks to your data or privacy, and recurring obstacles to work.
A missed requirement counts when it changes what you can do. Smaller gaps
and choices stay in the merge record. If the implementer already reported
a concern for this packet, sm links that brief and keeps your decision.
Otherwise sm files a brief with the packet,
PR and explanation. Only acceptance creates intake. Manual checks and optional
ideas stay in Merges.

An unattended Codex hand-off checks intake, packets, open questions and
pending briefs from implementers and merge reviews across the project.
It cites a match in the PR or reply and can submit up to three new hand-ins
across its runs. Briefs sm files during merge review are separate from that limit.
Look for the source packet and its PR in
the Mac Inbox or `sm status`. Questions that block the work still wait for your answer.

### Send a message to another project

Tell Chief “Ask Notes how its app exposes notes.” Notes can research the
question and send one linked answer without you visiting that project.
Its own queued questions go first. Its configured research agent uses
published code and local records only. It has no web access and cannot
start work, send messages or open attachments. The run counts toward
research usage in Notes. Keep the question and summary together within 16 KiB.

Ask either Chief to show the exchange or check `sm -i <project> status`.
The answer arrives in Updates with nothing to accept or dismiss. Check the
sources and open points before relying on it. You can ask Chief to capture
an idea from the answer or deliberately ask another question.

If research cannot start, fails or times out, you get a short explanation.
The receiving Inbox keeps the question for review. To have a project leave
incoming questions for you, turn off **Answer questions from other projects**
in **Project Settings → Lessons and research**, or run
`sm -i <project> config policy.auto_answer_questions false`. This also covers
questions still in the queue. Active runs finish. The sender learns that the
question is waiting for you.

If the asking project is unavailable, sm keeps trying to deliver the saved
answer for up to 24 hours. Research runs only once. After that, the receiving
project shows the delivery problem and keeps the question for review.

Tell Chief “Send the stuck PR details and this screenshot to sm-dev.”
Chief can find the other projects on this mini by name. When you ask or
your intent clearly calls for sharing something with another project,
Chief sends it without another approval and tells you what went where.

The other project's Inbox shows **Message from** and the sending instance.
sm supplies that name. An outside brief's source label cannot identify a
project for replies. Review an ordinary message or reply as any hand-in. It stays pending
until you accept it, file it as a reference or dismiss it. It never starts
work or prompts an automatic answer.

Ask the receiving Chief to reply, even after review. You can ask either
Chief to show the exchange. Each reads its own records. The sender keeps
the text, destination, delivery status and a copy of any files. A retry
uses the saved message and cannot create a second hand-in. Ask to send
it again as a new message if you want a second copy.

Messages use a one-line summary of up to 280 characters, up to 32 KiB of
text and up to 10 Chief-readable files (10 MiB each, 32 MiB total).
The receiving server can be stopped. Both instances need compatible stores
under the same local sm root. See [project messages](docs/spec.md#project-messages).

### Hand a thread’s findings to the chief

From a shape-manipulator checkout on the mini, install the shared skill for the agents
you use. Both use the same `SKILL.md`.

```sh
# Claude Code
mkdir -p ~/.claude/skills/hand-to-sm
cp skills/hand-to-sm/SKILL.md ~/.claude/skills/hand-to-sm/

# Codex
mkdir -p "${CODEX_HOME:-$HOME/.codex}/skills/hand-to-sm"
cp skills/hand-to-sm/SKILL.md "${CODEX_HOME:-$HOME/.codex}/skills/hand-to-sm/"
```

In a new thread, say “hand this to the sm chief for my-project”, use `/hand-to-sm`
in Claude Code, or mention `$hand-to-sm` in Codex. The agent writes a self-contained
brief and returns its hand-in ID. Scripts can submit the same way.

```sh
sm -i my-project handoff --summary "Explain the delayed feed refresh" \
  --body-file findings.md --source "Codex feed investigation" \
  --ref src/feed.py --label research --attach screenshot.png --attach timings.json
```

Use `--body-file -` to read stdin. The write-up must be nonblank UTF-8 and fit in
32 KiB. Local and research-thread submissions can include up to 10 regular files with
`--attach` (10 MiB each, 32 MiB total). In a research thread, use
`--attach "$TMPDIR/notes.md"` for a document you want to keep. sm copies it into the
instance before the thread closes and its scratch directory disappears.
In an interactive research thread the command runs without extra permissions.
If delivery is uncertain, repeat the same command in that thread with the same
input and attachments. You get the original ID even after review. Changing the
brief, refs, labels, filenames or file contents creates a new hand-in. Outside
research threads each submission gets a new ID.

`sm -i my-project status` shows pending briefs with their
source, age and attachment count. Review them in the Mac Inbox or with the chief. Accepting for
work creates an intake item with the full brief and keeps the files. You can also
dismiss a brief. The chief asks for a reason. In the app the reason is optional.
Ask the chief to file a private reference for project context or pin files indefinitely.
Any citation in context history also keeps the source's files. Otherwise sm removes
files 30 days after filing as a reference, dismissal or unpinning. The brief and
file metadata remain in sm.

**Codex sandbox check (Mac mini, December 7, 2026).** Codex CLI 0.173.0 discovered
the installed skill in a scratch Codex home. A workspace-write Codex thread ran
the skill's command against a scratch instance under a writable temporary directory,
with no MCP server running. Status showed one hand-in and zero intake items. After
acceptance, the shaper received the original multiline body and `sm verify` passed.
For an instance outside the thread's writable roots, approve the individual CLI command
if the session supports approvals, or start a trusted thread with
`codex --sandbox workspace-write --add-dir "$HOME/.shape-manipulator/my-project"`.
That directory grant covers the entire selected instance. If the database is configured
in a different directory, SQLite also needs write access there for its journal files.

### Weekly lesson review

Each instance runs `sm -i <project> tick reviewer` weekly. The reviewer considers active
intervention lessons and recent work. If every lesson already has a proposal or an approved
change underway, the tick exits before starting Claude. An empty instance also skips the run.

`sm status` shows each proposal ID, outcome and rationale. Ask the chief for the full draft,
then approve or decline a specific proposal through the chief. A decline keeps the lesson
on trial and makes your note available at the next review.

| Approved outcome | Artifact | When the lesson closes |
| --- | --- | --- |
| Integrate into sm on the instance managing the upstream repo | Local intake item with the draft title and body | On a whole-item merge or explicit completion of a split, with the last merged PR URL |
| Integrate into sm on other instances | GitHub issue with the lesson and proposed guidance or code change | When filing succeeds, with the issue URL |
| Integrate into the project | Intake item linked to the lesson in this instance | On a whole-item merge or explicit completion of a split, with the last merged PR URL |
| Drop | The drafted reason in the lesson record | On approval |

The upstream target is `swimj/shape-manipulator`. Set `lesson_issue_repo = "owner/repo"`
under `[policy]` in the instance's `config.toml` to override it. If filing fails, status
shows the approved proposal and error. The chief can retry the same approval after the
problem is resolved.

### Run a local project server

Tell the chief you want sm to manage an app on the mini. It files a project
packet for the [version 1 runbook](docs/service.md) and retirement of any
existing launcher. Once the packet merges into the configured base branch,
approve the chief's setting change, use **Settings → Managed service** or run
`sm -i demo config service.runbook ops/service.toml` with the committed path.

The runbook gives `build` and `start` as argument arrays, optional string values in `env`
and a `[health]` command or local HTTP URL with `timeout_seconds`. Ordered
`[[pre_deploy]]` commands block on failure unless marked `blocking = false`.
The project owns backups and migrations. The old server stays live through
those steps. Rollback restores code only.

Run `sm -i demo install-launchd` in the mini's desktop session to install the job.
The server reads the setting on next use. Hosted Chief reloads the new tools automatically when idle.
For a terminal chief, exit and run `sm -i demo chief --continue`.
Once the old launcher is retired and the job is loaded, tell the chief
“ship it” to deploy the latest merged code, or give it a specific commit.
When you discuss a merge, the chief offers to ship and waits for your answer. Only your
explicit request authorizes `service_deploy`, `service_restart` or
`service_rollback`. The chief names the commit and short subject as it deploys,
then reports the result. You can keep talking during the build. Catch-ups
include deploy, restart and rollback outcomes, including automatic recovery,
even when you start the action from the command line.

Ask whether the app is running or what failed. The chief can use
`service_status` and `service_logs` freely. Its investigator and background
researcher for a local question can read the combined log. The release and app data directories stay private.
You can also operate the service from the terminal.

```sh
sm -i demo service deploy                  # latest fetched origin/<base_branch>
sm -i demo service deploy --commit 71a224d # a specific commit on that branch
sm -i demo service status
sm -i demo service logs -n 80
sm -i demo service restart
sm -i demo service rollback
```

A failed build or blocking step leaves the current process
alone. A failed start or health check restores the previous server when available
and appears under **Needs you** in `sm status`. The service job runs independently
of `sm serve`. Use `SM_SERVICE_DATA_DIR` and `SM_SERVICE_LOG_DIR` for persistent
files outside the three retained releases. To retire the job, run
`sm -i demo config service.runbook --clear` followed by `sm -i demo install-launchd`.

### A quick check-in in Codex

When one look will settle a choice, ask Chief for a hand-off with a check-in.
Use attached work when you want to stay involved throughout. In a brief, use
a section like this one.

```markdown
## Check-in
Stop when both layouts work on the same data. Show me the narrow and wide
versions, and tell me how to try them.
```

Open `sm: <packet title>` from **Needs you** on the mini. The notice, Chief
and `sm status` give you the Codex link and what to compare. The agent can
show images in the thread, link files in the checkout or leave a short-lived
local preview running. Use the static images if the server has expired.
The check-in frees the hand-off lane and takes no hands-on slot.

Discuss the options in that thread. When you're happy, say so and leave.
The agent replies `SM_REVIEW_COMPLETE`. sm waits for the turn to finish,
Codex to release the thread and a free lane. It continues in the same checkout
to commit, push and deliver the PR under the original merge policy. A PR
opened during the review stays with you until hand-back.

If the packet still says **with you**, ask Chief to hand it back or ask the
agent for that exact reply. You can also run `sm -i <project> hand-back <handle>`.
A failed check tells you what to fix. To step in again, even while the return
is queued or running, ask Chief to let you back into the hand-off. This
withdraws pending landing approval. Give an active turn time to stop.

The terminal fallback is `sm -i <project> attach <handle>`. A hand-off joined
that way can return by the same signal or manual request. Exit the terminal
session to release the thread. Attached packets stay with you.

### Hand-off merges

When an implementation turn ends with its PRs closed and at least one merged,
sm records the merge immediately. Eligible work can start while a separate
worker writes the summary. Merges and Work show “Summary pending” until it
arrives. `sm -i <project> complete-merges` drains unfinished summaries in
merge order. Its LaunchAgent runs on merge, at load and every minute.

For merges made elsewhere, the harvester checks every minute by default.
To change the interval, set
`harvest_interval_seconds` under `[policy]` in the instance's `config.toml` to an integer
of at least 30, then run `sm -i <project> install-launchd`.

`sm -i <project> config project.merge_policy` shows who merges hand-off PRs. Set it with
`sm -i <project> config project.merge_policy auto` or `review`. The setting lives under
`[project]` in `config.toml` and takes effect at the next hand-off kickoff.

- **`review` (default)** — The agent opens its PR for your review. Merge it yourself or approve a background landing. Recording the PR frees its lane.
- **`auto`** — The agent merges its PR after checks pass using the repository's merge method. Once its PR is recorded, an ordinary unjoined hand-off holds the lane until sm records the merge or closure.

Run `sm -i <project> config policy.handoff_lanes 3` to allow three concurrent ordinary review hand-offs.
The count defaults to 1 and must be a positive integer. Set it to 1 before switching to `auto`.

Each **urgent** hand-off runs in its own lane under either policy. Several can run at once,
alongside all the ordinary work. A cleared fast-lane packet gets this treatment automatically.
Urgency lasts through startup, answers, PR feedback and the wait for an auto merge.
An unfinished dependency, unavailable model route or pending sm upgrade still holds up a start.

An ordinary hand-off that stops for a question frees its lane. When the shaper queues
Justin’s reply, the dispatcher resumes the existing thread as soon as a lane is free.
Ordinary replies run in the order they were queued, ahead of new ordinary approvals.
As soon as Justin answers, `sm status` and the Mac Work view show the hand-off under
**Queued** as “Answered · being passed on”. Once the shaper queues the reply, it reads
“Answered · waiting for lane” or, for urgent work, “Answered · ready to resume”.
If the shaper defers the reply or a pass that saw the
answer fails or leaves it unhandled, **Needs you** shows the reason.

If an auto hand-off ends with its PR open, **Needs you** shows the PR and the reason. The
configured notification command receives both. Justin can fix the PR or join the thread
with `sm -i <project> attach <handle>`. Joining releases the lane immediately. Harvest
continues tracking the PR and records a failure if it closes unmerged. On upgrade, sm sets `sm-dev` to `auto`
when that instance has no explicit policy and one lane.

If you closed a failed packet's PR on purpose, give your reason to the chief or use Dismiss in the Mac app. It leaves **Needs you**. Items it covered in full stay in the packet. Split items follow their remaining deliveries.

When sm records a PR or a failure for an unjoined Codex hand-off, it archives the thread in
the same Codex home. Its history stays readable. Use `sm -i <project> attach <handle>` to
restore it and continue in the packet worktree. Running and blocked hand-offs, threads you
have joined, and attached packets keep their place. An archive error goes to the log and
harvest continues tracking the PR.

### Shelve work and return to it

Exit terminal sessions for the packet and close its thread in the Codex desktop app.
Tell the Chief which packet to shelve and why, for example “Shelve k7 while I finish
the import.” You can shelve an attached plan before joining, attached work in progress,
or a hand-off you've joined, including one with an open PR.

Find the reason and date in **Shelved** in Mac Work, `sm work` or `sm status`.
Older Mac apps list this work under **Deferred**.
The packet frees a hands-on place. Its questions, thread, branch, changes and PR stay
together. sm pauses PR tracking. GitHub auto-merge can still merge the PR.

Run `sm -i <project> attach <handle>` on the mini to return. The agent first recaps
where you stopped and what changed. PR tracking resumes even if someone merged or
closed the PR while you were away.

To end the work, tell the Chief to drop the shelved packet, give a reason and say
whether to return its ideas to intake or drop them too. Ideas another packet still
covers stay with it. You keep the branch and decide what to do with any open PR.

### Packet worktree cleanup

**Run `sm -i <project> attach <handle>` on the mini to restore a removed
checkout at its original path and resume the thread.** Opening or unarchiving
an old thread in the Codex app leaves its files missing. Codex may ask you to
trust the restored checkout again. If the branch has moved or is checked out
elsewhere, sm stops so you can resolve the conflict without losing either version.

Every minute sm checks finished and failed packets and removes up to three
worktrees per project. Open PRs, active or shelved work, restacks, stacked
dependencies, pinned chats and busy sessions keep their checkouts.

- For ordinary hand-offs, including those Codex resumed after hand-back, sm
  can remove archived worktrees and keeps the 15 most recently updated
  unarchived ones. Set `policy.worktree_limit` to zero to retain none of those,
  or to `off` to **disable all worktree cleanup**.
- For attached work and hand-offs you still control, sm waits until **both the
  Codex thread and the checkout have been idle for 14 days**, including on
  older packets. This applies even to archives and is independent of the count
  above. sm checks thread and turn times, Git metadata, tracked files and
  non-ignored untracked files. If it can't establish inactivity, it keeps the
  checkout. Pin the chat to keep a particular worktree, or set
  `policy.worktree_idle_days` to `off` to keep all joined and attached worktrees.

```sh
sm -i <project> worktree-cleanup --preview    # next batch, sizes and reasons
sm -i <project> worktree-cleanup              # run one batch now
sm -i <project> config policy.worktree_idle_days 30
sm -i <project> config policy.worktree_idle_days off
sm -i <project> config policy.worktree_idle_days --clear  # restore 14 days
sm -i <project> config policy.worktree_limit 25
sm -i <project> config policy.worktree_limit off
sm -i <project> config policy.worktree_limit --clear      # restore 15 worktrees
```

sm keeps branches and saves a local Git snapshot of the commit, staging area,
working edits and untracked files. **Ignored files are excluded.** You may need
to recreate `.venv`, `node_modules`, build output and `.env`. Snapshots stay in the
project's Git directory indefinitely and are excluded from project pushes.
If a snapshot fails, sm keeps the checkout and reports the error in the command
output and the minute job's log. This includes checkouts with submodules,
nested repositories or Git content filters that sm cannot safely snapshot. Run `sm -i <project> events --payload` to see
removal sizes and failure reasons.

### Joining a packet from the Codex desktop or phone app

For a [check-in](#a-quick-check-in-in-codex), follow the link in Needs you.
For a terminal transfer, start on the mini.

1. In a terminal on the Mac mini, run `sm -i <project> attach <handle>`. This resumes the packet's thread with its Git writable roots and model settings.
2. When you're ready to leave the terminal, type `/app` in that Codex session to open the thread in the mini's desktop app.
3. Exit the terminal Codex session to give the app control. While the terminal session is open, the app reports that another app is controlling the thread.

Continue on the mini or use remote control from your laptop or phone. If the thread hasn’t appeared on the other device, send one message in the thread on the mini first.

### Adding guidance after go

Tell the chief “for k7, also keep the keyboard shortcut.” It sends your exact words.
Before work starts, each entry follows your go note in the opening message, including
for attached plans. You can ask the chief to edit or withdraw it until the run starts.
During an unjoined Codex hand-off, the chief can steer the agent as soon as its turn
opens. You can change a waiting steer until sending begins.

Open the packet in **Work** to see each entry and its delivery state. An unconfirmed
message may have arrived. sm checks the receipt without sending it again. Answer a
blocked hand-off through the chief or join the thread. For a PR, give feedback below.

### Failed PR checks

An [approved landing](#approve-a-landing) gives the agent one try at required
failures only. On other hand-off PRs, after the agent finishes, sm waits for the
remaining checks and sends the failures and available logs to the original Codex
thread. The agent fixes problems caused by its PR and pushes to the same branch.
A review PR stays open for you. On an auto PR the agent merges after checks pass.
For an unrelated test failure, the agent sends a new brief only if the failure
repeats or held up work and there's no existing report. An uncertain diagnosis
leaves the PR alone.

**Work** and `sm status` show failures, queued and running fixes and the diagnosis.
Attached work, threads still with you and PRs without a resumable Codex hand-off show
failures without starting a turn. sm sends once per head. After two consecutive
turns, another failure goes to **Needs you** with the latest diagnosis. Passing
checks or your feedback reset the count. Your feedback replaces a queued fix.
If a fix is running, wait for its result before sending feedback.

### Asking about, revising or rebasing a hand-off PR

Tell the chief “On k7’s PR, why did you choose Apply?” or run
`sm -i <project> feedback k7 "Why did you choose Apply?"`. Your exact words go to the
original Codex thread for a hand-off sm currently controls.

**After merge**, you can still ask why the implementer made a choice or ask it to
check the code. sm restores the thread and gives it read-only access to the
merge commit, even if the original worktree is gone. The implementer can read
and search files. It can't run commands, change code or push. If it finds a gap,
the chief explains it and offers to file intake. Only your explicit agreement
creates an item. The packet stays merged and dependent work can start.

**While the PR is open**, the implementer can also make changes. Ordinary PR feedback uses
a hand-off lane, after queued replies and before new approvals. An `auto` PR uses the lane
it already holds. Urgent feedback runs independently of ordinary lanes.

- Ask why and the implementer explains without changing anything.
- Ask “Does Apply work with the keyboard?” and it checks. It explains how the shortcut
  works or fixes a gap, pushes to the same PR and explains the fix.
- Ask “Change the label to Save” and it makes the change. After a push, the original
  merge policy applies. An answer alone leaves the PR open even under `auto`.
- If the work needs a decision or goes beyond the brief, the implementer asks you.

The chief brings you the reply. **Work** and `sm status` show the latest result.
Only decisions and delivery or verification problems need your attention. You can answer
or send another message the same way. Read all exchanges in `sm -i <project> call packet_get id=k7`.

Tell the chief “this PR needs rebasing” or run `sm -i <project> rebase <handle>`. sm targets
the open parent’s branch, or the project base once the parent lands or if there’s no parent.
An up-to-date PR stays as it is. After recording merges, harvest checks the other open,
unjoined hand-off PRs for conflicts. A clean PR can stay behind until you request a rebase.

sm tries Git first. If Git hits a conflict, sm aborts its own attempt. For conflicts, a moved
head, local edits, unfinished Git work or a push sm couldn’t verify, the original Codex
thread gets one turn to sort it out. The agent inspects the live branch, preserves local work
and other contributors’ changes, and pushes only with a lease pinned to the inspected head.
sm retries temporary GitHub and network problems without spending that turn.

If the agent needs a decision or can’t finish, **Work** and `sm status` explain the stop.
Under `review`, choose **Land PR** to retry and finish landing. Under either policy,
ask the Chief for a rebase or run `sm -i <project> rebase <handle>` to retry the rebase
on its own. Each new request checks GitHub and the checkout afresh. sm reports a queued
or running turn and checks that the thread is idle if delivery was uncertain.

Rebases take priority over automatic check fixes in three shared slots per project.
During the rebase, Work shows the PR in **In progress**. Under `review`, the fix uses
no hand-off lane and the PR stays open for review. Under `auto`, the PR keeps
its own lane and the agent merges after checks pass. A mechanical rebase leaves the merge
to the existing flow. A PR comment records the base and who resolved the rebase.

### Approve a landing

After looking at a few PRs, tell the Chief “land them all” or “land k7, #42
and #51”. That’s the approval. The Chief queues the PRs you named, includes
open parents once each and tells you about failed checks, waits and any PR
it couldn't queue. For `k7 → m2 → q9`, approving `m2` lands `k7` then `m2`.
Harvest rebases `q9` and leaves it open.

In Mac Work, click **Land PR**. You can confirm as soon as the sheet opens
if sm has recorded the PR and each open parent’s commit. The sheet shows
those commits and known missing or failed checks while it looks up live details.
If the PR list or a commit changes, review the updated list before confirming.
A missing commit or an older mini requires the lookup first.

The mini can save your approval even when GitHub is down. Work shows
**Waiting to land** while sm retries. Before changing any branch, sm checks
the reviewed PRs and commits on GitHub. A closed, replaced or retargeted PR
or an extra open parent stops the landing for review.

In Terminal, run
`sm -i <project> land k7 42 51` and confirm the list once. You can mix packet
handles, PR numbers and PR links. Quote a number like `'#42'` to distinguish it
from a numeric handle. You can close the terminal. Landing is available for
open, unjoined `review` hand-offs from Mac or Terminal.

Use the same approval for a conflicting PR. sm rebases it first. If a rebase
already stopped on the PR or an open parent, approval gives that PR one fresh
attempt. If it stops again, **Needs you** shows the new reason. Review it and
land again when you’re ready.

Follow progress in **Work**, in `sm status` or through the Chief. Each stack
lands parent first. Unrelated PRs keep moving while one waits for a busy
checkout, feedback, a rebase, checks or your decision. Your approval follows
verified rebases and pushes by the packet’s agent. An outside or unverifiable
push goes to **Needs you** for fresh review.

If an earlier commit of the PR had checks and the final commit has none,
sm waits up to ten minutes for them to appear. If none do, **Needs you**
shows the commit. Check the workflow or land the same commit again to
proceed without checks. For example, the changed files might fall outside
a workflow’s path filter. PRs that have never had checks skip this wait.

sm names pending required checks. If GitHub blocks the merge without listing
a pending or failed check, sm gives the checks up to ten minutes to appear.
Once the required checks finish, **Fixing required checks** means the original
Codex thread gets one turn to fix failures caused by the PR. sm verifies the push,
waits for GitHub and continues on the same approval. The merge summary names
the check and describes the fix. If checks fail again, the agent needs a decision
or the cause is unrelated or unclear, **Needs you** shows the diagnosis.

Failed or unfinished optional checks do not hold up a squash merge when
GitHub allows it. This can break the base. sm respects branch protection and
matches each request to the approved commit. If a response is lost, sm checks
GitHub and retries only if the same PR is still open and unchanged. It confirms
the merge on the fetched project base and [follows checks after merge](#checks-after-merge).

To withdraw approval, ask the Chief, choose **Cancel landing** in Work or run
`sm -i <project> land <handle> --cancel`. This works while sm waits. New PR
feedback and joining the thread also cancel unsubmitted work in that approval.
If a fix is already running, it can finish and push. Send your feedback again
after verification. Shared parents have their own approval. A merge already
submitted to GitHub can still finish.

### Packet dependencies

When one packet needs another packet’s code, the shaper sets `builds_on` to the parent’s handle or id on `packet_propose` or `packet_revise`. A revision keeps the parent when the field is omitted. Pass an empty string to remove the dependency.

A child waits until a review parent has an open PR, then starts on its branch and targets that branch in its own PR. An auto parent must merge first. After sm records a merge, the child starts on the freshly fetched project base. Waiting children leave lanes available for unrelated work. The parent’s kickoff policy governs the wait, and the child’s kickoff policy governs its merge.

`sm status` and the Mac Work view group open PRs into chains such as `k7 → m2 → q9`. A waiting packet names its parent, and a failed, rejected, abandoned or dismissed parent brings the child to Justin’s attention. For review hand-offs, sm creates the child's PR branch. Harvest keeps the child current as the parent changes. You can merge the stack on GitHub.

Once the parent's merge commit reaches the project base, harvest rebases each remaining child. sm makes sure the child's PR targets the project base before sm or the child's Codex thread pushes the result. That lets GitHub start the PR checks on the final commit. Work and a comment on the child PR show the target and whether Git or the child's Codex thread resolved the rebase.

If the agent already rebased and pushed the child, harvest checks the clean packet worktree against GitHub, even if the move happened before sm first saw the PR. The child must include the parent's current or final head and exclude any parent commits a rewrite replaced. With the parent open, sm records the result and clears the alert without pushing or commenting. After a squash merge, it replays only the child's work onto the project base.

sm leaves attached and joined work to you. A different PR, fork, changed push destination, missing branch ownership, missing checkout or unavailable thread needs your attention. If the parent closes unmerged, answer the shaper’s question through the chief to continue on the project base or abandon the child.

### Checks after merge

When sm records a merge, it follows checks on the final PR head and the commit
that landed on the base branch. This covers attached work and hand-offs under
both merge policies. A separate job runs every minute, even when nothing else
is in flight. It gives checks five minutes to appear and tracks unfinished
checks for up to 24 hours. GitHub read errors leave the result unknown.

A new failure appears in **Needs you** in the Mac Inbox and `sm status`.
The Chief can also tell you which packet, PR, check and commit failed.
Open the Inbox row to see the evidence and follow the check link.
A failure on the base branch can come from an earlier change. sm checks
the preceding base commit and identifies an existing failure without
sending another alert for each PR in a stack.

A passing rerun clears the failure on that commit. A pass of the same
check on a later base commit clears earlier failures too. To dismiss
an alert, ask the Chief or use the number from `sm status` with
`sm -i <project> dismiss-check <number>`. Dismissal leaves GitHub alone.

This job never starts a fix or reruns CI. Merges, hand-offs, deploys and
releases proceed independently. Run `sm -i <project> check-merges` for one
manual pass.

## Private client service

Run these commands once on the mini from the desktop user's terminal, using
the pinned install. One LaunchAgent covers every project under `SM_ROOT`
(normally `~/.shape-manipulator`), including projects added later.

```sh
sm client install
sm client status
```

The service listens only on `127.0.0.1:8736` by default. `sm client serve`
runs it in the foreground for development. Use `sm client restart` after
editing settings. Upgrades refresh and restart an installed job automatically.
See the [launchd guide](ops/launchd/README.md) for logs and previewing the job.

### Private HTTPS from another device

Give sm its own [Tailscale Service](https://tailscale.com/docs/features/tailscale-services).
Reserve the hostname for sm on every port because browsers share cookies
across ports. You configure Tailscale yourself, outside sm.

1. **Check the mini first.** Run `tailscale serve status` and note the sites
   and paths already served. Never replace the site at the mini's main HTTPS
   address. Leave the [Mac update feed](macos/UPDATES.md#update-site) under
   `/shape-manipulator/` at its original address. Installed apps have it built in.

2. **Before tagging the mini**, have local access ready in case you lose remote
   access. A Service host needs a [tag](https://tailscale.com/docs/features/tags).
   Tagging replaces user ownership, so rules based on your user may stop
   applying. Check how you reach the mini, including ordinary key-based SSH.
   Make sure the access rules allow those connections to the new tag.
   A tagged mini loses
   [Taildrop](https://tailscale.com/docs/features/taildrop) and can't use
   [Tailscale SSH](https://tailscale.com/docs/features/tailscale-ssh) to
   connect to user-owned devices. Once ready, apply the tag to the mini.

3. **Create the Service.** In the Tailscale admin console, enable
   [HTTPS certificates](https://tailscale.com/docs/how-to/set-up-https-certificates)
   and go to **Services → Advertise → Define a Service**. Certificate names
   are public, so choose an unused name that gives nothing away, such as
   `sm`. Set the endpoint to `tcp:443` and select **Add service**. Allow only
   your own devices to reach `svc:sm` and keep Funnel off.
   On the mini, advertise the Service with [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve).

   ```sh
   tailscale serve --service=svc:sm --https=443 127.0.0.1:8736
   ```

   In **Services**, approve the mini as a host if approval is pending.

4. **Configure sm.** In `~/.shape-manipulator/.client/server.toml` (or
   `$SM_ROOT/.client/server.toml`), set `serve_host` to the exact lowercase
   Service hostname printed by Serve. Omit the scheme, port and path.

   ```toml
   serve_host = "sm.example-tailnet.ts.net"
   ```

   Keep the listener on loopback. Run `sm client restart`, then `sm client status`.

5. **Check before pairing.** From another tailnet device, substitute your
   Service hostname and run these checks without signing in.

   ```sh
   curl -i https://sm.example-tailnet.ts.net/v1/health
   curl -i https://sm.example-tailnet.ts.net/v1/projects
   ```

   Expect HTTP 200 with `sm-client` for health and 401 for projects. Open a
   fresh SSH connection to the mini and recheck the existing sites and update
   feed at their original addresses.

**If `curl` works but the Mac app can't connect**, check the laptop's system
proxy settings. The app follows them by default and `curl` doesn't. Check
whether the service hostname already matches an exception such as
`*.ts.net`. A proxy app that captures all traffic may still handle that
connection.

**If Work refreshes but live updates or Chief keep dropping**, look in
**Preferences → Copy Connection Log**. Repeated opens with no events
while ordinary reads stay fast can mean a streamed response is being
held back. If you use a proxy, check its traffic log and whether it
forwards `text/event-stream` responses as data arrives. Compare with
another network if possible. Slow reads or a stream that delivered
events before going quiet can also point to a poor connection.

**After the mini restarts**, the client service starts when the desktop user
logs in. It may be unavailable until then. This restart scenario is untested.

### iPhone Home Screen app

Set up [private HTTPS](#private-https-from-another-device) first.
Keep the phone connected to the tailnet.

1. In Safari, open the Service URL, such as `https://sm.example-tailnet.ts.net/`.
   Tap **Share → Add to Home Screen**, leave **Open as Web App** on if
   offered, then tap **Add**.
2. Open **sm** from the Home Screen. Pair here so the installed app has its
   own sign-in. [WebKit copies cookies when you add the app on iOS 17.2 and
   later](https://webkit.org/blog/14787/webkit-features-in-safari-17-2/).
   Safari and the installed app use separate storage after that.
3. In a private terminal on the mini, run `sm client pair iPhone`. Paste the
   one-use code into **Pairing code** and tap **Sign in** within five minutes.
   If the code expires, generate a new one. If the reply gets lost, check
   `sm client devices` and revoke any unused pairing before trying again.
4. Tap the account icon at the top right. Match the device ID with
   `sm client devices` on the mini. The phone starts read-only. To allow
   decisions and reviews across **all projects**, run `sm client grant-write DEVICE_ID`.
   **Go can start agents that run code on the mini.**

**Inbox** opens to **Needs you** across projects. Tap a row to read it or
**Projects** to see each project's current packets. Go approves a packet,
No-go rejects it, Defer parks it, and Bring back returns it for a decision.
Read the effect and confirm. You can add a note to No-go or Defer.
Accept adds a hand-in to intake with the original or edited summary.
Dismiss needs a reason. Use Chief or the Mac for questions and other stuck work.

You can confirm a decision or review while the phone refreshes or reconnects.
**Sending…** means the phone saved your choice and is waiting for the mini
to confirm it. Tap **Cancel** before it leaves the phone. If the reply gets
lost, the app checks what happened before trying again. If a proposal
changed, read the new brief and decide again.

If the app reloads with an unsent decision, hand-in review or Chief text,
look for **About to send…**. You have five seconds to tap **Cancel** once
the action comes into view. If you leave during those five seconds, they
start again when you return. The five-minute limit still applies.

Keep the app open or return within five minutes for automatic delivery.
Time away counts. After five minutes choose **Send now** to give it another
five minutes or **Discard**. The same limit applies to Chief text messages.
Open from the Home Screen after an sm upgrade to load the current app.
There is no separate app update.

Use `sm client remove-write DEVICE_ID` to disable decisions and reviews.
Chat has its own grant. **Sign out** in the account menu revokes this pairing
and clears saved drafts and unfinished requests. For a lost phone, revoke it
from the mini with `sm client revoke DEVICE_ID`. Pair again to restore access.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/phone-inbox-dark.png">
  <img src="docs/phone-inbox-light.png" width="270" alt="Needs you across projects on an iPhone-sized screen">
</picture>
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/phone-packet-dark.png">
  <img src="docs/phone-packet-light.png" width="270" alt="A proposed packet with its acceptance checklist and decision buttons">
</picture>

#### iPhone notifications

On iOS 16.4 or later, open sm from the Home Screen. Tap the account icon,
then **Notifications → Turn on notifications**. Tap **Allow**, then
**Send test notification**. If you declined, enable sm under **Settings →
Notifications** on the iPhone. Check Lock Screen delivery and Focus there
if the test doesn't appear. [Apple's Web Push guide](https://developer.apple.com/documentation/usernotifications/sending-web-push-notifications-in-web-apps-and-browsers)
describes the Home Screen requirement.

You can close the app or lock the phone. New proposals, questions, blocked
or failed work and hand-ins across all projects alert within about a minute
under normal conditions. A burst in one project gives you a count. With
[chat access](#talk-to-chief-on-the-phone), you also get a heads-up when
the hosted Chief finishes replying or needs permission while you're away.
Keep that conversation open on the phone or actively use it on another
device to keep those chat alerts quiet.

The Lock Screen shows the project and kind of alert. The details stay in
sm. Tap to open the current packet, hand-in, conversation or project's
**Needs you** list. You can only answer a permission request inside chat.
Use **Turn off notifications** to stop alerts on this phone. Sign-out and
device revocation also stop new sends.

The mini needs outbound HTTPS to `web.push.apple.com`. Apple receives
the subscription destination, the mini's HTTPS origin for sender
identification and an encrypted payload. No public listener is needed.
Keep Tailscale available to open sm. Delivery is best effort. Old alerts
expire quickly and a push already accepted by Apple can still arrive.

#### Talk to Chief on the phone

Verify the phone’s ID and [set up the hosted Chief](#allow-chief-chat-from-a-device)
on the mini. Run `sm client grant-chat DEVICE_ID` there. **This permits chat,
files and approvals in every project. Chief can run commands and make changes
even if the phone has no write grant.** Use `sm client remove-chat DEVICE_ID`
to turn chat off.

Open **Projects**, choose a project and tap **Chief**. From a packet, hand-in
or shaper question, **Discuss with Chief** adds its reference to your draft.
You can edit it before sending. This leaves the decision or review open.
Terminal chats, syncs and research threads stay separate.

* The phone opens the Mac app’s running conversation. After a minute without
  input on the Mac, you get control immediately. Otherwise tap **Take over**
  to move it here. Choose **Take over** on the Mac to take it back.
  The phone reconnects after a reload. When Chief is stopped, check the
  reason and choose whether to resume or start fresh.
* Return adds a line. Tap the arrow to send text even while reconnecting.
  If Chief is busy, the text waits for the turn to end. Time spent connected
  and waiting for that turn doesn't count against the five minutes.
  Open Chief to take over from the Mac or resume a stopped conversation.
* With a live chat, use the paperclip for up to
  10 photos or files, 10 MiB each and 20 MiB total. You can send files alone.
  The mini keeps uploaded copies for 30 days.
* Check the tool, summary and reason before choosing **Allow** or **Deny**.
  **Interrupt** ends the current turn. **… → Stop Chief** shuts down the
  project’s host. Both deny pending requests.
* Read **Earlier messages** at the top and tap **Latest** to return. Leaving
  the app lets Chief keep working. On return the phone catches up without
  taking control from another device.
* This phone saves draft text per project. After a reload, reattach any
  unsent files. If the phone can’t confirm delivery, check the conversation
  before sending again. The phone won’t resend an uncertain message.

<img src="docs/phone-conversation-light.png" width="245" alt="Chief replying with formatted notes on the phone">
<img src="docs/phone-permission-dark.png" width="245" alt="A permission request with the command, reason and decision buttons">
<img src="docs/phone-takeover-light.png" width="245" alt="The option to take over a conversation active on the Mac">

### Sign in a native device

In a private terminal on the mini run `sm client pair "Laptop"`. Give the
one-use code to that device. Within five minutes it sends `POST /v1/pair`
with `Content-Type: application/json` and body `{"code":"…"}`. Save the
returned `token` in the device's Keychain and send it in the
`Authorization: Bearer …` header on each request. Never put it in a URL,
shell argument or log. Pair each device separately. Anyone with a valid
token can read all current and future projects.

Use `sm client devices` to see IDs, names, permissions and last use. Run
`sm client revoke DEVICE_ID` to block that device and disconnect its stream.
Revoke a lost credential before pairing again.

Start with `GET /v1/projects`. Send its `cursor` as `Last-Event-ID` on
`GET /v1/updates` to follow changes while fetching views. The
[v1 contract](docs/spec.md#private-client-service) covers the read paths,
resuming and recovery. Chat has its own grant and stream. The service offers no file downloads.

### Allow changes from a device

New and existing pairings start read-only. **Go can start agents that run
code on the mini.** A grant covers every current and future project. Check
the ID against the pairing response before granting it. On the mini, run

```sh
sm client devices
sm client grant-write DEVICE_ID
```

Use `sm client remove-write DEVICE_ID` to block new confirmed changes and
access to past results. Work the service already accepted can finish. This
leaves sign-in and any Chief chat access in place.

After confirmation a client can send a [packet decision, hand-in review
or settings batch](docs/spec.md#confirmed-changes). Send the reviewed
snapshot sequence for a packet or the public revision for settings. A stale
view requires a refresh and another confirmation. Only pending hand-ins can
be reviewed. A dismissal reason is optional on the Mac and required on the phone.

Use a fresh random UUID as `request_id` for each confirmation. After a lost
reply, look up the receipt from the same device with the identical request
and `X-Sm-Replay: 1`. Check for `receipt_only: true` in the native project
list first. If the original never arrived, the lookup reserves the ID against
late delivery. Only time-limited Mac decisions and reviews can then use
a new ID automatically within the original five minutes. Results are
available for 30 days. An expired ID returns `410 request_expired` and can
never trigger the change again. Check `saved` and `restart` separately.
If a restart failed or the outcome is uncertain, check the project on the
mini before taking further action. See [retry and recovery](docs/spec.md#retry-and-recovery).

### Allow Chief chat from a device

**Chief can run commands, change settings and act on your word.** Only
grant chat to a device you trust with the full conversation and approvals
for every project. On the mini, check the pairing ID and run

```sh
sm client devices
sm client grant-chat DEVICE_ID
```

Use `sm client remove-chat DEVICE_ID` to disconnect that device from chat
and keep its other access. To return a device to read-only access, remove
both grants. To block all access use `sm client revoke DEVICE_ID`.

Keep the mini signed in to the desktop and Claude Code signed in to your
subscription. Install the project's Chief host with
`sm -i <project> install-launchd`. The [chat API](docs/spec.md#chief-chat-over-https)
uses that same host and conversation as the Mac app. Checking
`GET /v1/projects/{project}/chat` never launches Claude.

Only one device controls each project's chat. After 60 seconds without
input, opening the running chat on another device can take over without a
prompt. You can also take over immediately. The previous device sees the
takeover and can take it back. On the Mac, choosing Chief (⌘1) or Discuss
takes control immediately over either connection. An automatic reconnect
leaves the phone in control even after the minute expires. Disconnecting leaves Chief working and any approval pending.

A client saves the stream and last displayed sequence to recover missed
output. After a lost send, approval, interrupt or stop reply, the apps look
up the original receipt. If the service returns `delivery_unknown`, check the conversation
before deciding whether to try again. A device can send up to 10 files in
one message, 10 MiB each and 20 MiB total.

## On the laptop

The [shared browser proposal](docs/shared-browser-design.md) explores how to
point out a problem in a MacBook tab to a research thread running on the mini.
This is a design for future work.

Download the Mac app ZIP from the most recent GitHub Release that includes it, unzip it on the laptop, and move **Shape Manipulator.app** to Applications. The app and server can have different release numbers. The app supports Intel and Apple silicon on macOS 14 or later. This personal build is ad-hoc signed. A downloaded copy that macOS asks you to approve can be opened through Privacy & Security after the first launch attempt. For development builds, run `macos/build.sh` on a Mac with the Xcode Command Line Tools.

Development and release builds copy the full icon from `macos/Tangram.icns`. To change the icon, edit `macos/Tangram.swift`, run `macos/make_icon.py` on a Mac and commit both files.

The app checks for updates over the tailnet at launch and every four hours. When **Update available** appears in the toolbar, click it to review the update. Sparkle downloads and installs it only if you choose to proceed. You can also use **Shape Manipulator → Check for Updates…**.

In a laptop terminal, connect to the mini once using your normal SSH host or alias and verify its host key. The app uses that SSH configuration and key-based login. With `sm` 0.8 installed on the mini, check the backend from the laptop with:

```sh
ssh my-mini '"$HOME/.local/bin/sm" -i csa snapshot'
```

Open **Preferences** (⌘,), enter the same SSH host and click **Apply**. Choose an instance from the **Project** menu or the project name at the top left. Press **Ctrl-Tab** for the next project or **Ctrl-Shift-Tab** for the previous one. Both shortcuts wrap around in menu order outside text editors and sheets. The app remembers the project list so you can switch projects offline.

For chat, live updates and changes over HTTPS, set up the [private client service](#private-client-service) and
its [Tailscale Service](#private-https-from-another-device) on the **same mini**.
Keep the SSH host in Preferences. The Mac compares the service’s ID with
`sm client mini-id` over SSH before sending the code or linking saved data.
Use a different host or alias for a different mini.

1. Run `sm client pair Laptop` in a private terminal on that mini.
2. In **Preferences**, enter the Tailscale Service hostname, such as
   `sm.example-tailnet.ts.net`. The app adds `https://` if you leave it off.
   Only port 443 is supported. Leave out paths and queries. Paste the one-use
   code within five minutes and choose **Sign In**.
3. Check **Using client service** and the project menu. A read-only pairing
   covers all projects, hand-in details and model choices. Preferences shows
   both write and chat permissions. Match the device ID with `sm client devices`
   on the mini before granting either permission.
4. To enable packet decisions, hand-in reviews and settings saves, including
   resets and the optional server restart, run `sm client grant-write DEVICE_ID`
   there. **Go can start agents on the mini.**
5. For Chief and Discuss with Chief in Work, run the displayed
   `sm client grant-chat DEVICE_ID` on the mini. **Chat lets this Mac ask
   Chief to run commands in every project**, even with write access off.
   Grant changes take effect while the app runs. Removing chat permission
   disconnects this Mac and keeps Chief running and the draft intact.

A sign-in that still needs verification gets the same check on opening. If SSH is unavailable
for that check, you can still read. Choose **Retry Check** in the main window once
SSH works. A mismatch stops the service for that host. Once verified, the
same host and address can use the service for normal operation without SSH. If the mini
lacks support, run `sm upgrade` on the mini and refresh the app.

If sign-in fails, Preferences shows what to check. For a saved view, hover
over **Updated** for details about a failed read.
For a name lookup failure, check the hostname and Tailscale DNS. For a timeout
or lost connection, check that both Macs are online and connected to Tailscale.
For HTTPS errors, check the hostname, the laptop’s clock and the certificate
served by Tailscale Serve. An HTTP 502, 503 or 504 means a server answered
but the client service behind it may be stopped. Run `sm client status` on
the mini. A problem loading one project is reported separately.

Choose **Preferences → Copy Connection Log** to see when the update and
Chief streams connected or dropped, how long each lasted and the reason.
The log distinguishes no body bytes, bytes without events and a stream
that delivered events before stopping. Each HTTPS request has its own
line, including actions, receipt checks and Chief requests. The last 600
entries stay on this Mac across launches. The log omits addresses, project
names, IDs, proxy identity, credentials, contents and raw errors.

For a slow request, compare the total with **mini**. Its breakdown shows
time waiting for sm, GitHub or Git, and processing. **Network** is a rough
estimate that includes delays on the Mac. Check connection setup, reuse,
proxy use, first byte and transfer for clues. An older mini shows as
**mini unknown**. When one cause clearly dominates a request you’re waiting
for, the project toolbar briefly says **Slow connection** or **Slow on the mini**.
A separate **work change** line estimates the age of an outside change
when Work showed it. See [how to read the log](docs/mac-work-latency.md#a-few-minutes-on-the-distant-laptop).

Use **Connection** and **Apply** to switch Chief chat, reads and changes between
the client service and SSH. The sign-in, selection, saved views and Inbox history
stay in place, along with the chat transcript, reading position, draft and files.
The app never switches automatically. **Sign Out** deletes the Keychain
item and selects SSH. To invalidate a device on the mini, find its ID with
`sm client devices` and run `sm client revoke DEVICE_ID`. The app pauses
service reads and asks you to sign in again. If a code was consumed without
a usable sign-in, revoke that device and pair with a new code.

Updating the app or sm on the mini keeps your sign-in. The credential stays in the login Keychain. Because the app is ad-hoc
signed, macOS may [ask for Keychain access again after an update](https://support.apple.com/guide/keychain-access/if-a-trusted-app-asks-for-keychain-access-kyca1331/mac).
Allow access only for an update you trust. If you deny access or the
Keychain is locked, saved views stay available. Unlock it and choose
**Retry Keychain** in the main window. You don’t need another pairing code.

Short SSH commands across projects share one connection to that host. The app manages its own private socket and closes it on quit or host change. You don't need to edit your SSH settings. If sharing is unavailable, commands can connect separately. Chief chat keeps its own connection.

Work, the open packet, Backlog, Merges, Recent activity, Wiki and Project Settings show their last successful reads immediately, even after quitting and reopening the app. The app refreshes quietly. **Updated** shows the time of the saved copy and includes the date for older days. After about three minutes of failed connections while your Mac is awake, **Can’t reach the mini** appears for the affected project. It clears as soon as the app makes contact. Use **Retry** to check again. Hover over the time for details.

The window shows one connection problem at a time. For a command, click
**Copy Command** and run it on the mini. To see which grant you need,
open a decision, hand-in review, settings confirmation or Chief chat.

You can decide on a packet or review an opened hand-in from the copy on
screen, even during a refresh. The mini checks whether that packet changed
or the hand-in was already reviewed. If so, check the latest version.

With the **client service**, a verified Mac with write access can take
these actions offline. Update sm on the mini and refresh once to give saved
copies a project history. Once the Mac saves your choice, **Go** moves
the packet from **Needs you** to **Queued**. You can keep deciding while
**Confirming…** is visible. Defer and Undefer move the packet right away.
No-go and Dismiss take it out of Work. Land PR shows **Waiting to land** and
Cancel landing clears that status. If GitHub already has the merge request,
Work restores the mini’s status and tells you the request can still finish.
Reviewing a hand-in clears its Inbox
request and shows the outcome in the sheet and on linked merges. The mini
reports when a worker starts and how a rebase or landing turns out.

Confirming commits your choice. The app keeps it across restarts and checks
the receipt before retrying a lost request. If the packet changed elsewhere
first, the app tells you the decision wasn’t applied and refreshes the packet.

After **five minutes**, including sleep and time with the app closed, the
app pauses. Choose **Send now** for another five minutes or **Discard**.
If delivery is uncertain, choose **Check receipt** first. Check unknown
outcomes on the mini. Requests stay with the original sign-in and project
history. The app never switches connections on its own. With **SSH**, Work
shows the expected landing or cancellation while the command runs. The app
tries once and reports an uncertain result without resending.

**Project Settings** still needs a current read before you can confirm a save.
Choose **Reload settings** to read again. The
app reports a settings save and server restart separately and never repeats
an uncertain restart. Private copies live under `~/Library/Application Support/Shape Manipulator`
in `ReadCache`, `Inbox/Briefs` and `PendingChanges`.

Use the toolbar or View menu for Chief (**⌘1**), Work (**⌘2**) and Inbox (**⌘3**). Each fills the window.
The **More views** menu (•••) opens Backlog (⌘4), Merges (⌘5), Wiki, Recent activity and
Project Settings. Press Esc or click the back arrow to return to the primary view.
The app remembers the last view for each host and project across launches.
New projects open in Work. The running app keeps Chief and Settings drafts and the place you were reading.
Chief, Inbox, Merges and Project Settings work independently of the snapshot, even if it fails.

Open **Merges** (⌘5) for a daily list of what landed across **All projects** on this
host or just the **Current project**. Read down to **New since your last visit**.
Each merge shows what you can do now. At the top, each concern shows its
reason and the linked hand-in’s current review state. When Codex has a suggestion, an **Idea** appears below the blurb.
Click a handle there to open its pull request. Older entries use their
one-sentence summary. Click a merge to open
the packet in its project. If it has aged out of Work, you can still read the saved
entry and follow its PR link. Choose **Load older merges** for more history.

**Inbox** opens on **All projects** on this host. Choose **Current project** to
narrow the list. **Needs you** puts stuck work first, followed by decisions,
due syncs, hand-ins and shaper questions. Questions a week old have their own
quieter section. Handle something anywhere and it leaves on the next refresh.
The last known work stays visible during retries. If a project has no saved Inbox, a failed read offers **Retry**. The app only says
you’re clear across all projects once it has checked them all.

Click to select a row. Command-click toggles, Shift-click selects a range and
⌘A selects all visible rows. Double-click or press Return to open the packet
in Work, review a hand-in or expand the row. Answer shaper questions in Chief.

Open one hand-in to read the full brief, follow its source packet and see the file
list. Edit the intake wording if needed and choose **Accept into intake**, or
choose **Dismiss…** to close it with an optional reason. **Discuss with Chief**
adds the hand-in ID to a draft for that project. Ask Chief to inspect the files.
A lost reply triggers a receipt check on the client service or a read of the hand-in over SSH.

**Updates** groups research results and the latest PR feedback by project.
**Clear updates** clears the projects shown. Use the toolbar or context menu
to mark events read or dismiss selected updates. Delete also dismisses updates.
These actions are local to this Mac. Waiting work stays visible even when it
ages out of the saved history of 200 events per project.

**Banners** arrive only while Shape Manipulator is running, even with its window closed
or minimized. The client service reports changes across all projects within a few seconds.
For SSH reads, allow one **SSH auto-refresh** interval (5 minutes by default)
plus read time. The selected project can update sooner. Quit with ⌘Q to stop updates.

- By default, banners name the project for blocked questions, proposal decisions
  (including flags and fresh decisions after go), attached plans, Codex check-ins, run or service failures,
  blocked merges, failed checks after merge, PR feedback needing you, research answers, finished or failed first
  turns and due syncs. Work problems such as a closed parent or an answer that couldn’t
  be passed on also get banners.
- Merges from one project within 20 seconds of the first arrival share a quiet banner.
  PR openings, routine feedback and minor revisions have banners off by default.
  New shaper questions and hand-ins arrive silently.
- Change these choices in **Preferences** (⌘,) and click **Apply**. The first banner
  requests macOS permission. Preferences indicates if permission is denied.
  The app saves Inbox entries even if notifications fail or are off.
- A new project starts quietly. On launch, wake or recovery from a failed Inbox read, each project can
  send one **Still needs you on return** banner. It counts outstanding requests,
  blocked merges, due syncs, runs that are still failed and other Work problems.
  It skips kinds you turned off, things already announced and news such as merges
  and research answers. The first launch after an upgrade can include outstanding
  work from before the app started tracking banners.
- Click the return banner to open a single packet or, for several things or a
  due sync, that project’s Inbox. An older mini may lack current failure details
  and supply extra Work problems only while the window is open.

Click a banner to open the packet in its project's Work view, or the corresponding
Inbox entry for other events. A merge banner reveals the newest merge in its group
in Merges. An open editing
sheet waits for you to finish. Arrivals leave your view, drafts and Chief alone.

To inspect a page on the mini, run `sm -i <project> notices --after 0 --json`.
Add `--waiting` to see only outstanding requests.
Pass the returned `through_seq` as the next `--after` while `has_more` is true.
Use `--limit` to request 1–500 notices per page (default 200).

With the client service selected, the app follows one update stream. It
catches up on launch, wake or a service restart. With a current mini,
the app detects a silent stream in about ten seconds on a quick connection.
It allows about 15 seconds after a slow start or repeated stalls. Returning
to the app, clicking, typing or regaining network access can bring a retry
forward. When a stream keeps stalling, the app spaces attempts up to
45 seconds apart after each drop and resumes automatically when data
flows again. A healthy stream stays open through network changes. A change
refreshes the affected projects, including their background snapshots while
the window is open. Work refreshes active runs every 15 seconds and Project
Settings refreshes every minute while visible.

The mini checks projects about once a second and wakes connected devices
as soon as it publishes a change. While live updates are unavailable or
still catching up, visible Work checks the selected project about five
seconds after each successful read finishes. The app waits 15 seconds
after a failed read or in other views. These extra reads run only while
the window is open and the Mac is awake. They stop when live updates
return. If the mini has replaced the project, the app clears its old
saved views and Inbox before showing the new history.

**Refresh** (⌘R) and **Retry** also read the selected project while live
updates are down. Look below the project name for **Refreshing…** and then
**Updated** with the time, including seconds. If the read fails, the app
says so and keeps the last good copy. During a slow read, repeated requests
schedule one more read when it finishes.

With SSH selected and the window open, the app discovers projects and refreshes every project's snapshot on the current host. The default interval is 5 minutes. Use **SSH auto-refresh** in Preferences to choose 15 seconds, 1 minute, 5 minutes or 20 minutes. The app remembers your project and interval. Background snapshot reads run one at a time. A failed background read keeps the last snapshot and retries at the chosen interval.

In SSH mode Refresh (⌘R) and wake replace a slow read with a fresh one. When the network changes, the app checks the heartbeat and Inbox while working reads continue. While waiting for the first snapshot, the app shows elapsed time after five seconds. It retries a failed refresh after 15 seconds. Role tokens stay on the mini.

Open **Project Settings** to see the selected instance’s public configuration. **Reload settings**
reads it again from the mini. Choose **Edit…** to change [shaper and hold rules](#shaper-and-hold-rules),
merge policy, hand-off lanes, role agents, models and efforts,
chief permission mode, shell access or idle timeout, the project context folder, the runbook path, a route or the service tier.
Each route shows its model, effort and source. Choose **Reset to built-in** to follow sm releases.
Use **Overrides** on the default route
to set or clear a temporary model or effort. **Edit…** starts from the saved pair. Choose **Update draft**
to stage each change locally. The draft lists the old and new values. Use **Undo**
for one change or **Discard** for the whole draft. Switching projects and reloading
keep the draft for that host and project while the window is open. The project
picker marks projects with drafts. More views shows unsaved changes or a failed save.

Choose **Save…** to review all changes together. The sheet offers one optional
server restart when applicable and lists the settings it applies to. Confirm with
**Save**. If validation fails, correct the draft and save again. If settings changed
on the mini, discard the stale draft to see the reloaded values.

Project Settings loads the mini’s model catalogs separately when it opens.
Research, other Codex roles and each route have their own model and effort menus.
**Service tier (all routes)** applies to hand-offs and attached plans. You can stage
a model and its compatible effort and tier together.
When a catalog is unavailable, use **Retry catalogs** or type the values. The mini
still validates each save. A model without a tier list accepts a typed tier.

Each row says when the change takes effect. A requested restart waits for active work
to finish. Hosted Chief reloads model, effort, shell and idle timeout changes
automatically when idle. Timers, sync frequency and other settings outside the `sm config` edit list
are read-only. Run `sm -i <project> config --json` on the mini for the same public view.

To diagnose a stall, run this on the laptop. Each SSH command has a request ID linking its start, result and any forced kill. A timeout marked “remote shell reached” means the laptop received the mini’s marker just before it invoked `sm`. Look for successful heartbeats during that snapshot read to help narrow down where it stalled.

```sh
/usr/bin/log show --last 1h --predicate 'subsystem == "local.shape-manipulator.monitor" AND category == "ssh"'
```

The app also checks the selected instance's event sequence every 15 seconds and refreshes when it changes.

Click any packet in **Work** to open its page. The page shows the brief, status,
dependencies, decision note, current activity and pull request details. Recently
merged packets show the PR links and either a pending summary or the completion record. The page updates on refresh and
stays open for that project when you switch projects or views. Use **Back to Work**
or **Esc** to return to the same place in the list with your sections and questions
still expanded. Back also works if the packet drops out of Work.

On the packet page, choose **Go**, **No-go** or **Defer** on a proposal or discussion, **Undefer** on a parked packet, or **Dismiss** on a failed packet. Check the handle and title before confirming. Go is final and starts work in the packet’s selected mode. You can add a note to no-go or defer. Dismiss asks why you deliberately closed the PR.

For an open, unjoined `review` hand-off, choose **[Land PR](#approve-a-landing)** even if the PR conflicts or a rebase stopped. Under `auto`, Work shows why the PR is blocked. Ask the Chief for a rebase if it needs one.

For an approved packet waiting to start, choose how soon you need it.

- Choose **Run next**, ask the Chief to “run hx next” or use `sm -i csa decide hx run-next` to put it first among ordinary approvals. It still waits for a free lane. Work hides the button on the first ordinary approval when it’s ready.
- Ask the Chief to make hx **urgent** or run it **right now**, or use `sm -i csa decide hx urgent`. The hand-off starts in its own lane as soon as it’s ready. Work and `sm status` mark it **Urgent**. Before dispatch claims it, choose **Clear urgent**, ask the Chief to clear urgency or use `sm -i csa decide hx not-urgent` to return it to the ordinary queue.

Over SSH the app runs `sm -i <project> decide <handle-or-id> <action>` on the mini. For example, `sm -i csa decide k7 defer --note "After the release"` records the decision as `human:app`. The chief sees app actions on its next catch-up or status check and flags any conflict with your conversation.

To move one approval before another, ask the Chief to “run hx before yg” or use `sm -i csa decide hx before yg`. This changes queue position only. Urgent hand-offs still start independently.

Once a parent starts, its hand-off children run ahead of unrelated ordinary hand-offs as soon as they are ready. Work and `sm status` show waiting children in their expected queue positions and name the parent. To interrupt a chain, use **Run next** or move another approval before the child after the parent starts.

Open **Recent activity** for events, hand-off steers and run costs. For a check-in, open the Codex link directly. To join another packet, click the attach command on its page to copy it, then paste it into a terminal on the mini. From there, you can [continue in the Codex desktop or phone app](#joining-a-packet-from-the-codex-desktop-or-phone-app).

**Chief** opens the Mac app's experimental chat view for the selected project.
On the mini, the project's chief host (`sm chief-host`) runs Claude and keeps the
conversation live even if every device disconnects. Install its LaunchAgent
with `sm -i <project> install-launchd` or `sm upgrade`. Stay signed in to the
mini's desktop so Claude Code can use the login Keychain. Sign Claude Code in to
a subscription there. Once you start a hosted conversation, the project's
server brings it back after a crash or desktop login. It resumes the same
conversation without sending a message, running a turn or claiming control.

Chief shows your saved conversation immediately, even offline. The app keeps the
displayed messages and tool names in the private read cache for each host and
project. When the Mac app is in front, Chief resumes your last hosted conversation
automatically in the Chief tab or beside a proposal. This works on launch, Back,
Esc, project switch, wake, network recovery and after a reload or an
optional idle timeout. You can read and draft offline.

With the **client service** and chat permission, press **Send** at any time
in Chief or beside a proposal. The app saves the message and its files
privately on this Mac before clearing the composer. You can quit and return
to the chat without losing them. Messages show **Sending…** and go in order
when this Mac has control and Chief is ready. **Cancel** is available until
delivery may have begun. The app removes its waiting copy after confirmation
or discard. Text and files you haven’t submitted stay in memory.

You can switch views or projects, close the chat beside a proposal, or
close the window. While the app runs, each project's waiting messages can
still reach the same running Chief. The Mac reconnects after a short drop
without taking control from the phone. It disconnects a hidden chat once
the queue is empty or the next message needs you.

After five minutes, choose **Send now** or **Discard**. Sleep and time
after quitting count. Waiting for a turn while connected doesn’t. If you
start a different conversation, choose **Send here** to move a waiting message
into it. With **SSH**, Send still requires a live, idle chat. Check the
transcript before sending again if an SSH reply is lost.

After **Stop** on any device, choose **Resume** in the chat. You’ll also see
**Resume** if the mini can’t confirm why Chief stopped or three attempts fail.
If another device has control, choose **Take over** to move the chat here.
Clicking **Chief** (even when selected) or pressing **⌘1** can also resume or
take control. SSH can use a saved conversation ID on an explicit resume.
Terminal Chief is separate. With no hosted
conversation, choose **Start a new conversation** to begin. A fresh start removes
the previous local transcript. A deliberate second attachment takes over and
disconnects the first.

If the resumed chat is empty, the app loads the last six messages from the mini.
Scroll to the top or click **Load earlier messages** to read further back.
Switching views or projects keeps each draft and reading position in memory.
When you reconnect, the app asks the mini for missed events. Closing the window or
sleeping the laptop also leaves the chat running on the mini.

Press Return to send a message. Shift-Return and Option-Return insert a line
break. Pasting keeps paragraph breaks. The message field grows to about 15 lines
or 40% of the window height, whichever comes first, then scrolls inside.

Use the paperclip to choose files, drop them on the message field or paste a
screenshot or files. Click the × on a chip to remove it. You can send attachments
with or without text. Each message can include up to 10 files, 10 MiB each and
20 MiB total. The chief sees supported images directly and can open other files
with Read. The mini keeps the uploaded copies for 30 days.

You can select and copy text in Markdown messages. Expand a tool summary to see
each call. For a pending approval, read the reason and check the command before
choosing **Allow** or **Deny**. Both Mac connections show the mini’s local
paths in messages and prompts. The phone replaces them with `[local path]`.
Credentials stay redacted on both devices.

If a service reply is lost, the Mac checks the mini’s receipt. It can try a
message again once the mini confirms it didn’t go through. If time runs out
first, choose **Check receipt**. If delivery stays uncertain, check the
conversation on the mini before removing your local copy. Permission answers,
Interrupt and Stop always need a live chat.

The mini reloads Chief automatically if its launch changes. This includes a
new sm release, updated instructions, adding a managed service, a new attachment
grant and changes to permission mode, shell access or the idle timeout. It waits for the turn
and any pending approvals to finish. No device needs to be connected.
The app continues the transcript after a confirmed handover or reloads it
from the host if it missed the end of the old session. Restarting the server
or saving unrelated settings leaves the chat running if the launch is unchanged.

**Interrupt** stops a turn. **Stop** shuts down the chief host and denies pending
requests. The app asks for confirmation during a turn. The chat stays stopped until
you choose to resume. To start fresh while stopped, choose
**Start a new conversation…** from the **More** menu and confirm. If the app
reports an incompatible chief host protocol, check for updates to both the app
and `sm` on the mini.

To continue in a terminal, press **Stop**. On the mini, find the stopped chat's
`session` in `sm -i <project> chief-host --status`, then run
`sm -i <project> chief --resume <id>` with that value.
Exit the terminal chief before resuming in the app.

Run `sm -i <project> chief-host --status` to check the chief host's sm version,
conversation ID, attachment, pending requests and detached idle time. After three
failed restarts, status and chat show the reason. Resolve it and choose **Resume**.

After a slow hosted start, run
`sm -i <project> call chief_launch | python3 -c 'import json,sys; print(json.load(sys.stdin).get("timings_ms", "No timings yet"))'`
on the mini. Use it before another launch in that project. The millisecond
durations overlap. Compare `process_to_ready` with `publish` (including
`fetch`), `scratch`, `runtime_wait` and `claude_start`. Only `runtime_wait`
counts time still waiting for SDK and tool loading after workspace preparation.
[Startup timings](docs/spec.md#chief-host-sessions) describe which steps apply.

By default the host stays up indefinitely. A saved `policy.chief_idle_seconds`
still stops it after that many seconds detached and idle or waiting for approval.
Expiry denies waiting approvals. A working turn has no deadline. To set a two-hour
timeout, run `sm -i <project> config policy.chief_idle_seconds 7200`.
To keep Chief running, reset that row in Project Settings or run
`sm -i <project> config policy.chief_idle_seconds --clear`.

**Backlog** lists open and held intake items newest first, with hold reasons and questions from linked open tensions. **Wiki** shows pages, summaries for the last five compactions when available, and the latest weekly comparison. Opening Wiki loads this data on demand. The app saves a copy for each host and project and refreshes it when the wiki changes. Open a compaction or comparison to see its highlighted page diffs, then collapse each page as you finish reviewing it.
