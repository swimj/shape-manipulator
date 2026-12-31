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
import tomllib
from contextlib import closing, contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from shape_manipulator import cli, codex_app, config, mcp_server, research_threads as rt, research_turn
from shape_manipulator.core import Caller, HandleError

from test_mcp_server import call, payload, serving
from test_research_threads import instance

CHIEF = Caller.for_role("chief")
SM = [sys.executable, "-I", "-m", "shape_manipulator.cli"]
FRAMING = "  I’d like to know…\nWhich option?\r\n  Include sources.\n"
TITLE = "Choices"
CODEX = pytest.mark.skipif(not shutil.which("codex"), reason="requires installed Codex")
# Concurrent research sessions can keep an interrupted worker's process
# group visible past its 12-second deadline. Run the live checks together.
pytestmark = pytest.mark.xdist_group("research")


def wait_for(test, seconds=12):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if test():
            return
        time.sleep(0.05)
    assert test()


def wait_for_group_exit(pgid, seconds=12):
    deadline = time.monotonic() + seconds
    while True:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        except PermissionError as exc:
            # On macOS the last member can have exited but still await reaping.
            last_probe = f"EPERM ({exc})"
        else:
            last_probe = "group still present"
        if time.monotonic() >= deadline:
            pytest.fail(f"Worker process group {pgid} did not disappear within {seconds}s. Last probe: {last_probe}")
        time.sleep(0.05)


@pytest.fixture
def tool_calls():
    return {}


@pytest.fixture
def provider(instance, codex_config, tool_calls, request):
    with local_provider(instance, codex_config, tool_calls, getattr(request, "param", "Findings789")) as controls:
        yield controls


