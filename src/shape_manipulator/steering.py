"""Packet guidance and turn-bound input. Only the dispatcher holding the turn sends it."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from sqlite3 import Row
from typing import TYPE_CHECKING, Any

from .activity import RunActivity
from .projector import OPEN_PACKET
from .store import Store

if TYPE_CHECKING:
    from .codex_app import AppServer

# The request sequence identifies the author, including for steers already in the log.
STEERS_WITH_ACTOR = "(SELECT s.*, e.actor FROM run_steers s JOIN events e ON e.seq=s.seq)"
RECENT_STEERS = f"""SELECT s.seq, s.packet_id, p.handle, s.run_id, s.actor, s.message, s.status, s.reason
                    FROM {STEERS_WITH_ACTOR} s JOIN packets p ON p.id=s.packet_id
                    WHERE {OPEN_PACKET}
                    ORDER BY s.updated_seq DESC LIMIT 20"""

# One public vocabulary for packet reads, including steers from older logs.
GUIDANCE = f"""(
    SELECT g.seq, g.packet_id, e.actor, g.message, 'kickoff' AS delivery,
           CASE g.status WHEN 'committed' THEN 'sending' ELSE g.status END AS status, g.reason
    FROM kickoff_guidance g JOIN events e ON e.seq=g.seq
    UNION ALL
    SELECT seq, packet_id, actor, message, 'steer',
           CASE status WHEN 'pending' THEN 'waiting' WHEN 'delivered' THEN 'steered'
                       WHEN 'undeliverable' THEN 'undelivered' ELSE status END, reason
    FROM {STEERS_WITH_ACTOR}
)"""

PACKET_GUIDANCE = f"SELECT seq,actor,message,delivery,status,reason FROM {GUIDANCE} WHERE packet_id=? ORDER BY seq"


def client_message_id(steer: Row) -> str:
    return f"{steer['run_id']}-steer-{steer['seq']}"


@dataclass(frozen=True)
class Kickoff:
    """One receipt covers all guidance frozen into this run's first message."""
    store: Store
    packet_id: str
    run_id: str
    actor: str
    task: str = ""  # Recovery only needs the receipt identity.

    @property
    def client_id(self) -> str:
        return f"{self.run_id}-kickoff"

    def record(self, status: str, reason: str = "") -> None:
        self.store.append("kickoff_guidance_status", actor=self.actor, subject=self.packet_id,
                          payload={"run_id": self.run_id, "status": status, "reason": reason})

    def reconcile(self, turns: list[dict]) -> None:
        # A joined thread can have other turns. Only a positive receipt proves
        # the kickoff arrived when we lost the response to turn/start.
        if any(item.get("type") == "userMessage" and item.get("clientId") == self.client_id
               for turn in turns if turn.get("itemsView") == "full" for item in turn["items"]):
            self.record("kickoff")


