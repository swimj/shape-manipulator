"""Local pytest timing records. No wrapping test functions or replacing process APIs."""

import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import threading
import time
import uuid
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import pytest


def git(*args):
    try:
        return subprocess.check_output(["git", *args], stderr=subprocess.DEVNULL, timeout=3).decode().strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None


def describe(environment):
    status = git("status", "--porcelain")
    return dict(project="shape-manipulator", runner="pytest", commit=git("rev-parse", "HEAD"),
                dirty=None if status is None else bool(status), started=datetime.now(UTC).isoformat(),
                machine=f"{platform.node()} {platform.system()} {platform.release()} {platform.machine()}",
                environment=environment, concurrency=None, coverage=None, finished=False)


def save(path, meta):
    tmp = path / "run.tmp"
    with tmp.open("x") as stream:
        stream.write(json.dumps(meta, indent=2) + "\n")
    tmp.replace(path / "run.json")


def prune(root, keep):
    """Expire only raw output from recognizable, finalized records."""
    files = {"run.json", "results.xml", "phases.jsonl"}
    owned = []
    for path in root.iterdir():
        if path.is_symlink() or not re.fullmatch(r"timing-[0-9a-f]{32}", path.name):
            continue
        try:
            if not (path / "results.xml").is_file() or not (path / "phases.jsonl").is_file():
                continue
            if any(p.name not in files or p.is_symlink() or not p.is_file() for p in path.iterdir()):
                continue
            meta = json.loads((path / "run.json").read_text())
            if not isinstance(meta, dict):
                continue
            if (meta.get("record") == path.name and "exit_code" in meta
                    and isinstance(meta.get("started"), str)):
                owned.append((meta["started"], path))
        except (OSError, ValueError, KeyError):
            continue
    for _, path in sorted(owned, reverse=True)[keep:]:
        (path / "results.xml").unlink(missing_ok=True)


def pytest_configure(config):
    if hasattr(config, "workerinput"):
        config.pluginmanager.register(Costs())
        return
    explicit = getattr(config, "timing_command", None)
    if os.getenv("PYTEST_CURRENT_TEST") and not (explicit and explicit.args.root):
        return
    if config.option.collectonly or config.option.help:
        return
    try:
        recorder = start_recording(config, explicit)
        config.pluginmanager.register(recorder)
        config.pluginmanager.register(Costs())
        recorder.register_xml(config)
    except Exception as exc:
        if explicit:
            print(f"Cannot save timings: {exc}", file=sys.stderr)


def start_recording(config, command):
    value = os.getenv("SM_RUN_ARTIFACTS", "")
    context = json.loads(value) if value.startswith("{") else {}
    folder = context["path"] if context else value
    root = Path(folder) / "test-times" if folder else Path.home() / ".local/share/test-times"
    environment = "github" if os.getenv("GITHUB_ACTIONS") else (
        "sandbox" if os.getenv("CODEX_SANDBOX") else "local")
    if command:
        root = command.args.root or root
        environment = command.args.environment or environment
    root = root.expanduser().absolute()
    if folder and (root.is_symlink() or root.parent.is_symlink()):
        raise ValueError("Refusing a symlink in the project timing destination")
    path = root / ("timing-" + uuid.uuid4().hex)
    path.mkdir(mode=0o700, parents=True)
    meta = describe(environment)
    release = config.getoption("release_timing", False)
    agent = context or os.getenv("CODEX_SANDBOX")
    meta.update(record=path.name, source="release" if release else "agent" if agent else "person",
                packet=context.get("packet"), run_id=context.get("run_id"), role=context.get("role"))
    save(path, meta)
    recorder = Recorder(path, meta, command)
    if command:
        command.path = path
        print(f"Saving timings in {path}", flush=True)
    return recorder


def process_kind(args):
    if type(args) in (tuple, list) and args and type(args[0]) in (str, bytes):
        exe = os.path.basename(os.fsdecode(args[0]))
        if exe == "git":
            return "git"
        if exe in ("swift", "swiftc") or (exe == "xcrun" and any(
                type(a) is str and a in ("swift", "swiftc") for a in args[1:3])):
            return "swift"
    return "other"