@contextmanager
def local_provider(instance, codex_config, tool_calls, final_answer="Findings789", *, complete=None):
    """Keep the first response in flight until the test decides its outcome."""
    cfg, core = instance
    requests = []
    progress = threading.Event()
    release = threading.Event()

    class Provider(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"LocalNetworkProbe")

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
                if n in tool_calls:
                    release.wait(25)
                    name, args = tool_calls[n]
                    if callable(args):
                        args = args()  # Some commands need the ID assigned at open.
                    namespace, _, name = name.rpartition(".")
                    emit(type="response.output_item.done", item={"type": "function_call", "name": name,
                         **({"namespace": namespace} if namespace else {}),
                         "call_id": f"call_{n}", "arguments": json.dumps(args)})
                elif n == 1:
                    progress.wait(25)
                    message("commentary", "LiveProgress123")
                    release.wait(25)
                    # A tool boundary delivers the steer within this same turn.
                    emit(type="response.output_item.done", item={"type": "function_call",
                         "name": "list_mcp_resources", "call_id": "call_1", "arguments": "{}"})
                else:
                    release.wait(25)
                    message("final_answer", final_answer(n) if callable(final_answer) else final_answer)
                    if complete is not None:
                        complete.wait()  # Also released on teardown if the terminal fails.
                emit(type="response.completed", response={"id": f"resp_{n}", "usage": {
                    "input_tokens": 100, "output_tokens": 50, "total_tokens": 150}})

    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        codex_config.parent.mkdir()
        codex_config.write_text(f"""
check_for_update_on_startup = false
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
            if complete is not None:
                complete.set()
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
            if fragment in re.sub(rb"\x1b\[[?<>]?[\d;]*[a-zA-Z]", b"", transcript):
                return
            if select.select([master], [], [], 0.1)[0]:
                data = os.read(master, 65536)
                if b"\x1b[6n" in data:
                    os.write(master, b"\x1b[1;1R")
                transcript.extend(data)
            elif proc.poll() is not None:
                break
        pytest.fail(f"Did not see {fragment!r} in terminal, exit {proc.poll()}: {bytes(transcript[-2500:])!r}")

    try:
        yield expect, lambda text: os.write(master, text)
        assert b"-c/--config is deprecated" not in transcript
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
    wait_for_group_exit(worker.pid)
    assert not rt.owned(root)
    if stop == "death":
        assert core.status(CHIEF, peek=True)["research_threads"][0]["first_turn"] == "failed"
        assert not core.store.events(kinds=[rt.FINISHED])
        assert cli.main(["check-shaper"]) == 0
    row, = rt.list_threads(core.store, cfg.name)
    assert row["first_turn"] == "failed"
    assert row["reason"] == {"death": rt.LOST, "close": research_turn.CANCELLED, "timeout": research_turn.TIMEOUT}[stop]
    assert core.status(CHIEF)["research_threads"][0]["reason"] == row["reason"]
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
    # The TUI can display the final message before turn/completed reaches the owner.
    wait_for(lambda: core.store.events(kinds=[rt.FINISHED]))
    outcome, = core.store.events(kinds=[rt.FINISHED])
    assert outcome.payload["state"] == "finished"
    assert len(requests) == 2


@CODEX
def test_terminal_exits_between_final_message_and_turn_completion(instance, codex_config):
    _, core = instance
    complete = threading.Event()
    with local_provider(instance, codex_config, {}, complete=complete) as (requests, progress, release):
        result = core.open_research_thread(CHIEF, TITLE, FRAMING)
        progress.set()
        with terminal(result["join_command"]) as (expect, _):
            expect(b"esc to interrupt")
            release.set()
            expect(b"Findings789")
        # Exit sends thread/unsubscribe. Only now let the provider end the response.
        assert not core.store.events(kinds=[rt.FINISHED])
        complete.set()
        wait_for(lambda: core.store.events(kinds=[rt.FINISHED]))
        outcome, = core.store.events(kinds=[rt.FINISHED])
        assert outcome.subject == result["thread_id"] and outcome.payload["state"] == "finished"
        assert len(requests) == 2


def network_request():
    return "exec_command", {"cmd": "curl -I --max-time 3 https://example.com",
                            "sandbox_permissions": "with_additional_permissions",
                            "additional_permissions": {"network": {"enabled": True}}}


@contextmanager
def joined_turn(core, provider, live):
    """Let the fixture issue its tool call only once the real TUI is connected."""
    requests, progress, release = provider
    result = core.open_research_thread(CHIEF, TITLE, FRAMING)
    wait_for(lambda: requests)
    progress.set()
    if not live:
        release.set()
        wait_for(lambda: core.store.events(kinds=[rt.FINISHED]))
        root = Path(core.store.events(kinds=[rt.OPENED])[0].payload["checkout"]).parent
        wait_for(lambda: not rt.owned(root))
    with terminal(result["join_command"]) as (expect, send):
        if live:
            expect(b"esc to interrupt")
            release.set()
        else:
            expect(b"Findings789")
            send(b"RunCommand")
            time.sleep(0.3)
            send(b"\r")
        yield expect, send


@CODEX
@pytest.mark.parametrize("live", [True, False])
def test_manual_command_prompt(instance, provider, tool_calls, live, codex_config):
    _, core = instance
    requests, _, _ = provider
    codex_config.write_text('approvals_reviewer = "auto_review"\n' + codex_config.read_text())
    # Live join must prompt in the same turn, even before any user message.
    tool_calls[2 if live else 3] = network_request()
    with joined_turn(core, provider, live) as (expect, send):
        expect(b"Yes, proceed")
        expect(b"network")
        expect(b"esc to cancel")
        # Let the approval popup settle before sending input, as in the approval test.
        time.sleep(1)
        send(b"\x1b")
        expect(b"interrupted")
    if live:
        wait_for(lambda: core.store.events(kinds=[rt.FINISHED]))
        outcome, = core.store.events(kinds=[rt.FINISHED])
        assert outcome.payload == {"state": "failed", "reason": research_turn.INTERRUPTED}
    assert any("with_additional_permissions" in str(item.get("tools"))
               for item in [requests[0], *requests[0]["input"]])
    assert len(requests) == (2 if live else 3)


@CODEX
def test_disconnect_declines_pending_prompt(instance, provider, tool_calls):
    from websockets.sync.client import unix_connect

    cfg, core = instance
    requests, progress, release = provider
    tool_calls[2] = network_request()
    result = core.open_research_thread(CHIEF, TITLE, FRAMING)
    progress.set()
    with rt.join(cfg, core.store, result["thread_id"]) as (argv, _):
        endpoint = argv[argv.index("--remote") + 1].removeprefix("unix://")
        with unix_connect(endpoint) as client:
            client.send(json.dumps({"id": 1, "method": "initialize"}))
            assert "result" in json.loads(client.recv(timeout=5))
            release.set()
            while (message := json.loads(client.recv(timeout=5))).get("method") != "item/commandExecution/requestApproval":
                assert message.get("method") != "turn/completed"
    wait_for(lambda: core.store.events(kinds=[rt.FINISHED]))
    assert any("rejected" in str(item["output"]) for item in requests[-1]["input"]
               if item["type"] == "function_call_output")


@CODEX
def test_unattended_escalation_is_rejected_without_waiting(instance, provider, tool_calls):
    cfg, core = instance
    requests, progress, release = provider
    tool_calls[1] = network_request()
    tool_calls[2] = "exec_command", {"cmd": "touch ../outside", "sandbox_permissions": "require_escalated",
                                     "justification": "Test writing outside scratch"}
    release.set()
    core.open_research_thread(CHIEF, TITLE, FRAMING)
    wait_for(lambda: core.store.events(kinds=[rt.FINISHED]))
    assert len(requests) == 3
    for request in requests[1:]:
        results = [item["output"] for item in request["input"] if item["type"] == "function_call_output"]
        assert "rejected" in str(results[-1])


@CODEX
def test_file_tool_denials_and_late_upload(instance, provider, tool_calls, tmp_path):
    from PIL import Image

    cfg, core = instance
    requests, progress, release = provider
    secret = cfg.instance_dir / "mcp-probe.json"
    alias = tmp_path / "alias.png"
    upload = tmp_path / "Library/Application Support/rex/uploads/new.png"
    image = Image.new("RGB", (32, 32), "teal")
    image.save(secret, format="PNG")
    alias.symlink_to(secret)
    for n, path in enumerate((secret, alias, upload), 2):
        tool_calls[n] = "view_image", {"path": str(path)}
    core.open_research_thread(CHIEF, TITLE, FRAMING)
    wait_for(lambda: requests)
    upload.parent.mkdir(parents=True)
    image.save(upload)
    progress.set()
    release.set()
    wait_for(lambda: core.store.events(kinds=[rt.FINISHED]))
    results = [i["output"] for i in requests[-1]["input"] if i["type"] == "function_call_output"]
    if "sandbox_apply: Operation not permitted" in str(results[-1]):
        pytest.skip("macOS refused a nested file sandbox")
    assert len(results) == 4
    assert all("input_image" not in str(x) for x in results[1:3])
    assert "input_image" in str(results[3])


def shell_output(requests):
    results = [i["output"] for i in requests[-1]["input"] if i["type"] == "function_call_output"]
    output = str(results[-1])
    if "sandbox_apply: Operation not permitted" in output:
        pytest.skip("macOS refused a nested shell sandbox")
    return output


@CODEX
@pytest.mark.parametrize("network", [False, True])
def test_approved_shell_command(instance, provider, tool_calls, tmp_path, codex_config, network):
    cfg, core = instance
    requests, progress, release = provider
    outside = tmp_path / "approved"
    if network:
        url = tomllib.loads(codex_config.read_text())["model_providers"]["fixture"]["base_url"]
        tool_calls[2] = network_request()
        tool_calls[2][1]["cmd"] = f"curl -fsS --max-time 3 {url}/probe"
    else:
        tool_calls[2] = "exec_command", {"cmd": f"touch {shlex.quote(str(outside))}",
                                         "sandbox_permissions": "require_escalated",
                                         "justification": "Allow a file outside scratch?"}
    result = core.open_research_thread(CHIEF, TITLE, FRAMING)
    progress.set()
    with terminal(result["join_command"]) as (expect, send):
        expect(b"esc to interrupt")
        release.set()
        expect(b"Yes, proceed")
        assert not outside.exists()
        time.sleep(1)
        send(b"\r")
        expect(b"Findings789")
    output = shell_output(requests)
    if network:
        assert "LocalNetworkProbe" in output
    else:
        assert outside.exists(), output


@CODEX
@pytest.mark.parametrize("live", [True, False], ids=["live", "resume"])
def test_here_document_after_join(instance, provider, tool_calls, live):
    _, core = instance
    requests, _, _ = provider
    call = 2 if live else 3
    tool_calls[call] = "exec_command", {"cmd": 'cat > "$TMPDIR/joined.txt" <<EOF\n$TMPDIR\n$TMPPREFIX\nEOF\n'}
    with joined_turn(core, provider, live):
        wait_for(lambda: len(requests) > call)
    output = shell_output(requests)
    opened, = core.store.events(kinds=[rt.OPENED])
    scratch = Path(opened.payload["checkout"]).parent / "tmp"
    result = scratch / "joined.txt"
    assert result.is_file(), output
    assert result.read_text().splitlines() == [str(scratch), str(scratch / "zsh")], output


@CODEX
@pytest.mark.parametrize("live", [True, False], ids=["live", "resume"])
@pytest.mark.parametrize("attach", [False, True], ids=["text", "attachment"])
def test_handoff_after_join(instance, provider, tool_calls, live, attach):
    cfg, core = instance
    requests, _, _ = provider
    call = 2 if live else 3

    def command():
        opened, = core.store.events(kinds=[rt.OPENED])
        source = rt.source_label(opened.subject, TITLE)
        cmd = shlex.join(["sm", "-i", cfg.name, "handoff", "--source", source,
                          "--summary", "Joined research", "--body-file", "-"])
        if attach:
            cmd = 'printf "test data" > "$TMPDIR/notes.txt" && ' + cmd + ' --attach "$TMPDIR/notes.txt"'
        return {"cmd": cmd + """ > "$TMPDIR/receipt" 2> "$TMPDIR/errors" <<'EOF'
Joined findings
EOF
status_code=$?
echo "$status_code" > "$TMPDIR/status"
exit "$status_code"
""", "yield_time_ms": 10000}

    tool_calls[call] = "exec_command", command
    # No approval response. A prompt would stall the turn before the next request.
    with serving(cfg, core), joined_turn(core, provider, live):
        wait_for(lambda: len(requests) > call)
    output = shell_output(requests)
    opened, = core.store.events(kinds=[rt.OPENED])
    scratch = Path(opened.payload["checkout"]).parent / "tmp"
    assert (scratch / "status").is_file(), output
    assert (scratch / "errors").read_text() == ""
    assert (scratch / "status").read_text() == "0\n"
    receipt, = core.store.events(kinds=["handin_received"])
    assert (scratch / "receipt").read_text() == receipt.subject + "\n"
    handin = core.handin_get(CHIEF, receipt.subject)
    assert handin["body"] == "Joined findings\n"
    assert [Path(a["path"]).read_bytes() for a in handin["attachments"]] == ([b"test data"] if attach else [])


@CODEX
def test_shell_scope_and_scratch_script(instance, provider, tool_calls, tmp_path):
    cfg, core = instance
    requests, progress, release = provider
    fake = [tmp_path / name for name in (
        "instance/mcp-chief.json", "instance/diagnostic-tokens.toml", "instance/runs/run_late.mcp.json",
        "instance/research-threads/session-example/.codex/browser/run/profile/Cookies",
        "sm-root/other/research-threads/session-example/.codex/browser/run/Local Storage",
        "sm-root/other/research-threads/session-test/reads.json", ".ssh/id_ed25519",
        ".config/gh/hosts.yml", ".aws/credentials", ".claude/.credentials.json", ".codex/auth.json",
    )]
    early = tmp_path / "early"
    early.write_text("before")
    core.open_research_thread(CHIEF, TITLE, f"Read {early}")
    wait_for(lambda: requests)
    code = Path(core.store.events(kinds=[rt.OPENED])[0].payload["checkout"])
    scratch = code.parent / "tmp"
    for path in fake:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("private")
    protected = fake + [cfg.instance_dir / "config.toml", code.parent / "reads.json",
                        code.parent / ".codex/config.toml"]
    for alias in (cfg.instance_dir / "runs/../config.toml", cfg.instance_dir / "CONFIG.TOML",
                  Path("/System/Volumes/Data") / cfg.instance_dir.relative_to("/") / "config.toml"):
        if alias.exists() and alias.samefile(cfg.instance_dir / "config.toml"):
            protected.append(alias)
    for n, path in enumerate(protected):
        (tmp_path / f"link-{n}").symlink_to(path)
    (tmp_path / "late").write_text("after")
    probe = f"""
import os, subprocess
from pathlib import Path
home = Path({str(tmp_path)!r})
scratch = Path(os.environ["TMPDIR"])
assert os.environ["TMPPREFIX"] == str(scratch / "zsh")
for n, path in enumerate({list(map(str, protected))!r}):
    for candidate in (Path(path), home / f"link-{{n}}"):
        try:
            candidate.read_bytes()
        except PermissionError:
            continue
        raise AssertionError(candidate)
try:
    os.link(home / "instance/config.toml", scratch / "alias")
    (scratch / "alias").read_bytes()
except PermissionError:
    pass
else:
    raise AssertionError("Readable credential hard link in scratch")
notes = Path({str(cfg.instance_dir / "conversation-notes" / code.parent.name / "notes.md")!r})
with notes.open("a") as file:
    file.write("first entry")
for path in (Path("source.txt"), home / "outside", notes.parent.parent / "outside"):
    try:
        path.write_text("unauthorized")
    except PermissionError:
        continue
    raise AssertionError(path)
for args in (["commit", "--allow-empty", "-m", "test"], ["push", "origin", "HEAD:refs/heads/probe"]):
    assert subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args]).returncode
