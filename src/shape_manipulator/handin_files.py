"""Private file storage for outside hand-ins. Only metadata goes in the receipt."""

import mimetypes
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from .store import Store, utc_iso

RETENTION = timedelta(days=30)
MAX_FILES = 10
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class Attachment:
    name: str
    data: bytes
    mime: str | None = None


@contextmanager
def transfer_resources() -> Iterator[ExitStack]:
    """Roll back on failure. After a commit or reply, cleanup is best effort."""
    with ExitStack() as resources:
        yield resources
        # Only reached on normal exit. An error closing a descriptor or removing
        # a temporary directory must not replace the receipt with a refusal.
        with suppress(Exception):
            resources.close()


def check_count(count: int) -> None:
    if count > MAX_FILES:
        raise ValueError(f"at most {MAX_FILES} attachments per hand-in")


def check_size(size: int, remaining: int, name: str) -> None:
    if type(size) is not int or size < 0:
        raise ValueError("attachment size must be a nonnegative integer")
    if size > MAX_FILE_BYTES:
        raise ValueError(f"attachment exceeds {MAX_FILE_BYTES} bytes: {name}")
    if size > remaining:
        raise ValueError(f"attachments exceed {MAX_TOTAL_BYTES} bytes in total")


def root(home: Path) -> Path:
    return home.resolve() / "handins"


def _filename(index: int, name: str) -> str:
    # Keep the extension for image readers. Producer names can collide or have
    # special meaning to tools that search a directory (e.g. .rgignore).
    suffix = Path(name).suffix
    return str(index) + (suffix if re.fullmatch(r"\.[a-zA-Z0-9]{1,16}", suffix) else "")


def describe(home: Path, handin_id: str, metadata: list[dict]) -> list[dict]:
    folder = root(home) / handin_id
    files = []
    for index, entry in enumerate(metadata, 1):
        path = folder / _filename(index, entry["name"])
        try:
            info = path.lstat()
            available = stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and path.resolve(strict=True) == path
        except (OSError, RuntimeError):
            available = False
        files.append({**entry, "removed": not available, "path": str(path) if available else None})
    return files


def _read(source: Path, remaining: int) -> bytes:
    try:
        info = source.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"attachment cannot be a symlink: {source}")
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"attachment must be a regular file: {source}")
        # Recheck the opened file and bound the read even if it grows during submission.
        flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW_ANY", os.O_NOFOLLOW)
        with os.fdopen(os.open(source, flags), "rb") as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(info, opened):
                raise ValueError(f"attachment changed while opening: {source}")
            size = opened.st_size
            check_size(size, remaining, str(source))
            data = stream.read(size + 1)
            if len(data) != size:
                raise ValueError(f"attachment changed size while copying: {source}")
    except OSError as exc:
        raise ValueError(f"cannot read attachment {source}: {exc.strerror}") from exc
    return data


def read_files(sources: list[Path] | list[Attachment]) -> Iterator[Attachment]:
    check_count(len(sources))
    remaining = MAX_TOTAL_BYTES
    for source in sources:
        if isinstance(source, Path):
            file = Attachment(source.name, _read(source, remaining))
        else:
            file = source
            check_size(len(file.data), remaining, file.name)
        remaining -= len(file.data)
        yield file


@contextmanager
def _directory(home: Path) -> Iterator[int]:
    directory = root(home)
    directory.mkdir(mode=0o700, exist_ok=True)
    # Pin the directory for both the rename and any rollback. Never follow a
    # replacement link to a different instance or to another part of this one.
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def stage(home: Path, sources: list[Path] | list[Attachment]) -> Iterator[tuple[str, list[dict]]]:
    """Copy outside the write lock. Unpublished files disappear on exit, including on a retry."""
    with tempfile.TemporaryDirectory(dir=home, prefix=".handoff-") as tmp:
        metadata = []
        for index, file in enumerate(read_files(sources), 1):
            target = Path(tmp) / _filename(index, file.name)
            target.write_bytes(file.data)
            mime = file.mime or mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            metadata.append({"name": file.name, "size": len(file.data), "type": mime})
        yield tmp, metadata


@contextmanager
def message_stage(store: Store, home: Path, message_id: str, files: list[Attachment]):
    """Recover a killed local copy, including a rename just before SQLite rolled back."""
    from .agents import locked

    # The outer directory survives the rename until commit. Only one copier
    # per instance, released before contacting the other instance.
    with locked(home, "message-files", wait=True):
        for interrupted in home.glob(".message-hin_*"):
            prior = interrupted.name.removeprefix(".message-")
            if not re.fullmatch(r"hin_[0-9A-HJKMNP-TV-Z]{26}", prior):
                continue
            if not store.query_one("SELECT 1 FROM events WHERE subject=? LIMIT 1", (prior,)):
                with _directory(home) as fd, suppress(FileNotFoundError):
                    shutil.rmtree(prior, dir_fd=fd)
            shutil.rmtree(interrupted)
        directory = home / (".message-" + message_id)
        directory.mkdir(mode=0o700)
        try:
            with stage(directory, files) as staged:
                yield staged
        finally:
            directory.rmdir()


@contextmanager
def publish(home: Path, handin_id: str, tmp: str) -> Iterator[None]:
    """Expose the staged directory only for a new receipt. Undo the rename on rollback."""
    with _directory(home) as fd:
        os.rename(tmp, handin_id, dst_dir_fd=fd)
        try:
            yield
        except BaseException:
            os.rename(handin_id, tmp, src_dir_fd=fd)
            raise


def cleanup_deadline(now: datetime, state: str, pinned: bool, handin: dict) -> str | None:
    if state in ("reference", "dismissed", "answered") and not pinned and not handin["referenced_by"] and handin["attachments"]:
        return utc_iso(now + RETENTION)
    return None


def cleanup(store: Store, home: Path, now: datetime) -> None:
    """Serialize the eligibility check and removal with pins and context edits."""
    cursor = "handin-file-cleanup"
    cutoff = utc_iso(now)
    for _ in range(100):
        # Hold the write lock for just one directory. A new deadline from an
        # unpin gets a fresh sequence even if the cursor passed the dismissal.
        with store.transaction():
            row = store.query_one("""
                SELECT id, cleanup_seq, attachment_cleanup_at FROM handins
                WHERE cleanup_seq > ? AND state IN ('dismissed', 'reference', 'answered')
                  AND pinned = 0 AND referenced_by = '[]' AND attachment_cleanup_at IS NOT NULL
                ORDER BY cleanup_seq LIMIT 1
            """, (store.get_cursor(cursor),))
            if row is None or row["attachment_cleanup_at"] > cutoff:
                return
            # Only act on a canonical deadline and a single hand-in directory.
            deadline = row["attachment_cleanup_at"]
            if utc_iso(datetime.fromisoformat(deadline)) != deadline:
                raise ValueError("invalid hand-in attachment deadline")
            if not re.fullmatch(r"hin_[0-9A-HJKMNP-TV-Z]{26}", row["id"]):
                raise ValueError("invalid hand-in id for attachment cleanup")
            with _directory(home) as fd:
                try:
                    shutil.rmtree(row["id"], dir_fd=fd)
                except FileNotFoundError:
                    pass  # A retry after deletion or a restored database without files.
            store.set_cursor(cursor, row["cleanup_seq"])
