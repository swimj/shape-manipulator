"""The app-server client, against a scripted fake server."""

from __future__ import annotations

import io
import json
import queue
from pathlib import Path

from shape_manipulator.codex_app import DEFER_ANSWER, run_thread


class FakeServer:
    """Answers requests and plays back notifications like `codex app-server` would."""

    def __init__(self, argv, *, env, cwd, script):
        self.sent: list[dict] = []
        self.inbox: "queue.Queue[dict]" = queue.Queue()
        self.pending: list[dict] = []
        self.script = script
        self.closed = False

    def send(self, message):
        self.sent.append(message)
        method = message.get("method")
        if "id" not in message or method is None:
            return
        results = {
            "initialize": {},
            "thread/start": {"thread": {"id": "thr_9"}},
            "thread/name/set": {},
            "turn/start": {"turn": {"id": "turn_1"}},
        }
        self.inbox.put({"id": message["id"], "result": results.get(method, {})})
        if method == "turn/start":
            for note in self.script:
                self.inbox.put(note)

    def request(self, method, params, timeout=120):
        from shape_manipulator.codex_app import AppServer

        return AppServer.request(self, method, params, timeout)  # same matching logic

    def next_message(self, timeout):
        from shape_manipulator.codex_app import AppServer

        return AppServer.next_message(self, timeout)

    @property
    def _next(self):
        return len(self.sent)

    @_next.setter
    def _next(self, value):
        pass

    def close(self):
        self.closed = True


def factory(script):
    servers = []

    def make(argv, *, env, cwd):
        s = FakeServer(argv, env=env, cwd=cwd, script=script)
        servers.append(s)
        return s

    return make, servers


def run(script, **kw):
    make, servers = factory(script)
    log = io.StringIO()
    result = run_thread(["codex", "app-server"], cwd=Path("/tmp/wt"), env={"SM_TOKEN": "t"}, name="sm: T",
                        instructions="# Implementer", task="Implement packet pkt_1", config={"x": 1},
                        log=log, timeout=30, server_factory=make, **kw)
    return result, servers[0], log.getvalue()


def test_completed_turn():
    result, server, log = run([
        {"method": "item/completed", "params": {"item": {"type": "commandExecution", "command": "npm test", "exitCode": 0}}},
        {"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": "## Summary\ndone"}}},
        {"method": "thread/tokenUsage/updated", "params": {"tokenUsage": {"total": {"inputTokens": 100, "cachedInputTokens": 80, "outputTokens": 7}}}},
        {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
    ])
    assert (result.exit_code, result.thread_id, result.text) == (0, "thr_9", "## Summary\ndone")
    assert result.usage == {"input_tokens": 20, "cache_read_tokens": 80, "output_tokens": 7}
    start = next(m for m in server.sent if m.get("method") == "thread/start")["params"]
    assert start["cwd"] == "/tmp/wt" and start["developerInstructions"] == "# Implementer"
    assert start["approvalPolicy"] == "never" and start["config"] == {"x": 1}
    assert any(m.get("method") == "thread/name/set" and m["params"]["name"] == "sm: T" for m in server.sent)
    assert "$ npm test  (exit 0)" in log and 'thread thr_9: "sm: T"' in log and server.closed


def test_user_input_is_deferred_to_justin():
    result, server, log = run([
        {"id": 77, "method": "item/tool/requestUserInput", "params": {"questions": [{"id": "q1", "header": "h", "question": "Keep it optional?"}]}},
        {"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": "SM-BLOCKED: Keep it optional?"}}},
        {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
    ])
    reply = next(m for m in server.sent if m.get("id") == 77)
    assert reply["result"]["answers"]["q1"]["answers"] == [DEFER_ANSWER]
    assert result.asked == ["Keep it optional?"] and result.text.startswith("SM-BLOCKED")


def test_failed_turn_and_other_requests_declined():
    result, server, _ = run([
        {"id": 5, "method": "item/commandExecution/requestApproval", "params": {}},
        {"method": "turn/completed", "params": {"turn": {"status": "failed", "error": {"message": "boom"}}}},
    ])
    assert result.exit_code == 1 and "failed" in result.text
    assert next(m for m in server.sent if m.get("id") == 5)["error"]["code"] == -32601
