"""The SSH side of the Chief tab. This command never starts or probes Claude."""

from __future__ import annotations

import json
import os
import select
import socket
import stat
import struct
import subprocess
import sys
import time
from contextlib import chdir
from pathlib import Path
from uuid import UUID

from . import config, launchd

SOCKET = "chief.sock"
LAST_END = "chief-end.json"
FRAME_LIMIT = 1024 * 1024


def encode(frame: dict) -> bytes:
    return json.dumps(frame, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"


def decode(line: bytes) -> dict:
    """Reject ambiguous, truncated and non-UTF-8 requests, including escaped surrogates."""
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError
        return result

    if len(line) > FRAME_LIMIT or not line.endswith(b"\n"):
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


def valid_request(frame: dict) -> bool:
    kind = frame.get("type")
    if kind == "message":
        text = frame.get("text")
        # Reserve space for the sequence and envelope of the echoed user event.
        return (frame.keys() == {"type", "text"} and isinstance(text, str) and bool(text.strip())
                and len(encode(frame)) <= FRAME_LIMIT - 128)
    if kind == "permission":
        return (frame.keys() == {"type", "id", "allow"} and is_uuid(frame["id"])
                and type(frame["allow"]) is bool)
    return kind in ("interrupt", "stop") and frame.keys() == {"type"}


def valid_attach(frame: dict) -> bool:
    return (frame.keys() == {"type", "existing", "resume", "stream", "after"} and frame["type"] == "attach"
            and type(frame["existing"]) is bool and type(frame["after"]) is int
            and 0 <= frame["after"] < 2**63
            and (frame["resume"] is None or (not frame["existing"] and is_uuid(frame["resume"])))
            and (frame["stream"] is None or (frame["existing"] and is_uuid(frame["stream"]))))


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
    deadline = time.monotonic() + 15
    next_kick = 0
    while True:
        try:
            # The instance's full path can exceed Darwin's 103-byte socket path limit.
            with chdir(home):
                sock.connect(SOCKET)
            if not same_user(sock):
                raise PermissionError
            return True
        except (FileNotFoundError, ConnectionRefusedError):
            if not start:
                return False
            now = time.monotonic()
            if now >= deadline:
                raise TimeoutError
            if now >= next_kick:
                # A job just finishing may still be registered as running. Never use -k.
                target = f"gui/{os.getuid()}/{launchd.job_label(home, 'chief-host')}"
                subprocess.run(["launchctl", "kickstart", target], check=True, timeout=5,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                next_kick = now + 2
            time.sleep(0.05)


def relay(sock: socket.socket, keepalive: bool) -> None:
    # No input thread left holding SSH open when the host closes or a client takes over.
    deadline = time.monotonic() + 60
    buf = bytearray()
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
            while (end := buf.find(b"\n")) >= 0:
                if end >= FRAME_LIMIT:
                    return
                # SSH may stay half-open while the laptop sleeps. The transport's
                # blank keepalives never reach the session's command parser.
                if not keepalive or end:
                    sock.sendall(buf[:end + 1])
                del buf[:end + 1]
                deadline = time.monotonic() + 60
            if len(buf) >= FRAME_LIMIT:
                return


def run(args) -> int:
    home = config.home().resolve()
    try:
        if args.continue_session or args.allow_bash is not None:
            raise ValueError
        if args.status and (args.resume or args.after or args.stream or args.keepalive):
            raise ValueError
        hello = {"type": "attach", "existing": args.reattach, "after": args.after,
                 "resume": str(UUID(args.resume)) if args.resume is not None else None, "stream": args.stream}
        if not valid_attach(hello):
            raise ValueError
    except ValueError:
        print(json.dumps({"type": "error", "text": "Invalid chief attach options or conversation UUID."}))
        return 2

    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(5)
            if not connect(home, sock, args.attach):
                reply = {"type": "status" if args.status else "absent", "running": False}
                try:
                    with (home / LAST_END).open("rb") as f:
                        last = decode(f.readline(4096))
                    if args.status or (args.stream and args.stream == last.get("stream")):
                        reply.update({k: last[k] for k in ("stream", "session", "text") if k in last})
                except FileNotFoundError:
                    pass
                print(json.dumps(reply))
            elif args.status:
                sock.sendall(encode({"type": "status"}))
                with sock.makefile("rb") as f:
                    reply = decode(f.readline(4096))
                if reply.get("type") != "status":
                    raise ConnectionError
                print(json.dumps(reply))
            else:
                sock.sendall(encode(hello))
                relay(sock, args.keepalive)
        return 0
    except (OSError, subprocess.SubprocessError):
        print(json.dumps({"type": "error", "text": "Cannot reach the Chief tab. Check the mini’s login and install-launchd."}))
        return 1
