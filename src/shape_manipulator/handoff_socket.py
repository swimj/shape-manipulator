"""The private Unix socket accepts only research hand-ins for the serving instance."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import socket
import stat
import time
from contextlib import asynccontextmanager
from pathlib import Path

from . import command_log
from .agents import locked
from .core import HandleError, receive_handin
from .research import token_hash
from .store import Store

# Accommodates a 32 KiB UTF-8 body after JSON escaping, plus refs and labels.
WIRE_LIMIT = 256 * 1024


def path(home: Path) -> Path:
    # sockaddr_un paths are limited to 103 bytes on macOS, even for deep SM_HOMEs.
    key = hashlib.sha256(os.fsencode(home.resolve())).hexdigest()[:32]
    return Path("/tmp").resolve() / f"sm-handoff-{os.getuid()}" / key


def submit(endpoint: str, project: str | None, summary: str, source: str, body: bytes,
           refs: list[str], labels: list[str]) -> str:
    request = json.dumps({
        "key": os.environ.get("SM_HANDOFF_KEY", ""), "project": project, "summary": summary,
        "source": source, "body": body.decode("utf-8"), "refs": refs, "labels": labels,
    }, ensure_ascii=False).encode()
    if len(request) > WIRE_LIMIT:
        raise HandleError("hand-in and metadata exceed the socket request limit")
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(10)
        client.connect(endpoint)
        client.sendall(request + b"\n")
        with client.makefile("rb") as stream:
            response = json.loads(stream.readline(4096))
    if "error" in response:
        raise HandleError(response["error"])
    return response["id"]


def _receive(store: Store, home: Path, project: str, data: bytes) -> str:
    from .research_threads import OPENED, require_open, source_label

    message = json.loads(data)
    if message["project"] != project:
        raise HandleError("hand-in targets a different instance")
    source = message["source"]
    for key in ("refs", "labels"):
        if not isinstance(message[key], list) or not all(isinstance(x, str) for x in message[key]):
            raise HandleError(f"{key} must be a list of strings")
    started = time.monotonic_ns()
    with store.transaction():
        opened = store.query_one(
            "SELECT subject, json_extract(payload, '$.topic') AS topic FROM events"
            " WHERE kind=? AND json_extract(payload, '$.handoff_key_hash')=?",
            (OPENED, token_hash(message["key"])),
        )
        if not opened:
            raise HandleError("invalid research hand-in credential")
        require_open(store, opened["subject"])
        if source != source_label(opened["subject"], opened["topic"]):
            raise HandleError("use the research thread source from the seed brief")
        receipt = receive_handin(store, message["summary"], source, message["body"].encode(),
                                 message["refs"], message["labels"])
    args = argparse.Namespace(command="handoff", summary=message["summary"], source=source,
                              ref=message["refs"], label=message["labels"], body_file="-")
    command_log.record(args, [home], started, 0, None)
    return receipt


@asynccontextmanager
async def listen(store: Store, home: Path, project: str):
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(10):
                data = await reader.readuntil(b"\n")
            result = {"id": await asyncio.to_thread(_receive, store, home, project, data)}
        except HandleError as exc:
            result = {"error": str(exc)}
        except (AttributeError, KeyError, ValueError, TypeError, TimeoutError,
                asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            result = {"error": "invalid research hand-in"}
        try:
            writer.write(json.dumps(result).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    endpoint = path(home)
    endpoint.parent.mkdir(mode=0o700, exist_ok=True)
    info = endpoint.parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError(f"expected a private socket directory at {endpoint.parent}")
    # asyncio replaces stale socket files on restart. sm serve owns the listener
    # for the lifetime of the instance, including while Justin switches to /app.
    with locked(home, "research-handoff-socket"):
        server = await asyncio.start_unix_server(handle, endpoint, limit=WIRE_LIMIT)
        try:
            async with server:
                yield
        finally:
            endpoint.unlink(missing_ok=True)
