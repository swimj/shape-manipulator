"""One launchd-owned Chief tab session, independent of its SSH clients."""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import stat
from collections import deque
from contextlib import ExitStack, chdir, suppress
from pathlib import Path
from tempfile import TemporaryFile
from uuid import uuid4

from . import chief_attach as wire, chief_host, launchd

REPLAY_EVENTS = 2048
REPLAY_BYTES = 4 * 1024 * 1024


class Session:
    def __init__(self, transcript):
        self.transcript = transcript
        self.stream = str(uuid4())  # A resume of the same Claude UUID starts a different sequence.
        self.sequence = self.size = 0
        self.recent: deque[tuple[int, bytes]] = deque()
        self.pending: dict[str, tuple[int, bytes]] = {}
        self.writer: asyncio.StreamWriter | None = None
        self.live = False
        self.started = asyncio.Event()
        self.stopped = asyncio.Event()
        self.closed = asyncio.Event()
        self.reason = ""
        self.conversation_id = None
        self.chat: chief_host.Conversation | None = None
        self.client = None
        self.loop = asyncio.get_running_loop()
        self.idle_since: float | None = None
        self.timer: asyncio.TimerHandle | None = None
        self.timeout = 0

    def stop(self, reason: str):
        if not self.stopped.is_set():
            self.reason = reason
            self.stopped.set()
            if self.chat:
                self.chat.deny_pending()

    def check_idle(self):
        # A turn gets unlimited compute time, but not unlimited time waiting for Justin.
        eligible = self.client is not None and self.writer is None and (not self.chat.busy or self.pending)
        if eligible and self.idle_since is None:
            self.idle_since = self.loop.time()
            self.timer = self.loop.call_later(self.timeout, self.expire)
        elif not eligible and self.timer:
            self.timer.cancel()
            self.idle_since = self.timer = None

    def expire(self):
        # Claude can start a background turn before its first visible output.
        self.check_idle()
        if self.idle_since is None:
            return
        self.stop("Chief timed out while detached." if not self.pending else
                  "Chief timed out while detached. Pending permissions denied.")

    def status(self):
        idle = self.loop.time() - self.idle_since if self.idle_since is not None else 0
        return {"type": "status", "running": self.started.is_set(), "session": self.conversation_id,
                "stream": self.stream, "attached": self.writer is not None, "idle_seconds": int(idle),
                "busy": bool(self.chat and self.chat.busy), "pending": len(self.pending)}

    def publish(self, kind: str, **fields):
        """The SDK adapter has already selected and redacted these fields."""
        event = {"type": kind, **fields}
        line = wire.encode({"seq": self.sequence + 1, **event})
        if len(line) > wire.FRAME_LIMIT:
            raise chief_host.HostError("Chief output exceeded the frame limit.")
        self.sequence += 1
        self.recent.append((self.sequence, line))
        self.size += len(line)
        while len(self.recent) > REPLAY_EVENTS or self.size > REPLAY_BYTES:
            self.size -= len(self.recent.popleft()[1])
        if kind == "permission":
            self.pending[fields["id"]] = (self.sequence, wire.encode(event))
        elif kind == "resolved":
            self.pending.pop(fields["id"], None)
        elif kind in ("ready", "user", "text", "tool", "error", "end"):
            # Anonymous file, display fields only. A reset streams this in bounded chunks.
            self.transcript.write(wire.encode(event))
        self.check_idle()
        if self.live and (writer := self.writer):
            # A stuck pipe must never stall the SDK, or grow an unbounded write queue.
            if writer.is_closing() or writer.transport.get_write_buffer_size() > REPLAY_BYTES:
                writer.transport.abort()
                self.detach(writer)
            else:
                try:
                    writer.write(line)
                except OSError:
                    writer.close()
                    self.detach(writer)

    def detach(self, writer):
        if self.writer is writer:
            self.writer = None
            self.live = False
            self.check_idle()

    async def catch_up(self, writer, after: int):
        writer.write(wire.encode({"type": "attached", "stream": self.stream}))
        if after < self.sequence - len(self.recent):
            after = self.sequence
            writer.write(wire.encode({"type": "reset"}))
            self.transcript.flush()
            end = self.transcript.tell()
            offset = 0
            partial = b""
            while offset < end:
                chunk = os.pread(self.transcript.fileno(), min(end - offset, 65536), offset)
                if not chunk:
                    raise ConnectionError
                offset += len(chunk)
                # Takeover or shutdown must always find the writer on a frame boundary.
                lines, _, partial = (partial + chunk).rpartition(b"\n")
                if lines:
                    writer.write(lines + b"\n")
                    await asyncio.wait_for(writer.drain(), 10)
                    if writer is not self.writer:
                        return
            if after < self.sequence - len(self.recent):
                raise ConnectionError  # Too slow even for the snapshot. Retry from a fresh one.
        # No await between replay and live delivery. Include events emitted during a reset.
        for seq, line in self.recent:
            if seq > after:
                writer.write(line)
        for seq, line in self.pending.values():
            if seq <= after:  # Missing from this replay. Refresh by request ID, without a new sequence.
                writer.write(line)
        writer.write(wire.encode({"type": "caught_up", "through": self.sequence, "ready": self.client is not None,
                                  "busy": bool(self.chat and self.chat.busy), "session": self.conversation_id}))
        self.live = True

    async def handle(self, reader, writer):
        try:
            if not wire.same_user(writer.get_extra_info("socket")):
                return
            hello = wire.decode(await asyncio.wait_for(reader.readline(), 5))
            if hello == {"type": "status"}:
                writer.write(wire.encode(self.status()))
                return
            if not wire.valid_attach(hello):
                return
            if (self.stopped.is_set() or (hello["existing"] and not self.started.is_set())
                    or (hello["stream"] and hello["stream"] != self.stream)):
                writer.write(wire.encode({"type": "absent", "text": self.reason or "Chief session is no longer running."}))
                return
            if hello["after"] > self.sequence:
                writer.write(wire.encode({"type": "error", "text": "Invalid Chief session cursor."}))
                return
            if not self.started.is_set():
                self.conversation_id = hello["resume"]
                self.started.set()
            elif hello["resume"] and hello["resume"] != self.conversation_id:
                writer.write(wire.encode({"type": "error", "text": "Another Chief tab conversation is running."}))
                return
            if old := self.writer:
                with suppress(OSError):
                    old.write(wire.encode({"type": "taken_over", "text": "Another client took over this Chief session."}))
                old.close()
            self.writer, self.live = writer, False
            self.check_idle()
            await self.catch_up(writer, hello["after"])
            while line := await reader.readline():
                if self.writer is not writer or self.stopped.is_set():
                    return
                request = wire.decode(line)
                if not wire.valid_request(request):
                    return
                if request["type"] == "stop":
                    self.stop("Chief stopped.")
                    await self.closed.wait()
                    return
                if not self.client:
                    return
                try:
                    await self.chat.request(self.client, request, echo_user=True)
                except Exception:
                    self.stop("Claude failed to accept a request.")
                    await self.closed.wait()
                    return
        except (OSError, ValueError):
            pass  # Malformed frames and transport failures only drop this connection.
        finally:
            self.detach(writer)
            writer.close()

    def drive(self, client):
        # Bind synchronously in the same event-loop turn that publishes ready.
        self.client = client
        self.check_idle()
        return self.stopped.wait()

    async def host(self, home, args, builder):
        try:
            async with asyncio.timeout(30):
                await self.started.wait()
        except TimeoutError:
            return 0  # SSH disappeared between kickstart and the opening handshake.
        args.resume = self.conversation_id
        try:
            (home / wire.LAST_END).unlink(missing_ok=True)
            with ExitStack() as stack:
                launch, cfg = await asyncio.to_thread(chief_host.prepare, args, builder, stack)
                self.conversation_id = launch.session.id
                self.timeout = cfg.policy["chief_idle_seconds"]
                self.chat = chief_host.Conversation(cfg.tokens.values(), self.publish)
                if not self.stopped.is_set():
                    await chief_host.serve(launch, self.chat, self.drive)
            return 0
        except chief_host.HostError as exc:
            self.stop(str(exc))
        except Exception:
            self.stop("Chief host failed. Check the mini’s chief launch diagnostics.")
        return 1


