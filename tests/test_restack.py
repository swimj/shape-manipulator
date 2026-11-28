"""A bare Git origin holds every real branch and squash. Only GitHub and Codex are fakes."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from shape_manipulator import cli, codex_app
from shape_manipulator.agents import RunResult
from shape_manipulator.core import blocked_without_tension, holds_handoff_lane
from shape_manipulator.dispatch import CommandError, dispatch_once, next_packet, run_cmd
from shape_manipulator.harvest import harvest_once
from shape_manipulator.merge_stack import merge_stack
from shape_manipulator.overview import snapshot

from test_dispatch_harvest import CHIEF, SHAPER, FakeGh, Writer, app_world, approve, git, propose, world


class StackGitHub(FakeGh):
    def __init__(self, repo):
        super().__init__()
        self.repo = repo
        self.calls = []
        self.fail_comment = False
        self.polls = 0

    def head(self, branch):
        return git("rev-parse", f"refs/heads/{branch}", cwd=self.repo.parent / "origin.git").strip()

    def __call__(self, argv, cwd=None, stdin=None):
        self.calls.append(argv)
        if argv[:2] != ["gh", "pr"] or argv[2] not in ("view", "edit", "comment", "merge"):
            return super().__call__(argv, cwd, stdin)
        pr = self.prs[int(argv[3]) - 1]
        if argv[2] == "view":
            if pr["state"] == "OPEN":
                pr["headRefOid"] = self.head(pr["headRefName"])
            if "statusCheckRollup" in argv[-1] and self.polls:
                self.polls -= 1
                return json.dumps({**pr, "statusCheckRollup": [{"name": "build", "status": "IN_PROGRESS"}]})
            return json.dumps(pr)
        if argv[2] == "edit":
            pr["baseRefName"] = argv[argv.index("--base") + 1]
        if argv[2] == "comment":
            body = argv[argv.index("--body") + 1]
            pr["comments"].append({"body": body})
            if self.fail_comment:
                self.fail_comment = False
                raise CommandError("comment acknowledgement lost")
        if argv[2] == "merge":
            assert "--squash" in argv
            assert argv[argv.index("--match-head-commit") + 1] == self.head(pr["headRefName"])
            self.squash(pr)
        return ""

    def squash(self, pr):
        assert pr["baseRefName"] == "main"
        sha = self.head(pr["headRefName"])
        git("merge", "--squash", sha, cwd=self.repo)
        git("commit", "-qm", f"PR {pr['number']}", cwd=self.repo)
        git("push", "origin", "main", cwd=self.repo)
        pr.update(state="MERGED", headRefOid=sha, mergeCommit={"oid": self.head("main")})

    def open_on(self, branch, target):
        pr = self.open(branch)
        pr.update(baseRefName=target, headRefOid=self.head(branch), isCrossRepository=False,
                  comments=[], isDraft=False, mergeable="MERGEABLE", mergeStateStatus="CLEAN",
                  reviewDecision="APPROVED", statusCheckRollup=[])
        return pr


@pytest.fixture
def stack(world):
    cfg, core, home, repo = app_world(world)
    gh = StackGitHub(repo)
    root = approve(core)
    child = propose(core, builds_on=root)
    core.packet_decide(CHIEF, child, "go")
    for pid in (root, child):
        def work(_, plan):
            p = core._packet(pid)
            branch = p["owned_branch"] or "feature/root"
            if p["owned_branch"]:
                assert branch in plan.task
                git("switch", "-c", branch, "--track", f"origin/{branch}", cwd=plan.cwd)
            else:
                git("switch", "-c", branch, cwd=plan.cwd)
            commit_file(plan.cwd, "root" if pid == root else "child", "initial")
            git("push", "origin", branch, cwd=plan.cwd)
            gh.open_on(branch, p["base_branch"])
            return RunResult(plan.run_id, 0, "PR ready.", 1, thread_id=f"thread-{pid}")

        dispatch_once(cfg, core.store, home, cmd=gh, run_agent=work)
    return cfg, core, home, gh, root, child


def commit_file(wt, name, text):
    (wt / name).write_text(text + "\n")
    git("add", name, cwd=wt)
    git("commit", "-qm", text, cwd=wt)


def advance(core, root, *, conflict=False):
    parent = core._packet(root)
    wt = Path(parent["worktree"])
    commit_file(wt, "child" if conflict else "another", "parent update")
    git("push", "origin", parent["branch"], cwd=wt)


def tick(stack):
    cfg, core, home, gh, _, _ = stack
    return harvest_once(cfg, core.store, home, cmd=gh, write_completion=Writer())


def test_parent_moves_and_squashes_with_leased_push_and_comment_recovery(stack):
    cfg, core, home, gh, root, child = stack
    pr, child_pr = gh.prs
    child_head = child_pr["headRefOid"]
    advance(core, root)
    new_parent = gh.head(pr["headRefName"])
    gh.fail_comment = True
    tick(stack)
    assert core._packet(child)["base_commit"] == new_parent
    assert core.store.query_one("SELECT 1 FROM restack_comments")
    tick(stack)
    assert not core.store.query_one("SELECT 1 FROM restack_comments")
    p = core._packet(child)
    assert p["base_commit"] == new_parent and p["restack_job"] is None
    ref = "refs/heads/" + p["branch"]
    assert any(f"--force-with-lease={ref}:{child_head}" in call for call in gh.calls)
    assert git("rev-parse", "HEAD^", cwd=p["worktree"]).strip() == new_parent
    assert len(child_pr["comments"]) == 1 and "(mechanical)" in child_pr["comments"][0]["body"]
    assert new_parent[:12] in cli.board(cfg, core.store, home)
    assert new_parent[:12] in next(r for r in snapshot(cfg)["packets"] if r["id"] == child)["restack_note"]

    gh.squash(pr)
    git("push", "origin", "--delete", pr["headRefName"], cwd=gh.repo)
    tick(stack)
    p = core._packet(child)
    assert p["base_branch"] == child_pr["baseRefName"] == "main"
    assert p["base_commit"] == gh.head("main") == git("rev-parse", "HEAD^", cwd=p["worktree"]).strip()
    assert git("rev-list", "--count", "origin/main..HEAD", cwd=p["worktree"]).strip() == "1"
    assert new_parent not in git("rev-list", "HEAD", cwd=p["worktree"]).splitlines()
    assert len(child_pr["comments"]) == len(core.store.events(kinds=["pr_restacked"])) == 2
    assert cli.main(["verify"]) == 0


def test_joined_child_shows_pending_without_rewriting(stack):
    cfg, core, home, gh, root, child = stack
    core.store.append("run_joined", actor="human", subject=child)
    before = gh.head(gh.prs[1]["headRefName"])
    advance(core, root)
    tick(stack)
    assert "you joined" in cli.board(cfg, core.store, home)
    assert core._packet(child)["restack_attention"]
    assert before == gh.head(gh.prs[1]["headRefName"])
    assert not core.store.events(kinds=["pr_restacked"])
    n = len(core.store.events(kinds=["pr_restack_pending"]))
    tick(stack)
    assert len(core.store.events(kinds=["pr_restack_pending"])) == n


def test_closed_parent_question_reaches_shaper_and_chief(stack):
    cfg, core, home, gh, root, child = stack
    gh.prs[0]["state"] = "CLOSED"
    tick(stack)
    tick(stack)
    stop, = blocked_without_tension(core.store)
    assert stop["id"] == child and "Rebase" in stop["question"] and "abandon" in stop["question"]
    assert len(core.store.events(kinds=["run_blocked"])) == 1
    tension = core.tension_open(SHAPER, "Keep the child?", packet_id=child)["id"]
    core.tension_resolve(CHIEF, tension, "Keep it on main")
    core.restack_onto_base(SHAPER, tension)
    tick(stack)
    assert gh.prs[1]["baseRefName"] == "main"
    assert "root" not in git("ls-tree", "--name-only", gh.head(gh.prs[1]["headRefName"]), cwd=gh.repo).splitlines()


def test_conflict_uses_original_thread_and_the_lane(stack, monkeypatch):
    cfg, core, home, gh, root, child = stack
    p = core._packet(child)
    old = gh.head(p["branch"])
    advance(core, root, conflict=True)
    tick(stack)
    assert core._packet(child)["restack_job"]["stage"] == "conflict"
    wt = Path(p["worktree"])
    assert git("rev-parse", "HEAD", cwd=wt).strip() == old and not git("status", "--porcelain", cwd=wt)
    other = approve(core)
    core.store.append("run_started", actor="dispatcher", subject=other)
    assert dispatch_once(cfg, core.store, home, cmd=gh) == "nothing to dispatch"
    core.store.append("run_failed", actor="dispatcher", subject=other)
    approve(core)
    methods = []
    server = Mock(spec=codex_app.AppServer)

    def request(method, params, **kw):
        methods.append(method)
        if method == "thread/list":
            return {"data": [{"id": p["thread_id"]}]}
        if method == "thread/unarchive" or method == "thread/archive":
            return {}
        if params.get("ephemeral"):
            return {"model": "codex", "reasoningEffort": "high", "serviceTier": "default"}
        assert params["threadId"] == p["thread_id"]
        if method == "thread/resume":
            assert params["config"]["sandbox_workspace_write"]["network_access"] is False
            return {"thread": {"id": p["thread_id"]}}
        if method == "thread/read":
            return {"thread": {"turns": [{"id": "latest", "status": "completed"}]}}
        if method == "thread/turns/list":
            return {"data": [{"id": turn, "status": "completed", "itemsView": "full", "items": []}
                             for turn in ("latest", "first")]}
        assert method == "turn/start"
        assert holds_handoff_lane(core.store, child) and next_packet(core.store) is None
        job = core._packet(child)["restack_job"]
        message = params["input"][0]["text"]
        assert job["base_commit"] in message and job["old_base"] in message
        with pytest.raises(CommandError):
            run_cmd(["git", "rebase", "--onto", job["base_commit"], job["old_base"]], cwd=wt)
        (wt / "child").write_text("resolved\n")
        git("add", "child", cwd=wt)
        git("-c", "core.editor=true", "rebase", "--continue", cwd=wt)
        return {"turn": {"id": "resolution"}}

    server.request.side_effect = request
    server.next_message.return_value = {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server)
    assert "waiting to publish" in dispatch_once(cfg, core.store, home, cmd=gh)
    assert "thread/unarchive" in methods and methods.count("thread/resume") == methods.count("turn/start") == 1
    tick(stack)
    assert "(agent)" in gh.prs[1]["comments"][0]["body"]
    assert gh.head(p["branch"]) == git("rev-parse", "HEAD", cwd=wt).strip()
    assert core.store.verify() == []


@pytest.mark.parametrize("stop", ["", "conflict", "failed check"])
def test_merge_stack_orders_real_squashes_and_stops(stack, stop, monkeypatch, capsys):
    cfg, core, home, gh, root, child = stack
    if stop == "conflict":
        advance(core, root, conflict=True)
    elif stop == "failed check":
        gh.prs[1]["statusCheckRollup"] = [{"context": "CI", "state": "FAILURE"}]
    gh.polls = 1
    if stop:
        with pytest.raises(CommandError, match="Restack conflict" if stop == "conflict" else "CI reported FAILURE"):
            merge_stack(cfg, core.store, home, child, cmd=gh, interval=0)
    else:
        from functools import partial
        monkeypatch.setattr("shape_manipulator.merge_stack.merge_stack", partial(merge_stack, cmd=gh, interval=0))
        assert cli.main(["merge-stack", core._packet(root)["handle"]]) == 0
        assert capsys.readouterr().out.count("Squash-merged") == 2
    merges = [argv[3] for argv in gh.calls if argv[:3] == ["gh", "pr", "merge"]]
    assert merges == (["1"] if stop else ["1", "2"])
    assert git("log", "--format=%s", "--reverse", "main", cwd=gh.repo).splitlines() == (
        ["init", "PR 1"] if stop else ["init", "PR 1", "PR 2"])
    tick(stack)
    assert core._packet(root)["state"] == "merged"
    assert core._packet(child)["state"] == ("pr_open" if stop else "merged")


def test_lease_rejects_racing_push_without_replacing_it(stack):
    cfg, core, home, gh, root, child = stack
    p = core._packet(child)
    wt = gh.repo.parent / "contributor"
    git("worktree", "add", "--detach", str(wt), gh.head(p["branch"]), cwd=gh.repo)
    commit_file(wt, "contributor", "keep my edit")
    contributor = git("rev-parse", "HEAD", cwd=wt).strip()
    advance(core, root)
    raced = False

    def race(argv, **kwargs):
        nonlocal raced
        if not raced and argv[:2] == ["git", "push"] and any(a.startswith("--force-with-lease=") for a in argv):
            git("push", "origin", f"HEAD:refs/heads/{p['branch']}", cwd=wt)
            raced = True
        return gh(argv, **kwargs)

    harvest_once(cfg, core.store, home, cmd=race, write_completion=Writer())
    tick(stack)
    assert raced and gh.head(p["branch"]) == contributor
    assert "lease" in core._packet(child)["restack_note"]
    assert not core.store.events(kinds=["pr_restacked"]) and not gh.prs[1]["comments"]


def test_legacy_child_branch_never_force_pushed(stack):
    cfg, core, home, gh, root, child = stack
    original = core._packet(child)
    # Replay the same packet's pre-ownership events in a fresh store.
    from shape_manipulator.store import Store
    from shape_manipulator.core import Core

    legacy = Store(home / "legacy.db")
    for event in core.store.events():
        if event.kind != "pr_branch_created":
            legacy.append(event.kind, actor=event.actor, subject=event.subject, payload=event.payload, ts=event.ts)
    advance(core, root)
    old_head = gh.head(original["branch"])
    harvest_once(cfg, legacy, home, cmd=gh, write_completion=Writer())
    p = Core(legacy)._packet(child)
    assert not p["owned_branch"] and "manual restack" in p["restack_note"]
    assert gh.head(p["branch"]) == old_head and not gh.prs[1]["comments"]
    assert legacy.verify() == []


def test_closed_parent_before_child_start_keeps_go_or_allows_abandon(stack):
    _, core, _, gh, root, _ = stack
    keep, drop = (propose(core, builds_on=root) for _ in range(2))
    for pid in keep, drop:
        core.packet_decide(CHIEF, pid, "go")
    seq = core._packet(keep)["approved_seq"]
    gh.prs[0]["state"] = "CLOSED"
    tick(stack)
    for pid, answer in ((keep, "Keep"), (drop, "Drop")):
        t = core.tension_open(SHAPER, "Continue on main?", packet_id=pid)["id"]
        core.tension_resolve(CHIEF, t, answer)
        if pid == keep:
            core.restack_onto_base(SHAPER, t)
        else:
            core.packet_abandon(SHAPER, pid, "Justin chose to drop this child")
    assert next_packet(core.store)["id"] == keep
    p = core._packet(keep)
    assert not p["builds_on"] and p["approved_seq"] == seq and p["state"] == "approved"
    assert core._packet(drop)["state"] == "abandoned" and core.store.verify() == []


def test_pending_comment_can_be_acknowledged_after_child_merges(stack):
    _, core, _, gh, _, child = stack
    gh.squash(gh.prs[0])
    gh.fail_comment = True
    tick(stack)
    assert core._packet(child)["base_branch"] == "main"
    seq = core.store.query_one("SELECT seq FROM restack_comments")[0]
    gh.squash(gh.prs[1])
    tick(stack)
    assert core._packet(child)["state"] == "merged"
    assert not core.store.query("SELECT * FROM restack_comments")
    assert core.store.events(kinds=["pr_restack_commented"])[-1].payload["restack_seq"] == seq
    assert len(gh.prs[1]["comments"]) == 1 and core.store.verify() == []
