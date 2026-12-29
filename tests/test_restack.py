"""A bare Git origin holds every real branch and squash. Only GitHub and Codex are fakes."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from shape_manipulator import agents, cli, codex_app, dispatch, landing, launchd, restack, upgrade_pending
from shape_manipulator.agents import RunResult
from shape_manipulator.core import HandleError, blocked_without_tension, holds_handoff_lane
from shape_manipulator.dispatch import CommandError, dispatch_once, next_packet, run_cmd
from shape_manipulator.harvest import harvest_once
from shape_manipulator.overview import heartbeat, snapshot

from test_dispatch_harvest import CHIEF, SHAPER, FakeGh, app_world, approve, git, propose, world


def merge_number(argv):
    if argv[:4] == ["gh", "api", "--method", "PUT"]:
        assert argv[4].startswith("repos/o/demo/pulls/") and argv[4].endswith("/merge")
        return int(argv[4].split("/")[-2])


class StackGitHub(FakeGh):
    def __init__(self, repo):
        super().__init__()
        self.repo = repo
        self.calls = []
        self.fail_comment = False

    def head(self, branch):
        return git("rev-parse", f"refs/heads/{branch}", cwd=self.repo.parent / "origin.git").strip()

    def __call__(self, argv, cwd=None, stdin=None):
        self.calls.append(argv)
        if number := merge_number(argv):
            pr = self.prs[number - 1]
            assert argv[5:] == ["--hostname", "gh", "--include", "-f", "merge_method=squash",
                                "-f", "sha=" + self.head(pr["headRefName"])]
            assert pr["state"] == "OPEN"
            self.squash(pr)
            return "HTTP/2 200 OK\n\n" + json.dumps({"merged": True, "sha": self.head("main")})
        if argv[:3] == ["gh", "pr", "checks"]:
            assert "--required" in argv
            return json.dumps(self.prs[int(argv[3]) - 1].get("required", []))
        if argv[:3] == ["gh", "api", "graphql"]:
            assert argv[3:5] == ["--hostname", "gh"] and "owner=o" in argv and "repo=demo" in argv
            number = next(int(arg.split("=")[1]) for arg in argv if arg.startswith("number="))
            pr = self.prs[number - 1]
            page = {"nodes": [], "pageInfo": {"hasPreviousPage": False}}
            return json.dumps({"data": {"repository": {"pullRequest": {
                "url": pr["url"], "headRefOid": pr["headRefOid"], "commits": page, "timelineItems": page,
            }}}})
        if argv[:3] == ["gh", "repo", "view"]:
            return "https://gh/o/demo" if Path(argv[-1]) == self.repo.parent / "origin.git" else "https://gh/o/other"
        if argv[:2] != ["gh", "pr"] or argv[2] not in ("view", "edit", "comment"):
            return super().__call__(argv, cwd, stdin)
        pr = self.prs[int(argv[3]) - 1]
        if argv[2] == "view":
            if pr["state"] == "OPEN":
                pr["headRefOid"] = self.head(pr["headRefName"])
            return json.dumps(pr)
        if argv[2] == "edit":
            pr["baseRefName"] = argv[argv.index("--base") + 1]
        if argv[2] == "comment":
            body = argv[argv.index("--body") + 1]
            pr["comments"].append({"body": body})
            if self.fail_comment:
                self.fail_comment = False
                raise CommandError("comment acknowledgement lost")
        return ""

    def squash(self, pr, *, stack=False):
        # A GitHub stack squash lands each layer on main, retaining its PR base name.
        assert stack or pr["baseRefName"] == "main"
        sha = self.head(pr["headRefName"])
        git("merge", "--squash", sha, cwd=self.repo)
        git("commit", "-qm", f"PR {pr['number']}", cwd=self.repo)
        git("push", "origin", "main", cwd=self.repo)
        pr.update(state="MERGED", headRefOid=sha, mergeCommit={"oid": self.head("main")})

    def open_on(self, branch, target):
        pr = self.open(branch)
        pr.update(url=f"https://gh/o/demo/pull/{pr['number']}", baseRefName=target, headRefOid=self.head(branch), isCrossRepository=False,
                  comments=[], isDraft=False, mergeable="MERGEABLE", mergeStateStatus="CLEAN",
                  reviewDecision="APPROVED", statusCheckRollup=[])
        return pr


@pytest.fixture
def stack(world):
    cfg, core, home, repo = app_world(world)
    gh = StackGitHub(repo)
    root = open_layer(cfg, core, home, gh, "root")
    child = open_layer(cfg, core, home, gh, "child", root)
    return cfg, core, home, gh, root, child


def open_layer(cfg, core, home, gh, name, parent=None, *, before_open=None):
    pid = propose(core, builds_on=parent)
    core.packet_decide(CHIEF, pid, "go")

    def work(_, plan):
        p = core._packet(pid)
        branch = p["owned_branch"] or f"feature/{name}"
        if p["owned_branch"]:
            assert branch in plan.task
            git("switch", "-c", branch, "--track", f"origin/{branch}", cwd=plan.cwd)
        else:
            git("switch", "-c", branch, cwd=plan.cwd)
        commit_file(plan.cwd, name, "initial")
        git("push", "origin", branch, cwd=plan.cwd)
        if before_open:
            before_open(p)
        gh.open_on(branch, p["base_branch"])
        return RunResult(plan.run_id, 0, "PR ready.", 1, thread_id=f"thread-{pid}")

    dispatch_once(cfg, core.store, home, cmd=gh, run_agent=work)
    return pid


def commit_file(wt, name, text):
    (wt / name).write_text(text + "\n")
    git("add", name, cwd=wt)
    git("commit", "-qm", text, cwd=wt)


def advance(core, root, *, conflict=False):
    parent = core._packet(root)
    wt = Path(parent["worktree"])
    commit_file(wt, "child" if conflict else "another", "parent update")
    git("push", "origin", parent["branch"], cwd=wt)


def push_head(p, lease):
    ref = "refs/heads/" + p["branch"]
    git("push", f"--force-with-lease={ref}:{lease}", "origin", f"HEAD:{ref}", cwd=p["worktree"])


def outside_rebase(stack, *, rewrite):
    _, core, _, gh, root, child = stack
    parent, p = core._packet(root), core._packet(child)
    if rewrite:
        wt = Path(parent["worktree"])
        git("reset", "--soft", parent["base_commit"] or "main", cwd=wt)
        commit_file(wt, "root", "rewritten parent")
        push_head(parent, p["base_commit"])
    else:
        advance(core, root)
    tip = gh.head(parent["branch"])
    git("rebase", "--onto", tip, p["base_commit"], cwd=p["worktree"])
    push_head(p, p["pr_head"])
    gh.calls.clear()
    return tip, gh.head(p["branch"])


def approve_landing(env, pid):
    cfg, core, home, gh = env[:4]
    plan = landing.preview(cfg, core.store, home, pid, cmd=gh)
    return landing.approve(core, CHIEF.actor, plan, plan["revision"])


def tick(stack):
    cfg, core, home, gh, _, _ = stack
    return harvest_once(cfg, core.store, home, cmd=gh)


@pytest.mark.parametrize("when", ["parent open", "parent landed", "stopped plan"])
def test_parent_rewritten_before_first_child_head_observation(handoffs, when):
    cfg, core, home, gh = handoffs
    root = open_layer(*handoffs, "root")

    def move_child(p):
        commit_file(gh.repo, "base", "advance main")
        git("push", "origin", "main", cwd=gh.repo)
        assert "(mechanical)" in core.pr_rebase(CHIEF, root)["note"]
        tip = gh.head(gh.prs[0]["headRefName"])
        branch = p["owned_branch"]
        git("rebase", "--onto", tip, p["base_commit"], cwd=p["worktree"])
        push_head({**p, "branch": branch}, gh.head(branch))

    child = open_layer(*handoffs, "child", root, before_open=move_child)
    stack = (*handoffs, root, child)
    parent, pr = gh.prs
    p = core._packet(child)
    head, tip = p["pr_head"], gh.head(parent["headRefName"])
    assert head == gh.head(p["branch"])
    assert tip != p["base_commit"] == p["start_commit"]
    if when == "parent open":
        tick(stack)
        assert core._packet(child)["base_commit"] == tip
        assert gh.head(p["branch"]) == head and not pr["comments"]
    gh.squash(parent)
    git("push", "origin", "--delete", parent["headRefName"], cwd=gh.repo)
    if when == "stopped plan":
        job = {"stage": "planned", "lease": head, "old_base": p["base_commit"],
               "pr_url": p["pr_url"], "branch": p["branch"], "destination": p["owned_remote"],
               "base_branch": "main", "base_commit": gh.head("main"), "prior_target": p["base_branch"],
               "stacked": True, "method": "mechanical", "agent_push": True, "run_id": "run_old"}
        core.store.append("pr_restack_pending", actor="harvester", subject=child, payload={
            "job": job, "note": "Restack pending · git merge-base --is-ancestor … failed: ", "attention": True})
        core.store.rebuild_index()
    tick(stack)
    result = core._packet(child)
    assert not result["restack_attention"] and not result["restack_job"], result["restack_note"]
    assert result["base_branch"] == pr["baseRefName"] == "main"
    external, mechanical = [e.payload for e in core.store.events(kinds=["pr_restacked"]) if e.subject == child]
    assert (external["method"], external["base_commit"], external["result"]) == ("external", tip, head)
    assert (mechanical["method"], mechanical["old_base"], mechanical["lease"]) == ("mechanical", tip, head)
    assert git("rev-parse", "HEAD^", cwd=p["worktree"]).strip() == gh.head("main")
    assert git("diff", "--name-only", "main..HEAD", cwd=p["worktree"]).splitlines() == ["child"]
    assert gh.head(p["branch"]) == result["pr_head"] != head
    assert core.store.verify() == []


@pytest.mark.parametrize("recovery", ["fresh", "harvest", "rebase"])
@pytest.mark.parametrize("retargeted", [False, True])
def test_github_stack_merge_leaves_one_sibling_open(stack, recovery, retargeted):
    cfg, core, home, gh, root, parent = stack
    merged = open_layer(cfg, core, home, gh, "merged", parent)
    sibling = open_layer(cfg, core, home, gh, "sibling", parent)
    bottom, middle, top, remaining = gh.prs
    before = core._packet(sibling)
    for pr in (bottom, middle, top):
        gh.squash(pr, stack=True)
        git("push", "origin", "--delete", pr["headRefName"], cwd=gh.repo)
    if retargeted:
        remaining["baseRefName"] = "main"
    if recovery != "fresh":
        # Consume the merge batch before retrying a child left with only a note.
        merge = middle.pop("mergeCommit")
        tick(stack)
        middle["mergeCommit"] = merge
        assert all(core._packet(pid)["state"] == "merged" for pid in (root, parent, merged))
        core.store.append("pr_restack_pending", actor="harvester", subject=sibling, payload={
            "job": None, "attention": True, "note": f"Restack pending · Parent merged into {middle['baseRefName']}"})
    if recovery == "rebase":
        assert "Rebased onto main" in restack.request_rebase(cfg, core.store, home, sibling, CHIEF.actor, cmd=gh)
    tick(stack)
    assert all(core._packet(pid)["state"] == "merged" for pid in (root, parent, merged))
    p = core._packet(sibling)
    assert p["state"] == "pr_open" and not p["restack_job"] and not p["restack_attention"]
    assert "Rebased onto main" in p["restack_note"]
    assert p["base_branch"] == remaining["baseRefName"] == "main"
    assert p["base_commit"] == gh.head("main") == git("rev-parse", "HEAD^", cwd=p["worktree"]).strip()
    assert p["pr_head"] == gh.head(p["branch"]) != before["pr_head"]
    assert git("diff", "--name-only", "origin/main..HEAD", cwd=p["worktree"]).splitlines() == ["sibling"]
    assert before["base_commit"] not in git("rev-list", "HEAD", cwd=p["worktree"]).splitlines()
    assert any(f"--force-with-lease=refs/heads/{p['branch']}:{before['pr_head']}" in call for call in gh.calls)
    assert sum(call[:3] == ["gh", "pr", "edit"] for call in gh.calls) == int(not retargeted)
    tick(stack)
    assert len(core.store.events(kinds=["pr_restacked"])) == len(remaining["comments"]) == 1
    assert core.store.verify() == []


@pytest.mark.parametrize("case", ["off base", "unreported", "unavailable"])
def test_parent_merge_requires_proof_on_fetched_base(stack, case):
    cfg, core, home, gh, root, child = stack
    parent, pr = gh.prs
    original = core._packet(child)
    gh.squash(parent)
    landed = parent["mergeCommit"]
    parent.update(baseRefName="grandparent", mergeCommit={
        "off base": {"oid": parent["headRefOid"]}, "unreported": None, "unavailable": {"oid": "f" * 40},
    }[case])
    tick(stack)
    p = core._packet(child)
    assert p["base_commit"] == original["base_commit"] and gh.head(p["branch"]) == original["pr_head"]
    assert pr["baseRefName"] == parent["headRefName"] and not pr["comments"]
    if case == "off base":
        assert p["restack_attention"] and "not on" in p["restack_note"] and "main" in p["restack_note"]
        with pytest.raises(CommandError, match="not on .*main"):
            restack.request_rebase(cfg, core.store, home, child, CHIEF.actor, cmd=gh)
    else:
        assert not p["restack_attention"] and "retry" in p["restack_note"].lower()
        parent["mergeCommit"] = landed
        tick(stack)
        assert core._packet(child)["base_commit"] == landed["oid"] and pr["baseRefName"] == "main"


def test_github_retarget_replays_a_verified_extra_child_commit(stack):
    _, core, _, gh, _, child = stack
    parent, pr = gh.prs
    gh.squash(parent)
    pr["baseRefName"] = "main"
    original = core._packet(child)
    commit_file(Path(original["worktree"]), "more", "child follow-up")
    push_head(original, original["pr_head"])
    moved = gh.head(pr["headRefName"])
    tick(stack)
    p = core._packet(child)
    assert not p["restack_attention"] and p["base_branch"] == "main"
    assert p["pr_head"] == gh.head(p["branch"]) != moved
    assert git("log", "--format=%s", "--reverse", "main..HEAD", cwd=p["worktree"]).splitlines() == [
        "initial", "child follow-up"]
    assert any(f"--force-with-lease=refs/heads/{p['branch']}:{moved}" in call for call in gh.calls)


@pytest.mark.parametrize("rewrite", [False, True])
@pytest.mark.parametrize("recovery", ["fresh", "harvest", "rebase"])
def test_recognize_outside_rebase_without_rewriting(stack, rewrite, recovery):
    cfg, core, home, gh, root, child = stack
    original = core._packet(child)
    tip, head = outside_rebase(stack, rewrite=rewrite)
    if recovery != "fresh":
        core.store.append("pr_restack_pending", actor="harvester", subject=child, payload={
            "job": None, "attention": True, "note": "Restack pending · PR head moved since sm last observed it"})
    if recovery == "rebase":
        note = restack.request_rebase(cfg, core.store, home, child, CHIEF.actor, cmd=gh)
        assert tip[:12] in note
    else:
        tick(stack)
    p = core._packet(child)
    assert not p["restack_attention"] and not p["restack_job"]
    assert p["start_commit"] == original["base_commit"] != p["base_commit"] == tip
    assert p["pr_head"] == head != original["pr_head"]
    event, = core.store.events(kinds=["pr_restacked"])
    assert event.payload["method"] == "external" and event.payload["result"] == head
    assert event.payload["base_commit"] == tip and not event.payload.get("comment")
    seq = core.store.max_seq()
    core.store.rebuild_index()
    tick(stack)
    assert core.store.max_seq() == seq and core.store.verify() == []
    assert gh.head(p["branch"]) == head and not gh.prs[1]["comments"]
    assert not any("rebase" in call or "push" in call or "comment" in call for call in gh.calls)


@pytest.mark.parametrize("rewrite", [False, True])
@pytest.mark.parametrize("action", ["harvest", "rebase", "landing", "landing after harvest", "already merged"])
def test_squash_after_outside_rebase(stack, rewrite, action):
    cfg, core, home, gh, root, child = stack
    parent, pr = gh.prs
    tip, head = outside_rebase(stack, rewrite=rewrite)
    if action in ("harvest", "rebase", "already merged"):
        gh.squash(parent)
        git("push", "origin", "--delete", parent["headRefName"], cwd=gh.repo)
        if action != "rebase":
            pr["baseRefName"] = "main"
    if action == "harvest":
        tick(stack)
    elif action == "rebase":
        core.store.append("pr_restack_pending", actor="harvester", subject=child, payload={
            "job": None, "attention": True, "note": "Restack pending · PR head moved since sm last observed it"})
        assert "Rebased onto main" in restack.request_rebase(cfg, core.store, home, child, CHIEF.actor, cmd=gh)
    else:
        if action == "landing after harvest":
            tick(stack)
        approve_landing(stack, child)
        tick(stack)
        assert parent["state"] == pr["state"] == "MERGED"
    p = core._packet(child)
    assert not p["restack_attention"] and not p["restack_job"]
    assert p["base_branch"] == pr["baseRefName"] == "main"
    assert p["base_commit"] == parent["mergeCommit"]["oid"] == git("rev-parse", "HEAD^", cwd=p["worktree"]).strip()
    assert git("diff", "--name-only", "HEAD^..HEAD", cwd=p["worktree"]).splitlines() == ["child"]
    assert p["pr_head"] == gh.head(p["branch"]) != head
    result = core.store.events(kinds=["pr_restacked"])[-1].payload
    assert (result["old_base"], result["lease"], result["result"]) == (tip, head, p["pr_head"])
    push, = (call for call in gh.calls if call[:2] == ["git", "push"])
    assert f"--force-with-lease=refs/heads/{p['branch']}:{head}" in push
    seq = core.store.max_seq()
    tick(stack)
    if action == "harvest":
        assert core.store.max_seq() == seq
    assert len(pr["comments"]) == 1 and "(mechanical)" in pr["comments"][0]["body"]
    assert core.store.verify() == []


def test_github_retarget_does_not_authorize_another_checkout(stack):
    cfg, core, home, gh, root, child = stack
    parent, pr = gh.prs
    original = core._packet(child)
    gh.squash(parent)
    pr["baseRefName"] = "main"
    other = gh.repo.parent / "other"
    git("clone", "-b", original["branch"], str(gh.repo.parent / "origin.git"), str(other), cwd=gh.repo)
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "--allow-empty", "-m", "outside", cwd=other)
    git("push", "origin", original["branch"], cwd=other)
    moved = gh.head(pr["headRefName"])
    tick(stack)
    p = core._packet(child)
    assert not p["restack_attention"] and "worktree HEAD" in p["restack_note"]
    assert p["restack_job"]["stage"] == "conflict"
    assert p["restack_job"]["lease"] == moved and p["restack_job"]["base_branch"] == "main"
    assert "already pending" in restack.request_rebase(cfg, core.store, home, child, CHIEF.actor, cmd=gh)
    assert gh.head(p["branch"]) == moved != p["pr_head"] == original["pr_head"]
    assert not core.store.events(kinds=["pr_restacked"])


@pytest.mark.parametrize(("case", "mismatch", "action"), [
    ("dirty", "dirty", "stash"),
    ("detached", "different branch", "switch"),
    ("bisect", "Git operation", "finish"),
    ("joined", "you joined", "manual"),
    ("different PR", "PR identity", "check"),
    ("fork", "repository", "check"),
    ("retargeted", "PR target", "retarget"),
    ("intermediate", "missing the current parent head", "rebase"),
    ("mixed", "replaced parent commits", "rebase"),
    ("partial", "replaced parent commits", "rebase"),
])
def test_unverified_outside_rebase_leaves_both_heads_alone(stack, case, mismatch, action):
    _, core, _, gh, root, child = stack
    first_parent = core._packet(child)["base_commit"]
    if case == "partial":
        # Two commits will be replaced. Keep just the first in the child's history.
        advance(core, root)
        tick(stack)
    p = core._packet(child)
    wt = Path(p["worktree"])
    _, head = outside_rebase(stack, rewrite=True)
    if case == "dirty":
        git("config", "status.showUntrackedFiles", "no", cwd=wt)
        (wt / "unsaved").write_text("keep this")
    elif case == "detached":
        git("switch", "--detach", cwd=wt)
    elif case == "bisect":
        git("bisect", "start", cwd=wt)
    elif case == "joined":
        core.store.append("run_joined", actor="human", subject=child)
    elif case == "different PR":
        gh.prs[1]["url"] = "https://gh/other/demo/pull/2"
    elif case == "fork":
        gh.prs[1]["isCrossRepository"] = True
    elif case == "retargeted":
        gh.prs[1]["baseRefName"] = "main"
    elif case == "intermediate":
        advance(core, root)
    elif case in ("mixed", "partial"):
        git("merge", "-s", "ours", "--no-edit", first_parent, cwd=wt)
        push_head(p, head)
        head = gh.head(p["branch"])
    seq = core.store.max_seq()
    tick(stack)
    after = core._packet(child)
    if case in ("joined", "different PR", "fork", "retargeted"):
        assert after["restack_attention"] and not after["restack_job"]
        assert mismatch in after["restack_note"] and action in after["restack_note"]
    else:
        job = after["restack_job"]
        assert not after["restack_attention"] and job["stage"] == "conflict"
        assert mismatch in job["problem"] and action in job["problem"]
        assert job["lease"] == head and job["base_branch"] == p["base_branch"]
        assert job["base_commit"] == gh.head(p["base_branch"])
    assert after["pr_url"] == p["pr_url"]
    assert (after["pr_head"], after["base_commit"]) == (p["pr_head"], p["base_commit"])
    assert gh.head(p["branch"]) == git("rev-parse", "HEAD", cwd=wt).strip() == head
    assert not any(e.seq > seq for e in core.store.events(kinds=["pr_restacked"]))
    assert not any("rebase" in call or "push" in call or "comment" in call for call in gh.calls)


@pytest.mark.parametrize("moving", ["parent", "child"])
@pytest.mark.parametrize("when", ["checking history", "after GitHub lookup"])
def test_branch_moves_during_outside_rebase_check(stack, moving, when):
    cfg, core, home, gh, root, child = stack
    p = core._packet(child)
    tip, head = outside_rebase(stack, rewrite=True)
    raced = False

    def race(argv, **kwargs):
        nonlocal raced
        during_history = argv == ["git", "merge-base", "--is-ancestor", tip, head]
        at_check = during_history if when == "checking history" else argv[:2] == ["git", "ls-remote"]
        if not raced and at_check:
            advance(core, root if moving == "parent" else child)
            raced = True
        return gh(argv, **kwargs)

    harvest_once(cfg, core.store, home, cmd=race)
    after = core._packet(child)
    assert raced and not after["restack_attention"]
    job = after["restack_job"]
    assert job["stage"] == "conflict" and "verification" in job["problem"]
    assert job["lease"] == gh.head(p["branch"]) and job["base_commit"] == gh.head(p["base_branch"])
    assert after["pr_head"] == p["pr_head"] and after["base_commit"] == p["base_commit"]
    assert not core.store.events(kinds=["pr_restacked"])
    assert not any("rebase" in call or "push" in call for call in gh.calls)


@pytest.mark.parametrize("late_push", [False, True])
def test_landing_follows_only_the_pinned_child_head(stack, late_push):
    cfg, core, home, gh, root, child = stack
    _, head = outside_rebase(stack, rewrite=True)
    approve_landing(stack, child)
    parent, pr = gh.prs

    def run(argv, **kwargs):
        result = gh(argv, **kwargs)
        if merge_number(argv) == 1:
            assert core._packet(child)["landing"]["head"] == head
            if late_push:
                advance(core, child)
        return result

    landing.run_once(cfg, core.store, home, cmd=run)
    assert parent["state"] == "MERGED"
    if late_push:
        approval = core._packet(child)["landing"]
        assert approval["stage"] == "needs_you" and "approve again" in approval["reason"]
        assert pr["state"] == "OPEN" and gh.head(pr["headRefName"]) != head
    else:
        assert pr["state"] == "MERGED"
        assert core._packet(child)["base_branch"] == "main"
        tick(stack)
        assert len(pr["comments"]) == 1
    assert core.store.verify() == []


@pytest.mark.parametrize("harvest_first", [False, True])
def test_recognize_child_before_rewriting_its_parent(stack, harvest_first):
    cfg, core, home, gh, root, middle = stack
    child = open_layer(cfg, core, home, gh, "top", middle)
    tip, head = outside_rebase((cfg, core, home, gh, middle, child), rewrite=True)
    if harvest_first:
        gh.squash(gh.prs[0])
        tick(stack)
        p = core._packet(child)
        assert not p["restack_attention"] and p["base_commit"] == gh.head(gh.prs[1]["headRefName"])
    approve_landing(stack, child)
    tick(stack)
    assert all(pr["state"] == "MERGED" for pr in gh.prs)
    replay = next(e.payload for e in core.store.events(kinds=["pr_restacked"])
                  if e.subject == child and e.payload["method"] == "mechanical")
    assert (replay["old_base"], replay["lease"]) == (tip, head)
    assert git("diff", "--name-only", "main^..main", cwd=gh.repo).splitlines() == ["top"]


def test_retarget_records_the_new_branch_even_when_the_boundary_is_unchanged(stack):
    _, core, _, gh, _, child = stack
    parent, pr = gh.prs
    git("merge", "--ff-only", parent["headRefOid"], cwd=gh.repo)
    git("push", "origin", "main", cwd=gh.repo)
    parent.update(state="MERGED", mergeCommit={"oid": gh.head("main")})
    pr["baseRefName"] = "main"
    assert core._packet(child)["base_commit"] == gh.head("main")
    tick(stack)
    tick(stack)
    assert core._packet(child)["base_branch"] == "main"
    assert len(core.store.events(kinds=["pr_restacked"])) == 1


@pytest.mark.parametrize("case", ["crash", "lost edit reply", "lost push reply", "already on main"])
def test_retarget_before_push_resumes_saved_result(stack, case):
    cfg, core, home, gh, root, child = stack
    parent, pr = gh.prs
    gh.squash(parent)
    lease = pr["headRefOid"]
    if case == "already on main":
        git("push", "origin", "--delete", parent["headRefName"], cwd=gh.repo)
        pr["baseRefName"] = "main"
    gh.calls.clear()
    pushes = []

    def publish(argv, **kwargs):
        result = gh(argv, **kwargs)
        if argv[:3] == ["gh", "pr", "edit"]:
            pr.update(mergeable="CONFLICTING", mergeStateStatus="DIRTY")
            if case == "crash":
                raise SystemExit
            if case == "lost edit reply":
                raise CommandError("offline")
        if argv[:2] == ["git", "push"]:
            assert pr["baseRefName"] == "main"
            assert f"--force-with-lease=refs/heads/{pr['headRefName']}:{lease}" in argv
            pushes.append(argv)
            pr.update(mergeable="MERGEABLE", mergeStateStatus="CLEAN")
            if case == "lost push reply":
                raise SystemExit
        return result

    def harvest():
        harvest_once(cfg, core.store, home, cmd=publish)

    if case in ("crash", "lost push reply"):
        with pytest.raises(SystemExit):
            harvest()
    else:
        harvest()
    assert pr["baseRefName"] == "main"
    if case != "already on main":
        job = core._packet(child)["restack_job"]
        assert job["stage"] == "ready" and job["lease"] == lease
        assert gh.head(pr["headRefName"]) == (job["result"] if pushes else lease)
        core.store.rebuild_index()
        assert "already pending" in restack.request_rebase(cfg, core.store, home, child, CHIEF.actor, cmd=publish)
        # An independent landing may advance main before the next poll.
        commit_file(gh.repo, "other", "independent")
        git("push", "origin", "main", cwd=gh.repo)
        harvest()
        assert core._packet(child)["pr_head"] == job["result"]
    assert sum(a[:3] == ["gh", "pr", "edit"] for a in gh.calls) == int(case != "already on main")
    assert len(pushes) == sum("rebase" in a and "--onto" in a for a in gh.calls) == 1
    assert not core.store.events(kinds=["pr_conflict_changed", "pr_rebase_requested"])
    assert len(core.store.events(kinds=["pr_restacked"])) == 1
    assert git("show", "HEAD:child", cwd=core._packet(child)["worktree"]).strip() == "initial"
    assert core.store.verify() == []


def test_conflict_turn_retargets_before_send_and_recovers_lost_edit(stack, monkeypatch):
    cfg, core, home, gh, root, child = stack
    parent, pr = gh.prs
    commit_file(gh.repo, "child", "independent")
    git("push", "origin", "main", cwd=gh.repo)
    gh.squash(parent)
    tick(stack)
    p = core._packet(child)
    queued = p["restack_job"]
    assert queued["stage"] == "conflict" and pr["baseRefName"] == parent["headRefName"]
    pr["statusCheckRollup"] = [{"name": "build", "conclusion": "SUCCESS"}]
    approve_landing(stack, child)
    sent = []

    def resolve(plan, **kwargs):
        plan.reply.before_send()
        sent.append(plan.reply.client_id)
        assert pr["baseRefName"] == "main" and "Verify it targets main" in plan.task
        assert "Do not edit the PR base" in plan.task
        assert f"--force-with-lease=refs/heads/{p['branch']}:{queued['lease']}" in plan.task
        with pytest.raises(CommandError):
            run_cmd(["git", "rebase", "--onto", queued["base_commit"], queued["old_base"]], cwd=plan.cwd)
        (plan.cwd / "child").write_text("resolved\n")
        git("add", "child", cwd=plan.cwd)
        git("-c", "core.editor=true", "rebase", "--continue", cwd=plan.cwd)
        push_head(p, queued["lease"])
        pr["statusCheckRollup"] = []
        return RunResult(plan.run_id, 0, "Resolved.", 1, turn_id="resolution")

    def offline(argv, **kwargs):
        result = gh(argv, **kwargs)
        if argv[:3] == ["gh", "pr", "edit"]:
            raise CommandError("lost reply")
        return result

    monkeypatch.setattr(codex_app, "latest_completed_turn", lambda *args: "first")
    monkeypatch.setattr(agents, "execute_app_thread", resolve)
    dispatch_once(cfg, core.store, home, cmd=offline)
    assert pr["baseRefName"] == "main" and not sent
    assert core._packet(child)["restack_job"]["sending"] is False
    core.store.rebuild_index()
    tick(stack)
    dispatch_once(cfg, core.store, home, cmd=gh)
    assert sent == [queued["run_id"]]
    tick(stack)
    assert sum(a[:3] == ["gh", "pr", "edit"] for a in gh.calls) == 1
    result, = core.store.events(kinds=["pr_restacked"])
    assert result.payload["push_path"] == [queued["lease"], gh.head(p["branch"])]
    assert result.payload["method"] == "agent" and core.store.verify() == []
    assert core._packet(child)["landing"]["missing_since"] and pr["state"] == "OPEN"


def test_recover_published_restack_still_targeting_parent(stack):
    _, core, _, gh, _, child = stack
    parent, pr = gh.prs
    gh.squash(parent)
    p = core._packet(child)
    git("rebase", "--onto", "main", p["base_commit"], cwd=p["worktree"])
    push_head(p, p["pr_head"])
    result = gh.head(p["branch"])
    job = {"stage": "ready", "method": "mechanical", "pr_url": p["pr_url"], "branch": p["branch"],
           "base_branch": "main", "base_commit": gh.head("main"), "prior_target": p["base_branch"],
           "old_base": p["base_commit"], "lease": p["pr_head"], "result": result}
    core.store.append("pr_restack_pending", actor="harvester", subject=child, payload={"job": job})
    core.store.rebuild_index()
    assert core._packet(child)["restack_job"] == job
    gh.calls.clear()
    tick(stack)
    assert pr["baseRefName"] == "main" and core._packet(child)["pr_head"] == result
    assert not any(a[:2] == ["git", "push"] or "--onto" in a for a in gh.calls)
    assert len(core.store.events(kinds=["pr_restacked"])) == 1 and core.store.verify() == []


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


@pytest.fixture
def handoffs(world, monkeypatch):
    cfg, core, home, repo = app_world(world)
    gh = StackGitHub(repo)
    monkeypatch.setattr(restack, "request_rebase", partial(restack.request_rebase, cmd=gh))
    return cfg, core, home, gh


def open_handoff(handoffs, name, file=None, *, thread=True, urgent=False):
    cfg, core, home, gh = handoffs
    pid = approve(core, urgent=urgent)
    branch = f"feature/{name}"

    def work(_, plan):
        git("switch", "-c", branch, cwd=plan.cwd)
        commit_file(plan.cwd, file or name, name)
        git("push", "origin", branch, cwd=plan.cwd)
        gh.open_on(branch, "main")
        return RunResult(plan.run_id, 0, "PR ready.", 1, thread_id=f"thread-{pid}" if thread else None)

    dispatch_once(cfg, core.store, home, cmd=gh, run_agent=work)
    return pid


def test_local_rebase_prompt_leaves_github_work_to_sm(handoffs):
    cfg, core, home, gh = handoffs
    stack = restack.Restack(dispatch.Project.from_config(cfg, home), core.store, home, gh, CHIEF.actor)
    packet = {"pr_url": "https://github.com/o/demo/pull/1", "branch": "topic", "merge_policy": "auto"}
    job = {"lease": "a" * 40, "base_branch": "main", "base_commit": "b" * 40, "agent_push": False}

    prompt = stack.turn_prompt(packet, job)

    assert agents.UNATTENDED_GITHUB_INSTRUCTION not in prompt
    assert prompt.endswith("Finish the rebase locally. Leave pushing, PR edits and merging to the caller.")


def resume_rebase(monkeypatch, env, pid, work):
    cfg, core, home, gh = env
    p = core._packet(pid)
    queued = p["restack_job"]
    assert queued["stage"] == "conflict" and not p["restack_attention"]
    calls = []

    def resume(plan, **kwargs):
        assert plan.reply.thread_id == p["thread_id"] and kwargs["network_access"]
        assert plan.reply.client_id == queued["run_id"] and plan.cwd == Path(p["worktree"])
        plan.reply.before_send()
        job = core._packet(pid)["restack_job"]
        assert job["stage"] == "agent" and job["sending"]
        assert "already pending" in restack.request_rebase(cfg, core.store, home, pid, CHIEF.actor, cmd=gh)
        message = plan.task
        assert message.count(agents.UNATTENDED_GITHUB_INSTRUCTION) == 1
        assert job["problem"].split(" · ")[0] in message
        assert job["base_branch"] in message and job["base_commit"] in message and p["pr_url"] in message
        assert f"--force-with-lease=refs/heads/{p['branch']}:{gh.head(p['branch'])}" in message
        assert "Stop if the lease fails" in message and "Never use plain force" in message
        assert "Preserve uncommitted work" in message and "commits pushed by others" in message
        instruction = "Merge it using" if p["merge_policy"] == "auto" else "Leave the PR open"
        assert "rebase --onto" not in message and instruction in message
        calls.append(plan.reply.client_id)
        return RunResult(plan.run_id, 0, work(plan.cwd, job), 1, turn_id="resolution")

    monkeypatch.setattr(codex_app, "latest_completed_turn", lambda *args: "first")
    monkeypatch.setattr(agents, "execute_app_thread", resume)
    assert "waiting to verify" in dispatch_once(cfg, core.store, home, cmd=gh)
    assert calls == [queued["run_id"]]
    harvest_once(cfg, core.store, home, cmd=gh)
    assert core.store.verify() == []
    return core._packet(pid)


def test_auto_merge_rebases_conflicting_urgent_pr_in_its_own_checkout(handoffs, monkeypatch):
    cfg, core, home, gh = handoffs
    cfg.project["merge_policy"] = "auto"
    first = open_handoff(handoffs, "ordinary", file="shared")
    urgent = open_handoff(handoffs, "urgent", file="shared", urgent=True)
    ordinary_pr, urgent_pr = gh.prs
    gh.squash(ordinary_pr)
    urgent_pr.update(mergeable="CONFLICTING", mergeStateStatus="DIRTY")
    harvest_once(cfg, core.store, home, cmd=gh)
    assert core._packet(first)["state"] == "merged"
    busy = approve(core)
    assert next_packet(core.store)["id"] == busy
    core.store.append("run_started", actor="dispatcher", subject=busy)

    def resolve(wt, job):
        assert holds_handoff_lane(core.store, busy) and not holds_handoff_lane(core.store, urgent)
        with pytest.raises(CommandError):
            run_cmd(["git", "rebase", "--onto", job["base_commit"], job["old_base"]], cwd=wt)
        (wt / "shared").write_text("ordinary and urgent\n")
        git("add", "shared", cwd=wt)
        git("-c", "core.editor=true", "rebase", "--continue", cwd=wt)
        push_head(core._packet(urgent), job["lease"])
        gh.squash(urgent_pr)
        return "Resolved and merged."

    result = resume_rebase(monkeypatch, handoffs, urgent, resolve)
    assert result["state"] == "merged" and result["pr_url"] == urgent_pr["url"]
    assert (gh.repo / "shared").read_text() == "ordinary and urgent\n"
    assert (Path(core._packet(first)["worktree"]) / "shared").read_text() == "ordinary\n"


@pytest.mark.parametrize("case", ["dirty", "moved", "unverified push", "wrong branch", "operation", "old note"])
def test_recover_checkout_with_original_agent(handoffs, case, monkeypatch):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "topic")
    p = core._packet(pid)
    wt = Path(p["worktree"])
    commit_file(gh.repo, "base", "new base")
    git("push", "origin", "main", cwd=gh.repo)
    if case in ("dirty", "old note"):
        (wt / "topic").write_text("work in progress")
        (wt / "untracked").write_text("personal notes")
    elif case == "wrong branch":
        git("switch", "-c", "temporary", cwd=wt)
    elif case == "operation":
        git("bisect", "start", cwd=wt)
    elif case == "moved":
        commit_file(wt, "contributor", "outside update")
        push_head(p, p["pr_head"])
    lease = gh.head(p["branch"])

    def command(argv, **kwargs):
        if case == "unverified push" and argv[:2] == ["git", "push"]:
            return ""  # No remote update despite a successful exit.
        return gh(argv, **kwargs)

    if case == "old note":
        core.store.append("pr_restack_pending", actor="harvester", subject=pid, payload={
            "attention": True, "job": None, "note": "Restack pending · Packet worktree is dirty"})
        core.store.rebuild_index()
        harvest_once(cfg, core.store, home, cmd=gh)
    else:
        note = restack.request_rebase(cfg, core.store, home, pid, CHIEF.actor, cmd=command)
        assert "agent about to start" in note
    assert gh.head(p["branch"]) == lease and not gh.prs[0]["comments"]

    def repair(wt, job):
        assert job["lease"] == lease and job["base_branch"] == "main"
        if case in ("dirty", "old note"):
            assert (wt / "topic").read_text() == "work in progress"
            assert (wt / "untracked").read_text() == "personal notes"
            git("stash", "push", "-u", cwd=wt)
        elif case == "operation":
            git("bisect", "reset", cwd=wt)
        elif case == "wrong branch":
            git("switch", p["branch"], cwd=wt)
        git("rebase", job["base_commit"], cwd=wt)
        push_head(p, lease)
        if case in ("dirty", "old note"):
            git("stash", "pop", cwd=wt)
        return "Pushed"

    after = resume_rebase(monkeypatch, handoffs, pid, repair)
    assert not after["restack_attention"] and not after["restack_job"], after["restack_note"]
    assert after["pr_head"] == gh.head(p["branch"]) != lease
    assert "(agent)" in gh.prs[0]["comments"][0]["body"]
    if case in ("dirty", "old note"):
        assert (wt / "topic").read_text() == "work in progress"
        assert (wt / "untracked").read_text() == "personal notes"
        assert git("show", "HEAD:topic", cwd=wt).strip() == "topic"
    if case == "moved":
        assert git("show", "HEAD:contributor", cwd=wt).strip() == "outside update"


@pytest.mark.parametrize("caller", ["chief", "rebase", "decide"])
def test_agent_stop_is_stable_until_new_request(handoffs, caller, monkeypatch):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "topic")
    p = core._packet(pid)
    wt = Path(p["worktree"])
    commit_file(gh.repo, "base", "new base")
    git("push", "origin", "main", cwd=gh.repo)
    (wt / "local").write_text("draft")
    core.pr_rebase(CHIEF, pid)
    after = resume_rebase(monkeypatch, handoffs, pid, lambda *_: "Should the draft be included?")
    assert after["restack_attention"] and after["restack_job"]["stage"] == "manual"
    note = after["restack_note"]
    assert "dirty" in note and "Should the draft be included?" in note and "Land again or ask Chief" in note
    assert not note.strip().endswith("failed:")
    core.store.rebuild_index()
    for _ in range(2):
        harvest_once(cfg, core.store, home, cmd=gh)
        assert dispatch_once(cfg, core.store, home, cmd=gh) == "nothing to dispatch"
        assert core._packet(pid)["restack_note"] == note
    assert snapshot(cfg)["packets"][0]["app_actions"] == ["land"]
    git("stash", "push", "-u", cwd=wt)
    commit_file(gh.repo, "later", "a newer target")
    git("push", "origin", "main", cwd=gh.repo)
    if caller == "chief":
        assert "(mechanical)" in core.pr_rebase(CHIEF, pid)["note"]
    elif caller == "decide":
        assert cli.main(["decide", p["handle"], "rebase", "--seen-through", str(core.store.max_seq())]) == 0
    else:
        assert cli.main(["rebase", p["handle"]]) == 0
    assert len(core.store.events(kinds=["pr_rebase_requested"])) == 2
    assert git("rev-parse", "HEAD^", cwd=wt).strip() == gh.head("main")
    assert not core._packet(pid)["restack_attention"] and core.store.verify() == []


def test_auto_rebase_shows_progress_until_the_agent_stops(handoffs, monkeypatch):
    cfg, core, home, gh = handoffs
    cfg.project["merge_policy"] = "auto"
    baseline = heartbeat(cfg)["needs_you"]
    pid = open_handoff(handoffs, "topic")
    commit_file(gh.repo, "base", "update")
    git("push", "origin", "main", cwd=gh.repo)
    (Path(core._packet(pid)["worktree"]) / "draft").write_text("keep")
    core.pr_rebase(CHIEF, pid)
    assert holds_handoff_lane(core.store, pid)
    assert heartbeat(cfg)["needs_you"] == baseline
    packet, = snapshot(cfg)["packets"]
    assert packet["rebase_stage"] == "conflict" and packet["app_actions"] == []
    board = cli.board(cfg, core.store, home)
    assert "Rebases in progress" in board and "Needs you · hand-off PR still open" not in board
    monkeypatch.setattr(codex_app, "latest_completed_turn", lambda *args: "first")

    def stop(plan, **kwargs):
        plan.reply.before_send()
        assert "Merge it using" in plan.task
        return RunResult(plan.run_id, 0, "Need help with the draft", 1)

    monkeypatch.setattr(agents, "execute_app_thread", stop)
    dispatch_once(cfg, core.store, home, cmd=gh)
    assert snapshot(cfg)["packets"][0]["rebase_stage"] == "verify"
    harvest_once(cfg, core.store, home, cmd=gh)
    packet, = snapshot(cfg)["packets"]
    assert "rebase_stage" not in packet and packet["app_actions"] == []
    assert "Need help with the draft" in packet["restack_note"]
    assert "Ask Chief for a rebase" in packet["restack_note"] and "Land" not in packet["restack_note"]
    assert heartbeat(cfg)["needs_you"] != baseline
    assert "Need help with the draft" in cli.board(cfg, core.store, home)
    assert holds_handoff_lane(core.store, pid) and core.store.verify() == []


@pytest.mark.parametrize("fail", [["gh", "pr", "view"], ["gh", "repo", "view"], ["git", "fetch"],
                                  ["git", "ls-remote"], ["git", "push"]])
def test_remote_outage_retries_without_a_turn(handoffs, fail):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "topic")
    commit_file(gh.repo, "base", "update")
    git("push", "origin", "main", cwd=gh.repo)

    def offline(argv, **kwargs):
        if argv[:len(fail)] == fail:
            raise CommandError("temporarily unavailable")
        return gh(argv, **kwargs)

    assert "retry" in restack.request_rebase(cfg, core.store, home, pid, CHIEF.actor, cmd=offline)
    p = core._packet(pid)
    assert not p["restack_attention"] and p["restack_job"]["stage"] in ("requested", "ready")
    core.store.rebuild_index()
    harvest_once(cfg, core.store, home, cmd=gh)
    assert "(mechanical)" in core._packet(pid)["restack_note"]
    assert not core._packet(pid)["restack_job"] and core.store.verify() == []


@pytest.mark.parametrize("case", ["queued", "before send", "during turn"])
def test_recovery_follows_parent_landing(stack, case, monkeypatch):
    cfg, core, home, gh, root, child = stack
    parent, pr = gh.prs
    p = core._packet(child)
    wt = Path(p["worktree"])
    (wt / "draft").write_text("keep")
    advance(core, root)
    tick(stack)
    queued = core._packet(child)["restack_job"]
    assert queued["stage"] == "conflict" and queued["base_branch"] == parent["headRefName"]

    def land():
        gh.squash(parent)
        pr["baseRefName"] = "main"
        git("push", "origin", "--delete", parent["headRefName"], cwd=gh.repo)

    if case == "during turn":
        def repair(wt, job):
            assert job["base_branch"] == parent["headRefName"]
            git("rebase", job["base_commit"], cwd=wt)
            push_head(p, job["lease"])
            land()
            return "Pushed on the open parent"

        after = resume_rebase(monkeypatch, stack[:4], child, repair)
        assert core.store.events(kinds=["pr_restacked"])[0].payload["base_branch"] == parent["headRefName"]
    else:
        if case == "queued":
            land()
        else:
            def race(plan, **kwargs):
                land()
                plan.reply.before_send()
                pytest.fail("must not send against a landed parent")

            monkeypatch.setattr(codex_app, "latest_completed_turn", lambda *args: "first")
            monkeypatch.setattr(agents, "execute_app_thread", race)
        assert "fresh rebase" in dispatch_once(cfg, core.store, home, cmd=gh)
        assert not core._packet(child)["restack_job"].get("sending")
        tick(stack)
        after = core._packet(child)
    assert not after["restack_attention"] and (wt / "draft").read_text() == "keep"
    assert after["restack_job"]["stage"] == "conflict"
    assert after["restack_job"]["base_branch"] == "main"
    assert after["restack_job"]["base_commit"] == gh.head("main")
    assert after["restack_job"]["run_id"] != queued["run_id"] and core.store.verify() == []


@pytest.mark.parametrize("progress", [None, {"previous_turn": "first"}, {"previous_turn": "first", "sending": True}])
def test_old_manual_stop_respects_send_history(pending_conflict, progress, monkeypatch):
    cfg, core, home, gh, pid = pending_conflict
    job = core._packet(pid)["restack_job"]
    original = {k: v for k, v in job.items() if k not in ("problem", "thread_id", "parent_head")}
    if progress:
        core.store.append("pr_restack_pending", actor="dispatcher", subject=pid, payload={
            "job": {**original, "stage": "agent", **progress}})
    core.store.append("pr_restack_pending", actor="dispatcher", subject=pid, payload={
        "job": {**original, "stage": "manual"}, "attention": True, "note": "Restack needs you"})
    core.store.rebuild_index()
    harvest_once(cfg, core.store, home, cmd=gh)
    after = core._packet(pid)
    if progress:
        assert after["restack_attention"] and after["restack_job"]["stage"] == "manual"
        monkeypatch.setattr(codex_app, "latest_turn", lambda *args: {"status": "inProgress"})
        with pytest.raises(HandleError, match="still be running"):
            core.pr_rebase(CHIEF, pid)
    else:
        assert not after["restack_attention"] and after["restack_job"]["stage"] == "conflict"
        assert after["restack_job"]["run_id"] != job["run_id"]
    assert core.store.verify() == []


@pytest.mark.parametrize("case", ["origin", "fork", "missing worktree", "thread"])
def test_recovery_rechecks_safety_before_resuming(pending_conflict, case, monkeypatch):
    cfg, core, home, gh, pid = pending_conflict
    p = core._packet(pid)
    wt = Path(p["worktree"])
    if case == "origin":
        git("remote", "set-url", "--push", "origin", str(gh.repo.parent / "other.git"), cwd=wt)
    elif case == "fork":
        gh.prs[0]["isCrossRepository"] = True
    elif case == "missing worktree":
        git("worktree", "move", str(wt), str(gh.repo.parent / "moved"), cwd=gh.repo)
    else:
        def missing(*args, **kwargs):
            raise codex_app.AppServerError("Thread cannot be restored")

        monkeypatch.setattr(codex_app, "set_thread_archived", missing)
    monkeypatch.setattr(agents, "execute_app_thread", lambda *a, **kw: pytest.fail("unsafe resume"))
    dispatch_once(cfg, core.store, home, cmd=gh)
    after = core._packet(pid)
    assert after["restack_attention"] and not after["restack_job"].get("sending")
    assert "ask chief for a rebase" in after["restack_note"].lower()
    assert after["restack_job"]["stage"] == "manual" and gh.head(p["branch"]) == p["pr_head"]
    assert core.store.verify() == []


@pytest.mark.parametrize("case", ["stack", "review", "auto", "missing push", "join before harvest"])
def test_conflict_uses_original_thread_without_taking_a_lane(case, request, handoffs, monkeypatch):
    wakes = []

    def kick(home):
        with agents.locked(home, "harvester"):
            wakes.append(home)

    monkeypatch.setattr(launchd, "kick_dispatcher", kick)
    if case == "stack":
        cfg, core, home, gh, root, child = request.getfixturevalue("stack")
        p = core._packet(child)
        old = gh.head(p["branch"])
        advance(core, root, conflict=True)
        harvest_once(cfg, core.store, home, cmd=gh)
    else:
        cfg, core, home, gh = handoffs
        cfg.project["merge_policy"] = "auto" if case == "auto" else "review"
        child = open_handoff(handoffs, "child")
        p = core._packet(child)
        old = gh.head(p["branch"])
        commit_file(gh.repo, "child", "base update")
        git("push", "origin", "main", cwd=gh.repo)
        note = core.pr_rebase(CHIEF, child)["note"]
        assert "agent about to start" in note
        assert "already pending" in core.pr_rebase(CHIEF, p["handle"])["note"]
        assert len(core.store.events(kinds=["pr_rebase_requested"])) == 1
    assert wakes == [home]
    assert core._packet(child)["restack_job"]["stage"] == "conflict"
    wt = Path(p["worktree"])
    assert git("rev-parse", "HEAD", cwd=wt).strip() == old and not git("status", "--porcelain", cwd=wt)
    if case != "auto":
        other = approve(core)
        core.store.append("run_started", actor="dispatcher", subject=other)
    waiting = approve(core)
    assert next_packet(core.store) is None
    methods = []
    server = Mock(spec=codex_app.AppServer)

    def rpc(method, params, **kw):
        methods.append(method)
        if method == "thread/list":
            return {"data": [{"id": p["thread_id"]}]}
        if method == "thread/unarchive" or method == "thread/archive":
            return {}
        if params.get("ephemeral"):
            return {"model": "codex", "reasoningEffort": "high", "serviceTier": "default"}
        assert params["threadId"] == p["thread_id"]
        if method == "thread/resume":
            assert params["config"]["sandbox_workspace_write"]["network_access"] is True
            return {"thread": {"id": p["thread_id"]}}
        if method == "thread/read":
            return {"thread": {"turns": [{"id": "latest", "status": "completed"}]}}
        if method == "thread/turns/list":
            return {"data": [{"id": turn, "status": "completed", "itemsView": "full", "items": []}
                             for turn in ("latest", "first")]}
        assert method == "turn/start"
        assert "outputSchema" not in params
        assert holds_handoff_lane(core.store, child) == (case == "auto")
        assert next_packet(core.store) is None
        if case != "auto":
            core.store.append("run_failed", actor="dispatcher", subject=other)
            assert next_packet(core.store)["id"] == waiting
        job = core._packet(child)["restack_job"]
        message = params["input"][0]["text"]
        assert job["base_commit"] in message and job["old_base"] in message
        with pytest.raises(CommandError):
            run_cmd(["git", "rebase", "--onto", job["base_commit"], job["old_base"]], cwd=wt)
        (wt / "child").write_text("resolved\n")
        git("add", "child", cwd=wt)
        git("-c", "core.editor=true", "rebase", "--continue", cwd=wt)
        ref = "refs/heads/" + p["branch"]
        lease = f"--force-with-lease={ref}:{old}"
        assert lease in message and p["pr_url"] in message
        assert ("Merge it using" in message) == (case == "auto")
        if case != "missing push":
            git("push", lease, "origin", f"HEAD:{ref}", cwd=wt)
        if case == "auto":
            gh.squash(gh.prs[0])
            git("push", "origin", "--delete", p["branch"], cwd=wt)
            git("switch", "--detach", cwd=wt)
            git("branch", "-D", p["branch"], cwd=wt)
            # Harvest during the active turn waits for the result.
            harvest_once(cfg, core.store, home, cmd=gh)
            assert core._packet(child)["state"] == "merge_blocked"
        return {"turn": {"id": "resolution"}}

    server.request.side_effect = rpc
    server.next_message.return_value = {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server)
    assert "waiting to verify" in dispatch_once(cfg, core.store, home, cmd=gh)
    assert holds_handoff_lane(core.store, child) == (case == "auto")
    assert "thread/unarchive" in methods and methods.count("thread/resume") == methods.count("turn/start") == 1
    if case == "auto":
        def delayed(argv, **kwargs):
            if argv[:3] == ["gh", "pr", "view"]:
                raise CommandError("GitHub temporarily unavailable")
            return gh(argv, **kwargs)
        harvest_once(cfg, core.store, home, cmd=delayed)
        assert core._packet(child)["restack_job"]["stage"] == "verify"
        assert not core.store.events(kinds=["packet_merged"])
    if case == "join before harvest":
        subprocess.run([sys.executable, "-m", "shape_manipulator.cli", "attach", child], check=True, timeout=10)
        assert not holds_handoff_lane(core.store, child)
    harvest_once(cfg, core.store, home, cmd=gh)
    pr = next(pr for pr in gh.prs if pr["url"] == p["pr_url"])
    if case == "join before harvest":
        assert core._packet(child)["joined"] and not pr["comments"]
    elif case == "missing push":
        assert core._packet(child)["restack_attention"] and not pr["comments"]
        assert gh.head(p["branch"]) == old
    else:
        assert "(agent)" in pr["comments"][0]["body"]
        assert core._packet(child)["pr_head"] == git("rev-parse", "HEAD", cwd=wt).strip()
        assert (core._packet(child)["state"] == "merged") == (case == "auto")
    assert not any(call[:2] == ["git", "push"] and f"--force-with-lease=refs/heads/{p['branch']}:{old}" in call
                   for call in gh.calls)
    assert wakes == ([home, home] if case == "auto" else [home])
    assert core.store.verify() == []


@pytest.fixture
def pending_conflict(handoffs):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "topic")
    commit_file(gh.repo, "topic", "new base")
    git("push", "origin", "main", cwd=gh.repo)
    core.pr_rebase(CHIEF, pid)
    return cfg, core, home, gh, pid


@pytest.mark.parametrize("case", ["dispatcher crash", "lost ack", "missing receipt", "upgrade before send"])
def test_conflict_recovers_one_request_across_restart_and_upgrade(pending_conflict, case, monkeypatch):
    cfg, core, home, gh, pid = pending_conflict
    store = core.store
    run = partial(dispatch_once, cfg, store, home, cmd=gh)
    job = core._packet(pid)["restack_job"]
    history = [{"id": "kickoff", "status": "completed", "itemsView": "full", "items": []}]
    server = Mock(spec=codex_app.AppServer)
    starts, marks = [], []

    def rpc(method, params, **kwargs):
        if params.get("ephemeral"):
            return {"model": "codex", "reasoningEffort": "high", "serviceTier": "default"}
        if method == "thread/list":
            return {"data": []}
        if method == "thread/archive":
            return {}
        if method == "thread/resume":
            return {"thread": {"id": params["threadId"]}}
        if method == "thread/read":
            return {"thread": {"turns": history}}
        if method == "thread/turns/list":
            if case == "upgrade before send" and not marks:
                marks.append(upgrade_pending.mark(home))
            return {"data": history}
        assert method == "turn/start"
        starts.append(params["clientUserMessageId"])
        assert starts == [job["run_id"]]
        assert core._packet(pid)["restack_job"]["sending"]
        if case != "missing receipt":
            history[:] = [{"id": "resolution", "status": "completed", "itemsView": "full",
                           "items": [{"type": "userMessage", "clientId": starts[0]}]}]
        if case == "dispatcher crash":
            raise RuntimeError("dispatcher crashed")
        raise codex_app.AppServerDisconnected("lost acknowledgement")

    server.request.side_effect = rpc
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server)
    if case == "upgrade before send":
        assert run() == upgrade_pending.PAUSED and not starts
        assert not core._packet(pid)["restack_job"].get("sending")
        marks[0].unlink()
    if case == "dispatcher crash":
        with pytest.raises(RuntimeError, match="dispatcher crashed"):
            run()
    else:
        assert "reconnect" in run()
    claim = core._packet(pid)["restack_job"]
    assert claim["stage"] == "agent" and claim["previous_turn"] == "kickoff"
    mark = upgrade_pending.mark(home)
    store.rebuild_index()
    assert run() == upgrade_pending.PAUSED
    assert core._packet(pid)["restack_job"] == claim
    mark.unlink()
    if case == "missing receipt":
        assert "Could not confirm delivery" in run()
        assert core._packet(pid)["restack_attention"] and core._packet(pid)["restack_job"]["sending"]
        store.rebuild_index()
        assert run() == "nothing to dispatch"
        history[0]["status"] = "inProgress"
        with pytest.raises(HandleError, match="may still be running"):
            core.pr_rebase(CHIEF, pid)
        assert run() == "nothing to dispatch"
        history[0]["status"] = "completed"
        assert "agent about to start" in core.pr_rebase(CHIEF, pid)["note"]
        assert core._packet(pid)["restack_job"]["run_id"] != starts[0]
    else:
        assert "waiting to verify" in run()
        assert core._packet(pid)["restack_job"]["run_id"] == job["run_id"]
    assert starts == [job["run_id"]] and store.verify() == []


@pytest.mark.parametrize("case", ["missing target", "old parent", "new parent", "changed branch"])
def test_recovery_verifies_target_branch_and_both_parent_histories(stack, monkeypatch, case):
    _, core, _, gh, _, child = stack
    p = core._packet(child)
    tip, head = outside_rebase(stack, rewrite=True)
    gh.squash(gh.prs[0])
    wt = Path(p["worktree"])
    (wt / "draft").write_text("local edit")
    tick(stack)

    def wrong_result(wt, job):
        assert job["lease"] == head and job["base_commit"] == gh.head("main")
        assert job["old_base"] == p["base_commit"] and job["parent_head"] == tip
        if case != "missing target":
            git("rebase", "--onto", "main", tip, cwd=wt)
        if case in ("old parent", "new parent"):
            git("merge", "--no-edit", "-s", "ours", tip if case == "new parent" else p["base_commit"], cwd=wt)
        commit_file(wt, "more", "result")
        push_head(p, head)
        if case == "changed branch":
            gh.prs[1]["headRefName"] = gh.prs[0]["headRefName"]
        return "Done"

    after = resume_rebase(monkeypatch, stack[:4], child, wrong_result)
    assert after["restack_attention"] and after["restack_job"]["stage"] == "manual"
    reason = {"missing target": "does not contain the target", "changed branch": "PR identity"}.get(
        case, "old parent's commits")
    assert reason in after["restack_note"]
    assert not gh.prs[1]["comments"] and not core.store.events(kinds=["pr_restacked"])
    assert (wt / "draft").read_text() == "local edit"


def test_conflict_reconnects_while_a_handoff_is_still_running(pending_conflict, monkeypatch):
    cfg, core, home, gh, pid = pending_conflict
    other = approve(core)
    started, finish, recovered = Event(), Event(), Event()
    receipts = []
    monkeypatch.setattr(codex_app, "latest_completed_turn", lambda *a: "kickoff")
    monkeypatch.setattr(dispatch, "CONFLICT_RETRY_SECONDS", 1)
    monkeypatch.setattr(restack.implementer, "resume_settings", lambda *a: {})

    def handoff(_, plan):
        assert plan.subject == other
        started.set()
        assert finish.wait(15)
        return RunResult(plan.run_id, 0, "Question?", 1)

    def resolve(plan, **kwargs):
        assert started.wait(10)
        assert core._packet(other)["state"] == "running" and not finish.is_set()
        receipts.append((plan.reply.client_id, plan.reply.blocked_turn_id))
        if len(receipts) == 1:
            plan.reply.before_send()
            raise codex_app.AppServerDisconnected("mid-turn")
        assert receipts[0] == receipts[1]
        recovered.set()
        return RunResult(plan.run_id, 0, "Pushed", 1, turn_id="resolution")

    monkeypatch.setattr(agents, "execute_app_thread", resolve)
    with ThreadPoolExecutor(1) as pool:
        worker = pool.submit(dispatch_once, cfg, core.store, home, cmd=gh, run_agent=handoff, drain=True)
        try:
            assert recovered.wait(10)
        finally:
            finish.set()
        worker.result(timeout=10)
    assert len(receipts) == 2 and core._packet(pid)["restack_job"]["stage"] == "verify"
    assert core.store.verify() == []


def test_conflict_waits_for_harvest_and_backs_off_on_a_busy_worker(pending_conflict, monkeypatch):
    cfg, core, home, gh, pid = pending_conflict
    store = core.store
    with agents.locked(home, "harvester"):
        assert dispatch_once(cfg, store, home, cmd=gh) == "nothing to dispatch"
        assert core._packet(pid)["restack_job"]["stage"] == "conflict"
    clock = SimpleNamespace(now=0)
    clock.monotonic = lambda: clock.now
    attempts = []
    resolve = restack.Restack.resolve

    def record(*args):
        attempts.append(clock.now)
        assert len(attempts) <= 3
        return resolve(*args)

    def sleep(seconds):
        clock.now += seconds
        if len(attempts) == 3:
            clock.mark = upgrade_pending.mark(home)

    clock.sleep = sleep
    monkeypatch.setattr(dispatch, "time", clock)
    monkeypatch.setattr(restack.Restack, "resolve", record)
    with agents.locked(home, f"implementer-{pid}"):
        assert dispatch_once(cfg, store, home, cmd=gh, drain=True) == upgrade_pending.PAUSED
    assert attempts == [0, dispatch.CONFLICT_RETRY_SECONDS, 3 * dispatch.CONFLICT_RETRY_SECONDS]
    assert core._packet(pid)["restack_job"]["stage"] == "agent"
    clock.mark.unlink()

    # Joining between attempts ends unattended recovery. No review lane
    # changed hands, so the join shouldn't kick dispatch for this approval.
    waiting = approve(core)
    wakes = []
    monkeypatch.setattr(launchd, "kick_dispatcher", wakes.append)
    monkeypatch.setattr(cli.os, "chdir", lambda path: None)
    monkeypatch.setattr(cli, "_interactive", lambda argv, **kwargs: 0)
    assert cli.main(["attach", pid]) == 0
    assert core._packet(pid)["joined"] and not wakes
    assert dispatch._claim_next(cfg, store, home, "dispatcher", (), ()).packet["id"] == waiting


def test_conflict_refuses_a_push_after_the_lease_was_pinned(pending_conflict):
    cfg, core, home, gh, pid = pending_conflict
    p = core._packet(pid)
    lease = p["restack_job"]["lease"]
    ref = "refs/heads/" + p["branch"]
    git("push", f"--force-with-lease={ref}:{lease}", "origin", f"main:{ref}", cwd=gh.repo)
    assert "waiting for a fresh rebase" in dispatch_once(cfg, core.store, home, cmd=gh)
    assert gh.head(p["branch"]) == gh.head("main") != lease
    renewed = core._packet(pid)
    assert not renewed["restack_attention"] and not renewed["restack_job"].get("sending")
    assert renewed["restack_job"]["stage"] == "requested" and renewed["restack_job"]["lease"] == lease
    tick((*pending_conflict[:4], None, pid))
    assert core._packet(pid)["restack_job"]["lease"] == gh.head("main")
    assert core._packet(pid)["restack_job"]["stage"] == "conflict"


@pytest.mark.parametrize("outside", [False, True])
def test_lease_rejects_racing_push_without_replacing_it(stack, outside, monkeypatch):
    cfg, core, home, gh, root, child = stack
    p = core._packet(child)
    if outside:
        _, lease = outside_rebase(stack, rewrite=True)
        gh.squash(gh.prs[0])
    else:
        lease = p["pr_head"]
        advance(core, root)
    wt = gh.repo.parent / "contributor"
    git("worktree", "add", "--detach", str(wt), lease, cwd=gh.repo)
    commit_file(wt, "contributor", "keep my edit")
    contributor = git("rev-parse", "HEAD", cwd=wt).strip()
    raced = False

    def race(argv, **kwargs):
        nonlocal raced
        if not raced and argv[:2] == ["git", "push"] and any(a.startswith("--force-with-lease=") for a in argv):
            assert f"--force-with-lease=refs/heads/{p['branch']}:{lease}" in argv
            git("push", "origin", f"HEAD:refs/heads/{p['branch']}", cwd=wt)
            raced = True
        return gh(argv, **kwargs)

    harvest_once(cfg, core.store, home, cmd=race)
    tick(stack)
    assert raced and gh.head(p["branch"]) == contributor
    assert "lease" in core._packet(child)["restack_note"]
    events = core.store.events(kinds=["pr_restacked"])
    assert [e.payload["method"] for e in events] == (["external"] if outside else [])
    assert core._packet(child)["pr_head"] == lease and not gh.prs[1]["comments"]

    def reconcile(checkout, job):
        assert job["lease"] == contributor
        assert job["base_branch"] == ("main" if outside else p["base_branch"])
        assert job["base_commit"] == gh.head(job["base_branch"])
        # Keep sm's local rebase and bring across the outside commit from the live head.
        git("cherry-pick", job["lease"], cwd=checkout)
        push_head(p, job["lease"])
        return "Included the contributor's edit."

    after = resume_rebase(monkeypatch, stack[:4], child, reconcile)
    assert not after["restack_attention"] and not after["restack_job"], after["restack_note"]
    assert after["pr_head"] == gh.head(p["branch"])
    assert git("show", "HEAD:contributor", cwd=p["worktree"]).strip() == "keep my edit"
    assert git("rev-parse", "HEAD~2", cwd=p["worktree"]).strip() == after["base_commit"]
    assert all("--force" not in call for call in gh.calls)
    assert core.store.events(kinds=["pr_restacked"])[-1].payload["lease"] == contributor


def test_legacy_child_branch_never_force_pushed(stack):
    cfg, core, home, gh, root, child = stack
    original = core._packet(child)
    # Replay the same packet's pre-ownership events in a fresh store.
    from shape_manipulator.store import Store
    from shape_manipulator.core import Core

    legacy = Store(home / "legacy.db")
    for event in core.store.events():
        if event.kind != "pr_branch_created":
            payload = {key: value for key, value in event.payload.items() if key != "pr_head"}
            legacy.append(event.kind, actor=event.actor, subject=event.subject, payload=payload, ts=event.ts)
    assert Core(legacy)._packet(child)["pr_head"] is None
    advance(core, root)
    old_head = gh.head(original["branch"])
    harvest_once(cfg, legacy, home, cmd=gh)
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

@pytest.mark.parametrize("policy", ["review", "auto"])
@pytest.mark.parametrize("caller", ["cli", "chief"])
def test_request_rebases_ordinary_pr_and_logs_handle(handoffs, policy, caller, capsys):
    cfg, core, home, gh = handoffs
    cfg.project["merge_policy"] = policy
    pid = open_handoff(handoffs, "topic")
    p = core._packet(pid)
    assert not p["owned_branch"] and p["pr_head"] == gh.head(p["branch"])
    # A stray PR target must not override the project base.
    gh.prs[0]["baseRefName"] = "release"
    git("push", "origin", "main:release", cwd=gh.repo)
    commit_file(gh.repo, "base", "update")
    git("push", "origin", "main", cwd=gh.repo)
    gh.prs[0]["mergeStateStatus"] = "BEHIND"
    harvest_once(cfg, core.store, home, cmd=gh)
    if policy == "review":
        assert snapshot(cfg)["packets"][0]["app_actions"] == ["land"]
    if caller == "chief":
        assert "(mechanical)" in core.pr_rebase(CHIEF, pid)["note"]
    else:
        assert cli.main(["rebase", p["handle"]]) == 0
        assert "(mechanical)" in capsys.readouterr().out
        assert core.command_history(CHIEF, "rebase")[0]["args"] == {"packet": p["handle"]}
    ref = "refs/heads/" + p["branch"]
    assert any(f"--force-with-lease={ref}:{p['pr_head']}" in cmd for cmd in gh.calls)
    assert git("rev-parse", "HEAD^", cwd=p["worktree"]).strip() == gh.head("main") != gh.head("release")
    assert gh.prs[0]["baseRefName"] == "main"
    assert len(core.store.events(kinds=["pr_restacked"])) == len(gh.prs[0]["comments"]) == 1
    gh.calls.clear()
    assert "already up to date with main" in core.pr_rebase(CHIEF, pid)["note"]
    assert not any(cmd[:2] in (["git", "push"], ["git", "rebase"]) for cmd in gh.calls)
    assert len(gh.prs[0]["comments"]) == 1 and core.store.verify() == []


def test_decide_can_request_a_rebase_even_when_the_app_hides_it(handoffs, capsys):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "topic")
    commit_file(gh.repo, "base", "update")
    git("push", "origin", "main", cwd=gh.repo)
    gh.prs[0]["mergeStateStatus"] = "BEHIND"
    harvest_once(cfg, core.store, home, cmd=gh)
    snap = snapshot(cfg)
    packet, = snap["packets"]
    assert packet["app_actions"] == ["land"]
    assert cli.main(["decide", packet["handle"], "rebase", "--seen-through", "0"]) == 2
    assert "has changed" in capsys.readouterr().err
    assert not core.store.events(kinds=["pr_rebase_requested"])
    assert cli.main(["decide", packet["handle"], "rebase", "--seen-through", str(snap["through_seq"])]) == 0
    assert "(mechanical)" in capsys.readouterr().out
    event, = core.store.events(kinds=["pr_rebase_requested"])
    assert (event.subject, event.actor) == (pid, "human:app")
    assert git("rev-parse", "HEAD^", cwd=packet["worktree"]).strip() == gh.head("main")
    actions = core.status(CHIEF)["app_actions_since_last_look"]
    assert [a["action"] for a in actions] == ["rebase"]


def test_merge_batch_checks_only_outstanding_prs_and_retries_unknown(handoffs):
    cfg, core, home, gh = handoffs
    ids = [open_handoff(handoffs, name, file) for name, file in [
        ("first", "shared"), ("second", "two"), ("conflict", "shared"),
        ("clean", "four"), ("late", "shared"), ("joined", "shared")]]
    core.store.append("run_joined", actor="human", subject=ids[-1])
    def checks():
        return [cmd[3] for cmd in gh.calls if cmd[:3] == ["gh", "pr", "view"] and "mergeable" in cmd[-1]]

    def harvest():
        gh.calls.clear()
        harvest_once(cfg, core.store, home, cmd=gh)
    harvest()
    assert checks() == []
    gh.squash(gh.prs[0])
    gh.squash(gh.prs[1])
    gh.prs[2].update(mergeable="CONFLICTING", mergeStateStatus="DIRTY")
    gh.prs[4].update(mergeable="UNKNOWN", mergeStateStatus="UNKNOWN")
    gh.prs[5].update(mergeable="CONFLICTING", mergeStateStatus="DIRTY")
    harvest()
    assert checks() == ["3", "4", "5"]
    assert core._packet(ids[2])["restack_job"]["stage"] == "conflict"
    assert core._packet(ids[3])["restack_note"] is None
    assert core._packet(ids[5])["restack_attention"]
    assert [e.subject for e in core.store.events(kinds=["pr_rebase_requested"])] == [ids[2]]
    gh.prs[4].update(mergeable="CONFLICTING", mergeStateStatus="DIRTY")
    harvest()
    assert checks() == ["5"] and core._packet(ids[4])["restack_job"]["stage"] == "conflict"
    gh.squash(gh.prs[3])
    harvest()
    assert checks() == []  # both conflicts already have outstanding requests
    harvest()
    assert checks() == [] and len(core.store.events(kinds=["pr_rebase_requested"])) == 2


def test_request_refusals_and_automatic_attention(handoffs):
    cfg, core, home, gh = handoffs
    merged = open_handoff(handoffs, "merged", "shared")
    moved = open_handoff(handoffs, "moved", "shared")
    missing = open_handoff(handoffs, "missing", "shared", thread=False)
    joined = open_handoff(handoffs, "joined", "shared")
    core.store.append("run_joined", actor="human", subject=joined)
    with pytest.raises(HandleError, match="joined"):
        core.pr_rebase(CHIEF, joined)
    with pytest.raises(HandleError, match="no open PR"):
        core.pr_rebase(CHIEF, propose(core))
    with pytest.raises(HandleError, match="Attached"):
        core.pr_rebase(CHIEF, propose(core, execution="attached"))
    assert cli.main(["rebase", core._packet(joined)["handle"]]) == 2
    assert core.command_history(CHIEF, "rebase")[0]["args"] == {"packet": "[redacted]"}
    gh.squash(gh.prs[0])
    with pytest.raises(HandleError, match="no open PR"):
        core.pr_rebase(CHIEF, merged)
    new = core._packet(moved)
    commit_file(Path(new["worktree"]), "outside", "changed by someone else")
    git("push", "origin", new["branch"], cwd=new["worktree"])
    assert "head moved" in core.pr_rebase(CHIEF, moved)["note"]
    with pytest.raises(HandleError, match="no resumable"):
        core.pr_rebase(CHIEF, missing)
    for pr in gh.prs[1:]:
        pr.update(mergeable="CONFLICTING", mergeStateStatus="DIRTY")
    harvest_once(cfg, core.store, home, cmd=gh)
    assert core._packet(moved)["restack_job"]["lease"] == gh.head(new["branch"])
    assert core._packet(moved)["restack_job"]["stage"] == "conflict" and not core._packet(moved)["restack_attention"]
    for pid in (missing, joined):
        assert core._packet(pid)["restack_attention"]
    assert "Needs you · restack pending" in cli.board(cfg, core.store, home)
    assert not core.store.events(kinds=["pr_restacked"])


@pytest.mark.parametrize("source", ["chief", "harvest"])
def test_requested_stack_reuses_parent_boundary(stack, source):
    cfg, core, home, gh, root, child = stack
    advance(core, root)
    if source == "chief":
        note = restack.request_rebase(cfg, core.store, home, child, CHIEF.actor, cmd=gh)
        assert "Rebased onto feature/root" in note
    else:
        open_handoff((cfg, core, home, gh), "unrelated")
        gh.squash(gh.prs[2])
        gh.prs[1]["mergeable"] = "CONFLICTING"
        tick(stack)
        assert [e.subject for e in core.store.events(kinds=["pr_rebase_requested"])] == [child]
    assert core._packet(child)["base_commit"] == gh.head(gh.prs[0]["headRefName"])
    assert core.store.verify() == []


def test_agent_named_branch_rejects_another_push_destination(handoffs):
    _, core, _, gh = handoffs
    pid = open_handoff(handoffs, "topic")
    p = core._packet(pid)
    commit_file(gh.repo, "base", "update")
    git("push", "origin", "main", cwd=gh.repo)
    other = gh.repo.parent / "other.git"
    git("clone", "--bare", str(gh.repo.parent / "origin.git"), str(other), cwd=gh.repo)
    git("remote", "set-url", "--push", "origin", str(other), cwd=gh.repo)
    with pytest.raises(HandleError, match="origin differs from the PR repository"):
        core.pr_rebase(CHIEF, pid)
    assert git("rev-parse", p["branch"], cwd=other).strip() == p["pr_head"]
    assert gh.head(p["branch"]) == p["pr_head"] and not gh.prs[0]["comments"]


def test_replay_historical_stack_restacks_and_merges(stack):
    cfg, core, home, gh, root, child = stack
    # The old terminal path wrote restack events. Harvest wrote the completions.
    actor = "human:merge-stack"
    previous = restack.Restack(dispatch.Project.from_config(cfg, home), core.store, home, gh, actor)
    gh.squash(gh.prs[0])
    previous.sync(child, expected_head=core._packet(child)["pr_head"])
    assert not previous.post_comments(child)
    gh.squash(gh.prs[1])
    tick(stack)
    events = core.store.events(kinds=["pr_restacked", "pr_restack_commented"])
    assert [event.actor for event in events] == [actor, actor]
    before = [core._packet(pid) for pid in (root, child)]
    assert all(p["state"] == "merged" for p in before)
    assert cli.main(["verify"]) == 0
    assert cli.main(["rebuild-index"]) == 0
    assert cli.main(["verify"]) == 0
    assert [core._packet(pid) for pid in (root, child)] == before
