"""Real worktrees and squash commits, with only the GitHub and Codex transports faked."""

import json
import os
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from shape_manipulator import agents, cli, codex_app, landing, launchd, pr_feedback
from shape_manipulator.core import HandleError, PacketChanged, holds_handoff_lane
from shape_manipulator.dispatch import CommandError, dispatch_once, run_cmd
from shape_manipulator.overview import snapshot
from shape_manipulator.store import Store

from test_dispatch_harvest import CHIEF, Writer, git, harvest_and_complete, world
from test_restack import (
    advance, approve_landing as approve, commit_file, handoffs, merge_number, open_handoff, open_layer, push_head,
    resume_rebase, stack, tick,
)


@pytest.fixture(autouse=True)
def no_launchd(monkeypatch):
    monkeypatch.setattr(launchd, "kick_worker", lambda *args: None)


def merges(gh):
    return [n for a in gh.calls if (n := merge_number(a))]


@pytest.mark.parametrize("count", [1, 2, 3])
def test_land_ancestors_only(stack, count):
    cfg, core, home, gh, root, child = stack
    top = open_layer(cfg, core, home, gh, "top", child)
    ids = [root, child, top]
    result = approve(stack, ids[count-1])
    assert [p["id"] for p in result["prs"]] == ids[:count]
    assert not merges(gh)
    with pytest.raises(HandleError, match="already has a landing"):
        approve(stack, root)
    core.store.rebuild_index()
    tick(stack)
    assert merges(gh) == list(range(1, count+1))
    assert [core._packet(pid)["state"] for pid in ids] == ["merged"]*count + ["pr_open"]*(3-count)
    if count < 3:
        pr = gh.prs[count]
        assert pr["baseRefName"] == "main" and pr["state"] == "OPEN"
        assert git("rev-parse", pr["headRefOid"]+"^", cwd=gh.repo).strip() == gh.head("main")
    assert core.store.verify() == []


@pytest.mark.parametrize("surface", ["chief", "terminal", "app-ssh"])
@pytest.mark.parametrize("stopped", [False, True])
def test_single_approval(handoffs, surface, stopped, monkeypatch, capsys):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "topic")
    if stopped:
        commit_file(gh.repo, "base", "advance")
        git("push", "origin", "main", cwd=gh.repo)
        core.store.append("pr_restack_pending", actor="harvester", subject=pid,
                          payload={"attention": True, "note": "Check the checkout"})
    gh.prs[0].update(mergeStateStatus="UNSTABLE", statusCheckRollup=[
        {"context": "lint", "state": "FAILURE"}, {"context": "slow", "state": "PENDING"}])
    monkeypatch.setattr(landing, "run_cmd", lambda *a, timeout, **kw: gh(*a, **kw))
    if surface == "terminal":
        monkeypatch.setattr("builtins.input", lambda _: "y")
        assert cli.main(["land", core._packet(pid)["handle"]]) == 0
        assert "Failed checks · lint" in capsys.readouterr().out
    else:
        plan = core.pr_land_preview(CHIEF, pid)
        assert plan["prs"][0]["failed"] == ["lint"]
        if surface == "chief":
            core.pr_land(CHIEF, pid, plan["revision"])
        else:
            assert cli.main(["decide", pid, "land", "--revision", plan["revision"],
                             "--seen-through", str(core.store.max_seq())]) == 0
    assert not holds_handoff_lane(core.store, pid)
    assert core.status(CHIEF)["in_flight"][0]["landing"]["stage"] == "waiting"
    harvest_and_complete(cfg, core.store, home, cmd=gh, write_completion=Writer())
    assert core._packet(pid)["state"] == "merged"
    assert core.pr_land_cancel(CHIEF, pid)["state"] == "already merged"
    assert merges(gh) == [1] and not core.store.events(kinds=["pr_check_fix_requested"])
    assert len(core.store.events(kinds=["pr_rebase_requested"])) == int(stopped)
    assert len(core.store.events(kinds=["pr_restacked"])) == int(stopped)
    assert core.store.verify() == []


def test_review_policy_required_at_approval_and_submission(handoffs):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "topic")
    approve(handoffs, pid)
    cfg.project["merge_policy"] = "auto"
    with pytest.raises(HandleError, match="review policy"):
        approve(handoffs, pid)
    landing.run_once(cfg, core.store, home, cmd=gh)
    assert not merges(gh)
    assert "merge policy" in core._packet(pid)["landing"]["reason"]
    assert core.store.verify() == []


def test_outside_commit_stops_landing_and_old_confirmation_cannot_reapprove(stack, monkeypatch):
    cfg, core, home, gh, root, child = stack
    monkeypatch.setattr(landing, "run_cmd", lambda *a, timeout, **kw: gh(*a, **kw))
    old = core.pr_land_preview(CHIEF, child)
    approve(stack, child)
    advance(core, root)
    tick(stack)
    assert not merges(gh)
    assert all(core._packet(pid)["landing"]["stage"] == "needs_you" for pid in (root, child))
    assert "approve again" in core._packet(root)["landing"]["reason"]
    with pytest.raises(PacketChanged):
        core.pr_land(CHIEF, child, old["revision"])
    approve(stack, child)
    tick(stack)
    assert merges(gh) == [1, 2] and core.store.verify() == []


def test_cancel_and_feedback(stack):
    cfg, core, home, gh, root, child = stack
    approve(stack, child)
    assert core.pr_land_cancel(CHIEF, child)["prs"] == [p["url"] for p in gh.prs]
    approve(stack, child)
    pr_feedback.request(cfg, core.store, home, root, "Can we simplify this?", CHIEF.actor, cmd=gh)
    tick(stack)
    assert not merges(gh) and all(not core._packet(pid)["landing"] for pid in (root, child))
    assert "feedback" in approve(stack, child)["prs"][0]["reason"]
    tick(stack)
    assert not merges(gh)
    assert core.pr_land_cancel(CHIEF, child)["prs"] == [p["url"] for p in gh.prs]
    assert core._packet(root)["restack_job"]["kind"] == "feedback"
    assert core.store.verify() == []


def test_feedback_with_parent_already_submitted(stack):
    cfg, core, home, gh, root, child = stack
    approve(stack, child)

    def delay(argv, **kwargs):
        if merge_number(argv):
            assert merge_number(argv) == 1
            raise CommandError("connection closed while reading response")
        return gh(argv, **kwargs)

    landing.run_once(cfg, core.store, home, cmd=delay)
    pr_feedback.request(cfg, core.store, home, child, "Explain this change", CHIEF.actor, cmd=gh)
    assert core._packet(root)["landing"]["stage"] == "submitted"
    assert core._packet(child)["landing"] is None
    assert core._packet(child)["restack_job"]["kind"] == "feedback"
    gh.squash(gh.prs[0])
    landing.run_once(cfg, core.store, home, cmd=gh)
    assert core.pr_land_cancel(CHIEF, root)["state"] == "already merged"
    assert not merges(gh) and core.store.verify() == []


def test_resume_after_crash_during_submission(stack):
    cfg, core, home, gh, root, child = stack
    approve(stack, child)

    def crash(argv, **kwargs):
        with agents.locked(home, "harvester"):
            result = gh(argv, **kwargs)
        if merge_number(argv):
            assert core._packet(root)["landing"]["stage"] == "submitted"
            raise SystemExit
        return result

    with pytest.raises(SystemExit):
        landing.run_once(cfg, core.store, home, cmd=crash)
    with_store = Store(cfg.db_path)
    with_store.rebuild_index()
    landing.run_once(cfg, with_store, home, cmd=gh)
    with_store.close()
    tick(stack)
    assert merges(gh) == [1, 2] and core.store.verify() == []


@pytest.mark.parametrize("failed", [True, False])
def test_required_checks_and_order(handoffs, failed):
    cfg, core, home, gh = handoffs
    a, b = [open_handoff(handoffs, n) for n in ("one", "two")]
    approve(handoffs, b)
    approve(handoffs, a)
    gh.prs[1]["mergeStateStatus"] = "BLOCKED"

    def run(argv, **kwargs):
        if argv[:3] == ["gh", "pr", "checks"]:
            assert "--required" in argv
            data = json.dumps([{"name": "unit (no required checks reported)",
                                "bucket": "fail" if failed else "pending", "state": "PENDING"}])
            raise CommandError("gh pr checks failed: " + data, returncode=1 if failed else 8, stdout=data)
        return gh(argv, **kwargs)

    landing.run_once(cfg, core.store, home, cmd=run)
    item = core._packet(b)["landing"]
    assert item["stage"] == ("fixing" if failed else "waiting") and "unit" in item["reason"]
    assert merges(gh) == [1]
    if not failed:
        gh.prs[1]["mergeStateStatus"] = "CLEAN"
        landing.run_once(cfg, core.store, home, cmd=run)
    assert merges(gh) == ([1] if failed else [1, 2])
    assert core.store.verify() == []


