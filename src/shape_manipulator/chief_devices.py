"""Device extensions on the private Chief socket. The host still has exactly one writer."""

from __future__ import annotations

import asyncio
import math
import re
from typing import TYPE_CHECKING
from uuid import uuid4

from . import chief_attach as wire, chief_uploads

if TYPE_CHECKING:
    from .chief_session import Session

LEASE_SECONDS = 60
MESSAGE_LIMIT = wire.FRAME_LIMIT - 4096
UNKNOWN = "delivery_unknown"


def valid_open(data: dict) -> bool:
    mode = data.get("mode")
    if mode == "start":
        return data.keys() == {"mode"}
    if not wire.is_uuid(data.get("stream")):
        return False
    if mode in ("resume", "auto_resume"):
        return data.keys() == {"mode", "stream", "session"} and wire.is_uuid(data["session"])
    after = data.get("after", 0)
    return (mode in ("follow", "takeover", "reconnect") and data.keys() <= {"mode", "stream", "after"}
            and type(after) is int and 0 <= after < 2**63)


def valid_command(item: dict) -> bool:
    if item == {"type": "renew"}:
        return True
    if item.get("type") == "history" and item.get("passive") is True:
        item = {k: v for k, v in item.items() if k != "passive"}
    if item.get("type") == "message":
        if "attachments" in item or len(wire.encode(item)) > MESSAGE_LIMIT:
            return False  # Only the host chooses file references for device uploads.
        if "files" in item:
            chief_uploads.upload_size(item["files"])  # Raises for bad names, counts or sizes.
            return item.keys() == {"type", "text", "files"} and isinstance(item["text"], str)
    return wire.valid_request(item, history_end=2**63 - 1)


def _key(value) -> bool:
    return isinstance(value, str) and bool(re.fullmatch("[0-9a-f]{64}", value))


class Devices:
    """Lease and delivery state live with the stream, independent of service restarts."""

    def __init__(self, host: Session):
        self.host = host
        self.grant = self.lease = None
        self.active_until = 0
        self.receipts: dict[str, str] = {}

    def activity(self):
        self.active_until = self.host.loop.time() + LEASE_SECONDS

    def remaining(self) -> int:
        if not self.host.writer:
            return 0
        return max(0, math.ceil(self.active_until - self.host.loop.time()))

    def assign(self, grant: str | None, *, automatic: bool):
        # A transport retry rotates the lease but is not user activity. A
        # different grant never inherits the former owner's protection.
        if not automatic:
            self.activity()
        elif grant != self.grant:
            self.active_until = 0
        self.grant = grant
        self.lease = str(uuid4()) if grant else None

    def handshake(self, frame: dict) -> dict | None:
        """Translate to a protocol 3 attachment and check an observed launch under the host lock."""
        data = frame.get("open")
        if (frame.keys() != {"type", "grant", "open"} or not wire.is_uuid(frame["grant"])
                or not isinstance(data, dict) or not valid_open(data)):
            return None
        host = self.host
        mode, stream = data["mode"], data.get("stream")
        existing = mode not in ("start", "resume", "auto_resume")
        if mode == "auto_resume" and host.writer:
            return {"outcome": "occupied"}
        if (mode in ("resume", "auto_resume") and stream == host.continued_from
                and data["session"] == host.conversation_id):
            # The supervisor won between stopped discovery and this request.
            # Only a free, confirmed continuation can accept the old pair.
            if host.writer:
                return {"outcome": "occupied"}
        elif host.started.is_set() != existing:
            return None
        elif existing:
            if stream != host.stream:
                return None
            # Only a foreground follow can claim an inactive owner's lease.
            # Retrying a dropped connection never displaces another device.
            if (host.writer and self.grant != frame["grant"] and mode != "takeover"
                    and (mode == "reconnect" or self.remaining())):
                return {"outcome": "occupied"}
        elif mode in ("resume", "auto_resume"):
            end = wire.last_conversation(host.home)
            if mode == "auto_resume" and not wire.can_resume(host.home, stream, data["session"]):
                return None
            if end.get("stream") != stream or end.get("session") != data["session"]:
                return None
            if not wire.handover(end, stream, data["session"]):
                stream = None  # Explicit resume after Stop is a new stream, never an SSH continuation.
        return {"type": "attach", "protocol": wire.PROTOCOL, "existing": existing,
                "stream": stream, "resume": data.get("session"), "after": data.get("after", 0)}

    def owns(self, frame: dict) -> bool:
        host = self.host
        return (host.writer is not None and host.live and not host.stopped.is_set()
                and self.lease is not None and frame["lease"] == self.lease
                and frame["grant"] == self.grant and frame["stream"] == host.stream)

    async def command(self, frame: dict, reader: asyncio.StreamReader) -> dict:
        """Short independent connections keep send acknowledgements off the replay stream."""
        host = self.host
        key = frame.get("key")
        if frame["type"] == "client_receipt":
            if frame.keys() != {"type", "key", "stream"} or not _key(key):
                raise ValueError
            return {"outcome": self.receipts.get(key, UNKNOWN) if frame["stream"] == host.stream else UNKNOWN}
        phone = frame.pop("phone", False)
        item = frame.get("request")
        if (type(phone) is not bool or frame.keys() != {"type", "stream", "grant", "lease", "key", "request"}
                or not isinstance(item, dict) or not valid_command(item)):
            raise ValueError
        kind = item["type"]
        if not self.owns(frame):
            return {"outcome": "lease_lost"}
        if kind in ("history", "renew"):
            if key is not None:
                raise ValueError
            if not item.get("passive"):
                self.activity()
            if kind == "renew":
                return {"outcome": "renewed"}
            if not host.history or item["before"] > host.history.end:
                return {"outcome": "invalid_cursor"}
            page = await asyncio.to_thread(host.history.page, item["before"], host.chat.tokens)
            return page if self.owns(frame) else {"outcome": "lease_lost"}

        if not _key(key):
            raise ValueError
        upload = None
        if "files" in item:
            size = chief_uploads.upload_size(item["files"])
            upload = await asyncio.wait_for(reader.readexactly(size), 10)
            if not self.owns(frame):
                return {"outcome": "lease_lost"}

        # No yield between checking control, reserving this ID and setting busy,
        # stopping or answering a specific pending Future. Never retry an uncertain call.
        if key in self.receipts:
            return {"outcome": self.receipts[key]}
        self.receipts[key] = UNKNOWN
        self.activity()
        if kind == "stop":
            host.stop("Chief host stopped.", deliberate=True)
            result = "delivered"
        elif not host.client:
            result = "not_ready"
        else:
            try:
                result = await host.chat.request(host.client, item, echo_user=True, upload=upload, phone=phone)
            except Exception:
                host.stop("Claude failed to accept a request.")
                result = UNKNOWN
        self.receipts[key] = result
        return {"outcome": result}
