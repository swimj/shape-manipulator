"""Mac chat uploads. The SSH relay writes copies and the host independently opens them."""

from __future__ import annotations

import base64
import os
import re
import stat
import time
import unicodedata
from contextlib import contextmanager, suppress
from pathlib import Path
from uuid import uuid4

from .chief_reads import session_uploads

MAX_FILES = 10
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_TOTAL_BYTES = 20 * 1024 * 1024
SDK_MESSAGE_BYTES = 32 * 1024 * 1024  # One batch after base64 encoding, text and SDK metadata.
RETENTION_SECONDS = 30 * 86400
# Only these names belong to sm. The folder can also contain terminal uploads.
_NAME = re.compile(r"sm-[0-9a-f]{32}-([\w .()-]+)")
_READ_PATHS = "\n\nLocal attachment paths for Read:\n"


def filename(name: str) -> str:
    name = re.sub(r"[^\w .()-]", "_", unicodedata.normalize("NFC", name)).strip(" .") or "file"
    # Leave space for the prefix and keep the extension on long names.
    if len(name.encode()) > 180:
        suffix = Path(name).suffix[-16:]
        name = name.encode()[:116].decode(errors="ignore") + suffix
    return f"sm-{uuid4().hex}-{name}"


def valid_refs(refs) -> bool:
    return (isinstance(refs, list) and 0 < len(refs) <= MAX_FILES
            and all(isinstance(ref, str) and _NAME.fullmatch(ref) and len(ref.encode()) <= 216 for ref in refs)
            and len(set(refs)) == len(refs))


def upload_size(files) -> int:
    """Validate the SSH header before buffering any binary payload."""
    if not isinstance(files, list) or not 0 < len(files) <= MAX_FILES:
        raise ValueError
    total = 0
    for file in files:
        if (not isinstance(file, dict) or file.keys() != {"name", "size"}
                or not isinstance(file["name"], str) or not 0 < len(file["name"].encode()) <= 1024
                or type(file["size"]) is not int or not 0 <= file["size"] <= MAX_FILE_BYTES):
            raise ValueError
        total += file["size"]
    if total > MAX_TOTAL_BYTES:
        raise ValueError
    return total


@contextmanager
def _folder(session: str):
    path = session_uploads(session)
    if path is None:
        raise ValueError
    # Pin the launch-created directory. Neither the relay nor cleanup creates it.
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW_ANY", os.O_NOFOLLOW)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError
        yield path, fd
    finally:
        os.close(fd)


def save(session: str, files: list[dict], data: bytes) -> list[str]:
    if len(data) != upload_size(files):
        raise ValueError
    refs = []
    with _folder(session) as (_, directory):
        try:
            offset = 0
            for file in files:
                ref = filename(file["name"])
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                fd = os.open(ref, flags, 0o600, dir_fd=directory)
                refs.append(ref)
                with os.fdopen(fd, "wb") as out:
                    end = offset + file["size"]
                    out.write(memoryview(data)[offset:end])
                    offset = end
        except BaseException:
            for ref in refs:
                with suppress(OSError):
                    os.unlink(ref, dir_fd=directory)
            raise
    return refs


def _image(file, size: int) -> dict | None:
    # The first-party API caps the base64 representation at 10 MB.
    if not size or size > 7_500_000:
        return None
    from PIL import Image

    try:
        with Image.open(file, formats=("PNG", "JPEG", "GIF", "WEBP")) as image:
            if max(image.size) > 8000:
                return None
            mime = Image.MIME[image.format]
            image.verify()
    except (Image.DecompressionBombError, OSError, ValueError, SyntaxError, EOFError):
        return None
    file.seek(0)
    data = file.read(size + 1)
    if len(data) != size:
        raise ValueError
    return {"type": "image", "source": {"type": "base64", "media_type": mime,
                                       "data": base64.b64encode(data).decode("ascii")}}


def message(session: str, refs: list[str], text: str) -> tuple[str, list[dict]]:
    """Build a display label and the richer SDK content from the live session alone."""
    if not valid_refs(refs):
        raise ValueError
    remaining = MAX_TOTAL_BYTES
    labels, paths, blocks = [], [], []
    with _folder(session) as (root, directory):
        for ref in refs:
            fd = os.open(ref, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as file:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                        or info.st_size > min(MAX_FILE_BYTES, remaining)):
                    raise ValueError
                remaining -= info.st_size
                labels.append(f"📎 `{_NAME.fullmatch(ref)[1]}`")
                if block := _image(file, info.st_size):
                    blocks.append(block)
                else:
                    paths.append(str(root / ref))
    display = (text + "\n\n" if text else "") + "\n\n".join(labels)
    prompt = display + (_READ_PATHS + "\n".join(paths) if paths else "")
    blocks.append({"type": "text", "text": prompt})
    return display, blocks


def display_text(text: str) -> str:
    """Keep local paths and conversation IDs out of resumed attachment labels."""
    display, marker, paths = text.rpartition(_READ_PATHS)
    if marker and display.endswith("`") and paths and all(
            _NAME.fullmatch(Path(path).name) for path in paths.splitlines()):
        return display
    return text


def cleanup(store) -> None:
    """Run with hourly chief usage recording, also for sessions whose transcripts are gone."""
    cutoff = time.time() - RETENTION_SECONDS
    for row in store.query("SELECT DISTINCT session_id FROM chief_launches WHERE session_id IS NOT NULL"):
        with suppress(OSError, ValueError), _folder(row["session_id"]) as (_, directory):
            for name in os.listdir(directory):
                if not _NAME.fullmatch(unicodedata.normalize("NFC", name)):
                    continue
                with suppress(OSError):
                    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_mtime <= cutoff:
                        os.unlink(name, dir_fd=directory)
