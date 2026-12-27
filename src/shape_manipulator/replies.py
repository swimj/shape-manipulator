"""Read-only presentation of the answer to a packet's current stop."""

import sqlite3

LABELS = {"passing": "Answered · being passed on", "lane": "Answered · waiting for lane",
          "urgent": "Answered · ready to resume"}
ISSUES = {
    "failed": "The shaper run failed before acting on your answer.",
    "skipped": "The shaper finished without acting on your answer.",
}

# A pass can exit after a newer answer arrived. Match its initial context, not
# its exit sequence or a later reread. Pending reads survive a failed pass.
# Completed reads can be pruned, but the shaper cursor still covers them.
_COVERING_RUN = """
    SELECT CASE WHEN r.exit_code != 0 THEN 'failed' ELSE 'skipped' END
    FROM runs r WHERE r.role='shaper' AND r.recorded_seq > t.updated_seq
      AND (SELECT min(i.through_seq) FROM shaper_intake_reads i
           WHERE i.actor='shaper:' || r.run_id) >= t.updated_seq
    ORDER BY r.recorded_seq DESC LIMIT 1
"""


def stage_sql(reader: sqlite3.Connection | None = None) -> str:
    """For packets aliased as p, on indexes with stop links (version 7+)."""
    # Intake reads live outside the projection. Older databases with the
    # same index version can differ until a writer opens them.
    run = _COVERING_RUN
    if reader is not None and not reader.execute(
        "SELECT 1 FROM sqlite_master WHERE name='shaper_intake_reads'"
    ).fetchone():
        run = "SELECT NULL"
    return f"""CASE
        WHEN p.state != 'blocked' OR p.execution != 'handoff' THEN ''
        WHEN EXISTS (SELECT 1 FROM packet_amendments a
                     WHERE a.blocked_seq=p.blocked_seq AND a.packet_id=p.id)
            THEN CASE WHEN p.urgent THEN 'urgent' ELSE 'lane' END
        WHEN p.reply_deferred IS NOT NULL THEN 'deferred'
        ELSE coalesce((
            SELECT coalesce(({run}),
                CASE WHEN (SELECT last_seq FROM cursors WHERE role='shaper') >= t.updated_seq
                     THEN 'skipped' ELSE 'passing' END)
            FROM tensions t WHERE t.blocked_seq=p.blocked_seq AND t.packet_id=p.id AND t.state='resolved'
        ), '') END"""


def queued_sql(reader: sqlite3.Connection) -> str:
    return f"({stage_sql(reader)}) IN {tuple(LABELS)}"


def issue(packet: dict) -> str | None:
    if packet["reply_stage"] == "deferred":
        return packet["reply_deferred"]
    return ISSUES.get(packet["reply_stage"])
