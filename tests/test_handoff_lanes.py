"""Ordinary and urgent hand-offs share a dispatcher. Each owns its checkout, turn and outcome."""

import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import Mock

import pytest

from shape_manipulator import agents, cli, codex_app, config, dispatch, restack, upgrade, upgrade_pending
from shape_manipulator.core import holds_handoff_lane
from shape_manipulator.harvest import harvest_once
from shape_manipulator.overview import snapshot

from test_dispatch_harvest import (
    CHIEF, SHAPER, FakeGh, Writer, app_world, approve, ask_format, git, propose, queue_answer, work_on, world,
)
from test_restack import StackGitHub, commit_file, open_handoff


@pytest.mark.parametrize("invalid", [True, False, "2", 2.0, 0, -1])
def test_load_rejects_invalid_lane_count(world, invalid):
    _, _, home, _ = world
    path = home / "config.toml"
    with config.edit_config(path) as doc:
        doc["policy"]["handoff_lanes"] = invalid
    with pytest.raises(ValueError, match="policy.handoff_lanes must be a positive integer"):
        config.load(path)


def test_lane_policy_edits_are_validated_before_save(world, capsys):
    _, core, home, _ = world
    path = home / "config.toml"
    assert core.config_view(CHIEF)["policy"]["handoff_lanes"] == 1
    assert cli.main(["config", "policy.handoff_lanes", "3"]) == 0
    assert core.config_view(CHIEF)["policy"]["handoff_lanes"] == 3
    before = path.read_bytes()
    for value in ("true", "1.0", '"2"', "-1", "0"):
        assert cli.main(["config", "policy.handoff_lanes", value]) == 1
        assert "positive integer" in capsys.readouterr().err
        assert path.read_bytes() == before
    error = 'policy.handoff_lanes above 1 requires project.merge_policy = "review"'
    assert cli.main(["config", "merge_policy", "auto"]) == 1
    assert error in capsys.readouterr().err and path.read_bytes() == before
    assert cli.main(["config", "policy.handoff_lanes", "1"]) == 0
    assert cli.main(["config", "merge_policy", "auto"]) == 0
    before = path.read_bytes()
    assert cli.main(["config", "policy.handoff_lanes", "2"]) == 1
    assert error in capsys.readouterr().err and path.read_bytes() == before
    with config.edit_config(path) as doc:
        doc["policy"]["handoff_lanes"] = 2
    with pytest.raises(ValueError, match=error):
        config.load(path)


def test_bulk_edits_and_upgrade_preserve_lane_policy(monkeypatch):
    homes = [config.root() / name for name in ("a", "sm-dev")]
    paths = [home / "config.toml" for home in homes]
    for path in paths:
        config.init(path)
    assert cli.main(["-i", "a", "config", "merge_policy", "auto"]) == 0
    before = [path.read_bytes() for path in paths]
    assert cli.main(["config", "--all-instances", "policy.handoff_lanes", "2"]) == 1
    assert [path.read_bytes() for path in paths] == before
    assert cli.main(["-i", "sm-dev", "config", "policy.handoff_lanes", "3"]) == 0
    before = [path.read_bytes() for path in paths]
    assert cli.main(["config", "--all-instances", "merge_policy", "auto"]) == 1
    assert [path.read_bytes() for path in paths] == before
    monkeypatch.setattr(agents, "is_app_server", lambda cfg: False)
    assert upgrade._prepare(homes[1], wait=True) == 0
    assert config.load(paths[1]).merge_policy == "review"


@pytest.fixture
def lanes(world):
    cfg, core, home, repo = app_world(world)
    cfg.policy["handoff_lanes"] = 3
    cfg.implementer = {"model": "test", "reasoning_effort": "low", "service_tier": "default"}
    (home / "config.toml").write_text(config.render(cfg))
    return cfg, core, home, repo


