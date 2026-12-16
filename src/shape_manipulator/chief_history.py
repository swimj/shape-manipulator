"""Bounded, backwards reads of the part of a Chief conversation before this launch."""

from __future__ import annotations

import os
import stat
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from . import chief_attach as wire, chief_host, chief_uploads, chief_usage

READ_BYTES = 512 * 1024
MESSAGES = 6
MAX_FRAMES = 64
PAGE_BYTES = wire.FRAME_LIMIT - 1024  # Room for the history envelope and both cursors.

# Claude also writes commands, notifications and interruptions as user turns.
_INTERNAL = ("<command-", "<local-command-", "<session-start-hook>", "<teammate-message",
             "<system-reminder>", "<task-notification>", "<tick>", "<goal>", "<ide_",
             "[Request interrupted by user")


def _select(row: dict) -> list[tuple[str, str]]:
    """Project only the fields sent by the live host. Never expose tool inputs or results."""
    role, message = row.get("type"), row.get("message")
    if (role not in ("assistant", "user") or not isinstance(message, dict)
            or message.get("role", role) != role or message.get("model") == "<synthetic>"
            or any(row.get(k) for k in ("isMeta", "isSidechain", "isCompactSummary", "isApiErrorMessage",
                                        "teamName", "parent_tool_use_id", "toolUseResult"))):
        return []
    content = message.get("content")
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return []

    frames = []
    parts = []

    def flush():
        if parts:
            text = "".join(parts)
            parts.clear()
            if role == "user" and text.lstrip().startswith(_INTERNAL):
                return
            frames.append(("user" if role == "user" else "text", text))

    for block in content:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "tool_result" and role == "user":
            return []
        if kind == "text":
            text = block.get("text")
            if isinstance(text, str) and text:
                parts.append(text)  # Redact across adjacent text blocks.
        if kind == "tool_use" and role == "assistant":
            name = block.get("name")
            if isinstance(name, str) and name:
                flush()
                frames.append(("tool", name))
                if len(frames) > MAX_FRAMES:
                    return []
    flush()
    try:
        for _, value in frames:
            value.encode()  # JSON escapes can decode to isolated surrogates.
    except UnicodeError:
        return []
    return frames


def _render(records: list[tuple[int, list[tuple[str, str]]]], tokens: tuple[str, ...]) -> list[dict]:
    """Use the live streaming redactor with a private tail, independent of the SDK turn."""
    frames = []

    def emit(kind, **fields):
        if kind == "text" and frames and frames[-1]["type"] == "text":
            frames[-1]["text"] += fields["text"]
        else:
            frames.append({"type": kind, **fields})

    chat = chief_host.Conversation(tokens, emit)
    for _, record in reversed(records):
        for kind, value in record:
            if kind == "text":
                chat.text(value)
            else:
                chat.text("", flush=True)
                if kind == "tool":
                    emit("tool", tool=chat.clean(value))
                else:
                    emit("user", text=chat.clean(chief_uploads.display_text(value)))
    chat.text("", flush=True)
    return frames


@dataclass(frozen=True)
class History:
    file: BinaryIO
    launch_dirs: tuple[str, ...]
    session: str
    end: int

    @classmethod
    def capture(cls, stack: ExitStack, home: Path, session: str) -> History | None:
        """Pin the inode and exclusive end under the conversation lock, before starting Claude."""
        if not wire.is_uuid(session):
            return None
        # Claude keeps appending to the same file across shell setting changes.
        directories = chief_usage.launch_directories(home)
        for cwd in directories:
            for path in chief_usage.transcript_paths(cwd, f"{session}.jsonl"):
                try:
                    if path.parent.is_symlink():
                        continue
                    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    file = stack.enter_context(os.fdopen(fd, "rb"))
                    info = os.fstat(fd)
                    if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_size:
                        return cls(file, tuple(map(str, directories)), session, info.st_size)
                except OSError:
                    continue
        return None

    def _window(self, before: int) -> bytes:
        """The SDK can persist inline images in one large JSONL row ending in the attachment labels."""
        parts = []
        offset = before
        while offset > 0 and before - offset < chief_uploads.SDK_MESSAGE_BYTES:
            size = min(offset, READ_BYTES)
            offset -= size
            part = os.pread(self.file.fileno(), size, offset)
            if len(part) != size:
                raise OSError  # Pruned or truncated. Live replay remains usable.
            if not parts:
                # Ordinary rows (including oversized tool results) keep the normal page budget.
                if (not part.endswith(b"\n") or b"\n" in part[:-1]
                        or ("📎".encode() not in part and b"\\ud83d\\udcce" not in part)):
                    return part
            elif (boundary := part.rfind(b"\n")) >= 0:
                parts.append(part[boundary:])
                break
            parts.append(part)
        return b"".join(reversed(parts))

    def page(self, before: int, tokens: tuple[str, ...]) -> dict:
        """Cursors are exclusive byte offsets. Commit a whole JSONL row or leave it for the next page."""
        reply = {"type": "history", "before": before, "next_before": 0, "frames": []}
        if not 0 < before <= self.end:
            return reply
        try:
            data = self._window(before)
        except (OSError, ValueError):
            return reply
        base = before - len(data)

        # Ignore an unterminated tail. If the first line crosses the left edge,
        # retry it whole. A line bigger than the window must still make progress.
        end = data.rfind(b"\n")
        cursor = base + end + 1
        messages = count = 0
        records = []
        while end >= 0:
            start = data.rfind(b"\n", 0, end) + 1
            if start == 0 and base:
                break
            row = wire.decode(data[start:end + 1], limit=chief_uploads.SDK_MESSAGE_BYTES)
            end = start - 1
            if row.get("sessionId", self.session) == self.session and row.get("cwd", self.launch_dirs[0]) in self.launch_dirs:
                fields = _select(row)
                if fields and len(fields) <= MAX_FRAMES:
                    if count + len(fields) > MAX_FRAMES:
                        break
                    records.append((cursor, fields))
                    count += len(fields)
                    messages += any(kind != "tool" for kind, _ in fields)
            cursor = base + start
            if messages >= MESSAGES or count >= MAX_FRAMES:
                break

        # Even redaction can expand a message. Defer whole records to the next
        # request, skipping an individual record that cannot fit on its own.
        while records:
            frames = _render(records, tokens)
            if sum(len(wire.encode(frame)) for frame in frames) <= PAGE_BYTES:
                reply["frames"] = frames
                break
            if len(records) == 1:
                break
            cursor, _ = records.pop()
        reply["next_before"] = cursor if cursor < before else base
        return reply
