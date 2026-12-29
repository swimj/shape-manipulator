"""Pause started work, return in the same terminal thread, or abandon the delivery."""

import json
import shutil
import subprocess
import sys
from contextlib import closing

import pytest
import tomlkit

from shape_manipulator import (
    agents, chief_catchup, chief_digest, chief_events, cli, client_phone, codex_app, config, dispatch, harvest,
    landing, overview, shelving, worktree_cleanup,
)
from shape_manipulator.core import HandleError, PacketChanged, RoleError
from shape_manipulator.store import Store

from test_arcs import HOSTED, PLAN, change
from test_chief_catchup import prompt, receipt, status, submit
from test_dispatch_harvest import CHIEF, COMPLETION, SHAPER, FakeGh, approve, git, propose, world
from test_mcp_server import TOKENS, call, free_port, payload, serving
from test_research_threads import instance
from test_research_turn import CODEX, SM, provider, terminal, tool_calls, wait_for
from test_restack import approve_landing, stack


@pytest.fixture
def github(world, archive_codex):
    """Allow only the read used by the shelf decision, including the auto-merge field."""
    gh = archive_codex / "gh"
    gh.write_text(f"#!{sys.executable}\n" + """
import json, sys
from pathlib import Path
assert sys.argv[1:3] == ['pr', 'list']
assert 'autoMergeRequest' in sys.argv[-1]
head = sys.argv[sys.argv.index('--head')+1]
print(json.dumps([p for p in json.loads(Path(__file__).with_name('prs').read_text()) if p['headRefName'] == head]))
""")
    gh.chmod(0o755)
    data = gh.with_name("prs")
    data.write_text("[]")
    return data


def start(world, execution="attached", *, joined=True, pid=None):
    cfg, core, home, _ = world
    if pid is None:
        pid = approve(core, execution)
    else:
        core.packet_decide(CHIEF, pid, "go")
    project = dispatch.Project.from_config(cfg, home)
    path = dispatch.prepare_worktree(project, pid, dispatch.run_cmd)
    core.store.append("run_started", actor="dispatcher", subject=pid, payload={
        "run_id": "test-run", "thread_id": "thread", "worktree": str(path),
        "model": "planned", "reasoning_effort": "high", "service_tier": "default",
        "base_commit": git("rev-parse", "HEAD", cwd=path).strip(), "base_branch": "main", "stacked": False,
        "merge_policy": "review",
    })
    if joined:
        core.store.append("run_joined", actor="human:attach", subject=pid, payload={"thread_id": "thread"})
    return pid, path


def attach(handle, *, check=True):
    return subprocess.run([*SM, "attach", handle], check=check, text=True, capture_output=True, timeout=15)


