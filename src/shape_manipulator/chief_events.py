"""Live chief notices. A nonblocking pipe wakes the server after a relevant SQLite commit."""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
from collections import defaultdict, deque
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING

from .ids import is_handle

if TYPE_CHECKING:
    from .store import Event, Store


PACKET_NOTICE_LABELS = {
    "packet_merged": "Packet merged",
    "run_blocked": "Hand-off blocked on a question",
}
FEEDBACK_ADDRESSED = "PR feedback addressed"
SERVICE_OUTCOMES = {
    "service_deploy_succeeded": "deployed",
    "service_deploy_failed": "deploy failed",
    "service_restarted": "restarted",
    "service_restart_failed": "restart failed",
    "service_rolled_back": "rolled back",
    "service_rollback_failed": "rollback failed",
}


def _feedback_notice(payload: dict) -> str | None:
    reason = payload.get("reason")
    if isinstance(reason, str) and reason:
        return "PR feedback needs you"
    result = payload.get("result")
    if reason in (None, "") and isinstance(result, str) and result:
        return FEEDBACK_ADDRESSED
    return None


def wakes_chief(kind: str, payload: dict) -> bool:
    if kind == "pr_feedback_finished":
        return _feedback_notice(payload) is not None
    return (kind in SERVICE_OUTCOMES or kind in ("packet_merged", "run_blocked", "sync_due")
            or (kind == "research_finished" and payload.get("state") == "answered")
            or (kind == "run_recorded" and payload.get("role") == "shaper"))


def pulse(path: Path) -> None:
    # ENOENT/ENXIO: no listener. EAGAIN: the pipe already contains a wake.
    # Never wait for a reader, write a payload, or create anything on the producer path.
    with suppress(OSError):
        fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            if stat.S_ISFIFO(os.fstat(fd).st_mode):
                os.write(fd, b"*")
        finally:
            os.close(fd)


def _service_outcome(event: Event) -> str:
    payload = event.payload
    target = payload.get("commit") or payload.get("release")
    sha = ""
    if isinstance(target, str) and re.fullmatch(r"[0-9a-fA-F]{4,64}(?:-[0-9]+)?", target):
        sha = target.split("-")[0][:7]
    label = SERVICE_OUTCOMES[event.kind]
    if event.kind == "service_rolled_back" and not target:
        prefix = "automatic " if payload.get("automatic") else ""
        return f"{prefix}rollback stopped the app (no prior release)"
    if payload.get("automatic"):
        label = ("automatic " if event.kind == "service_rollback_failed" else "automatically ") + label
    if event.kind.endswith("_failed"):
        step = payload.get("step")
        if isinstance(step, str) and re.fullmatch(r"[a-z_]{1,24}(?:\[[0-9]+\])?", step):
            label += f" at {step}"
        return f"{label} ({sha})" if sha else label
    if event.kind == "service_rolled_back":
        return f"{label} to {sha}" if sha else label
    return f"{label}: {sha}, healthy" if sha else f"{label}, healthy"


def _service_notices(store: Store, after: int, through: int) -> list[str]:
    events = deque(store.events(after=after, through=through, kinds=list(SERVICE_OUTCOMES)))
    messages = []
    while events:
        event = events.popleft()
        message = f"sm event. Service {_service_outcome(event)}."
        if event.kind.endswith("_failed"):
            # Service._failed commits the failure and its recovery in consecutive rows.
            if events and events[0].seq == event.seq + 1 and events[0].payload.get("automatic"):
                message += f" {_service_outcome(events.popleft()).capitalize()}."
            message += " See service_status."
        messages.append(message)
    return messages


