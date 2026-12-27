"""Real worktrees and squash commits, with only the GitHub and Codex transports faked."""

import json

import pytest

from shape_manipulator import agents, cli, codex_app, landing, launchd, pr_feedback
from shape_manipulator.core import HandleError, PacketChanged, holds_handoff_lane
from shape_manipulator.dispatch import CommandError, dispatch_once, run_cmd
from shape_manipulator.harvest import harvest_once
from shape_manipulator.merge_stack import merge_stack
from shape_manipulator.overview import snapshot
from shape_manipulator.store import Store

from test_dispatch_harvest import CHIEF, Writer, git, world
from test_restack import advance, commit_file, handoffs, open_handoff, open_layer, push_head, stack, tick


@pytest.fixture(autouse=True)
def no_launchd(monkeypatch):
    monkeypatch.setattr(launchd, "kick_worker", lambda *args: None)


def approve(env, pid):
    cfg, core, home, gh = env[:4]
    plan = landing.preview(cfg, core.store, home, pid, cmd=gh)
    return landing.approve(core, CHIEF.actor, plan, plan["revision"])


def merges(gh):
    return [int(a[3]) for a in gh.calls if a[:3] == ["gh", "pr", "merge"]]


@pytest.mark.parametrize("count", [1, 2, 3])
def test_land_ancestors_only(stack, count):
    cfg, core, home, gh, root, child = stack
    top = open_layer(cfg, core, home, gh, "top", child)
    ids = [root, child, top]
    result = approve(stack, ids[count-1])
    assert [p["id"] for p in result["prs"]] == ids[:count]
    assert not merges(gh)
    with pytest.raises(CommandError, match="already has a landing"):
        merge_stack(cfg, core.store, home, root, cmd=gh)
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
def test_single_approval(handoffs, surface, monkeypatch, capsys):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "topic")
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
    harvest_once(cfg, core.store, home, cmd=gh, write_completion=Writer())
    assert core._packet(pid)["state"] == "merged"
    assert core.pr_land_cancel(CHIEF, pid)["state"] == "already merged"
    assert merges(gh) == [1] and not core.store.events(kinds=["pr_check_fix_requested"])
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


def test_new_commit_invalidates_approval_and_preview(stack, monkeypatch):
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
    assert core.store.verify() == []


def test_feedback_with_parent_already_submitted(stack):
    cfg, core, home, gh, root, child = stack
    approve(stack, child)

    def delay(argv, **kwargs):
        if argv[:3] == ["gh", "pr", "merge"]:
            assert argv[3] == "1"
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
        if argv[:3] == ["gh", "pr", "merge"]:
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
            data = [{"name": "unit", "bucket": "fail" if failed else "pending", "state": "PENDING"}]
            raise CommandError("gh pr checks", returncode=1 if failed else 8, stdout=json.dumps(data))
        return gh(argv, **kwargs)

    landing.run_once(cfg, core.store, home, cmd=run)
    item = core._packet(b)["landing"]
    assert item["stage"] == ("needs_you" if failed else "waiting") and "unit" in item["reason"]
    if not failed:
        assert not merges(gh)
        gh.prs[1]["mergeStateStatus"] = "CLEAN"
        landing.run_once(cfg, core.store, home, cmd=run)
    assert merges(gh) == ([1] if failed else [2, 1])
    assert core.store.verify() == []


