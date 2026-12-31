"""Private conversation files, independent of disposable workspaces."""

import re
from pathlib import Path


def directory(home: Path, key: str, *, create: bool = False) -> Path | None:
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", key):
        return None
    parent = home.resolve() / "conversation-notes"
    folder = parent / key
    try:
        for path in (parent, folder):
            if create:
                path.mkdir(mode=0o700, exist_ok=True)
            if path.is_symlink() or not path.is_dir():
                return None
    except OSError:
        return None
    return folder


def destination(folder: Path | None) -> str:
    if folder is None:
        return "If notes are needed, tell Justin storage is unavailable and continue without them."
    return f"Private notes file: {folder / 'notes.md'}\nNotes reference: notes:{folder.name}"


def read(home: Path, ref: str) -> str:
    from .core import HandleError
    from .inspection import open_readonly

    folder = directory(home, ref.removeprefix("notes:")) if ref.startswith("notes:") else None
    if folder:
        try:
            with open_readonly(folder / "notes.md") as fd, open(fd, encoding="utf-8", closefd=False) as file:
                return file.read()
        except (OSError, ValueError):
            pass
    raise HandleError(f"Unknown or unreadable conversation notes {ref!r}")
