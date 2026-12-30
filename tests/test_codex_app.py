"""The app-server client, against a scripted fake server."""

from __future__ import annotations

import io
import json
import queue
from datetime import datetime
from pathlib import Path

import pytest

from shape_manipulator import agents, codex_app
from shape_manipulator.activity import recent_activity
from shape_manipulator.codex_app import DEFER_ANSWER, AppServer, ReplyTurn, run_thread
from shape_manipulator.config import Config


class FakeServer(AppServer):
    """Answers requests and plays back notifications like `codex app-server` would."""

    def __init__(self, argv, *, env, cwd, script, turns=()):
        self.sent: list[dict] = []
        self.inbox: "queue.Queue[dict]" = queue.Queue()
        self.pending: list[dict] = []
        self.script = script
        self.turns = turns
        self.closed = False
        self._next = 0

    def send(self, message):
        self.sent.append(message)
        method = message.get("method")
        if "id" not in message or method is None:
            return
        results = {
            "initialize": {},
            "thread/start": {"thread": {"id": "thr_9"}},
            "thread/resume": {"thread": {"id": "thr_9"}},
            "thread/turns/list": {"data": self.turns},
            "thread/name/set": {},
            "turn/start": {"turn": {"id": "turn_1"}},
        }
        self.inbox.put({"id": message["id"], "result": results.get(method, {})})
        if method == "turn/start":
            for note in self.script:
                self.inbox.put(note)

    def close(self):
        self.closed = True


def factory(script, turns=()):
    servers = []

    def make(argv, *, env, cwd, pass_fds=()):
        s = FakeServer(argv, env=env, cwd=cwd, script=script, turns=turns)
        servers.append(s)
        return s

    return make, servers


def run(script, *, turns=(), task="# T", **kw):
    make, servers = factory(script, turns)
    log = io.StringIO()
    result = run_thread(["codex", "app-server"], cwd=Path("/tmp/wt"), env={}, name="sm: T",
                        task=task, config={"x": 1},
                        log=log, timeout=30, server_factory=make, **kw)
    return result, servers[0], log.getvalue()


@pytest.mark.parametrize(("policy", "instruction"), [
    ("auto", "Open your PR against `staging` and merge it using the repository's merge method once checks pass."),
    ("review", "Open your PR against `staging` and leave it for a human to review and merge."),
])
def test_handoff_kickoff_sends_merge_policy_and_unattended_notice(tmp_path, monkeypatch, policy, instruction):
    cfg = Config(project={"name": "demo", "merge_policy": policy, "base_branch": "staging"})
    assert agents.is_app_server(cfg)
    packet = {"id": "pkt_1", "title": "Do X", "body_md": "b"}
    plan = agents.plan_implementer(cfg, tmp_path, packet, tmp_path)
    assert plan.thread_name == "sm: Do X" and plan.env == {}
    make, servers = factory([{"method": "turn/completed", "params": {"turn": {"status": "completed"}}}])
    monkeypatch.setattr(codex_app, "AppServer", make)
    assert agents.execute_app_thread(plan, git_dirs=[]).exit_code == 0

    params = {m["method"]: m["params"] for m in servers[0].sent if "params" in m}
    assert params["thread/start"]["config"]["features.default_mode_request_user_input"] is True
    assert params["turn/start"]["input"][0]["text"].count(agents.UNATTENDED_GITHUB_INSTRUCTION) == 1
    assert params["turn/start"]["input"] == [{"type": "text", "text": (
        "# Do X\n\nb\n\nNobody is watching this run live. If you need human input, use request_user_input "
        "or end your turn with the question. Don't ask in a progress update and keep working.\n\n"
        "Use the `gh` CLI for all GitHub work in this unattended turn. "
        "Skip the GitHub connector, which needs an approval nobody can give here.\n\n"
        f"{agents.INBOX_INSTRUCTION}\n\n{agents.PR_INSTRUCTION}\n\n{agents.CHECK_INSTRUCTION}\n\n{instruction}\n"
    )}]