@dataclass
class Steering:
    store: Store
    packet_id: str
    run_id: str
    actor: str
    runs_dir: Path
    continuation: bool = False
    interrupted: bool = field(default=False, init=False)
    awaiting_ack: dict[int, Row] = field(default_factory=dict, init=False)

    def _event(self, kind: str, steer: Row | None = None, **payload) -> None:
        actor = self.actor
        if steer is not None:
            actor = steer["actor"]
            payload.update(steer_seq=steer["seq"], dispatcher=self.actor)
        self.store.append(kind, actor=actor, subject=self.packet_id,
                          payload={"run_id": self.run_id, **payload})

    def open(self, turn_id: str) -> None:
        self._event("run_steering_opened", turn_id=turn_id)

    def _log(self, steer: Row, status: str, reason: str = "") -> None:
        log_path = self.runs_dir / f"{self.run_id}.log"
        try:
            with log_path.open("a") as log:
                activity = RunActivity(log, log_path.with_suffix(".activity.jsonl"), self.runs_dir)
                detail = f" ({reason})" if reason else ""
                kind = "chief_steer" if steer["actor"] == "human:chief" else "steer"
                activity.record(kind, f"{status}{detail}: {steer['message']}")
        except OSError as exc:
            # A missing transcript during recovery must not roll back the delivery record.
            logging.getLogger(__name__).warning("Could not log steer for %s: %s", self.run_id, exc)

    def result(self, steer: Row, status: str, reason: str = "") -> None:
        self._event("run_steer_result", steer, status=status, reason=reason)
        self._log(steer, status, reason)

    def poll(self, turn_id: str, server: AppServer) -> None:
        if not self.interrupted:
            owner = self.store.query_one(
                "SELECT thread_id FROM packets WHERE id=? AND run_id=? AND joined=1 AND (? OR stop_reason='check_in')",
                (self.packet_id, self.run_id, self.continuation))
            if owner:
                # Only interrupt our own live turn. Keep Codex's writer through turn/completed.
                server.start_request("turn/interrupt", {"threadId": owner[0], "turnId": turn_id})
                self.interrupted = True
                return
        pending = self.store.query("SELECT seq FROM run_steers WHERE run_id=? AND turn_id=? AND status='pending'"
                                   " ORDER BY seq", (self.run_id, turn_id))
        for (seq,) in pending:
            # Race edits and withdrawals under the same write lock. Commit the exact
            # attempt before touching the pipe so recovery can check its receipt.
            with self.store.transaction():
                steer = self.store.query_one(f"SELECT * FROM {STEERS_WITH_ACTOR} WHERE seq=? AND packet_id=?"
                                             " AND run_id=? AND turn_id=? AND status='pending'",
                                             (seq, self.packet_id, self.run_id, turn_id))
                if not steer:
                    continue
                self._event("run_steer_sending", steer)
            self._log(steer, "queued")
            # Serialize the write with a human join. Wait for the acknowledgement outside the transaction.
            with self.store.transaction():
                owner = self.store.query_one("SELECT 1 FROM packets WHERE id=? AND run_id=? AND steer_turn_id=?"
                                             " AND state='running' AND joined=0",
                                             (self.packet_id, self.run_id, turn_id))
                if not owner:
                    self.result(steer, "undeliverable", "the dispatcher no longer owns this hand-off")
                    continue
                request_id = server.start_request("turn/steer", {
                    "threadId": steer["thread_id"], "expectedTurnId": turn_id,
                    "clientUserMessageId": client_message_id(steer),
                    "input": [{"type": "text", "text": steer["message"]}],
                })
            self.awaiting_ack[request_id] = steer

    def acknowledge(self, response: dict[str, Any]) -> None:
        steer = self.awaiting_ack.pop(response.get("id"), None)
        if steer is None:
            return
        if "error" in response:
            self.result(steer, "undeliverable", str(response["error"].get("message") or response["error"]))
        elif (response.get("result") or {}).get("turnId") == steer["turn_id"]:
            self.result(steer, "delivered")
        else:
            self.result(steer, "unconfirmed", "unexpected turn in app-server acknowledgement")

    def reconcile(self, steer: Row, turn: dict[str, Any]) -> None:
        if turn.get("itemsView") != "full":
            return
        if any(i.get("type") == "userMessage" and i.get("clientId") == client_message_id(steer) for i in turn["items"]):
            self.result(steer, "delivered")
        elif turn["status"] in ("completed", "interrupted", "failed"):
            self.result(steer, "undeliverable", "the finished turn has no receipt for this steer")

    def close(self, reason: str) -> None:
        # Close intake and settle every outstanding request in one transaction.
        with self.store.transaction():
            self._event("run_steering_closed")
            for steer in self.store.query(f"SELECT * FROM {STEERS_WITH_ACTOR} WHERE run_id=? AND status IN ('pending','sending')"
                                          " ORDER BY seq", (self.run_id,)):
                if steer["status"] == "pending":
                    self._log(steer, "queued")
                    self.result(steer, "undeliverable", reason)
                else:
                    self.result(steer, "unconfirmed", "connection ended before delivery was confirmed")
