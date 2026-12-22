"""Shared admission for rebase conflicts and automatic check fixes."""

LIMIT = 3


def slots(query) -> list[str]:
    """Reserve space for saved claims before admitting more work.

    Apply the limit before excluding local workers. A disconnected turn or
    surviving Codex process still owns its slot until the job leaves agent.
    Keep the order of existing claims stable even as they record progress.
    """
    return [row[0] for row in query("""
        SELECT id FROM packets
        WHERE state IN ('pr_open','merge_blocked') AND execution='handoff' AND joined=0
          AND json_extract(restack_job,'$.kind') IS NOT 'feedback'
          AND (json_extract(restack_job,'$.stage') IN ('agent','conflict')
               OR (json_extract(restack_job,'$.kind')='check_fix' AND json_extract(restack_job,'$.stage')='queued'))
        ORDER BY json_extract(restack_job,'$.stage') = 'agent' DESC,
                 json_extract(restack_job,'$.stage') = 'conflict' DESC,
                 CASE WHEN json_extract(restack_job,'$.stage') = 'agent' THEN created_seq ELSE updated_seq END
        LIMIT ?
    """, (LIMIT,))]


def queued_note(query, packet_id: str, branch: str | None) -> str:
    ready = slots(query)
    status = (f"conflict limit reached ({LIMIT} at once)" if len(ready) == LIMIT and packet_id not in ready
              else "agent about to start")
    target = f" onto {branch}" if branch else ""
    return f"Restack conflict{target} · {status}"


def restack_note(query, packet: dict) -> str | None:
    # A queued job's place can change without an event on this packet.
    job = packet.get("restack_job") or {}
    if (job.get("stage") in ("conflict", "agent") and job.get("kind") not in ("feedback", "check_fix")
            and not packet["restack_attention"]):
        if packet["state"] not in ("pr_open", "merge_blocked"):
            return None
        if packet["joined"]:
            return "Restack conflict · you joined this packet"
        if job["stage"] == "conflict":
            return queued_note(query, packet["id"], job.get("base_branch"))
    return packet.get("restack_note")