def test_completed_turn(tmp_path):
    threads = []
    result, server, log = run([
        {"method": "item/started", "params": {"item": {"type": "commandExecution", "id": "c1", "command": "npm test"}}},
        {"method": "item/completed", "params": {"item": {"type": "commandExecution", "id": "c1", "command": "npm test", "exitCode": 0}}},
        {"method": "item/completed", "params": {"item": {"type": "fileChange", "changes": [{"path": "/tmp/wt/x.py"}]}}},
        {"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": "## Summary\ndone"}}},
        {"method": "error", "params": {"error": {"message": "Retrying connection"}, "willRetry": True}},
        {"method": "thread/tokenUsage/updated", "params": {"tokenUsage": {"total": {"inputTokens": 100, "cachedInputTokens": 80, "outputTokens": 7}}}},
        {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
    ], on_thread_started=lambda thread, settings: threads.append((thread, settings)),
       activity_path=tmp_path / "r.activity.jsonl")
    assert threads == [("thr_9", {})]
    entries = recent_activity(tmp_path, "r")
    assert [(e["kind"], e["text"]) for e in entries] == [
        ("command", "npm test (exit 0)"), ("edit", "x.py"),
        ("agent", "## Summary done"), ("error", "Retrying connection"),
    ]
    timestamps = [datetime.fromisoformat(e["ts"]) for e in entries]
    assert timestamps == sorted(timestamps) and all(t.tzinfo for t in timestamps)
    assert (result.exit_code, result.thread_id, result.text) == (0, "thr_9", "## Summary\ndone")
    assert result.usage == {"input_tokens": 20, "cache_read_tokens": 80, "output_tokens": 7}
    start = next(m for m in server.sent if m.get("method") == "thread/start")["params"]
    assert start["cwd"] == "/tmp/wt" and "developerInstructions" not in start
    assert start["approvalPolicy"] == "never" and start["config"] == {"x": 1}
    assert any(m.get("method") == "thread/name/set" and m["params"]["name"] == "sm: T" for m in server.sent)
    assert "$ npm test  (exit 0)" in log and 'thread thr_9: "sm: T"' in log and server.closed


def test_user_input_is_deferred_to_justin():
    result, server, log = run([
        {"id": 77, "method": "item/tool/requestUserInput", "params": {"questions": [{"id": "q1", "header": "h", "question": "Keep it optional?"}]}},
        {"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": "Should the field stay optional?"}}},
        {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
    ])
    reply = next(m for m in server.sent if m.get("id") == 77)
    assert reply["result"]["answers"]["q1"]["answers"] == [DEFER_ANSWER]
    assert result.asked == ["Keep it optional?"] and "SM-" not in DEFER_ANSWER


def test_failed_turn_and_other_requests_declined():
    result, server, _ = run([
        {"id": 5, "method": "item/commandExecution/requestApproval", "params": {}},
        {"method": "turn/completed", "params": {"turn": {"status": "failed", "error": {"message": "boom"}}}},
    ])
    assert result.exit_code == 1 and "failed" in result.text
    assert next(m for m in server.sent if m.get("id") == 5)["error"]["code"] == -32601


def test_reply_uses_original_thread_and_recovers_by_receipt():
    reply = ReplyTurn("thr_9", "blocked_turn", "run_stable")
    text = "  Yes\r\n\tUse β.  \n\nKeep existing defaults."
    previous = {"id": "blocked_turn", "status": "completed", "itemsView": "full", "items": [
        {"type": "userMessage", "clientId": "other", "content": [{"type": "text", "text": text}]},
    ]}
    finished = {"method": "turn/completed", "params": {"turn": {"id": "turn_1", "status": "completed"}}}
    def usage(turn_id, count):
        return {"method": "thread/tokenUsage/updated", "params": {
            "turnId": turn_id, "tokenUsage": {"total": {"inputTokens": count}},
        }}

    result, server, _ = run([usage("blocked_turn", 20), usage("turn_1", 42), finished],
                            turns=[previous], task=text, reply=reply)
    methods = [m.get("method") for m in server.sent]
    assert "thread/start" not in methods and "thread/name/set" not in methods
    assert next(m for m in server.sent if m.get("method") == "thread/resume")["params"]["threadId"] == "thr_9"
    sent = next(m for m in server.sent if m.get("method") == "turn/start")["params"]
    assert sent == {"threadId": "thr_9", "input": [{"type": "text", "text": text}], "clientUserMessageId": "run_stable"}
    assert result.exit_code == 0 and result.turn_id == "turn_1"
    assert result.usage["input_tokens"] == 22

    delivered = {"id": "turn_1", "status": "completed", "itemsView": "full", "items": [
        {"type": "userMessage", "clientId": "run_stable", "content": sent["input"]},
        {"type": "agentMessage", "text": "Size?"},
    ]}
    starts = []
    recovered, retry, _ = run([], turns=[delivered, previous], task=text, reply=reply,
                              on_thread_started=lambda *args: starts.append(args))
    assert (recovered.exit_code, recovered.turn_id, recovered.text) == (0, "turn_1", "Size?")
    assert not starts
    assert all(m.get("method") != "turn/start" for m in retry.sent)
    # A manual continuation, even with identical text, isn't a receipt for this dispatch.
    manual = {**previous, "id": "manual"}
    refused, server, _ = run([], turns=[manual, previous], task=text, reply=reply)
    assert refused.exit_code and "already continued" in refused.text
    assert all(m.get("method") != "turn/start" for m in server.sent)


