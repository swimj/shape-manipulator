# Agent CLI flags (verified on the mini, Nov 25 2026)

## Claude Code

`2.1.326`:

- Headless shaper/reviewer/compactor: `claude -p --restricted --strict-mcp-config --mcp-config <file.json>
  --tools "" --allowedTools "mcp__sm"`. `--restricted` removes Bash/code-running tools and
  WebFetch and ignores user/project settings; `--tools ""` removes all built-in tools;
  `--strict-mcp-config` ignores every MCP server except the ones in `--mcp-config`.
- MCP config file: `{"mcpServers": {"sm": {"type": "http", "url": "http://127.0.0.1:<port>/mcp",
  "headers": {"Authorization": "Bearer <role token>"}}}}`. `sm mcp-config <role>` prints this.
- **Pass the prompt on stdin.** `--allowedTools` (and `--tools`) are variadic, so a prompt placed
  after them is swallowed as a tool name and `-p` fails with "Input must be provided".
- Role prompts go in with `--append-system-prompt "<text>"`. The help text mentions an
  `--append-system-prompt-file` variant, but it isn't a listed flag, so we don't rely on it.
- Also available: `--output-format json|stream-json`, `--model`, `--permission-mode`.
- **Auth for headless runs:** from inside a Claude desktop session, a child `claude -p` reports
  "Not logged in" (even with a clean env). The headless roles need the standalone CLI logged in
  for the launchd user (e.g. `claude setup-token` or `/login` in a terminal).
