"""Interactive research with a real Codex TUI, a disposable home and a local Responses provider."""

import json
import os
import pty
import re
import select
import shlex
import shutil
import subprocess
import sys
import termios
import threading
import time
from contextlib import closing, contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from shape_manipulator import chief_events, cli, codex_app, config, mcp_server, research_threads as rt, research_turn
from shape_manipulator.core import Caller, HandleError

from test_mcp_server import call, payload, serving
from test_research_threads import instance

CHIEF = Caller.for_role("chief")
SM = [sys.executable, "-I", "-m", "shape_manipulator.cli"]
FRAMING = "  I’d like to know…\nWhich option?\r\n  Include sources.\n"
TITLE = "Choices"
CODEX = pytest.mark.skipif(not shutil.which("codex"), reason="requires installed Codex")


def wait_for(test, seconds=12):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if test():
            return
        time.sleep(0.05)
    assert test()


@pytest.fixture
def provider(instance, codex_config):
    """Keep the first response in flight until the test decides its outcome."""
    cfg, core = instance
    requests = []
    progress = threading.Event()
    release = threading.Event()

    class Provider(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["content-length"]))
            requests.append(json.loads(body))
            n = len(requests)
            if n == 1 and "FailThisTurn" in str(requests[0]):
                progress.wait(25)
                self.send_error(400, "Private provider error")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()

            def emit(**event):
                self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
                self.wfile.flush()

            def message(phase, text):
                emit(type="response.output_item.done",
                     item={"type": "message", "role": "assistant", "phase": phase, "id": f"msg_{n}_{phase}",
                           "content": [{"type": "output_text", "text": text}]})

            with suppress(OSError):
                emit(type="response.created", response={"id": f"resp_{n}"})
                if n == 1:
                    progress.wait(25)
                    message("commentary", "LiveProgress123")
                    release.wait(25)
                    # A tool boundary delivers the steer within this same turn.
                    emit(type="response.output_item.done", item={"type": "function_call",
                         "name": "list_mcp_resources", "call_id": "call_1", "arguments": "{}"})
                else:
                    release.wait(25)
                    message("final_answer", "Findings789")
                emit(type="response.completed", response={"id": f"resp_{n}", "usage": {
                    "input_tokens": 100, "output_tokens": 50, "total_tokens": 150}})

    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        codex_config.parent.mkdir()
        codex_config.write_text(f"""
model_provider = "fixture"
notify = ["/usr/bin/touch", "{codex_config.parent}/notify-ran"]
[model_providers.fixture]
name = "fixture"
base_url = "http://127.0.0.1:{server.server_port}/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
""")
        with config.edit_config(cfg.instance_dir / "config.toml") as doc:
            doc["implementer"] = {"model": "gpt-6.3-astra", "reasoning_effort": "high", "service_tier": "default"}
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield requests, progress, release
        finally:
            progress.set()
            release.set()
            for row in rt.list_threads(core.store, cfg.name):
                if row["state"] == "open":
                    core.close_research_thread(CHIEF, row["thread_id"])
            server.shutdown()
            thread.join()
            assert not (codex_config.parent / "notify-ran").exists()


@contextmanager
def terminal(command):
    master, slave = pty.openpty()
    termios.tcsetwinsize(slave, (50, 150))
    proc = subprocess.Popen([*SM, *shlex.split(command)[1:]], stdin=slave, stdout=slave, stderr=slave,
                            env={**os.environ, "TERM": "xterm-256color"})
    transcript = bytearray()

    def expect(fragment):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                data = os.read(master, 65536)
                if b"\x1b[6n" in data:
                    os.write(master, b"\x1b[1;1R")
                transcript.extend(data)
                if fragment in re.sub(rb"\x1b\[[?<>]?[\d;]*[a-zA-Z]", b"", transcript):
                    return
            elif proc.poll() is not None:
                break
        pytest.fail(f"Did not see {fragment!r} in terminal, exit {proc.poll()}")

    try:
        yield expect, lambda text: os.write(master, text)
        # Keep draining the PTY while the TUI restores the terminal.
        for _ in range(3):
            os.write(master, b"\x04")
            deadline = time.monotonic() + 1.5
            while proc.poll() is None and time.monotonic() < deadline:
                if select.select([master], [], [], 0.05)[0]:
                    os.read(master, 65536)
            if proc.poll() is not None:
                break
        assert proc.returncode == 0
    finally:
        proc.kill()
        proc.wait()
        os.close(master)
        os.close(slave)


