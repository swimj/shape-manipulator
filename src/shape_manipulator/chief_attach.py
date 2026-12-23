"""SSH relay between the Mac app and the chief host. This command never starts or probes Claude."""

from __future__ import annotations

import json
import os
import select
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from . import chief_timing, chief_uploads, config, launchd
from .store import open_reader

SOCKET = "chief.sock"
LAST_END = "chief-end.json"
CURRENT = "chief-current.json"
FRAME_LIMIT = 1024 * 1024
PROTOCOL = 3
MAX_RESTARTS = 3
PROTOCOL_ERROR = "Incompatible chief host protocol. Update the app and sm on the mini."


def encode(frame: dict) -> bytes:
    return json.dumps(frame, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"


def decode(line: bytes, *, limit: int = FRAME_LIMIT) -> dict:
    """Reject ambiguous, truncated and non-UTF-8 requests, including escaped surrogates."""
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError
        return result

    if len(line) > limit or not line.endswith(b"\n"):
        return {}
    try:
        frame = json.loads(line.decode(), object_pairs_hook=unique)
        if isinstance(frame, dict):
            for value in frame.values():
                if isinstance(value, str):
                    value.encode()
            return frame
    except (ValueError, RecursionError):
        pass
    return {}


def is_uuid(value) -> bool:
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def valid_request(frame: dict, *, history_end: int = 0) -> bool:
    kind = frame.get("type")
    if kind == "history":
        return (frame.keys() == {"type", "before"} and type(frame["before"]) is int
                and 0 < frame["before"] <= history_end)
    if kind == "message":
        text = frame.get("text")
        if "attachments" in frame:
            return (frame.keys() == {"type", "text", "attachments"} and isinstance(text, str)
                    and chief_uploads.valid_refs(frame["attachments"])
                    and len(encode(frame)) <= FRAME_LIMIT - 128)
        # Reserve space for the sequence and envelope of the echoed user event.
        return (frame.keys() == {"type", "text"} and isinstance(text, str) and bool(text.strip())
                and len(encode(frame)) <= FRAME_LIMIT - 128)
    if kind == "permission":
        return (frame.keys() == {"type", "id", "allow"} and is_uuid(frame["id"])
                and type(frame["allow"]) is bool)
    return kind in ("interrupt", "stop") and frame.keys() == {"type"}


def valid_attach(frame: dict) -> bool:
    keys = {"type", "protocol", "existing", "resume", "stream", "after"}
    if "if_detached" in frame:
        if frame["if_detached"] is not True or (frame.get("existing") is not True and not frame.get("stream")):
            return False
        keys.add("if_detached")
    if (frame.keys() != keys or frame["type"] != "attach"
            or type(frame["protocol"]) is not int or frame["protocol"] != PROTOCOL
            or type(frame["existing"]) is not bool or type(frame["after"]) is not int
            or not 0 <= frame["after"] < 2**63):
        return False
    stream, resume = frame["stream"], frame["resume"]
    if stream is not None and not is_uuid(stream):
        return False
    if frame["existing"]:
        return resume is None
    if stream is not None:  # Guarded resume, always at the start of a new stream.
        return is_uuid(resume) and frame["after"] == 0
    return resume is None or is_uuid(resume)


def last_end(home: Path) -> dict:
    return _record(home / LAST_END)


def last_conversation(home: Path) -> dict:
    """A crash leaves the launch identity but never authorizes an upgrade handover."""
    # Never skip a bad end record to resurrect an older launch after Stop.
    end = last_end(home)
    return end if end or (home / LAST_END).exists() else _record(home / CURRENT)


def _record(path: Path) -> dict:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_size > 4096
                    or info.st_uid != os.getuid() or info.st_mode & 0o077):
                return {}
            end = decode(f.read(4096))
    except FileNotFoundError:
        return {}
    record = {k: end[k] for k in ("stream", "session", "text", "reason") if isinstance(end.get(k), str)}
    for field in ("attempts", "kick_at"):
        if type(end.get(field)) is int and end[field] > 0:
            record[field] = end[field]
    if isinstance(end.get("deliberate_stop"), bool):
        record["deliberate_stop"] = end["deliberate_stop"]
    elif "deliberate_stop" not in end and record.get("reason") == "upgrade":
        # An installed update may be picking up the previous host's clean reload.
        # No other legacy end record distinguishes Stop without parsing prose.
        record["deliberate_stop"] = False
    return record


def absent(home: Path, stream: str | None) -> dict:
    last = last_end(home) if stream else {}
    return {"type": "absent", "running": False, **(last if stream == last.get("stream") else {})}


