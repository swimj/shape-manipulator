"""Opt-in pytest detail. No wrapping test functions or replacing process APIs."""

import json
import os
import subprocess
import sys
import threading
import time
from collections import Counter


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
    def __init__(self, stream):
        self.stream = stream
        self.costs = Costs()
        self.selected = []
        self.completed = 0
        self.partial = bool(os.getenv("PYTEST_ADDOPTS"))

    def write(self, **row):
        if self.stream:
            try:
                self.stream.write(json.dumps(row) + "\n")
                self.stream.flush()
            except OSError as exc:
                self.stream = None
                print(f"Cannot save timings: {exc}", file=sys.stderr)

    def pytest_deselected(self, items):
        self.partial = True

    def pytest_collectreport(self, report):
        if not report.passed:
            self.write(node=report.nodeid, phase="collection", outcome=report.outcome)

    def pytest_collection_finish(self, session):
        self.selected = [item.nodeid for item in session.items]
        self.write(selected=self.selected)
        try:
            self.costs.start(session.items)
        except (AttributeError, ValueError, RuntimeError) as exc:
            print(f"Process timings unavailable: {exc}", file=sys.stderr)
            self.costs.close()

    def pytest_runtest_logstart(self, nodeid, location):
        self.costs.counts.clear()

    def pytest_runtest_logreport(self, report):
        if report.when == "teardown":
            self.completed += 1
        self.write(node=report.nodeid, phase=report.when, outcome=report.outcome,
                   seconds=report.duration, costs=self.costs.counts.copy() if self.costs.enabled else None)
        self.costs.counts.clear()
