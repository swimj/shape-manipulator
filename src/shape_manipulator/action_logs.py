"""Search or page a completed Actions job, using only its redacted text."""

from __future__ import annotations

import codecs
import hashlib
import json
import mmap
import re
from itertools import chain
from tempfile import TemporaryFile
from typing import BinaryIO

from .inspection import PRReadError, redacted_pr_chunks
from .read_limits import ARTIFACT_BYTES, PAGE_BYTES

CONTEXT = 768


def page(stream: BinaryIO, secrets: list[bytes], job_id: int, search: str | None, after: int | str) -> dict:
    """Offsets are UTF-8 bytes in the clean log. Never cache GitHub data between calls."""
    needle = search.encode() if search is not None else None
    digest = hashlib.sha256(f"{job_id}:{search or ''}\0".encode())
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    with TemporaryFile() as clean:
        for chunk in chain(redacted_pr_chunks(stream, secrets), [b""]):
            data = decoder.decode(chunk, final=not chunk).encode()
            clean.write(data)
            digest.update(data)
        size = clean.tell()
        stamp = digest.hexdigest()[:16]
        offset = 0
        if after != 0:
            cursor = re.fullmatch(r"([0-9]{1,18}):([a-f0-9]{16})", str(after))
            if not cursor or cursor[2] != stamp or (offset := int(cursor[1])) >= size:
                raise PRReadError("Invalid cursor or changed log. Restart with the same job and search.")
        result = {"total_bytes": size, "next_after": None}
        if not size:
            return {**result, "message": "The completed job log is empty."}
        clean.flush()
        with mmap.mmap(clean.fileno(), 0, access=mmap.ACCESS_READ) as text:
            if needle:
                match = text.find(needle, offset)
                if match < 0:
                    return {**result, "message": "No matches in the redacted job log."}
                result["match_offset"] = match
                offset = max(0, match - CONTEXT)
                while text[offset] & 0xc0 == 0x80:
                    offset += 1
                end = match + len(needle) + CONTEXT
            else:
                end = offset + ARTIFACT_BYTES
            # Only the last code point can be incomplete. Allow for JSON escapes
            # and the small, fixed job identity returned alongside the text.
            log = text[offset:end].decode("utf-8", "ignore")
            while len(json.dumps(log)) > PAGE_BYTES - 4096:
                log = log[:len(log) // 2]
            end = offset + len(log.encode())
            result.update(offset=offset, log=log, log_truncated=offset > 0 or end < size)
            if needle:
                # Include every match within this window. A match straddling
                # the right edge must appear in full in the next window.
                end = text.find(needle, end - len(needle) + 1)
            if 0 <= end < size:
                result["next_after"] = f"{end}:{stamp}"
                result["continue"] = "Repeat with the same arguments and next_after as after."
            return result
