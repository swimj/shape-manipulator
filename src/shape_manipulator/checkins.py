"""A Codex review is a joined hand-off. Only its own last assistant reply can return it."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

from .ids import new_id

if TYPE_CHECKING:
    from .config import Config
    from .restack import Restack
    from .store import Store

STOP = "SM_CHECK_IN"
SIGNAL = "SM_REVIEW_COMPLETE"
INSTRUCTION = f"""
At the brief's Check-in, stop before committing, pushing or opening a PR. Start your final
message with {STOP} alone on a line. Use this stop instead of request_user_input for
the check-in. Show the options, what to compare and how to view them. Include inline images
with absolute checkout paths or local files. For a live preview, start and verify a detached,
self-expiring server bound only to loopback before stopping. Serve only the preview.
Include its URL, expiry and a static fallback. End the turn.

Justin will open this thread in Codex. In that conversation discuss and adjust the options
in the checkout. Expect an offline shell. Don't change permissions or assume sm tools work.
When Justin says he's happy, reply with exactly {SIGNAL} and end the turn.
This tells sm only that review is complete. Leave the edits in place. Wait for sm's
continuation in this thread to finish, commit, push and deliver the PR as instructed below.
"""


def named(body: str) -> bool:
    return bool(re.search(r"(?im)^(?:##[ \t]+check-in[ \t]*\r?$|(?:##[ \t]+)?check-in:[ \t]+\S)", body))


def stop(body: str, message: str) -> str | None:
    first, _, rest = message.strip().partition("\n")
    if named(body) and first.strip() == STOP:
        return rest.strip() or "Review the options in Codex."
    return None


def details(p: dict, name: str) -> dict:
    return {"thread_title": f"sm: {p['title']}", "link": f"codex://threads/{p['thread_id']}",
            "attach": f"sm -i {name} attach {p['handle']}", "hand_back": f"sm -i {name} hand-back {p['handle']}"}


def eligible(p: dict) -> bool:
    return bool(p["execution"] == "handoff" and p["harness"] == "codex" and p["thread_id"] and p["worktree"]
                and p["state"] in ("running", "blocked", "failed", "pr_open", "merge_blocked"))


def completed(turn: dict | None) -> bool:
    return bool(turn and turn.get("id") and turn.get("status") == "completed" and turn.get("completedAt") is not None)


def signalled(turn: dict) -> bool:
    final = next((item for item in reversed(turn.get("items", [])) if item.get("type") == "agentMessage"), {})
    return final.get("phase") in (None, "final_answer") and final.get("text", "").strip() == SIGNAL


def request(cfg: Config, store: Store, p: dict, *, manual: bool = False) -> bool:
    """Read without taking the writer. Revalidate the exact turn under Codex's writer before sending."""
    from . import codex_app, implementer

    review = p["handback"] or {}
    if not eligible(p) or not p["joined"] or review.get("stage") == "queued":
        raise ValueError("Only a joined, live Codex hand-off can be handed back")
    if p["restack_job"] or p["landing"]:
        raise ValueError("Wait for the pending PR operation before handing back")
    if not manual and (review.get("stage") != "user" or not review.get("after_turn")):
        return False
    turn = codex_app.latest_turn(implementer.app_server_argv(cfg), cfg.instance_dir or cfg.db_path.parent,
                                 p["thread_id"], full=not manual)
    if not turn or not completed(turn):
        if manual:
            raise ValueError("The last Codex turn has not completed")
        return False
    if not manual and (turn["id"] == review["after_turn"] or not signalled(turn)):
        return False
    with store.transaction():
        if not store.query_one("SELECT 1 FROM packets WHERE id=? AND updated_seq=? AND joined=1",
                               (p["id"], p["updated_seq"])):
            raise ValueError("The packet changed. Check the current thread before retrying")
        if store.query_one("SELECT 1 FROM packets WHERE id!=? AND thread_id=?", (p["id"], p["thread_id"])):
            raise ValueError("Another packet uses the same thread")
        store.append("run_handback_requested", actor="human:hand-back" if manual else "codex:review",
                     subject=p["id"], payload={"turn_id": turn["id"], "run_id": new_id("run")})
    return True


def check_location(stack: Restack, p: dict) -> Path:
    """No new grants. Require the registered linked checkout produced by dispatch."""
    from .dispatch import CommandError, worktrees

    proj = stack.project
    wt = Path(p["worktree"])
    expected = proj.worktree_root.resolve() / p["id"] / proj.repo.name
    if wt != expected or wt.resolve() != expected or str(wt) not in worktrees(proj.repo, stack.cmd):
        raise CommandError("The recorded packet checkout is missing or has moved")
    stack.check_worktree({**p, "branch": p["branch"] or p["owned_branch"]})
    if p["start_commit"] and stack.git(wt, "rev-parse", "--verify", "refs/worktree/sm-prepared") != p["start_commit"]:
        raise CommandError("The checkout does not match the hand-off's starting commit")
    if stack.store.query_one("SELECT 1 FROM packets WHERE id!=? AND (worktree=? OR thread_id=?)",
                             (p["id"], str(wt), p["thread_id"])):
        raise CommandError("Another packet uses this thread or checkout")
    return wt


