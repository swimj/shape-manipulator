# Where test time goes

## Run and replay

Plain pytest records this checkout automatically, even for one node or file.
Use four workers for the full suite on the mini and keep the live research
sessions on one worker. Explicit selections normally run serially.

```sh
uv run --frozen pytest tests/test_core.py
uv run --frozen pytest -n 4 --dist=loadgroup
```

Only the controller writes a record. Collection-only commands and pytest
processes started inside a running test skip automatic recording. A storage
failure leaves pytest's reporting, requested JUnit file and exit status alone.
The recorder does no comparison during ordinary pytest runs.

sm gives writable implementer shells one variable, `SM_RUN_ARTIFACTS`.
Its JSON value carries the absolute `path` of a private project folder and
the current `packet`, `run_id` and `role`. No lookup in sm state is needed.
Records go under `test-times/` there. A person can set the same variable
to just the folder path. The [release steps](releasing.md) use this form
with `--release-timing` for the ordinary release selection. With no variable,
the store is `~/.local/share/test-times/`.

For an immediate timing report or a specific destination, use the optional
wrapper. It uses the same recorder once. Explicit paths default to one worker,
the suite to four. Use `-n 1` for a serial full run.

```sh
uv run --frozen python ops/test-time.py --environment mini
uv run --frozen python ops/test-time.py --report DIR
```

`--root DIR` overrides the timing store directly. Use a private directory
outside the checkout. Replay accepts a record directory or standalone JUnit
XML and needs only Python and the scripts in `ops/`. Add `--all` for every
file and test group.

Keep `run.json` and `phases.jsonl` indefinitely for every selection.
Raw JUnit XML may contain private failure text. Keep only the newest 20
raw files across the store (`--keep N` on the wrapper). Expiry applies
only to finalized `timing-<uuid>` records with a matching ID, phase file
and exit code. Leave links, unexpected files and unfinished writes alone.
Treat the shared history as project output that other agents can edit.

## Record format

Each directory stands alone. Its name and retention policy are local choices.

* When present, `results.xml` is the runner’s JUnit XML. Use seconds for durations and
  `testcase.file` or a file path as the suite name. A bare XML report shows
  unknowns where the runner omitted detail.
* `run.json` holds `project`, `runner`, `commit`, `dirty`, UTC ISO `started`,
  `machine` (host, OS, kernel, architecture), `environment`, `concurrency`,
  `coverage`, `finished`, `wall_seconds` and `exit_code`. The local writer adds
  `record`, `source` (agent, release or person), `packet`, `run_id` and
  `role`. Unknown Git and identity fields are null. A Codex sandbox without
  sm attribution still counts as an agent. Use a short public label for `--environment`. Defaults are
  `github` in Actions, `sandbox` in Codex’s sandbox and `local` elsewhere.
  No environment dump, arguments or credentials go in the description.
* Optional `phases.jsonl` supplies pytest’s selected node IDs and one row
  per phase with node ID, worker, outcome, seconds and cost counters. The
  controller records one collection. xdist checks that all workers agree.
  Each worker attaches local counts to the phase report before sending
  it to the controller, the only writer. Replay prefers these precise
  timings to XML’s rounded totals. An interrupt leaves the selection and
  completed phases readable even if XML never closed.

Wall time runs from recorder setup through session finish, including worker startup and collection.
Timed case totals sum setup, call and teardown across workers. They include
overlap and waits for shared builds. Shared fixtures accrue to the case
that runs them. Bracketed parameters roll up under their test in its file and class.
Process counts include attempted Git, Swift, other subprocess and synchronous
Playwright browser launches. CPython monitoring times normal returns from
`subprocess.run` and `Popen.wait` and counts seconds requested directly by
test functions via `time.sleep`. Waits can overlap commands and threads.
Swift counts include `swift` and `swiftc`. Launches of the resulting test
binary count as other processes. Child internals, helper sleeps and
async waits are outside these counters.

The comparison uses the latest earlier finished sibling with matching
project, runner, machine, environment, concurrency, coverage and non-passing
cases. Serial pytest and pytest-xdist are separate runners. The worker
count comes from the actual xdist session. A full run compares with the
full suite even when tests were added. Explicit paths, filters and deselections
give partial coverage keyed by a digest of the selected IDs. The ordinary
release suite has its own stable `release` coverage even as cases change.
The selection row in the phase file preserves the exact IDs in every case.
Interruptions and early stops with outstanding cases cannot be baselines.
Use different environment labels for materially different toolchains.

For GitHub Actions later, have each job write the same files with its
runner image, concurrency and shard recorded, then upload even on failure.
Download approved artifacts into the local store before GitHub’s configured
retention expires and it deletes them. Keep hosted and mini runs separate.

## Findings on 29 December 2026

**Four workers and shared Swift builds cut wall time from 1,604.2 to
403.7 seconds**, saving 20 minutes per run. This compares one serial run
of the base with the median of the last two parallel runs. No other test
suite or load generator from this experiment ran alongside those three
measurements.

All runs used the same 12-core arm64 Mac mini, Darwin 27.2.0, Python
3.12.16 and Codex sandbox. Each started with a cold Swift module cache.
Chromium headless shell was installed in a temporary directory with
`PLAYWRIGHT_BROWSERS_PATH` and the phone tests used `SM_PHONE_SINGLE_PROCESS=1`.
All 28 phone cases passed. Other activity on the shared mini can vary.

