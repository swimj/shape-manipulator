"""Review feedback through the chief, with a real Git remote and a resumable Codex fixture."""

import json
from datetime import date
from functools import partial
from pathlib import Path
from unittest.mock import Mock

import pytest

from shape_manipulator import agents, chief_events, cli, codex_app, completion, feedback_reply, implementer_tools, pr_feedback, routes
from shape_manipulator.codex_app import AppServer
from shape_manipulator.core import HandleError, holds_handoff_lane
from shape_manipulator.dispatch import CommandError, dispatch_once, next_packet
from shape_manipulator.overview import heartbeat, snapshot
from shape_manipulator.store import Store

from test_dispatch_harvest import CHIEF, Writer, approve, git, harvest_and_complete, propose, world
from test_restack import commit_file, handoffs, merge_number, open_handoff, outside_rebase, stack, tick


@pytest.fixture(autouse=True)
def feedback_github(handoffs, monkeypatch):
    gh = handoffs[3]
    monkeypatch.setattr(pr_feedback, "request", partial(pr_feedback.request, cmd=gh))


def report(outcome, reply):
    return json.dumps({"outcome": outcome, "reply": reply})


class FeedbackServer:
    """Keep the receipt and terminal message across independent app-server connections."""

    outcomes = {"answered", "fixed", "needs_decision"}

    def __init__(self, packet, archive, on_start, last_message, disconnect):
        self.packet = packet
        self.archive = archive / "archived" / packet["thread_id"]
        self.on_start = on_start
        self.last_message = last_message
        self.disconnect = disconnect
        self.methods = []
        self.messages = []
        self.receipt = None
        self.turn = {"id": "kickoff", "items": [], "itemsView": "full", "status": "completed"}
        self.server = Mock(spec=AppServer)
        self.server.request.side_effect = self.request
        self.server.next_message.side_effect = self.next_message

    def request(self, method, params, **kwargs):
        self.methods.append(method)
        settings = {"model": "codex", "reasoningEffort": "high", "serviceTier": "default"}
        thread = self.packet["thread_id"]
        if params.get("ephemeral"):
            return settings
        if method == "config/read":
            return {"config": {}}
        if method == "mcpServerStatus/list":
            return {"data": [{"name": implementer_tools.SERVER, "runtimeStatus": "connected",
                              "tools": sorted(implementer_tools.TOOLS)}]}
        if method == "thread/list":
            return {"data": [{"id": thread}] if self.archive.exists() else []}
        assert params["threadId"] == thread
        if method == "thread/unarchive":
            self.archive.unlink()
        elif method == "thread/archive":
            self.archive.touch(exist_ok=False)
        elif method == "thread/resume":
            self.inbox = params["config"]["mcp_servers.sm_implementer"]
            assert not self.archive.exists()
            wt = Path(self.packet["worktree"])
            assert Path(params["cwd"]) == wt
            roots = [git("rev-parse", "--path-format=absolute", opt, cwd=wt).strip()
                     for opt in ("--git-common-dir", "--git-dir")]
            assert params["config"]["sandbox_workspace_write"] == {"network_access": True, "writable_roots": roots}
            return {"thread": {"id": thread}, **settings}
        elif method == "thread/read":
            return {"thread": {"turns": [self.turn]}}
        elif method == "thread/turns/list":
            return {"data": [self.turn]}
        else:
            assert method == "turn/start"
            schema = params["outputSchema"]
            assert schema["additionalProperties"] is False
            assert set(schema["required"]) == {"outcome", "reply"}
            assert set(schema["properties"]["outcome"]["enum"]) == self.outcomes
            assert self.receipt is None, "feedback was sent twice"
            self.receipt = params["clientUserMessageId"]
            self.turn = {"id": "revision", "itemsView": "full", "status": "inProgress",
                         "items": [{"type": "userMessage", "clientId": self.receipt}]}
            self.on_start(params["input"][0]["text"])
            self.messages = [
                {"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": self.last_message}}},
                {"method": "turn/completed", "params": {"turn": {"id": "revision", "status": "completed"}}},
            ]
            if self.disconnect == "lost ack":
                self.turn.update(status="completed")
                self.turn["items"].append(self.messages[0]["params"]["item"])
                raise codex_app.AppServerDisconnected("lost turn/start acknowledgement")
            if self.disconnect == "mid-turn":
                self.messages.insert(0, {"method": "__closed__"})
            return {"turn": {"id": "revision"}}
        return {}

    def next_message(self, timeout):
        msg = self.messages.pop(0)
        if msg["method"] == "item/completed":
            self.turn["items"].append(msg["params"]["item"])
        if msg["method"] == "turn/completed":
            self.turn.update(status="completed")
        return msg


