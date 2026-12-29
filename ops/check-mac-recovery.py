"""Run before tagging, so sm upgrade's latest tag is still the installed release."""

import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from contextlib import suppress
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RECOVERY = "tests/test_mac_recovery.py::"
# Run the short wake check alone first, including the cold Swift build.
WAKE = {RECOVERY + "test_mac_sleep_wake": "Sleep and wake"}
# Longest waits first. Each of these uses one uninterrupted HTTP listener.
STREAMS = {
    RECOVERY + "test_mac_buffered_streams": "Buffered update and Chief streams with Work polling",
    RECOVERY + "test_mac_work_during_silent_stream": "Work refreshes while the update stream stays silent",
    RECOVERY + "test_mac_no_stream_body": "Update and Chief streams buffered before the first byte",
    RECOVERY + "test_mac_slow_loss": "Slow, lossy update and Chief streams under load",
    RECOVERY + "test_mac_stream_silence": "Silent update and Chief streams",
    RECOVERY + "test_mac_interrupted_replay": "Interrupted update replay with project resets",
}
RESTARTS = {
    RECOVERY + "test_mac_network_change": "Network path recovery",
    RECOVERY + "test_mac_upgrade[upgrade]": "Client service restart followed by Chief restart",
    RECOVERY + "test_mac_upgrade[overlap]": "Chief restart while the client service is offline",
    "tests/mac_release.py::test_previous_release": "Upgrade from the previous release",
}
SCENARIOS = {**WAKE, **STREAMS, **RESTARTS}
# A backstop for a stuck worker, including collection, setup and teardown.
TIMEOUT = 600


def outcome(node, report, status):
    if status < 0:
        return f"CRASH ({-status})"
    if status:
        return f"FAIL ({status})"
    # Pytest exits successfully on a skip. A worker can also die with exit
    # code zero before reporting. Require exactly the selected case.
    try:
        case, = ET.parse(report).iter("testcase")
    except (OSError, ValueError, ET.ParseError):
        return "MISSING"
    path, name = node.split("::")
    if case.get("classname") != path.removesuffix(".py").replace("/", ".") or case.get("name") != name:
        return "MISSING"
    if case.find("skipped") is not None:
        return "SKIP"
    return "FAIL" if case.find("failure") is not None or case.find("error") is not None else "PASS"


def launch(node, directory, parallel):
    env = dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", TMPDIR=str(directory),
               SM_TEST_MODULE_CACHE=str(directory.parent / "modules"),
               SM_TEST_SWIFT_BUILD=str(directory.parent / "clients"))
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("SM_TEST_LISTENER", None)
    command = [sys.executable, "-m", "pytest", "-q", "-ra", "--tb=short", "-p", "no:cacheprovider",
               "--basetemp", directory / "t", "--junitxml", directory / "result.xml", node]
    with (directory / "output").open("wb") as log, socket.socket() as listener:
        fds = ()
        if parallel:
            # Keep the port bound from allocation through server startup.
            listener.bind(("127.0.0.1", 0))
            fds = (listener.fileno(),)
            env.update(HOME=str(directory), SM_TEST_LISTENER=str(listener.fileno()))
        return subprocess.Popen(command, cwd=ROOT, env=env, pass_fds=fds, start_new_session=True,
                                stdout=log, stderr=subprocess.STDOUT)


def cleanup(process):
    # A crashed pytest can leave a service, compiler or client in its group.
    # Swift's driver forwards SIGINT to its separately grouped frontend.
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGINT)
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=2)
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()


def run(root, scenarios, limit, interrupted):
    pending = list(scenarios)
    active = {}
    passed = set()
    try:
        while pending or active:
            if interrupted():
                break
            while pending and len(active) < limit and not interrupted():
                node = pending.pop(0)
                start = time.monotonic()
                try:
                    directory = Path(tempfile.mkdtemp(dir=root, prefix=""))
                    active[node] = launch(node, directory, limit > 1), directory, start
                except OSError as exc:
                    print(f"FAIL       {time.monotonic() - start:7.2f}s  {scenarios[node]} ({node})\n{exc}", flush=True)
            for node, (process, directory, start) in list(active.items()):
                status = process.poll()
                elapsed = time.monotonic() - start
                if status is None and elapsed < TIMEOUT:
                    continue
                cleanup(process)
                del active[node]
                result = "TIMEOUT" if status is None else outcome(node, directory / "result.xml", status)
                print(f"{result:10} {elapsed:7.2f}s  {scenarios[node]}", flush=True)
                output = directory / "output"
                if result != "PASS":
                    print(node, output.read_text(errors="replace"), sep="\n", flush=True)
                    continue
                passed.add(node)
                if node.endswith("::test_previous_release"):
                    for line in output.read_text(errors="replace").splitlines():
                        if line.startswith("Upgrading from "):
                            print(line, flush=True)
            if active:
                time.sleep(.05)
    finally:
        for node, (process, _, start) in active.items():
            cleanup(process)
            print(f"INTERRUPT  {time.monotonic() - start:7.2f}s  {scenarios[node]}")
    return passed


def main():
    start = time.monotonic()
    stopped = False

    def interrupt(signum, frame):
        # Defer cancellation until every started child has been recorded.
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGINT, interrupt)
    signal.signal(signal.SIGTERM, interrupt)
    passed = set()
    # Short paths for Chief sockets. Keep even partial builds and failed
    # workers' logs, databases and credentials inside the disposable tree.
    with tempfile.TemporaryDirectory(prefix="sm-mac-", dir="/tmp") as root:
        for scenarios, limit in ((WAKE, 1), (STREAMS, 3), (RESTARTS, 1)):
            passed.update(run(Path(root), scenarios, limit, lambda: stopped))
            if stopped:
                break
    print(f"Total       {time.monotonic() - start:7.2f}s  {len(passed)}/{len(SCENARIOS)} passed")
    return int(stopped or passed != SCENARIOS.keys())


if __name__ == "__main__":
    raise SystemExit(main())
