"""Device side of the Chief host bridge. Only the GUI host runs Claude."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import socket
import subprocess
import time
from contextlib import closing
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from . import chief_attach as wire, chief_devices, chief_timing, chief_uploads, client_timing, config, inspection
from .client_store import ClientStore, WriteRefused, WriteRequest

PATH = re.compile(r"/v1/projects/([^/]+)/chat(?:/(attach|message|permission|interrupt|stop|history|renew))?")
UNKNOWN = chief_devices.UNKNOWN
REPLIES = {"delivered", "busy", "permission_gone", "not_ready", "invalid_attachments", "lease_lost"}
# An SDK delta can also start in the middle of a relative code reference
# or an HTTPS URL. Only match local roots.
LOCAL_PATH = re.compile(
    r"""(?<![\w./])(?:file://|~|/(?:Users|Volumes|private|tmp|home|var|etc|Library|Applications|System|opt|usr|bin|sbin))"""
    r"""/[^\s`'"<>]*"""
)
# Never proxy arbitrary host fields (login details, arguments, paths, etc.) to a device.
FIELDS = {
    "status": ("running", "session", "stream", "busy", "attached", "protected_seconds", "pending", "owner"),
    "attached": ("stream", "session", "continued_from", "lease", "lease_seconds"),
    "caught_up": ("through", "ready", "busy", "session"),
    "ready": ("session", "before"),
    "init": (),
    "user": ("text",),
    "text": ("text",),
    "tool": ("tool",),
    "permission": ("id", "tool", "text", "reason"),
    "resolved": ("id",),
    "error": ("text", "busy"),
    "end": (),
    "taken_over": ("text", "owner"),
    "ended": ("stream", "session", "reason", "text", "deliberate_stop"),
}


def _project(name: str) -> tuple[Path, config.Config]:
    if name not in config.instances(include_unreadable=True):
        raise WriteRefused(404, "unknown_project")
    home = (config.root() / name).resolve()
    wire.private_home(home)
    return home, config.load(home / "config.toml")


async def upload(request: Request) -> tuple[dict, bytearray]:
    """One JSON line and exactly the declared bytes. Nothing goes to disk or Chief on a short body."""
    header = bytearray()
    body = bytearray()
    data = None
    try:
        async with asyncio.timeout(60):
            async for chunk in request.stream():
                if data is None:
                    line, separator, chunk = chunk.partition(b"\n")
                    if len(header) + len(line) >= chief_devices.MESSAGE_LIMIT:
                        raise WriteRefused(413, "request_too_large")
                    header.extend(line)
                    if not separator:
                        continue
                    data = wire.decode(header + b"\n")
                    size = chief_uploads.upload_size(data.get("files"))
                if len(body) + len(chunk) > size:
                    raise WriteRefused(413, "request_too_large")
                body.extend(chunk)
        if data is None or len(body) != size:
            raise ValueError
        return data, body
    except (TimeoutError, ValueError):
        raise WriteRefused(400, "invalid_upload") from None


def _command(kind: str, data: dict, payload: bytearray | None, *, receipt: bool = False) -> dict:
    if not wire.is_uuid(data.get("stream")) or (not receipt and not wire.is_uuid(data.get("lease"))):
        raise ValueError
    fields = {"stream"} if receipt else {"lease", "stream"}
    if kind not in ("renew", "history"):
        key = data.get("request_id")
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key):
            raise ValueError
        fields.add("request_id")
    if receipt and kind == "message":
        fields.add("text_sha256")
        if "files" in data:
            chief_uploads.upload_size(data["files"])
            fields.update(("files", "sha256"))
        if data.keys() != fields or any(not isinstance(data[k], str) or not re.fullmatch("[0-9a-f]{64}", data[k])
                                        for k in fields if k.endswith("sha256")):
            raise ValueError
        return {}
    if "type" in data or ("files" in data) != (payload is not None):
        raise ValueError
    item = {"type": kind, **{k: v for k, v in data.items() if k not in fields}}
    if not chief_devices.valid_command(item):
        raise ValueError
    return item


