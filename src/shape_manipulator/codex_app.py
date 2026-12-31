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
from contextlib import AbstractContextManager, ExitStack, closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, TextIO

from . import implementer_tools
from .activity import RunActivity

if TYPE_CHECKING:
    from .steering import Kickoff, Steering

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
    before_send: Callable[[], str | None] | None = None
    on_receipt: Callable[[str], None] | None = None
    output_schema: dict[str, Any] | None = None
    read_only: bool = False
    handback: bool = False
    check_in: bool = False


class AppServerError(RuntimeError):
    pass


class ResumeMismatch(AppServerError):
    """A local comparison of the requested and effective review settings."""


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

    def initialize(self, timeout: float = 120, *, experimental: bool = False) -> dict:
        params = {"clientInfo": CLIENT_INFO}
        if experimental:
            params["capabilities"] = {"experimentalApi": True}
        result = self.request("initialize", params, timeout=timeout)
        self.send({"method": "initialized"})
        return result


def _archived(request: Callable, cwd: Path | None, thread_id: str) -> bool:
    params = {"archived": True, "modelProviders": [],
              "sourceKinds": ["cli", "vscode", "appServer"]}
    if cwd is not None:
        params["cwd"] = str(cwd)
    else:
        # A post-merge resume can change the cwd. The archive is shared by
        # all projects in this Codex home.
        params["includedThreadIds"] = [thread_id]
    while True:
        page = request("thread/list", params, timeout=5)
        if any(t["id"] == thread_id for t in page["data"]):
            return True
        if not page.get("nextCursor"):
            return False
        params["cursor"] = page["nextCursor"]


def restore_thread(request: Callable, cwd: Path | None, thread_id: str) -> None:
    if _archived(request, cwd, thread_id):
        request("thread/unarchive", {"threadId": thread_id}, timeout=5)


def set_thread_archived(argv: list[str], cwd: Path, thread_id: str, *, archived: bool,
                        any_cwd: bool = False) -> None:
    with closing(AppServer(argv, env={}, cwd=cwd)) as server:
        server.initialize(timeout=5)
        if archived and (not any_cwd or not _archived(server.request, None, thread_id)):
            server.request("thread/archive", {"threadId": thread_id}, timeout=5)
        elif not archived:
            restore_thread(server.request, None if any_cwd else cwd, thread_id)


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


def catalog_default_effort(models: Iterable[dict[str, Any]], model: str) -> str:
    ids = []
    for entry in models:
        ids.append(entry["model"])
        if entry["model"] == model:
            if effort := entry.get("defaultReasoningEffort"):
                return effort
            raise AppServerError(f"Codex reports no default reasoning effort for {model!r}. Supply an explicit effort.")
    raise AppServerError(f"Unsupported implementer.model {model!r}. Valid options: {', '.join(ids) or '(none)'}.")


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
        effort = catalog_default_effort(models, model)
    return {"model": model, "reasoning_effort": effort, "service_tier": response.get("serviceTier") or "default"}


def discover_settings(server: AppServer, cwd: Path, legacy_pins: dict[str, str] | None = None,
                      catalog: list[dict[str, Any]] | None = None) -> dict[str, str]:
    """Read the shared tier. Only legacy light migration needs the Codex pair."""
    response = server.request("thread/start", {
        "ephemeral": True, "cwd": str(cwd), "approvalPolicy": "never", "sandbox": "workspace-write",
        **_thread_options(legacy_pins or {}, {}),
    })
    if legacy_pins is None:
        return {"service_tier": response.get("serviceTier") or "default"}
    return _effective_settings(server, response, catalog)


def latest_completed_turn(argv: list[str], cwd: Path, thread_id: str) -> str:
    with closing(AppServer(argv, env={}, cwd=cwd)) as server:
        server.initialize()
        turns = server.request("thread/read", {"threadId": thread_id, "includeTurns": True})["thread"]["turns"]
        if not turns or turns[-1]["status"] == "inProgress":
            raise AppServerError("Waiting for the child's current turn to finish")
        return turns[-1]["id"]