def resumable(last: dict) -> bool:
    return (last.get("deliberate_stop") is False and last.get("reason") != "failed"
            and is_uuid(last.get("stream")) and is_uuid(last.get("session")))


def can_resume(home: Path, stream: str, session: str) -> bool:
    last = last_conversation(home)
    return (resumable(last) and last["stream"] == stream and last["session"] == session
            and last.get("attempts", 0) < MAX_RESTARTS)


def supervised(home: Path, last: dict) -> bool:
    return resumable(last) and last.get("reason") != "idle" and launchd.job_installed(home, "chief-host")


def stopped_status(home: Path) -> dict:
    last = last_conversation(home)
    if supervised(home, last):
        last["restarting"] = True
    last.pop("kick_at", None)
    return {"type": "status", "running": False, **last}


def handover(end: dict, stream: str, session: str) -> bool:
    return (end.get("reason") == "upgrade" and end.get("deliberate_stop") is not True and end.get("stream") == stream
            and end.get("session") == session and is_uuid(stream) and is_uuid(session))


def same_user(sock) -> bool:
    if hasattr(socket, "LOCAL_PEERCRED"):  # Darwin xucred starts with version and uid.
        version, uid = struct.unpack_from("II", sock.getsockopt(0, socket.LOCAL_PEERCRED, 128))
        return version == 0 and uid == os.getuid()
    if hasattr(socket, "SO_PEERCRED"):
        _, uid, _ = struct.unpack("iII", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        return uid == os.getuid()
    return False


def private_home(home: Path) -> None:
    info = home.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("expected a private instance directory")


def connect(home: Path, sock: socket.socket, start: bool) -> bool:
    private_home(home)
    started = time.monotonic()
    deadline = started + 15
    next_kick = 0
    while True:
        try:
            # Never change the working directory in the multi-project service.
            # Use a private short alias beyond Darwin's 103-byte path limit.
            path = home / SOCKET
            if len(os.fsencode(path)) <= 103:
                sock.connect(str(path))
            else:
                with TemporaryDirectory(dir="/tmp") as tmp:
                    alias = Path(tmp) / "instance"
                    alias.symlink_to(home.absolute())
                    sock.connect(str(alias / SOCKET))
            if not same_user(sock):
                raise PermissionError
            if next_kick:
                chief_timing.sample(home, "host_connect", started)
            return True
        except (FileNotFoundError, ConnectionRefusedError):
            if not start:
                return False
            now = time.monotonic()
            if now >= deadline:
                raise TimeoutError
            if now >= next_kick:
                # A job just finishing may still be registered as running. Never use -k.
                launchd.kick_chief(home)
                next_kick = now + 2
            time.sleep(0.05)


def query(home: Path, kind: str, *, timeout: float = 5, **fields) -> dict | None:
    """One bounded, non-attaching request. Never kickstart a host."""
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(timeout)
        if not connect(home, sock, False):
            return None
        sock.sendall(encode({"type": kind, **fields}))
        with sock.makefile("rb") as f:
            return decode(f.readline(FRAME_LIMIT if kind == "client_alerts" else 4096))


def notify(home: Path, **fields) -> None:
    """Hint only. A settings save or server start never waits for Claude to reload."""
    try:
        query(home, "reconcile", timeout=0.25, **fields)
    except OSError:
        pass  # The host also checks at idle boundaries and on a slow timer.


def _launch_version(home: Path, session: str) -> str:
    """Hosts without a version in status still recorded it at launch."""
    try:
        with closing(open_reader(config.load(home / "config.toml").db_path)) as db:
            row = db.execute("""
                SELECT json_extract(record, '$.sm.version') FROM chief_launches
                WHERE session_id = ? AND json_extract(record, '$.running_session_check.status') != 'running'
                ORDER BY id DESC LIMIT 1
            """, (session,)).fetchone()
            if row and isinstance(row[0], str):
                return row[0]
    except (ValueError, OSError, sqlite3.Error):
        pass
    return "unknown"


def handshake(sock: socket.socket, hello: dict) -> str | None:
    # Do not read ahead into replay. A rejected hello (including silent EOF)
    # is a terminal error, not an SSH disconnect for the app to retry.
    try:
        sock.sendall(encode(hello))
        with sock.makefile("rb", buffering=0) as f:
            first = decode(f.readline(4096))
    except (ConnectionError, TimeoutError):
        first = {}
    kind = first.get("type")
    protocol = first.get("protocol") if kind == "attached" else first.get("protocol", PROTOCOL)
    if (type(protocol) is not int or protocol != PROTOCOL
            or kind not in ("attached", "absent", "error")
            or (kind == "attached" and not is_uuid(first.get("stream")))):
        first = {"type": "error", "text": PROTOCOL_ERROR}
    sys.stdout.buffer.write(encode(first))
    sys.stdout.buffer.flush()
    return first["stream"] if first["type"] == "attached" else None


def relay(sock: socket.socket, keepalive: bool, home: Path, stream: str) -> None:
    # No input thread left holding SSH open when the host closes or a client takes over.
    deadline = time.monotonic() + 60
    buf = bytearray()
    upload = None
    while True:
        remaining = deadline - time.monotonic()
        if keepalive and remaining <= 0:
            return
        readable, _, _ = select.select([sock, sys.stdin], [], [], remaining if keepalive else None)
        if sock in readable:
            data = sock.recv(65536)
            if not data:
                return
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
        if sys.stdin in readable:
            data = os.read(sys.stdin.fileno(), 65536)
            if not data:
                return
            buf.extend(data)
            deadline = time.monotonic() + 60
            while True:
                if upload is not None:
                    # File bytes are opaque, including newlines and apparent commands.
                    # Continue draining the host while waiting for the complete batch.
                    if len(buf) < size:
                        break
                    current = query(home, "status")
                    if not current or current.get("stream") != stream or not is_uuid(current.get("session")):
                        return
                    try:
                        refs = chief_uploads.save(current["session"], upload["files"], buf[:size])
                    except (ValueError, OSError):
                        return  # Reattach without an echo leaves the draft editable.
                    sock.sendall(encode({"type": "message", "text": upload["text"], "attachments": refs}))
                    del buf[:size]
                    upload = None
                end = buf.find(b"\n")
                if end < 0:
                    if len(buf) >= FRAME_LIMIT:
                        return
                    break
                if end >= FRAME_LIMIT:
                    return
                header = decode(buf[:end + 1])
                if header.get("type") == "upload":
                    # Reserve space for up to ten generated names in the socket frame.
                    if (header.keys() != {"type", "text", "files"} or not isinstance(header["text"], str)
                            or end >= FRAME_LIMIT - 4096):
                        return
                    try:
                        size = chief_uploads.upload_size(header["files"])
                    except ValueError:
                        return
                    upload = header
                # SSH may stay half-open while the laptop sleeps. The transport's
                # blank keepalives never reach the session's command parser.
                elif not keepalive or end:
                    sock.sendall(buf[:end + 1])
                del buf[:end + 1]


def run(args) -> int:
    home = config.home().resolve()
    try:
        if args.continue_session or args.allow_bash is not None:
            raise ValueError
        if args.status and (args.resume or args.after or args.stream or args.keepalive):
            raise ValueError
        hello = {"type": "attach", "protocol": PROTOCOL, "existing": args.reattach, "after": args.after,
                 "resume": str(UUID(args.resume)) if args.resume is not None else None, "stream": args.stream}
        if args.if_detached:
            hello["if_detached"] = True
        if not valid_attach(hello):
            raise ValueError
    except ValueError:
        print(json.dumps({"type": "error", "text": "Invalid chief host attachment options or conversation UUID."}))
        return 2

    try:
        if args.status:
            started = time.monotonic()
            reply = query(home, "status")
            if reply is None or (reply.get("type") == "status" and not reply["running"]):
                reply = stopped_status(home)
                chief_timing.sample(home, "stopped_status", started)
            if reply.get("type") != "status":
                raise ConnectionError
            if reply.get("running") and "sm_version" not in reply and is_uuid(reply.get("session")):
                reply["sm_version"] = _launch_version(home, reply["session"])
            print(json.dumps(reply))
            return 0
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(5)
            start = args.attach
            if start and args.stream:
                private_home(home)
                start = (can_resume(home, args.stream, hello["resume"]) if args.if_detached
                         else handover(last_end(home), args.stream, hello["resume"]))
            if not connect(home, sock, start):
                print(json.dumps(absent(home, args.stream)))
            elif stream := handshake(sock, hello):
                try:
                    relay(sock, args.keepalive, home, stream)
                except (ConnectionError, TimeoutError):
                    # A write can race the host's final close. Treat a lost
                    # established socket as EOF so reattach checks its end.
                    pass
        return 0
    except (OSError, subprocess.SubprocessError):
        print(json.dumps({"type": "error", "text": "Cannot reach the chief host. Check the mini’s login and install-launchd."}))
        return 1