@pytest.mark.parametrize("urgent", [False, True])
@pytest.mark.parametrize(("policy", "push", "disconnect"), [
    ("review", True, None), ("auto", True, None), ("review", False, None),
    ("review", True, "mid-turn"), ("review", False, "lost ack"),
])
def test_feedback_turn(handoffs, archive_codex, monkeypatch, policy, push, disconnect, urgent):
    cfg, core, home, gh = handoffs
    cfg.project["merge_policy"] = policy
    pid = open_handoff(handoffs, "topic", urgent=urgent)
    if urgent:
        busy = approve(core)
        core.store.append("run_started", actor="dispatcher", subject=busy)
    packet = core._packet(pid)
    message = '  Change the label to "Apply".\n\nKeep the shortcut.  '
    assert cli.main(["feedback", packet["handle"], message]) == 0
    event, = core.store.events(kinds=["pr_feedback_requested"])
    assert event.actor == "human:chief" and event.payload["message"] == message
    assert core.command_history(CHIEF, "feedback")[0]["args"] == {"packet": packet["handle"], "message": "[redacted]"}
    assert "shortcut" not in (home / "commands.jsonl").read_text()

    def view():
        snap = snapshot(cfg)
        assert snap["version"] == 1
        return next(p for p in snap["packets"] if p["id"] == pid)

    assert view()["feedback_stage"] == "queued" and "activity" not in view()
    assert snapshot(cfg)["events"][0]["detail"] == "Justin via chief · PR feedback requested"
    assert "PR feedback in progress" in cli.board(cfg, core.store, home)
    assert holds_handoff_lane(core.store, pid) == (policy == "auto" and not urgent)
    ordinary = approve(core)
    advance = approve(core, urgent=True)
    reply = "The old label was unclear. Pushed Apply." if push else "Should the shortcut also work in the dialog?"
    outcome = "fixed" if push else "needs_decision"
    last_message = report(outcome, reply)

    def on_start(prompt):
        from shape_manipulator.mcp_server import RoleTokenVerifier

        path = Path(server.inbox["args"][-1])
        caller = RoleTokenVerifier(cfg, core).caller(json.loads(path.read_text())["token"])
        assert caller.implementer.run_id == server.receipt
        receipt = core.handin_submit(caller, "Follow-up", "Another label is unclear")
        source = core.handin_get(CHIEF, receipt["id"])["source_packet"]
        assert source["id"] == pid and source["run_id"] == server.receipt and source["pr_url"] == packet["pr_url"]
        assert prompt.startswith(message + "\n\n")
        assert prompt.count(agents.UNATTENDED_GITHUB_INSTRUCTION) == 1
        assert packet["pr_url"] in prompt and packet["branch"] in prompt
        assert "--force-with-lease=refs/heads/" + packet["branch"] + ":" + packet["pr_head"] in prompt
        assert ("Only after you push a fix in this turn, merge" in prompt) == (policy == "auto")
        assert ("Leave the PR open" in prompt) == (policy == "review")
        assert holds_handoff_lane(core.store, pid) == (not urgent)
        assert next_packet(core.store)["id"] == advance
        assert next_packet(core.store, active={advance}) is None
        active = view()
        assert active["feedback_stage"] == "agent" and active["run_id"] == server.receipt
        assert active["run_started_at"] and active["activity"] == []
        assert active["run_id"] in cli.board(cfg, core.store, home)
        with pytest.raises(HandleError, match="feedback is already pending"):
            core.pr_feedback(CHIEF, pid, "one more")
        before = core.store.max_seq()
        with pytest.raises(HandleError, match="feedback is already pending"):
            core.pr_rebase(CHIEF, pid)
        assert core.store.max_seq() == before
        wt = Path(packet["worktree"])
        commit_file(wt, "label.txt", "Apply")
        if push:
            git("push", "origin", packet["branch"], cwd=wt)
        if policy == "auto":
            gh.squash(gh.prs[0])
            git("switch", "--detach", cwd=wt)
            git("branch", "-D", packet["branch"], cwd=wt)
        harvest_and_complete(cfg, core.store, home, cmd=gh, write_completion=Writer())
        assert not core.store.events(kinds=["packet_merged"])

    server = FeedbackServer(packet, archive_codex, on_start, last_message, disconnect)
    assert server.archive.exists()
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server.server)
    dispatch = partial(dispatch_once, cfg, core.store, home, cmd=gh)
    if disconnect:
        assert "reconnect" in dispatch()
        assert not server.archive.exists() and view()["feedback_stage"] == "agent"
        core.store.rebuild_index()
    original_next = server.server.next_message.side_effect

    def activity(timeout):
        msg = original_next(timeout)
        if msg["method"] == "turn/completed":
            assert view()["activity"][-1]["text"] == last_message
        return msg

    server.server.next_message.side_effect = activity
    assert "verifying" in dispatch()
    assert not list(home.glob("mcp-implementer-*.json"))
    core.store.rebuild_index()
    job = core._packet(pid)["restack_job"]
    assert (job["turn_id"], job["outcome"], job["reply"]) == ("revision", outcome, reply)
    assert server.methods.count("turn/start") == server.methods.count("thread/archive") == 1
    assert server.methods.count("thread/unarchive") == 1 and server.archive.exists()
    assert len(core.store.events(kinds=["pr_feedback_delivered"])) == 1
    if policy == "review":
        assert not holds_handoff_lane(core.store, pid)
        assert next_packet(core.store)["id"] == advance
        if not urgent:
            assert next_packet(core.store, active={advance})["id"] == ordinary

    texts = []
    def write(p, prs):
        texts.append(completion.task_text(p, prs, {}, []))
        return Writer()(p, prs)

    def unavailable(argv, **kwargs):
        if argv[:3] == ["gh", "pr", "view"]:
            raise CommandError("offline")
        return gh(argv, **kwargs)

    harvest_and_complete(cfg, core.store, home, cmd=unavailable, write_completion=write)
    assert core._packet(pid)["restack_job"]["stage"] == "verify" and not texts
    harvest = partial(harvest_and_complete, cfg, core.store, home, cmd=gh, write_completion=write)
    harvest()
    p = core.packet_get(CHIEF, pid)
    assert not p["restack_job"] and not p["joined"]
    assert p["feedback_outcome"] == view()["feedback_outcome"] == outcome
    assert p["feedback_reply"] == view()["feedback_reply"] == reply
    exchange, = p["pr_feedback"]
    assert (exchange["request_seq"], exchange["message"], exchange["reply"]) == (event.seq, message, reply)
    assert core.status(CHIEF, peek=True)["pr_feedback_since_last_look"] == [exchange]
    assert core.status(CHIEF)["pr_feedback_since_last_look"] == [exchange]
    assert core.status(CHIEF)["pr_feedback_since_last_look"] == []
    assert reply in cli.board(cfg, core.store, home)
    label = "PR feedback fixed and pushed" if push else "PR feedback needs your decision"
    notices = chief_events.notices(core.store, event.seq, core.store.max_seq())
    assert f"sm event. {label}: {packet['handle']}." in notices
    page = chief_events.notice_page(cfg, event.seq, 20)
    notice, = [n for n in page["notices"] if n["kind"] == "pr_feedback_finished"]
    assert notice["line"] == label and notice["class"] == ("update" if push else "needs_reply")
    assert (notice["seq"] in page["waiting_seqs"]) == (not push)
    assert reply not in json.dumps(page) and "shortcut" not in json.dumps(page)
    if push:
        assert p["feedback_question"] is None
        assert p["pr_head"] == gh.head(packet["branch"]) != packet["pr_head"]
        assert p["state"] == ("merged" if policy == "auto" else "pr_open")
    else:
        assert p["state"] == "pr_open" and p["pr_head"] == packet["pr_head"]
        assert p["feedback_question"] == view()["feedback_question"] == reply
        assert "Needs you · PR feedback" in cli.board(cfg, core.store, home)
    if not push and disconnect is None:
        answer = "Yes, then push it."
        core.pr_feedback(CHIEF, pid, answer)
        assert core._packet(pid)["feedback_question"] is None

        def follow_up(prompt):
            assert prompt.startswith(answer + "\n\n")
            git("push", "origin", packet["branch"], cwd=packet["worktree"])

        followup = FeedbackServer(packet, archive_codex, follow_up, report("fixed", "Pushed."), None)
        followup.turn = server.turn
        monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: followup.server)
        dispatch()
        harvest()
        assert followup.receipt != server.receipt
        assert core._packet(pid)["pr_head"] == gh.head(packet["branch"]) != packet["pr_head"]
        assert [entry["reply"] for entry in core.packet_get(CHIEF, pid)["pr_feedback"]] == [reply, "Pushed."]
        assert notice["seq"] not in chief_events.notice_page(cfg, 0, 20)["waiting_seqs"]
    if policy == "review":
        gh.squash(gh.prs[0])
        harvest()
    assert len(texts) == 1 and texts[0].count(message) == 1
    assert core.store.verify() == []