def test_conflict_resumes_without_approval(handoffs, monkeypatch):
    cfg, core, home, gh = handoffs
    a, b = [open_handoff(handoffs, n) for n in ("one", "two")]
    commit_file(gh.repo, "one", "new base")
    git("push", "origin", "main", cwd=gh.repo)
    gh.prs[0].update(mergeStateStatus="DIRTY", mergeable="CONFLICTING")
    harvest_and_complete(cfg, core.store, home, cmd=gh, write_completion=Writer())
    packet = next(p for p in snapshot(cfg)["packets"] if p["id"] == a)
    assert packet["pr_conflicting"] and packet["app_actions"] == ["land"]
    approve(handoffs, a)
    approve(handoffs, b)
    harvest_and_complete(cfg, core.store, home, cmd=gh, write_completion=Writer())
    assert merges(gh) == [2]
    p = core._packet(a)
    assert p["landing"]["stage"] == "resolving"
    old = p["pr_head"]

    def resume(plan, **kwargs):
        assert plan.reply.thread_id == p["thread_id"]
        plan.reply.before_send()
        assert not holds_handoff_lane(core.store, a)
        job = core._packet(a)["restack_job"]
        wt = plan.cwd
        with pytest.raises(CommandError):
            run_cmd(["git", "rebase", "--onto", job["base_commit"], job["old_base"]], cwd=wt)
        (wt / "one").write_text("resolved\n")
        git("add", "one", cwd=wt)
        git("-c", "core.editor=true", "rebase", "--continue", cwd=wt)
        push_head(p, old)
        gh.prs[0].update(mergeStateStatus="CLEAN", mergeable="MERGEABLE")
        return agents.RunResult(plan.run_id, 0, "Resolved.", 1, turn_id="resolution")

    monkeypatch.setattr(codex_app, "latest_completed_turn", lambda *args: "first")
    monkeypatch.setattr(agents, "execute_app_thread", resume)
    # The unrelated squash moved the base before dispatch. It must refresh
    # the target before sending the original thread its single turn.
    assert "waiting for a fresh rebase" in dispatch_once(cfg, core.store, home, cmd=gh)
    harvest_and_complete(cfg, core.store, home, cmd=gh, write_completion=Writer())
    assert "waiting to verify" in dispatch_once(cfg, core.store, home, cmd=gh)
    core.store.rebuild_index()
    harvest_and_complete(cfg, core.store, home, cmd=gh, write_completion=Writer())
    assert merges(gh) == [2, 1]
    assert "conflict" in core.store.events(kinds=["completion_recorded"])[-1].payload["completion"]["summary"]
    assert core.store.verify() == []


def test_land_retries_automatic_stop_once_per_approval(handoffs, monkeypatch):
    cfg, core, home, gh = handoffs
    open_handoff(handoffs, "first")
    pid = open_handoff(handoffs, "topic")
    draft = Path(core._packet(pid)["worktree"]) / "draft"
    draft.write_text("keep")
    gh.squash(gh.prs[0])
    pr = gh.prs[1]
    pr.update(mergeStateStatus="DIRTY", mergeable="CONFLICTING")
    harvest_and_complete(cfg, core.store, home, cmd=gh, write_completion=Writer())
    before = resume_rebase(monkeypatch, handoffs, pid, lambda *_: "Keep the draft?")
    assert before["restack_attention"]
    packet = next(p for p in snapshot(cfg)["packets"] if p["id"] == pid)
    assert "Keep the draft?" in packet["restack_note"] and packet["app_actions"] == ["land"]
    seq = core.store.max_seq()
    plan = landing.preview(cfg, core.store, home, pid, cmd=gh)
    assert "retry" in plan["prs"][0]["reason"]
    assert core.store.max_seq() == seq and core._packet(pid) == before

    # Even a clean GitHub status must go through the protected rebase again.
    pr.update(mergeStateStatus="CLEAN", mergeable="MERGEABLE")
    landing.approve(core, CHIEF.actor, plan, plan["revision"])
    core.store.rebuild_index()
    landing.run_once(cfg, core.store, home, cmd=gh)
    job = core._packet(pid)["restack_job"]
    assert job["stage"] == "conflict" and job["run_id"] != before["restack_job"]["run_id"]
    turns = []

    def ask(plan, **kwargs):
        plan.reply.before_send()
        turns.append(plan.reply.client_id)
        return agents.RunResult(plan.run_id, 0, "Where should I move the draft?", 1, turn_id="second")

    monkeypatch.setattr(agents, "execute_app_thread", ask)
    assert "waiting to verify" in dispatch_once(cfg, core.store, home, cmd=gh)
    for _ in range(2):
        core.store.rebuild_index()
        harvest_and_complete(cfg, core.store, home, cmd=gh, write_completion=Writer())
        assert dispatch_once(cfg, core.store, home, cmd=gh) == "nothing to dispatch"
        packet = next(p for p in snapshot(cfg)["packets"] if p["id"] == pid)
        assert packet["landing"]["stage"] == "needs_you" and "land" in packet["app_actions"]
        assert "Where should I move the draft?" in packet["landing"]["reason"]
    assert not merges(gh) and turns == [job["run_id"]]
    assert len(core.store.events(kinds=["pr_rebase_requested"])) == 2
    with pytest.raises(PacketChanged):
        landing.approve(core, CHIEF.actor, plan, plan["revision"])

    git("stash", "push", "-u", cwd=draft.parent)
    approve(handoffs, pid)
    harvest_and_complete(cfg, core.store, home, cmd=gh, write_completion=Writer())
    assert len(core.store.events(kinds=["pr_rebase_requested"])) == 3
    assert merges(gh) == [2] and core._packet(pid)["state"] == "merged"
    assert core.store.verify() == []


def test_landing_cannot_retry_a_new_stop_after_restart(handoffs):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "topic")
    original = landing.preview(cfg, core.store, home, pid, cmd=gh)
    stop = {"attention": True, "job": {"stage": "manual", "reason": "Stopped"}, "note": "Check the thread"}
    core.store.append("pr_restack_pending", actor="harvester", subject=pid, payload=stop)
    with pytest.raises(PacketChanged):
        landing.approve(core, CHIEF.actor, original, original["revision"])
    approve(handoffs, pid)
    # Simulate interruption after a retry stopped but before landing recorded needs_you.
    core.store.append("pr_rebase_requested", actor=landing.ACTOR, subject=pid, payload={"job": {"stage": "requested"}})
    core.store.append("pr_restack_pending", actor=landing.ACTOR, subject=pid, payload={**stop, "note": "New problem"})
    core.store.rebuild_index()
    landing.run_once(cfg, core.store, home, cmd=gh)
    after = core._packet(pid)
    assert after["landing"]["stage"] == "needs_you" and "New problem" in after["landing"]["reason"]
    assert len(core.store.events(kinds=["pr_rebase_requested"])) == 1 and not merges(gh)
    assert core.store.verify() == []


@pytest.mark.parametrize("member", ["parent", "child"])
def test_land_retries_stopped_stack_members(stack, member):
    cfg, core, home, gh, root, child = stack
    pid = root if member == "parent" else child
    p = core._packet(pid)
    commit_file(gh.repo, "base", "advance")
    git("push", "origin", "main", cwd=gh.repo)
    core.store.append("pr_restack_pending", actor="harvester", subject=pid, payload={
        "attention": True, "note": "Check the checkout", "job": None})
    assert "Check the checkout" in next(p["restack_note"] for p in snapshot(cfg)["packets"] if p["id"] == pid)
    approve(stack, child)
    tick(stack)
    request, = core.store.events(kinds=["pr_rebase_requested"])
    assert request.subject == pid and request.payload["job"]["lease"] == p["pr_head"]
    assert merges(gh) == [1, 2] and core.store.verify() == []


def test_stopped_child_keeps_its_stop_if_review_policy_changes(stack):
    cfg, core, home, gh, root, child = stack
    core.store.append("pr_restack_pending", actor="harvester", subject=child,
                      payload={"attention": True, "note": "Check the checkout"})
    approve(stack, child)
    cfg.project["merge_policy"] = "auto"
    landing.run_once(cfg, core.store, home, cmd=gh)
    assert not core.store.events(kinds=["pr_rebase_requested"]) and not merges(gh)
    assert core._packet(child)["restack_attention"] and core._packet(root)["landing"]["stage"] == "needs_you"


@pytest.mark.parametrize("problem", ["busy", "destination", "branch", "pr_url", "thread_id"])
def test_landing_retry_keeps_rebase_guards(handoffs, problem, monkeypatch):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "topic")
    p = core._packet(pid)
    commit_file(gh.repo, "base", "advance")
    git("push", "origin", "main", cwd=gh.repo)
    job = {"stage": "manual", "reason": "Stopped", "lease": p["pr_head"],
           "pr_url": p["pr_url"], "branch": p["branch"], "thread_id": p["thread_id"]}
    if problem == "busy":
        job["sending"] = True
        monkeypatch.setattr(codex_app, "latest_turn", lambda *args: {"status": "inProgress"})
    else:
        job[problem] = "another"
    core.store.append("pr_restack_pending", actor="harvester", subject=pid,
                      payload={"attention": True, "note": "Stopped", "job": job})
    approve(handoffs, pid)
    gh.calls.clear()
    for _ in range(2):
        landing.run_once(cfg, core.store, home, cmd=gh)
        core.store.rebuild_index()
    after = core._packet(pid)
    assert after["landing"]["stage"] == "needs_you" and after["restack_job"]["stage"] == "manual"
    assert after["landing"]["head"] == p["pr_head"]
    if problem == "busy":
        assert "may still be running" in after["landing"]["reason"] and after["restack_job"]["check_idle"]
    assert dispatch_once(cfg, core.store, home, cmd=gh) == "nothing to dispatch"
    assert not merges(gh) and not any("push" in call or "rebase" in call for call in gh.calls)
    assert len(core.store.events(kinds=["pr_rebase_requested"])) == 1 and core.store.verify() == []


@pytest.mark.parametrize("kind", ["pr_feedback_finished", "pr_check_fix_finished"])
def test_rebase_retry_cannot_override_another_question(handoffs, kind):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "topic")
    core.store.append(kind, actor="harvester", subject=pid,
                      payload={"outcome": "needs_decision", "reply": "Which behavior?"})
    core.store.append("pr_restack_pending", actor="harvester", subject=pid,
                      payload={"attention": True, "note": "Stopped"})
    assert snapshot(cfg)["packets"][0]["app_actions"] == []
    with pytest.raises(HandleError, match="Which behavior"):
        approve(handoffs, pid)
    assert not core.store.events(kinds=["pr_rebase_requested", "pr_landing_approved"])


