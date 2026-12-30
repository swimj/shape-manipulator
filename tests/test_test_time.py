"""Exercise the timing command in tiny independent projects."""

import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

COMMAND = Path(__file__).resolve().parents[1] / "ops/test-time.py"


def invoke(cwd, *args, status=0, workers=1):
    env = dict(os.environ, PRIVATE_TEST_VALUE="never-in-metadata")
    env.pop("PYTEST_ADDOPTS", None)
    result = subprocess.run([sys.executable, COMMAND, "-n", str(workers), *args], cwd=cwd, text=True, capture_output=True,
                            env=env)
    assert result.returncode == status, result.stdout + result.stderr
    return result.stdout + result.stderr


def test_phase_totals_outcomes_and_replay(tmp_path):
    suite = tmp_path / "test_example.py"
    suite.write_text("""
import pytest, subprocess, time

@pytest.fixture
def slow():
    time.sleep(.01)
    yield
    time.sleep(.01)

@pytest.mark.parametrize('x', ['a[b]', 'c'])
def test_cases(slow, x):
    subprocess.run(['git', '--version'], check=True)
    time.sleep(.01)

def test_failed():
    assert False

def test_skipped():
    pytest.skip('by design')

def test_error(unknown_fixture):
    pass
""")
    root = tmp_path / "records"
    output = invoke(tmp_path, "--root", root, "--environment", "sandbox", status=1)
    path, = root.iterdir()
    raw = ET.parse(path / "results.xml")
    assert len(list(raw.iter("testcase"))) == 5
    meta = json.loads((path / "run.json").read_text())
    assert meta["finished"] and meta["coverage"] == "full" and meta["exit_code"] == 1
    assert "never-in-metadata" not in json.dumps(meta)
    suite.unlink()
    replay = invoke(tmp_path, "--report", path)
    assert output.endswith(replay)
    assert "failed (call)  test_example.py::test_failed" in replay
    assert "skipped (call)  test_example.py::test_skipped" in replay
    assert "error (setup)  test_example.py::test_error" in replay
    rows = [json.loads(line) for line in (path / "phases.jsonl").read_text().splitlines()]
    phases = [r for r in rows if "::test_cases[" in r.get("node", "")]
    elapsed = sum(r["seconds"] for r in phases)
    assert len(phases) == 6 and f"{elapsed:.3f}s     2  test_example.py::test_cases\n" in replay
    assert "git ×2" in replay and "sleep 0.02s" in replay


def test_parallel_selection_phases_costs_and_comparison(tmp_path):
    (tmp_path / "test_workers.py").write_text("""
import pytest, subprocess

@pytest.mark.parametrize("n", range(6))
def test_it(n):
    subprocess.run(["git", "--version"], check=True)
    if n == 3:
        pytest.skip("by design")
""")
    root = tmp_path / "records"
    args = ("--root", root)
    serial = invoke(tmp_path, *args)
    assert "concurrency=1" in serial
    first, = root.iterdir()
    parallel = invoke(tmp_path, *args, workers=2)
    assert "concurrency=2" in parallel and "No comparable run" in parallel
    second, = set(root.iterdir()) - {first}
    assert "git ×6" in parallel and "5 passed" in parallel and "1 skipped" in parallel
    assert len(list(ET.parse(second / "results.xml").iter("testcase"))) == 6

    def read(path):
        return [json.loads(line) for line in (path / "phases.jsonl").read_text().splitlines()]

    selection, *phases = read(second)
    assert selection == read(first)[0] and len(selection["selected"]) == 6
    assert {row["worker"] for row in phases} == {"gw0", "gw1"}
    for node in selection["selected"]:
        rows = [row for row in phases if row["node"] == node]
        assert [r["phase"] for r in rows] == ["setup", "call", "teardown"]
        assert rows[1]["costs"]["git"] == 1
    assert f"Compared with {second.name}" in invoke(tmp_path, *args, workers=2)


def test_interruption_keeps_unstarted_cases(tmp_path):
    (tmp_path / "test_stop.py").write_text("""
def test_first(): pass
def test_stop(): raise KeyboardInterrupt
def test_last(): pass
""")
    output = invoke(tmp_path, "--root", tmp_path / "runs", status=2)
    assert "INCOMPLETE" in output and "No comparable run" in output
    assert "interrupted  test_stop.py::test_stop" in output
    assert "not run  test_stop.py::test_last" in output


def test_storage_failure_preserves_pytest_status(tmp_path):
    file = tmp_path / "test_it.py"
    file.write_text("def test_pass(): pass\ndef test_fail(): assert False")
    for name, status in (("pass", 0), ("fail", 1)):
        assert "Cannot save timings" in invoke(tmp_path, "--root", file, f"test_it.py::test_{name}", status=status)


