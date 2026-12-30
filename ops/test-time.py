"""Run pytest with a local timing record, or inspect one without pytest."""

import argparse
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from timing_report import report


class Command:
    path = None

    def __init__(self, args):
        self.args = args

    def pytest_load_initial_conftests(self, early_config):
        early_config.timing_command = self


def run(args):
    import pytest

    options = ["-q", "--tb=short", *args.tests]
    if args.workers > 1:
        options.extend(["-n", str(args.workers), "--dist=loadgroup"])
    command = Command(args)
    code = pytest.main(["-p", "pytest_timings", *options], plugins=[command])
    if command.path:
        try:
            report(command.path, args.all)
        except (OSError, ValueError, TypeError, KeyError, ET.ParseError) as exc:
            print(f"Cannot finish timing report: {exc}", file=sys.stderr)
    return code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--keep", type=int, default=20, help="number of raw XML files to retain")
    parser.add_argument("--environment", help="e.g. mini, sandbox or github")
    parser.add_argument("--report", type=Path, help="record directory or JUnit XML")
    parser.add_argument("--all", action="store_true", help="show all files and test groups")
    parser.add_argument("-n", "--workers", type=int, help="workers (full suite 4, explicit tests 1, use 1 for serial)")
    parser.add_argument("tests", nargs="*", help="optional pytest paths or node IDs")
    args = parser.parse_args()
    if args.keep < 1:
        parser.error("--keep must be positive")
    if args.workers is None:
        args.workers = 1 if args.tests else 4
    if args.workers < 1:
        parser.error("--workers must be positive")
    if args.report:
        try:
            report(args.report, args.all)
        except (OSError, ValueError, TypeError, KeyError, ET.ParseError) as exc:
            parser.error(str(exc))
        return 0
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