def test_mac_retry_receipt_cannot_approve_an_outside_push(handoffs, monkeypatch):
    from starlette.testclient import TestClient
    from shape_manipulator import client_service
    from test_client_writes import decision, write_access

    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "topic")
    p = core._packet(pid)
    core.store.append("pr_restack_pending", actor="harvester", subject=pid,
                      payload={"attention": True, "note": "Stopped before landing"})
    monkeypatch.setenv("SM_ROOT", str(home.parent))
    monkeypatch.setattr(landing, "run_cmd", lambda *a, timeout, **kw: gh(*a, **kw))
    path = f"projects/instance/packets/{pid}"
    with TestClient(client_service.application(client_service.Settings()), base_url="http://127.0.0.1:8736/v1/") as client:
        client.headers.update(write_access(client)[0])
        view = client.get("projects/instance/snapshot").json()
        assert view["packets"][0]["app_actions"] == ["land"]
        assert "Stopped before landing" in view["packets"][0]["restack_note"]
        plan = client.get(path + "/landing").json()
        body = decision(view["through_seq"], "land", revision=plan["revision"])
        receipt = client.post(path + "/decision", json=body).json()
        assert receipt["state"] == "waiting"
        advance(core, pid)
        gh.calls.clear()
        landing.run_once(cfg, core.store, home, cmd=gh)
        after = core._packet(pid)["landing"]
        assert after["stage"] == "needs_you" and after["head"] == p["pr_head"]
        assert "head changed after approval" in after["reason"]
        assert client.post(path + "/decision", json=body).json() == receipt
        assert client.post(path + "/decision", json=dict(body, request_id="stale")).status_code == 409
        assert core._packet(pid)["landing"] == after
        assert not merges(gh) and not any("push" in call or "rebase" in call for call in gh.calls)
        fresh = client.get(path + "/landing").json()
        body = decision(fresh["through_seq"], "land", request_id="current", revision=fresh["revision"])
        assert client.post(path + "/decision", json=body).json()["state"] == "waiting"
        assert core._packet(pid)["landing"]["head"] == gh.head(p["branch"]) != p["pr_head"]
    assert core.store.verify() == []


def test_mac_confirmation_and_receipt(handoffs, monkeypatch):
    from starlette.testclient import TestClient
    from shape_manipulator import client_service
    from test_client_writes import decision, write_access

    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "topic")
    monkeypatch.setenv("SM_ROOT", str(home.parent))
    monkeypatch.setattr(landing, "run_cmd", lambda *a, timeout, **kw: gh(*a, **kw))
    gh.prs[0]["statusCheckRollup"] = [{"context": "style", "state": "FAILURE"}]
    seq = core.store.max_seq()
    path = f"projects/instance/packets/{pid}"
    with TestClient(client_service.application(client_service.Settings()), base_url="http://127.0.0.1:8736/v1/") as client:
        client.headers.update(write_access(client)[0])
        plan = client.get(path + "/landing").json()
        assert plan["prs"][0]["failed"] == ["style"]
        body = decision(seq, "land", revision=plan["revision"])
        gh.prs[0]["statusCheckRollup"] = []
        advance(core, pid)
        core.store.append("pr_checks_changed", actor="harvester", subject=pid,
                          payload={"head": gh.head(gh.prs[0]["headRefName"]), "failed": []})
        result = client.post(path + "/decision", json=body).json()
        assert result == {"state": "waiting", "applied": True, "seq": seq + 2}
        assert core._packet(pid)["landing"]["head"] != plan["prs"][0]["head"]
        assert snapshot(cfg)["packets"][0]["app_actions"] == ["cancel-landing"]
        cancel = decision(result["seq"], "cancel-landing")
        assert client.post(path + "/decision", json=cancel).json()["state"] == "cancelled"
        assert client.post(path + "/decision", json=body).json() == result
        assert core._packet(pid)["landing"] is None
        for key, seen in [("late-original", seq), ("stale-preview", core.store.max_seq())]:
            stale = dict(body, request_id=key, seen_through=seen)
            assert client.post(path + "/decision", json=stale).json() == {"error": "stale_packet"}
            assert core._packet(pid)["landing"] is None
        body.update(request_id="again", seen_through=core.store.max_seq(),
                    revision=client.get(path + "/landing").json()["revision"])
        assert client.post(path + "/decision", json=body).json()["state"] == "waiting"
        harvest_and_complete(cfg, core.store, home, cmd=gh, write_completion=Writer())
        assert merges(gh) == [1]
        cancel.update(request_id="late")
        assert client.post(path + "/decision", json=cancel).json()["state"] == "already merged"
    assert core.store.verify() == []


def test_cancel_wins_last_read(stack):
    cfg, core, home, gh, root, child = stack
    approve(stack, child)

    def cancel(argv, **kwargs):
        result = gh(argv, **kwargs)
        if argv[:3] == ["gh", "pr", "view"] and "mergeable" in argv[-1]:
            core.pr_land_cancel(CHIEF, child)
        return result

    landing.run_once(cfg, core.store, home, cmd=cancel)
    assert not merges(gh)
    assert not any(core._packet(pid)["landing"] for pid in (root, child))


def test_queued_fix_yields_to_approval(handoffs):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "topic")
    gh.prs[0]["statusCheckRollup"] = [{"context": "ci", "state": "FAILURE"}]
    harvest_and_complete(cfg, core.store, home, cmd=gh, write_completion=Writer())
    assert core._packet(pid)["restack_job"]["stage"] == "queued"
    approve(handoffs, pid)
    assert not core._packet(pid)["restack_job"]
    gh.prs[0]["mergeable"] = "UNKNOWN"
    harvest_and_complete(cfg, core.store, home, cmd=gh, write_completion=Writer())
    assert not core._packet(pid)["restack_job"] and not merges(gh)
    core.pr_land_cancel(CHIEF, pid)
    harvest_and_complete(cfg, core.store, home, cmd=gh, write_completion=Writer())
    assert core._packet(pid)["restack_job"]["stage"] == "queued" and core.store.verify() == []


def test_join_withdraws_approval(stack):
    cfg, core, home, gh, root, child = stack
    approve(stack, child)
    core.store.append("run_joined", actor="human", subject=root)
    tick(stack)
    assert not merges(gh)
    with pytest.raises(HandleError, match="unjoined"):
        approve(stack, child)
    assert not core._packet(child)["landing"] and core.store.verify() == []


def test_host_refuses_phone_turn():
    import asyncio
    from unittest.mock import AsyncMock
    from shape_manipulator.chief_host import Conversation

    async def exercise():
        conversation = Conversation([])
        await conversation.request(AsyncMock(), {"type": "message", "text": "Land this"}, phone=True)
        result = await conversation.landing_guard({}, None, None)
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        conversation.busy = False
        await conversation.request(AsyncMock(), {"type": "message", "text": "Land this"})
        assert await conversation.landing_guard({}, None, None) == {}

    asyncio.run(exercise())


def test_reject_child_push_before_squashing_parent(stack):
    cfg, core, home, gh, root, child = stack
    approve(stack, child)
    advance(core, child)
    landing.run_once(cfg, core.store, home, cmd=gh)
    assert not merges(gh)
    for p in snapshot(cfg)["packets"]:
        assert p["landing"]["stage"] == "needs_you" and "approve again" in p["landing"]["reason"]
    board = cli.board(cfg, core.store, home)
    assert "Needs you" in board and "approve again" in board
    assert core.store.verify() == []


def test_restart_with_lagging_merge_and_open_github_reads(stack, monkeypatch):
    cfg, core, home, gh, root, child = stack
    approve(stack, root)
    calls = []
    monkeypatch.setattr(landing, "RETRY_AFTER", timedelta(0))

    def delay(argv, **kwargs):
        if merge_number(argv):
            assert not calls
            calls.append(argv)
            return 'HTTP/2 200 OK\n\n{"merged":true}'
        return gh(argv, **kwargs)

    for _ in range(2):
        core.store.rebuild_index()
        landing.run_once(cfg, core.store, home, cmd=delay)
        item = core._packet(root)["landing"]
        assert len(calls) == 1 and item["stage"] == "submitted" and item["accepted"]
    assert core.pr_land_cancel(CHIEF, root)["state"] == "already submitted"
    gh.squash(gh.prs[0])
    tick(stack)
    assert core.pr_land_cancel(CHIEF, root)["state"] == "already merged"
    assert len(calls) == 1 and core.store.verify() == []


def test_restart_after_leased_push(stack):
    cfg, core, home, gh, root, child = stack
    assert len([a for a in gh.calls if a[:2] == ["git", "push"]]) == 1  # managed branch creation
    gh.calls.clear()
    approve(stack, child)

    def crash(argv, **kwargs):
        result = gh(argv, **kwargs)
        if argv[:2] == ["git", "push"]:
            raise SystemExit
        return result

    with pytest.raises(SystemExit):
        landing.run_once(cfg, core.store, home, cmd=crash)
    assert core._packet(child)["restack_job"]["stage"] == "ready"
    core.store.rebuild_index()
    tick(stack)
    assert merges(gh) == [1, 2]
    assert len([a for a in gh.calls if a[:2] == ["git", "push"]]) == 1
    assert core.store.verify() == []


def test_chief_mcp_direct_approval_and_cancel(handoffs, monkeypatch):
    from test_mcp_server import TOKENS, call, free_port, payload, serving

    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "via-chief")
    cfg.tokens = dict(TOKENS)
    cfg.port = free_port()
    monkeypatch.setattr(landing, "run_cmd", lambda *a, timeout, **kw: gh(*a, **kw))
    with serving(cfg, core):
        request = {"id": core._packet(pid)["handle"]}
        assert call(cfg, "shaper", "pr_land", request).is_error
        assert payload(call(cfg, "chief", "pr_land", request))["state"] == "waiting"
        assert payload(call(cfg, "chief", "pr_land_cancel", {"id": pid}))["state"] == "cancelled"
        assert payload(call(cfg, "chief", "pr_land", {"id": 1}))["state"] == "waiting"
        assert payload(call(cfg, "chief", "pr_land_cancel", {"id": "#1"}))["state"] == "cancelled"
        assert payload(call(cfg, "chief", "pr_land", {"id": gh.prs[0]["url"]}))["state"] == "waiting"
    tick((*handoffs, None, None))
    assert merges(gh) == [1] and core.store.verify() == []