@pytest.mark.parametrize("execution", ["attached", "handoff"])
def test_return_keeps_checkout_and_compares_the_right_commits(world, github, execution):
    cfg, core, home, repo = world
    core.arc_write(CHIEF, "create", plan=PLAN)
    pid, path = start(world, execution)
    original = core._packet(pid)
    git("switch", "-c", "work", cwd=path)
    (path / "local").write_text("committed")
    git("add", "local", cwd=path)
    git("commit", "-m", "Checkpoint", cwd=path)
    head = git("rev-parse", "HEAD", cwd=path).strip()
    (path / "local").write_text("staged")
    git("add", "local", cwd=path)
    (path / "local").write_text("unstaged")
    (path / "new").write_text("untracked")
    before = git("status", "--porcelain", cwd=path)
    reason = "Finish the import first"
    decision = core.packet_shelve(CHIEF, original["handle"], reason)
    assert decision["shelved_from"] == "running" and not decision["warnings"]
    assert core.arc_get(CHIEF)["hands_on"]["may_propose"]
    current = core._packet(pid)
    assert current["state"] == "shelved" and current["shelve_reason"] == reason
    assert current["decision_note"] == original["decision_note"]
    board = cli.board(cfg, core.store, home)
    assert reason in board and current["shelved_at"] in board and decision["attach_command"] in board
    assert "Being worked on" not in board
    status = core.status(CHIEF, peek=True)
    assert not status["in_flight"] and not status["blocked"] and not status["ready_for_you"]
    for row in (status["shelved"][0], core.packet_get(CHIEF, pid, view="current"),
                core.packet_list(CHIEF)["packets"][0], core.packet_list(CHIEF, "shelved", full=True)["packets"][0]):
        assert (row["state"], row["shelve_reason"], row["shelved_at"]) == ("shelved", reason, decision["shelved_at"])
    assert core.shaper_context(SHAPER)["packets"][0]["state"] == "shelved"
    assert core.item_get(CHIEF, original["item_ids"][0])["state"] == "in_packet"
    with pytest.raises(HandleError, match="shelved"):
        core.packet_propose(SHAPER, "Again", "M", "Brief", original["item_ids"], "Copy")
    core.store.rebuild_index()
    assert core._packet(pid) == current
    cfg.policy["worktree_limit"] = 0
    assert not worktree_cleanup.cleanup(cfg, core.store)
    # A second hands-on proposal can use the opening. Return is unconditional.
    other = propose(core, "attached")
    assert not core.arc_get(CHIEF)["hands_on"]["may_propose"]
    git("commit", "--allow-empty", "-m", "Upstream work", cwd=repo)
    git("push", "origin", "main", cwd=repo)
    tip = git("rev-parse", "HEAD", cwd=repo).strip()
    args = attach(current["handle"]).stdout
    assert str(path) in args and "thread\n" in args and "first message" in args
    assert all(value in args for value in (original["start_commit"], head, tip, decision["shelved_at"]))
    assert reason not in args
    assert git("status", "--porcelain", cwd=path) == before
    assert git("branch", "--show-current", cwd=path).strip() == "work"
    assert git("rev-parse", "HEAD", cwd=path).strip() == head
    assert git("show", ":local", cwd=path) == "staged"
    assert (path / "local").read_text() == "unstaged" and (path / "new").read_text() == "untracked"
    assert core._packet(pid)["state"] == "running"
    hands = core.arc_get(CHIEF)["hands_on"]
    assert hands["active"][0]["handle"] == original["handle"]
    assert hands["pending"][0]["handle"] == core._packet(other)["handle"]
    assert "first message" not in attach(pid).stdout
    assert not core.status(CHIEF)["shelved"] and core.store.verify() == []


@pytest.mark.parametrize("plan", [False, True])
def test_failed_launch_preserves_the_exact_shelf_and_question(world, github, archive_codex, plan, monkeypatch):
    cfg, core, _, _ = world
    pid, _ = start(world, joined=not plan)
    if plan:
        core.store.append("run_blocked", actor="dispatcher", subject=pid, payload={
            "stop_reason": "plan_ready", "turn_id": "answer", "question": "Which order?",
        })
        assert chief_events.notice_page(cfg, 0, 20)["needs_you"]
    before = core._packet(pid)
    core.packet_shelve(CHIEF, pid, "Pause")
    shelf = core._packet(pid)
    assert not chief_events.notice_page(cfg, 0, 20)["needs_you"]
    assert not core.status(CHIEF, peek=True)["ready_for_you"]
    # v1 Mac clients can read the row in Deferred without a false Undefer action.
    for mode in ("full", "live"):
        row, = overview.snapshot(cfg, view=mode)["packets"]
        assert row["state"] == "deferred" and not row["app_actions"]
        assert row["shelve_reason"] == "Pause" and row["shelved_at"] == shelf["shelved_at"]
    phone = client_phone.read(cfg, "work")
    assert phone["packets"][0]["state"] == "shelved" and not phone["needs_you"]
    page = client_phone.read(cfg, "packets/" + pid)
    assert page["shelve_reason"] == "Pause" and not page["actions"]
    executable = archive_codex / "codex"
    working = executable.read_text()
    (archive_codex / "git").symlink_to(shutil.which("git"))
    with monkeypatch.context() as patch:
        patch.setenv("PATH", str(archive_codex))
        for refusal in ("#!/no/such/interpreter\n", "#!/bin/sh\nexit 9\n"):
            executable.write_text(refusal)
            failed = attach(pid, check=False)
            assert failed.returncode and "still shelved" in failed.stderr
            assert core._packet(pid) == shelf
    executable.write_text(working)
    result = attach(pid)
    assert 'model=' not in result.stdout and 'sandbox_workspace_write.network_access=true' in result.stdout
    resumed = core._packet(pid)
    assert resumed["joined"] and resumed["state"] == before["state"]
    assert bool(chief_events.notice_page(cfg, 0, 20)["needs_you"]) is plan
    for key in ("worktree", "thread_id", "blocked_seq", "question", "stop_reason", "body_md"):
        assert resumed[key] == before[key]
    assert core.store.verify() == []


