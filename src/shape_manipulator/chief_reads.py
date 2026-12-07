"""Claude Code PreToolUse hook for code and PR reads in a chief session."""

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from uuid import UUID

from shape_manipulator.store import open_reader


def active_worktree_path(db: Path, path: Path) -> Path | None:
    """Check the recorded checkout at the time of this read. Return its canonical target."""
    if not path.is_absolute() or ".." in path.parts:
        return None
    with closing(open_reader(db)) as conn:
        rows = conn.execute(
            "SELECT worktree FROM packets WHERE state IN ('running', 'blocked', 'pr_open', 'merge_blocked')"
            " AND worktree IS NOT NULL AND worktree != ''"
        )
        for (worktree,) in rows:
            root = Path(worktree)
            if not path.is_relative_to(root):
                continue
            # Dispatch records the canonical worktree. Never follow a replacement
            # symlink at that root, or a link inside it pointing at another checkout.
            target = path.resolve()
            if target.is_relative_to(root):
                parts = path.relative_to(root).parts + target.relative_to(root).parts
                if all(part.casefold() != ".git" for part in parts):
                    return target
    return None


def relative_glob(pattern: str) -> bool:
    path = Path(pattern)
    return bool(pattern) and not (path.is_absolute() or ".." in path.parts or pattern.startswith("~"))


def session_uploads(session_id: str | None, *, prepare: bool = False) -> Path | None:
    """Locate one session's upload folder without following symlinks. Only launch creates it."""
    if not isinstance(session_id, str):
        return None
    try:
        uid = str(UUID(session_id))
        if uid != session_id.lower():
            return None
    except ValueError:
        return None
    root = Path.home().resolve()
    for part in (".claude", "uploads", uid):
        root /= part
        if root.is_symlink():
            return None
        if prepare:
            root.mkdir(mode=0o700, exist_ok=True)
    return root


def permitted(event: dict, memory: Path, code: Path | None, transition: bool, db: Path | None = None) -> bool:
    if event["tool_name"] == "mcp__sm__pr_read":
        return event.get("agent_type") == "investigator"
    chief = event.get("agent_type") == "chief" and not event.get("agent_id")
    if not chief and event.get("agent_type") != "investigator":
        return False
    tool = event["tool_name"]
    if tool not in ("Read", "Grep", "Glob"):
        return False
    args = event["tool_input"]
    cwd = Path(event["cwd"])
    if not cwd.is_absolute():
        return False
    if tool == "Glob" and not relative_glob(args["pattern"]):
        return False
    if tool == "Grep" and args.get("glob") and not relative_glob(args["glob"]):
        return False
    path = cwd / Path(args["file_path"] if tool == "Read" else args.get("path", ".")).expanduser()
    if ".." in path.parts:
        return False
    target = path.resolve()
    if chief:
        root = memory.parent if transition else memory
        if path.is_relative_to(root):
            return root.resolve(strict=True) == root and target.is_relative_to(root)
        uploads = session_uploads(event.get("session_id"))
        if uploads is None or not path.is_relative_to(uploads) or not target.is_relative_to(uploads):
            return False
        return tool != "Glob" or (path / args["pattern"]).resolve().is_relative_to(uploads)
    if code is not None and code.is_dir():
        published = code.resolve(strict=True)
        if published.parent == code.parent and not published.samefile(memory):
            if (path.is_relative_to(code) or path.is_relative_to(published)) and target.is_relative_to(published):
                return True
    return db is not None and active_worktree_path(db, path) is not None


def main() -> int:
    memory, mode, *paths = sys.argv[1:]
    try:
        # Earlier chief launches pass just memory, mode and the optional code copy.
        code = Path(paths[0]) if paths and paths[0] else None
        db = Path(paths[1]) if len(paths) == 2 else None
        if permitted(json.load(sys.stdin), Path(memory), code, mode == "transition", db):
            return 0
    except (KeyError, OSError, RuntimeError, TypeError, ValueError, sqlite3.Error):
        pass
    print("Read outside this agent's scope. Delegate packet reads to the investigator and use explicit paths.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