def test_partial_comparison_and_safe_retention(tmp_path):
    (tmp_path / "test_compare.py").write_text("def test_one(): pass\ndef test_two(): pass")
    root = tmp_path / "records"
    root.mkdir()
    stray = root / ("timing-" + "a" * 32)
    stray.mkdir()
    (stray / "run.json").write_text("{}")
    (root / "notes").write_text("safe")
    args = ["--root", root, "--keep", "2"]
    assert "No comparable run" in invoke(tmp_path, *args)
    first, = (p for p in root.iterdir() if p != stray and p.is_dir())
    (root / ("timing-" + "b" * 32)).symlink_to(first)
    test = "test_compare.py::test_one"
    output = invoke(tmp_path, *args, test)
    assert "coverage=partial-" in output and "No comparable run" in output
    assert "Compared with" in invoke(tmp_path, *args, test)
    assert not (first / "results.xml").exists()
    assert (first / "run.json").is_file() and (first / "phases.jsonl").is_file()
    assert (stray / "run.json").read_text() == "{}" and (root / "notes").read_text() == "safe"
    assert (root / ("timing-" + "b" * 32)).is_symlink()
    assert "No comparable run" in invoke(tmp_path, *args, "test_compare.py::test_two")


def test_comparison_requires_known_matching_conditions(monkeypatch):
    monkeypatch.syspath_prepend(str(COMMAND.parent))
    from timing_report import comparable

    base = dict(started="2026-01-01", machine="machine", project="demo", environment="mini",
                runner="pytest", concurrency=1, coverage="full", finished=True)
    current = dict(base, started="2026-02-01")
    assert comparable(current, base)
    assert not comparable(base, current)
    for key in base.keys() - {"started"}:
        assert not comparable(current, dict(base, **{key: None}))
        assert not comparable(current, dict(base, **{key: "other"}))
    assert not comparable(dict(current, finished=False), base)


def test_playwright_junit_without_sidecars(tmp_path):
    xml = tmp_path / "playwright.xml"
    xml.write_text("""<testsuites time="3.6"><testsuite name="checkout.spec.ts">
      <testcase name="checkout" classname="checkout.spec.ts" time="3.2"/>
      <testcase name="receipt" classname="checkout.spec.ts"><skipped/></testcase>
    </testsuite></testsuites>""")
    output = invoke(tmp_path, "--report", xml)
    assert "Wall 3.600s" in output and "3.200s     1  checkout.spec.ts::checkout" in output
    assert "unknown     1  checkout.spec.ts::receipt" in output
    assert "phases unknown" in output and "causes unknown" in output and "1 skipped" in output
    assert "No comparable run" in output and "Completion unknown" in output


def test_saved_junit_comparison_skips_different_outcomes(tmp_path):
    for minute, duration, result in [(0, 5, ""), (1, 1, "<skipped/>"), (2, 45, "")]:
        path = tmp_path / f"run-{minute}"
        path.mkdir()
        meta = dict(started=f"2026-02-01T12:0{minute}:00+00:00", project="example", runner="vitest",
                    environment="local", machine="one", concurrency=1, coverage="full", finished=True)
        (path / "run.json").write_text(json.dumps(meta))
        (path / "results.xml").write_text(f"""
            <testsuite name="demo.test.ts" time="{duration}">
              <testcase name="renders" time="{duration}">{result}</testcase>
            </testsuite>""")
    output = invoke(tmp_path, "--report", tmp_path / "run-2")
    assert "Compared with run-0" in output
    assert "45.000s (+40.000s)     1  demo.test.ts" in output
    assert "phases unknown" in output


def test_plain_pytest_agent_release_and_nested_runs(tmp_path):
    from shape_manipulator.agents import run_artifacts

    (tmp_path / "ops").mkdir()
    for file in ("ops/pytest_timings.py", "conftest.py"):
        (tmp_path / file).write_bytes((COMMAND.parents[1] / file).read_bytes())
    (tmp_path / "test_example.py").write_text("def test_one(): pass\ndef test_two(): pass")
    home = tmp_path / "instance"
    home.mkdir()
    folder, context = run_artifacts(home, "pkt_test", "run_test")
    root = Path(folder) / "test-times"

    def plain(*args, artifacts=context, nested=False):
        env = dict(os.environ, SM_RUN_ARTIFACTS=artifacts)
        env.pop("PYTEST_ADDOPTS", None)
        if not nested:
            env.pop("PYTEST_CURRENT_TEST", None)
        result = subprocess.run([sys.executable, "-m", "pytest", "-q", *args], cwd=tmp_path,
                                env=env, capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "generated xml" not in result.stdout and not result.stderr
        return result.stdout

    assert "2 passed" in plain("test_example.py")
    agent, = root.iterdir()
    meta = json.loads((agent / "run.json").read_text())
    assert meta["source"] == "agent" and meta["role"] == "implementer"
    assert meta["packet"] == "pkt_test" and meta["run_id"] == "run_test"
    assert meta["coverage"].startswith("partial-") and meta["finished"]
    assert meta["commit"] is None and meta["dirty"] is None
    assert "2 passed" in plain(nested=True)
    assert "2 passed" in plain(artifacts=str(tmp_path / "test_example.py"))
    assert "1 passed" in plain("--release-timing", "-n", "2", "--deselect=test_example.py::test_two", artifacts=folder)
    release, = set(root.iterdir()) - {agent}
    meta = json.loads((release / "run.json").read_text())
    assert meta["source"] == meta["coverage"] == "release"
    assert meta["concurrency"] == 2 and meta["finished"] and meta["packet"] is None
    rows = (release / "phases.jsonl").read_text().splitlines()
    assert json.loads(rows[0])["selected"] == ["test_example.py::test_one"]
