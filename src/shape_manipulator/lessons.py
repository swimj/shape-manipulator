"""Weekly lesson review, approved artifacts and their links back to the trial."""

from __future__ import annotations

import json
import re
import subprocess
from contextlib import nullcontext
from importlib.resources import files
from pathlib import Path

from . import arcs
from .ids import new_id
from .store import LEDGER_KINDS, Store

SM = "integrate-into-sm"
PROJECT = "integrate-into-project"
OUTCOMES = (SM, PROJECT, "drop")
REPO_SLUG = re.compile(r"[\w.-]+/[\w.-]+", re.ASCII)

REVIEWABLE = """FROM interventions i WHERE i.state = 'active' AND NOT EXISTS (
    SELECT 1 FROM lesson_proposals p WHERE p.lesson_id = i.seq AND p.state IN ('pending','approved'))"""

PROPOSALS = """FROM lesson_proposals p JOIN interventions i ON i.seq = p.lesson_id"""

GUIDANCE = files("shape_manipulator") / "prompts"


def _targets_project(repo: str, project: dict) -> bool:
    """Compare GitHub identities locally so an intake approval never needs gh."""
    if not isinstance(repo, str) or not REPO_SLUG.fullmatch(repo):
        return False
    github = project.get("github")
    if github:
        return isinstance(github, str) and github.casefold().removeprefix("github.com/") == repo.casefold()
    checkout = project.get("repo_path")
    if not isinstance(checkout, str) or not checkout:
        return False
    try:
        remote = subprocess.check_output(["git", "remote", "get-url", "origin"],
                                         cwd=Path(checkout).expanduser(),
                                         stderr=subprocess.DEVNULL, text=True, timeout=5).strip()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return False
    return re.fullmatch(r"(?:https?://github\.com/|git://github\.com/|ssh://git@github\.com/|git@github\.com:)"
                        + re.escape(repo) + r"(?:\.git)?/?", remote, re.IGNORECASE | re.ASCII) is not None


def proposals(store: Store, issue_repo: str, project: dict, *, drafts: bool = False) -> list[dict]:
    fields = "p.seq AS proposal_id, p.lesson_id, p.outcome, p.rationale, p.state, p.error, p.issue_repo"
    if drafts:
        fields += ", p.draft, p.issue_title"
    rows = store.query(f"SELECT {fields} {PROPOSALS} WHERE i.state = 'active'"
                       " AND (p.state = 'pending' OR (p.state = 'approved' AND p.issue_repo IS NOT NULL))"
                       " ORDER BY p.seq")
    result = [dict(r) for r in rows]
    pending_sm = [p for p in result if p["state"] == "pending" and p["outcome"] == SM]
    if pending_sm and not _targets_project(issue_repo, project):
        for p in pending_sm:
            p["issue_repo"] = issue_repo
    return result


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
    kinds = [*LEDGER_KINDS["decision"], "premature_delegation", "lesson_edited", "run_failed", "packet_abandoned",
             "run_blocked", "packet_merged", "tension_resolved"]
    events = store.events(after=after, through=through, kinds=kinds, limit=26)
    entries = []
    for ev in events[:25]:
        payload = ev.payload
        if ev.kind == "packet_merged":
            row = store.query_one("""
                SELECT json_extract(e.payload,'$.completion.summary') FROM merge_records r
                JOIN events e ON e.seq=r.completion_seq WHERE r.seq=? AND e.seq<=?""", (ev.seq, through))
            payload = {"pr_url": payload.get("pr_url"), **({"summary": row[0]} if row else {"completion_pending": True})}
        entries.append({"seq": ev.seq, "kind": ev.kind, "subject": ev.subject, "payload": payload})
    return {"events": entries, "next_after": entries[-1]["seq"] if len(events) > 25 else None}


def close_merged_lessons(store: Store, packet_id: str, pr_url: str, actor: str, *, item_id: str | None = None) -> None:
    """A merge completes whole items. An explicit completion covers only the named split."""
    for row in store.query(f"""
        SELECT i.seq, i.packet_id {PROPOSALS}
        JOIN item_packets l ON l.item_id = p.item_id
        WHERE i.state = 'active' AND p.state = 'approved' AND l.packet_id = ?
          AND ((? IS NULL AND l.partial = 0 AND l.retired_seq IS NULL) OR l.item_id = ?)
        ORDER BY i.seq
    """, (packet_id, item_id, item_id)):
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


def _record_decision(store: Store, p: dict, actor: str, decision: str, note: str | None, repo: str,
                     project: dict) -> None:
    """Record Justin's decision and any local artifact in the caller's transaction."""
    payload = {"proposal_id": p["seq"], "lesson_id": p["lesson_id"], "decision": decision, "note": note}
    if decision == "approve":
        if p["outcome"] == SM and not _targets_project(repo, project):
            if not isinstance(repo, str) or not REPO_SLUG.fullmatch(repo):
                raise ValueError("policy.lesson_issue_repo must be a GitHub owner/repo")
            payload["issue_repo"] = repo
        elif p["outcome"] in (PROJECT, SM):
            payload["item_id"] = new_id("itm")

    store.append("lesson_proposal_decided", subject=p["packet_id"], actor=actor, payload=payload)
    if decision == "decline":
        return
    if "item_id" in payload:
        text = f"{p['issue_title']}\n\n{p['draft']}" if p["outcome"] == SM else p["draft"]
        store.append("item_added", subject=payload["item_id"], actor=actor,
                     payload={"text": text, "refs": [f"lesson:{p['lesson_id']}"],
                              **arcs.capture(store.conn)})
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
           project: dict, instance_dir: Path) -> dict:
    from .agents import locked

    sm_approval = decision == "approve" and _proposal(store, proposal_id)["outcome"] == SM
    # Only the filing lock spans network I/O. Other instance writes can proceed.
    lock = locked(instance_dir, f"lesson-issue-{proposal_id}") if sm_approval else nullcontext()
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
                _record_decision(store, p, actor, decision, note, repo, project)
                p = _proposal(store, proposal_id)

        if filing_lock is not None and p["issue_repo"] and p["lesson_state"] == "active":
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
                "state": p["lesson_state"], "note": p["note"], "item_id": p["item_id"],
                **({"already_decided": True} if retry else {})}