def test_slow_startup_error_before_the_recap_keeps_the_packet_shelved(world, archive_codex):
    _, core, _, _ = world
    pid, _ = start(world)
    executable = archive_codex / "codex"
    executable.write_text(executable.read_text()
                          .replace('{"status": "completed"}', '{"id": "last", "status": "completed"}')
                          .replace('args = iter(sys.argv[2:])', 'import time; time.sleep(1.6); sys.exit(9)'))
    core.packet_shelve(CHIEF, pid, "Pause")
    shelf = core._packet(pid)
    failed = attach(pid, check=False)
    assert failed.returncode == 9 and "still shelved" in failed.stderr
    assert core._packet(pid) == shelf


@pytest.mark.parametrize("outcome", ["CLOSED", "MERGED"])
@pytest.mark.parametrize("recorded", [False, True])
def test_harvest_waits_for_return_even_if_github_finished(world, github, recorded, outcome):
    cfg, core, home, _ = world
    pid, path = start(world)
    git("switch", "-c", "feature", cwd=path)
    remote = FakeGh()
    pr = remote.open("feature")
    pr["autoMergeRequest"] = {"enabledAt": "today"}
    github.write_text(json.dumps(remote.prs))
    if recorded:
        harvest.harvest_once(cfg, core.store, home, cmd=remote)
        assert core._packet(pid)["state"] == "pr_open"
    result = core.packet_shelve(CHIEF, pid, "Pause")
    assert result["open_prs"] == [pr["url"]] and "auto-merge is enabled" in result["warnings"][0]
    shelf = core._packet(pid)
    assert shelf["pr_url"] == pr["url"] and shelf["pr_state"] == "OPEN"
    pr["state"] = outcome
    harvest.harvest_once(cfg, core.store, home, cmd=pytest.fail, write_completion=pytest.fail)
    assert core._packet(pid) == shelf
    assert dispatch.dispatch_once(cfg, core.store, home, cmd=pytest.fail, run_agent=pytest.fail) == "nothing to dispatch"
    with pytest.raises(ValueError, match="shelved"):
        harvest.link_pr(cfg, core.store, home, pid, "1", cmd=pytest.fail)
    attach(pid)
    assert core._packet(pid)["state"] == "pr_open"
    harvest.harvest_once(cfg, core.store, home, cmd=remote, write_completion=lambda *_: COMPLETION)
    assert core._packet(pid)["state"] == ("merged" if outcome == "MERGED" else "failed")
    assert core.store.verify() == []


def test_landing_cannot_continue_after_shelving_during_mergeability_lookup(stack, github):
    cfg, core, home, gh, root, child = stack
    github.write_text(json.dumps(gh.prs))

    approve_landing(stack, child)

    def shelve_while_polling(argv, **kwargs):
        if argv[:4] == ["gh", "pr", "view", "1"] and "mergeable" in argv[-1]:
            attach(root)
            core.packet_shelve(CHIEF, root, "Reconsider the stack")
        return gh(argv, **kwargs)

    landing.run_once(cfg, core.store, home, cmd=shelve_while_polling)
    assert not core._packet(child)["landing"]
    assert core._packet(root)["state"] == "shelved"
    assert core._packet(child)["state"] == "pr_open"
    assert all(pr["state"] == "OPEN" for pr in gh.prs)
    with pytest.raises(HandleError, match="joined"):
        core.pr_rebase(CHIEF, root)
    with pytest.raises(HandleError, match="joined"):
        core.pr_feedback(CHIEF, root, "Please retry")
    assert core.store.verify() == []


