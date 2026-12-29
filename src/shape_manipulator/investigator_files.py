"""Scoped read-only file tools for investigation, research and merged hand-offs."""

import os
import sqlite3
import stat
from contextlib import contextmanager
from itertools import islice
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .chief_reads import PRIVATE_FILES, active_worktree_path, relative_glob
from .config import load_for_server
from .inspection import open_readonly, redact_pr
from .service_runbook import SERVICE_LOG


def _private(name: str) -> bool:
    name = name.casefold()
    return (name in (*PRIVATE_FILES, ".ssh", ".aws", ".netrc", ".npmrc", "credentials", "credentials.json",
                     "id_rsa", "id_ed25519", "auth.json") or name.startswith((".env", "mcp-"))
            or name.endswith((".mcp.json", ".pem", ".key", ".p12")))


@contextmanager
def _open_path(db: Path | None, path: str, *, directory: bool, service_home: Path | None = None,
               code: Path | None = None, published_only: bool = False):
    try:
        if db is None:
            # Post-merge inspection has one private checkout and no instance access.
            relative = Path(path)
            if (code is None or relative.is_absolute()
                    or any(part.casefold() in (".git", "..") for part in relative.parts)):
                raise ToolError("Use a relative source path inside the merged checkout.")
            target = code / relative
        elif not published_only and service_home and not directory and Path(path) in (SERVICE_LOG, service_home / SERVICE_LOG):
            cfg = load_for_server(service_home)
            if not cfg or not cfg.service_runbook:
                raise ToolError("No managed service declared for this instance.")
            target = service_home / SERVICE_LOG
        elif code and Path(path).is_relative_to(code):
            # Only the publisher may select the slot. Pin it for this call, then
            # open every path component without following links.
            from .chief_copy import CHECKOUT_SLOTS

            relative = Path(path).relative_to(code)
            if published_only and any(_private(part) for part in relative.parts):
                raise ToolError("Private file outside the research grant.")
            slot = code.readlink()
            if slot not in CHECKOUT_SLOTS or any(part.casefold() in (".git", "..") for part in relative.parts):
                raise ToolError("Path outside the published code copy.")
            target = code.parent / slot / relative
        elif published_only:
            raise ToolError("Use the published code copy only.")
        else:
            target = active_worktree_path(db, Path(path))
            if target is None:
                raise ToolError("Path outside a recorded in-flight packet worktree.")
        with open_readonly(target, directory=directory) as fd:
            yield fd
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        raise ToolError("Could not read the requested path.") from exc


def _regular_file(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def server(db: Path | None, service_home: Path | None = None, code: Path | None = None, *,
           published_only: bool = False) -> MCPServer:
    mcp = MCPServer("packet-files")

    @mcp.tool()
    def read(file_path: str, offset: int = 0) -> dict[str, str | int | None]:
        """Read a page of text. Pass next_offset to continue."""
        if offset < 0:
            raise ToolError("Use a nonnegative byte offset.")
        with _open_path(db, file_path, directory=False, service_home=service_home, code=code,
                        published_only=published_only) as fd:
            with open(fd, encoding="utf-8", errors="replace", newline="\n", closefd=False) as stream:
                stream.seek(offset)
                content = stream.read(16000)
                end = stream.tell()
                if published_only:
                    content = redact_pr([], content.encode()).decode()
                return {"content": content, "next_offset": end if stream.read(1) else None}

    @mcp.tool()
    def search(path: str, glob: str = "*", text: str | None = None) -> list[str]:
        """Find up to 100 files under a worktree directory by basename or trailing path pattern.
        Supply literal text to return matching lines with file paths and line numbers.
        """
        if not relative_glob(glob):
            raise ToolError("Use a relative glob.")
        with _open_path(db, path, directory=True, code=code, published_only=published_only) as fd:
            return list(islice(_matches(fd, glob, text, published_only=published_only), 100))

    return mcp


def _matches(directory_fd: int, pattern: str, text: str | None, *, published_only: bool = False):
    pattern = pattern.removeprefix("**/") or "*"
    for directory, subdirs, names, parent_fd in os.fwalk(".", dir_fd=directory_fd):
        subdirs[:] = [d for d in subdirs if d.casefold() != ".git" and not (published_only and _private(d))]
        for name in names:
            if published_only and _private(name):
                continue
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
                    if published_only:
                        line = redact_pr([], line)
                    decoded = line.decode("utf-8", errors="replace")
                    if text in decoded:
                        yield f"{relative}:{number}:{decoded.rstrip()[:320]}"


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("db", type=Path, nargs="?")
    parser.add_argument("service_home", nargs="?", type=Path)
    parser.add_argument("--published", type=Path)
    parser.add_argument("--published-only", action="store_true")
    parser.add_argument("--checkout", type=Path)
    args = parser.parse_args()
    if args.checkout:
        server(None, code=args.checkout).run()
    elif args.db:
        server(args.db, args.service_home, args.published, published_only=args.published_only).run()
    else:
        parser.error("Specify a database or --checkout")