def latest_turn(argv: list[str], cwd: Path, thread_id: str, *, full: bool = False) -> dict | None:
    """Read the last persisted turn without loading the thread or claiming its writer."""
    with closing(AppServer(argv, env={}, cwd=cwd)) as server:
        server.initialize(timeout=2)
        turns = server.request("thread/turns/list", {
            "threadId": thread_id, "itemsView": "full" if full else "notLoaded", "sortDirection": "desc", "limit": 1,
        }, timeout=10 if full else 2)["data"]
        return turns[0] if turns else None


def still_at_plan(argv: list[str], cwd: Path, thread_id: str, turn_id: str) -> bool:
    """Check a short-lived terminal's exit without loading the conversation."""
    try:
        turn = latest_turn(argv, cwd, thread_id)
        return bool(turn and turn["id"] == turn_id and turn["status"] == "completed")
    except (AppServerError, OSError, KeyError, TypeError):
        return False  # Unknown history must not undo a possible join.


def _reply_turn(server: AppServer, reply: ReplyTurn) -> dict[str, Any] | None:
    """Recover the turn by its user-message receipt before considering another send."""
    turns = server.request("thread/turns/list", {"threadId": reply.thread_id, "itemsView": "full",
                                                 "sortDirection": "desc", "limit": 2})["data"]
    if not turns or turns[0].get("itemsView") != "full":
        raise AppServerError("could not read the blocked thread's history")
    last = turns[0]
    if any(i.get("type") == "userMessage" and i.get("clientId") == reply.client_id for i in last["items"]):
        return last
    if reply.handback or reply.check_in:
        from .checkins import completed

        if last["id"] != reply.blocked_turn_id or not completed(last):
            if reply.check_in:
                raise AppServerError("The check-in changed or is busy. Check the thread in Codex.")
            raise AppServerError("The last completed turn changed since hand-back. Continue in Codex and signal again.")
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


def token_counts(params: dict[str, Any]) -> dict[str, int]:
    usage = params.get("tokenUsage") or params.get("usage") or {}
    total = usage.get("total") or usage
    cached = int(total.get("cachedInputTokens") or total.get("cached_input_tokens") or 0)
    return {
        "input_tokens": int(total.get("inputTokens") or total.get("input_tokens") or 0) - cached,
        "cache_read_tokens": cached,
        "output_tokens": int(total.get("outputTokens") or total.get("output_tokens") or 0),
    }


def _open_thread(server: AppServer, method: str, options: dict, log: TextIO, resources: ExitStack,
                 inbox: AbstractContextManager[implementer_tools.Connection] | None
                 ) -> tuple[dict, implementer_tools.Connection | None]:
    """Add only our stdio server. Never log inherited definitions or raw configuration errors."""
    if not inbox:
        return server.request(method, options), None
    name = implementer_tools.SERVER
    try:
        inherited = server.request("config/read", {"cwd": options["cwd"]}, timeout=5)["config"]
        if not isinstance(inherited, dict) or not isinstance(inherited.get("mcp_servers"), (dict, type(None))):
            raise AppServerError("Missing MCP configuration")
    except (AppServerError, OSError, KeyError, TypeError):
        log.write("# sm Hand-ins unavailable: cannot check for an existing MCP server\n")
        return server.request(method, options), None
    if name in (inherited.get("mcp_servers") or {}):
        log.write(f"# sm Hand-ins unavailable: MCP name {name} already in use\n")
        return server.request(method, options), None
    try:
        connection = resources.enter_context(inbox)
    except (OSError, ValueError) as exc:
        log.write(f"# sm Hand-ins unavailable: failed to prepare the private connection ({type(exc).__name__})\n")
        return server.request(method, options), None

    config = {**options["config"], f"mcp_servers.{name}": connection.spec}
    try:
        result = server.request(method, {**options, "config": config})
    except AppServerDisconnected:
        raise
    except AppServerError:
        # A configuration rejection precedes any turn or kickoff receipt.
        log.write("# sm Hand-ins unavailable: Codex rejected the extra MCP configuration\n")
        return server.request(method, options), None

    try:
        status = server.request("mcpServerStatus/list", {"threadId": result["thread"]["id"],
                                                         "serverName": name}, timeout=10)
        if any(row["name"] == name and row.get("runtimeStatus") == "connected"
               and set(row["tools"]) == implementer_tools.TOOLS for row in status["data"]):
            return result, connection
    except (AppServerError, OSError, KeyError, TypeError):
        pass
    log.write("# sm Hand-ins unavailable: Codex did not confirm the connected tools\n")
    return result, None