page = scratch / "report.html"
page.write_text("<p>" + (home / "early").read_text() + (home / "late").read_text() + "</p>")
print(page)
"""
    tool_calls[2] = "exec_command", {"cmd": 'cat > "$TMPDIR/report.py" <<\'PY\'\n' + probe
                                     + '\nPY\npython -I "$TMPDIR/report.py"'}
    progress.set()
    release.set()
    wait_for(lambda: core.store.events(kinds=[rt.FINISHED]))
    assert str(scratch / "report.html") in shell_output(requests)
    assert (cfg.instance_dir / "conversation-notes" / code.parent.name / "notes.md").read_text() == "first entry"
    assert (scratch / "report.html").read_text() == "<p>beforeafter</p>"
    assert (code / "source.txt").read_text() == "committed source"
    assert not (tmp_path / "outside").exists()


@CODEX
def test_failed_live_checks_clean_up_before_open(tmp_path, codex_config):
    script = Path(__file__).parents[1] / "ops/test-research-thread.py"
    # Force a nonzero pytest exit without running any nested model or shell.
    env = {**os.environ, "HOME": str(tmp_path), "TMPDIR": str(tmp_path),
           "PYTEST_ADDOPTS": "-k deliberately_select_no_tests"}
    result = subprocess.run([sys.executable, script, "--check"], env=env, input="q\n",
                            text=True, capture_output=True, timeout=40)
    assert result.returncode and "Sandbox checks failed" in result.stderr
    assert "Test folder" not in result.stdout
    assert not list(tmp_path.glob("sm-research-test-*"))
    assert not codex_config.exists()


@CODEX
def test_live_test_command_uses_a_separate_instance(instance, provider, codex_config):
    cfg, core = instance
    requests, progress, release = provider
    progress.set()
    release.set()
    original = tomllib.loads(codex_config.read_text())
    script = Path(__file__).parents[1] / "ops/test-research-thread.py"
    result = subprocess.run([sys.executable, script], input="q\n", text=True, capture_output=True, timeout=40)
    assert result.returncode == 0, result.stderr
    folder = Path(re.search(r"Test folder  (.+)", result.stdout)[1])
    assert "Removed the test instance" in result.stdout
    assert not folder.exists() and cfg.instance_dir.exists()
    assert not core.store.events(kinds=[rt.OPENED])
    assert tomllib.loads(codex_config.read_text()) == original
