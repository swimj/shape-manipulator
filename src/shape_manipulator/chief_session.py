"""The per-instance chief host runs under launchd independently of its SSH clients."""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import socket
import stat
import time
from collections import deque
from contextlib import ExitStack, chdir, suppress
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryFile
from uuid import uuid4

from . import chief_attach as wire, chief_guidance, chief_host, chief_supervision, config, launchd, upgrade_pending
from .chief_devices import Devices, LEASE_SECONDS
from .chief_history import History
from .chief_timing import Timings

INDEX_STRIDE = 256
REPLAY_EVENTS = 2048
REPLAY_BYTES = 4 * 1024 * 1024
RECHECK_SECONDS = 30


class Session:
    def __init__(self, home: Path, transcript, timings: Timings | None = None):
        self.home = home
        self.timings = timings or Timings()
        self.selected = self.listening = self.timings.start
        self.sm_version = version("shape-manipulator")  # The installation can change while we run.
        self.target_version = self.sm_version
        self.server_definitions: str | None = None
        self.launch = None
        self.recheck = asyncio.Event()
        self.transcript = transcript
        self.offsets: list[int] = []
        self.stream = str(uuid4())  # A resume of the same Claude UUID starts a different sequence.
        self.continued_from = None
        self.sequence = self.size = 0
        self.recent: deque[tuple[int, bytes]] = deque()
        self.pending: dict[str, tuple[int, bytes]] = {}
        self.has_text = False
        self.reply: dict | None = None
        self.approvals: dict[str, dict] = {}
        self.writer: asyncio.StreamWriter | None = None
        self.devices = Devices(self)
        self.live = False
        self.started = asyncio.Event()
        self.stopped = asyncio.Event()
        self.closed = asyncio.Event()
        self.end = {}
        self.reason = ""
        self.deliberate_stop = False
        self.expired = False
        self.attempts = 0
        self.conversation_id = None
        self.chat: chief_host.Conversation | None = None
        self.history: History | None = None
        self.client = None
        self.loop = asyncio.get_running_loop()
        self.idle_since: float | None = None
        self.timer: asyncio.TimerHandle | None = None
        self.timeout = None

    def begin(self, resume: str | None, *, last: dict, attempts: int = 0):
        """Select once, under the lifetime lock, with or without an attached writer."""
        if resume and wire.handover(last, last.get("stream"), resume):
            self.continued_from = last["stream"]
        self.attempts = attempts
        self.conversation_id = resume
        if resume:
            self.record_current()
        else:
            (self.home / wire.CURRENT).unlink(missing_ok=True)
        (self.home / wire.LAST_END).unlink(missing_ok=True)
        self.selected = time.monotonic()
        self.timings.elapsed("listener_to_selection", self.listening)
        self.started.set()

    def background_start(self):
        last = wire.last_end(self.home)
        if ("kick_at" in last and 0 < last.get("attempts", 0) <= wire.MAX_RESTARTS
                and wire.resumable(last) and last.get("reason") != "idle"):
            self.begin(last["session"], last=last, attempts=last["attempts"])

    def record_current(self):
        # A crash permits a guarded resume but never confirms display continuity.
        current = {"stream": self.stream, "session": self.conversation_id, "deliberate_stop": False}
        if self.attempts:
            current["attempts"] = self.attempts
        launchd._replace_file(self.home / wire.CURRENT, wire.encode(current))

    def stable(self):
        if not self.stopped.is_set():
            self.attempts = 0
            self.record_current()

    def stop(self, reason: str, *, deliberate: bool = False):
        if not self.stopped.is_set():
            self.reason = reason
            self.deliberate_stop = deliberate
            self.stopped.set()
            self.recheck.set()
            if deliberate:
                # Commit Stop before acknowledging it, even if teardown is interrupted.
                self.record_end(0)
            if self.chat and reason != "upgrade":
                self.chat.deny_pending()

    def refusal(self) -> str | None:
        if self.stopped.is_set():
            return "already stopping"
        if self.pending:
            return "approval pending"
        if self.chat and self.chat.busy:
            return "turn running"
        if self.client is None:
            return "still starting"
        return None

    def upgrade(self) -> str | None:
        # No await here or between handle's stopped check and request setting
        # busy. Whichever runs first excludes the other on this event loop.
        if reason := self.refusal():
            return reason
        self.stop("upgrade")
        return None

    def launch_changed(self) -> bool:
        """Rebuild only the launch definition, without preparing a checkout or allocating resources."""
        from .cli import chief_launch_config

        # The installer may be replacing the package and launcher under us.
        if upgrade_pending.is_pending(self.home):
            return False
        cfg = config.load(self.home / "config.toml")
        # A replacement server can have different Python definitions at the same version.
        if self.server_definitions and self.server_definitions != chief_guidance.server_version():
            return True
        current = chief_launch_config(cfg, self.home, session=self.launch.session, hosted=True)
        return current.fingerprint != self.launch.fingerprint

    async def reconcile(self):
        # Coalesce notifications. A continuation gets a quiet interval before
        # its first unsolicited check, bounding retries if inputs never settle.
        if not self.continued_from:
            self.recheck.set()
        while not self.stopped.is_set():
            with suppress(TimeoutError):
                await asyncio.wait_for(self.recheck.wait(), RECHECK_SECONDS)
            self.recheck.clear()
            if self.refusal():
                continue  # "resolved" and "end" wake us again.
            try:
                changed = self.target_version != self.sm_version or await asyncio.to_thread(self.launch_changed)
            except (Exception, SystemExit):
                # An incomplete config or install is not evidence of a new
                # launch. Retry without exposing any private parser diagnostics.
                continue
            if changed and not self.recheck.is_set():
                self.upgrade()  # A message, approval or Stop may have won during the check.

    def record_end(self, code: int):
        self.end = {"stream": self.stream, "session": self.conversation_id, "text": self.reason,
                    "deliberate_stop": self.deliberate_stop}
        if self.expired:
            self.end["reason"] = "idle"
        elif self.reason == "upgrade":
            if code:
                self.end["text"] = "Chief host failed to shut down for reload."
            else:
                self.end.update(reason="upgrade", text="Chief host stopped for reload.")
        if self.attempts and not self.deliberate_stop and "reason" not in self.end:
            self.end["attempts"] = self.attempts
            if self.attempts >= wire.MAX_RESTARTS:
                chief_supervision.failed(self.end, self.end["text"])
        try:
            launchd._replace_file(self.home / wire.LAST_END, wire.encode(self.end))
            with suppress(OSError):
                (self.home / wire.CURRENT).unlink(missing_ok=True)
        except OSError:
            if self.end.get("reason") == "upgrade":
                del self.end["reason"]
                self.end["text"] = "Could not record the chief host handover."
            if self.deliberate_stop or self.expired:
                # A full disk must not turn a requested stop into crash recovery.
                with suppress(OSError):
                    (self.home / wire.CURRENT).unlink(missing_ok=True)

    def matches(self, hello: dict) -> bool:
        stream = hello["stream"]
        if not self.started.is_set():
            # Check again under the lifetime lock. A manual launch, Stop or
            # crash since the relay's check must invalidate the handover.
            if hello["existing"]:
                return False
            if hello.get("if_detached"):
                return wire.can_resume(self.home, stream, hello["resume"])
            return stream is None or wire.handover(wire.last_end(self.home), stream, hello["resume"])
        return (stream is None or stream == self.continued_from
                or (hello["existing"] and stream == self.stream))

    def check_idle(self):
        eligible = self.client is not None and self.writer is None and (not self.chat.busy or self.pending)
        if eligible and self.idle_since is None:
            self.idle_since = self.loop.time()
            if self.timeout:
                self.timer = self.loop.call_later(self.timeout, self.expire)
        elif not eligible:
            if self.timer:
                self.timer.cancel()
            self.idle_since = self.timer = None

    def expire(self):
        # Claude can start a background turn before its first visible output.
        self.check_idle()
        if self.idle_since is None or self.stopped.is_set():
            return
        self.expired = True
        self.stop("Chief host timed out while detached." if not self.pending else
                  "Chief host timed out while detached. Pending permissions denied.")

    def status(self):
        idle = self.loop.time() - self.idle_since if self.idle_since is not None else 0
        return {"type": "status", "running": self.started.is_set(), "sm_version": self.sm_version,
                "session": self.conversation_id, "if_detached": True, "ready": self.client is not None,
                "stream": self.stream, "attached": self.writer is not None, "idle_seconds": int(idle),
                "busy": bool(self.chat and self.chat.busy), "pending": len(self.pending)}

    def alert(self, kind: str, key: str) -> dict:
        # Remember who was viewing it even if they detach before the next
        # poll. An idle attachment still sees its own conversation.
        return {"kind": kind, "id": key, "at": time.time(),
                "active": bool(self.devices.remaining()),
                "viewer": self.devices.grant if self.writer else None}

    def alerts(self) -> dict:
        """Private, content-free observation. Never attach, replay or renew."""
        items = []
        if self.chat and not self.stopped.is_set():
            if self.reply:
                items.append(self.reply)
            for key, alert in self.approvals.items():
                answer = self.chat.pending.get(key)
                if answer and not answer.done() and not self.chat.interrupted:
                    items.append(alert)
        return {"type": "client_alerts", "stream": self.stream, "items": items,
                "active": bool(self.devices.remaining()),
                "viewer": self.devices.grant if self.writer else None}

    def publish(self, kind: str, **fields):
        """The SDK adapter has already selected and redacted these fields."""
        if kind == "ready" and self.history:
            fields["before"] = self.history.end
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
            self.approvals[fields["id"]] = self.alert(kind, fields["id"])
        elif kind == "resolved":
            self.pending.pop(fields["id"], None)
            self.approvals.pop(fields["id"], None)
        elif kind == "user":
            self.reply = None
            self.has_text = False
        elif kind == "text" and fields["text"].strip():
            self.has_text = True
        elif kind == "end":
            if self.has_text and self.chat and not self.chat.interrupted:
                self.reply = self.alert("reply", str(self.sequence))
            self.has_text = False
        if kind in ("end", "resolved"):
            self.recheck.set()
        # Index the anonymous redacted stream sparsely. A detached client may
        # be thousands of deltas behind even during one long reply.
        if (self.sequence - 1) % INDEX_STRIDE == 0:
            self.offsets.append(self.transcript.tell())
        self.transcript.write(line)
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

    async def replay(self, writer, after: int, reset: bool):
        self.transcript.flush()
        end = self.transcript.tell()
        index, skip = divmod(after, INDEX_STRIDE)
        offset = self.offsets[index]
        partial = b""
        while offset < end:
            chunk = os.pread(self.transcript.fileno(), min(end - offset, 65536), offset)
            if not chunk:
                raise ConnectionError
            offset += len(chunk)
            # Takeover or shutdown must always find the writer on a frame boundary.
            lines = (partial + chunk).split(b"\n")
            partial = lines.pop()
            for line in lines:
                if skip:
                    skip -= 1
                elif reset:
                    # A discovery reset contains only unnumbered display frames.
                    event = json.loads(line)
                    if event["type"] in ("ready", "user", "text", "tool", "error", "end"):
                        del event["seq"]
                        writer.write(wire.encode(event))
                else:
                    writer.write(line + b"\n")
            await asyncio.wait_for(writer.drain(), 10)
            if writer is not self.writer:
                raise ConnectionError

    async def catch_up(self, writer, after: int, *, known_stream: bool):
        lease = {"lease": self.devices.lease, "lease_seconds": LEASE_SECONDS} if self.devices.lease else {}
        writer.write(wire.encode({"type": "attached", "protocol": wire.PROTOCOL, "stream": self.stream,
                                  **lease,
                                  "continued_from": self.continued_from, "session": self.conversation_id}))
        pending_through = after
        if after < self.sequence - len(self.recent):
            through = self.sequence
            if not known_stream:
                writer.write(wire.encode({"type": "reset"}))
                pending_through = through
            await self.replay(writer, after if known_stream else 0, reset=not known_stream)
            after = through
            if after < self.sequence - len(self.recent):
                raise ConnectionError  # Too slow even for the snapshot. Retry from a fresh one.
        # No await between replay and live delivery. Include events emitted during a reset.
        for seq, line in self.recent:
            if seq > after:
                writer.write(line)
        for seq, line in self.pending.values():
            if seq <= pending_through:  # Missing from this replay. Refresh by request ID, without a new sequence.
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
            if hello == {"type": "client_status"}:
                owner = ("device" if self.devices.grant else "mac") if self.writer else None
                writer.write(wire.encode({**self.status(), "protected_seconds": self.devices.remaining(),
                                          "owner": owner}))
                return
            if hello == {"type": "client_alerts"}:
                writer.write(wire.encode(self.alerts()))
                return
            if hello.get("type") in ("client_command", "client_receipt"):
                reply = await self.devices.command(hello, reader)
                writer.write(wire.encode(reply))
                await asyncio.wait_for(writer.drain(), 5)
                return
            if hello.get("type") == "reconcile":
                if hello.keys() == {"type", "definitions"}:
                    stamp = hello["definitions"]
                    if not isinstance(stamp, str) or not re.fullmatch("[0-9a-f]{64}", stamp):
                        return
                    self.server_definitions = stamp
                elif len(hello) != 1:
                    return
                self.recheck.set()
                writer.write(wire.encode({"type": "checking"}))
                return
            target = hello.get("sm_version")
            if (hello == {"type": "upgrade"} or
                    (hello == {"type": "upgrade", "sm_version": target}
                     and isinstance(target, str) and 0 < len(target) <= 64)):
                # Original upgrade senders signal a new install without a version.
                # Remember a changed version even if the immediate handover is refused.
                self.target_version = target
                self.recheck.set()
                if target == self.sm_version:
                    writer.write(wire.encode({"type": "current"}))
                    return
                if refusal := self.upgrade():
                    writer.write(wire.encode({"type": "refused", "reason": refusal}))
                else:
                    await self.closed.wait()
                    writer.write(wire.encode({"type": "ended", **self.end}))
                return
            grant = None
            automatic = hello.get("if_detached", False)
            if hello.get("type") == "client_attach":
                attach = self.devices.handshake(hello)
                if not attach or "outcome" in attach:
                    writer.write(wire.encode(attach or {"outcome": "stream_changed"}))
                    return
                grant = hello["grant"]
                automatic = hello["open"]["mode"] in ("reconnect", "auto_resume")
                hello = attach
            if not wire.valid_attach(hello):
                return
            if self.stopped.is_set():
                await self.closed.wait()
            stream = hello["stream"]
            if hello.get("if_detached") and self.writer and not self.stopped.is_set():
                writer.write(wire.encode({"type": "absent", "running": True, "reason": "attached"}))
                return
            if self.stopped.is_set() or not self.matches(hello):
                writer.write(wire.encode(wire.absent(self.home, stream)))
                return
            # SSH may have dropped the first attached frame of the new launch.
            after = 0 if stream and stream == self.continued_from else hello["after"]
            if after > self.sequence:
                writer.write(wire.encode({"type": "error", "text": "Invalid chief host session cursor."}))
                return
            if not self.started.is_set():
                # A client can win before the supervisor reserves an attempt.
                last = wire.last_conversation(self.home)
                self.begin(hello["resume"], last=last, attempts=last.get("attempts", 0) + 1 if automatic else 0)
            elif hello["resume"] and hello["resume"] != self.conversation_id:
                writer.write(wire.encode({"type": "error", "text": "The chief host is running another conversation."}))
                return
            if old := self.writer:
                with suppress(OSError):
                    old.write(wire.encode({"type": "taken_over", "owner": "device" if grant else "mac",
                                           "text": "Another client took over this chief host session."}))
                old.close()
            self.writer, self.live = writer, False
            self.devices.assign(grant, automatic=automatic)
            self.check_idle()
            started = time.monotonic()
            await self.catch_up(writer, after, known_stream=stream is not None)
            if not self.client and "initial_replay" not in self.timings.ms:
                self.timings.elapsed("initial_replay", started)
            if grant:
                # Output only. All device commands carry the lease on separate connections.
                await reader.read(1)
                return
            while line := await reader.readline():
                if self.writer is not writer:
                    return
                if self.stopped.is_set():
                    await self.closed.wait()
                    return
                request = wire.decode(line)
                if not wire.valid_request(request, history_end=self.history.end if self.history else 0):
                    return
                self.devices.activity()
                if request["type"] == "stop":
                    self.stop("Chief host stopped.", deliberate=True)
                    await self.closed.wait()
                    return
                if not self.client:
                    return
                if request["type"] == "history":
                    # Keep the SDK reader live. Only this attachment can receive
                    # the page, and it never enters the forward replay log.
                    page = await asyncio.to_thread(self.history.page, request["before"], self.chat.tokens)
                    if self.writer is not writer:
                        return
                    if self.stopped.is_set():
                        await self.closed.wait()
                        return
                    writer.write(wire.encode(page))
                    await asyncio.wait_for(writer.drain(), 10)
                    continue
                try:
                    await self.chat.request(self.client, request, echo_user=True)
                except Exception:
                    self.stop("Claude failed to accept a request.")
                    await self.closed.wait()
                    return
        except (OSError, ValueError, asyncio.IncompleteReadError):
            pass  # Malformed frames and transport failures only drop this connection.
        finally:
            self.detach(writer)
            writer.close()

    def drive(self, client):
        # Bind synchronously in the same event-loop turn that publishes ready.
        self.client = client
        self.timings.elapsed("selection_to_ready", self.selected)
        self.timings.elapsed("process_to_ready", self.timings.start)
        if self.timings.boot:
            self.loop.run_in_executor(None, self.timings.save)
        if self.attempts:
            self.loop.call_later(chief_supervision.STABLE_SECONDS, self.stable)
        self.check_idle()
        return self.reconcile()

    async def host(self, args, builder):
        try:
            async with asyncio.timeout(30):
                await self.started.wait()
        except TimeoutError:
            return 0  # SSH disappeared between kickstart and the opening handshake.
        args.resume = self.conversation_id
        try:
            with ExitStack() as stack:
                launch, cfg = await asyncio.to_thread(chief_host.prepare, args, builder, stack)
                self.launch = launch
                self.conversation_id = launch.session.id
                if not args.resume and not self.stopped.is_set():
                    self.record_current()
                timeout = cfg.policy["chief_idle_seconds"]
                self.timeout = None if timeout == "off" else timeout
                self.chat = chief_host.Conversation(cfg.tokens.values(), self.publish)
                if args.resume:
                    with self.timings.measure("history_pin"):
                        self.history = await asyncio.to_thread(History.capture, stack, self.home, launch.session.id)
                if not self.stopped.is_set():
                    await chief_host.serve(launch, self.chat, self.drive, timings=self.timings)
            return 0
        except chief_host.HostError as exc:
            self.stop(str(exc))
        except Exception:
            self.stop("Chief host failed. Check the mini’s chief launch diagnostics.")
        finally:
            if self.client is None:
                await asyncio.to_thread(self.timings.save)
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
            session = Session(home, transcript, args._timings)
            # Queue racing relays before consuming a guarded handover.
            sock.listen()
            session.listening = time.monotonic()
            session.timings.elapsed("process_to_listener", session.timings.start)
            session.background_start()
            session.loop.add_signal_handler(signal.SIGTERM, session.stop, "Chief host was terminated.")
            server = await asyncio.start_unix_server(session.handle, sock=sock, limit=wire.FRAME_LIMIT)
            try:
                code = await session.host(args, builder)
                if session.started.is_set():
                    # Publish before removing the socket. Reattach always has
                    # either this host or its end record to consult.
                    session.record_end(code)
            finally:
                # Server.wait_closed also waits for the client awaiting our final frame.
                server.close()
        finally:
            path.unlink(missing_ok=True)
        if session.started.is_set():
            session.closed.set()
            if writer := session.writer:
                with suppress(OSError):
                    writer.write(wire.encode({"type": "ended", **session.end}))
                    await asyncio.wait_for(writer.drain(), 2)
                writer.close()
            # Let concurrent upgrade and reattach requests receive the final frame.
            with suppress(TimeoutError):
                await asyncio.wait_for(server.wait_closed(), 1)
        return code