@CODEX
def test_cli_exit_and_live_terminal_steer_one_turn(instance, provider):
    cfg, core = instance
    requests, progress, release = provider
    assert cli.main(["config", "policy.research_thread_timeout_seconds", "6"]) == 0
    launch = subprocess.run([*SM, "research-thread", "open", TITLE, "--framing-file", "-"],
                            input=FRAMING.encode(), capture_output=True, check=True, timeout=20)
    command = launch.stdout.decode().strip()
    wait_for(lambda: requests)
    opened, = core.store.events(kinds=[rt.OPENED])
    thread = opened.subject
    assert command == rt.join_command(cfg.name, thread)
    assert opened.actor == "human:cli" and opened.payload["timeout_seconds"] == 6
    code = Path(opened.payload["checkout"])
    token = rt.read_connection(code.parent / rt.CONNECTION)["token"]
    assert token not in str(requests)
    texts = [c.get("text") for i in requests[0]["input"] if i.get("role") == "user" for c in i["content"]]
    assert texts[-1] == FRAMING
    assert rt.source_label(thread, TITLE) in texts[-2] and "promising next steps" in texts[-2]
    assert FRAMING not in str(launch.args) and "Include sources" not in str(core.store.events())
    assert "Include sources" not in (cfg.instance_dir / "commands.jsonl").read_text()
    assert not list((cfg.instance_dir / "runs").glob("*.log"))
    with terminal(command) as (expect, send):
        expect(b"esc to interrupt")
        with pytest.raises(HandleError, match="Exit any terminal join"):
            core.close_research_thread(CHIEF, thread)
        progress.set()
        expect(b"LiveProgress123")
        send(b"Steer456")
        time.sleep(0.3)
        send(b"\r")
        expect(b"submitted")
        # Stay joined past the unattended deadline, then let Codex read the steer.
        time.sleep(6)
        assert core.status(CHIEF)["research_threads"][0]["first_turn"] == "running"
        release.set()
        expect(b"Findings789")
        wait_for(lambda: core.store.events(kinds=[rt.FINISHED]))
    wait_for(lambda: not rt.owned(code.parent))
    assert len(requests) == 2 and "Steer456" in str(requests[1]["input"])
    with closing(codex_app.AppServer(rt.APP_SERVER, env={}, cwd=code)) as app:
        app.initialize(experimental=True)
        history = app.request("thread/read", {"threadId": thread, "includeTurns": True})["thread"]
    assert history["name"] == f"Research: {TITLE}"
    turn, = history["turns"]
    assert turn["status"] == "completed"
    assert [i["content"][0]["text"] for i in turn["items"] if i["type"] == "userMessage"] == [FRAMING, "Steer456"]
    with terminal(command) as (expect, _):
        expect(b"Findings789")
    assert len(requests) == 2
    assert cli.main(["verify"]) == 0


@CODEX
def test_chief_opens_and_catches_up_once(instance, provider, capsys):
    cfg, core = instance
    requests, progress, release = provider
    with serving(cfg, core):
        result = payload(call(cfg, "chief", "open_research_thread", {"title": TITLE, "framing": FRAMING}))
        assert result["first_turn"] == "running"
        assert result["join_command"] == rt.join_command(cfg.name, result["thread_id"])
        wait_for(lambda: requests)
        assert not core.store.events(kinds=[rt.FINISHED])
        opened, = core.store.events(kinds=[rt.OPENED])
        root = Path(opened.payload["checkout"]).parent
        connection = root / rt.CONNECTION
        connection.chmod(0o640)
        with pytest.raises(HandleError, match="invalid private"):
            with rt.join(cfg, core.store, opened.subject):
                pytest.fail("joined with exposed credentials")
        connection.chmod(0o600)
        assert cli.main(["research-thread", "list"]) == 0
        assert f"running  {TITLE}" in capsys.readouterr().out
        assert payload(call(cfg, "chief", "status"))["research_threads"][0]["first_turn"] == "running"
    progress.set()
    release.set()
    wait_for(lambda: core.store.events(kinds=[rt.FINISHED]))
    outcome, = core.store.events(kinds=[rt.FINISHED])
    assert outcome.payload == {"state": "finished", "reason": None}
    assert chief_events.wakes_chief(outcome.kind, outcome.payload)
    notice, = chief_events.notices(core.store, 0, core.store.max_seq())
    assert result["thread_id"] in notice and "finished" in notice
    for peek in (True, False):
        row, = core.status(CHIEF, peek=peek)["research_threads"]
        assert row["first_turn"] == "finished" and row["new_since_last_look"]
    assert not core.status(CHIEF)["research_threads"][0]["new_since_last_look"]
    assert "research_threads" not in core.status(Caller.for_role("research"))
    assert len(requests) == 2 and not core.store.events(kinds=["handin_received"])