@pytest.mark.parametrize("count", [1, 3])
def test_fast_lane_and_explicit_urgency_run_beside_full_ordinary_lanes(lanes, count):
    cfg, core, home, _ = lanes
    cfg.policy["handoff_lanes"] = count
    (home / "config.toml").write_text(config.render(cfg))
    store = core.store
    ordinary = [approve(core) for _ in range(count)]
    waiting, next_up = approve(core), approve(core)
    fast = core.fast_track(CHIEF, "now", "Fast", "S", "## Goal\nx")["packet_id"]
    explicit = approve(core)
    started = {pid: Event() for pid in [*ordinary, waiting, next_up, fast, explicit]}
    finish = {pid: Event() for pid in started}

    def run(_, plan):
        pid = plan.subject
        assert plan.cwd.parent.name == pid
        assert not started[pid].is_set()
        started[pid].set()
        assert finish[pid].wait(20)
        return agents.RunResult(plan.run_id, 0, "Which format?", 1)

    with ThreadPoolExecutor(1) as pool:
        worker = pool.submit(dispatch.dispatch_once, cfg, store, home, cmd=FakeGh(), run_agent=run, drain=True)
        try:
            assert all(started[pid].wait(10) for pid in ordinary)
            original = [core._packet(pid)["run_id"] for pid in ordinary]
            core.packet_prioritize(CHIEF, next_up, run_next=True)
            core.packet_review(SHAPER, fast, "clear", "Ready")
            core.packet_prioritize(CHIEF, explicit, urgent=True)
            assert started[fast].wait(10) and started[explicit].wait(10)
            assert [core._packet(pid)["run_id"] for pid in ordinary] == original
            assert all(holds_handoff_lane(store, pid) for pid in ordinary)
            assert not any(holds_handoff_lane(store, pid) for pid in (fast, explicit))
            assert dispatch._free_lanes(store, count) == 0
            assert all(core._packet(pid)["state"] == "approved" for pid in (waiting, next_up))
            finish[ordinary[0]].set()
            assert started[next_up].wait(10) and not started[waiting].is_set()
            assert holds_handoff_lane(store, next_up) and not core._packet(next_up)["urgent"]
            assert all(core._packet(pid)["state"] == "running" for pid in (fast, explicit))
        finally:
            for release in finish.values():
                release.set()
        worker.result(timeout=15)
    assert sorted(e.subject for e in store.events(kinds=["run_started"])) == sorted(started)
    assert store.verify() == []


def test_urgent_reply_wakes_and_resumes_while_ordinary_lane_is_busy(world, monkeypatch):
    cfg, core, home, _ = app_world(world)
    store, gh = core.store, FakeGh()
    urgent = approve(core, urgent=True)
    dispatch.dispatch_once(cfg, store, home, cmd=gh, run_agent=ask_format)
    busy = approve(core)
    store.append("run_started", actor="dispatcher", subject=busy)
    wakes = []
    monkeypatch.setattr(dispatch.launchd, "kick_dispatcher", wakes.append)
    queue_answer(core, urgent)
    assert wakes == [home]
    label = "Answered · ready to resume"
    assert core.status(CHIEF)["awaiting_resume"][0]["reply_label"] == label
    assert label in cli.board(cfg, store, home)
    store.rebuild_index()

    def resume(_, plan):
        assert plan.reply.thread_id == urgent and plan.task == "CSV"
        assert not holds_handoff_lane(store, urgent) and holds_handoff_lane(store, busy)
        return agents.RunResult(plan.run_id, 0, "Which delimiter?", 1, thread_id=urgent)

    dispatch.dispatch_once(cfg, store, home, cmd=gh, run_agent=resume)
    assert [e.subject for e in store.events(kinds=["run_resumed"])] == [urgent]
    assert store.verify() == []


@pytest.mark.parametrize("urgent_job", [True, False])
@pytest.mark.parametrize("kind", ["reply", "feedback"])
def test_busy_harvest_only_reserves_a_lane_for_an_ordinary_job(world, kind, urgent_job):
    cfg, core, home, _ = app_world(world)
    store = core.store
    pid = approve(core, urgent=urgent_job)
    if kind == "reply":
        dispatch.dispatch_once(cfg, store, home, cmd=FakeGh(), run_agent=ask_format)
        queue_answer(core, pid)
    else:
        store.append("pr_opened", actor="dispatcher", subject=pid, payload={"branch": "topic"})
        store.append("pr_feedback_requested", actor="human:chief", subject=pid,
                     payload={"job": {"stage": "queued", "kind": "feedback"}})
    ordinary, fast = approve(core), approve(core, urgent=True)
    with agents.locked(home, "harvester"):
        claim = dispatch._claim_next(cfg, store, home, "dispatcher", set(), ())
        assert claim.packet["id"] == fast and dispatch._free_lanes(store, 1) == 1
        claim = dispatch._claim_next(cfg, store, home, "dispatcher", {fast}, ())
        if urgent_job:
            assert claim.packet["id"] == ordinary
        else:
            assert claim is None
    job = dispatch._claim_next(cfg, store, home, "dispatcher", {ordinary, fast}, ())
    assert job.packet["id"] == pid and holds_handoff_lane(store, pid) != urgent_job
    assert dispatch._free_lanes(store, 1) == 0