@pytest.mark.parametrize("block", ["pending", "failed", "policy", "rejected", "stale"])
def test_stack_required_checks_and_policy(stack, block, monkeypatch):
    cfg, core, home, gh, root, child = stack
    parent = gh.prs[0]
    parent.update(mergeStateStatus="CLEAN" if block == "rejected" else "BLOCKED",
                  statusCheckRollup=[] if block == "rejected" else [{"context": "optional", "state": "PENDING"}])
    approve(stack, child)
    lookups = []

    def run(argv, **kwargs):
        if merge_number(argv):
            assert "--admin" not in argv and "--auto" not in argv
            if block == "rejected" and not lookups:
                raise CommandError("the base branch policy prohibits the merge", stdout="HTTP/2 405\n\n{}")
        if argv[:3] == ["gh", "pr", "checks"]:
            assert "--required" in argv and argv[3] == "1"
            lookups.append(argv)
            if block == "policy":
                raise CommandError("no required checks reported on the 'feature/root' branch")
            if block == "failed":
                return json.dumps([{"name": "unit", "bucket": "fail", "state": "FAILURE"}])
            if block != "stale" or len(lookups) == 2:
                parent.update(mergeStateStatus="CLEAN", statusCheckRollup=[])
            if len(lookups) == 2:
                return json.dumps([{"name": "unit", "bucket": "pass", "state": "SUCCESS"}])
            return json.dumps([{"name": "unit", "bucket": "pending", "state": "IN_PROGRESS"}])
        return gh(argv, **kwargs)

    landing.run_once(cfg, core.store, home, cmd=run)
    item = core._packet(root)["landing"]
    assert not merges(gh)
    if block == "failed":
        assert item["stage"] == "fixing" and "unit" in item["reason"]
        assert core._packet(root)["restack_job"]["required"] == ["unit"]
        assert core._packet(child)["landing"]["stage"] == "waiting"
    elif block == "policy":
        assert item["stage"] == "waiting" and "required checks to appear" in item["reason"]
        core.store.rebuild_index()
        monkeypatch.setattr(landing, "CHECK_GRACE", timedelta(0))
        landing.run_once(cfg, core.store, home, cmd=run)
        item = core._packet(root)["landing"]
        assert item["stage"] == "needs_you" and "missing workflow" in item["reason"]
        assert core._packet(child)["landing"]["stage"] == "needs_you"
    else:
        assert item["stage"] == "waiting" and "waiting for required checks: unit" in item["reason"]
        if block == "stale":
            landing.run_once(cfg, core.store, home, cmd=run)
            assert "protection to clear" in core._packet(root)["landing"]["reason"]
        landing.run_once(cfg, core.store, home, cmd=run)
        assert merges(gh) == [1, 2]
    assert len(lookups) == (2 if block in ("stale", "policy") else 1)
    assert core.store.verify() == []


@pytest.mark.parametrize("program", ["git", "gh"])
def test_landing_kills_stalled_preflight(stack, program, tmp_path, monkeypatch):
    cfg, core, home, gh, root, child = stack
    # Let the first PR lookup succeed when testing the subsequent worktree git call.
    if program == "git":
        view = tmp_path / "gh"
        view.write_text(f"#!/bin/sh\ncat <<'PR'\n{json.dumps(gh.prs[0])}\nPR\n")
        view.chmod(0o755)
    stalled = tmp_path / program
    stalled.write_text('#!/bin/sh\necho $$ > "$0.pid"\nexec sleep 30\n')
    stalled.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setattr(landing, "COMMAND_TIMEOUT", 0.25)
    with pytest.raises(subprocess.TimeoutExpired) as exc:
        landing.preview(cfg, core.store, home, child)
    assert exc.value.cmd[0] == program and exc.value.timeout == 0.25
    pid = int(stalled.with_suffix(".pid").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_stalled_child_rebase_retries_after_parent_merge(stack):
    cfg, core, home, gh, root, child = stack
    approve(stack, child)
    checking_child = False

    def run(argv, **kwargs):
        nonlocal checking_child
        if argv[:4] == ["gh", "pr", "view", "2"] and gh.prs[0]["state"] == "MERGED":
            checking_child = True
        if checking_child and argv[:2] == ["git", "fetch"]:
            raise subprocess.TimeoutExpired(argv, 180)
        return gh(argv, **kwargs)

    landing.run_once(cfg, core.store, home, cmd=run)
    assert merges(gh) == [1] and core._packet(root)["landing"]["stage"] == "confirmed"
    assert core._packet(child)["landing"]["stage"] == "waiting"
    tick(stack)
    assert merges(gh) == [1, 2]


@pytest.mark.parametrize("decision", [{"isDraft": True}, {"reviewDecision": "CHANGES_REQUESTED"},
                                      {"reviewDecision": "REVIEW_REQUIRED", "mergeStateStatus": "BLOCKED"}])
def test_review_blocks_the_approved_path(stack, decision):
    cfg, core, home, gh, root, child = stack
    approve(stack, child)
    gh.prs[0].update(decision)
    landing.run_once(cfg, core.store, home, cmd=gh)
    assert not merges(gh)
    for pid in (root, child):
        item = core._packet(pid)["landing"]
        assert item["stage"] == "needs_you" and "needs review" in item["reason"]


def test_child_conflict_wakes_dispatch_after_parent_squash(stack, monkeypatch):
    cfg, core, home, gh, root, child = stack
    advance(core, root, conflict=True)
    approve(stack, child)
    wakes = []

    def kick(instance):
        with (agents.locked(instance, "harvester"), agents.locked(instance, f"thread-{child}"),
              agents.locked(instance, f"join-{child}"), agents.locked(instance, f"implementer-{child}")):
            wakes.append(instance)

    monkeypatch.setattr(launchd, "kick_dispatcher", kick)
    landing.run_once(cfg, core.store, home, cmd=gh)
    assert wakes == [home] and merges(gh) == [1]
    assert core._packet(child)["landing"]["stage"] == "resolving"
    assert core._packet(child)["restack_job"]["stage"] == "conflict"


def test_rebased_child_waits_for_fresh_head_but_not_optional_checks(stack):
    cfg, core, home, gh, root, child = stack
    parent, top = gh.prs
    parent["statusCheckRollup"] = [{"name": "build", "conclusion": "FAILURE"}]
    top["statusCheckRollup"] = [{"context": "external", "state": "ERROR"}]
    original = top.copy()
    plan = approve(stack, child)
    assert [p["failed"] for p in plan["prs"]] == [["build"], ["external"]]

    def stale(argv, **kwargs):
        result = gh(argv, **kwargs)
        if argv[:4] == ["gh", "pr", "view", "2"] and "mergeable" in argv[-1] and top["baseRefName"] == "main":
            assert top["headRefOid"] != original["headRefOid"]
            return json.dumps(dict(original, mergeStateStatus="DIRTY"))
        return result

    landing.run_once(cfg, core.store, home, cmd=stale)
    assert merges(gh) == [1]
    assert core._packet(child)["landing"]["reason"] == "waiting for mergeability"
    top.update(mergeable="UNKNOWN", mergeStateStatus="UNKNOWN")
    tick(stack)
    assert merges(gh) == [1]
    top.update(mergeable="MERGEABLE", mergeStateStatus="UNSTABLE",
               statusCheckRollup=[{"name": "build", "status": "QUEUED"}, {"context": "lint", "state": "FAILURE"}])
    tick(stack)
    assert merges(gh) == [1, 2] and not core.store.events(kinds=["pr_check_fix_requested"])
    assert git("log", "--format=%s", "--reverse", "main", cwd=gh.repo).splitlines() == ["init", "PR 1", "PR 2"]


def test_child_missing_checks_waits_across_restart_then_same_head_can_land(stack, monkeypatch):
    cfg, core, home, gh, root, child = stack
    other = open_handoff(stack[:4], "independent")
    pr = gh.prs[1]
    pr["statusCheckRollup"] = [{"name": "test", "conclusion": "SUCCESS"}]
    old = pr["headRefOid"]
    approve(stack, child)
    approve(stack, other)

    def publish(argv, **kwargs):
        result = gh(argv, **kwargs)
        if argv[:2] == ["git", "push"]:
            assert pr["baseRefName"] == "main"
            pr["statusCheckRollup"] = []
        return result

    landing.run_once(cfg, core.store, home, cmd=publish)
    assert merges(gh) == [1, 3]
    wait = core._packet(child)["landing"]
    assert wait["stage"] == "waiting" and wait["head"] == pr["headRefOid"] != old
    assert "No checks" in wait["reason"] and "earlier commit" in wait["reason"]
    assert wait["reason"] in cli.board(cfg, core.store, home)
    assert next(p for p in snapshot(cfg)["packets"] if p["id"] == child)["landing"]["reason"] == wait["reason"]
    status = core.status(CHIEF, peek=True)["in_flight"]
    assert next(p for p in status if p["id"] == child)["landing"]["reason"] == wait["reason"]
    start = datetime.fromisoformat(wait["missing_since"])

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return start + timedelta(seconds=elapsed)

    def outage(argv, **kwargs):
        if argv[:3] == ["gh", "pr", "view"]:
            raise CommandError("offline")
        return gh(argv, **kwargs)

    monkeypatch.setattr(landing, "datetime", Clock)
    elapsed = 599
    landing.run_once(cfg, core.store, home, cmd=outage)
    store = Store(cfg.db_path)
    try:
        store.rebuild_index()
        landing.run_once(cfg, store, home, cmd=gh)
        assert core._packet(child)["landing"]["missing_since"] == wait["missing_since"]
        assert core._packet(child)["landing"]["stage"] == "waiting"
        elapsed = 600
        landing.run_once(cfg, store, home, cmd=gh)
    finally:
        store.close()
    stop = core._packet(child)["landing"]
    assert stop["stage"] == "needs_you" and "10 minutes" in stop["reason"]
    assert "again" in stop["reason"] and wait["head"][:12] in stop["reason"]
    core.store.rebuild_index()
    tick(stack)
    assert merges(gh) == [1, 3]
    plan = mac_plan(cfg, child)
    assert "without checks" in plan["prs"][0]["reason"]
    confirm_mac(core, child, plan)
    core.store.rebuild_index()
    tick(stack)
    assert merges(gh) == [1, 3, 2] and core.store.verify() == []


@pytest.mark.parametrize("risk", ["auto-merge", "outside push", "outage"])
def test_landing_does_not_merge_old_head_during_base_change(stack, risk):
    cfg, core, home, gh, root, child = stack
    pr = gh.prs[1]
    old = pr["headRefOid"]
    approve(stack, child)
    if risk == "auto-merge":
        pr["autoMergeRequest"] = {"enabledAt": "today"}

    def publish(argv, **kwargs):
        result = gh(argv, **kwargs)
        if argv[:3] == ["gh", "pr", "edit"]:
            assert risk != "auto-merge"
            if risk == "outside push":
                contributor = home / "contributor"
                git("worktree", "add", "--detach", str(contributor), old, cwd=gh.repo)
                commit_file(contributor, "outside", "independent edit")
                git("push", "origin", f"HEAD:refs/heads/{pr['headRefName']}", cwd=contributor)
            else:
                raise CommandError("lost edit response")
        return result

    landing.run_once(cfg, core.store, home, cmd=publish)
    assert merges(gh) == [1] and not any(a[:3] == ["git", "push", "--no-follow-tags"] for a in gh.calls)
    item = core._packet(child)["landing"]
    assert item["head"] == old
    if risk == "outage":
        assert core._packet(child)["restack_job"]["stage"] == "ready" and item["stage"] == "waiting"
        pr.update(mergeable="CONFLICTING", mergeStateStatus="DIRTY")
        core.store.rebuild_index()
        tick(stack)
        assert not core.store.events(kinds=["pr_rebase_requested"]) and merges(gh) == [1]
        pr.update(mergeable="MERGEABLE", mergeStateStatus="CLEAN")
        tick(stack)
        assert merges(gh) == [1, 2] and pr["headRefOid"] != old
    else:
        assert item["stage"] == "needs_you"
        if risk == "auto-merge":
            assert "auto-merge" in item["reason"] and pr["baseRefName"] != "main"
        else:
            assert "changed" in item["reason"] and gh.head(pr["headRefName"]) != old
    assert core.store.verify() == []


@pytest.mark.parametrize("history", ["commit", "force push", "unavailable", "no checks"])
def test_landing_checks_github_history_when_sm_missed_earlier_heads(handoffs, history):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "one")
    pr, = gh.prs
    # An observation on a different PR for this packet is not evidence.
    core.store.append("pr_checks_changed", actor="harvester", subject=pid, payload={
        "pr_url": pr["url"] + "0", "head": "a"*40, "present": True, "passed": True})

    def github(argv, **kwargs):
        result = gh(argv, **kwargs)
        if argv[:3] != ["gh", "api", "graphql"]:
            return result
        assert not core.store.in_transaction
        assert any("HEAD_REF_FORCE_PUSHED_EVENT" in arg for arg in argv)
        if history == "unavailable":
            raise CommandError("network error")
        response = json.loads(result)
        data = response["data"]["repository"]["pullRequest"]
        checked = {"oid": "b"*40, "statusCheckRollup": {"contexts": {"totalCount": 1}}}
        data["commits"]["nodes"] = [{"commit": {**checked, "oid": pr["headRefOid"], "statusCheckRollup": None}}]
        if history == "commit":
            data["commits"]["nodes"].insert(0, {"commit": checked})
        if history == "force push":
            if "pushes=older" in argv:
                data["timelineItems"]["nodes"] = [{"beforeCommit": checked}]
            else:
                data["timelineItems"]["pageInfo"] = {"hasPreviousPage": True, "startCursor": "older"}
        return json.dumps(response)

    if history == "unavailable":
        confirm_mac(core, pid, mac_plan(cfg, pid))
    else:
        plan = landing.preview(cfg, core.store, home, pid, cmd=github)
        assert ("No checks" in plan["prs"][0]["reason"]) == (history != "no checks")
        landing.approve(core, CHIEF.actor, plan, plan["revision"])
    landing.run_once(cfg, core.store, home, cmd=github)
    item = core._packet(pid)["landing"]
    if history == "no checks":
        assert merges(gh) == [1] and item["stage"] == "confirmed"
    elif history == "unavailable":
        assert not merges(gh) and "retry" in item["reason"] and "missing_since" not in item
    else:
        assert not merges(gh) and item["stage"] == "waiting" and item["missing_since"]
    assert core.store.verify() == []


