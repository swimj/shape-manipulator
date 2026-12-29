# Where test time goes

## Run and replay

From the checkout, run the serial suite on the mini with

```sh
uv run --frozen python ops/test-time.py --environment mini
```

Append pytest paths or node IDs for a partial run. The command prints the
record directory at startup and returns pytest’s exit status. If it cannot
open the destination, it warns and runs plain pytest. Use the same command
with `--report DIR` to read a saved record or `--report results.xml` for
standalone JUnit. Add `--all` to expand both top twenties. Replay works with
just Python and the scripts in `ops/`.

The default store is `~/.local/share/test-times/`. Choose a private directory
outside the checkout with `--root DIR`. A sandbox can reuse a directory made
with `mktemp -d`. Set `--keep N` to keep the newest N finalized runs (default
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
  per phase with node ID, outcome, seconds and cost counters. Replay prefers
  these precise timings to XML’s rounded totals. An interrupt leaves the
  selection and completed phases readable even if XML never closed.

Wall time covers pytest including collection and reporting. Timed case totals
sum setup, call and teardown. Shared fixtures accrue to the case that runs
them. Bracketed parameters roll up under their test in its file and class.
Process counts include attempted Git, Swift, other subprocess and synchronous
Playwright browser launches. CPython monitoring times normal returns from
`subprocess.run` and `Popen.wait` and counts seconds requested directly by
test functions via `time.sleep`. Waits can overlap commands and threads.
Swift launches include interpretation and compilation. Child internals,
helper sleeps and async waits are outside these counters.

The comparison uses the latest earlier finished sibling with matching
project, runner, machine, environment, concurrency, coverage and non-passing
cases. A full run compares with the full suite even when tests were added.
Explicit selections, deselection and `PYTEST_ADDOPTS` mark a run partial,
keyed by a digest of the selected IDs. Interruptions cannot be baselines.
Use different environment labels for materially different toolchains.

For GitHub Actions later, have each job write the same files with its
runner image, concurrency and shard recorded, then upload even on failure.
Download approved artifacts into the local store before GitHub’s configured
retention expires and it deletes them. Keep hosted and mini runs separate.