def notices(store: Store, after: int, through: int) -> list[str]:
    rows = store.query("""
        SELECT e.kind, e.actor, p.handle, p.execution, e.subject,
               CASE WHEN e.kind='pr_feedback_finished' THEN e.payload END AS feedback
        FROM events e
        LEFT JOIN packets p ON p.id=e.subject
        WHERE e.seq>? AND e.seq<=? AND (
            e.kind IN ('packet_merged', 'sync_due') OR
            (e.kind='run_blocked' AND (p.execution='handoff' OR
             (p.execution='attached' AND json_extract(e.payload,'$.stop_reason')='plan_ready'))) OR
            (e.kind='pr_feedback_finished' AND p.execution='handoff' AND p.joined=0) OR
            (e.kind='research_finished' AND json_extract(e.payload,'$.state')='answered') OR
            (e.kind='run_recorded' AND json_extract(e.payload,'$.role')='shaper'))
        ORDER BY e.seq""", (after, through))
    groups = defaultdict(list)
    messages = _service_notices(store, after, through)
    for row in rows:
        kind = row["kind"]
        if kind == "sync_due":
            messages.append("sm event. Sync due.")
        elif kind == "run_recorded":
            pending = store.query("""
                SELECT DISTINCT p.handle FROM packets p JOIN events e ON e.subject=p.id
                WHERE p.state IN ('proposed','discuss') AND e.actor=?
                AND e.kind IN ('packet_proposed','packet_reproposed_after_go','packet_flagged')
                ORDER BY p.created_seq""", (row["actor"],))
            groups["Awaiting decision"].extend(p[0] for p in pending if is_handle(p[0]))
        elif kind == "research_finished":
            if re.fullmatch(r"q-[1-9][0-9]{0,18}", row["subject"]):
                groups["Research answered"].append(row["subject"])
        elif row["handle"] and is_handle(row["handle"]):
            if kind == "pr_feedback_finished":
                label = _feedback_notice(json.loads(row["feedback"]))
            elif kind == "run_blocked" and row["execution"] == "attached":
                label = "Attached plan ready for you"
            else:
                label = PACKET_NOTICE_LABELS[kind]
            if label:
                groups[label].append(row["handle"])

    merged = set(groups.get("Packet merged", ()))
    for label, ids in groups.items():
        if label == FEEDBACK_ADDRESSED:
            ids = [handle for handle in ids if handle not in merged]
        handles = list(dict.fromkeys(ids))
        if handles:
            extra = f" and {len(handles) - 8} more (see status)" if len(handles) > 8 else ""
            messages.append(f"sm event. {label}: {', '.join(handles[:8])}{extra}.")
    return messages


class ChiefEvents:
    def __init__(self, store: Store):
        self.store = store
        self.waiters: set[asyncio.Event] = set()

    @contextmanager
    def listening(self):
        # One pipe per store, shared by every connected chief. Empty pipes carry
        # no history. A leftover FIFO after a crash is safe to open again.
        loop = asyncio.get_running_loop()
        if not self.waiters:
            path = self.store.chief_wake_pipe
            assert path is not None
            with suppress(FileExistsError):
                os.mkfifo(path, 0o600)
            fd = os.open(path, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW)
            try:
                info = os.fstat(fd)
                if not stat.S_ISFIFO(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise PermissionError("expected a private chief wake FIFO")
                loop.add_reader(fd, self._wake, fd)
            except BaseException:
                os.close(fd)
                raise
            self.fd = fd
        waiter = asyncio.Event()
        self.waiters.add(waiter)
        try:
            yield waiter
        finally:
            self.waiters.remove(waiter)
            if not self.waiters:
                loop.remove_reader(self.fd)
                os.close(self.fd)

    def _wake(self, fd: int) -> None:
        os.read(fd, 65536)
        for waiter in self.waiters:
            waiter.set()

    async def stream(self):
        with self.listening() as changed:
            after = await asyncio.to_thread(self.store.max_seq)
            # Flush headers and establish the live boundary, even on an idle instance.
            yield {"comment": "sm chief connected"}
            while True:
                await changed.wait()
                await asyncio.sleep(0.25)  # collect nearby commits into the same read
                changed.clear()
                through = await asyncio.to_thread(self.store.max_seq)
                for message in await asyncio.to_thread(notices, self.store, after, through):
                    yield {"event": "message", "data": json.dumps({
                        "jsonrpc": "2.0", "method": "notifications/claude/channel",
                        "params": {"content": message},
                    })}
                after = through
