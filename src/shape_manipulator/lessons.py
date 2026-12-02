"""Weekly lesson review, approved artifacts and their links back to the trial."""

from __future__ import annotations

import json
import re
import subprocess
from contextlib import nullcontext
from importlib.resources import files
from pathlib import Path

from .ids import new_id
from .store import Store

SM = "integrate-into-sm"
PROJECT = "integrate-into-project"
OUTCOMES = (SM, PROJECT, "drop")

REVIEWABLE = """FROM interventions i WHERE i.state = 'active' AND NOT EXISTS (
    SELECT 1 FROM lesson_proposals p WHERE p.lesson_id = i.seq AND p.state IN ('pending','approved'))"""

PROPOSALS = """FROM lesson_proposals p JOIN interventions i ON i.seq = p.lesson_id"""

GUIDANCE = files("shape_manipulator") / "prompts"


def proposals(store: Store, issue_repo: str, *, drafts: bool = False) -> list[dict]:
    fields = ("p.seq AS proposal_id, p.lesson_id, p.outcome, p.rationale, p.state, p.error,"
              " CASE WHEN p.outcome = ? THEN coalesce(p.issue_repo, ?) END AS issue_repo")
    if drafts:
        fields += ", p.draft, p.issue_title"
    rows = store.query(f"SELECT {fields} {PROPOSALS} WHERE i.state = 'active'"
                       " AND (p.state = 'pending' OR (p.state = 'approved' AND p.outcome = ?))"
                       " ORDER BY p.seq", (SM, issue_repo, SM))
    return [dict(r) for r in rows]


def review_context(store: Store) -> dict:
    lessons = [dict(r) for r in store.query(
        f"SELECT i.seq AS id, i.packet_id, i.what_happened, i.why_premature {REVIEWABLE} ORDER BY i.seq")]
    for lesson in lessons:
        lesson["declines"] = [dict(r) for r in store.query(
            "SELECT seq AS proposal_id, outcome, rationale, draft, issue_title, decision_note FROM lesson_proposals"
            " WHERE lesson_id = ? AND state = 'declined' ORDER BY seq", (lesson["id"],))]
    return {"lessons": lessons, "through_seq": store.max_seq(),
            "guidance_files": sorted(p.name for p in GUIDANCE.iterdir() if p.name.endswith(".md"))}


def review_history(store: Store, after: int, through: int) -> dict:
    kinds = ["premature_delegation", "packet_go", "packet_no_go", "packet_discuss", "run_failed",
             "packet_abandoned", "packet_dismissed", "run_blocked", "packet_merged", "tension_resolved"]
    events = store.events(after=after, through=through, kinds=kinds, limit=26)
    entries = []
    for ev in events[:25]:
        payload = ev.payload
        if ev.kind == "packet_merged":
            completion = payload.get("completion")
            payload = {"summary": completion.get("summary") if isinstance(completion, dict) else None,
                       "pr_url": payload.get("pr_url")}
        entries.append({"seq": ev.seq, "kind": ev.kind, "subject": ev.subject, "payload": payload})
    return {"events": entries, "next_after": entries[-1]["seq"] if len(events) > 25 else None}


def close_merged_lessons(store: Store, packet_id: str, pr_url: str, actor: str) -> None:
    """Called inside harvest's packet_merged transaction. Only the approved item counts."""
    for row in store.query(f"SELECT i.seq, i.packet_id {PROPOSALS}"
                           " JOIN items item ON item.id = p.item_id"
                           " WHERE i.state = 'active' AND p.state = 'approved' AND p.outcome = ?"
                           " AND item.packet_id = ? ORDER BY i.seq", (PROJECT, packet_id)):
        store.append("lesson_integrated", subject=row["packet_id"], actor=actor,
                     payload={"lesson_id": row["seq"], "note": pr_url})


def _gh(args: list[str], lock_fd: int, body: str = "") -> str:
    # A surviving gh still owns the filing lock if the server exits during creation.
    result = subprocess.run(["gh", *args], input=body, capture_output=True, text=True, timeout=60, pass_fds=(lock_fd,))
    if result.returncode:
        raise ValueError(result.stderr.strip() or f"gh exited {result.returncode}")
    return result.stdout.strip()


