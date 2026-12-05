"""Claude Code PreToolUse hook for Read, Grep and Glob in a chief session."""

import json
import sys
from pathlib import Path


def permitted(event: dict, memory: Path, code: Path | None, transition: bool) -> bool:
    chief = event.get("agent_type") == "chief" and not event.get("agent_id")
    if chief and transition:
        return True  # Claude already confines the transition chief to its working directories.
    if not chief and event.get("agent_type") != "investigator":
        return False
    tool = event["tool_name"]
    args = event["tool_input"]
    cwd = Path(event["cwd"])
    if not cwd.is_absolute():
        return False
    if tool == "Glob":
        # Claude can take its search root from an absolute pattern even with path set.
        pattern = Path(args["pattern"])
        if pattern.is_absolute() or ".." in pattern.parts or args["pattern"].startswith("~"):
            return False
    path = args["file_path"] if tool == "Read" else args.get("path", ".")
    if ".." in Path(path).parts:
        return False
    target = (cwd / Path(path).expanduser()).resolve()
    if chief:
        return memory.resolve(strict=True) == memory and target.is_relative_to(memory)
    if code is None:
        return False
    published = code.resolve(strict=True)
    return published.parent == code.parent and not published.samefile(memory) and target.is_relative_to(published)


def main() -> int:
    memory, mode, *copy = sys.argv[1:]
    try:
        if permitted(json.load(sys.stdin), Path(memory), Path(copy[0]) if copy else None, mode == "transition"):
            return 0
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        pass
    print("Read outside this agent's permitted directory. Use an explicit search path and relative glob.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