@pytest.mark.parametrize("urgent_first", [True, False])
def test_auto_independent_start_and_two_squash_merges(world, urgent_first):
    cfg, core, home, repo = app_world(world)
    cfg.project["merge_policy"] = "auto"
    store, gh = core.store, StackGitHub(repo)
    env = (cfg, core, home, gh)
    first = open_handoff(env, "first", urgent=urgent_first)
    assert core._packet(first)["state"] == "merge_blocked"
    second = open_handoff(env, "second", urgent=not urgent_first)
    assert core._packet(second)["state"] == "merge_blocked"
    assert core._packet(first)["worktree"] != core._packet(second)["worktree"]
    assert cfg.handoff_lanes == 1 and dispatch._free_lanes(store, 1) == 0
    waiting = approve(core)
    assert dispatch.next_packet(store) is None
    for pr in reversed(gh.prs):
        gh.squash(pr)
    writer = Writer()
    harvest_once(cfg, store, home, cmd=gh, write_completion=writer)
    assert writer.calls == [(first, [gh.prs[0]["url"]]), (second, [gh.prs[1]["url"]])]
    assert all(core._packet(pid)["state"] == "merged" for pid in (first, second))
    assert dispatch.next_packet(store)["id"] == waiting and store.verify() == []


def test_dispatch_fills_review_lanes_and_steers_each_turn(lanes, monkeypatch):
    cfg, core, home, _ = lanes
    gh = FakeGh()
    # Creation order differs from go order. The first go is for a waiting child.
    fourth, parent, first, third = [propose(core) for _ in range(4)]
    child = propose(core, builds_on=parent)
    order = [first, parent, third, fourth]
    messages = {first: "Use the dark palette", parent: "Add the export switch"}
    for pid in [child, *order]:
        core.packet_decide(CHIEF, pid, "go", note=f"Guidance for {core._packet(pid)['handle']}")
    started = {pid: Event() for pid in [*order, child]}
    finish = {pid: Event() for pid in started}

    def run_thread(argv, *, cwd, on_thread_started, steering, task, **kwargs):
        pid = cwd.parent.name
        thread, turn = f"thread-{pid}", f"turn-{pid}"
        on_thread_started(thread, {})
        steering.open(turn)
        started[pid].set()
        assert finish[pid].wait(15)
        if pid in (first, parent):
            # Request IDs are local to a connection and deliberately collide.
            server = Mock()
            server.start_request.return_value = 1
            steering.poll(turn, server)
            method, params = server.start_request.call_args.args
            assert (method, params["threadId"], params["expectedTurnId"]) == ("turn/steer", thread, turn)
            assert params["input"] == [{"type": "text", "text": messages[pid]}]
            steering.acknowledge({"id": 1, "result": {"turnId": turn}})
        steering.close("finished")
        branch = core._packet(pid)["owned_branch"] or f"feature/{pid}"
        if pid == child:
            assert task.endswith(f"Open your PR against `feature/{parent}` and leave it for a human to review and merge.\n")
        work_on(cwd, branch, name=f"{pid}.txt")
        git("push", "origin", branch, cwd=cwd)
        gh.open(branch)
        return codex_app.ThreadResult(0, "Opened PR", 1, thread_id=thread, turn_id=turn)

    monkeypatch.setattr(codex_app, "run_thread", run_thread)
    monkeypatch.setattr(dispatch, "dispatch_once", partial(dispatch.dispatch_once, cmd=gh))
    store = core.store
    with ThreadPoolExecutor(1) as executor:
        worker = executor.submit(cli.main, ["dispatch", "--once"])
        try:
            assert all(started[pid].wait(10) for pid in order[:3])
            assert [e.subject for e in store.events(kinds=["packet_queued"])] == order[:3]
            assert core._packet(child)["state"] == core._packet(fourth)["state"] == "approved"
            for view in (snapshot(cfg)["packets"], core.status(CHIEF)["in_flight"]):
                assert {p["id"] for p in view if p["state"] == "running"} == set(order[:3])
            core.guidance_add(CHIEF, first, messages[first])
            core.run_steer(SHAPER, parent, messages[parent])
            finish[first].set()
            assert started[fourth].wait(10) and core._packet(first)["state"] == "pr_open"
            assert core._packet(child)["state"] == "approved"
            finish[parent].set()
            assert started[child].wait(10) and core._packet(parent)["state"] == "pr_open"
        finally:
            for signal in finish.values():
                signal.set()
        assert worker.result(timeout=20) == 0
    assert [e.subject for e in store.events(kinds=["packet_queued"])] == [*order, child]
    for pid in started:
        p = core._packet(pid)
        assert p["state"] == "pr_open" and Path(p["worktree"]).parent.name == pid
        view = core.handoff_run(CHIEF, pid)
        assert f"Guidance for {p['handle']}" in view["instructions"] and view["run_id"] == p["run_id"]
        if pid in (first, parent):
            steer, = core.packet_get(CHIEF, pid)["steers"]
            assert (steer["turn_id"], steer["status"]) == (f"turn-{pid}", "delivered")
    assert store.verify() == []


