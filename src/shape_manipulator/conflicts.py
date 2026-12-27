"""Shared admission for rebase turns and automatic check fixes."""

LIMIT = 3


def rebase_stage(packet: dict) -> str | None:
    job = packet.get("restack_job") or {}
    if (not job.get("kind") and not packet.get("joined") and not packet.get("restack_attention")
            and packet["state"] in ("pr_open", "merge_blocked") and job.get("stage") != "manual"):
        return job.get("stage")
    return None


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


def queued_note(query, packet_id: str, branch: str | None, problem: str | None = None) -> str:
    ready = slots(query)
    status = (f"conflict limit reached ({LIMIT} at once)" if len(ready) == LIMIT and packet_id not in ready
              else "agent about to start")
    target = f" onto {branch}" if branch else ""
    if problem and problem != "Git conflict":
        return f"Rebase{target} · {problem.split(' · ')[0]} · {status}"
    return f"Restack conflict{target} · {status}"


def restack_note(query, packet: dict) -> str | None:
    # A queued job's place can change without an event on this packet.
    job = packet.get("restack_job") or {}
    if (job.get("stage") in ("conflict", "agent") and job.get("kind") not in ("feedback", "check_fix")
            and not packet["restack_attention"]):
        if packet["state"] not in ("pr_open", "merge_blocked"):
            return None
        if packet["joined"]:
            return "Rebase paused because you joined this packet. Continue manually in the thread."
        if job["stage"] == "conflict":
            return queued_note(query, packet["id"], job.get("base_branch"), job.get("problem"))
    return packet.get("restack_note")