def test_refusals_write_no_event(handoffs):
    cfg, core, home, gh = handoffs

    def refused(ref, error, message="Please revise."):
        seq = core.store.max_seq()
        with pytest.raises(HandleError, match=error):
            core.pr_feedback(CHIEF, ref, message)
        assert core.store.max_seq() == seq

    refused(propose(core, execution="attached"), "Attached")
    refused(propose(core), "no open PR")
    refused(open_handoff(handoffs, "missing", thread=False), "no resumable")
    pid = open_handoff(handoffs, "topic")
    refused(pid, "cite sm ids", f"Do {pid}.")
    p = core._packet(pid)
    started = next(e for e in core.store.events(kinds=["run_started"]) if e.subject == pid)

    def harness(name):
        core.store.append("run_started", actor="dispatcher", subject=pid, payload={**started.payload, "harness": name})
        core.store.append("pr_opened", actor="dispatcher", subject=pid, payload=p)

    harness("claude")
    refused(pid, "Codex app-server")
    harness("codex")
    core.store.append("pr_rebase_requested", actor="human:chief", subject=pid, payload={"job": {"stage": "conflict"}})
    refused(pid, "rebase is already pending")
    core.store.append("pr_restack_pending", actor="dispatcher", subject=pid, payload={"job": {"stage": "agent"}})
    refused(pid, "rebase is already pending")
    core.store.append("pr_restack_pending", actor="dispatcher", subject=pid, payload={"job": None})
    gh.prs[-1]["state"] = "CLOSED"
    refused(pid, "no open PR")
    gh.prs[-1]["state"] = "OPEN"
    commit_file(Path(p["worktree"]), "out-of-band", "outside edit")
    git("push", "origin", p["branch"], cwd=p["worktree"])
    refused(pid, "head moved")
    core.store.append("run_joined", actor="human", subject=pid)
    refused(pid, "joined")