def test_conflict_claim_is_independent_of_reply_feedback_and_approval_order(lanes):
    cfg, core, home, _ = lanes
    store, gh = core.store, FakeGh()
    a, b = approve(core), approve(core)
    for _ in (a, b):
        dispatch.dispatch_once(cfg, store, home, cmd=gh, run_agent=ask_format)
    queue_answer(core, b)
    queue_answer(core, a)
    conflict = approve(core)
    store.append("pr_opened", actor="dispatcher", subject=conflict, payload={"branch": "feature"})
    store.append("pr_restack_pending", actor="harvester", subject=conflict,
                 payload={"job": {"stage": "conflict", "base_branch": "main"}})
    feedback = approve(core)
    store.append("pr_opened", actor="dispatcher", subject=feedback, payload={"branch": "feedback"})
    store.append("pr_feedback_requested", actor="human:chief", subject=feedback,
                 payload={"job": {"stage": "queued", "kind": "feedback"}})
    urgent, ordinary = approve(core, urgent=True), approve(core)
    active, attempted = set(), set()
    for pid in (conflict, b, a, feedback, urgent):
        claim = dispatch._claim_next(cfg, store, home, "dispatcher", active, attempted)
        assert claim.packet["id"] == pid
        active.add(pid)
        if claim.amendment:
            attempted.add(claim.amendment["seq"])
    assert dispatch._claim_next(cfg, store, home, "dispatcher", active, attempted) is None
    store.append("run_blocked", actor="dispatcher", subject=a)
    assert dispatch._claim_next(cfg, store, home, "dispatcher", active, attempted).packet["id"] == ordinary


