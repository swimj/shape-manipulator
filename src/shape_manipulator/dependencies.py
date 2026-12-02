"""Resolve a packet's dispatch target and describe open PR stacks from the packet index."""

# Read the parent's recorded kickoff policy. A PR without a recorded policy is human-reviewed.
STACKABLE = """parent.state = 'pr_open' AND parent.merge_policy IS NOT 'auto'
    AND coalesce(parent.pr_state, 'OPEN') = 'OPEN' AND parent.branch IS NOT NULL"""
STOPPED_PARENT = "parent.state IN ('failed', 'rejected', 'abandoned', 'dismissed')"
BEFORE_START = "p.state IN ('approved', 'queued', 'proposed', 'discuss')"
PACKETS_WITH_PARENT = f"""(
    SELECT p.*,
        CASE WHEN {STACKABLE} THEN parent.branch END AS parent_pr_branch,
        CASE WHEN {BEFORE_START} AND parent.state != 'merged' AND NOT ({STACKABLE})
             THEN parent.handle END AS waiting_on,
        CASE WHEN {BEFORE_START} AND {STOPPED_PARENT}
             THEN parent.state END AS dependency_issue
    FROM packets p LEFT JOIN packets parent ON parent.id = p.builds_on
)"""


def pr_stacks(packets: list[dict]) -> list[dict]:
    """Group connected open PRs, keeping siblings on separate paths in the label."""
    opened = {p["id"]: p for p in packets if p["state"] in ("pr_open", "merge_blocked")
              and p.get("pr_state") in (None, "OPEN")}
    children: dict[str, list[str]] = {}
    for pid, packet in opened.items():
        parent = packet.get("builds_on")
        if parent in opened:
            children.setdefault(parent, []).append(pid)

    stacks = []
    for root in children:
        if opened[root].get("builds_on") in opened:
            continue
        members, paths = [], []
        pending = [(root, opened[root]["handle"])]
        while pending:
            pid, path = pending.pop()
            members.append(pid)
            if pid not in children:
                paths.append(path)
            for child in reversed(children.get(pid, [])):
                pending.append((child, f"{path} → {opened[child]['handle']}"))
        stacks.append({"label": " · ".join(paths), "packet_ids": members})
    return stacks
