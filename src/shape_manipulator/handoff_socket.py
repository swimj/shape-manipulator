"""The private Unix socket accepts only research hand-ins for the serving instance."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import socket
import sqlite3
import stat
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from . import command_log, handin_files
from .agents import locked
from .core import SM_ID, HandleError, receive_handin
from .research import token_hash
from .store import Store

# Accommodates a 32 KiB UTF-8 body after JSON escaping, plus refs and labels.
WIRE_LIMIT = 256 * 1024
UPLOAD_TIMEOUT = 30
UNCERTAIN = "Research hand-in delivery is uncertain. It is safe to retry the same command with unchanged input."


def path(home: Path) -> Path:
    # sockaddr_un paths are limited to 103 bytes on macOS, even for deep SM_HOMEs.
    key = hashlib.sha256(os.fsencode(home.resolve())).hexdigest()[:32]
    return Path("/tmp").resolve() / f"sm-handoff-{os.getuid()}" / key


def check_directory(directory: Path) -> None:
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError(f"expected a private socket directory at {directory}")


def _check_name(name: str) -> None:
    if (not isinstance(name, str) or not name.strip() or len(name) > 255 or not name.isprintable()
            or name == "." or ".." in name or "/" in name or "\\" in name):
        raise HandleError("invalid attachment filename: use a printable basename without separators or '..'")


def submit(endpoint: str, project: str | None, summary: str, source: str, body: bytes,
           refs: list[str], labels: list[str], attachments: list[Path] | None = None) -> str:
    try:
        brief = body.decode("utf-8")
    except UnicodeDecodeError:
        raise HandleError("body must be UTF-8 text") from None
    message = {
        "key": os.environ.get("SM_HANDOFF_KEY", ""), "project": project, "summary": summary,
        "source": source, "body": brief, "refs": refs, "labels": labels,
    }
    # Read once inside the sandbox. Neither paths nor mutable source files
    # participate in the transfer after these checks.
    files = list(handin_files.read_files(attachments or []))
    if files:
        for file in files:
            _check_name(file.name)
        # A text-only server must reject this request, not silently file the
        # brief without the documents during an upgrade.
        message = {"handin": message, "attachments": [{"name": f.name, "size": len(f.data)} for f in files]}
    request = json.dumps(message, ensure_ascii=False).encode()
    if len(request) > WIRE_LIMIT:
        raise HandleError("hand-in and metadata exceed the socket request limit")
    data = b"".join(file.data for file in files)
    try:
        if folder := os.environ.get("SM_HANDOFF_PIPE"):
            from .thread_handoff import submit as send

            reply = send(Path(folder), request + b"\n" + data)
        else:
            reply = exchange(endpoint, request, data)
        response = json.loads(reply)
    except HandleError:
        raise
    except (OSError, ValueError, RecursionError):
        raise HandleError(UNCERTAIN) from None
    if isinstance(response, dict):
        receipt = response.get("id")
        if isinstance(receipt, str) and receipt.startswith("hin_") and SM_ID.fullmatch(receipt):
            return receipt
        error = response.get("error")
        # A helper still running across an upgrade used this for lost replies too.
        if isinstance(error, str) and error and error != "Cannot reach the research hand-in server":
            raise HandleError(error)
    raise HandleError(UNCERTAIN)


def exchange(endpoint: Path | str, request: bytes, data: bytes) -> bytes:
    header = json.loads(request)
    if not isinstance(header, dict):
        raise ValueError("Invalid research hand-in header")
    upload = "attachments" in header
    with handin_files.transfer_resources() as resources:
        client = resources.enter_context(socket.socket(socket.AF_UNIX))
        client.settimeout(UPLOAD_TIMEOUT if upload else 10)
        try:
            client.connect(str(endpoint))
        except OSError:
            raise HandleError("Cannot connect to the research hand-in server. Check that sm serve is running.") from None
        client.sendall(request + b"\n")
        stream = resources.enter_context(client.makefile("rb"))
        reply = stream.readline(4096)
        if upload:
            response = json.loads(reply)
            if not isinstance(response, dict):
                raise ValueError("Invalid research hand-in response")
            if "error" in response:
                return reply
            if response != {"ready": True}:
                raise ValueError("research hand-in server did not accept attachments")
            client.sendall(data)
            client.shutdown(socket.SHUT_WR)
            reply = stream.readline(4096)
        return reply


def _authorize(store: Store, project: str, message: dict) -> str:
    from .research_threads import OPENED, require_open, source_label

    fields = ("key", "project", "summary", "source", "body")
    if not isinstance(message, dict) or set(message) != {*fields, "refs", "labels"}:
        raise HandleError("invalid research hand-in header")
    for key in fields:
        if not isinstance(message[key], str):
            raise HandleError(f"{key} must be a string")
    if message["project"] != project:
        raise HandleError("hand-in targets a different instance")
    for key in ("refs", "labels"):
        if not isinstance(message[key], list) or not all(isinstance(x, str) for x in message[key]):
            raise HandleError(f"{key} must be a list of strings")
    opened = store.query_one(
        "SELECT subject, coalesce(json_extract(payload, '$.title'), json_extract(payload, '$.topic')) AS title FROM events"
        " WHERE kind=? AND json_extract(payload, '$.handoff_key_hash')=?",
        (OPENED, token_hash(message["key"])),
    )
    if not opened:
        raise HandleError("invalid research hand-in credential")
    require_open(store, opened["subject"])
    if message["source"] != source_label(opened["subject"], opened["title"]):
        raise HandleError("use the research thread source from the seed brief")
    return opened["subject"]


async def _upload(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                  manifest: list[dict]) -> list[handin_files.Attachment]:
    if not isinstance(manifest, list) or not manifest:
        raise HandleError("expected a nonempty list of attachments")
    handin_files.check_count(len(manifest))
    remaining = handin_files.MAX_TOTAL_BYTES
    for entry in manifest:
        if not isinstance(entry, dict) or set(entry) != {"name", "size"}:
            raise HandleError("expected attachment name and size")
        _check_name(entry["name"])
        handin_files.check_size(entry["size"], remaining, entry["name"])
        remaining -= entry["size"]

    # Only authenticated, bounded uploads get a go-ahead. The header gives
    # each frame's exact byte count. A half-close ends the final frame.
    writer.write(b'{"ready":true}\n')
    await writer.drain()
    files = []
    for entry in manifest:
        data = await reader.readexactly(entry["size"])
        files.append(handin_files.Attachment(entry["name"], data))
    if await reader.read(1):
        raise HandleError("unexpected bytes after attachment frames")
    return files


def _receive(store: Store, home: Path, thread: str, message: dict,
             files: list[handin_files.Attachment], started: int) -> str:
    receipt = receive_handin(store, message["summary"], message["source"], message["body"].encode(),
                             message["refs"], message["labels"], attachments=files,
                             instance_dir=home, research_thread=thread)
    args = argparse.Namespace(command="handoff", summary=message["summary"], source=message["source"],
                              ref=message["refs"], label=message["labels"], body_file="-",
                              attach=[f.name for f in files])
    with suppress(Exception):  # A committed receipt takes precedence over best-effort CLI history.
        command_log.record(args, [home], started, 0, None)
    return receipt


@asynccontextmanager
async def listen(store: Store, home: Path, project: str):
    # Bound aggregate upload memory without blocking text hand-ins.
    uploads = asyncio.Semaphore(2)

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(10):
                data = await reader.readuntil(b"\n")
            started = time.monotonic_ns()
            header = json.loads(data)
            if not isinstance(header, dict):
                raise HandleError("invalid research hand-in header")
            upload = set(header) == {"handin", "attachments"}
            message = header["handin"] if upload else header
            thread = await asyncio.to_thread(_authorize, store, project, message)
            if upload:
                async with uploads:
                    async with asyncio.timeout(UPLOAD_TIMEOUT):
                        files = await _upload(reader, writer, header["attachments"])
                    receipt = await asyncio.to_thread(_receive, store, home, thread, message, files, started)
            else:
                receipt = await asyncio.to_thread(_receive, store, home, thread, message, [], started)
            result = {"id": receipt}
        except asyncio.IncompleteReadError:
            result = {"error": "truncated research hand-in header or attachment frame"}
        except asyncio.LimitOverrunError:
            result = {"error": "research hand-in header exceeds the socket request limit"}
        except TimeoutError:
            result = {"error": "research hand-in timed out"}
        except (json.JSONDecodeError, UnicodeError, RecursionError):
            result = {"error": "invalid research hand-in header"}
        except ValueError as exc:
            result = {"error": str(exc)}
        except (OSError, sqlite3.Error):
            result = {"error": "cannot receive research hand-in"}
        with suppress(ConnectionError):
            writer.write(json.dumps(result).encode() + b"\n")
            await writer.drain()
        writer.close()
        with suppress(ConnectionError):
            await writer.wait_closed()

    endpoint = path(home)
    check_directory(endpoint.parent)
    # asyncio replaces stale socket files on restart. sm serve owns the listener
    # for the lifetime of the instance, including while Justin switches to /app.
    with locked(home, "research-handoff-socket"):
        server = await asyncio.start_unix_server(handle, endpoint, limit=WIRE_LIMIT)
        try:
            async with server:
                yield
        finally:
            endpoint.unlink(missing_ok=True)