def _check_resume(fields: dict[str, tuple[Any, Any]], handback: bool) -> None:
    differences = []
    for field, (expected, returned) in fields.items():
        if field in ("writableRoots", "runtimeWorkspaceRoots"):
            if (isinstance(returned, list) and all(isinstance(path, str) for path in returned)
                    and set(expected) == set(returned)):
                continue
        elif type(expected) is type(returned) and expected == returned:
            continue
        differences.append(f"{field} expected {json.dumps(expected)}, returned {json.dumps(returned)}")
    if differences:
        retry = "run sm hand-back <handle>" if handback else "ask Chief to resend your reply"
        raise ResumeMismatch("Codex settings differ. " + ". ".join(differences)
                             + f". Nothing sent. Check the checkout, close the thread in Codex and {retry}."
                             " If you finished the PR yourself, use sm link <handle> <pr>.")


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
    on_thread_started: Callable[[str, dict[str, str]], Kickoff | None] | None = None,
    steering: Steering | None = None,
    server_factory: Callable[..., AppServer] | None = None,
    pass_fds: tuple[int, ...] = (),
    inbox: AbstractContextManager[implementer_tools.Connection] | None = None,
    instructions: str | None = None,
) -> ThreadResult:
    """Run the brief in a new thread, or deliver a reply to an existing thread once."""
    started = time.monotonic()
    activity = RunActivity(log, activity_path, cwd)
    resources = ExitStack()
    result = ThreadResult(exit_code=1, text="", duration_s=0.0)
    schema = reply.output_schema if reply else None

    def read_message(item: dict) -> None:
        if item.get("type") in ("agentMessage", "agent_message"):
            if (schema is None and not (reply and reply.check_in)) or item.get("phase") in (None, "final_answer"):
                result.text = str(item.get("text") or "")

    steering_open = False
    connection = None
    try:
        if reply and reply.read_only:
            from .headless_codex import PROFILE, inspection_thread

            if not settings:
                raise AppServerError("Missing model settings for read-only inspection")
            server, response = resources.enter_context(inspection_thread(reply.thread_id, cwd, settings, pass_fds))
        else:
            server = (server_factory(argv, env=env, cwd=cwd) if server_factory
                      else AppServer(argv, env=env, cwd=cwd, pass_fds=pass_fds))
            resources.enter_context(closing(server))
            review = reply and (reply.handback or reply.check_in)
            server.initialize(experimental=bool(review or instructions))
            options = {
                "cwd": str(cwd),
                "approvalPolicy": "never",
                "sandbox": "workspace-write",
                **_thread_options(settings or {}, config),
            }
            if reply:
                options.update(threadId=reply.thread_id, excludeTurns=True)
            if review:
                thread = server.request("thread/read", {"threadId": reply.thread_id, "includeTurns": False})["thread"]
                _check_resume({"thread.id": (reply.thread_id, thread.get("id")),
                               "thread.cwd": (str(cwd), thread.get("cwd"))}, reply.handback)
                # Codex otherwise includes runtime roots saved by the reviewing client
                # in addition to the writable roots from sandbox_workspace_write.
                roots = config["sandbox_workspace_write"]["writable_roots"]
                options["runtimeWorkspaceRoots"] = [str(cwd), *roots]
            method = "thread/resume" if reply else "thread/start"
            response, connection = _open_thread(server, method, options, log, resources, inbox)
            if review:
                sandbox = response.get("sandbox") or {}
                _check_resume({
                    "thread.id": (reply.thread_id, response.get("thread", {}).get("id")),
                    "cwd": (str(cwd), response.get("cwd")),
                    "approvalPolicy": ("never", response.get("approvalPolicy")),
                    "sandbox.type": ("workspaceWrite", sandbox.get("type")),
                    "networkAccess": (reply.handback, sandbox.get("networkAccess")),
                    "writableRoots": (roots, sandbox.get("writableRoots")),
                    "runtimeWorkspaceRoots": (options["runtimeWorkspaceRoots"], response.get("runtimeWorkspaceRoots")),
                }, reply.handback)
            elif reply and response.get("thread", {}).get("id") != reply.thread_id:
                raise AppServerError("app-server resumed a different thread")
        result.thread_id = response["thread"]["id"]
        log.write(f"# codex thread {result.thread_id}: \"{name}\" (open it in the Codex app)\n\n")
        log.flush()
        existing = _reply_turn(server, reply) if reply else None
        if existing:
            result.turn_id = existing["id"]
            for item in existing["items"]:
                read_message(item)
        else:
            kickoff = None
            if on_thread_started:
                kickoff = on_thread_started(result.thread_id, _effective_settings(server, response) if settings else {})
            # The thread-start callback commits the final kickoff, including concurrent edits.
            turn_params = {"threadId": result.thread_id, "input": [{"type": "text", "text": kickoff.task if kickoff else task}]}
            if reply:
                if reply.read_only:
                    turn_params.update(permissions=PROFILE, environments=[], approvalPolicy="never")
                if reply.before_send and (evidence := reply.before_send()):
                    # Fetch volatile evidence only after ruling out a saved receipt.
                    turn_params["input"][0]["text"] += evidence
                turn_params["clientUserMessageId"] = reply.client_id
                if schema is not None:
                    turn_params["outputSchema"] = schema
            else:
                try:
                    server.request("thread/name/set", {"threadId": result.thread_id, "name": name})
                except AppServerError:
                    pass  # a name is a convenience
            if instructions:
                # Save guidance with the conversation without replacing personal instructions.
                server.request("thread/inject_items", {"threadId": result.thread_id, "items": [
                    {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": instructions}]}
                ]})
            if kickoff:
                turn_params["clientUserMessageId"] = kickoff.client_id
                kickoff.record("sending")
            if connection:
                try:
                    connection.activate()
                except OSError:
                    log.write("# sm Hand-ins unavailable: could not lock the turn's key\n")
            try:
                result.turn_id = server.request("turn/start", turn_params)["turn"]["id"]
            except (AppServerDisconnected, OSError):
                if kickoff:
                    kickoff.record("unconfirmed", "lost the kickoff acknowledgement")
                raise
            except AppServerError as exc:
                if kickoff:
                    kickoff.record("undelivered", str(exc))
                raise
            if kickoff:
                kickoff.record("kickoff")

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
            steering.poll(result.turn_id, server)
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
                    previous_usage = token_counts(params)
                continue
            if method in ("item/started", "item/completed"):
                item = params.get("item") or {}
                activity.item(item, started=method == "item/started")
                if method == "item/completed":
                    read_message(item)
            elif method == "error":
                activity.error(params.get("error"))
            elif method == "thread/tokenUsage/updated":
                result.usage = {key: total - previous_usage.get(key, 0) for key, total in token_counts(params).items()}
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
        if reply and (reply.handback or reply.check_in) and not result.turn_id:
            raise
        result.text = result.text or str(exc)
    finally:
        try:
            if steering_open:
                steering.close("the turn ended before delivery")
        finally:
            resources.close()
        result.duration_s = round(time.monotonic() - started, 1)
    return result


@dataclass(frozen=True)
class CleanupThread:
    archived: bool
    updated: int | None
    protected: str | None


def cleanup_threads(server: AppServer, ids: list[str]) -> dict[str, CleanupThread]:
    """Keep archive, activity and protection evidence from the same listing."""
    result = {}
    for start in range(0, len(ids), 100):
        batch = ids[start:start + 100]
        for archived in (True, False):
            params = {"includedThreadIds": batch, "archived": archived, "modelProviders": [],
                      "sourceKinds": ["cli", "vscode", "appServer"], "limit": 100}
            while True:
                page = server.request("thread/list", params, timeout=10)
                for thread in page["data"]:
                    tid = thread["id"]
                    if tid not in batch:
                        continue
                    protected = None
                    if thread.get("pinned"):
                        protected = "pinned chat"
                    elif not isinstance(thread.get("status"), dict) or thread["status"].get("type") != "notLoaded":
                        protected = "busy or unknown thread state"
                    elif tid in result:
                        protected = "thread archive state changed"
                    updated = thread.get("updatedAt")
                    recency = thread.get("recencyAt")
                    if type(updated) is not int or updated <= 0:
                        updated = None
                    elif recency is not None:
                        updated = max(updated, recency) if type(recency) is int and recency > 0 else None
                    result[tid] = CleanupThread(archived, updated, protected)
                if not page.get("nextCursor"):
                    break
                params["cursor"] = page["nextCursor"]
    return result