- The interactive chief uses `--strict-mcp-config` with one instance and loads its settings via
  `--setting-sources "" --settings <json>`. Claude Code normally keys auto memory by the Git
  repository across linked worktrees. On 2.1.332 a scratch session loaded the explicit memory
  index, wrote and edited a topic file and refused writes outside memory.
  [Claude Code auto memory](https://code.claude.com/docs/en/memory#storage-location)

Claude Code `2.1.333` (chief research):

- `sm chief` passes inline `--agents` JSON and selects `--agent chief`. The chief
  definition has an empty prompt to keep its usual system prompt and appended guidance.
  Its tool list includes `Agent(investigator)`. The investigator inherits the model and
  lists each permitted built-in and MCP tool by name. sm sets `CLAUDE_CODE_FORK_SUBAGENT=0`
  so the chief can also choose to wait in the Agent call.
- With a local model fixture the interactive CLI returned the investigator's report to
  the chief in the Agent result. A print-mode run rejected a general-purpose Agent call.
  Fresh, `--continue` and `--resume` runs exposed the investigator's scoped tools.
  The investigator read the published copy and
  called a fixture `mcp__sm__status`. Its `mcp__sm__intake_add` call was unavailable.
  PreToolUse received `agent_type` for both chief and investigator. The hook blocked
  an investigator read of chief memory.
- The investigator's `<session>/subagents/agent-<id>.meta.json` recorded
  `agentType: investigator` and `requestShape: foreground`. Its sibling JSONL held the
  model responses and tool calls. `sm record-chief` recorded separate chief and
  investigator intervals from these transcripts. [Claude Code subagents](https://code.claude.com/docs/en/sub-agents)

Claude Code `2.1.337` (packet worktrees):

- The investigator looks up the worktree with `packet_get`. Its private stdio tools
  check live packet state on each read or search, including for attached and joined work.
  With a local model fixture, it read a running packet's note and a PR-open packet's
  note. Merge and abandonment each closed access on the next read. The chief's Read
  tool kept its workspace boundary.
  [Claude Code subagent MCP servers](https://code.claude.com/docs/en/sub-agents#scope-mcp-servers-to-a-subagent)

Claude Code `2.1.353` (research settings):

- Without `--model`, the SDK `initialize` response lists aliases, resolved IDs
  and supported levels. An explicit model argument can add a synthetic custom
  entry. In a second isolated print process use `apply_flag_settings` with each
  advertised model followed by `get_settings`. Check `applied.model` and
  `applied.effort`. On the mini Opus 4.7 returned `xhigh`, Opus 4.6 returned
  `high` and Haiku 4.5 returned null. No model turn is needed. Keep account
  and settings responses private.

Claude Code `2.1.339` (background research):

- A local model fixture drove the headless investigator through a published-file read,
  a packet worktree read and its report submission. The model received WebSearch,
  WebFetch and the configured read handles. A second run exhausted `--max-turns`
  and returned `error_max_turns`, which sm records as capped.

Claude Code `2.1.341` (interactive chief background tasks):

- In a scratch interactive session with a local model fixture, the chief finished its
  turn while its investigator ran. The completion notification included the report and
  started a new chief turn without keyboard input. The background
  investigator read a published file and the PreToolUse read hook refused a chief-memory file.
  The investigator also retrieved a packet through `mcp__sm__packet_get`.
  [Claude Code background subagents](https://code.claude.com/docs/en/sub-agents#run-subagents-in-foreground-or-background)
- The chief has `TaskStop` for cancellation and `ScheduleWakeup` for a timed status
  check. The latter delivered the requested prompt to the idle terminal session.
  The chief reads sm on waking.
- On Claude Code 2.1.353 with a local model fixture, both terminal and Python
  SDK 0.2.194 requests included the [hook context](https://code.claude.com/docs/en/hooks#userpromptsubmit)
  with images. A timed wakeup resubmitted the scheduled prompt verbatim.
  Background completions used `<task-notification>`. Keep these out of prompt
  catch-up. Both clients persisted a separate `hook_additional_context` attachment.
- Only with `policy.chief_live_notices=true` does the terminal chief pass
  `--dangerously-load-development-channels server:sm`. Accept
  Claude Code's local development channel confirmation in the terminal at launch.
  The terminal chief keeps the prompt hook for Chief actions only and requests the channel with its
  role token and `X-SM-Channel`. For UUID launches, `X-SM-Conversation` lets sm
  skip completed live deliveries on a later resume with prompt catch-ups.
  It uses the MCP 2025 handshake and a live SSE GET on the same `/mcp` URL. Notices
  carry fixed text, generated references and service steps. The chief reads titles
  and details through its existing tools. Disconnected sessions catch up through status.
  [Claude Code channels](https://code.claude.com/docs/en/channels-reference)

Claude Code `2.1.353` and Python Agent SDK `0.2.194` (chief permissions)

- Pass `--permission-mode` in the terminal and `permission_mode` in the SDK.
  Use `auto` or Claude Code's `default` for manual. A transcript path and
  a UUID can [restore different modes](https://code.claude.com/docs/en/sessions#permission-mode-on-resume)
  with only `permissions.defaultMode`. Explicit selection overrides both.
- Enable `sandbox.enabled`,
  `failIfUnavailable` and `autoAllowBashIfSandboxed`. Keep `allowUnsandboxedCommands` off.
  [Sandbox auto-allow](https://code.claude.com/docs/en/sandbox-reference#commands-auto-allow-can-still-ask-about)
  skips Monitor and some Bash syntax. The shared PreToolUse hook explicitly allows
  contained commands on both tools. Set `onFailure` to `block` on the chief's
  PreToolUse hooks. Enforce file, socket and network restrictions independently
  of how a command is spelled. Only the launcher read socket
  belongs in [`sandbox.network.allowUnixSockets`](https://code.claude.com/docs/en/settings-reference#sandbox-network-allowunixsockets).
- In [auto mode](https://code.claude.com/docs/en/sandbox-reference#new-hosts-and-unsandboxed-commands-by-permission-mode)
  the sandbox refuses undeclared extra hosts. After all refusals, return
  `ask` for Bash and Monitor calls requesting extra hosts. A classifier allow
  still prompts in the terminal and reaches the SDK's `can_use_tool` callback.
  Keep `mcp__chief_settings__change` in `permissions.ask` and mark the inline
  MCP tool with [`anthropic/requiresUserInteraction`](https://code.claude.com/docs/en/mcp#require-approval-for-a-specific-tool).

## Codex app-server

The default implementer starts in the packet worktree. In a disposable sm
hand-off with Codex CLI 0.180.0 and a local Responses provider, the first
request included up to 32,768 bytes of the root `AGENTS.md`. Check the
request input using the fixture in `tests/test_implementer_tools.py`.
The headless role settings below apply to separate workers.

- **Headless Codex (0.179.0).** Use `headless_codex.Policy` for role-specific tools,
  web search, response limits and output schema. Verify the account and provider
  catalog. Start the worker with a private one-model catalog and an empty cwd.
  Model metadata can enable native tools even when the feature flags are off.
  Check `config/read`, the active read-only profile and `mcpServerStatus/list`.
  Require ephemeral threads except for saved completion turns.
  Keep the shell, environment access, project instructions, integrations and inherited
  servers off. Test the provider request's `tools` and any `additional_tools` in
  `input`. Never log raw protocol errors. Count cumulative token updates once.
- For both catalog discovery and worker startup, pass `notify=[]`,
  `developer_instructions=""` and `instructions=""` with `-c`. Codex 0.178.0
  requires nonempty regular files for `model_instructions_file` and
  `experimental_compact_prompt_file`. Point them at sm's base instructions and
  context summary prompt beside the temporary catalog. Check all five values
  with `config/read` on each start. On a mismatch report only the key. Keep
  the normal Codex home and login. Send role guidance in `thread/start` and `thread/resume`.
- For completion, wiki compaction and background research, run the thread-owning
  app-server under macOS `sandbox-exec`, including settings checks and resumes.
  Deny reads of `AGENTS.md` and `AGENTS.override.md` in `CODEX_HOME` (default
  `~/.codex`) and their symlink targets. Codex can refresh these during a turn.
  `project_doc_max_bytes=0` only disables project docs. Keep sign-in, refresh
  and saved threads in the same home. Leave implementers, post-merge questions
  and interactive research alone. Require empty `instructionSources` and report
  unexpected paths and all failed checks without file contents or other values.
  Run `uv run --frozen pytest tests/test_headless_codex.py` outside an agent
  sandbox on the mini to verify Seatbelt and the model requests together.
- Background research uses two scoped MCP servers. Enable live web search
  only for local questions. Repeat disabled entries in `thread/start`
  because its MCP table replaces the command-line override.
  Only this request receives the assignment bearer over private stdin.
- The Codex compactor has 96 responses and an hour by default. Give it just
  `wiki_pending`, `wiki_read` and `wiki_publish` as dynamic tools from the MCP
  registry. Use the run's compactor caller locally. Stage the batch in memory
  until the turn succeeds, then apply the usual atomic publication checks.
  Completion has no tools. Send the closed JSON schema in [`turn/start`](https://learn.chatgpt.com/docs/app-server#start-a-turn)
  and validate the final assistant message before cleaning the record.
  Both roles have web search off. Never retry with the other agent.
- **Saved completion (0.179.0).** Only resume conversations created with global
  instruction reads blocked. Confirm the empty cwd, model, effort, sandbox,
  instruction sources, MCP inventory and latest committed turn on resume.
  Disable environments again on `turn/start`. Send the packet as non-retained
  `toolOutput` so compaction can drop diffs. Use the completion compaction
  prompt and a 48,000-token limit. Subtract prior usage and ignore repeated
  totals. `tests/test_headless_codex.py` checks resumed compaction with a local
  provider. Run `uv run --frozen python ops/test-completion-memory.py --gap-seconds 1200`
  for four live synthetic merges, a cache check and a forced compaction.
- **Packet settings (0.167.2).** The instance's `[implementer]` table selects `model`
  and `service_tier`. Upgrade, config or kickoff can discover a missing tier with an
  ephemeral `thread/start`. Keep the built-in model and medium effort in memory.
  A null `serviceTier` uses standard speed, pinned as `default`.
  `sm -i <project> config` shows the catalog's model IDs and the effective model's supported
  service tiers. Set the model with `sm -i <project> config implementer.model MODEL`.
  A model switch requires a compatible effort and tier, including as overrides expire. A rejection lists the choices
  for the target model. Tier choices include `default`, catalog tier IDs and advertised speed
  aliases such as `fast`. When the catalog omits tier metadata, sm checks the identifier's syntax.
  If Codex is unavailable, `sm -i <project> config --offline implementer.<key> <value>`
  explicitly saves that identifier after checking syntax and model guidance.
- On `thread/start` and `thread/resume`, sm sends top-level `model` and `serviceTier` plus
  `config.model_reasoning_effort`. The following `turn/start` inherits all three. A scratch
  provider received the selected model, effort and tier on both paths. Codex normalizes the
  `fast` tier to `priority` in its response. sm records the effective response values on
  `run_started` under the three instance setting names. [OpenAI app-server protocol](https://learn.chatgpt.com/docs/app-server)
- `codex app-server --listen stdio://` speaks JSON-RPC (schema: `codex app-server
  generate-json-schema --out <dir>`; marked experimental). sm uses `initialize`, `thread/start` (cwd,
  `approvalPolicy: never`, `sandbox`, `config`; no developer instructions), `thread/name/set`,
  `turn/start`, and the `item/completed`, `thread/tokenUsage/updated`, `turn/completed`
  notifications. `item/tool/requestUserInput` is a request to the client; sm answers it as an
  away user would (reply later in this thread). Other client requests are declined.
- **Steering a hand-off (0.167.2).** The owning dispatcher calls `turn/steer` with the
  `threadId`, `expectedTurnId`, text input and a stable `clientUserMessageId`. It injects input
  into the running turn without an interrupt or a new turn. Success returns that turn’s ID.
  In a scratch run the worker used the corrected label in its final answer, and a fresh
  `thread/read` with `includeTurns: true` showed one matching `userMessage.clientId` in that turn.
  [OpenAI app-server protocol](https://learn.chatgpt.com/docs/app-server#steer-an-active-turn)
- **Asking for input (0.167.2).** Codex lists `request_user_input` even when a call would fail.
  With the default settings, Plan mode can call it and Default mode returns
  `request_user_input is unavailable in Default mode`. sm sets
  `config["features.default_mode_request_user_input"] = true` on `thread/start` and
  `thread/resume` for hand-offs, so they can ask in Default mode. The first
  message tells the agent how to ask while nobody is watching. A scratch hand-off emitted
  `item/tool/requestUserInput` with sm's usual initialization and `approvalPolicy: never`,
  and its exact question appeared in `sm status`. [OpenAI app-server protocol](https://learn.chatgpt.com/docs/app-server#toolrequestuserinput)
- **Hand-off tools (0.179.0).** With `approvalPolicy: never`, add only the
  dotted `mcp_servers.sm_implementer` override at thread start and resume.
  Set `default_tools_approval_mode = "approve"` on that server. Confirm the
  nine tools with `mcpServerStatus/list` for the thread. A local Responses
  fixture in `tests/test_implementer_tools.py` calls sm_implementer and an inherited
  server on both paths. Keep the random bearer in the instance's mode-0600
  connection file. Only its path goes to the stdio adapter. Skip an existing
  name and continue without the grant on setup failure.
- **Read-only resume (0.179.0).** `tests/test_merged_feedback.py` drives an
  installed app-server with a local Responses fixture. A writable thread edited,
  committed and pushed to a bare remote. After archive and worktree removal,
  the resumed thread read the merged file. Codex refused the writer, code mode,
  patch, edit, commit and push calls. Earlier tool definitions can remain in
  the transcript, so test calls to those tools as well as the active inventory.
  Codex interrupts a turn on stdin EOF. The test kills and restarts dispatch
  during a model request and checks for a single reply from the surviving worker.
- The protocol has no worktree option (desktop worktree mode is client-side), so sm makes the
  worktree.

## Alternative implementers

Codex CLI `0.167.2` (`codex exec`):

- `codex exec --worktree -s workspace-write -c sandbox_workspace_write.network_access=true
  --json -o <last message file> -` run in the codeline, prompt on stdin. `--worktree` creates the
  worktree under `~/.codex/worktrees/<id>/<repo>` on a **detached HEAD**; it does not copy
  untracked files (`.worktreeinclude` is Claude's), so the agent installs dependencies itself, which
  needs network (off by default in `workspace-write`). Commits work inside the sandbox.
- No system-prompt flag; sm needs none, since the implementer gets only the brief on stdin.
- `--json` emits JSONL: `item.completed` items (`agent_message`, `command_execution`) and
  `turn.completed` with `usage` (input, cached input, output tokens; no cost).

Claude Code as implementer (alternative): `claude -p -w sm-<packet id>` creates
`<repo>/.claude/worktrees/sm-<packet id>` on branch `worktree-sm-<packet id>` and copies the
files listed in the repo's `.worktreeinclude`; it does not report the path in its JSON output.

## Finding and reopening a Codex thread

**Syncs.** `tests/test_sync_threads.py` uses a disposable home and local provider.
After worker release the mini's bundled app-server (0.179.0) found the named
thread in a database-only list, resumed by ID with the saved profile and tools,
made an authorized write and lost access at close. Try the returned
`codex://threads/<id>` on the mini or find the title in Codex. Graphical link
handling and sidebar placement need a manual check. The terminal fallback is
`sm -i <project> research-thread join <id>`, then `/app` and exit terminal Codex.

**Research join (Codex CLI 0.179.0).** The live TUI uses
`codex resume --remote unix://<socket> -C <checkout> <id>`. Permission overrides
on a remote resume fail. The owner verifies `on-request`, manual review, live
search, the active profile and the tool inventory before handover. Codex pins
the executing turn's policy. Acknowledge `thread/unsubscribe` for the owned
thread locally until the worker receives `turn/completed` for its first turn.
The worker declines pending approvals when a terminal disconnects. The local
Responses fixture in `tests/test_research_turn.py` exercises live steering, exit
after the final message and native approval prompts. For an idle or released thread,
join resumes at the recorded checkout with
`--no-daemon -c notify=[] -C <checkout> -a on-request --search`.
Use the verified private layer for `approvals_reviewer = "user"`. Keep
`-c notify=[]` because the layer alone lets a personal notify hook run.
When the opening lacks `join_policy`, keep the saved profile and `-a never`
unless a personal server is allowed. For that join add the manual reviewer
to the verified layer if missing and pass `-c approval_policy=…` with only
`mcp_elicitations` enabled. The `-a` flag cannot express this policy.
Use the single-command approval in tests. A prefix rule can approve commands
in future sessions. See [interactive research](spec.md#interactive-research-threads).
Its project layer selects
`default_permissions = "sm-research"`. Repeating that setting with `-c` on the command
line causes `account/read` to fail while loading workspace requirements at TUI startup.
With a local Responses fixture, a terminal join read an item created after open.
The desktop app's bundled app-server (0.179.0-alpha.5.1) resumed by ID with
manual approvals, saw a new label and lost access at close. This checks the runtime.

With the fake server and local Responses fixture in `tests/test_research_mcp.py`,
both runtimes merged the private approval settings with the inherited transport.
Set the server default and per-tool overrides to `prompt`. Codex asked even for
a read-only tool. A live reload can start discovery without making the server
usable by the current turn. Keep its list fixed and apply changes on a fresh
resume. Direct app resumes skip sm's refresh, so rejoin in a terminal after
changing grants or Codex settings.

Run `uv run --frozen ops/test-research-browser.py` on the mini for the deployed
app browser. The automated check uses a loopback app, local model fixture,
isolated Codex home and throwaway Chromium headless shell.

To exercise interactive research from the source checkout on the mini, run
`uv run --frozen ops/test-research-thread.py --check`. The sandbox checks use fake
credentials, local Responses fixtures and a loopback website. They exercise
here-documents unattended, during a live join and on terminal resume. Both
join paths run `sm handoff` with and without an attachment and require a
single ID, exit 0 and no approval prompt.
A failed or skipped check cleans up the temporary files and stops before opening the
interactive thread. The live test uses the normal Codex login and its own
temporary project, instance and server. Use Enter to join and `s` to check
the first turn. Exit terminal Codex
before pressing `q` at the menu to archive the thread and remove the test data.

**Monitoring.** Follow the run in the sm Mac app's Work view or tail the per-run log shown by
`sm status`. sm archives an unjoined Codex hand-off when it records a PR or run failure.
On 0.167.2 a fresh app-server can call `thread/archive` with the thread ID. The thread leaves
the active list and `thread/read` still returns its turns. An archive error goes to the log.

**Check-ins.** The implementer ends its named stop with `SM_CHECK_IN` on
the first line and options and viewing instructions below. Prepare static
images in the checkout and launch any detached, expiring loopback preview
before the stop. Keep app permissions unchanged. Discuss and adjust there.
When Justin is happy the agent replies only `SM_REVIEW_COMPLETE` and stops.
Harvest reads only the packet's latest completed assistant reply. Keep the
stop joined, out of shaper questions and free of both lane and attention
limits. A queued return waits for Codex's writer and the terminal lock.
Recheck thread, checkout and completed turn before continuing. Reuse the
reply receipt across crashes. Only the continuation commits, pushes and
delivers or updates the PR. Verify the PR against the checkout before
restoring ordinary handling. Test with `tests/test_checkins.py`.

**Terminal attach.** Use `sm -i <project> attach <handle-or-id>`. It restores an archived hand-off
with `thread/unarchive`, records the join and resumes the recorded harness in the packet worktree.
Codex 0.167.2 requires restoration before resume. An attached plan goes to Justin in that thread.
Older runs with a thread ID default to Codex. Terminal attach uses this command in the same
Codex home as dispatch.

```sh
codex resume --no-daemon -c sandbox_workspace_write.network_access=true \
  -c 'sandbox_workspace_write.writable_roots=["<common-git-dir>", "<worktree-git-dir>"]' <thread-id>
```

sm resolves both absolute Git directories the same way as dispatch. The common directory
holds objects and refs. The linked worktree's directory holds its index and HEAD.
Codex CLI 0.179.0 refuses `--add-dir` on these resumes. Keep the network and Git
options. On all joins let Codex resume the thread's model, effort and service tier,
including `default` and later `/model` choices. With incomplete or missing
`run_started` settings, use the thread and Codex's defaults for missing values.
Keep current project settings and overrides out of terminal joins.

For local packet and research joins check the required `-c` keys before
handover. Use `codex_resume.local_command` with an isolated non-terminal
probe. A rejected override stops the join. Report the setting and how to
retry with compatible versions. Never drop a sandbox or approval requirement.

Check `joined` under the join lock. For a waiting attached plan, keep that lock
through the [startup check](spec.md#joining-implementation-work). Keep the
database writer free. If the terminal cannot start or Codex refuses startup,
leave the original stop and notice in place and print the retry command. Otherwise
record `run_joined` only for the same waiting `blocked_seq`. Keep the join on
uncertain history or a later error. Release the join lock before waiting for
the session to end. `tests/test_attached_routes.py` checks an archived hand-off,
an attached retry and a later `/model` change with a disposable local provider.

Guard every return from a shelf through terminal startup. Give the same thread
the shelf time, original state and Git comparison points. Ask for a read-only
recap first. Only a successful launch can record `run_joined` with the matching
`shelved_seq`. Restore `shelved_from`, including a waiting plan or PR, and count it
as hands-on even at capacity. Replay uses the events alone.

**Joining from the Codex desktop or phone app**

For a check-in, follow the `codex://threads/<id>` link on the mini. No terminal
or detach step is needed. A joined hand-off can also return with
`sm -i <project> hand-back <handle>`. Keep attached work with Justin.
For a terminal transfer to the app, use these steps.

1. Run `sm -i <project> attach <handle>` in a terminal on the Mac mini.
2. Type `/app` in the resumed Codex session to open the thread in the mini's desktop app.
3. Exit the terminal Codex session. Until it exits, the app reports that another app is controlling the thread.

Continue in the desktop app on the mini or via remote control on a laptop or phone.
If the thread is missing on another device, send one message in it on the mini first.

**CLI resume (0.167.2).** While the original app-server holds the thread, the CLI can show
its history read-only. Press `R` after that process releases the thread to continue.

**Discovery (CLI 0.167.2).** A scratch rollout recorded source `vscode`, originator
`shape-manipulator` and the worktree cwd. A second app-server's database-only `thread/list`
missed it just after naming and found it by the end of the first turn, still on detached HEAD.
Filtering by the checkout cwd missed it. Even with the checkout registered as a project,
`state_5.sqlite` showed a null `threads.project_id` after a branch push to a local bare remote.

**Project grouping (desktop 26.1120.50957).** The sidebar checks explicit assignments and project
root paths. For a remote linked worktree it can match Git origin URL, or common Git directory if
there is no origin URL. An sm worktree is outside the checkout, so its cwd alone misses a direct
path match. Opening the thread may supply missing Git metadata. The timing of sidebar refresh and
any connection to PR creation are unconfirmed.