@pytest.mark.parametrize("arrives", ["optional", "required", "skipped"])
def test_missing_checks_in_recorded_and_live_preview_then_arrive(stack, arrives, monkeypatch):
    cfg, core, home, gh, root, child = stack
    parent, pr = gh.prs
    pr["statusCheckRollup"] = [{"context": "ci", "state": "PENDING"}]
    tick(stack)
    tick(stack)
    assert len(core.store.events(kinds=["pr_checks_changed"])) == 1
    gh.squash(parent)
    tick(stack)
    pr["statusCheckRollup"] = []
    through = core.store.max_seq()
    live = landing.preview(cfg, core.store, home, child, cmd=gh)
    for plan in (live, mac_plan(cfg, child)):
        assert "earlier commit" in plan["prs"][0]["reason"]
    assert core.store.max_seq() == through
    assert "No checks" in approve(stack, child)["prs"][0]["reason"]
    tick(stack)
    assert not merges(gh) and core._packet(child)["landing"]["missing_since"]
    # Even at the deadline, an actual rollup takes precedence.
    monkeypatch.setattr(landing, "CHECK_GRACE", timedelta(0))
    if arrives == "required":
        pr.update(mergeStateStatus="BLOCKED", statusCheckRollup=[{"name": "unit", "status": "QUEUED"}],
                  required=[{"name": "unit", "bucket": "pending", "state": "QUEUED"}])
        tick(stack)
        item = core._packet(child)["landing"]
        assert "unit" in item["reason"] and "missing_since" not in item and not merges(gh)
        pr.update(mergeStateStatus="CLEAN", statusCheckRollup=[{"name": "unit", "conclusion": "SUCCESS"}])
    elif arrives == "optional":
        pr.update(mergeStateStatus="UNSTABLE", statusCheckRollup=[{"context": "lint", "state": "FAILURE"},
                                                                 {"context": "slow", "state": "PENDING"}])
    else:
        pr["statusCheckRollup"] = [{"name": "skip", "conclusion": "SKIPPED"}]
    tick(stack)
    assert merges(gh) == [2] and not core.store.events(kinds=["pr_check_fix_requested"])
    assert core.store.verify() == []


@pytest.mark.parametrize("change", ["outside", "rebase", "protection", "cancel"])
def test_retry_without_checks_is_only_for_the_timed_out_commit(handoffs, change, monkeypatch):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "one")
    pr, = gh.prs
    pr["statusCheckRollup"] = [{"name": "unit", "conclusion": "SKIPPED"}]
    tick((*handoffs, None, None))
    commit_file(gh.repo, "base", "new base")
    git("push", "origin", "main", cwd=gh.repo)
    core.pr_rebase(CHIEF, pid)
    pr["statusCheckRollup"] = []
    approve(handoffs, pid)

    def poll():
        landing.run_once(cfg, core.store, home, cmd=gh)

    poll()
    assert core._packet(pid)["landing"]["missing_since"]
    if change == "cancel":
        core.pr_land_cancel(CHIEF, pid)
    else:
        monkeypatch.setattr(landing, "CHECK_GRACE", timedelta(0))
        poll()
        assert core._packet(pid)["landing"]["stage"] == "needs_you"
    approve(handoffs, pid)
    if change == "outside":
        advance(core, pid)
    elif change == "protection":
        pr.update(mergeStateStatus="BLOCKED", required=[{"name": "unit", "bucket": "pending", "state": "QUEUED"}])
    elif change == "rebase":
        commit_file(gh.repo, "upstream", "advance")
        git("push", "origin", "main", cwd=gh.repo)
        pr["mergeStateStatus"] = "BEHIND"
    poll()
    item = core._packet(pid)["landing"]
    if change == "outside":
        assert item["stage"] == "needs_you" and "outside push" in item["reason"]
        approve(handoffs, pid)
        poll()
        assert core._packet(pid)["landing"]["missing_since"]
    elif change == "protection":
        assert "unit" in item["reason"]
    else:
        assert item["stage"] == "waiting" and item["missing_since"] and not item.get("allow_missing")
    assert not merges(gh) and core.store.verify() == []


@pytest.mark.parametrize("off_base", [False, True])
def test_landing_verifies_squash_on_fetched_base_before_next_pr(stack, off_base):
    cfg, core, home, gh, root, child = stack
    approve(stack, child)
    parent, top = gh.prs

    def delayed(argv, **kwargs):
        result = gh(argv, **kwargs)
        if argv[:4] == ["gh", "pr", "view", "1"] and parent["state"] == "MERGED":
            return json.dumps(dict(parent, mergeCommit={"oid": parent["headRefOid"]} if off_base else None))
        return result

    landing.run_once(cfg, core.store, home, cmd=delayed)
    assert merges(gh) == [1] and top["baseRefName"] == parent["headRefName"]
    assert not core.store.events(kinds=["pr_restacked"])
    item = core._packet(root)["landing"]
    if off_base:
        assert item["stage"] == "needs_you" and "not on the fetched project base origin/main" in item["reason"]
        assert core._packet(child)["landing"]["stage"] == "needs_you"
    else:
        assert item["stage"] == "submitted" and "confirming merge" in item["reason"]
        tick(stack)
        assert merges(gh) == [1, 2]
    assert core.store.verify() == []


