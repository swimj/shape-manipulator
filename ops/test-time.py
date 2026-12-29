"""Run serial pytest with a local timing record, or inspect one without pytest."""

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

from timing_report import metadata, report


def git(*args):
    try:
        return subprocess.check_output(["git", *args], stderr=subprocess.DEVNULL).decode().strip()
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return None


def describe(args):
    status = git("status", "--porcelain")
    return dict(project="shape-manipulator", runner="pytest", commit=git("rev-parse", "HEAD"),
                dirty=None if status is None else bool(status), started=datetime.now(UTC).isoformat(),
                machine=f"{platform.node()} {platform.system()} {platform.release()} {platform.machine()}",
                environment=args.environment, concurrency=1,
                coverage="partial" if args.tests else "full", finished=False)


def save(path, meta):
    tmp = path / "run.tmp"
    tmp.write_text(json.dumps(meta, indent=2) + "\n")
    tmp.replace(path / "run.json")


def prune(root, keep):
    """Only remove finalized records we created, never recursively delete a directory."""
    files = {"run.json", "results.xml", "phases.jsonl"}
    owned = []
    for path in root.iterdir():
        if path.is_symlink() or not re.fullmatch(r"timing-[0-9a-f]{32}", path.name):
            continue
        try:
            if any(p.name not in files or p.is_symlink() or not p.is_file() for p in path.iterdir()):
                continue
            meta = metadata(path)
            if (meta.get("record") == path.name and "exit_code" in meta
                    and isinstance(meta.get("started"), str)):
                owned.append((meta["started"], path))
        except (OSError, ValueError, KeyError):
            continue
    for _, path in sorted(owned, reverse=True)[keep:]:
        for name in files:
            (path / name).unlink(missing_ok=True)
        path.rmdir()


def run(args):
    import pytest
    from pytest_timings import Recorder

    meta = describe(args)
    path = args.root.expanduser().absolute() / ("timing-" + uuid.uuid4().hex)
    meta["record"] = path.name
    options = ["-q", "--tb=short", *args.tests]
    try:
        path.mkdir(mode=0o700, parents=True)
        save(path, meta)
        scratch = tempfile.TemporaryDirectory()
        stream = (path / "phases.jsonl").open("w")
    except OSError as exc:
        print(f"Cannot save timings in {args.root}: {exc}. Running pytest without recording.", file=sys.stderr)
        return pytest.main(options)

    print(f"Saving timings in {path}", flush=True)
    with stream, scratch:
        xml = Path(scratch.name) / "results.xml"
        recorder = Recorder(stream)
        start = time.perf_counter()
        try:
            code = pytest.main([f"--junitxml={xml}", *options], plugins=[recorder])
        finally:
            recorder.costs.close()
        meta.update(wall_seconds=time.perf_counter() - start, exit_code=int(code),
                    finished=code in (0, 1) and recorder.completed == len(recorder.selected))
        if args.tests or recorder.partial:
            digest = hashlib.sha256(json.dumps(sorted(recorder.selected)).encode()).hexdigest()
            meta["coverage"] = "partial-" + digest[:16]
        try:
            if xml.exists():
                shutil.copyfile(xml, path / "results.xml")
            if recorder.stream is None:
                meta["finished"] = False
            save(path, meta)
            report(path, args.all)
            prune(path.parent, args.keep)
        except (OSError, ValueError, TypeError, KeyError, ET.ParseError) as exc:
            print(f"Cannot finish timing report: {exc}", file=sys.stderr)
    return code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.home() / ".local/share/test-times")
    parser.add_argument("--keep", type=int, default=20, help="number of local records to retain")
    parser.add_argument("--environment", help="e.g. mini, sandbox or github")
    parser.add_argument("--report", type=Path, help="record directory or JUnit XML")
    parser.add_argument("--all", action="store_true", help="show all files and test groups")
    parser.add_argument("tests", nargs="*", help="optional pytest paths or node IDs")
    args = parser.parse_args()
    if args.keep < 1:
        parser.error("--keep must be positive")
    if args.report:
        try:
            report(args.report, args.all)
        except (OSError, ValueError, TypeError, KeyError, ET.ParseError) as exc:
            parser.error(str(exc))
        return 0
    if not args.environment:
        args.environment = "github" if os.getenv("GITHUB_ACTIONS") else (
            "sandbox" if os.getenv("CODEX_SANDBOX") else "local")
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