@pytest.mark.parametrize("interruption", ["join", "merge"])
def test_undelivered_feedback(handoffs, interruption):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "topic")
    # sm call preserves feedback even when the literal text looks like JSON.
    assert cli.main(["call", "pr_feedback", f"id={pid}", 'message="literal quotes"']) == 0
    assert "literal quotes" not in (home / "commands.jsonl").read_text()
    request, = core.store.events(kinds=["pr_feedback_requested"])
    assert request.payload["message"] == '"literal quotes"'
    seq = core.store.max_seq()
    with pytest.raises(HandleError, match="feedback is already pending"):
        core.pr_feedback(CHIEF, pid, "second request")
    assert core.store.max_seq() == seq
    if interruption == "join":
        core.store.append("run_joined", actor="human", subject=pid)
    else:
        gh.squash(gh.prs[0])

    def write(p, prs):
        assert not p["pr_feedback"]
        return Writer()(p, prs)

    harvest_and_complete(cfg, core.store, home, cmd=gh, write_completion=write)
    assert core._packet(pid)["restack_job"] is None
    assert dispatch_once(cfg, core.store, home, cmd=gh) == "nothing to dispatch"
    assert not core.store.events(kinds=["pr_feedback_delivered"])
    if interruption == "merge":
        exchange, = core.packet_get(CHIEF, pid)["pr_feedback"]
        assert exchange["request_seq"] == request.seq and "before dispatch" in exchange["reason"]
        assert exchange["outcome"] is None


def test_head_moves_while_waiting_for_lane(handoffs, monkeypatch, archive_codex):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "topic")
    p = core._packet(pid)
    seq = core.pr_feedback(CHIEF, pid, "Revise it.")["seq"]
    busy = approve(core)
    core.store.append("run_started", actor="dispatcher", subject=busy)
    assert dispatch_once(cfg, core.store, home, cmd=gh) == "nothing to dispatch"
    commit_file(Path(p["worktree"]), "other.txt", "outside update")
    git("push", "origin", p["branch"], cwd=p["worktree"])
    core.store.append("run_failed", actor="dispatcher", subject=busy)
    server = FeedbackServer(p, archive_codex, pytest.fail, "", None)
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server.server)
    dispatch_once(cfg, core.store, home, cmd=gh)
    assert "moved" in core._packet(pid)["feedback_question"]
    page = chief_events.notice_page(cfg, seq, 10, waiting_only=True)
    notice, = page["notices"]
    assert notice["line"] == "PR feedback needs you" and page["waiting_seqs"] == [notice["seq"]]
    assert "Revise it." not in completion.task_text(core.packet_get(CHIEF, pid), [], {}, [])
    assert server.archive.exists() and "turn/start" not in server.methods
    assert not core.store.events(kinds=["pr_feedback_delivered"])


