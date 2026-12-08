"""Implementer runs as Codex app-server threads.

sm records the thread ID for continuation and writes turn activity to the live
log and the feed behind the Mac app's Work view. Codex controls its own sidebar.

The client uses the experimental thread and turn APIs, including turn/steer for mid-turn input, and item / turn
notifications. Approvals are off (policy "never"). The first user
message carries the brief and instructions for its execution mode. If the agent
requests user input, sm defers the answer until Justin can respond.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, TextIO

from .activity import RunActivity

if TYPE_CHECKING:
    from websockets.sync.client import ClientConnection

    from .steering import Steering

STEER_POLL_SECONDS = 1.0
CLIENT_INFO = {"name": "shape-manipulator", "title": "shape-manipulator", "version": "1"}

DEFER_ANSWER = (
    "I'm away right now and will reply in this thread later. Commit what you have, then end your "
    "turn with your question."
)


@dataclass
class ThreadResult:
    exit_code: int
    text: str
    duration_s: float
    usage: dict[str, Any] = field(default_factory=dict)
    thread_id: str | None = None
    asked: list[str] = field(default_factory=list)  # questions the agent asked via requestUserInput
    turn_id: str | None = None


@dataclass(frozen=True)
class ReplyTurn:
    thread_id: str
    blocked_turn_id: str | None
    client_id: str  # stable across dispatch retries, outside the text sent to the model
    before_send: Callable[[], None] | None = None
    on_receipt: Callable[[str], None] | None = None


class AppServerError(RuntimeError):
    pass


class AppServerDisconnected(AppServerError):
    """The server may have accepted the request before the connection was lost."""


class AppServer:
    """A JSON-RPC client over the stdio of one `codex app-server` process."""

    def __init__(self, argv: list[str], *, env: dict[str, str], cwd: Path, pass_fds: tuple[int, ...] = ()):
        self.proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, bufsize=1, env={**os.environ, **env}, cwd=cwd, pass_fds=pass_fds,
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

    def start_request(self, method: str, params: dict[str, Any]) -> int:
        self._next += 1
        self.send({"id": self._next, "method": method, "params": params})
        return self._next

    def request(self, method: str, params: dict[str, Any], timeout: float = 120) -> Any:
        rid = self.start_request(method, params)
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
                raise AppServerDisconnected(f"{method}: app-server exited")
            self.pending.append(msg)
        raise AppServerDisconnected(f"{method}: no reply in {timeout}s")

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
            self.proc.wait()

    def initialize(self, timeout: float = 120, *, experimental: bool = False) -> None:
        params = {"clientInfo": CLIENT_INFO}
        if experimental:
            params["capabilities"] = {"experimentalApi": True}
        self.request("initialize", params, timeout=timeout)
        self.send({"method": "initialized"})


def _listed(request: Callable, cwd: Path, thread_id: str, *, archived: bool) -> bool:
    params = {"archived": archived, "cwd": str(cwd), "modelProviders": [],
              "sourceKinds": ["cli", "vscode", "appServer"]}
    while True:
        page = request("thread/list", params, timeout=5)
        if any(t["id"] == thread_id for t in page["data"]):
            return True
        if not page.get("nextCursor"):
            return False
        params["cursor"] = page["nextCursor"]


def restore_thread(request: Callable, cwd: Path, thread_id: str) -> bool:
    if _listed(request, cwd, thread_id, archived=True):
        request("thread/unarchive", {"threadId": thread_id}, timeout=5)
        return True
    return False


def set_thread_archived(argv: list[str], cwd: Path, thread_id: str, *, archived: bool) -> None:
    with closing(AppServer(argv, env={}, cwd=cwd)) as server:
        server.initialize(timeout=5)
        if archived:
            server.request("thread/archive", {"threadId": thread_id}, timeout=5)
        else:
            restore_thread(server.request, cwd, thread_id)


def _daemon_request(connection: ClientConnection, method: str, params: dict, *, timeout: float) -> Any:
    # Each connection makes one request at a time. Daemon notifications can arrive between replies.
    connection.send(json.dumps({"id": method, "method": method, "params": params}))
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        msg = json.loads(connection.recv(timeout=remaining))
        if not isinstance(msg, dict):
            raise AppServerError(f"{method}: invalid daemon response")
        if msg.get("id") == method:
            if "error" in msg:
                raise AppServerError(f"{method}: {msg['error']}")
            return msg["result"]
    raise TimeoutError(f"{method} timed out")


def restore_for_app(argv: list[str], cwd: Path, thread_id: str) -> str:
    """Prefer an existing daemon. Only discovery failures fall through to another transport."""
    from websockets.exceptions import WebSocketException
    from websockets.sync.client import unix_connect

    default = Path.home() / ".codex"
    home = Path(os.environ.get("CODEX_HOME") or default).expanduser()
    rpc_errors = (OSError, WebSocketException, AppServerError, ValueError, KeyError, TypeError)
    for directory in dict.fromkeys((home, default)):
        path = directory / "app-server-control" / "app-server-control.sock"
        try:
            connection = unix_connect(str(path), open_timeout=0.5, close_timeout=0.2, max_size=None)
        except (OSError, WebSocketException):
            continue
        with connection:
            request = partial(_daemon_request, connection)
            try:
                request("initialize", {"clientInfo": CLIENT_INFO}, timeout=0.5)
                connection.send(json.dumps({"method": "initialized"}))
            except rpc_errors:
                continue
            route = f"daemon at {path}"
            try:
                restored = restore_thread(request, cwd, thread_id)
                # A daemon under a second Codex home may have a different thread database.
                if restored or directory == home or _listed(request, cwd, thread_id, archived=False):
                    return route
            except rpc_errors as exc:
                raise AppServerError(f"Restore via {route} failed: {exc}") from exc

    route = "short-lived app-server child"
    try:
        set_thread_archived(argv, cwd, thread_id, archived=False)
    except (OSError, AppServerError, ValueError, KeyError, TypeError) as exc:
        raise AppServerError(f"Restore via {route} failed: {exc}") from exc
    return route


def _thread_options(settings: dict[str, str], config: dict[str, Any]) -> dict[str, Any]:
    options: dict[str, Any] = {"config": dict(config)}
    if "model" in settings:
        options["model"] = settings["model"]
    if "service_tier" in settings:
        options["serviceTier"] = settings["service_tier"]
    if "reasoning_effort" in settings:
        options["config"]["model_reasoning_effort"] = settings["reasoning_effort"]
    return options


def model_entries(server: AppServer, provider: str | None = None) -> Iterator[dict[str, Any]]:
    params = {"includeHidden": True, "modelProvider": provider}
    while True:
        page = server.request("model/list", params)
        yield from page["data"]
        if not page.get("nextCursor"):
            return
        params["cursor"] = page["nextCursor"]


def _effective_settings(server: AppServer, response: dict[str, Any],
                        models: Iterable[dict[str, Any]] | None = None) -> dict[str, str]:
    model = response.get("model")
    if not model:
        raise AppServerError("Codex did not report the thread model")
    effort = response.get("reasoningEffort")
    if effort is None:
        # An unset effort inherits the catalog entry for the resolved model/provider.
        if models is None:
            models = model_entries(server, response.get("modelProvider"))
        entry = next((m for m in models if m["model"] == model), None)
        if entry is None:
            raise AppServerError(f"Codex reports no default reasoning effort for {model!r}. "
                                 "Set it with sm config --offline implementer.reasoning_effort <effort>.")
        effort = entry["defaultReasoningEffort"]
    return {"model": model, "reasoning_effort": effort, "service_tier": response.get("serviceTier") or "default"}


def discover_settings(server: AppServer, cwd: Path, settings: dict[str, str],
                      catalog: list[dict[str, Any]] | None = None) -> dict[str, str]:
    """Resolve missing pins in the project without starting a model turn."""
    response = server.request("thread/start", {
        "ephemeral": True, "cwd": str(cwd), "approvalPolicy": "never", "sandbox": "workspace-write",
        **_thread_options(settings, {}),
    })
    return _effective_settings(server, response, catalog)


def latest_completed_turn(argv: list[str], cwd: Path, thread_id: str) -> str:
    with closing(AppServer(argv, env={}, cwd=cwd)) as server:
        server.initialize()
        turns = server.request("thread/read", {"threadId": thread_id, "includeTurns": True})["thread"]["turns"]
        if not turns or turns[-1]["status"] == "inProgress":
            raise AppServerError("Waiting for the child's current turn to finish")
        return turns[-1]["id"]


def _reply_turn(server: AppServer, reply: ReplyTurn) -> dict[str, Any] | None:
    """Recover the turn by its user-message receipt before considering another send."""
    turns = server.request("thread/turns/list", {"threadId": reply.thread_id, "itemsView": "full",
                                                 "sortDirection": "desc", "limit": 2})["data"]
    if not turns or turns[0].get("itemsView") != "full":
        raise AppServerError("could not read the blocked thread's history")
    last = turns[0]
    if any(i.get("type") == "userMessage" and i.get("clientId") == reply.client_id for i in last["items"]):
        return last
    # Legacy blocked runs had one initial turn and did not record its id.
    at_question = last["id"] == reply.blocked_turn_id if reply.blocked_turn_id else len(turns) == 1
    if not at_question or last["status"] == "inProgress":
        raise AppServerError("the thread has already continued since this question; check it in Codex")
    return None


def _finish_turn(result: ThreadResult, turn: dict[str, Any]) -> None:
    status = turn["status"]
    result.exit_code = 0 if status in ("completed", "complete") else 1
    if result.exit_code and not result.text:
        result.text = f"turn {status}: {json.dumps(turn.get('error') or {})[:300]}"


def _token_counts(params: dict[str, Any]) -> dict[str, int]:
    usage = params.get("tokenUsage") or params.get("usage") or {}
    total = usage.get("total") or usage
    cached = int(total.get("cachedInputTokens") or total.get("cached_input_tokens") or 0)
    return {
        "input_tokens": int(total.get("inputTokens") or total.get("input_tokens") or 0) - cached,
        "cache_read_tokens": cached,
        "output_tokens": int(total.get("outputTokens") or total.get("output_tokens") or 0),
    }


def run_thread(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    name: str,
    task: str,
    config: dict[str, Any],
    log: TextIO,
    timeout: float | None = None,
    reply: ReplyTurn | None = None,
    defer_answer: str = DEFER_ANSWER,
    activity_path: Path | None = None,
    settings: dict[str, str] | None = None,
    on_thread_started: Callable[[str, dict[str, str]], None] | None = None,
    steering: Steering | None = None,
    server_factory: Callable[..., AppServer] = AppServer,
) -> ThreadResult:
    """Run the brief in a new thread, or deliver a reply to an existing thread once."""
    started = time.monotonic()
    activity = RunActivity(log, activity_path, cwd)
    server = server_factory(argv, env=env, cwd=cwd)
    result = ThreadResult(exit_code=1, text="", duration_s=0.0)
    steering_open = False
    try:
        server.initialize()
        options = {
            "cwd": str(cwd),
            "approvalPolicy": "never",
            "sandbox": "workspace-write",
            **_thread_options(settings or {}, config),
        }
        if reply:
            response = server.request("thread/resume", {**options, "threadId": reply.thread_id, "excludeTurns": True})
            if response["thread"]["id"] != reply.thread_id:
                raise AppServerError("app-server resumed a different thread")
        else:
            response = server.request("thread/start", options)
        result.thread_id = response["thread"]["id"]
        log.write(f"# codex thread {result.thread_id}: \"{name}\" (open it in the Codex app)\n\n")
        log.flush()
        turn_params = {"threadId": result.thread_id, "input": [{"type": "text", "text": task}]}
        existing = _reply_turn(server, reply) if reply else None
        if existing:
            result.turn_id = existing["id"]
            for item in existing["items"]:
                if item.get("type") == "agentMessage":
                    result.text = item["text"]
        else:
            if on_thread_started:
                on_thread_started(result.thread_id, _effective_settings(server, response) if settings else {})
            if reply:
                if reply.before_send:
                    reply.before_send()
                turn_params["clientUserMessageId"] = reply.client_id
            else:
                try:
                    server.request("thread/name/set", {"threadId": result.thread_id, "name": name})
                except AppServerError:
                    pass  # a name is a convenience
            result.turn_id = server.request("turn/start", turn_params)["turn"]["id"]

        if reply and reply.on_receipt:
            reply.on_receipt(result.turn_id)
        if existing and existing["status"] != "inProgress":
            _finish_turn(result, existing)
            return result

        previous_usage = {}
        deadline = time.monotonic() + timeout if timeout is not None else None
        next_poll = time.monotonic() + STEER_POLL_SECONDS
        if steering:
            steering.open(result.turn_id)
            steering_open = True
        while deadline is None or time.monotonic() < deadline:
            wait = 5.0
            if steering:
                if time.monotonic() >= next_poll:
                    steering.poll(result.turn_id, server)
                    next_poll = time.monotonic() + STEER_POLL_SECONDS
                wait = max(0, next_poll - time.monotonic())
            if deadline is not None:
                wait = min(wait, max(0, deadline - time.monotonic()))
            msg = server.next_message(timeout=wait)
            if msg is None:
                continue
            if steering and "method" not in msg:
                steering.acknowledge(msg)
                continue
            method = msg.get("method", "")
            params = msg.get("params") or {}
            if method == "__closed__":
                raise AppServerDisconnected("app-server exited before the turn completed")
            if params.get("threadId", result.thread_id) != result.thread_id:
                continue
            if params.get("turnId", result.turn_id) != result.turn_id:
                # Resume publishes the previous turn's cumulative usage before the new one.
                if reply and method == "thread/tokenUsage/updated":
                    previous_usage = _token_counts(params)
                continue
            if method in ("item/started", "item/completed"):
                item = params.get("item") or {}
                activity.item(item, started=method == "item/started")
                if method == "item/completed" and item.get("type") in ("agentMessage", "agent_message"):
                    result.text = str(item.get("text") or "")
            elif method == "error":
                activity.error(params.get("error"))
            elif method == "thread/tokenUsage/updated":
                result.usage = {key: total - previous_usage.get(key, 0) for key, total in _token_counts(params).items()}
            elif method == "item/tool/requestUserInput" and "id" in msg:
                questions = params.get("questions") or []
                result.asked += [str(q.get("question")) for q in questions if isinstance(q, dict)]
                log.write("asked: " + " | ".join(result.asked[-len(questions):]) + "\n")
                server.send({"id": msg["id"], "result": {
                    "answers": {str(q.get("id")): {"answers": [defer_answer]} for q in questions if isinstance(q, dict)}
                }})
            elif "id" in msg and method:
                # Any other request to the client (approvals, elicitations): decline.
                server.send({"id": msg["id"], "error": {"code": -32601, "message": "not supported by shape-manipulator"}})
            elif method == "turn/completed":
                turn = params.get("turn") or {}
                if turn.get("id", result.turn_id) != result.turn_id:
                    continue
                _finish_turn(result, turn)
                if result.exit_code:
                    activity.error(turn.get("error") or f"Turn {turn['status']}")
                break
        else:
            result.exit_code = 124
            result.text = result.text or "timed out"
            activity.error("Timed out")
    except (AppServerDisconnected, BrokenPipeError) as exc:
        activity.error(str(exc))
        if reply:
            raise AppServerDisconnected(str(exc)) from exc
        result.text = result.text or str(exc)
    except AppServerError as exc:
        activity.error(str(exc))
        result.text = result.text or str(exc)
    finally:
        try:
            if steering_open:
                steering.close("the turn ended before delivery")
        finally:
            server.close()
        result.duration_s = round(time.monotonic() - started, 1)
    return result
