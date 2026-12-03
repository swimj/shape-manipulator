"""Review feedback through the chief, with a real Git remote and a resumable Codex fixture."""

import json
from functools import partial
from pathlib import Path
from unittest.mock import Mock

import pytest

from shape_manipulator import cli, codex_app, completion, pr_feedback
from shape_manipulator.codex_app import AppServer
from shape_manipulator.core import HandleError, holds_handoff_lane
from shape_manipulator.dispatch import CommandError, dispatch_once, next_packet
from shape_manipulator.harvest import harvest_once
from shape_manipulator.overview import snapshot

from test_dispatch_harvest import CHIEF, Writer, approve, git, propose, world
from test_restack import commit_file, handoffs, open_handoff, stack


@pytest.fixture(autouse=True)
def feedback_github(handoffs, monkeypatch):
    gh = handoffs[3]
    monkeypatch.setattr(pr_feedback, "request", partial(pr_feedback.request, cmd=gh))


class FeedbackServer:
    """Keep the receipt and terminal message across independent app-server connections."""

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
        if method == "thread/list":
            return {"data": [{"id": thread}] if self.archive.exists() else []}
        assert params["threadId"] == thread
        if method == "thread/unarchive":
            self.archive.unlink()
        elif method == "thread/archive":
            self.archive.touch(exist_ok=False)
        elif method == "thread/resume":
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


@pytest.mark.parametrize(("policy", "push", "disconnect"), [
    ("review", True, None), ("auto", True, None), ("review", False, None),
    ("review", True, "mid-turn"), ("review", False, "lost ack"),
])
def test_feedback_turn(handoffs, archive_codex, monkeypatch, policy, push, disconnect):
    cfg, core, home, gh = handoffs
    cfg.project["merge_policy"] = policy
    pid = open_handoff(handoffs, "topic")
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
    assert "Revising PR" in cli.board(cfg, core.store, home)
    assert holds_handoff_lane(core.store, pid) == (policy == "auto")
    advance = approve(core, urgent=True)
    last_message = "Pushed the new label." if push else "Should the shortcut also work in the dialog?"

    def on_start(prompt):
        assert prompt.startswith(message + "\n\n")
        assert packet["pr_url"] in prompt and packet["branch"] in prompt
        assert "--force-with-lease=refs/heads/" + packet["branch"] + ":" + packet["pr_head"] in prompt
        assert ("Merge it using the repository's merge method once checks pass." in prompt) == (policy == "auto")
        assert ("Leave the PR open" in prompt) == (policy == "review")
        assert holds_handoff_lane(core.store, pid) and next_packet(core.store) is None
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
        harvest_once(cfg, core.store, home, cmd=gh, write_completion=Writer())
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
    assert server.methods.count("turn/start") == server.methods.count("thread/archive") == 1
    assert server.methods.count("thread/unarchive") == 1 and server.archive.exists()
    assert len(core.store.events(kinds=["pr_feedback_delivered"])) == 1
    if policy == "review":
        assert not holds_handoff_lane(core.store, pid)
        assert next_packet(core.store)["id"] == advance

    texts = []
    def write(p, prs):
        texts.append(completion.task_text(p, prs, {}, []))
        return Writer()(p, prs)

    def unavailable(argv, **kwargs):
        if argv[:3] == ["gh", "pr", "view"]:
            raise CommandError("offline")
        return gh(argv, **kwargs)

    harvest_once(cfg, core.store, home, cmd=unavailable, write_completion=write)
    assert core._packet(pid)["restack_job"]["stage"] == "verify" and not texts
    harvest = partial(harvest_once, cfg, core.store, home, cmd=gh, write_completion=write)
    harvest()
    p = core._packet(pid)
    assert not p["restack_job"]
    if push:
        assert p["pr_head"] == gh.head(packet["branch"]) != packet["pr_head"]
        assert p["state"] == ("merged" if policy == "auto" else "pr_open")
    else:
        assert p["state"] == "pr_open" and p["pr_head"] == packet["pr_head"]
        assert p["feedback_question"] == view()["feedback_question"] == last_message
        assert "Needs you · PR feedback" in cli.board(cfg, core.store, home)
        assert last_message in cli.board(cfg, core.store, home)
    if not push and disconnect is None:
        answer = "Yes, then push it."
        core.pr_feedback(CHIEF, pid, answer)
        assert core._packet(pid)["feedback_question"] is None

        def follow_up(prompt):
            assert prompt.startswith(answer + "\n\n")
            git("push", "origin", packet["branch"], cwd=packet["worktree"])

        followup = FeedbackServer(packet, archive_codex, follow_up, "Pushed.", None)
        followup.turn = server.turn
        monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: followup.server)
        dispatch()
        harvest()
        assert followup.receipt != server.receipt
        assert core._packet(pid)["pr_head"] == gh.head(packet["branch"]) != packet["pr_head"]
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

    harvest_once(cfg, core.store, home, cmd=gh, write_completion=write)
    assert core._packet(pid)["restack_job"] is None
    assert dispatch_once(cfg, core.store, home, cmd=gh) == "nothing to dispatch"
    assert not core.store.events(kinds=["pr_feedback_delivered"])


def test_head_moves_while_waiting_for_lane(handoffs, monkeypatch, archive_codex):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "topic")
    p = core._packet(pid)
    core.pr_feedback(CHIEF, pid, "Revise it.")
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
    assert server.archive.exists() and "turn/start" not in server.methods
    assert not core.store.events(kinds=["pr_feedback_delivered"])


def test_feedback_push_on_review_parent_uses_existing_child_sync(stack, monkeypatch, archive_codex):
    cfg, core, home, gh, root, child = stack
    monkeypatch.setattr(pr_feedback, "request", partial(pr_feedback.request, cmd=gh))
    p = core._packet(root)
    core.pr_feedback(CHIEF, root, "Add the docs.")
    def push(_prompt):
        commit_file(Path(p["worktree"]), "docs", "review feedback")
        git("push", "origin", p["branch"], cwd=p["worktree"])

    server = FeedbackServer(p, archive_codex, push, "Pushed.", None)
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server.server)
    dispatch_once(cfg, core.store, home, cmd=gh)
    harvest_once(cfg, core.store, home, cmd=gh, write_completion=Writer())
    assert core._packet(child)["base_commit"] == core._packet(root)["pr_head"] == gh.head(p["branch"])
    assert len(gh.prs[1]["comments"]) == 1 and not gh.prs[0]["comments"]
    assert core.store.verify() == []
