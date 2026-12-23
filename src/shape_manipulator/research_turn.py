"""Own one interactive research turn across CLI exit and terminal attachment."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager, nullcontext, suppress
from pathlib import Path

from websockets.exceptions import ConnectionClosed, WebSocketException
from websockets.sync.client import unix_connect
from websockets.sync.server import ServerConnection, unix_serve

from . import codex_app, config, handoff_socket, research_mcp, research_threads as threads
from .agents import locked
from .core import HandleError
from .store import Event, Store

TIMEOUT = "Unattended first turn reached its time limit"
CANCELLED = "Thread closed during the first turn"
DISCONNECTED = "Codex disconnected during the first turn"
START_FAILED = "Codex could not start the first turn"
INTERRUPTED = "Codex interrupted the turn"
FAILED = "Codex reported a turn error. See the conversation for details"
# Provider error text may quote the prompt, headers or private tool output.
CODEX_ERRORS = {
    "contextWindowExceeded": "Codex context limit reached",
    "usageLimitExceeded": "Codex usage limit reached",
    "rateLimitExceeded": "Codex rate limit reached",
    "serverOverloaded": "Codex server overloaded",
    "modelNotFound": "Research model unavailable",
    "unauthorized": "Codex authentication failed",
    "badRequest": "Codex rejected the model request",
    "sandboxError": "Codex sandbox failed",
    "httpConnectionFailed": "Could not connect to the model provider",
    "responseStreamConnectionFailed": "Could not open the model response stream",
    "responseStreamDisconnected": "Model response stream disconnected",
}
FAILURE_REASONS = (TIMEOUT, CANCELLED, DISCONNECTED, START_FAILED, INTERRUPTED, FAILED, threads.LOST,
                   *CODEX_ERRORS.values())


def _failure(turn: dict) -> str | None:
    if turn["status"] in ("completed", "complete"):
        return None
    if turn["status"] == "interrupted":
        return INTERRUPTED
    info = (turn.get("error") or {}).get("codexErrorInfo")
    if isinstance(info, dict):
        info = next(iter(info), None)
    return CODEX_ERRORS.get(info, FAILED) if isinstance(info, str) else FAILED


def launch(cfg: config.Config, actor: str, title: str, refs: list[str], context: list[dict], framing: str,
           servers: dict[str, bool], browser: bool = False, *, sync: bool = False) -> dict:
    """Only the opening receipt crosses stdout. The worker owns both Codex pipes."""
    proc = subprocess.Popen(
        [sys.executable, "-I", "-m", __name__, str(cfg.instance_dir)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    threading.Thread(target=proc.wait, daemon=True).start()
    assert proc.stdin and proc.stdout
    with proc.stdout:
        with proc.stdin:
            proc.stdin.write(json.dumps({"actor": actor, "title": title, "refs": refs,
                                         "context": context, "framing": framing, "servers": servers,
                                         "browser": browser, "sync": sync}).encode())
        line = proc.stdout.readline()
    if not line:
        raise HandleError("Research worker exited before confirming the open")
    response = json.loads(line)
    if "error" in response:
        raise HandleError(response["error"])
    return response


def _endpoint(root: Path) -> Path:
    # Short enough for sockaddr_un. No shell grant for this endpoint.
    endpoint = handoff_socket.path(root).with_suffix(".turn")
    handoff_socket.check_directory(endpoint.parent)
    return endpoint


@contextmanager
def reserve(root: Path) -> Iterator[Path | None]:
    """Keep the owner alive from preflight through terminal exit.

    Completion wins if the listener goes away before it accepts the reservation.
    Only resume independently after both the worker and Codex release ownership.
    """
    until = time.monotonic() + 20
    while threads.owned(root):
        endpoint = _endpoint(root)
        with ExitStack() as stack:
            try:
                client = stack.enter_context(unix_connect(endpoint, open_timeout=3, close_timeout=1))
                client.send("join")
                response = json.loads(client.recv(timeout=120))
            except (WebSocketException, OSError):
                if time.monotonic() >= until and threads.owned(root):
                    raise HandleError("Could not contact the running research thread. Retry join.") from None
                time.sleep(0.05)
                continue
            if not response.get("ready"):
                raise HandleError(response.get("error", "Could not verify the live research thread"))
            yield endpoint
            return
    yield None


def stop(root: Path) -> None:
    if threads.owned(root):
        (root / "stop").touch()
        until = time.monotonic() + 20
        while threads.owned(root):
            if time.monotonic() >= until:
                raise HandleError("The research worker is still stopping. Retry close.")
            time.sleep(0.05)
    with suppress(OSError):
        _endpoint(root).unlink(missing_ok=True)


def _send(client: ServerConnection, message: dict) -> None:
    # The terminal can go away at any point, including while a reply is in flight.
    with suppress(ConnectionClosed):
        client.send(json.dumps(message))


class Owner:
    """Serialize terminal traffic, completion and the deadline on Codex's inbox."""

    def __init__(self, cfg: config.Config, store: Store, event: Event, app: codex_app.AppServer, initialized: dict):
        self.cfg = cfg
        self.store = store
        self.event = event
        self.app = app
        self.initialized = initialized
        self.cwd = Path(event.payload["checkout"])
        self.unattended = research_mcp.unattended_names(event.payload.get("mcp_servers", {}))
        self.reservation: ServerConnection | None = None
        self.terminal: ServerConnection | None = None
        self.joined = False
        self.request_seq = 0
        self.requests: dict[str, int | str] = {}
        self.pending: dict[int | str, str] = {}

    def receive(self, client: ServerConnection) -> None:
        try:
            for line in client:
                self.app.inbox.put({"client": client, "line": line})
        finally:
            self.app.inbox.put({"client": client, "line": None})

    def reject(self, request_id: int | str, method: str) -> None:
        # Decline the operation without cancelling the rest of the turn.
        if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
            self.app.send({"id": request_id, "result": {"decision": "decline"}})
        else:
            self.app.send({"id": request_id, "error": {"code": -32601, "message": "Unattended research"}})

    def attach(self, client: ServerConnection, line: str | None, *, first_turn_running: bool) -> None:
        if line is None:
            if client is self.terminal:
                self.terminal = None
                self.requests.clear()
                # Never leave Codex waiting on a prompt in a disconnected TUI.
                for request_id, method in self.pending.items():
                    self.reject(request_id, method)
                self.pending.clear()
            if client is self.reservation:
                self.reservation = None
            return
        if line == "join":
            if self.reservation or self.terminal:
                _send(client, {"error": "Research thread already joined"})
                return
            try:
                with config.lock_config_directory(self.cwd.parent):
                    cfg = config.load(self.cfg.instance_dir / "config.toml")
                    threads.verify_resume(cfg, self.event.payload, self.event.subject, self.cwd, self.app,
                                          active=self.unattended)
            except (codex_app.AppServerDisconnected, BrokenPipeError):
                # A synchronous check may consume the owner's EOF marker.
                # Shut down so the pending join can resume locally.
                raise
            except HandleError as exc:
                _send(client, {"error": str(exc)})
                return
            except (OSError, ValueError, codex_app.AppServerError):
                _send(client, {"error": "Could not verify the live research thread"})
                return
            self.reservation = client
            _send(client, {"ready": True})
            return

        # The TUI speaks normal app-server JSON-RPC over a Unix WebSocket.
        # Stdio is already initialized. Replay that response to the client,
        # then relay its native resume, steering and subsequent conversation.
        message = json.loads(line)
        method = message.get("method")
        if method == "initialize" and self.reservation and not self.terminal:
            self.terminal = client
            self.joined = True
            _send(client, {"jsonrpc": "2.0", "id": message["id"], "result": self.initialized})
        elif client is self.terminal and method != "initialized":
            # The TUI unsubscribes on exit. Forwarding that on our shared stdio
            # connection would cut off the owner's turn/completed notification.
            if (first_turn_running and method == "thread/unsubscribe"
                    and (message.get("params") or {}).get("threadId") == self.event.subject):
                if "id" in message:
                    _send(client, {"jsonrpc": "2.0", "id": message["id"], "result": {"status": "unsubscribed"}})
                return
            # Each TUI starts its IDs afresh. Late replies must never satisfy
            # an owner's preflight request or a subsequent terminal's request.
            if method and "id" in message:
                self.request_seq += 1
                key = f"terminal-{self.request_seq}"
                self.requests[key] = message["id"]
                message["id"] = key
            elif "id" in message:
                self.pending.pop(message["id"], None)
            self.app.send(message)

    def unattended_call(self, message: dict, turn_id: str) -> bool:
        # Only Codex's own tool approval for the opted-in first turn. Never
        # answer server forms, credential requests or a disconnected TUI's prompt.
        params = message.get("params") or {}
        meta = params.get("_meta") or {}
        return (not self.joined and message["method"] == "mcpServer/elicitation/request"
                and params.get("threadId") == self.event.subject and params.get("turnId") == turn_id
                and params.get("serverName") in self.unattended
                and params.get("mode") == "form" and params.get("requestedSchema") == {"type": "object", "properties": {}}
                and meta.get("codex_approval_kind") == "mcp_tool_call" and bool(meta.get("tool_name")))

    def monitor(self, turn_id: str, deadline: float) -> None:
        done = False
        while not done or self.terminal or self.reservation:
            stopping = (self.cwd.parent / "stop").exists()
            if stopping or (not self.joined and not self.reservation and time.monotonic() >= deadline):
                reason = CANCELLED if stopping else TIMEOUT
                with suppress(OSError, codex_app.AppServerError):
                    self.app.request("turn/interrupt", {"threadId": self.event.subject, "turnId": turn_id}, timeout=3)
                threads.finish(self.store, self.event.subject, reason)
                return
            msg = self.app.next_message(0.1)
            if not msg:
                continue
            if isinstance(msg.get("client"), ServerConnection):
                self.attach(msg["client"], msg["line"], first_turn_running=not done)
                continue
            method = msg.get("method")
            if method == "__closed__":
                threads.finish(self.store, self.event.subject, DISCONNECTED)
                return
            if self.terminal:
                if not method and "id" in msg:
                    if msg["id"] not in self.requests:
                        continue
                    msg["id"] = self.requests.pop(msg["id"])
                elif method and "id" in msg:
                    self.pending[msg["id"]] = method
                elif method == "serverRequest/resolved":
                    self.pending.pop(msg["params"]["requestId"], None)
                _send(self.terminal, msg)
            elif method and "id" in msg:
                if not done and self.unattended_call(msg, turn_id):
                    self.app.send({"id": msg["id"], "result": {"action": "accept", "content": None}})
                else:
                    self.reject(msg["id"], method)
            if method == "turn/completed" and not done:
                params = msg["params"]
                turn = params["turn"]
                if params.get("threadId") == self.event.subject and turn["id"] == turn_id:
                    threads.finish(self.store, self.event.subject, _failure(turn), turn_completed=True)
                    done = True

    def run(self, framing: str) -> None:
        endpoint = _endpoint(self.cwd.parent)
        try:
            with unix_serve(self.receive, endpoint, close_timeout=1, max_size=None) as bridge:
                threading.Thread(target=bridge.serve_forever, daemon=True).start()
                # One send, even on a lost acknowledgement. The opening event
                # has already authorized the thread's two scoped credentials.
                if (self.cwd.parent / "stop").exists():
                    threads.finish(self.store, self.event.subject, CANCELLED)
                    _reply(threads.receipt(self.cfg, self.event, CANCELLED))
                    return
                deadline = time.monotonic() + self.event.payload["timeout_seconds"]
                turn = self.app.request("turn/start", {
                    "threadId": self.event.subject, "input": [{"type": "text", "text": framing}],
                }, timeout=10)["turn"]
                _reply(threads.receipt(self.cfg, self.event))
                self.monitor(turn["id"], deadline)
        finally:
            endpoint.unlink(missing_ok=True)