@pytest.mark.parametrize("merged", [False, True])
def test_feedback_pins_an_outside_rebase_before_harvest(stack, monkeypatch, archive_codex, merged):
    cfg, core, home, gh, root, child = stack
    monkeypatch.setattr(pr_feedback, "request", partial(pr_feedback.request, cmd=gh))
    tip, head = outside_rebase(stack, rewrite=True)
    parent, pr = gh.prs
    if merged:
        gh.squash(parent)
        pr["baseRefName"] = "main"
    core.pr_feedback(CHIEF, child, "Check the child.")
    p = core._packet(child)
    assert p["pr_head"] == p["restack_job"]["lease"] == head and p["base_commit"] == tip
    assert not pr["comments"] and not any("rebase" in call or "push" in call for call in gh.calls)
    server = FeedbackServer(p, archive_codex, lambda _: None, report("answered", "Checked."), None)
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server.server)
    dispatch_once(cfg, core.store, home, cmd=gh)
    tick(stack)
    after = core._packet(child)
    assert after["feedback_outcome"] == "answered" and not after["restack_job"]
    assert after["base_commit"] == (gh.head("main") if merged else tip)
    assert git("rev-parse", "HEAD^", cwd=p["worktree"]).strip() == after["base_commit"]
    assert len(pr["comments"]) == int(merged) and core.store.verify() == []


def test_feedback_push_on_review_parent_uses_existing_child_sync(stack, monkeypatch, archive_codex):
    cfg, core, home, gh, root, child = stack
    monkeypatch.setattr(pr_feedback, "request", partial(pr_feedback.request, cmd=gh))
    p = core._packet(root)
    core.pr_feedback(CHIEF, root, "Add the docs.")
    def push(_prompt):
        commit_file(Path(p["worktree"]), "docs", "review feedback")
        git("push", "origin", p["branch"], cwd=p["worktree"])

    server = FeedbackServer(p, archive_codex, push, report("fixed", "Pushed."), None)
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server.server)
    dispatch_once(cfg, core.store, home, cmd=gh)
    harvest_and_complete(cfg, core.store, home, cmd=gh, write_completion=Writer())
    assert core._packet(child)["base_commit"] == core._packet(root)["pr_head"] == gh.head(p["branch"])
    assert len(gh.prs[1]["comments"]) == 1 and not gh.prs[0]["comments"]
    assert core.store.verify() == []


@pytest.mark.parametrize(("when", "action"), [
    ("queued", "rebase"), ("running", "rebase"), ("running", "push"), ("queued", "answer"),
])
def test_feedback_during_stack_merge(stack, monkeypatch, archive_codex, when, action):
    cfg, core, home, gh, root, child = stack
    monkeypatch.setattr(pr_feedback, "request", partial(pr_feedback.request, cmd=gh))
    parent, pr = gh.prs
    p = core._packet(child)
    wt = Path(p["worktree"])
    core.pr_feedback(CHIEF, child, "Check the child.")

    def land():
        gh.squash(parent, stack=True)
        parent["baseRefName"] = "grandparent"
        pr["baseRefName"] = "main"
        commit_file(gh.repo, "sibling", "next layer")
        git("push", "origin", "main", cwd=gh.repo)

    if when == "queued":
        land()
        tick(stack)

    def work(_):
        if when == "running":
            land()
        if action == "answer":
            return
        if action == "rebase":
            git("rebase", "--onto", gh.head("main"), p["base_commit"], cwd=wt)
        commit_file(wt, "fix", "feedback")
        ref = "refs/heads/" + p["branch"]
        git("push", f"--force-with-lease={ref}:{p['pr_head']}", "origin", f"HEAD:{ref}", cwd=wt)

    outcome = "answered" if action == "answer" else "fixed"
    server = FeedbackServer(p, archive_codex, work, report(outcome, "Checked."), None)
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server.server)
    if when == "queued" and action == "rebase":
        merge = parent.pop("mergeCommit")
        assert "retry" in dispatch_once(cfg, core.store, home, cmd=gh)
        assert not server.receipt and not core._packet(child)["feedback_question"]
        core.store.rebuild_index()
        parent["mergeCommit"] = merge
    assert "verifying" in dispatch_once(cfg, core.store, home, cmd=gh)
    pushed = gh.head(p["branch"])
    boundary = gh.head("main")
    # Main can advance past the turn's actual replay boundary before verification.
    commit_file(gh.repo, "unrelated", "later")
    git("push", "origin", "main", cwd=gh.repo)
    if when == "running" and action == "rebase":
        merge = parent.pop("mergeCommit")
        tick(stack)
        assert core._packet(child)["restack_job"]["stage"] == "verify"
        parent["mergeCommit"] = merge
    tick(stack)
    core.store.rebuild_index()
    tick(stack)
    after = core._packet(child)
    assert after["feedback_outcome"] == outcome and not after["feedback_question"]
    assert not after["restack_job"] and not after["restack_attention"]
    assert after["base_branch"] == "main" and after["start_commit"] == p["start_commit"]
    assert after["pr_head"] == gh.head(p["branch"]) == git("rev-parse", "HEAD", cwd=wt).strip()
    assert p["base_commit"] not in git("rev-list", "HEAD", cwd=wt).splitlines()
    assert (wt / "child").exists() and (wt / "fix").exists() == (action != "answer")
    if action == "rebase":
        assert after["pr_head"] == pushed and after["base_commit"] == boundary
        assert not core.store.events(kinds=["pr_restacked"]) and not pr["comments"]
    else:
        assert after["base_commit"] == gh.head("main")
        restacked, = core.store.events(kinds=["pr_restacked"])
        assert restacked.payload["lease"] == pushed and restacked.payload["old_base"] == p["base_commit"]
    assert server.methods.count("turn/start") == 1
    assert cli.main(["verify"]) == 0


