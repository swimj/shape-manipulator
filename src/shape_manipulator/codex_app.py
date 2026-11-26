"""Implementer runs as Codex app-server threads.

`codex exec` sessions are recorded with source "exec", which the Codex desktop app
hides from its thread list. A thread started through `codex app-server` is an
interactive thread: it shows up in the desktop app (and over remote control), so
Justin can watch it and pick it up when it stops.

The app-server protocol is marked experimental by OpenAI; this module keeps to a
small part of it: initialize, thread/start, thread/name/set, turn/start, and the
item / turn notifications. Approvals are off (policy "never"). If the agent asks
the user something (item/tool/requestUserInput), sm answers that Justin will reply
in the desktop app, and the agent ends its turn with an SM-BLOCKED line.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, TextIO

DEFER_ANSWER = (
    "Justin isn't available in this unattended run. He will answer in this thread from the Codex "
    "app. Save your work (commit it), then end your turn with a final message whose first line is "
    "`SM-BLOCKED: <your question>`."
)


@dataclass
class ThreadResult:
    exit_code: int
    text: str
    duration_s: float
    usage: dict[str, Any] = field(default_factory=dict)
    thread_id: str | None = None
    asked: list[str] = field(default_factory=list)  # questions the agent asked via requestUserInput


class AppServerError(RuntimeError):
    pass


class AppServer:
    """A JSON-RPC client over the stdio of one `codex app-server` process."""

    def __init__(self, argv: list[str], *, env: dict[str, str], cwd: Path):
        self.proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, bufsize=1, env={**os.environ, **env}, cwd=cwd,
        )
        self.inbox: queue.Queue[dict[str, Any]] = queue.Queue()
        self.pending: list[dict[str, Any]] = []
        self._next = 0
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self.proc.stdout
        for line in self.proc.stdout:
            try:
                self.inbox.put(json.loads(line))
            except json.JSONDecodeError:
                continue
        self.inbox.put({"method": "__closed__"})

    def send(self, message: dict[str, Any]) -> None:
        assert self.proc.stdin
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.proc.stdin.flush()

    def request(self, method: str, params: dict[str, Any], timeout: float = 120) -> Any:
        self._next += 1
        rid = self._next
        self.send({"id": rid, "method": method, "params": params})
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                msg = self.inbox.get(timeout=max(0.1, end - time.monotonic()))
            except queue.Empty:
                break
            if msg.get("id") == rid and ("result" in msg or "error" in msg):
                if "error" in msg:
                    raise AppServerError(f"{method}: {msg['error']}")
                return msg["result"]
            if msg.get("method") == "__closed__":
                raise AppServerError(f"{method}: app-server exited")
            self.pending.append(msg)
        raise AppServerError(f"{method}: no reply in {timeout}s")

    def next_message(self, timeout: float) -> dict[str, Any] | None:
        if self.pending:
            return self.pending.pop(0)
        try:
            return self.inbox.get(timeout=timeout)
        except queue.Empty:
            return None

    def close(self) -> None:
        try:
            self.proc.terminate()
            self.proc.wait(timeout=10)
        except Exception:
            self.proc.kill()


def _live(item: dict[str, Any]) -> str | None:
    kind = item.get("type")
    if kind in ("agentMessage", "agent_message"):
        return "agent: " + str(item.get("text") or "").strip()
    if kind in ("commandExecution", "command_execution"):
        cmd = item.get("command")
        cmd = " ".join(cmd) if isinstance(cmd, list) else cmd
        return f"$ {cmd}  (exit {item.get('exitCode', item.get('exit_code'))})"
    if kind in ("fileChange", "file_change"):
        paths = [str(c.get("path")) for c in item.get("changes") or [] if isinstance(c, dict)]
        return "edit: " + ", ".join(paths)
    return None


def run_thread(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    name: str,
    instructions: str,
    task: str,
    config: dict[str, Any],
    log: TextIO,
    timeout: float = 3600,
    server_factory: Callable[..., AppServer] = AppServer,
) -> ThreadResult:
    """Start a named thread in `cwd`, run one turn, and return its final message and usage."""
    started = time.monotonic()
    server = server_factory(argv, env=env, cwd=cwd)
    result = ThreadResult(exit_code=1, text="", duration_s=0.0)
    try:
        server.request("initialize", {"clientInfo": {"name": "shape-manipulator", "title": "shape-manipulator", "version": "1"}})
        server.send({"method": "initialized"})
        thread = server.request("thread/start", {
            "cwd": str(cwd),
            "developerInstructions": instructions,
            "approvalPolicy": "never",
            "sandbox": "workspace-write",
            "config": config,
        })["thread"]
        result.thread_id = thread["id"]
        log.write(f"# codex thread {result.thread_id}: \"{name}\" (open it in the Codex app)\n\n")
        log.flush()
        try:
            server.request("thread/name/set", {"threadId": result.thread_id, "name": name})
        except AppServerError:
            pass  # a name is a convenience
        server.request("turn/start", {"threadId": result.thread_id, "input": [{"type": "text", "text": task}]})

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            msg = server.next_message(timeout=5)
            if msg is None:
                continue
            method = msg.get("method", "")
            params = msg.get("params") or {}
            if method == "__closed__":
                result.text = result.text or "app-server exited before the turn completed"
                break
            if method == "item/completed":
                item = params.get("item") or {}
                line = _live(item)
                if line:
                    log.write(line + "\n")
                    log.flush()
                if item.get("type") in ("agentMessage", "agent_message"):
                    result.text = str(item.get("text") or "")
            elif method == "thread/tokenUsage/updated":
                usage = params.get("tokenUsage") or params.get("usage") or {}
                total = usage.get("total") if isinstance(usage.get("total"), dict) else usage
                if isinstance(total, dict):
                    cached = int(total.get("cachedInputTokens") or total.get("cached_input_tokens") or 0)
                    result.usage = {
                        "input_tokens": int(total.get("inputTokens") or total.get("input_tokens") or 0) - cached,
                        "cache_read_tokens": cached,
                        "output_tokens": int(total.get("outputTokens") or total.get("output_tokens") or 0),
                    }
            elif method == "item/tool/requestUserInput" and "id" in msg:
                questions = params.get("questions") or []
                result.asked += [str(q.get("question")) for q in questions if isinstance(q, dict)]
                log.write("asked: " + " | ".join(result.asked[-len(questions):]) + "\n")
                server.send({"id": msg["id"], "result": {
                    "answers": {str(q.get("id")): {"answers": [DEFER_ANSWER]} for q in questions if isinstance(q, dict)}
                }})
            elif "id" in msg and method:
                # Any other request to the client (approvals, elicitations): decline.
                server.send({"id": msg["id"], "error": {"code": -32601, "message": "not supported by shape-manipulator"}})
            elif method == "turn/completed":
                turn = params.get("turn") or {}
                status = str(turn.get("status") or "completed")
                result.exit_code = 0 if status in ("completed", "complete") else 1
                if result.exit_code and not result.text:
                    result.text = f"turn {status}: {json.dumps(turn.get('error') or {})[:300]}"
                break
        else:
            result.exit_code = 124
            result.text = result.text or "timed out"
    except AppServerError as exc:
        result.text = result.text or str(exc)
    finally:
        server.close()
        result.duration_s = round(time.monotonic() - started, 1)
    return result