async def _connect(home: Path, start: bool):
    sock = socket.socket(socket.AF_UNIX)
    try:
        sock.settimeout(3)
        if not await run_in_threadpool(wire.connect, home, sock, start):
            raise WriteRefused(409, "stream_changed")
        sock.setblocking(False)
        return await asyncio.open_unix_connection(sock=sock, limit=wire.FRAME_LIMIT)
    except BaseException:
        sock.close()
        raise


class Chat:
    def __init__(self, store: ClientStore, digest: bytes, project: str, *, mac: bool = False, phone: bool = False):
        self.started = time.monotonic()
        self.store, self.digest, self.project = store, digest, project
        self.mac = mac
        self.phone = phone

    async def authorize(self):
        self.device, self.grant = await asyncio.to_thread(self.store.chat, self.digest)
        self.home, self.cfg = await run_in_threadpool(_project, self.project)

    async def check(self):
        await asyncio.to_thread(self.store.chat, self.digest, self.grant)

    def public(self, frame: dict) -> dict:
        kind = frame["type"]
        result = {"type": kind}
        for key in (*FIELDS[kind], "seq"):
            if key in frame:
                value = frame[key]
                if not isinstance(value, (str, bool, int, type(None))):
                    raise ValueError
                result[key] = value
        result = inspection.client_public(result, self.cfg)
        if not self.mac:
            for key in ("text", "reason", "tool"):
                if key in result:
                    result[key] = LOCAL_PATH.sub("[local path]", result[key])
        return result

    def status(self) -> dict:
        started = time.monotonic()
        reply = wire.query(self.home, "client_status", timeout=3)
        if reply is not None:
            if reply.get("type") != "status":
                raise WriteRefused(503, "host_unavailable")
            if reply["running"]:
                return self.public(reply)
        end = wire.stopped_status(self.home)
        chief_timing.sample(self.home, "stopped_status", started, service_start=self.started)
        response = {"type": "status", "running": False}
        if wire.is_uuid(end.get("stream")) and wire.is_uuid(end.get("session")):
            response.update(stream=end["stream"], session=end["session"])
            if "deliberate_stop" in end:
                response["deliberate_stop"] = end["deliberate_stop"]
            if end.get("reason") == "upgrade":
                response["reason"] = "upgrade"
            elif end.get("reason") == "failed":
                response["reason"] = "failed"
                response["text"] = self.public({"type": "error", "text": end.get("text", "Chief stopped.")})["text"]
            if end.get("restarting"):
                response["restarting"] = True
        return response

    async def attach(self, data: dict):
        if not chief_devices.valid_open(data):
            raise WriteRefused(400, "invalid_request")
        start = data["mode"] in ("start", "resume")
        if data["mode"] == "auto_resume":
            start = wire.can_resume(self.home, data["stream"], data["session"])
        try:
            reader, writer = await _connect(self.home, start)
        except (OSError, subprocess.SubprocessError):
            raise WriteRefused(503, "host_unavailable") from None
        try:
            # Kickstart may have waited for launchd. Recheck before taking control.
            await self.check()
            writer.write(wire.encode({"type": "client_attach", "grant": self.grant, "open": data}))
            hello = wire.decode(await asyncio.wait_for(reader.readline(), 5))
            if hello.get("outcome") == "occupied":
                raise WriteRefused(409, "occupied")
            if hello.get("type") == "error":
                raise WriteRefused(409, "invalid_cursor")
            if hello.get("type") == "absent" or hello.get("outcome") == "stream_changed":
                raise WriteRefused(409, "stream_changed")
            if (hello.get("type") != "attached" or hello.get("protocol") != wire.PROTOCOL
                    or not wire.is_uuid(hello.get("lease")) or not wire.is_uuid(hello.get("stream"))):
                raise WriteRefused(503, "host_unavailable")
            await self.check()
            return self.events(hello, reader, writer)
        except BaseException:
            writer.close()
            raise

    async def events(self, frame, reader, writer):
        # Backpressure ends at this one socket. No queue or registry lock across network writes.
        checked = touched = time.monotonic()
        try:
            while True:
                now = time.monotonic()
                if now - checked >= 1:
                    await self.check()
                    checked = now
                    if now - touched >= 60:
                        await asyncio.to_thread(self.store.authorize, self.digest)
                        touched = now
                if frame:
                    yield {"event": frame["type"], "data": json.dumps(self.public(frame), ensure_ascii=False)}
                    if frame["type"] in ("ended", "taken_over"):
                        return
                    frame = None
                    await asyncio.sleep(0)  # Both socket reads and HTTP sends can complete synchronously.
                try:
                    async with asyncio.timeout(max(.01, checked + 1 - time.monotonic())):
                        line = await reader.readline()
                except TimeoutError:
                    continue
                if not line or not (frame := wire.decode(line)):
                    return
        except Exception:
            return  # The saved cursor is still valid. Never send raw socket or parser errors.
        finally:
            writer.close()

    async def exchange(self, frame: dict, payload: bytearray | None = None) -> dict:
        reader, writer = await _connect(self.home, False)
        with closing(writer):
            async with asyncio.timeout(15):
                writer.write(wire.encode(frame))
                if payload:
                    for offset in range(0, len(payload), 65536):
                        writer.write(memoryview(payload)[offset:offset + 65536])
                        await writer.drain()
                return wire.decode(await reader.readline())

    async def command(self, kind: str, data: dict, payload: bytearray | None, *, replay_only: bool = False,
                      deliver_by: int | None = None) -> dict:
        # Mac receipts have no lease, message text or file bytes. Even a service
        # that ignores the replay header cannot execute one as a command.
        receipt = self.mac and replay_only and "lease" not in data and payload is None
        try:
            if "passive" in data and not self.mac:
                raise ValueError
            item = _command(kind, data, payload, receipt=receipt)
        except (ValueError, RecursionError):
            raise WriteRefused(400, "invalid_request") from None
        frame = {"type": "client_command", "stream": data["stream"], "grant": self.grant,
                 "lease": data.get("lease"), "key": None, "request": item}
        if self.phone and kind == "message":
            frame["phone"] = True  # Server-derived origin, never a field from the message.
        if kind in ("renew", "history"):
            await self.check()
            with client_timing.measure("sm"):
                reply = await self.exchange(frame)
            if kind == "history" and reply.get("type") == "history":
                return {"before": reply["before"], "next_before": reply["next_before"],
                        "frames": [self.public(f) for f in reply["frames"] if f["type"] in ("text", "user", "tool")]}
            if reply.get("outcome") == "renewed":
                return {"renewed": True}
            if reply.get("outcome") == "invalid_cursor":
                raise WriteRefused(409, "invalid_cursor")
            raise WriteRefused(409, "lease_lost")

        # The attachment can change across retries. The device, target stream,
        # request, ordered file metadata and exact bytes cannot.
        fingerprint = {k: v for k, v in data.items() if k != "lease"}
        if self.mac and kind == "message" and not receipt:
            fingerprint["text_sha256"] = hashlib.sha256(fingerprint.pop("text").encode()).hexdigest()
        if payload is not None:
            fingerprint["sha256"] = await asyncio.to_thread(lambda: hashlib.sha256(payload).hexdigest())
        req = WriteRequest.create(self.device, self.project, "chat." + kind, fingerprint)
        prior = await asyncio.to_thread(self.store.request, self.digest, req, admit=True, chat_grant=self.grant)
        outcome = prior["outcome"] if prior else None
        # Check after upload and lock waits. A deadline only limits a new
        # admission. A duplicate must still recover the original outcome.
        if not prior and (replay_only or deliver_by is not None and time.time_ns() // 1_000_000 >= deliver_by):
            outcome = "request_not_received" if replay_only else "delivery_expired"
            await asyncio.to_thread(self.store.record_chat, req, outcome)
        if not outcome:
            frame["key"] = req.key.hex()
            if prior:
                # Possibly crashed after the SDK accepted input. Only ask for a receipt.
                frame = {"type": "client_receipt", "stream": data["stream"], "key": frame["key"]}
                payload = None
            try:
                with client_timing.measure("sm"):
                    reply = await self.exchange(frame, payload)
                outcome = reply.get("outcome")
                if outcome in REPLIES:
                    await asyncio.to_thread(self.store.record_chat, req, outcome)
            except Exception:
                outcome = UNKNOWN
        if outcome in ("request_not_received", "delivery_expired"):
            raise WriteRefused(409, outcome)
        if outcome != "delivered":
            raise WriteRefused(409, outcome if outcome in REPLIES else UNKNOWN)
        return {"delivered": True}
