# Where test time goes

## Run and replay

From the checkout, use the same four workers for a plain or recorded full run.
The mini has 12 cores. Allow for the compilers, browsers and services each
worker starts and other agents on the machine. Keep `--dist=loadgroup`
so the live research sessions run on one worker. Other workers can take
individual tests while a stream waits for a timeout.

```sh
uv run --frozen pytest -n 4 --dist=loadgroup
uv run --frozen python ops/test-time.py --environment mini
```

Change `-n` to adjust either command. For an individual timing comparison
use `uv run --frozen python ops/test-time.py --environment mini -n 1`.
Explicit paths or node IDs default to serial timing. Plain `uv run --frozen
pytest tests/test_core.py` also starts no workers. Leave parallel options
out of `PYTEST_ADDOPTS` and pytest configuration. The Mac recovery runner
disables third-party plugins.

The timing command prints the
record directory at startup and returns pytest’s exit status. If it cannot
open the destination, it warns and runs plain pytest. Use the same command
with `--report DIR` to read a saved record or `--report results.xml` for
standalone JUnit. Add `--all` to expand both top twenties. Replay works with
just Python and the scripts in `ops/`.

The default store is `~/.local/share/test-times/`. Choose a private directory
outside the checkout with `--root DIR`. A sandbox can reuse a directory made
with `mktemp -d` and use `uv run --no-cache` if the uv cache is read-only.
Set `--keep N` to keep the newest N finalized runs (default
20). Only directories named `timing-<uuid>` with a matching record ID, an exit
code and recognized files are eligible. Links, directories with extra files
and unfinished writes are left alone. Raw XML can contain tracebacks and test
data. Keep it private.

## Record format

Each directory stands alone. Its name and retention policy are local choices.

* `results.xml` is the runner’s JUnit XML. Use seconds for durations and
  `testcase.file` or a file path as the suite name. A bare XML report shows
  unknowns where the runner omitted detail.
* `run.json` holds `project`, `runner`, `commit`, `dirty`, UTC ISO `started`,
  `machine` (host, OS, kernel, architecture), `environment`, `concurrency`,
  `coverage`, `finished`, `wall_seconds` and `exit_code`. The local writer adds
  `record`. Use a short public label for `--environment`. Defaults are
  `github` in Actions, `sandbox` in Codex’s sandbox and `local` elsewhere.
  No environment dump, arguments or credentials go in the description.
* Optional `phases.jsonl` supplies pytest’s selected node IDs and one row
  per phase with node ID, worker, outcome, seconds and cost counters. The
  controller records one collection. xdist checks that all workers agree.
  Each worker attaches local counts to the phase report before sending
  it to the controller, the only writer. Replay prefers
  these precise timings to XML’s rounded totals. An interrupt leaves the
  selection and completed phases readable even if XML never closed.

Wall time covers pytest including worker startup, collection and reporting.
Timed case totals sum setup, call and teardown across workers. They include
overlap and waits for shared builds. Shared fixtures accrue to the case
that runs them. Bracketed parameters roll up under their test in its file and class.
Process counts include attempted Git, Swift, other subprocess and synchronous
Playwright browser launches. CPython monitoring times normal returns from
`subprocess.run` and `Popen.wait` and counts seconds requested directly by
test functions via `time.sleep`. Waits can overlap commands and threads.
Swift counts include `swift` and `swiftc`. Launches of the resulting test
binary count as other processes. Child internals,
helper sleeps and async waits are outside these counters.

The comparison uses the latest earlier finished sibling with matching
project, runner, machine, environment, concurrency, coverage and non-passing
cases. Serial pytest and pytest-xdist are separate runners. The worker
count comes from the actual xdist session. A full run compares with the
full suite even when tests were added.
Explicit selections, deselection and `PYTEST_ADDOPTS` mark a run partial,
keyed by a digest of the selected IDs. Interruptions cannot be baselines.
Use different environment labels for materially different toolchains.

For GitHub Actions later, have each job write the same files with its
runner image, concurrency and shard recorded, then upload even on failure.
Download approved artifacts into the local store before GitHub’s configured
retention expires and it deletes them. Keep hosted and mini runs separate.

## Findings on 29 December 2026

**Start with repeated Swift compilation.** Fifteen Mac recovery cases took
354 s. The five big PR files together took 312.5 s. Much of that Git work
tests behavior that would be hard to trust with a fake repository.

On Justins-Mini (arm64, macOS 27.2.1, Darwin 27.2.0), clean commit
`35793d3a146f5928efa9d3bc7d4b9023ddc696ed`, Python 3.12.16, Codex sandbox,
one pytest worker, full selection took **1,380.2 s wall**. Of 1,378.1 s
in cases, 148.4 s was setup, 1,208.4 s call and 21.3 s teardown.
2,965 passed, 40 skipped, none failed. **Coverage was incomplete.**
Skipped cases consumed 63.7 s before stopping. Loopback worked here.

### Where the time went

These 15 files cover 1,112.5 s (80.7% of case time). Numbers are seconds
from the recorded run. The verdict concerns the expensive work in each file.