def delivery(stack: Restack, p: dict, *, finished: bool) -> list[dict]:
    """Pin any existing PR before continuation and accept only the checkout's exact delivery afterwards."""
    from .dispatch import CommandError, find_prs

    wt = check_location(stack, p)
    branch = stack.git(wt, "branch", "--show-current")
    recorded = p["branch"] or p["owned_branch"]
    head = stack.worktree_head({**p, "branch": recorded or branch}, allow_edits=not finished,
                                allow_detached=not finished and not p["branch"])
    if branch == stack.project.base or (finished and not branch):
        raise CommandError("Use the packet's own PR branch")
    if not p["pr_url"] and p["start_commit"] and not stack.is_ancestor(p["start_commit"], head):
        raise CommandError("The checkout has left this packet's history")
    prs = find_prs(stack.project, p["id"], p["worktree"], [branch] if branch else [], stack.cmd,
                   base_commit=p["base_commit"], checks=True)
    live = [pr for pr in prs if pr.get("state") in ("OPEN", "MERGED")]
    if not live and not p["pr_url"]:
        return []
    if len(live) != 1:
        raise CommandError("Could not identify a single open or merged PR for the packet")
    pr = live[0]
    url = pr.get("url") or ""
    if (pr.get("isCrossRepository") is not False or not branch or pr.get("headRefName") != branch
            or pr.get("baseRefName") != stack.project.base or (p["pr_url"] and p["pr_url"] != url)
            or not url.endswith(f"/pull/{pr.get('number')}") or (finished and pr.get("headRefOid") != head)
            or stack.store.query_one("SELECT 1 FROM packets WHERE id!=? AND (pr_url=? OR branch=?)",
                                     (p["id"], url, branch))):
        raise CommandError("PR identity, base, branch or head does not match this packet's checkout")
    if not finished and (not re.fullmatch(r"[0-9a-f]{40}", pr.get("headRefOid") or "")
                         or not stack.is_ancestor(pr["headRefOid"], head)):
        raise CommandError("The existing PR head is outside this checkout's history")
    stack.project_origin({**p, "pr_url": url})
    return live


def continuation(p: dict) -> str:
    target = (f"Continue the existing PR {p['pr_url']}. Do not open another PR." if p["pr_url"] else
              f"Reuse any existing packet PR or open one against {p['base_branch']}.")
    policy = ("Merge using the repository's merge method once checks pass." if p["merge_policy"] == "auto"
              else "Leave it for human review and merge.")
    return ("sm has resumed the hand-off after review. The check-in is complete. Finish the brief with "
            "Justin's choices, preserving the edits in this checkout. Test, commit and push the work. "
            f"{target} If already merged, verify and report it without pushing again. {policy} "
            "Follow the original check and hand-in instructions. Stop and ask if blocked.")


def pause(store: Store, p: dict, actor: str, turn_id: str | None) -> None:
    store.append("run_blocked", actor=actor, subject=p["id"],
                 payload={"stop_reason": "check_in", "turn_id": turn_id, "thread_id": p["thread_id"],
                          "question": "With you in Codex. Ask the agent to reply with exactly "
                                      f"{SIGNAL} when you're ready to hand back." if turn_id else
                                      "With you in Codex. Ask Chief to hand back when you're ready."})


def step_in(cfg: Config, store: Store, p: dict, actor: str) -> None:
    """Use the same join fence and withdrawal as a terminal, without starting a turn."""
    from . import codex_app, implementer
    from .core import Core

    home = cfg.instance_dir or cfg.db_path.parent
    with implementer.join_lock(home, p["id"]):
        latest = Core(store)._packet(p["id"])
        if not eligible(latest) or latest["thread_id"] != p["thread_id"]:
            raise ValueError("This hand-off is no longer available to join")
        p = latest
        if (p["landing"] or {}).get("stage") in ("submitted", "confirmed") or p["restack_job"]:
            raise ValueError("Finish the pending PR operation first")
        if p["stop_reason"] == "check_in" and p["state"] == "blocked":
            return
        argv = implementer.app_server_argv(cfg)
        codex_app.set_thread_archived(argv, Path(p["worktree"]), p["thread_id"], archived=False)
        last = codex_app.latest_turn(argv, home, p["thread_id"])
        if not last:
            raise ValueError("No recorded turn. Try again once the first turn starts")
        with store.transaction():
            if not store.query_one("SELECT 1 FROM packets WHERE id=? AND updated_seq=?", (p["id"], p["updated_seq"])):
                raise ValueError("The packet changed. Check its state and try again")
            store.append("run_joined", actor=actor, subject=p["id"], payload={"thread_id": p["thread_id"]})
            pause(store, p, actor, last["id"])
