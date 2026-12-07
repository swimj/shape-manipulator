"""Read-only stdio file tools connected only to the chief's investigator."""

import os
import sqlite3
import stat
import sys
from contextlib import ExitStack, contextmanager
from itertools import islice
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .chief_reads import active_worktree_path, relative_glob


@contextmanager
def _open_path(db: Path, path: str, *, directory: bool):
    # The packet agent can replace any checked component between resolve() and open().
    try:
        target = active_worktree_path(db, Path(path))
        if target is None:
            raise ToolError("Path outside a recorded in-flight packet worktree.")
        with ExitStack() as stack:
            fd = None
            for index, part in enumerate(target.parts):
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                if directory or index < len(target.parts) - 1:
                    flags |= os.O_DIRECTORY
                fd = os.open(part, flags, dir_fd=fd)
                stack.callback(os.close, fd)
            if not directory and not _regular_file(os.fstat(fd)):
                raise ToolError("Expected a regular worktree file with a single link.")
            yield fd
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        raise ToolError("Could not read the requested path in an active worktree.") from exc


def _regular_file(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def server(db: Path) -> MCPServer:
    mcp = MCPServer("packet-files")

    @mcp.tool()
    def read(file_path: str, offset: int = 0) -> dict[str, str | int | None]:
        """Read a page of worktree text. Pass next_offset to continue a longer file."""
        if offset < 0:
            raise ToolError("Use a nonnegative byte offset.")
        with _open_path(db, file_path, directory=False) as fd:
            with open(fd, encoding="utf-8", errors="replace", newline="\n", closefd=False) as stream:
                stream.seek(offset)
                content = stream.read(16000)
                end = stream.tell()
                return {"content": content, "next_offset": end if stream.read(1) else None}

    @mcp.tool()
    def search(path: str, glob: str = "*", text: str | None = None) -> list[str]:
        """Find up to 100 files under a worktree directory by basename or trailing path pattern.
        Supply literal text to return matching lines with file paths and line numbers.
        """
        if not relative_glob(glob):
            raise ToolError("Use a relative glob.")
        with _open_path(db, path, directory=True) as fd:
            return list(islice(_matches(fd, glob, text), 100))

    return mcp


def _matches(directory_fd: int, pattern: str, text: str | None):
    pattern = pattern.removeprefix("**/") or "*"
    for directory, subdirs, names, parent_fd in os.fwalk(".", dir_fd=directory_fd):
        subdirs[:] = [d for d in subdirs if d.casefold() != ".git"]
        for name in names:
            relative = str(Path(directory, name))
            if name.casefold() == ".git" or not Path(relative).match(pattern):
                continue
            try:
                if not _regular_file(os.stat(name, dir_fd=parent_fd, follow_symlinks=False)):
                    continue
                if text is None:
                    yield relative
                    continue
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
            except OSError:
                continue  # Includes symlinks and files removed during a search.
            with os.fdopen(fd, "rb") as stream:
                if not _regular_file(os.fstat(fd)) or b"\0" in stream.peek(4096):
                    continue
                for number, line in enumerate(stream, 1):
                    if b"\0" in line:
                        break
                    decoded = line.decode("utf-8", errors="replace")
                    if text in decoded:
                        yield f"{relative}:{number}:{decoded.rstrip()[:320]}"


if __name__ == "__main__":
    server(Path(sys.argv[1])).run()