def test_conflict_resumes_without_approval(handoffs, monkeypatch):
    cfg, core, home, gh = handoffs
    a, b = [open_handoff(handoffs, n) for n in ("one", "two")]
    commit_file(gh.repo, "one", "new base")
    git("push", "origin", "main", cwd=gh.repo)
    gh.prs[0].update(mergeStateStatus="DIRTY", mergeable="CONFLICTING")
    approve(handoffs, a)
    approve(handoffs, b)
    harvest_once(cfg, core.store, home, cmd=gh, write_completion=Writer())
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
    harvest_once(cfg, core.store, home, cmd=gh, write_completion=Writer())
    assert "waiting to verify" in dispatch_once(cfg, core.store, home, cmd=gh)
    core.store.rebuild_index()
    harvest_once(cfg, core.store, home, cmd=gh, write_completion=Writer())
    assert merges(gh) == [2, 1]
    assert "conflict" in core.store.events(kinds=["packet_merged"])[-1].payload["completion"]["summary"]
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
        assert client.post(path + "/decision", json=body).json() == {"error": "stale_packet"}
        plan = client.get(path + "/landing").json()
        body = decision(seq, "land", revision=plan["revision"], request_id="confirm")
        result = client.post(path + "/decision", json=body).json()
        assert result == {"state": "waiting", "applied": True, "seq": seq + 1}
        assert snapshot(cfg)["packets"][0]["app_actions"] == ["cancel-landing"]
        cancel = decision(seq + 1, "cancel-landing")
        assert client.post(path + "/decision", json=cancel).json()["state"] == "cancelled"
        assert client.post(path + "/decision", json=body).json() == result
        assert core._packet(pid)["landing"] is None
        body.update(request_id="again", seen_through=core.store.max_seq())
        assert client.post(path + "/decision", json=body).json()["state"] == "waiting"
        harvest_once(cfg, core.store, home, cmd=gh, write_completion=Writer())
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
    harvest_once(cfg, core.store, home, cmd=gh, write_completion=Writer())
    assert core._packet(pid)["restack_job"]["stage"] == "queued"
    approve(handoffs, pid)
    assert not core._packet(pid)["restack_job"]
    gh.prs[0]["mergeable"] = "UNKNOWN"
    harvest_once(cfg, core.store, home, cmd=gh, write_completion=Writer())
    assert not core._packet(pid)["restack_job"] and not merges(gh)
    core.pr_land_cancel(CHIEF, pid)
    harvest_once(cfg, core.store, home, cmd=gh, write_completion=Writer())
    assert core._packet(pid)["restack_job"]["stage"] == "queued" and core.store.verify() == []


def test_join_and_foreground_exclusion(stack):
    cfg, core, home, gh, root, child = stack
    with agents.locked(home, f"merge-stack-{root}"), pytest.raises(HandleError, match="merge-stack"):
        approve(stack, child)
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


def test_restart_with_lagging_merge_and_open_github_reads(stack):
    cfg, core, home, gh, root, child = stack
    approve(stack, root)
    calls = []

    def delay(argv, **kwargs):
        if argv[:3] == ["gh", "pr", "merge"]:
            assert not calls
            calls.append(argv)
            return ""
        return gh(argv, **kwargs)

    for _ in range(2):
        core.store.rebuild_index()
        landing.run_once(cfg, core.store, home, cmd=delay)
        assert len(calls) == 1 and core._packet(root)["landing"]["stage"] == "submitted"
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


def test_chief_mcp_revision_and_cancel(handoffs, monkeypatch):
    from test_mcp_server import TOKENS, call, free_port, payload, serving

    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "via-chief")
    cfg.tokens = dict(TOKENS)
    cfg.port = free_port()
    monkeypatch.setattr(landing, "run_cmd", lambda *a, timeout, **kw: gh(*a, **kw))
    with serving(cfg, core):
        plan = payload(call(cfg, "chief", "pr_land_preview", {"id": pid}))
        request = {"id": pid, "revision": plan["revision"]}
        assert call(cfg, "shaper", "pr_land", request).is_error
        assert payload(call(cfg, "chief", "pr_land", request))["state"] == "waiting"
        assert payload(call(cfg, "chief", "pr_land_cancel", {"id": pid}))["state"] == "cancelled"
        assert payload(call(cfg, "chief", "pr_land", request))["state"] == "waiting"
    tick((*handoffs, None, None))
    assert merges(gh) == [1] and core.store.verify() == []
