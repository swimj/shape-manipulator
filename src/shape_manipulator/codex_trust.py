"""Persist project trust in the Codex user's config when sm prepares a worktree."""

import fcntl
import os
import stat
from collections.abc import Callable, MutableMapping
from pathlib import Path
from tempfile import NamedTemporaryFile

import tomlkit
from tomlkit.exceptions import TOMLKitError
from tomlkit.items import InlineTable


def _with_trust(source: bytes, key: str) -> bytes:
    doc = tomlkit.parse(source.decode("utf-8"))
    projects = doc.get("projects", {})
    if not isinstance(projects, MutableMapping):
        raise ValueError("expected a projects table")

    if key not in projects and not isinstance(projects, InlineTable):
        # The usual case needs only an append, even if the file ends in a comment.
        newline = b"\r\n" if b"\r\n" in source else b"\n"
        separator = newline if source and not source.endswith(b"\n") else b""
        header = f"[projects.{tomlkit.string(key).as_string()}]".encode()
        return source + separator + header + newline + b'trust_level = "trusted"' + newline

    project = projects.setdefault(key, tomlkit.inline_table())
    if not isinstance(project, MutableMapping):
        raise ValueError("expected a table for the worktree")
    if project.get("trust_level") == "trusted":
        return source
    project["trust_level"] = "trusted"
    return doc.as_string().encode()


def trust_worktree(worktree: Path) -> None:
    _update_project(worktree, _with_trust)


def forget_worktree(worktree: Path) -> None:
    """Remove only an unmodified, trust-only entry at the exact project path."""
    def remove(source: bytes, key: str) -> bytes:
        doc = tomlkit.parse(source.decode("utf-8"))
        projects = doc.get("projects", {})
        if projects.get(key) != {"trust_level": "trusted"}:
            return source
        del projects[key]
        return doc.as_string().encode()

    _update_project(worktree, remove)


def _update_project(worktree: Path, edit: Callable[[bytes, str], bytes]) -> None:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    config = (home / "config.toml").resolve()  # retain a dotfile manager's symlink
    config.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # The directory is stable across atomic replacements. All sm instances share this lock.
    directory = os.open(config.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        try:
            with config.open("rb") as src:
                source = src.read()
                mode = stat.S_IMODE(os.fstat(src.fileno()).st_mode)
        except FileNotFoundError:
            source, mode = b"", 0o600
        try:
            updated = edit(source, str(worktree))
        except (TOMLKitError, ValueError) as exc:
            raise ValueError(f"invalid Codex config at {config}: {exc}") from exc
        if updated == source:
            return
        with NamedTemporaryFile(dir=config.parent, delete=False) as out:
            try:
                out.write(updated)
                out.flush()
                os.fchmod(out.fileno(), mode)
                os.fsync(out.fileno())
                # Codex and text editors don't take sm's lock.
                if (config.read_bytes() if config.exists() else b"") != source:
                    raise ValueError(f"Codex config changed while updating {config}")
                os.replace(out.name, config)
            finally:
                Path(out.name).unlink(missing_ok=True)
    finally:
        os.close(directory)