@pytest.mark.parametrize("case", ["open parent", "off base", "other base", "unrelated push", "moved head",
                                  "mixed history", "joined"])
def test_feedback_rejects_unverified_stack_change(stack, monkeypatch, archive_codex, case):
    cfg, core, home, gh, root, child = stack
    monkeypatch.setattr(pr_feedback, "request", partial(pr_feedback.request, cmd=gh))
    parent, pr = gh.prs
    p = core._packet(child)
    wt = Path(p["worktree"])
    core.pr_feedback(CHIEF, child, "Fix it.")
    if case == "open parent":
        pr["baseRefName"] = "main"

    def work(_):
        gh.squash(parent)
        pr["baseRefName"] = "release" if case == "other base" else "main"
        if case == "off base":
            parent["mergeCommit"] = {"oid": parent["headRefOid"]}
        if case == "unrelated push":
            git("rebase", "--onto", "main^", p["base_commit"], cwd=wt)
        if case == "mixed history":
            git("merge", "--no-edit", "main", cwd=wt)
        commit_file(wt, "fix", "feedback")
        git("push", f"--force-with-lease=refs/heads/{p['branch']}:{p['pr_head']}", "origin", p["branch"], cwd=wt)

    server = FeedbackServer(p, archive_codex, work, report("fixed", "Pushed."), None)
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server.server)
    dispatch_once(cfg, core.store, home, cmd=gh)
    if case == "moved head":
        ref = "refs/heads/" + p["branch"]
        git("push", f"--force-with-lease={ref}:{gh.head(p['branch'])}", "origin", f"main:{ref}", cwd=gh.repo)
    if case == "joined":
        core.store.append("run_joined", actor="human", subject=child)
    tick(stack)
    after = core._packet(child)
    assert ("turn/start" in server.methods) == (case != "open parent")
    assert after["feedback_question"] and not after["feedback_outcome"] and not after["restack_job"]
    assert (after["pr_head"], after["base_branch"], after["base_commit"]) == (
        p["pr_head"], p["base_branch"], p["base_commit"])
    assert not core.store.events(kinds=["pr_restacked"])
    assert core.store.verify() == []