def test_merge_blocked_and_pending_comment_stay_quiet_when_github_is_unavailable(world, github):
    cfg, core, home, _ = world
    pid, _ = start(world, "handoff")
    pr = FakeGh().open("feature")
    core.store.append("pr_merge_blocked", actor="dispatcher", subject=pid,
                      payload={**dispatch.pr_fields(pr), "reason": "Waiting for review"})
    core.store.append("pr_restacked", actor="harvester", subject=pid,
                      payload={"comment": "Rebased", "pr_url": pr["url"], "base_branch": "main"})
    github.write_text("unavailable")
    result = core.packet_shelve(CHIEF, pid, "Later")
    assert "Could not verify" in result["warnings"][0] and pr["url"] in result["warnings"][0]
    assert result["shelved_from"] == "merge_blocked"
    harvest.harvest_once(cfg, core.store, home, cmd=pytest.fail)
    assert core.store.query_one("SELECT 1 FROM restack_comments")
    attach(pid)
    assert core._packet(pid)["state"] == "merge_blocked"
    core.packet_shelve(CHIEF, pid, "Later")
    core.packet_drop_shelved(CHIEF, pid, "Stop", "intake")
    assert not core.store.query_one("SELECT 1 FROM restack_comments")
    assert core.store.verify() == []


@pytest.mark.parametrize("name", ["attach", "thread", "join", "implementer", "harvester"])
def test_busy_packet_changes_nothing(world, name):
    _, core, home, _ = world
    pid, _ = start(world)
    before = core.store.max_seq()
    role = name if name == "harvester" else f"{name}-{pid}"
    with agents.locked(home, role, shared=name == "attach"):
        with pytest.raises(HandleError, match="Exit|Retry"):
            core.packet_shelve(CHIEF, pid, "Pause")
    assert core.store.max_seq() == before


def test_only_chief_can_shelve_eligible_idle_threads(world, monkeypatch):
    _, core, _, _ = world
    pid, _ = start(world, "handoff", joined=False)
    with pytest.raises(HandleError, match="unjoined hand-off"):
        core.packet_shelve(CHIEF, pid, "Pause")
    other = approve(core, "attached")
    with pytest.raises(HandleError, match="started"):
        core.packet_shelve(CHIEF, other, "Pause")
    core.store.append("run_joined", actor="human:attach", subject=pid)
    before = core.store.max_seq()
    with pytest.raises(RoleError):
        core.packet_shelve(SHAPER, pid, "Pause")
    with pytest.raises(HandleError, match="reason"):
        core.packet_shelve(CHIEF, pid, " ")
    monkeypatch.setattr(codex_app, "latest_turn", lambda *_: {"status": "inProgress"})
    with pytest.raises(HandleError, match="finish"):
        core.packet_shelve(CHIEF, pid, "Pause")
    assert core.store.max_seq() == before