async def run(home: Path, args, builder) -> int:
    wire.private_home(home)
    path = home / wire.SOCKET
    # The lifetime lock is already held. Only a crashed listener can have left this inode.
    if path.exists() and stat.S_ISSOCK(path.lstat().st_mode):
        path.unlink()
    with socket.socket(socket.AF_UNIX) as sock, TemporaryFile(dir=home) as transcript:
        with chdir(home):
            sock.bind(wire.SOCKET)
        try:
            path.chmod(0o600)
            session = Session(transcript)
            session.loop.add_signal_handler(signal.SIGTERM, session.stop, "Chief host was terminated.")
            server = await asyncio.start_unix_server(session.handle, sock=sock, limit=wire.FRAME_LIMIT)
            try:
                code = await session.host(home, args, builder)
            finally:
                # Server.wait_closed also waits for the client awaiting our final frame.
                server.close()
        finally:
            path.unlink(missing_ok=True)
        if session.started.is_set():
            end = {"stream": session.stream, "session": session.conversation_id, "text": session.reason}
            with suppress(OSError):
                launchd._replace_file(home / wire.LAST_END, wire.encode(end))
            if writer := session.writer:
                writer.write(wire.encode({"type": "ended", **end}))
                with suppress(OSError):
                    await asyncio.wait_for(writer.drain(), 2)
                writer.close()
            session.closed.set()
        return code
