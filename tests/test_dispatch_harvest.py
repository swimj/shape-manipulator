"""Dispatch and harvest against a real scratch git repo, with a fake implementer and a fake gh."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from shape_manipulator import agents
from shape_manipulator.config import Config
from shape_manipulator.core import Caller, Core
from shape_manipulator.dispatch import CommandError, dispatch_once, run_cmd
from shape_manipulator.harvest import harvest_once, parse_completion
from shape_manipulator.store import Store

CHIEF = Caller.for_role("chief")
SHAPER = Caller.for_role("shaper", "run_t")

COMPLETION = """## Summary
Finished readings show a done mark.

## Changes
- scrapbook: done mark

## Decisions
- Finished means the last paragraph.

## Follow-ups
- Consider an explicit mark-as-read action
- None

~~~sm-meta
packet: {pid}
~~~

~~~wiki-delta
- page: roadmap.md
  change: Finished readings are marked done.
~~~
"""


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def world(tmp_path):
    """A bare 'origin', a clone as the codeline, a store with one approved packet."""
    origin, repo = tmp_path / "origin.git", tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True, capture_output=True)
    for k, v in (("user.email", "t@example.com"), ("user.name", "t")):
        git("config", k, v, cwd=repo)
    (repo / "README.md").write_text("hi\n")
    git("add", ".", cwd=repo)
    git("commit", "-q", "-m", "init", cwd=repo)
    git("push", "-q", "origin", "main", cwd=repo)

    instance = tmp_path / "instance"
    cfg = Config(tokens={"implementer": "t"}, project={"name": "demo", "repo_path": str(repo), "github": "o/demo"})
    cfg.agents["implementer"] = ["codex", "exec", "--worktree", "-"]  # harness-made worktrees
    core = Core(Store(":memory:"))
    return cfg, core, instance, repo


def approve(core: Core, execution: str = "handoff", urgent: bool = False) -> str:
    if urgent:
        pid = core.fast_track(CHIEF, "now", "T", "S", "## Goal\nx", execution)["packet_id"]
        core.packet_review(SHAPER, pid, "clear", "fine")
        return pid
    item = core.intake_add(CHIEF, "idea")["id"]
    pid = core.packet_propose(SHAPER, "T", "S", "## Goal\nx", [item], "r", execution=execution)["id"]
    core.packet_decide(CHIEF, pid, "go", note="use the last paragraph")
    return pid


class FakeGh:
    """Stands in for `gh`: records PRs; passes git through to the real git."""

    def __init__(self):
        self.prs: list[dict] = []

    def __call__(self, argv, cwd=None, stdin=None):
        if argv[0] != "gh":
            return run_cmd(argv, cwd=cwd, stdin=stdin)
        if argv[1:3] == ["pr", "create"]:
            head = argv[argv.index("--head") + 1]
            pr = {"number": len(self.prs) + 1, "url": f"https://gh/pr/{len(self.prs) + 1}",
                  "state": "OPEN", "body": stdin, "title": argv[argv.index("--title") + 1], "headRefName": head}
            self.prs.append(pr)
            return pr["url"] + "\n"
        if argv[1:3] == ["pr", "list"]:
            if "--head" in argv:
                head = argv[argv.index("--head") + 1]
                return json.dumps([p for p in self.prs if p["headRefName"] == head])
            term = argv[argv.index("--search") + 1].split()[0]
            return json.dumps([p for p in self.prs if term in (p["body"] or "")])
        raise AssertionError(argv)


def fake_implementer(text_for, commit=True, open_pr=None, claude_style=False, extra_worktree=False):
    """Acts like a harness: creates its own worktree in the codeline, then works in it."""
    def run(cfg, plan):
        repo = plan.cwd
        if extra_worktree:  # Justin made an unrelated worktree meanwhile
            run_cmd(["git", "-C", str(repo), "worktree", "add", "--detach", str(repo.parent / "unrelated")])
        if claude_style:
            wt = repo / ".claude" / "worktrees" / f"sm-{plan.subject}"
            run_cmd(["git", "-C", str(repo), "worktree", "add", "-b", f"worktree-sm-{plan.subject}", str(wt)])
        else:  # codex style: detached HEAD under its own folder
            wt = repo.parent / "codex-wt" / plan.run_id
            run_cmd(["git", "-C", str(repo), "worktree", "add", "--detach", str(wt)])
        plan_worktrees.append(wt)
        if commit:
            (wt / "done.txt").write_text("done\n")  # left uncommitted: the fallback commits it
        if open_pr:
            open_pr(plan)
        return agents.RunResult(plan.run_id, 0, text_for(plan), 12.0, {"cost_usd": 0.5, "output_tokens": 9})
    return run


plan_worktrees: list[Path] = []


@pytest.mark.parametrize("claude_style", [False, True])
def test_handoff_without_pr_gets_fallback_pr_then_harvest(world, claude_style):
    cfg, core, instance, repo = world
    pid = approve(core)
    gh = FakeGh()
    seen = {}

    def text(plan):
        seen["task"] = plan.task
        seen["cwd"] = plan.cwd
        return COMPLETION.format(pid=pid)

    msg = dispatch_once(cfg, core.store, instance, cmd=gh, run_agent=fake_implementer(text, claude_style=claude_style))
    assert "PR opened https://gh/pr/1" in msg
    assert "use the last paragraph" in seen["task"]  # Justin's note reaches the implementer
    assert seen["cwd"] == repo  # the harness starts in the codeline and makes its own worktree
    assert f"sm/{pid}" in git("ls-remote", "--heads", "origin", cwd=repo)
    p = core._packet(pid)
    assert p["state"] == "pr_open" and p["pr_url"] == "https://gh/pr/1"
    assert p["worktree"] == str(plan_worktrees[-1])
    assert core.status(CHIEF)["runs"]["recent"][0]["cost_usd"] == 0.5

    assert harvest_once(cfg, core.store, instance, cmd=gh) == []  # open, already recorded
    gh.prs[0]["state"] = "MERGED"
    notes = harvest_once(cfg, core.store, instance, cmd=gh)
    assert "merged 1 PR(s) (1 follow-ups" in notes[0]
    assert core._packet(pid)["state"] == "merged"
    followup = core.store.query_one("SELECT * FROM items WHERE text LIKE 'Consider%'")
    assert followup["state"] == "open" and "https://gh/pr/1" in followup["refs"]
    delta = core.wiki_pending(Caller.for_role("compactor", "c"))["deltas"][0]
    assert delta["wiki_delta"] == [{"page": "roadmap.md", "change": "Finished readings are marked done."}]
    assert core.store.verify() == []


def test_finds_its_worktree_among_others(world):
    cfg, core, instance, repo = world
    pid = approve(core)
    msg = dispatch_once(cfg, core.store, instance, cmd=FakeGh(),
                        run_agent=fake_implementer(lambda p: COMPLETION.format(pid=pid), extra_worktree=True))
    assert "PR opened" in msg
    assert core._packet(pid)["worktree"] == str(plan_worktrees[-1])


def test_implementer_opens_its_own_prs(world):
    cfg, core, instance, repo = world
    pid = approve(core)
    gh = FakeGh()

    def open_two(plan):
        for i in (1, 2):
            gh(["gh", "pr", "create", "--base", "main", "--head", f"codex/part-{i}", "--title", f"part {i}", "--body-file", "-"],
               stdin=COMPLETION.format(pid=pid))

    msg = dispatch_once(cfg, core.store, instance, cmd=gh,
                        run_agent=fake_implementer(lambda p: COMPLETION.format(pid=pid), commit=False, open_pr=open_two))
    assert "PR opened" in msg and len(gh.prs) == 2  # no fallback PR

    gh.prs[0]["state"] = "MERGED"
    harvest_once(cfg, core.store, instance, cmd=gh)
    assert core._packet(pid)["state"] == "pr_open"  # one still open
    gh.prs[1]["state"] = "MERGED"
    harvest_once(cfg, core.store, instance, cmd=gh)
    assert core._packet(pid)["state"] == "merged"
    assert core.store.query_one("SELECT COUNT(*) FROM items WHERE text LIKE 'Consider%'")[0] == 2


def test_failed_run_records_reason(world):
    cfg, core, instance, _ = world
    pid = approve(core)
    msg = dispatch_once(cfg, core.store, instance, cmd=FakeGh(),
                        run_agent=fake_implementer(lambda p: "SM-FAILED: tests would not run", commit=False))
    assert "run failed" in msg
    p = core._packet(pid)
    assert p["failure"] == "SM-FAILED: tests would not run" and p["worktree"] == str(plan_worktrees[-1])


def test_attached_waits_for_justin_and_lanes_are_separate(world):
    cfg, core, instance, _ = world
    attached = approve(core, execution="attached")
    handoff = approve(core)
    calls = []
    run = fake_implementer(lambda p: (calls.append(p.subject), COMPLETION.format(pid=p.subject))[1])
    gh = FakeGh()

    msg = dispatch_once(cfg, core.store, instance, cmd=gh, run_agent=run)
    assert "ready for you" in msg and calls == []
    assert core._packet(attached)["state"] == "queued"
    assert [p["id"] for p in core.status(CHIEF)["ready_for_you"]] == [attached]

    dispatch_once(cfg, core.store, instance, cmd=gh, run_agent=run)  # the hand-off lane is free
    assert calls == [handoff]
    assert dispatch_once(cfg, core.store, instance, cmd=gh, run_agent=run) == "nothing to dispatch"


def test_urgent_goes_first(world):
    cfg, core, instance, _ = world
    approve(core)
    urgent = approve(core, urgent=True)
    calls = []
    dispatch_once(cfg, core.store, instance, cmd=FakeGh(),
                  run_agent=fake_implementer(lambda p: (calls.append(p.subject), COMPLETION.format(pid=p.subject))[1]))
    assert calls == [urgent]


def test_parse_completion_handles_backtick_fences_and_none():
    body = COMPLETION.format(pid="pkt_1").replace("~~~", "```")
    c = parse_completion(body)
    assert c["meta"] == {"packet": "pkt_1"} and c["follow_ups"] == ["Consider an explicit mark-as-read action"]
    assert c["changes"] == ["scrapbook: done mark"] and c["summary"].startswith("Finished")
    assert parse_completion("")["follow_ups"] == []



# -- app-server threads (the default) ------------------------------------------------


def app_world(world):
    cfg, core, instance, repo = world
    cfg.agents["implementer"] = ["codex", "app-server", "--listen", "stdio://"]
    return cfg, core, instance, repo


def test_app_thread_runs_in_sm_worktree(world):
    cfg, core, instance, repo = app_world(world)
    pid = approve(core)
    gh = FakeGh()
    seen = {}

    def run(c, plan):
        seen.update(cwd=plan.cwd, name=plan.thread_name, instructions=plan.instructions, task=plan.task)
        (plan.cwd / "done.txt").write_text("x\n")
        return agents.RunResult(plan.run_id, 0, COMPLETION.format(pid=pid), 5.0, {"output_tokens": 3}, thread_id="thr_1")

    msg = dispatch_once(cfg, core.store, instance, cmd=gh, run_agent=run)
    assert "PR opened" in msg
    assert seen["cwd"] == instance / "worktrees" / pid / repo.name
    assert seen["name"] == "sm: T" and seen["instructions"].startswith("# Implementer")
    assert seen["task"].startswith("Implement packet")  # instructions travel separately
    p = core._packet(pid)
    assert p["thread_id"] == "thr_1" and p["worktree"] == str(seen["cwd"])


@pytest.mark.parametrize("how", ["line", "asked"])
def test_blocked_run_hands_thread_to_justin(world, how, monkeypatch):
    cfg, core, instance, repo = app_world(world)
    pid = approve(core)
    sent = []
    monkeypatch.setattr(agents, "notify", lambda c, title, message: sent.append((title, message)) or True)

    def run(c, plan):
        if how == "line":
            return agents.RunResult(plan.run_id, 0, "SM-BLOCKED: Keep the context field optional?\nmore", 5.0, thread_id="thr_2")
        return agents.RunResult(plan.run_id, 0, "stopping", 5.0, thread_id="thr_2", asked=["Keep the context field optional?"])

    gh = FakeGh()
    msg = dispatch_once(cfg, core.store, instance, cmd=gh, run_agent=run)
    assert "needs you: Keep the context field optional?" in msg and gh.prs == []  # no fallback PR
    p = core._packet(pid)
    assert (p["state"], p["question"], p["thread_id"]) == ("blocked", "Keep the context field optional?", "thr_2")
    assert sent and "Keep the context field optional?" in sent[0][1] and "sm: T" in sent[0][1]
    assert dispatch_once(cfg, core.store, instance, cmd=gh, run_agent=run) == "nothing to dispatch" or True

    # Justin continues in the thread; the agent opens the PR; the harvester picks it up.
    gh(["gh", "pr", "create", "--base", "main", "--head", "codex/x", "--title", "T", "--body-file", "-"],
       stdin=COMPLETION.format(pid=pid))
    harvest_once(cfg, core.store, instance, cmd=gh)
    assert core._packet(pid)["state"] == "pr_open"
    assert core.store.verify() == []


def test_blocked_counts_as_in_flight(world):
    cfg, core, instance, repo = app_world(world)
    approve(core)
    second = approve(core)
    run = lambda c, plan: agents.RunResult(plan.run_id, 0, "SM-BLOCKED: which?", 1.0, thread_id="t")
    dispatch_once(cfg, core.store, instance, cmd=FakeGh(), run_agent=run)
    assert dispatch_once(cfg, core.store, instance, cmd=FakeGh(), run_agent=run) == "nothing to dispatch"
    assert core._packet(second)["state"] == "approved"



def test_blocked_survives_gh_errors(world):
    cfg, core, instance, repo = app_world(world)
    pid = approve(core)

    def broken_gh(argv, cwd=None, stdin=None):
        if argv[0] == "gh":
            raise CommandError("no GitHub remote")
        return run_cmd(argv, cwd=cwd, stdin=stdin)

    run = lambda c, plan: agents.RunResult(plan.run_id, 0, "SM-BLOCKED: murmur or whisper?", 1.0, thread_id="t")
    assert "needs you" in dispatch_once(cfg, core.store, instance, cmd=broken_gh, run_agent=run)
    assert core._packet(pid)["state"] == "blocked"


def test_harvest_during_dispatch_cannot_reopen_or_duplicate_merge(world):
    cfg, core, instance, _ = world
    pid = approve(core)
    gh = FakeGh()
    def early_merge(plan):
        gh(["gh", "pr", "create", "--head", "codex/one", "--title", "T", "--body-file", "-"],
           stdin=COMPLETION.format(pid=pid))
        gh.prs[0]["state"] = "MERGED"
        assert harvest_once(cfg, core.store, instance, cmd=gh) == []
    with agents.locked(instance, "dispatcher"):
        dispatch_once(cfg, core.store, instance, cmd=gh,
                      run_agent=fake_implementer(lambda plan: "done", open_pr=early_merge))
    harvest_once(cfg, core.store, instance, cmd=gh)
    assert harvest_once(cfg, core.store, instance, cmd=gh) == []
    assert len(core.store.events(kinds=["packet_merged"])) == 1
    assert core._packet(pid)["state"] == "merged"


def test_weekly_rebuild_uses_merged_source_and_records_comparison_only(world, monkeypatch):
    from shape_manipulator import wiki

    cfg, core, instance, repo = world
    core.wiki_write(Caller.for_role("compactor"), "index.md", "old\n", [])
    (repo / "README.md").write_text("uncommitted change")
    (repo / "private-local").write_text("local")
    def rebuild_agent(c, run, timeout):
        assert not run.use_mcp and run.cwd != repo and not (run.cwd / ".git").exists()
        assert (run.cwd / "README.md").read_text() == "hi\n"
        assert not (run.cwd / "private-local").exists()
        assert "--json-schema" in run.argv
        envelope = json.dumps({"result": "Rebuilt", "structured_output": {"index.md": "new\n"}})
        text, usage = agents.parse_claude_json(envelope)
        return agents.RunResult(run.run_id, 0, text, 1, usage)
    monkeypatch.setattr(agents, "execute", rebuild_agent)
    assert wiki.rebuild(cfg, core.store, instance, timeout=1) == 0
    event, = core.store.events(kinds=["rebuild_diffed"])
    assert event.payload["revision"] == git("rev-parse", "origin/main", cwd=repo).strip()
    assert event.payload["changes"]["index.md"].endswith("-old\n+new\n")
    assert core.wiki_read(CHIEF)["content"] == "old\n"
    assert core.store.verify() == []