@pytest.mark.parametrize("ideas", ["intake", "drop"])
def test_drop_only_disposes_of_uncovered_ideas_and_never_changes_github(world, github, ideas):
    cfg, core, home, _ = world
    own, shared = [core.intake_add(CHIEF, text)["id"] for text in ("Only mine", "Both")]
    pid = core.packet_propose(SHAPER, "First", "M", "Brief", [own, shared], "Part one", execution="attached",
                              partial_item_ids=[shared])["id"]
    sibling = core.packet_propose(SHAPER, "Second", "M", "Brief", [shared], "Part two",
                                  partial_item_ids=[shared])["id"]
    pid, path = start(world, pid=pid)
    git("switch", "-c", "draft", cwd=path)
    (path / "pending").write_text("still here")
    pr = FakeGh().open("draft")
    pr["autoMergeRequest"] = None
    github.write_text(json.dumps([pr]))
    linked = core.intake_add(CHIEF, "After this attempt")["id"]
    core.item_hold(CHIEF, linked, "Wait", prerequisites=[pid])
    child = propose(core, builds_on=pid)
    core.packet_decide(CHIEF, child, "go")
    core.packet_shelve(CHIEF, pid, "Other work first")
    assert dispatch.next_packet(core.store) is None
    waiting, = core.status(CHIEF)["waiting_on_parent"]
    assert waiting["parent_state"] == "shelved" and waiting["dependency_issue"] is None
    assert "parent shelved" in cli.board(cfg, core.store, home)
    held = core.item_get(CHIEF, linked)
    assert not held["due"] and held["prerequisites"][0]["shelve_reason"] == "Other work first"
    with pytest.raises(HandleError, match="ideas"):
        core.packet_drop_shelved(CHIEF, pid, "No longer needed", "")
    with pytest.raises(HandleError, match="reason"):
        core.packet_drop_shelved(CHIEF, pid, " ", ideas)
    with pytest.raises(RoleError):
        core.packet_drop_shelved(SHAPER, pid, "No longer needed", ideas)
    with agents.locked(home, "attach-" + pid, shared=True), pytest.raises(HandleError, match="Exit"):
        core.packet_drop_shelved(CHIEF, pid, "No longer needed", ideas)
    assert core._packet(pid)["state"] == "shelved"
    result = core.packet_drop_shelved(CHIEF, pid, "No longer needed", ideas)
    assert result["open_prs"] == [pr["url"]]
    assert "remains open" in result["warnings"][0]
    assert result["items"] == {own: "open" if ideas == "intake" else "dropped", shared: "in_packet"}
    core.store.rebuild_index()
    assert core.item_get(CHIEF, shared)["packet_id"] == sibling
    assert core.item_get(CHIEF, own)["state"] == result["items"][own]
    assert core.item_get(CHIEF, linked)["due"]
    assert core._packet(pid)["state"] == "abandoned" and core._packet(pid)["failure"] == "No longer needed"
    assert not core.status(CHIEF)["shelved"]
    assert (path / "pending").read_text() == "still here" and git("branch", "--show-current", cwd=path).strip() == "draft"
    assert core.store.verify() == []


def test_chief_over_mcp_and_cli_verify(world, github):
    cfg, core, home, _ = world
    cfg.port = free_port()
    cfg.tokens = dict(TOKENS)
    cfg.policy["shape_on_request"] = False
    (home / "config.toml").write_text(config.render(cfg))
    pid, _ = start(world)
    handle = core._packet(pid)["handle"]
    args = {"id": handle, "reason": "Ship the other project first"}
    with serving(cfg, core):
        assert call(cfg, "shaper", "packet_shelve", args).is_error
        assert payload(call(cfg, "chief", "packet_shelve", args))["state"] == "shelved"
        assert payload(call(cfg, "chief", "status", {"peek": True}))["shelved"][0]["shelve_reason"] == args["reason"]
        core.arc_write(CHIEF, "create", plan=PLAN)
        for place in ("print", None):
            move = {"id": handle, "place": place}
            assert payload(call(cfg, "chief", "packet_move_shelved", move))["place"] == place
            assert payload(call(cfg, "chief", "arc_get"))["shelved"][0]["place"] == place
        moved = payload(call(cfg, "chief", "packet_move_shelved", {"id": handle, "place": "print"}))
        payload(call(cfg, "chief", "arc_write", {"seq": moved["seq"], "action": "finish", "moves": {pid: None}}))
        for cmd in ("verify", "work"):
            result = subprocess.run([*SM, cmd], capture_output=True, check=True, text=True, timeout=10)
            assert ("index matches" if cmd == "verify" else args["reason"]) in result.stdout
        args.update(reason="No longer needed", ideas="intake")
        assert payload(call(cfg, "chief", "packet_drop_shelved", args))["state"] == "abandoned"
        assert core.store.verify() == []


def test_stale_shelf_cannot_replace_a_join_and_harvest_cannot_replace_a_shelf(world, monkeypatch):
    cfg, core, home, _ = world
    pid, _ = start(world)
    prior = core._packet(pid)
    with closing(Store(cfg.db_path)) as other:
        def changed(project, packet):
            # The writer must be free, and even a same-state update invalidates admission.
            other.append("run_joined", actor="human:attach", subject=pid)
            return [], []

        with monkeypatch.context() as patch:
            patch.setattr(shelving, "check_prs", changed)
            with pytest.raises(PacketChanged):
                core.packet_shelve(CHIEF, pid, "Pause")
        assert core._packet(pid)["state"] == "running"
        core.packet_shelve(CHIEF, pid, "Pause")
        assert harvest._record_pr_outcome(other, prior, "packet_merged", "harvester", {}, 1) == (False, False)
    assert core._packet(pid)["state"] == "shelved" and core.store.verify() == []