def test_live_steers_are_turn_bound_and_visible(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from shape_manipulator import cli
    from shape_manipulator.core import Caller, Core
    from shape_manipulator.overview import snapshot
    from shape_manipulator.steering import Steering
    from shape_manipulator.store import Store

    cfg = Config(instance_dir=tmp_path, db_path=tmp_path / "state.db", project={"name": "scratch"})
    store = Store(cfg.db_path)
    core = Core(Store(cfg.db_path))  # the shaper has its own connection
    shaper = Caller.for_role("shaper")
    chief = Caller.for_role("chief")
    runs = tmp_path / "runs"
    runs.mkdir()
    steer = Steering(store, "p", "r", "dispatcher:test", runs)
    store.append("packet_proposed", actor="shaper", subject="p")
    store.append("run_started", actor=steer.actor, subject="p", payload={"thread_id": "thr_9", "run_id": "r"})
    monkeypatch.setattr(codex_app, "STEER_POLL_SECONDS", 0.01)

    guidance = "  Also add a β export.\n\tInclude all rows.  "
    sent = []
    class Worker(FakeServer):
        def next_message(self, timeout):
            if not store.events(kinds=["run_steer_requested"]):
                core.run_steer(shaper, "p", "Keep the existing default.")
                core.guidance_add(chief, "p", guidance)
                core.guidance_add(chief, "p", "Use the same caption.")
            msg = super().next_message(timeout)
            if msg and msg.get("method") == "turn/completed":
                core.guidance_add(chief, "p", "Arrived at the end.")
            return msg

        def send(self, msg):
            if msg.get("method") != "turn/steer":
                return super().send(msg)
            sent.append(msg["params"])
            if len(sent) == 3:
                self.inbox.put({"id": msg["id"], "error": {"message": "no active turn"}})
                self.inbox.put({"method": "turn/completed", "params": {"turn": {"id": "turn_1", "status": "completed"}}})
            else:
                self.inbox.put({"id": msg["id"], "result": {"turnId": "turn_1"}})

    def make(argv, *, env, cwd):
        return Worker(argv, env=env, cwd=cwd, script=[])

    result = run_thread([], cwd=tmp_path, env={}, name="T", task="Set the label", config={}, log=io.StringIO(),
                        steering=steer, timeout=2, server_factory=make)
    assert result.exit_code == 0
    rows = core.packet_get(shaper, "p")["steers"]
    assert [r["status"] for r in rows] == ["delivered", "delivered", "undeliverable", "undeliverable"]
    assert rows[2]["reason"] == "no active turn"
    assert [r["actor"] for r in rows] == [shaper.actor, chief.actor, chief.actor, chief.actor]
    assert rows[1]["message"] == guidance
    assert sent == [{"threadId": "thr_9", "expectedTurnId": "turn_1", "clientUserMessageId": f"r-steer-{r['seq']}",
                     "input": [{"type": "text", "text": r["message"]}]} for r in rows[:3]]
    assert [e.payload["status"] for e in store.events(kinds=["run_steer_result"])] == [
        "delivered", "delivered", "undeliverable", "undeliverable"]
    assert store.query_one("SELECT steer_turn_id FROM packets")[0] is None
    view = snapshot(cfg)
    assert view["recent_steers"] == core.status(shaper)["recent_steers"]
    entries = view["packets"][0]["activity"]
    log = (runs / "r.log").read_text()
    board = cli.board(cfg, store, tmp_path)
    for r in rows:
        kind = "chief_steer" if r["actor"] == chief.actor else "steer"
        author = "Justin via chief" if r["actor"] == chief.actor else "shaper steer"
        preview = " ".join(r["message"].split())
        assert any(e["kind"] == kind and preview in e["text"] and "queued" in e["text"] for e in entries)
        assert any(e["kind"] == kind and preview in e["text"] and r["status"] in e["text"] for e in entries)
        assert f"{author}: queued: {r['message']}" in log
        assert f"{view['packets'][0]['handle']}  {r['actor']}  {r['status']}" in board
        assert r["message"] in board
        events = [e for e in store.events() if e.seq == r["seq"] or e.payload.get("steer_seq") == r["seq"]]
        assert all(e.actor == r["actor"] for e in events)
        assert all(e.payload["dispatcher"] == steer.actor for e in events[1:])
        assert next(s for s in view["recent_steers"] if s["seq"] == r["seq"])["actor"] == r["actor"]
    # A blocked run's reply gets a new run and turn on the same thread.
    store.append("run_blocked", actor=steer.actor, subject="p", payload={"turn_id": "turn_1"})
    store.append("run_resumed", actor=steer.actor, subject="p", payload={"run_id": "reply"})
    resumed = Steering(store, "p", "reply", steer.actor, runs)
    resumed.open("turn_2")
    connection = Mock()
    resumed.poll("turn_2", connection)
    connection.start_request.assert_not_called()
    core.guidance_add(chief, "p", "Do this only while unattended.")
    store.append("run_joined", actor="human:attach", subject="p")
    resumed.poll("turn_2", connection)
    connection.start_request.assert_not_called()
    assert core.packet_get(shaper, "p")["steers"][-1]["status"] == "undeliverable"
    resumed.close("completed")
    store.rebuild_index()
    assert core.packet_get(shaper, "p")["steers"][:-1] == rows
    assert store.verify() == []


@pytest.mark.parametrize(("failure", "reason"), [
    ("configuration", "cannot check"),
    ("collision", "already in use"),
    ("credential", "private connection"),
    ("rejection", "rejected"),
    ("connection", "did not confirm"),
])
def test_optional_inbox_setup_failures_still_send_one_turn(tmp_path, monkeypatch, failure, reason):
    """Only retry an explicit thread rejection, before any model turn."""
    cfg = Config(instance_dir=tmp_path, project={"name": "test"})
    packet = {"id": "packet", "title": "Test", "body_md": "Build"}
    plan = agents.plan_implementer(cfg, tmp_path, packet, tmp_path)
    private = "private detail from the project config"
    if failure == "credential":
        cfg.host = "outside.invalid"
    make, _ = factory([{"method": "turn/completed", "params": {"turn": {"status": "completed"}}}])
    worker = make([], env={}, cwd=tmp_path)
    request = worker.request
    starts = []

    def respond(method, params, **kwargs):
        if method == "config/read":
            if failure == "configuration":
                raise codex_app.AppServerError(private)
            servers = {"sm_implementer": {"command": private}} if failure == "collision" else {}
            return {"config": {"mcp_servers": servers}}
        if method == "thread/start":
            starts.append(params["config"])
            if failure == "rejection" and len(starts) == 1:
                raise codex_app.AppServerError(private)
        if method == "mcpServerStatus/list":
            assert failure == "connection"
            return {"data": []}
        return request(method, params, **kwargs)

    monkeypatch.setattr(worker, "request", respond)
    monkeypatch.setattr(codex_app, "AppServer", lambda *args, **kwargs: worker)
    assert agents.execute_app_thread(plan, git_dirs=[], inbox=cfg).exit_code == 0
    assert sum(m.get("method") == "turn/start" for m in worker.sent) == 1
    assert len(starts) == (2 if failure == "rejection" else 1)
    assert ("mcp_servers.sm_implementer" in starts[-1]) == (failure == "connection")
    log = plan.log_path.read_text()
    assert reason in log and private not in log and private not in str(worker.sent)
    assert not list(tmp_path.glob("mcp-implementer-*.json"))
