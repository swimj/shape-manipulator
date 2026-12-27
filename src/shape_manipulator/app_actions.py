"""Map confirmed app actions to the same restricted set of core calls over SSH and HTTP."""

from typing import Any

from .chief_events import APP_ACTION_BY_EVENT
from .core import Caller

CALLER = Caller("chief", "human:app")
PACKET_ACTIONS = (*APP_ACTION_BY_EVENT.values(), "run-next", "urgent", "not-urgent")


def decision(packet: str, action: str, seen_through: int | None, note: str | None = None,
             other: str | None = None, revision: str | None = None) -> tuple[str, dict]:
    kwargs: dict[str, Any] = {"id": packet, "seen_through": seen_through}
    if note is not None and action not in ("no-go", "defer", "dismiss"):
        raise ValueError("--note is available for no-go, defer and dismiss")
    if other is not None and action != "before":
        raise ValueError("only before takes a target packet")
    if action == "land":
        if not revision:
            raise ValueError("Confirm a landing preview first")
        return "pr_land", {**kwargs, "revision": revision}
    if revision is not None:
        raise ValueError("Only land takes a revision")
    if action == "cancel-landing":
        return "pr_land_cancel", kwargs
    if action == "before":
        if other is None:
            raise ValueError("before requires a target packet handle or id")
        return "packet_prioritize", {**kwargs, "before": other}
    # Snapshot v1 calls the Mac's Run next button "urgent" on the wire.
    # Both SSH and HTTPS (including offline delivery) carry the snapshot sequence.
    if action == "run-next" or (action == "urgent" and seen_through is not None):
        return "packet_prioritize", {**kwargs, "run_next": True}
    if action in ("urgent", "not-urgent"):
        return "packet_prioritize", {**kwargs, "urgent": action == "urgent"}
    if action == "rebase":
        return "pr_rebase", kwargs
    if action == "dismiss":
        return "packet_dismiss", {**kwargs, "note": note}
    if action not in PACKET_ACTIONS:
        raise ValueError("Unknown packet action")
    return "packet_decide", {**kwargs, "decision": action, "note": note}


def review(handin: str, action: str, value: str) -> tuple[str, dict]:
    if action == "accept":
        return "handin_accept", {"id": handin, "text": value or None}
    if action == "dismiss":
        return "handin_dismiss", {"id": handin, "reason": value if value.strip() else ""}
    raise ValueError("Unknown hand-in action")