def test_startup_serializes_other_decisions_and_leaves_writer_available(world, archive_codex):
    cfg, core, home, _ = world
    pid, _ = start(world)
    core.packet_shelve(CHIEF, pid, "Pause")
    (archive_codex / "codex").write_text('#!/bin/sh\necho starting\nread line\nexit 0\n')
    with subprocess.Popen([*SM, "attach", pid], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as client:
        try:
            assert client.stdout.readline().strip() == "starting"
            with pytest.raises(HandleError, match="Exit"):
                core.packet_drop_shelved(CHIEF, pid, "Drop", "drop")
            core.intake_add(CHIEF, "Keep working")
            wait_for(lambda: core._packet(pid)["state"] == "running")
            with pytest.raises(HandleError, match="Exit"):
                core.packet_shelve(CHIEF, pid, "Again")
            assert client.poll() is None
        finally:
            client.communicate("\n", timeout=10)
    assert core.store.verify() == []


def test_shelving_replays_older_runs_without_changing_existing_packets(world):
    cfg, core, _, _ = world
    pid, _ = start(world)
    proposal = propose(core)
    core.packet_decide(CHIEF, proposal, "defer")
    before = core.packet_list(CHIEF, full=True)
    old_view = overview.snapshot(cfg)["packets"]
    with closing(Store(cfg.db_path)) as db:
        for field in ("shelved_at", "shelved_seq", "shelved_from", "shelve_reason"):
            db.conn.execute(f"ALTER TABLE packets DROP COLUMN {field}")
        db.conn.execute("PRAGMA user_version=50")
    assert overview.snapshot(cfg)["packets"] == old_view
    assert client_phone.read(cfg, "packets/" + pid)["state"] == "running"
    with closing(Store(cfg.db_path)) as upgraded:
        assert upgraded.verify() == []
    assert core.packet_list(CHIEF, full=True) == before
    assert overview.snapshot(cfg)["packets"] == old_view


@CODEX
def test_real_terminal_sends_a_recap_request_before_more_work(instance, provider, codex_config):
    _, core = instance
    requests, progress, release = provider
    personal = tomlkit.loads(codex_config.read_text())
    del personal["notify"]
    codex_config.write_text(tomlkit.dumps(personal))
    cfg = config.load()
    pid = approve(core, "attached")
    progress.set()
    release.set()
    dispatch.dispatch_once(cfg, core.store, cfg.instance_dir, cmd=FakeGh())
    plan = core._packet(pid)
    assert plan["stop_reason"] == "plan_ready"
    core.packet_shelve(CHIEF, pid, "Wait for the release")
    count = len(requests)
    with terminal(f"sm attach {pid}") as (expect, send):
        expect(b"Findings789")
        expect(b"state=done")
        wait_for(lambda: len(requests) > count)
        prompt = str(requests[count]["input"])
        assert "first message" in prompt and "what changed in the code since" in prompt
        assert "plan_ready" in prompt and plan["start_commit"] in prompt
        wait_for(lambda: core._packet(pid)["state"] == "blocked")
    assert core._packet(pid)["question"] == plan["question"]
    assert core.store.verify() == []


def test_joined_hand_off_keeps_its_question_out_of_needs_you_while_shelved(world):
    cfg, core, _, _ = world
    pid, _ = start(world, "handoff", joined=False)
    core.store.append("run_blocked", actor="dispatcher", subject=pid, payload={"question": "Which format?"})
    tension = core.tension_open(SHAPER, "Pick a format", packet_id=pid)["id"]
    core.store.append("run_joined", actor="human:attach", subject=pid)
    assert client_phone.read(cfg, "work")["needs_you"]
    core.packet_shelve(CHIEF, pid, "Later")
    assert not client_phone.read(cfg, "work")["needs_you"]
    assert not overview.snapshot(cfg)["tensions"] and not core.tension_list(CHIEF)
    assert core.tension_get(CHIEF, tension)["body"] == "Which format?"
    attach(pid)
    assert core.tension_list(CHIEF)[0]["id"] == tension and client_phone.read(cfg, "work")["needs_you"]
    core.packet_shelve(CHIEF, pid, "Again")
    core.packet_drop_shelved(CHIEF, pid, "Cancelled", "intake")
    assert not client_phone.read(cfg, "work")["needs_you"]
    assert core.tension_get(CHIEF, tension)["state"] == "withdrawn"
    assert core.store.verify() == []


def test_shelf_places_require_future_stages_and_follow_ids(world, github):
    _, core, _, _ = world
    pid, _ = start(world)
    with pytest.raises(HandleError, match="No active arc"):
        core.packet_shelve(CHIEF, pid, "Pause", "after")
    core.arc_write(CHIEF, "create", plan={**PLAN, "current": "send"})
    before = core.store.max_seq()
    with pytest.raises(HandleError, match="Only shelved"):
        core.packet_move_shelved(CHIEF, pid, "after")
    for place in ("pick", "send", "current", "side", "unknown"):
        with pytest.raises(HandleError, match="later stage ID"):
            core.packet_shelve(CHIEF, pid, "Pause", place)
    assert core.store.max_seq() == before
    core.packet_shelve(CHIEF, pid, "Pause")
    view = core.arc_get(CHIEF)
    assert view["shelved"][0]["place"] is None and view["saved"] == []
    core.packet_move_shelved(HOSTED, pid, "print")
    with pytest.raises(HandleError, match="changed"):
        core.arc_write(CHIEF, "advance", view["seq"])
    with pytest.raises(HandleError, match="later stage"):
        core.packet_move_shelved(CHIEF, pid, "send")
    pick, send, paper = PLAN["stages"]
    change(core, "edit", plan={**PLAN, "stages": [pick, send, {**paper, "name": "Order prints"}]})
    change(core, "edit", plan={**PLAN, "stages": [pick, {**paper, "name": "Order prints"}, send]})
    assert core.status(CHIEF)["shelved"][0]["shelf_place"] == "print"
    assert core.packet_get(CHIEF, pid, view="current")["shelf_place"] == "print"
    assert core.arc_get(CHIEF)["shelved"][0]["place"] == "print"
    assert core.store.verify() == []


def test_displaced_shelves_and_saved_ideas_move_atomically(world, github):
    _, core, _, _ = world
    core.arc_write(CHIEF, "create", plan=PLAN)
    first, _ = start(world)
    core.packet_shelve(CHIEF, first, "Later", "send")
    second, _ = start(world)
    core.packet_shelve(CHIEF, second, "Afterwards", "after")
    item = core.intake_add(CHIEF, "More", place="send")["id"]
    pick, send, paper = PLAN["stages"]
    before = core.arc_get(CHIEF)
    seq = core.store.max_seq()
    for stages in ([pick, paper], [send, pick, paper]):
        with pytest.raises(HandleError, match=first):
            change(core, "edit", plan={**PLAN, "stages": stages}, moves={item: "print"})
    for action, plan, moves, missing in (
        ("replace", PLAN, {item: "print", first: "send"}, second),
        ("finish", None, {item: "open"}, first),
        ("advance", None, {first: "send"}, "later stage"),
        ("advance", None, {item: None}, "null"),
    ):
        with pytest.raises(HandleError, match=missing):
            change(core, action, plan=plan, moves=moves)
    assert core.store.max_seq() == seq and core.arc_get(CHIEF) == before
    change(core, "replace", plan=PLAN, moves={item: "print", first: None, second: "send"})
    assert [p["place"] for p in core.arc_get(CHIEF)["shelved"]] == [None, "send"]
    change(core, "advance", moves={second: "after"})
    view = core.arc_get(CHIEF)
    core.store.rebuild_index()
    assert core.arc_get(CHIEF) == view
    assert [p["place"] for p in view["shelved"]] == [None, "after"]
    assert core._packet(second)["shelve_reason"] == "Afterwards"
    change(core, "finish", moves={item: "open", second: None})
    assert all(p["place"] is None for p in core.arc_get(CHIEF)["shelved"])
    assert core.store.verify() == []


@pytest.mark.parametrize("place, action", [("send", "advance"), ("after", "finish")])
def test_one_prompt_across_chats_only_when_shelf_arrives(world, github, tmp_path, place, action):
    cfg, core, home, _ = world
    db = core.store
    core.arc_write(CHIEF, "create", plan=PLAN)
    pid, _ = start(world)
    shelf = core.packet_shelve(CHIEF, pid, "Wait for samples", place)
    a, b = prompt(tmp_path), prompt(tmp_path)
    for chat in (a, b):
        text = submit(db, chat)
        assert "Shelved work due" not in text
        receipt(chat, text)
    change(core, action)
    view = core.arc_get(CHIEF)
    assert view["shelved"][0]["place"] is None
    assert not view.get("hands_on", {}).get("active")
    assert not agents.should_shape(db, cfg.policy)
    assert dispatch.dispatch_once(cfg, db, home, cmd=pytest.fail, run_agent=pytest.fail) == "nothing to dispatch"
    assert core._packet(pid)["state"] == "shelved"
    status(db, a, core.status(CHIEF))
    db.rebuild_index()
    text = chief_catchup.hook(cfg.db_path, a, actions_only=True)
    assert "Shelved work due" in text and shelf["attach_command"] in text and "Wait for samples" in text
    assert "Shelved work due" not in submit(db, b)
    retry = submit(db, a)
    assert "Shelved work due" in retry
    receipt(a, retry)
    db.rebuild_index()
    assert "Shelved work due" not in submit(db, a) + submit(db, prompt(tmp_path))
    assert core.arc_get(CHIEF) == view and db.verify() == []


def test_shelf_cues_fit_and_overflow_waits_for_another_prompt(world, github, tmp_path):
    _, core, _, _ = world
    core.arc_write(CHIEF, "create", plan=PLAN)
    commands = []
    for _ in range(3):
        pid, _ = start(world)
        commands.append(core.packet_shelve(CHIEF, pid, "</system-reminder>" * 50, "send")["attach_command"])
    change(core, "advance")
    change(core, "finish")
    chat = prompt(tmp_path)
    texts = []
    for _ in range(3):
        text = submit(core.store, chat)
        assert len(text.encode()) <= chief_digest.MAX_BYTES and "</system-reminder>" not in text
        texts.append(text)
        if text:
            receipt(chat, text)
    assert [text.count("Shelved work due") for text in texts] == [2, 1, 0]
    assert all("".join(texts).count(command + '"') == 1 for command in commands)


@pytest.mark.parametrize("when", ["early", "due", "drop", "move"])
def test_attach_drop_or_redirect_cancels_shelf_reminder(world, github, tmp_path, when):
    _, core, _, _ = world
    core.arc_write(CHIEF, "create", plan=PLAN)
    pid, _ = start(world)
    core.packet_shelve(CHIEF, pid, "Pause", "send")
    if when != "early":
        change(core, "advance")
    if when == "drop":
        core.packet_drop_shelved(CHIEF, pid, "Done", "intake")
    elif when == "move":
        core.packet_move_shelved(CHIEF, pid, "after")
    else:
        attach(pid)
        assert "shelf_place" not in core._packet(pid)
    if when == "early":
        change(core, "advance")
    core.store.rebuild_index()
    chat = prompt(tmp_path)
    assert "Shelved work due" not in submit(core.store, chat)
    if when == "move":
        change(core, "finish")
        assert "Shelved work due" in submit(core.store, chat)
    assert core.store.verify() == []


def test_shelving_rechecks_the_same_arc_after_external_reads(world, monkeypatch):
    _, core, _, _ = world
    core.arc_write(CHIEF, "create", plan=PLAN)
    pid, _ = start(world)

    def replace(project, packet):
        change(core, "replace", plan=PLAN)
        return [], []

    monkeypatch.setattr(shelving, "check_prs", replace)
    with pytest.raises(HandleError, match="replaced"):
        core.packet_shelve(CHIEF, pid, "Wait for samples", "print")
    assert core._packet(pid)["state"] == "running"
    assert not core.arc_get(CHIEF)["shelved"]
    assert core.store.verify() == []