def test_incomplete_rollup_retries_before_submission(stack, monkeypatch):
    cfg, core, home, gh, root, child = stack
    approve(stack, child)
    gh.prs[0]["statusCheckRollup"] = [{"name": f"job-{i}", "status": "QUEUED"} for i in range(100)]

    def unavailable(*args):
        raise ValueError("Missing page of checks")

    monkeypatch.setattr(landing.pr_checks, "_GitHub", unavailable)
    landing.run_once(cfg, core.store, home, cmd=gh)
    assert not merges(gh) and core._packet(root)["landing"]["stage"] == "waiting"
    gh.prs[0]["statusCheckRollup"] = []
    tick(stack)
    assert merges(gh) == [1, 2]


@pytest.mark.parametrize("complete", [False, True])
def test_landing_after_github_squashes(stack, complete):
    cfg, core, home, gh, root, parent = stack
    child = open_layer(cfg, core, home, gh, "top", parent)
    bottom, middle, top = gh.prs
    gh.squash(bottom)
    gh.squash(middle, stack=True)
    assert middle["baseRefName"] == bottom["headRefName"]
    if complete:
        gh.squash(top, stack=True)
        with pytest.raises(HandleError, match="already merged"):
            approve(stack, child)
        tick(stack)
        with pytest.raises(HandleError, match="already merged"):
            approve(stack, child)
        assert not merges(gh)
    else:
        top["baseRefName"] = "main"
        assert [pr["id"] for pr in approve(stack, child)["prs"]] == [child]
        tick(stack)
        assert merges(gh) == [3]
        assert git("rev-parse", "HEAD^", cwd=core._packet(child)["worktree"]).strip() == middle["mergeCommit"]["oid"]
    assert all(core._packet(pid)["state"] == "merged" for pid in (root, parent, child))
    assert core.store.verify() == []


def test_batch_lands_five_named_prs_with_shared_parent_and_one_refusal(stack, monkeypatch):
    from test_mcp_server import TOKENS, call, free_port, payload, serving

    cfg, core, home, gh, root, child = stack
    sibling = open_layer(cfg, core, home, gh, "sibling", root)
    other, another, invalid = [open_handoff(stack[:4], name) for name in ("other", "another", "joined")]
    core.store.append("run_joined", actor="human", subject=invalid)
    gh.prs[1]["statusCheckRollup"] = [{"name": "Optional style", "conclusion": "FAILURE"}]
    monkeypatch.setattr(landing, "run_cmd", lambda *a, timeout, **kw: gh(*a, **kw))
    cfg.tokens = dict(TOKENS)
    cfg.port = free_port()
    with serving(cfg, core):
        refs = [core._packet(child)["handle"], "#6", gh.prs[2]["url"], 1, "4", another]
        result = payload(call(cfg, "chief", "pr_land", {"id": refs}))
    assert [pr["id"] for pr in result["prs"]] == [root, child, sibling, other, another]
    assert result["prs"][1]["failed"] == ["Optional style"]
    refusal, = result["rejected"]
    assert refusal["ref"] == "#6" and "unjoined" in refusal["reason"]
    assert len(core.store.events(kinds=["pr_landing_approved"])) == 5
    core.store.rebuild_index()
    tick(stack)
    assert merges(gh) == [1, 2, 3, 4, 5]
    assert gh.prs[-1]["state"] == "OPEN" and core.store.verify() == []


def test_existing_parent_approval_waits_and_cannot_be_replaced(stack):
    cfg, core, home, gh, root, child = stack
    with agents.locked(home, f"thread-{root}"):
        first = approve(stack, root)
        assert "busy checkout" in first["prs"][0]["reason"]
        result = landing.queue(cfg, core, CHIEF.actor, [child, root, "#2"], cmd=gh)
        assert [pr["id"] for pr in result["prs"]] == [child]
        assert result["existing"][0]["existing"] == first["seq"]
        landing.run_once(cfg, core.store, home, cmd=gh)
        assert not merges(gh)
        core.pr_land_cancel(CHIEF, root)
    tick(stack)
    assert not merges(gh) and core._packet(child)["landing"]["stage"] == "needs_you"
    assert core.store.verify() == []


@pytest.mark.parametrize("action", ["finish", "cancel", "feedback", "outside"])
def test_busy_approval_does_not_block_other_prs(handoffs, action):
    cfg, core, home, gh = handoffs
    a, b = [open_handoff(handoffs, n) for n in ("one", "two")]
    with agents.locked(home, f"implementer-{a}"):
        result = landing.queue(cfg, core, CHIEF.actor, [a, b], cmd=gh)
        assert "busy checkout" in result["prs"][0]["reason"]
        core.store.rebuild_index()
        landing.run_once(cfg, core.store, home, cmd=gh)
        assert merges(gh) == [2]
        if action == "cancel":
            assert core.pr_land_cancel(CHIEF, "#1")["prs"] == [gh.prs[0]["url"]]
        elif action == "feedback":
            pr_feedback.request(cfg, core.store, home, a, "Please check again.", CHIEF.actor, cmd=gh)
        elif action == "outside":
            advance(core, a)
    core.store.rebuild_index()
    landing.run_once(cfg, core.store, home, cmd=gh)
    if action == "finish":
        assert merges(gh) == [2, 1]
    else:
        assert merges(gh) == [2]
        if action == "outside":
            assert "outside push" in core._packet(a)["landing"]["reason"]
        else:
            assert not core._packet(a)["landing"]
    assert core.store.verify() == []


def test_cli_confirms_multiple_current_heads_once_and_reports_failure(handoffs, monkeypatch, capsys):
    cfg, core, home, gh = handoffs
    a, b = [open_handoff(handoffs, n) for n in ("one", "two")]
    monkeypatch.setattr(landing, "run_cmd", lambda *a, timeout, **kw: gh(*a, **kw))
    prompts = []

    def confirm(prompt):
        prompts.append(prompt)
        advance(core, a)
        gh.prs[0]["statusCheckRollup"] = [{"context": "new-failure", "state": "FAILURE"}]
        return "yes"

    monkeypatch.setattr("builtins.input", confirm)
    assert cli.main(["land", "#1", "9999", gh.prs[1]["url"], b]) == 1
    output = capsys.readouterr()
    assert "9999" in output.err and len(prompts) == 1
    assert "new-failure" in output.out and output.out.count("Queued ·") == 2
    assert core._packet(a)["landing"]["head"] == gh.head(gh.prs[0]["headRefName"])
    landing.run_once(cfg, core.store, home, cmd=gh)
    assert merges(gh) == [1, 2] and core.store.verify() == []


def test_approve_mid_mechanical_rebase(handoffs):
    from shape_manipulator import restack

    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "one")
    commit_file(gh.repo, "base", "update")
    git("push", "origin", "main", cwd=gh.repo)

    def approve_during_push(argv, **kwargs):
        if argv[:2] == ["git", "push"]:
            assert "land" in snapshot(cfg)["packets"][0]["app_actions"]
            result = approve(handoffs, pid)
            assert "rebase" in result["prs"][0]["reason"]
            landing.run_once(cfg, core.store, home, cmd=gh)
            assert not merges(gh)
        return gh(argv, **kwargs)

    restack.request_rebase(cfg, core.store, home, pid, CHIEF.actor, cmd=approve_during_push)
    core.store.rebuild_index()
    landing.run_once(cfg, core.store, home, cmd=gh)
    assert merges(gh) == [1] and core.store.verify() == []


def test_legacy_approval_rebuilds_and_submits_once(handoffs):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "one")
    p = core._packet(pid)
    member = {k: p[k] for k in ("id", "handle", "pr_url", "branch")}
    member.update(head=p["pr_head"], failed=[])
    core.store.append("pr_landing_approved", actor=CHIEF.actor, subject=pid, payload={"base": "main", "prs": [member]})
    for _ in range(2):
        core.store.rebuild_index()
        landing.run_once(cfg, core.store, home, cmd=gh)
    assert merges(gh) == [1] and core.store.verify() == []


def test_approval_read_races_verification_or_feedback(handoffs):
    from shape_manipulator import restack

    cfg, core, home, gh = handoffs
    a, b = [open_handoff(handoffs, n) for n in ("one", "two")]
    commit_file(gh.repo, "base", "advance")
    git("push", "origin", "main", cwd=gh.repo)
    before = core._packet(a)["pr_head"]

    def interleave(argv, **kwargs):
        result = gh(argv, **kwargs)
        if argv[:4] == ["gh", "pr", "view", "1"]:
            restack.request_rebase(cfg, core.store, home, a, CHIEF.actor, cmd=gh)
        elif argv[:4] == ["gh", "pr", "view", "2"]:
            pr_feedback.request(cfg, core.store, home, b, "Please revise", CHIEF.actor, cmd=gh)
        return result

    result = landing.queue(cfg, core, CHIEF.actor, [a, b], cmd=interleave)
    assert [pr["id"] for pr in result["prs"]] == [a]
    assert result["rejected"][0]["ref"] == gh.prs[1]["url"]
    assert core._packet(a)["landing"]["head"] == gh.head(gh.prs[0]["headRefName"]) != before
    assert not core._packet(b)["landing"] and core._packet(b)["restack_job"]["kind"] == "feedback"
    core.store.rebuild_index()
    landing.run_once(cfg, core.store, home, cmd=gh)
    assert merges(gh) == [1] and core.store.verify() == []


def test_outside_push_stops_only_its_branch_in_batch(stack):
    cfg, core, home, gh, root, child = stack
    sibling = open_layer(cfg, core, home, gh, "sibling", root)
    other = open_handoff(stack[:4], "other")
    foreign = "https://gh/o/other/pull/2"
    result = landing.queue(cfg, core, CHIEF.actor, [child, sibling, foreign, other], cmd=gh)
    assert [pr["id"] for pr in result["prs"]] == [root, child, sibling, other]
    assert [error["ref"] for error in result["rejected"]] == [foreign]
    advance(core, child)
    core.store.rebuild_index()
    tick(stack)
    assert merges(gh) == [1, 3, 4]
    item = core._packet(child)["landing"]
    assert item["stage"] == "needs_you" and "outside push" in item["reason"]
    assert core.store.verify() == []