| Full suite | Workers | Wall seconds | Passed | Skipped |
| --- | ---: | ---: | ---: | ---: |
| `9c7dbbf`, Swift scripts, separate run | 1 | 1,604.2 | 3,054 | 14 |
| `9c7dbbf`, Swift scripts, overlapping suites | 1 | 1,822.5 | 3,054 | 14 |
| `c39965b`, compiled clients, overlapping suites | 1 | 1,578.0 | 3,055 | 14 |
| `f9ebfb5`, extra CPU load | 4 | 553.8 | 3,055 | 14 |
| `f9ebfb5`, overlapping release checks | 4 | 431.1, 469.9 | 3,055 each | 14 each |
| `f9ebfb5`, separate runs | 4 | 410.4, 397.0 | 3,055 each | 14 each |

The five parallel runs passed consecutively without retries. During the
first run eight background processes used 4,333 CPU-seconds, averaging
7.8 cores. The next four took a median of 420.8 seconds.

The serial run on `c39965b` and all five parallel runs collected the same
3,069 IDs in order. Every setup, call and teardown outcome matched. Each record
had 3,069 JUnit cases and 9,205 timed phases with process counters.
Two tests skipped at setup. One new test checks worker timing, process
counts and baseline selection. All 3,068 other IDs and outcomes matched the base.
The 1,380 s sample on `35793d3` lacked Chromium and had 40 skips, so it
isn't a matching baseline.

### Swift savings

The same 22 cases ran in the same order with a cold module cache and one
worker. The script times come from the full run on `9c7dbbf`. The compiled
times come from a run of just those files on `f9ebfb5`. Neither overlapped
another suite from this experiment. The totals include setup, call and
teardown, so they reflect client launches and service handshakes too.

| File | Cases | Script launches | Builds | Script seconds | Compiled seconds |
| --- | ---: | ---: | ---: | ---: | ---: |
| `test_mac_recovery.py` | 15 | 15 | 1 | 355.6 | 227.0 |
| `test_mac_chat.py` | 3 | 6 | 3 | 104.5 | 76.0 |
| `test_mac_client.py` | 4 | 8 | 4 | 72.1 | 43.0 |
| Total | 22 | 29 | 8 | 532.3 | 346.0 |

Recovery saved 128.7 s and all 22 cases together saved 186.3 s, using
unrounded times. Each parallel run recorded eight compiler starts,
including just one for recovery. Each launch starts a new process.
Deliberate relaunches in the same test can reopen that test's journal.

### Isolation and timing

The controller owns a short private temporary directory, including the
Swift builds and module cache. Workers lock a directory keyed by checkout,
compiler arguments and the full assembled script, including the test code.
Only a successful build publishes the executable. A failure leaves its
diagnostics for every waiting worker. The controller removes the directory
at shutdown. The [release runner](../ops/check-mac-recovery.py) supplies
its own paths across its separate pytest processes.

In one ungrouped trial, `test_interrupted_worker[timeout]` still saw its
process group at the 12-second deadline. All five grouped runs kept live
research tests on one worker and passed with the same deadline.

The offline delivery case starts its first client after the service health
check. A compiled client can connect immediately. For services that must
go offline and restart on the same port, workers claim port numbers once
per run below the mini's ephemeral range. The phone HTTPS server keeps its
socket bound through startup.

### Remaining costs

These are the six slowest cases by median time across the four runs
without the extra CPU jobs. Times include setup and teardown. A cold
compilation counts against the first test to request that client.

| Test under `tests/` | Median seconds |
| --- | ---: |
| `test_mac_recovery.py::test_mac_buffered_streams` | 59.6 |
| `test_mac_chat.py::test_mac_hosted_chat` | 52.1 |
| `test_mac_recovery.py::test_mac_work_during_silent_stream` | 37.2 |
| `test_mac_chat.py::test_mac_hidden_chat_delivery` | 35.8 |
| `test_mac_recovery.py::test_mac_no_stream_body` | 32.3 |
| `test_mac_chat.py::test_mac_message_delivery` | 32.2 |

Keep the real silence, polling, replay and process-death checks. The
buffered-stream test needs multiple drops with bytes but no frames and
increasing retry delays. Silent Work checks six five-second polls and
coalescing during a held read. Timing these tests alone avoids attributing
another worker's build wait to the scenario.

Setup for the five PR files (restack, landing, dispatch and harvest,
check fixes and PR feedback) took 126.2 s in the compiled serial run.
Of 553 cases, 388 made seven Git calls in setup with a median setup time
of 116 ms. Another 161 cases made more and four made none.

Restack exercises real histories, push leases and distinct refusals for
a dirty checkout, a fork or a partially replaced history.
A setup experiment could measure the cost of copying a
pristine origin and clone into separate per-case repositories. Keep real
pushes, independent worktrees and private mutable refs. The saved approval
and direct approval paths in landing and check fixes establish different
initial guarantees. No whole test stood out as safe to delete.

### Coverage and release checks

All 14 skips are listed below. The agent sandbox refused nested macOS
sandboxes in 12 cases. The two app browser cases require a separate
disposable environment. Run the [release commands](releasing.md)
outside the agent sandbox on the mini. The ordinary release command
excludes the browser file and deselects exactly ten shared recovery cases.
In the sandbox it reported 3,045 passed, 12 skipped and 10 deselected.
A release requires **zero skips** in both suite parts. The recovery runner
passed all 11 scenarios here, including the upgrade from v0.82.0. Its four
checks in `tests/mac_recovery_check.py` passed as well.

```text
tests/test_chief_shell.py
  test_installed_sm_in_macos_sandbox
tests/test_headless_codex.py
  test_global_instruction_guard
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
tests/test_browser_mini.py
  test_seatbelt_denies_direct_traffic
  test_headless_browser_and_real_codex
```
