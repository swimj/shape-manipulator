"""Run before tagging, so sm upgrade's latest tag is still the installed release."""

import os
import tempfile
from pathlib import Path

import pytest

RECOVERY = "tests/test_mac_recovery.py::"
SCENARIOS = {
    RECOVERY + "test_mac_stream_silence": "Silent update and Chief streams",
    RECOVERY + "test_mac_slow_loss": "Slow, lossy update and Chief streams under load",
    RECOVERY + "test_mac_buffered_streams": "Buffered update and Chief streams with Work polling",
    RECOVERY + "test_mac_no_stream_body": "Update and Chief streams buffered before the first byte",
    RECOVERY + "test_mac_interrupted_replay": "Interrupted update replay with project resets",
    RECOVERY + "test_mac_work_during_silent_stream": "Work refreshes while the update stream stays silent",
    RECOVERY + "test_mac_network_change": "Network path recovery",
    RECOVERY + "test_mac_sleep_wake": "Sleep and wake",
    RECOVERY + "test_mac_upgrade[upgrade]": "Client service restart followed by Chief restart",
    RECOVERY + "test_mac_upgrade[overlap]": "Chief restart while the client service is offline",
    "tests/mac_release.py::test_previous_release": "Upgrade from the previous release",
}


class Results:
    def __init__(self):
        self.outcomes = dict.fromkeys(SCENARIOS, "NOT RUN")

    def pytest_runtest_logreport(self, report):
        if report.failed:
            self.outcomes[report.nodeid] = "FAIL"
        elif report.skipped:
            self.outcomes[report.nodeid] = "SKIP"
        elif report.when == "call":
            self.outcomes[report.nodeid] = "PASS"


def main():
    os.chdir(Path(__file__).resolve().parents[1])
    os.environ.pop("PYTEST_ADDOPTS", None)
    os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    results = Results()
    # Keep Unix socket names short. Remove even failed tests' databases,
    # credentials, Swift module cache and the released environment on exit.
    with tempfile.TemporaryDirectory(prefix="sm-mac-", dir="/tmp") as root:
        os.environ["SM_TEST_MODULE_CACHE"] = f"{root}/modules"
        status = pytest.main(["-q", "-ra", "--tb=short", "-p", "no:cacheprovider",
                              "--basetemp", f"{root}/tests", *SCENARIOS], plugins=[results])
    for node, label in SCENARIOS.items():
        print(f"{results.outcomes[node]:7}  {label}")
    return status or int(any(outcome != "PASS" for outcome in results.outcomes.values()))


if __name__ == "__main__":
    raise SystemExit(main())
