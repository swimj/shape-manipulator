# Backlog

Work on the shape-manipulator framework itself, roughly in priority order. One person develops
this repo, so the backlog lives here rather than in a tracker. Move an item into `docs/spec.md`
(or AGENTS.md, for experiments) when it is built.

## Next

- **Timers (milestone 6).** launchd plists for `sm serve` and the ticks (`sm tick shaper`,
  `sm dispatch --once`, `sm harvest --once`, later `sm tick compactor`), rendered per instance by
  `sm install-launchd`. Until then every tick is run by hand.
- **Wiki compactor runner (milestone 7).** `sm tick compactor`: folds pending deltas and reported
  wiki gaps into pages, plus the periodic rebuild-and-diff (the "lint" pass).
## Ideas

- **The shaper suggests interventions.** It may notice likely premature delegations: a new item
  that redoes a recently merged packet, a packet cycling through discuss, follow-ups that undo what
  shipped. It should open a tension ("pkt_X may have been premature: itm_Y looks like it redoes
  it") for Justin to confirm (then the front door logs the intervention) or dismiss. Logging stays
  Justin's call.
- **Notifications beyond blocked runs.** `notify_command` fires for blocked runs only. Decide
  whether proposals awaiting a decision, failures and merges should notify too, and pick a default
  (for example ntfy).
- **Attached work as app-server threads.** `sm work` still hands Justin a brief to start a session
  himself. It could start a named Codex thread in a prepared worktree instead, like hand-off runs.
- **Shaper token budget.** Token usage per run is now recorded (`sm runs`, `status`). Next: watch
  how the shaper's cost grows with intake and wiki size, and decide whether it needs a budget or
  cheaper context (for example only new events plus summaries).
- **Front-door cost.** Interactive front-door sessions are part of sm's overhead but aren't
  recorded: only headless runs write `run_recorded`. Have `sm front` record each session's tokens
  and cost when it ends (as a `run_recorded` with role `front`), so `sm runs` and `status` show the
  whole Claude overhead.
- **Status page (milestone 8).** Read-only view of proposals, tensions, in-flight work, recent
  events and run costs.
- **Failed packets.** Decide what happens after a failure: retry, back to the shaper as a tension,
  or straight to Justin; and a front-door way to abandon one.
