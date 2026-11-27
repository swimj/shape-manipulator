# Backlog

Work on the shape-manipulator framework itself, roughly in priority order. One person develops
this repo, so the backlog lives here rather than in a tracker. Move an item into `docs/spec.md`
(or AGENTS.md, for experiments) when it is built.

## Next

- **Milestone 6 operational check.** Confirm a full day under launchd with no duplicate proposals or overlapping role runs. The installer and timer jobs are implemented.

## Ideas

- **The shaper suggests interventions.** It may notice likely premature delegations: a new item
  that redoes a recently merged packet, a packet cycling through discuss, follow-ups that undo what
  shipped. It should open a tension ("pkt_X may have been premature: itm_Y looks like it redoes
  it") for Justin to confirm (then the chief logs the intervention) or dismiss. Logging stays
  Justin's call.
- **Notifications beyond blocked runs.** `notify_command` fires for blocked runs only. Decide
  whether proposals awaiting a decision, failures and merges should notify too, and pick a default
  (for example ntfy).
- **Attached work as app-server threads.** `sm work` makes sm's worktree and hands Justin a brief
  to start a session there himself. It could start a named Codex thread in it instead, like
  hand-off runs.
- **Shaper token budget.** Token usage per run is now recorded (`sm runs`, `status`). Next: watch
  how the shaper's cost grows with intake and wiki size, and decide whether it needs a budget or
  cheaper context (for example only new events plus summaries).
- **Chief cost.** Interactive chief sessions are part of sm's overhead but aren't
  recorded: only headless runs write `run_recorded`. Have `sm chief` record each session's tokens
  and cost when it ends (as a `run_recorded` with role `chief`), so `sm runs` and `status` show the
  whole Claude overhead.
- **Failed packets.** Decide what happens after a failure: retry, back to the shaper as a tension,
  or straight to Justin; and a way to abandon one through the chief.