@CODEX
@pytest.mark.parametrize("stop", ["timeout", "death", "close"])
def test_interrupted_worker(instance, provider, monkeypatch, stop):
    cfg, core = instance
    requests, _, _ = provider
    if stop == "timeout":
        assert cli.main(["config", "policy.research_thread_timeout_seconds", "2"]) == 0
    workers = []
    popen = subprocess.Popen

    def capture(args, **kwargs):
        proc = popen(args, **kwargs)
        if research_turn.__name__ in args:
            workers.append(proc)
        return proc

    monkeypatch.setattr(subprocess, "Popen", capture)
    result = core.open_research_thread(CHIEF, TITLE, FRAMING)
    thread = result["thread_id"]
    worker, = workers
    wait_for(lambda: requests)
    opened, = core.store.events(kinds=[rt.OPENED])
    root = Path(opened.payload["checkout"]).parent
    endpoint = research_turn._endpoint(root)
    key = rt.read_connection(root / rt.CONNECTION)["token"]
    assert rt.owned(root) and endpoint.is_socket()
    assert "Include sources" not in str(worker.args)
    if stop == "death":
        worker.kill()
    elif stop == "close":
        core.close_research_thread(CHIEF, thread)
        assert not root.exists() and not endpoint.exists()
        assert mcp_server.RoleTokenVerifier(cfg, core).caller(key, None) is None
    worker.wait(timeout=12)

    def group_gone():
        try:
            os.killpg(worker.pid, 0)
        except ProcessLookupError:
            return True
        return False

    wait_for(group_gone)
    assert not rt.owned(root)
    if stop == "death":
        assert core.status(CHIEF, peek=True)["research_threads"][0]["first_turn"] == "failed"
        assert not core.store.events(kinds=[rt.FINISHED])
        assert cli.main(["check-shaper"]) == 0
    row, = rt.list_threads(core.store, cfg.name)
    assert row["first_turn"] == "failed"
    assert row["reason"] == {"death": rt.LOST, "close": research_turn.CANCELLED, "timeout": research_turn.TIMEOUT}[stop]
    assert core.status(CHIEF)["research_threads"][0]["reason"] == row["reason"]
    notice, = chief_events.notices(core.store, 0, core.store.max_seq())
    assert row["reason"] in notice
    if stop != "close":
        with rt.join(cfg, core.store, thread) as (argv, _):
            assert "--no-daemon" in argv and argv[-1] == thread
    assert len(requests) == 1 and len(core.store.events(kinds=[rt.FINISHED])) == 1
    assert core.store.verify() == []


@CODEX
def test_model_error_then_continue_from_the_terminal(instance, provider):
    cfg, core = instance
    requests, progress, release = provider
    receipt = core.open_research_thread(CHIEF, TITLE, "FailThisTurn")
    wait_for(lambda: requests)
    progress.set()
    release.set()
    wait_for(lambda: core.store.events(kinds=[rt.FINISHED]))
    row, = rt.list_threads(core.store, cfg.name)
    assert row["first_turn"] == "failed" and row["reason"] in research_turn.FAILURE_REASONS
    assert "Private provider error" not in str(core.store.events())
    with terminal(receipt["join_command"]) as (expect, send):
        expect(b"FailThisTurn")
        assert len(requests) == 1
        send(b"TrySomethingElse")
        time.sleep(0.3)
        send(b"\r")
        expect(b"Findings789")
    assert len(requests) == 2 and "TrySomethingElse" in str(requests[1])
    assert len(core.store.events(kinds=[rt.FINISHED])) == 1
    assert rt.list_threads(core.store, cfg.name)[0]["first_turn"] == "failed"


@CODEX
def test_idle_waits_for_the_first_message(instance, provider):
    cfg, core = instance
    requests, progress, release = provider
    with serving(cfg, core):
        result = payload(call(cfg, "chief", "open_research_thread",
                              {"title": TITLE, "framing": FRAMING, "idle": True}))
    assert not requests and result["first_turn"] == "idle"
    progress.set()
    release.set()
    with terminal(result["join_command"]) as (expect, send):
        expect(b"GPT-6.3")
        assert not requests
        send(b"GoAhead123")
        time.sleep(0.3)
        send(b"\r")
        expect(b"Findings789")
    assert "GoAhead123" in str(requests[0])
    assert any(c.get("text") == FRAMING for i in requests[0]["input"] if i.get("role") == "user" for c in i["content"])
    assert not core.store.events(kinds=[rt.FINISHED])


@CODEX
def test_terminal_disconnect_leaves_turn_with_owner(instance, provider):
    cfg, core = instance
    requests, progress, release = provider
    result = core.open_research_thread(CHIEF, TITLE, FRAMING)
    with terminal(result["join_command"]) as (expect, _):
        expect(b"esc to interrupt")
        progress.set()
        expect(b"LiveProgress123")
    assert len(requests) == 1
    assert rt.list_threads(core.store, cfg.name)[0]["first_turn"] == "running"
    with terminal(result["join_command"]) as (expect, _):
        expect(b"esc to interrupt")
        release.set()
        expect(b"Findings789")
    outcome, = core.store.events(kinds=[rt.FINISHED])
    assert outcome.payload["state"] == "finished"
    assert len(requests) == 2