class Costs:
    """Local CPython events only. Count starts, time successful returns, never save argv."""

    tool = 3  # One of the two general-purpose monitoring slots.

    def __init__(self):
        self.counts = Counter()
        self.starts = {}
        self.mon = sys.monitoring
        self.enabled = False
        self.codes = {}
        self.popen = subprocess.Popen.__init__.__code__
        self.run = subprocess.run.__code__
        self.wait = subprocess.Popen.wait.__code__

    def pytest_collection_finish(self, session):
        try:
            self.start(session.items)
        except (AttributeError, ValueError, RuntimeError) as exc:
            print(f"Process timings unavailable: {exc}", file=sys.stderr)
            self.close()

    def pytest_deselected(self, items):
        if items and hasattr(items[0].config, "workeroutput"):
            items[0].config.workeroutput["timing_partial"] = True

    def pytest_runtest_logstart(self):
        self.counts.clear()

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_makereport(self):
        report = yield
        # xdist serializes extra report fields. Take the snapshot before
        # forwarding the report, while we're still in the test process.
        report.sm_costs = dict(self.counts) if self.enabled else None
        self.counts.clear()
        return report

    def pytest_unconfigure(self):
        self.close()

    def start(self, items):
        mon = self.mon
        if mon.get_tool(self.tool) is not None:
            return
        mon.use_tool_id(self.tool, "test-time")
        self.enabled = True
        events = mon.events
        mon.register_callback(self.tool, events.PY_START, self.enter)
        mon.register_callback(self.tool, events.PY_RETURN, self.leave)
        mon.register_callback(self.tool, events.CALL, self.call)
        self.codes = {self.popen: events.PY_START, self.run: events.PY_START | events.PY_RETURN,
                      self.wait: events.PY_START | events.PY_RETURN}
        api = sys.modules.get("playwright.sync_api")
        if api:
            self.codes[api.BrowserType.launch.__code__] = events.PY_START
        for item in items:
            code = getattr(getattr(item, "obj", None), "__code__", None)
            if code and "sleep" in code.co_names:
                self.codes[code] = events.CALL
        for code, flags in self.codes.items():
            mon.set_local_events(self.tool, code, flags)

    def enter(self, code, offset):
        if code is self.popen:
            args = sys._getframe(1).f_locals["args"]
            self.counts[process_kind(args)] += 1
        elif code in (self.run, self.wait):
            self.starts[threading.get_ident(), code] = time.perf_counter()
        else:
            self.counts["browser"] += 1

    def leave(self, code, offset, result):
        start = self.starts.pop((threading.get_ident(), code), None)
        if start is None:
            return
        label = "wait"
        if code is self.run:
            label = process_kind(result.args)
        self.counts[label + "_s"] += time.perf_counter() - start

    def call(self, code, offset, function, arg):
        if function is time.sleep and isinstance(arg, (int, float)):
            self.counts["sleep_s"] += arg

    def close(self):
        if self.enabled:
            for code in self.codes:
                self.mon.set_local_events(self.tool, code, 0)
            for event in (self.mon.events.PY_START, self.mon.events.PY_RETURN, self.mon.events.CALL):
                self.mon.register_callback(self.tool, event, None)
            self.mon.free_tool_id(self.tool)
            self.enabled = False


class Recorder:
    def __init__(self, path, meta, command):
        self.path = path
        self.meta = meta
        self.keep = command.args.keep if command else 20
        self.start = time.perf_counter()
        self.stream = (path / "phases.jsonl").open("x")
        self.workers = 0
        self.selected = None
        self.completed = Counter()
        self.partial = False
        self.collection_failed = False

    def register_xml(self, config):
        # A private JUnit writer leaves the user's --junitxml and terminal alone.
        from _pytest.junitxml import LogXML

        class RawResults(LogXML):
            def pytest_terminal_summary(self):
                pass

            def pytest_sessionfinish(self):
                try:
                    super().pytest_sessionfinish()
                except OSError:
                    pass

        config.pluginmanager.register(RawResults(str(self.path / "results.xml"), None, family="xunit2"))

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session, exitstatus):
        config = session.config
        options = config.option
        partial = (self.partial or config.args_source == config.ArgsSource.ARGS
                   or options.keyword or options.markexpr or options.ignore or options.ignore_glob
                   or options.deselect or getattr(options, "lf", False))
        coverage = "full"
        if self.meta["source"] == "release":
            coverage = "release"
        elif partial:
            digest = hashlib.sha256(json.dumps(sorted(self.selected or [])).encode()).hexdigest()
            coverage = "partial-" + digest[:16]
        self.meta.update(runner="pytest-xdist" if self.workers else "pytest", concurrency=self.workers or 1,
                         coverage=coverage if self.selected is not None else None,
                         wall_seconds=time.perf_counter() - self.start, exit_code=int(exitstatus),
                         finished=exitstatus in (0, 1) and self.selected is not None and self.stream is not None
                         and not self.collection_failed and self.completed == Counter(self.selected))
        try:
            if self.stream:
                self.stream.close()
            save(self.path, self.meta)
            prune(self.path.parent, self.keep)
        except (OSError, ValueError):
            pass

    def write(self, **row):
        if self.stream:
            try:
                self.stream.write(json.dumps(row) + "\n")
                self.stream.flush()
            except OSError:
                self.stream = None

    def pytest_deselected(self, items):
        self.partial = True

    def pytest_collectreport(self, report):
        if report.failed:
            self.collection_failed = True
        if not report.passed:
            self.write(node=report.nodeid, phase="collection", outcome=report.outcome)

    def pytest_collection_finish(self, session):
        if not self.workers:
            self.selected = [item.nodeid for item in session.items]
            self.write(selected=self.selected)

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_setupnodes(self, specs):
        self.workers = len(specs)

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, node, ids):
        # xdist checks that all workers collected the same IDs in order.
        if self.selected is None:
            self.selected = ids
            self.write(selected=ids)

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node, error):
        if not error and node.workeroutput.get("timing_partial"):
            self.partial = True

    def pytest_runtest_logreport(self, report):
        if report.when == "teardown":
            self.completed[report.nodeid] += 1
        self.write(node=report.nodeid, phase=report.when, outcome=report.outcome,
                   seconds=report.duration, costs=getattr(report, "sm_costs", None),
                   worker=getattr(report, "worker_id", None))
