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

Justin can reply in Codex or through Chief. A reply via Chief never approves review.
Discuss and adjust the options in the checkout. Expect an offline shell.
Don't change permissions or assume sm tools work.
When Justin explicitly approves in Codex, reply with exactly {SIGNAL} and end the turn.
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


REVIEW_ONLY = f"""

[sm check-in reply via Chief]
Justin's words above are for discussion or edits in this checkout only. Keep the check-in
open even if he sounds happy. Answer or show the revised preview, then end this turn.
Do not commit, push, open a PR, grant permissions or signal {SIGNAL}. If the sandbox
prevents a change, explain the limit in your answer. Wait for a separate hand-back.
"""


def reply(cfg: Config, store: Store, p: dict, message: str, actor: str) -> dict:
    """Wait for turn acceptance. Keep the app-server and locks alive through the answer."""
    from concurrent.futures import Future
    from threading import Thread

    from . import agents, codex_app, implementer
    from .dispatch import Project, run_cmd
    from .restack import Restack

    home = cfg.instance_dir or cfg.db_path.parent
    pid = p["id"]
    stack = Restack(Project.from_config(cfg, home), store, home, run_cmd, actor)
    receipt: Future[dict] = Future()
    client = new_id("run")
    delivery = {"client_id": client, "message": message, "status": "unconfirmed"}
    reserved = False

    def before_send() -> str:
        nonlocal reserved
        check_location(stack, p)
        with store.transaction():
            if not store.query_one("SELECT 1 FROM packets WHERE id=? AND updated_seq=?", (pid, p["updated_seq"])):
                raise ValueError("The check-in changed. Review it again before replying.")
            store.append("check_in_reply", actor=actor, subject=pid, payload=delivery)
        reserved = True
        return REVIEW_ONLY

    def accepted(turn_id: str) -> None:
        delivery.update(turn_id=turn_id, status="delivered")
        store.append("check_in_reply", actor="codex:review", subject=pid, payload=delivery)
        receipt.set_result({"id": pid, "client_id": client, "status": "delivered", "turn_id": turn_id})

    def run() -> None:
        with implementer.exclusive_thread(home, pid) as locks:
            wt = check_location(stack, p)
            last = codex_app.latest_turn(implementer.app_server_argv(cfg), home, p["thread_id"])
            if not last or not completed(last):
                raise ValueError("The Codex thread is busy or its last turn is incomplete. Nothing sent.")
            delivery["previous_turn"] = last["id"]
            plan = agents.plan_implementer(cfg, home, p, wt, {"reply": message, "run_id": client})
            plan.reply = codex_app.ReplyTurn(p["thread_id"], last["id"], client, before_send, accepted, check_in=True)
            plan.defer_answer = "End this turn with your question. Leave edits uncommitted and the check-in open."
            roots = stack.project.git_writable_roots(wt)
            result = agents.execute_app_thread(plan, git_dirs=roots, network_access=False, pass_fds=locks,
                                               settings=implementer.recorded_settings(store, pid))
            if not result.turn_id:
                raise ValueError("Codex did not confirm a turn.")
            _answer(store, pid, delivery, result.text if not result.exit_code else None)

    def worker() -> None:
        try:
            run()
        except Exception as exc:
            if receipt.done():
                return  # Harvest can still recover the final message from the delivered turn.
            if reserved:
                receipt.set_result({"id": pid, "client_id": client, "status": "unconfirmed"})
            elif "already has an active writer" in str(exc):
                receipt.set_exception(ValueError("The thread is open in Codex. Close it first. Nothing sent."))
            else:
                receipt.set_exception(exc)

    Thread(target=worker, daemon=True).start()
    return receipt.result()


def _answer(store: Store, pid: str, delivery: dict, answer: str | None) -> None:
    # Harvest and the live worker may observe completion together.
    with store.transaction():
        if store.query_one("""SELECT 1 FROM packets WHERE id=? AND json_extract(handback,'$.reply.client_id')=?
                              AND json_extract(handback,'$.reply.status') IN ('unconfirmed','delivered')""",
                           (pid, delivery["client_id"])):
            store.append("check_in_reply", actor="codex:review", subject=pid,
                         payload={**delivery, "answer": answer, "status": "answered" if answer else "failed"})


def _relayed(store: Store, p: dict, turn: dict) -> bool:
    """A lost turn/start acknowledgement can only be resolved by a matching client receipt."""
    delivery = p["handback"].get("reply")
    if not delivery or not (delivery.get("turn_id") == turn["id"] or any(
            i.get("type") == "userMessage" and i.get("clientId") == delivery["client_id"]
            for i in turn.get("items", []))):
        return False
    if delivery["status"] in ("unconfirmed", "delivered"):
        if turn.get("status") in ("failed", "interrupted"):
            _answer(store, p["id"], {**delivery, "turn_id": turn["id"]}, None)
            return True
        if not completed(turn):
            return True
        answer = next((i.get("text") for i in reversed(turn["items"]) if i.get("type") == "agentMessage"
                       and i.get("phase") in (None, "final_answer")), None)
        _answer(store, p["id"], {**delivery, "turn_id": turn["id"]}, answer)
    return True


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
    if not manual and turn and turn.get("id") and turn["id"] != review["after_turn"] and _relayed(store, p, turn):
        return False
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