def test_confirmation_predating_cancellation_on_another_stack_member_is_stale(stack):
    cfg, core, home, gh, root, child = stack
    old = landing.preview(cfg, core.store, home, root, cmd=gh)
    approve(stack, child)
    core.pr_land_cancel(CHIEF, child)
    current = landing.preview(cfg, core.store, home, root, cmd=gh)
    for revision, seen in ((old["revision"], current["through_seq"]), (current["revision"], old["through_seq"])):
        with pytest.raises(PacketChanged):
            landing.approve(core, "human:app", current, revision, seen)
    assert not core._packet(root)["landing"] and core.store.verify() == []


def test_offline_confirmation_cannot_restore_parent_withdrawn_by_join(stack):
    cfg, core, home, gh, root, child = stack
    sibling = open_layer(cfg, core, home, gh, "sibling", root)
    first = approve(stack, child)
    offline = landing.preview(cfg, core.store, home, sibling, cmd=gh)
    assert offline["prs"][0]["existing"] == first["seq"]
    core.store.append("run_joined", actor="human", subject=child)
    core.store.rebuild_index()
    current = landing.preview(cfg, core.store, home, sibling, cmd=gh)
    with pytest.raises(PacketChanged):
        landing.approve(core, "human:app", current, offline["revision"], offline["through_seq"])
    assert not any(core._packet(pid)["landing"] for pid in (root, child, sibling))
    assert core.store.verify() == []


@pytest.mark.parametrize("outcome", [
    "retry", "accepted", "stale view", "outside", "target", "cancel", "unavailable", "auto-merge",
])
def test_lost_merge_response_reconciles_before_retry(handoffs, monkeypatch, outcome):
    cfg, core, home, gh = handoffs
    a, b = [open_handoff(handoffs, n) for n in ("one", "two")]
    first = approve(handoffs, a)
    approve(handoffs, b)
    prior = json.dumps(gh.prs[0])
    attempts = []

    def disconnect(argv, **kwargs):
        with agents.locked(home, "harvester"):
            assert not core.store.in_transaction
            if merge_number(argv) == 1:
                attempts.append(argv)
                if len(attempts) == 1:
                    if outcome in ("accepted", "stale view"):
                        gh(argv, **kwargs)
                    raise subprocess.TimeoutExpired(argv, 180)
            return gh(argv, **kwargs)

    landing.run_once(cfg, core.store, home, cmd=disconnect)
    assert core._packet(a)["landing"]["stage"] == "submitted"
    assert core._packet(b)["landing"]["stage"] == "confirmed"
    assert len(attempts) == 1
    if outcome == "outside":
        advance(core, a)
    elif outcome == "target":
        gh.prs[0]["baseRefName"] = "other"
    elif outcome == "cancel":
        assert core.pr_land_cancel(CHIEF, a)["state"] == "already submitted"
    elif outcome == "auto-merge":
        gh.prs[0]["autoMergeRequest"] = {"enabledAt": "now"}

    def unreadable(argv, **kwargs):
        if argv[:3] == ["gh", "pr", "view"]:
            if outcome == "stale view":
                return prior
            raise CommandError("HTTP 502")
        return disconnect(argv, **kwargs)

    monkeypatch.setattr(landing, "RETRY_AFTER", timedelta(0))
    store = Store(cfg.db_path)
    try:
        store.rebuild_index()
        if outcome in ("unavailable", "stale view"):
            landing.run_once(cfg, store, home, cmd=unreadable)
            assert core._packet(a)["landing"]["stage"] == ("waiting" if outcome == "stale view" else "submitted")
            assert len(attempts) == 1
        landing.run_once(cfg, store, home, cmd=disconnect)
        store.rebuild_index()
        landing.run_once(cfg, store, home, cmd=disconnect)
    finally:
        store.close()
    item = core._packet(a)["landing"]
    if outcome in ("retry", "unavailable", "accepted", "stale view"):
        assert item["stage"] == "confirmed" and item["seq"] == first["seq"]
        assert len(attempts) == (1 if outcome in ("accepted", "stale view") else 2)
        assert all(a == attempts[0] for a in attempts)
        assert merges(gh).count(1) == 1
        assert git("log", "--format=%s", "main", cwd=gh.repo).splitlines().count("PR 1") == 1
    else:
        assert len(attempts) == 1 and merges(gh) == [2]
        if outcome == "cancel":
            assert item is None
        else:
            assert item["stage"] == ("submitted" if outcome == "auto-merge" else "needs_you")
    assert core.store.verify() == []


def test_late_required_check_and_transient_read_do_not_stall_queue(handoffs, monkeypatch):
    cfg, core, home, gh = handoffs
    a, b = [open_handoff(handoffs, n) for n in ("one", "two")]
    pr = gh.prs[0]
    pr.update(mergeStateStatus="BLOCKED", required=[])
    approve(handoffs, a)
    approve(handoffs, b)

    def poll(argv, **kwargs):
        if argv[:3] == ["gh", "pr", "checks"]:
            raise CommandError("HTTP 503")
        return gh(argv, **kwargs)

    landing.run_once(cfg, core.store, home, cmd=poll)
    assert merges(gh) == [2] and "retry" in core._packet(a)["landing"]["reason"]
    landing.run_once(cfg, core.store, home, cmd=gh)
    since = core._packet(a)["landing"]["blocked_since"]
    core.store.rebuild_index()
    landing.run_once(cfg, core.store, home, cmd=poll)
    assert core._packet(a)["landing"]["blocked_since"] == since
    pr["required"] = [{"name": "late build", "bucket": "pending", "state": "IN_PROGRESS"}]
    monkeypatch.setattr(landing, "CHECK_GRACE", timedelta(0))
    landing.run_once(cfg, core.store, home, cmd=gh)
    item = core._packet(a)["landing"]
    assert "late build" in item["reason"] and "blocked_since" not in item
    pr.update(mergeStateStatus="CLEAN", required=[])
    landing.run_once(cfg, core.store, home, cmd=gh)
    assert merges(gh) == [2, 1] and core.store.verify() == []


@pytest.mark.parametrize("blocked", ["permission", "cancel", "checks"])
def test_conditional_put_rejection(handoffs, blocked):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "topic")
    approve(handoffs, pid)
    pr, = gh.prs

    def reject(argv, **kwargs):
        if merge_number(argv):
            assert core._packet(pid)["landing"]["stage"] == "submitted"
            if blocked == "permission":
                raise CommandError("access denied", stdout="HTTP/2.0 403 Forbidden\n\n{}")
            if blocked == "cancel":
                core.pr_land_cancel(CHIEF, pid)
            pr.update(mergeStateStatus="BLOCKED", required=[{"name": "unit", "bucket": "fail", "state": "FAILURE"}])
            raise CommandError("policy", stdout="HTTP/2.0 405 Method Not Allowed\n\n{}")
        return gh(argv, **kwargs)

    landing.run_once(cfg, core.store, home, cmd=reject)
    core.store.rebuild_index()
    landing.run_once(cfg, core.store, home, cmd=gh)
    p = core._packet(pid)
    assert not merges(gh)
    if blocked == "cancel":
        assert not p["landing"] and not p["restack_job"]
    elif blocked == "permission":
        assert p["landing"]["stage"] == "needs_you" and "access" in p["landing"]["reason"]
    else:
        assert p["landing"]["stage"] == "fixing" and p["restack_job"]["required"] == ["unit"]
    assert core.store.verify() == []


def test_legacy_submitted_requires_fresh_preflight_of_children(stack):
    cfg, core, home, gh, root, child = stack
    seq = approve(stack, child)["seq"]
    core.store.append("pr_landing_progress", actor="system:landing", subject=root,
                      payload={"approval_seq": seq, "stage": "submitted", "reason": "Confirming merge on GitHub"},
                      ts="2025-01-01T00:00:00Z")
    advance(core, child)
    core.store.rebuild_index()
    landing.run_once(cfg, core.store, home, cmd=gh)
    assert not merges(gh)
    assert all(core._packet(pid)["landing"]["stage"] == "needs_you" for pid in (root, child))
    assert core.store.verify() == []


def test_repeated_policy_rejections_share_one_grace_period(handoffs, monkeypatch):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "topic")
    approve(handoffs, pid)

    def rejected(argv, **kwargs):
        if merge_number(argv):
            raise CommandError("policy", stdout="HTTP/2 405\n\n{}")
        return gh(argv, **kwargs)

    landing.run_once(cfg, core.store, home, cmd=rejected)
    since = core._packet(pid)["landing"]["blocked_since"]
    core.store.rebuild_index()
    landing.run_once(cfg, core.store, home, cmd=rejected)
    assert core._packet(pid)["landing"]["blocked_since"] == since
    monkeypatch.setattr(landing, "CHECK_GRACE", timedelta(0))
    landing.run_once(cfg, core.store, home, cmd=rejected)
    item = core._packet(pid)["landing"]
    assert item["stage"] == "needs_you" and "10 minutes" in item["reason"]
    assert not merges(gh) and core.store.verify() == []


def mac_plan(cfg, pid):
    page = snapshot(cfg, view="live")
    packet = next(p for p in page["packets"] if p["id"] == pid)
    plan = packet["landing_preview"]
    assert plan["through_seq"] == page["through_seq"]
    assert plan["prs"][-1]["head"] == packet.get("pr_head")
    return plan


def confirm_mac(core, pid, plan):
    from shape_manipulator.app_actions import CALLER

    return core.pr_land(CALLER, pid, plan["revision"], seen_through=plan["through_seq"])