| File under `tests/` | Total | Setup | What earns its cost and what to question |
| --- | ---: | ---: | --- |
| test_mac_recovery.py | 354.0 | 0.1 | Keep real URLSession silence, buffering and restart tests. Try compiling the shared fixture once. |
| test_research_turn.py | 125.3 | 2.1 | Keep live steering past the unattended deadline and ownership after disconnect. 49.6 s ended in sandbox skips, so defer judgment on those paths. |
| test_restack.py | 108.6 | 36.8 | Keep real histories and leases. Git took 92.6 s across 12,087 launches. See the two matrices below. |
| test_mac_chat.py | 80.7 | 0.0 | Keep takeover, pending permission and journal recovery across process death. Six Swift launches include repeated builds. |
| test_landing.py | 71.1 | 26.8 | Keep lost merge response and outside push races. Stale approval checks can use cheaper setup. |
| test_mac_client.py | 71.0 | 0.0 | Keep offline receipt lookup across crashes. Four of eight Swift launches run the same delivery script. |
| test_dispatch_harvest.py | 49.5 | 15.0 | Keep worktree discovery and publication. Queue ordering alone needs no bare origin. |
| test_check_fix.py | 46.6 | 7.0 | Keep outside clone and mid-turn pushes. Some post-approval checks overlap. |
| test_chief_host.py | 43.0 | 0.1 | Keep real process death and idle expiry. The 1.1 s pause checks that a pending turn survives a 1 s deadline. |
| test_pr_feedback.py | 36.6 | 9.5 | Keep unpushed versus dirty versus retargeted reply checks. The same response must lead to different reasons. |
| test_research_mcp.py | 33.4 | 1.0 | Keep terminal approval and resumed grants. A fake conversation cannot show whether the prompt actually appears. |
| test_research_threads.py | 25.7 | 5.0 | Keep live reads after resume under both the CLI and the bundled runtime. They have distinct entry points. |
| test_service.py | 24.6 | 1.3 | Keep timeout, rollback and pruning on disk. Failed recovery must still preserve the running release. |
| test_client_chat.py | 21.6 | 0.1 | Keep crash between host acceptance and durable acknowledgement, including loss of the host. |
| test_shelving.py | 20.7 | 3.3 | Keep the real terminal recap and delayed startup failure. They check when a shelf can safely disappear. |

**Worth the cost.** In [restack](../tests/test_restack.py),
`test_squash_after_outside_rebase` took 12.47 s for ten cases. Parent
advance versus rewrite crosses five entry paths, including landing before
and after harvest. It verifies the replayed diff, old base and exact push
lease. `test_unverified_outside_rebase_leaves_both_heads_alone` took
7.66 s for ten different refusals. A dirty checkout must become a conflict,
a fork must ask for attention, and a partly replaced history must leave
both heads intact. Neither matrix looks redundant. Budget zero savings.
Likewise keep the 68.7 s buffered-stream check. It verifies three drops
with bytes but no frames and increasing retry delays. The 45.9 s silent
Work check exercises six five-second polls and coalescing while a read is held.

### Suggested order for experiments

1. **Same check more cheaply.** Build the [recovery fixture](../tests/test_mac_recovery.py)
   once per session and keep separate processes, homes and services.
   Estimate **about 125 s** saved. In a temporary copy
   of the assembled Swift script, a conditional exit before scenario
   input isolated launch cost. With a warm module cache, `xcrun swift`
   took 10.05, 9.04 and 8.99 s. `swiftc` built once in 9.05 s and the
   binary launched in 0.004–0.102 s. Fifteen launches at 9.04 s less
   one build and fifteen 0.1 s starts gives 125 s. Verify the compiled
   fixture behaves identically before relying on this estimate.
   Try the repeated chat and delivery scripts next only if startup measurements
   support it. No extra savings counted for those.
2. **Cheaper Git setup.** The five PR files spent 95 s in setup. Benchmark
   copying just a pristine origin and clone into isolated per-case repos,
   retaining real pushes and unique worktrees. Seven initial Git commands
   in [world](../tests/test_dispatch_harvest.py) cost about 0.08 s per case.
   Of 531 cases, 379 ran seven Git commands in setup (median 77 ms),
   148 ran more and four ran none. Halving the initial seven across
   the 527 would save **about 20 s**. Check copy cost and remote paths
   first. Never share mutable refs.
3. **Unnecessary setup.** In [landing](../tests/test_landing.py),
   `test_mac_refuses_obsolete_or_mismatched_path` spent 2.62 of 2.68 s
   opening a real stack. Seed equivalent reviewed packet events for all six
   stale-input checks and retain an integrated control. Estimate **2 s**.
   Keep the adjacent worker tests that actually push a second branch or
   move a parent. The four store-only queue checks for queued resume,
   before, chain priority and prioritized children could save **0.3 s**
   without Git. These estimates overlap step 2.