@pytest.mark.parametrize(("policy", "disconnect"), [
    ("review", None), ("review", "mid-turn"), ("auto", "lost ack"),
])
def test_answer_then_rebase_and_send_more_feedback(handoffs, archive_codex, monkeypatch, policy, disconnect, capsys):
    cfg, core, home, gh = handoffs
    cfg.project["merge_policy"] = policy
    pid = open_handoff(handoffs, "questions")
    p = core._packet(pid)
    message = "  Why is the shortcut local?\n\nIs it needed here?  "
    answer = "Yes.\n\nThe **dialog** owns the shortcut."
    before = heartbeat(cfg)["needs_you"]
    seq = core.pr_feedback(CHIEF, p["handle"], message)["seq"]

    def check(prompt):
        assert prompt.startswith(message + "\n\n")
        assert "curiosity" in prompt and "yes or no" in prompt
        assert "quality assessment" in prompt and "fix it and push before replying" in prompt
        assert "beyond the original brief" in prompt
        assert 'Never merge for "answered" or "needs_decision"' in prompt
        assert ("Only after you push a fix in this turn, merge" in prompt) == (policy == "auto")

    server = FeedbackServer(p, archive_codex, check, report("answered", answer), disconnect)
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server.server)
    dispatch = partial(dispatch_once, cfg, core.store, home, cmd=gh)
    if disconnect:
        assert "reconnect" in dispatch()
        core.store.rebuild_index()
    assert "verifying" in dispatch()
    assert server.methods.count("turn/start") == 1
    assert len(core.store.events(kinds=["pr_feedback_delivered"])) == 1
    core.store.rebuild_index()
    harvest = partial(harvest_and_complete, cfg, core.store, home, cmd=gh, write_completion=Writer())
    harvest()
    packet = core.packet_get(CHIEF, pid)
    assert not packet["joined"] and packet["state"] == p["state"]
    assert packet["pr_head"] == gh.head(p["branch"]) == p["pr_head"]
    assert packet["feedback_outcome"] == "answered" and not packet["feedback_question"]
    assert packet["feedback_reply"] == answer and packet["pr_feedback"][0]["request_seq"] == seq
    assert not packet["restack_job"] and heartbeat(cfg)["needs_you"] == before
    assert gh.prs[0]["state"] == "OPEN" and not any(merge_number(c) for c in gh.calls)
    assert chief_events.notices(core.store, seq, core.store.max_seq()) == [
        f"sm event. PR feedback answered: {p['handle']}."]
    page = chief_events.notice_page(cfg, seq, 20)
    notice, = page["notices"]
    assert notice["line"] == "PR feedback answered" and notice["class"] == "update"
    assert page["waiting_seqs"] == [] and "shortcut" not in json.dumps(page)
    work, = snapshot(cfg)["packets"]
    assert work["feedback_reply"] == answer and work["feedback_outcome"] == "answered"
    board = cli.board(cfg, core.store, home)
    assert answer in board and "PR feedback answered" in board
    if policy == "review":
        assert "Needs you" not in board
    capsys.readouterr()
    assert cli.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["pr_feedback_since_last_look"][0]["reply"] == answer
    assert core.status(CHIEF)["pr_feedback_since_last_look"] == packet["pr_feedback"]
    assert routes.report(cfg.db_path, date.min)["totals"][0]["pr_feedback_turns"] == 0

    commit_file(gh.repo, "base.txt", "new base")
    git("push", "origin", "main", cwd=gh.repo)
    core.pr_rebase(CHIEF, pid)
    assert core._packet(pid)["pr_head"] == gh.head(p["branch"]) != p["pr_head"]
    assert core.store.events(kinds=["pr_restacked"])
    request = "Is there a test for that?"
    core.pr_feedback(CHIEF, pid, request)

    def change(prompt):
        assert prompt.startswith(request)
        commit_file(Path(p["worktree"]), "test.txt", "test shortcut")
        git("push", "origin", p["branch"], cwd=p["worktree"])
        if policy == "auto":
            gh.squash(gh.prs[0])

    followup = FeedbackServer(p, archive_codex, change, report("fixed", "It lacked coverage. Added a test."), None)
    followup.turn = server.turn
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: followup.server)
    dispatch()
    if policy == "review":
        harvest()
        # A fix also leaves the thread available for a new message.
        core.pr_feedback(CHIEF, pid, "What does the test check?")
        last = FeedbackServer(p, archive_codex, lambda _: None, report("answered", "Dialog focus."), None)
        last.turn = followup.turn
        monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: last.server)
        dispatch()
        harvest()
        gh.squash(gh.prs[0])

    def write(packet, prs):
        task = completion.task_text(packet, prs, {}, [])
        assert request in task and message not in task and answer not in task
        assert "What does the test check?" not in task
        return Writer()(packet, prs)

    harvest_and_complete(cfg, core.store, home, cmd=gh, write_completion=write)
    merged = core.packet_get(CHIEF, pid)
    assert merged["state"] == "merged" and not merged["joined"]
    assert [turn["outcome"] for turn in merged["pr_feedback"]][:2] == ["answered", "fixed"]
    task = completion.task_text(merged, [], {}, [])
    assert request in task and message not in task and "What does the test check?" not in task
    totals, = routes.report(cfg.db_path, date.min)["totals"]
    assert totals["pr_feedback_turns"] == 1
    assert cli.main(["verify"]) == 0