def _issue(proposal: dict, repo: str, lock_fd: int, *, retry: bool) -> str:
    marker = f"<!-- sm lesson proposal {proposal['packet_id']} {proposal['seq']} -->"
    url = ""
    if retry:
        # List from the repository API (including closed issues) to recover a create
        # that succeeded remotely before its URL reached our log.
        query = f'.[] | select(.pull_request == null and ((.body // "") | contains({json.dumps(marker)}))) | .html_url'
        url = _gh(["api", "--paginate", f"repos/{repo}/issues?state=all&per_page=100", "--jq", query], lock_fd)
    if not url:
        url = _gh(["issue", "create", "--repo", repo, "--title", proposal["issue_title"], "--body-file", "-"], lock_fd,
                  f"{proposal['draft']}\n\n{marker}")
    if not re.fullmatch(rf"https://github\.com/{re.escape(repo)}/issues/[1-9][0-9]*", url, re.IGNORECASE):
        raise ValueError("gh did not return one issue URL for the approved repository")
    return url


def _record_decision(store: Store, p: dict, actor: str, decision: str, note: str | None, repo: str) -> None:
    """Record Justin's decision and any local artifact in the caller's transaction."""
    payload = {"proposal_id": p["seq"], "lesson_id": p["lesson_id"], "decision": decision, "note": note}
    if decision == "approve":
        if p["outcome"] == SM:
            if not isinstance(repo, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo, re.ASCII):
                raise ValueError("policy.lesson_issue_repo must be a GitHub owner/repo")
            payload["issue_repo"] = repo
        elif p["outcome"] == PROJECT:
            payload["item_id"] = new_id("itm")

    store.append("lesson_proposal_decided", subject=p["packet_id"], actor=actor, payload=payload)
    if decision == "decline":
        return
    if p["outcome"] == PROJECT:
        store.append("item_added", subject=payload["item_id"], actor=actor,
                     payload={"text": p["draft"], "refs": [f"lesson:{p['lesson_id']}"]})
    elif p["outcome"] == "drop":
        store.append("lesson_dropped", subject=p["packet_id"], actor=actor,
                     payload={"lesson_id": p["lesson_id"], "note": p["draft"]})


def _proposal(store: Store, proposal_id: int) -> dict:
    row = store.query_one(f"SELECT p.*, i.packet_id, i.state AS lesson_state, i.note {PROPOSALS} WHERE p.seq = ?",
                          (proposal_id,))
    if row is None:
        raise ValueError(f"no lesson proposal #{proposal_id}")
    return dict(row)


def decide(store: Store, actor: str, proposal_id: int, decision: str, note: str | None, repo: str,
           instance_dir: Path) -> dict:
    from .agents import locked

    filing = decision == "approve" and _proposal(store, proposal_id)["outcome"] == SM
    # Only the filing lock spans network I/O. Other instance writes can proceed.
    lock = locked(instance_dir, f"lesson-issue-{proposal_id}") if filing else nullcontext()
    with lock as filing_lock:
        with store.transaction():
            p = _proposal(store, proposal_id)
            retry = p["state"] != "pending"
            if retry:
                if p["state"] != {"approve": "approved", "decline": "declined"}[decision]:
                    raise ValueError(f"proposal #{proposal_id} is already {p['state']}")
            else:
                if p["lesson_state"] != "active":
                    raise ValueError(f"lesson #{p['lesson_id']} is already {p['lesson_state']}")
                _record_decision(store, p, actor, decision, note, repo)
                p = _proposal(store, proposal_id)

        if filing_lock is not None and p["lesson_state"] == "active":
            # Approval and repository are durable before gh runs. Replay only reads the result.
            try:
                url = _issue(p, p["issue_repo"], filing_lock.f.fileno(), retry=retry)
            except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
                store.append("lesson_issue_failed", subject=p["packet_id"], actor=actor,
                             payload={"proposal_id": proposal_id, "error": str(exc)})
                raise ValueError(f"Approval recorded. Issue filing failed: {exc}") from exc
            store.append("lesson_integrated", subject=p["packet_id"], actor=actor,
                         payload={"lesson_id": p["lesson_id"], "note": url})
            p = _proposal(store, proposal_id)
        return {"proposal_id": proposal_id, "lesson_id": p["lesson_id"], "decision": decision,
                "state": p["lesson_state"], "note": p["note"], "item_id": p["item_id"]}