@pytest.mark.parametrize("count", [1, 3])
def test_three_conflicts_run_beside_full_lanes_and_refill_independently(lanes, count, monkeypatch):
    cfg, core, home, repo = lanes
    cfg.policy["handoff_lanes"] = count
    (home / "config.toml").write_text(config.render(cfg))
    store, gh = core.store, StackGitHub(repo)
    conflicts = [open_handoff((cfg, core, home, gh), f"topic-{i}", file="shared") for i in range(4)]
    commit_file(repo, "shared", "new base")
    git("push", "origin", "main", cwd=repo)
    handoffs = [approve(core) for _ in range(count)]
    waiting = approve(core)
    started = {pid: Event() for pid in [*handoffs, waiting, *conflicts]}
    finish = {pid: Event() for pid in started}

    def hold(plan):
        pid = plan.subject
        assert not started[pid].is_set()
        started[pid].set()
        assert finish[pid].wait(30)
        return agents.RunResult(plan.run_id, 0, "Done", 1)

    def resolve(plan, **kwargs):
        pid = plan.subject
        assert pid in conflicts and not holds_handoff_lane(store, pid)
        assert core._packet(pid)["restack_job"]["stage"] == "agent"
        for lock in (f"thread-{pid}", f"implementer-{pid}"):
            with pytest.raises(agents.LockBusy), agents.locked(home, lock):
                pass
        plan.reply.before_send()
        return hold(plan)

    monkeypatch.setattr(codex_app, "latest_completed_turn", lambda *args: "kickoff")
    monkeypatch.setattr(agents, "execute_app_thread", resolve)
    with ThreadPoolExecutor(1) as pool:
        dispatcher = pool.submit(dispatch.dispatch_once, cfg, store, home, cmd=gh,
                                 run_agent=lambda _, plan: hold(plan), drain=True)
        try:
            assert all(started[pid].wait(10) for pid in handoffs)
            for pid in conflicts:
                note = restack.request_rebase(cfg, store, home, pid, "human:chief", cmd=gh)
            assert "conflict limit reached (3 at once)" in note
            assert all(started[pid].wait(10) for pid in conflicts[:3])
            fourth = conflicts[-1]
            assert not started[fourth].is_set() and not started[waiting].is_set()
            assert core.packet_get(CHIEF, fourth)["restack_note"] == note
            assert note in cli.board(cfg, store, home)
            assert next(p for p in snapshot(cfg)["packets"] if p["id"] == fourth)["restack_note"] == note
            assert dispatch._free_lanes(store, count) == 0

            finish[conflicts[1]].set()
            assert started[fourth].wait(10) and not started[waiting].is_set()
            assert "Agent is resolving" in core._packet(fourth)["restack_note"]
            assert core._packet(conflicts[1])["restack_job"]["stage"] == "verify"
            assert all(core._packet(pid)["state"] == "running" for pid in handoffs)
            finish[handoffs[0]].set()
            assert started[waiting].wait(10)
            assert all(core._packet(pid)["restack_job"]["stage"] == "agent"
                       for pid in conflicts if pid != conflicts[1])
        finally:
            for signal in finish.values():
                signal.set()
        dispatcher.result(timeout=15)
    assert store.verify() == []


@pytest.mark.parametrize("urgent", [False, True])
def test_restart_reconciles_all_interrupted_kickoffs(lanes, monkeypatch, urgent):
    cfg, core, home, _ = lanes
    if urgent:
        cfg.policy["handoff_lanes"] = 1
        (home / "config.toml").write_text(config.render(cfg))
    gh, store = FakeGh(), core.store
    first, second, live = approve(core, urgent=urgent), approve(core, urgent=urgent), approve(core)
    barrier = Barrier(3)

    def crash(argv, *, cwd, on_thread_started, **kwargs):
        pid = cwd.parent.name
        on_thread_started(pid, {})
        if pid != second:
            work_on(cwd, f"feature/{pid}", name=f"{pid}.txt")
            gh.open(f"feature/{pid}")
        barrier.wait(timeout=10)
        raise RuntimeError("lost dispatcher")

    monkeypatch.setattr(codex_app, "run_thread", crash)
    with pytest.raises(RuntimeError, match="lost dispatcher"):
        dispatch.dispatch_once(cfg, store, home, cmd=gh, drain=True)
    assert all(core._packet(pid)["state"] == "running" for pid in (first, second, live))
    server = Mock()
    server.request.return_value = {"thread": {"turns": [{"id": "question", "status": "completed",
        "items": [{"type": "agentMessage", "text": "Which default?"}]}]}}
    monkeypatch.setattr(dispatch, "AppServer", lambda *args, **kw: server)
    # A surviving worker keeps its original lane. Recovery must settle its
    # peers and dispatch fresh work before that worker releases its lock.
    fresh = approve(core, urgent=urgent)
    if urgent:
        # Recover an interrupted urgent startup beside a surviving ordinary turn.
        store.append("packet_queued", actor="dispatcher:stopped", subject=fresh)
        store.rebuild_index()
    new_turn = Event()
    def run(_, plan):
        assert plan.subject == fresh and core._packet(live)["state"] == "running"
        new_turn.set()
        return agents.RunResult(plan.run_id, 0, "Fresh question", 1)
    with ThreadPoolExecutor(1) as workers:
        with agents.locked(home, f"implementer-{live}"):
            restarted = workers.submit(dispatch.dispatch_once, cfg, store, home, cmd=gh, run_agent=run, drain=True)
            assert new_turn.wait(10)
        restarted.result(timeout=10)
    assert core._packet(first)["state"] == "pr_open"
    assert core._packet(live)["branch"] == f"feature/{live}"
    assert core._packet(second)["question"] == "Which default?"
    server.request.assert_called_once_with("thread/read", {"threadId": second, "includeTurns": True})
    for kind in ("packet_queued", "run_started"):
        assert sorted(e.subject for e in store.events(kinds=[kind])) == sorted([first, second, live, fresh])
    assert store.verify() == []