@pytest.mark.parametrize(("case", "outcome", "reason"), [
    ("unchanged", "fixed", "did not change"),
    ("local commit", "fixed", "did not change"),
    ("local commit", "answered", "unpushed"),
    ("dirty", "answered", "dirty"),
    ("hidden untracked file", "answered", "dirty"),
    ("dirty after dispatch", "answered", "dirty"),
    ("changed PR", "answered", "PR changed"),
    ("changed PR", "needs_decision", "PR changed"),
    ("dirty after push", "fixed", "dirty"),
    ("different commit", "fixed", "differs"),
    ("retarget", "fixed", "changed"),
    ("missing outcome", None, "unreadable"),
    ("unknown outcome", "unclear", "unreadable"),
    ("unreadable after push", None, "unreadable"),
    ("turn failed", "answered", "turn failed"),
])
def test_unverified_reply_needs_justin(handoffs, monkeypatch, archive_codex, case, outcome, reason):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "verify")
    p = core._packet(pid)
    wt = Path(p["worktree"])
    seq = core.pr_feedback(CHIEF, pid, "Private message")["seq"]
    reply = "Private reply"
    text = report(outcome, reply) if outcome else reply
    if case == "missing outcome":
        text = json.dumps({"reply": reply})

    def work(_):
        if case in ("local commit", "changed PR", "different commit", "dirty after push", "unreadable after push", "retarget"):
            commit_file(wt, "update", "update")
            if case != "local commit":
                git("push", "origin", p["branch"], cwd=wt)
        if case == "different commit":
            commit_file(wt, "other", "other")
        if case == "hidden untracked file":
            git("config", "--local", "status.showUntrackedFiles", "no", cwd=wt)
        if case in ("dirty", "dirty after push", "hidden untracked file"):
            (wt / "untracked").write_text("unfinished")
        if case == "retarget":
            gh.prs[0]["baseRefName"] = "other"

    server = FeedbackServer(p, archive_codex, work, text, None)
    if case == "turn failed":
        def fail(timeout):
            event = server.next_message(timeout)
            if event["method"] == "turn/completed":
                event["params"]["turn"]["status"] = "failed"
            return event
        server.server.next_message.side_effect = fail
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server.server)
    dispatch_once(cfg, core.store, home, cmd=gh)
    if case == "dirty after dispatch":
        (wt / "verify").write_text("uncommitted")
    harvest_and_complete(cfg, core.store, home, cmd=gh, write_completion=Writer())
    packet = core.packet_get(CHIEF, pid)
    assert packet["feedback_outcome"] is None and packet["pr_head"] == p["pr_head"]
    assert reason in packet["feedback_question"] and packet["feedback_reply"] == reply
    exchange, = packet["pr_feedback"]
    assert exchange["reply"] == reply and reason in exchange["reason"]
    assert "Needs you · PR feedback" in cli.board(cfg, core.store, home)
    assert reply in cli.board(cfg, core.store, home)
    assert chief_events.notices(core.store, seq, core.store.max_seq()) == [
        f"sm event. PR feedback needs you: {p['handle']}."]
    page = chief_events.notice_page(cfg, seq, 10)
    assert "Private" not in json.dumps(page)
    assert page["waiting_seqs"] == [exchange["finished_seq"]]
    assert page["notices"][0]["class"] == "needs_reply"
    assert core.store.verify() == []


@pytest.mark.parametrize("text", [
    "", "not JSON", "[]", '["answered", "yes"]', '{"outcome": "fixed"}', report("answered", "\ud800"),
    '{"outcome": "answered", "reply": " "}', '{"outcome": "answered", "reply": 3}',
    '{"outcome": [], "reply": "yes"}', '{"outcome": "fixed", "outcome": "answered", "reply": "yes"}',
    '{"outcome": "answered", "reply": "yes", "extra": true}',
])
def test_report_must_match_the_closed_schema(text):
    assert feedback_reply.parse(text)[0] is None


def test_feedback_replay_from_before_outcomes(handoffs):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "legacy")
    store = core.store
    for result, reason in (("older-head", None), (None, "Which label?")):
        seq = store.append(
            "pr_feedback_requested", actor="human:chief", subject=pid,
            payload={"message": "New label", "job": {"kind": "feedback", "stage": "queued"}}).seq
        store.append("pr_feedback_delivered", actor="dispatcher", subject=pid,
                     payload={"request_seq": seq, "turn_id": f"turn-{seq}"})
        store.append("pr_feedback_finished", actor="harvester", subject=pid,
                     payload={"request_seq": seq, "result": result, "reason": reason})
    store.conn.execute("ALTER TABLE packets DROP COLUMN feedback_outcome")
    store.conn.execute("ALTER TABLE packets DROP COLUMN feedback_reply")
    store.conn.execute("PRAGMA user_version=41")
    store.close()
    assert snapshot(cfg)["packets"][0]["feedback_question"] == "Which label?"
    upgraded = Store(cfg.db_path)
    try:
        p = upgraded.query_one("SELECT * FROM packets WHERE id=?", (pid,))
        assert p["feedback_question"] == "Which label?" and p["pr_head"] == "older-head"
        assert p["feedback_outcome"] is p["feedback_reply"] is None
        assert routes.report(cfg.db_path, date.min)["totals"][0]["pr_feedback_turns"] == 2
        assert cli.main(["verify"]) == 0
    finally:
        upgraded.close()