def _reply(data: dict) -> None:
    if not sys.stdout.closed:
        with suppress(BrokenPipeError):
            print(json.dumps(data), flush=True)
            sys.stdout.close()


def main(home: Path) -> None:
    cfg = config.load(home / "config.toml")
    data = json.load(sys.stdin)
    framing = data.pop("framing")
    with closing(Store(cfg.db_path)) as store, ExitStack() as session:
        # Own the lock here, not in the launcher. A disconnected chief cannot
        # release it between the duplicate check and committing the opening.
        with locked(home, "sync-open", wait=True) if data["sync"] else nullcontext():
            if data["sync"]:
                for thread in threads.list_threads(store, cfg.name):
                    if thread.get("purpose") == "sync" and thread["state"] == "open":
                        _reply({**thread, "existing": True})
                        return
                if not framing.strip():
                    framing = "Prepare our sync agenda."
            event, app, initialized = session.enter_context(threads.prepare(cfg, store, **data, idle=False))
        try:
            Owner(cfg, store, event, app, initialized).run(framing)
        except Exception:
            reason = DISCONNECTED if sys.stdout.closed else START_FAILED
            threads.finish(store, event.subject, reason)
            _reply(threads.receipt(cfg, event, reason))


if __name__ == "__main__":
    try:
        main(Path(sys.argv[1]))
    except HandleError as exc:
        _reply({"error": str(exc)})
    except Exception:
        # Never propagate provider or protocol errors, settings or input.
        _reply({"error": "Could not prepare research thread. Check the project and Codex configuration."})