def test_mac_saved_path_offline_over_service_and_ssh(stack, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from starlette.testclient import TestClient
    from shape_manipulator import client_service
    from test_client_writes import decision, write_access

    cfg, core, home, gh, root, child = stack
    core.store.append("pr_checks_changed", actor="harvester", subject=root,
                      payload={"head": core._packet(root)["pr_head"], "failed": ["lint"]})
    monkeypatch.setenv("SM_ROOT", str(home.parent))
    reading, release = Event(), Event()

    def stalled_preview(argv, **kwargs):
        assert argv[:3] == ["gh", "pr", "view"]
        if reading.is_set():
            pytest.fail("Unexpected second GitHub lookup")
        reading.set()
        assert release.wait(10), "Confirmation blocked on the live preview"
        raise CommandError("offline")

    monkeypatch.setattr(landing, "run_cmd", stalled_preview)
    path = f"projects/instance/packets/{child}/decision"
    with TestClient(client_service.application(client_service.Settings()), base_url="http://127.0.0.1:8736/v1/") as client:
        client.headers.update(write_access(client)[0])
        view = client.get("projects/instance/snapshot").json()
        plan = next(p for p in view["packets"] if p["id"] == child)["landing_preview"]
        assert plan == mac_plan(cfg, child)
        assert [p["id"] for p in plan["prs"]] == [root, child]
        assert plan["prs"][0]["failed"] == ["lint"]
        body = decision(view["through_seq"], "land", revision=plan["revision"])
        with ThreadPoolExecutor(1) as pool:
            preview = pool.submit(client.get, f"projects/instance/packets/{child}/landing")
            try:
                assert reading.wait(5)
                result = client.post(path, json=body).json()
                assert not preview.done()
            finally:
                release.set()
            assert preview.result().status_code == 503
        assert result == {"applied": True, "state": "waiting", "seq": view["through_seq"] + 1}
        assert client.post(path, json=body, headers={"X-Sm-Replay": "1"}).json() == result
        assert len(core.store.events(kinds=["pr_landing_approved"])) == 1

        def offline(argv, **kwargs):
            assert not core.store.in_transaction and argv[:3] == ["gh", "pr", "view"]
            raise CommandError("offline")

        landing.run_once(cfg, core.store, home, cmd=offline)
        wait = core._packet(root)["landing"]
        assert wait["stage"] == "waiting" and "GitHub" in wait["reason"]
        assert "GitHub" in core._packet(child)["landing"]["reason"]
        cancel = decision(result["seq"], "cancel-landing")
        assert client.post(path, json=cancel).json()["state"] == "cancelled"
        assert client.post(path, json=body).json() == result
        assert client.post(path, json=dict(body, request_id="again")).json()["error"] == "stale_landing"
        assert not core._packet(root)["landing"] and not core._packet(child)["landing"]

    latest = mac_plan(cfg, child)
    assert cli.main(["decide", child, "land", "--revision", latest["revision"],
                     "--seen-through", str(latest["through_seq"])]) == 0
    core.store.rebuild_index()
    assert core._packet(child)["landing"]["reviewed_head"] == gh.prs[1]["headRefOid"]
    landing.run_once(cfg, core.store, home, cmd=gh)
    assert merges(gh) == [1, 2] and core.store.verify() == []


@pytest.mark.parametrize("problem,reason", [
    ("new parent", "parent"), ("closed", "closed"), ("retargeted", "target"),
    ("replaced", "identity"), ("extra PR", "one PR"), ("second branch", "one PR"), ("push", "outside push"),
])
def test_mac_worker_checks_whole_path_before_retrying_rebase(stack, problem, reason):
    cfg, core, home, gh, root, child = stack
    if problem == "new parent":
        # The snapshot omitted a parent that the store considered merged.
        core.store.append("packet_merged", actor="harvester", subject=root)
    core.store.append("pr_restack_pending", actor="harvester", subject=child,
                      payload={"attention": True, "note": "Retry this rebase"})
    plan = mac_plan(cfg, child)
    assert len(plan["prs"]) == (1 if problem == "new parent" else 2)
    confirm_mac(core, child, plan)
    if problem == "closed":
        gh.prs[0]["state"] = "CLOSED"
    elif problem == "retargeted":
        gh.prs[1]["baseRefName"] = "main"
    elif problem == "replaced":
        gh.prs[0]["url"] += "0"
    elif problem == "extra PR":
        gh.open_on(gh.prs[1]["headRefName"], gh.prs[1]["baseRefName"])
    elif problem == "second branch":
        checkout = Path(core._packet(child)["worktree"])
        git("branch", "second", cwd=checkout)
        git("push", "origin", "second", cwd=checkout)
        gh.open_on("second", gh.prs[1]["baseRefName"])
    elif problem == "push":
        advance(core, root)
    gh.calls.clear()
    landing.run_once(cfg, core.store, home, cmd=gh)
    stop = core._packet(child)["landing"]
    assert stop["stage"] == "needs_you" and reason in stop["reason"], stop
    assert not merges(gh) and not any("push" in a or "rebase" in a or "edit" in a for a in gh.calls)
    assert not core.store.events(kinds=["pr_rebase_requested"])
    assert core.store.verify() == []


@pytest.mark.parametrize("verified", [True, False])
def test_mac_approval_follows_only_proven_push_since_display(handoffs, verified):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "topic")
    p = core._packet(pid)
    plan = mac_plan(cfg, pid)
    advance(core, pid)
    head = gh.head(p["branch"])
    event = {"outcome": "fixed", "pr_url": p["pr_url"], "branch": p["branch"], "result": head,
             "lease": p["pr_head"], "push_path": [p["pr_head"] if verified else "a" * 40, head]}
    core.store.append("pr_feedback_finished", actor="harvester", subject=pid, payload=event)
    assert core._packet(pid)["pr_head"] == head != p["pr_head"]
    confirm_mac(core, pid, plan)
    core.store.rebuild_index()
    item = core._packet(pid)["landing"]
    assert item["reviewed_head"] == p["pr_head"]
    assert item["head"] == (head if verified else p["pr_head"])
    landing.run_once(cfg, core.store, home, cmd=gh)
    assert merges(gh) == ([1] if verified else [])
    if not verified:
        assert "outside push" in core._packet(pid)["landing"]["reason"]
    assert core.store.verify() == []


def test_mac_approval_follows_sm_rebase_between_display_and_delivery(handoffs):
    from shape_manipulator import restack

    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "topic")
    plan = mac_plan(cfg, pid)
    shown = plan["prs"][0]["head"]
    commit_file(gh.repo, "base", "advance")
    git("push", "origin", "main", cwd=gh.repo)
    restack.request_rebase(cfg, core.store, home, pid, CHIEF.actor, cmd=gh)
    rebased = core._packet(pid)["pr_head"]
    assert rebased != shown
    confirm_mac(core, pid, plan)
    item = core._packet(pid)["landing"]
    assert item["reviewed_head"] == shown and item["head"] == rebased
    landing.run_once(cfg, core.store, home, cmd=gh)
    assert merges(gh) == [1] and core.store.verify() == []


def test_mac_live_review_of_missing_and_changed_heads(handoffs):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "topic")
    p = core._packet(pid)
    core.store.append("pr_opened", actor="harvester", subject=pid,
                      payload={k: p[k] for k in ("pr_url", "branch", "pr_state")})
    missing = mac_plan(cfg, pid)
    assert missing["revision"] is None
    live = landing.preview(cfg, core.store, home, pid, cmd=gh)
    advance(core, pid)
    current = landing.preview(cfg, core.store, home, pid, cmd=gh)
    assert current["review_revision"] != live["review_revision"]
    confirm_mac(core, pid, dict(missing, revision=live["review_revision"]))
    assert core._packet(pid)["landing"]["head"] == p["pr_head"]
    landing.run_once(cfg, core.store, home, cmd=gh)
    assert not merges(gh) and core._packet(pid)["landing"]["stage"] == "needs_you"
    fresh = landing.preview(cfg, core.store, home, pid, cmd=gh)
    confirm_mac(core, pid, dict(fresh, revision=fresh["review_revision"]))
    landing.run_once(cfg, core.store, home, cmd=gh)
    assert merges(gh) == [1] and core.store.verify() == []


@pytest.mark.parametrize("change", ["feedback", "join", "approval", "head", "order", "project"])
def test_mac_refuses_obsolete_or_mismatched_path(stack, change):
    cfg, core, home, gh, root, child = stack
    plan = mac_plan(cfg, child)
    if change == "feedback":
        pr_feedback.request(cfg, core.store, home, root, "Please check this", CHIEF.actor, cmd=gh)
    elif change == "join":
        core.store.append("run_joined", actor="human", subject=root)
    elif change == "approval":
        confirm_mac(core, root, mac_plan(cfg, root))
        core.pr_land_cancel(CHIEF, root)
    elif change == "head":
        plan["revision"] = plan["revision"].replace(plan["prs"][0]["head"], "1" * 40)
    elif change == "order":
        prefix, a, b = plan["revision"].rsplit(".", 2)
        plan["revision"] = ".".join([prefix, b, a])
    else:
        cfg.project["base_branch"] = "different"
    with pytest.raises(PacketChanged):
        landing.approve_review(cfg, core, "human:app", child, plan["revision"], plan["through_seq"])
    assert not core._packet(child)["landing"] and not merges(gh)


def test_mac_cancellation_after_submission_reports_github_and_replays(handoffs, monkeypatch):
    from starlette.testclient import TestClient
    from shape_manipulator import client_service
    from test_client_writes import decision, write_access

    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "topic")
    result = confirm_mac(core, pid, mac_plan(cfg, pid))
    body = decision(result["seq"], "cancel-landing")

    def lost(argv, **kwargs):
        if merge_number(argv):
            raise CommandError("lost response")
        return gh(argv, **kwargs)

    landing.run_once(cfg, core.store, home, cmd=lost)
    assert core._packet(pid)["landing"]["stage"] == "submitted"
    monkeypatch.setenv("SM_ROOT", str(home.parent))
    path = f"projects/instance/packets/{pid}/decision"
    with TestClient(client_service.application(client_service.Settings()), base_url="http://127.0.0.1:8736/v1/") as client:
        client.headers.update(write_access(client)[0])
        receipt = client.post(path, json=body).json()
        assert receipt == {"state": "already submitted", "applied": True}
        assert client.post(path, json=body).json() == receipt
    assert len(core.store.events(kinds=["pr_landing_cancelled"])) == 1
    assert core._packet(pid)["landing"]["stage"] == "submitted"
    assert core.store.verify() == []