4. **Overlapping assertions.** In [check fixes](../tests/test_check_fix.py),
   `test_land_during_pr_turn` took 16.2 s for 24 cases. Saved and direct
   approvals establish different initial guarantees. Once waiting, both
   replay and verify the same cancellation and needs-decision outcomes
   for both turn types. Four repeated paths cost about **2.2 s gross**.
   Consider factoring only after proving equivalent persisted state.
   Keep both push-timing routes, where the displayed head matters.
   No whole test is an obvious deletion.

### Repeats and overhead

The plain control on `45e5b2a4` used `python -m pytest -q --tb=short --durations=0`
and took 1,440.1 s (2,959 passed and 40 skipped). The recorded run added
six passing recorder checks. File comparisons here use the control’s
rounded durations, which omit phases under 5 ms. Recovery was 351 versus
354 s, research turns 127 versus 125 s, restack 114 versus 109 s and
PR feedback 51 versus 37 s. A separate 48-case repeat on `e0e590c`
confirmed the two restack matrices (20.4 versus 20.1 s combined),
buffered streams (69.5 versus 68.7 s), silent Work (46.1 versus 45.9 s)
and the 24-case check-fix group (17.4 versus 16.2 s). Hosted chat
took 60.3 s plain, then 39.0 and 38.6 s.
The plain run started without a Swift module cache. Cache warmth and
other machine activity make the one-minute difference unreliable.

For a smaller overhead measurement I alternated the order of plain
`python -m pytest -q --tb=short tests/test_core.py` and the timing command
on that file for six pairs. All 775 cases passed each time. Median
end-to-end wall was 1.430 versus 1.475 s, **+45 ms (3.2%)** including
startup, storage and reporting. One plain run took 14.05 s. Omitting the
first pair gives +51 ms. This estimate applies to one fast file.

### All 40 skips in the recorded run

macOS refused a nested sandbox in 11 cases. Two mini browser checks
require their own disposable environment. The other 27 needed Chromium.
With temporary Chromium and `SM_PHONE_SINGLE_PROCESS=1`, all 28 phone
cases passed separately in 166.4 s (chat 84.5, browser 65.4, push 16.0
in case time). Keep the browser checks for offline state, service workers
and takeover. Setup cost 37.7 s, but sharing state could hide bugs.
This run includes one already-passing case and uses a different environment.
Its time is excluded from the totals above.

For a timing baseline outside the agent sandbox, run the following on the mini
with Codex and Xcode Command Line Tools installed. The last command runs
only the two opt-in tests skipped by ordinary pytest. For a release, use the
[release commands](../AGENTS.md#releasing) instead. They reserve the shared
Mac scenarios for the recovery check.

```sh
uv run --frozen playwright install chromium --only-shell
uv run --frozen python ops/test-time.py --environment mini
uv run --frozen python ops/test-research-browser.py --mini-only
```

<details>
<summary>Skipped cases by file</summary>

```text
tests/test_research_turn.py
  test_file_tool_denials_and_late_upload
  test_approved_shell_command[False]
  test_approved_shell_command[True]
  test_here_document_after_join[live]
  test_here_document_after_join[resume]
  test_handoff_after_join[text-live]
  test_handoff_after_join[text-resume]
  test_handoff_after_join[attachment-live]
  test_handoff_after_join[attachment-resume]
  test_shell_scope_and_scratch_script
tests/test_phone_chat.py
  test_discuss_and_drafts
  test_live_chat_and_recovery
  test_phone_follows_reload_and_shows_stopped_reason
  test_mac_handover_permission_and_no_reconnect
  test_files_and_uncertain_delivery
  test_resume_history_scroll_and_inert_markup
  test_reload_while_waiting_for_message_and_upload_receipts
  test_waiting_text_reopens_without_taking_control
  test_busy_time_pauses_limit_but_suspension_does_not
  test_restored_text_cancel_or_expire[False]
  test_restored_text_cancel_or_expire[True]
  test_cancel_and_missed_text_after_offline_reload
  test_connected_busy_wait_survives_reload
tests/test_phone_browser.py
  test_phone
  test_project_message_and_reply_in_existing_inbox
  test_review_stays_on_displayed_copy_through_refresh_and_outage
  test_cancel_then_reopen_with_a_waiting_review
  test_reopen_go_after_missed_original_and_interrupted_retry
  test_expiry_on_resume_and_reload_requires_send_or_discard
  test_stale_go_and_revoked_writer_never_start_work
  test_deadline_passes_during_receipt_lookup
  test_restored_go_cancel_or_expire[False]
  test_restored_go_cancel_or_expire[True]
  test_unsent_go_reopens_and_storage_failure_blocks_admission
  test_sign_out_clears_unsent_choice_and_new_device_has_no_access_to_it
tests/test_phone_push.py
  test_settings_worker_and_taps
  test_lock_during_reply_then_permission
tests/test_chief_shell.py
  test_installed_sm_in_macos_sandbox
tests/test_browser_mini.py
  test_seatbelt_denies_direct_traffic
  test_headless_browser_and_real_codex
```
</details>