def test_upgrade_drains_every_active_lane(lanes):
    cfg, core, home, _ = lanes
    ids = [approve(core) for _ in range(4)]
    barrier = Barrier(3, action=lambda: upgrade_pending.mark(home))
    def run(_, plan):
        barrier.wait(timeout=10)
        return agents.RunResult(plan.run_id, 0, "Done?", 1)

    result = dispatch.dispatch_once(cfg, core.store, home, cmd=FakeGh(), run_agent=run, drain=True)
    assert result == upgrade_pending.PAUSED
    assert [core._packet(pid)["state"] for pid in ids] == ["blocked", "blocked", "blocked", "approved"]


def test_parallel_external_harnesses_find_their_own_anonymous_worktrees(world, tmp_path, monkeypatch):
    cfg, core, home, _ = world
    cfg.policy["handoff_lanes"] = 2
    (home / "config.toml").write_text(config.render(cfg))
    first, second = approve(core), approve(core)
    gh, barrier = FakeGh(), Barrier(2)
    paths = {first: tmp_path / "one", second: tmp_path / "two"}
    # Both branches point to the very same commit. Each PR belongs to its own checkout.
    for key in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
        monkeypatch.setenv(key, "2026-12-01T00:00:00Z")

    def run(_, plan):
        barrier.wait(timeout=10)  # both before-snapshots include only the project checkout
        wt = paths[plan.subject]
        subprocess.run(["git", "worktree", "add", "--detach", str(wt)], cwd=plan.cwd,
                       env={**os.environ, **plan.env}, capture_output=True, check=True)
        work_on(wt, wt.name)
        gh.open(wt.name)
        barrier.wait(timeout=10)  # both checkouts have commits and open PRs
        return agents.RunResult(plan.run_id, 0, "PR opened", 1)

    dispatch.dispatch_once(cfg, core.store, home, cmd=gh, run_agent=run, drain=True)
    for pid, wt in paths.items():
        p = core._packet(pid)
        assert (p["state"], p["worktree"], p["branch"]) == ("pr_open", str(wt), wt.name)
    assert not list((home / "runs").glob("*.worktrees"))


def test_urgent_external_harness_cannot_claim_a_slower_workers_checkout(world, tmp_path):
    cfg, core, home, repo = world
    store, gh = core.store, FakeGh()
    slow = approve(core)
    store.append("run_started", actor="dispatcher", subject=slow)
    urgent = approve(core, urgent=True)

    def fail_before_checkout(_, plan):
        assert plan.subject == urgent
        # The earlier harness creates its anonymous checkout after this
        # worker's initial worktree list. Only that harness has its Git trace.
        wt = tmp_path / "other"
        git("worktree", "add", "--detach", str(wt), cwd=repo)
        work_on(wt, "feature/slow")
        gh.open("feature/slow")
        return agents.RunResult(plan.run_id, 1, "No checkout", 1)

    dispatch.dispatch_once(cfg, store, home, cmd=gh, run_agent=fail_before_checkout)
    p = core._packet(urgent)
    assert p["state"] == "failed" and not p["worktree"] and not p["pr_url"]


def test_restart_recovers_only_as_many_queued_startups_as_fit(lanes):
    cfg, core, home, _ = lanes
    # The packet created last received the first go and was queued first.
    fresh, third, second, first = [propose(core) for _ in range(4)]
    for pid in (first, second, third, fresh):
        core.packet_decide(CHIEF, pid, "go")
    for pid in (first, second, third):
        core.store.append("packet_queued", actor="dispatcher:stopped", subject=pid)
    cfg.policy["handoff_lanes"] = 2
    active = set()
    for pid in (first, second):
        claim = dispatch._claim_next(cfg, core.store, home, "dispatcher", active, ())
        assert claim.packet["id"] == pid
        active.add(pid)
    assert dispatch._claim_next(cfg, core.store, home, "dispatcher", active, ()) is None
    core.store.append("run_started", actor="dispatcher", subject=first)
    assert dispatch._claim_next(cfg, core.store, home, "dispatcher", active, ()) is None
    core.store.append("run_blocked", actor="dispatcher", subject=first)
    assert dispatch._claim_next(cfg, core.store, home, "dispatcher", active, ()).packet["id"] == third
