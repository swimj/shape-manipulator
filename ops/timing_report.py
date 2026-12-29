"""Read local timing records or standalone JUnit XML with only the standard library."""

import json
import math
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Case:
    file: str
    name: str
    outcome: str = "passed"
    seconds: float | None = None
    phases: Counter = field(default_factory=Counter)
    costs: Counter | None = None

    @property
    def group(self):
        return f"{self.file}::{self.name.split('[', 1)[0]}"


def pytest_cases(path):
    cases = {}
    selected = []
    completed = set()
    with path.open() as stream:
        for line in stream:
            if not line.endswith("\n"):  # Killed during the last write.
                break
            row = json.loads(line)
            if "selected" in row:
                selected = row["selected"]
                continue
            node, phase = row["node"], row["phase"]
            file, _, name = node.partition("::")
            case = cases.setdefault(node, Case(file, name))
            if row["outcome"] != "passed":
                outcome = row["outcome"] if phase == "call" or row["outcome"] == "skipped" else "error"
                case.outcome = f"{outcome} ({phase})"
            if phase == "collection":
                continue
            case.phases[phase] += row["seconds"]
            case.seconds = sum(case.phases.values())
            if row["costs"] is not None:
                if case.costs is None:
                    case.costs = Counter()
                case.costs.update(row["costs"])
            if phase == "teardown":
                completed.add(node)
    for node in selected:
        if node not in completed:
            file, _, name = node.partition("::")
            case = cases.setdefault(node, Case(file, name))
            case.outcome = "interrupted" if case.phases else "not run"
    return list(cases.values())


def duration(element):
    value = float(element.get("time", "nan"))
    return value if math.isfinite(value) and value >= 0 else None


def junit(path):
    root = ET.parse(path).getroot()
    cases = []
    for suite in root.iter("testsuite"):
        for test in suite.findall("testcase"):
            file = test.get("file") or suite.get("file") or "unknown"
            name = test.get("name", "unknown")
            cls = test.get("classname")
            if file == "unknown":
                for hint in (suite.get("name"), cls):
                    if hint and hint.endswith((".ts", ".js", ".tsx", ".jsx", ".py")):
                        file = hint
                        break
            if cls and cls != file:
                name = f"{cls}::{name}"
            outcome = next((tag for tag in ("error", "failure", "skipped")
                            if test.find(tag) is not None), "passed")
            cases.append(Case(file, name, outcome, duration(test)))
    return cases, duration(root)


def read(path, meta):
    if path.is_file():
        return junit(path)
    if (path / "phases.jsonl").exists():
        return pytest_cases(path / "phases.jsonl"), meta.get("wall_seconds")
    cases, wall = junit(path / "results.xml")
    return cases, meta.get("wall_seconds", wall)


def metadata(path):
    if path.is_file():
        return {}
    data = json.loads((path / "run.json").read_text())
    if not isinstance(data, dict):
        raise ValueError(f"Invalid run description in {path}")
    return data


def comparable(a, b):
    keys = ("project", "runner", "machine", "environment", "concurrency", "coverage")
    return (a.get("finished") is True and b.get("finished") is True
            and all(a.get(key) and a[key] != "unknown" and a[key] == b.get(key) for key in keys)
            and isinstance(b.get("started"), str) and isinstance(a.get("started"), str)
            and b["started"] < a["started"])


def baseline(path, meta, cases):
    if not meta.get("finished") or not meta.get("started"):
        return None

    def exceptions(rows):
        return sorted((c.file, c.name, c.outcome) for c in rows if c.outcome != "passed")

    candidates = []
    for directory in path.parent.iterdir():
        if directory.is_symlink() or not directory.is_dir() or directory == path:
            continue
        try:
            other = metadata(directory)
            if comparable(meta, other):
                candidates.append((other["started"], directory, other))
        except (OSError, ValueError, KeyError):
            continue
    for _, directory, other in sorted(candidates, reverse=True):
        try:
            previous, wall = read(directory, other)
        except (OSError, ValueError, KeyError, TypeError, ET.ParseError):
            continue
        if previous and exceptions(cases) == exceptions(previous):
            return directory, previous, wall


def total(rows):
    if any(c.seconds is None for c in rows):
        return None
    return sum(c.seconds for c in rows)


def seconds(value):
    return "unknown" if value is None else f"{value:.3f}s"


def delta(value, earlier):
    return "" if value is None or earlier is None else f" ({value - earlier:+.3f}s)"


def breakdown(rows):
    if not rows or not all(c.phases for c in rows):
        return "phases unknown"
    return " ".join(f"{phase} {sum(c.phases[phase] for c in rows):.2f}s"
                    for phase in ("setup", "call", "teardown"))


def reasons(rows):
    if not rows or any(c.costs is None for c in rows):
        return "causes unknown"
    costs = Counter()
    for case in rows:
        costs.update(case.costs)
    return " ".join(f"{key[:-2]} {value:.2f}s" if key.endswith("_s") else f"{key} ×{value}"
                    for key, value in sorted(costs.items()))


def groups(cases, attr):
    result = defaultdict(list)
    for case in cases:
        result[getattr(case, attr)].append(case)
    return sorted(result.items(), key=lambda pair: total(pair[1]) or 0, reverse=True)


def report(path: Path, show_all=False):
    meta = metadata(path)
    cases, wall = read(path, meta)
    previous = baseline(path, meta, cases)
    old, old_wall = [], None
    print(f"\nRecord {path}")
    for keys in (("project", "commit", "dirty", "started"), ("machine", "environment"),
                 ("runner", "concurrency", "coverage")):
        print("  ".join(f"{key}={meta[key] if meta.get(key) is not None else 'unknown'}" for key in keys))
    print({True: "Finished", False: "INCOMPLETE (interrupted or still running)"}.get(
        meta.get("finished"), "Completion unknown"))
    if previous:
        directory, old, old_wall = previous
        print(f"Compared with {directory.name}")
    else:
        print("No comparable run")
    timed = [c for c in cases if c.seconds is not None]
    print(f"Wall {seconds(wall)}{delta(wall, old_wall)}   "
          f"timed cases {seconds(total(timed) if timed else None)}   {breakdown(timed)}")
    print("Process starts and overlapping times (not additive)", reasons(timed) or "none observed")
    print(f"{len(cases)} results  " + ", ".join(
        f"{count} {kind}" for kind, count in Counter(c.outcome for c in cases).items()))
    for case in cases:
        if case.outcome != "passed":
            print(f"  {case.outcome}  {case.file}::{case.name}")
    for attr, title in (("file", "Files"), ("group", "Tests including all parameters")):
        print(f"\n{title} (slowest first)")
        before = dict(groups(old, attr))
        for i, (name, rows) in enumerate(groups(cases, attr)):
            if not show_all and i >= 20:
                print("  … use --all for every row")
                break
            value = total(rows)
            change = delta(value, total(before[name])) if name in before else ""
            print(f"{seconds(value):>10}{change}  {len(rows):4}  {name}")
            print(f"            {breakdown(rows)}  {reasons(rows)}".rstrip())
