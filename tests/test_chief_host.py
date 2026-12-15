"""Exercise the installed Python SDK against a local Claude protocol fixture."""

import asyncio
import json
import os
import select
import shlex
import signal
import socket
import stat
import subprocess
import sys
import time
from contextlib import ExitStack, chdir
from tempfile import TemporaryFile
from uuid import uuid4

import pytest

from shape_manipulator import chief_attach, chief_host, chief_launch, chief_session, cli, config, launchd
from shape_manipulator.core import Caller


@pytest.fixture
def instance(tmp_path, monkeypatch):
    home = tmp_path / "demo"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SM_HOME", str(home))
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    cfg, _ = config.init(home / "config.toml", project_name="demo")
    return cfg, home


@pytest.mark.parametrize("shell", [True, False])
def test_shared_launch(instance, shell):
    cfg, home = instance
    session = chief_launch.Session.select(home, resume=str(uuid4()))
    (home.parent / "claude").touch(mode=0o755)
    cwd, argv, mcp = cli.chief_command(cfg, home, shell, session=session)
    sdk = chief_host.options(cli.chief_launch_config(cfg, home, shell, session=session), None)

    def flag(key):
        return argv[argv.index("--" + key) + 1]

    assert sdk.cwd == cwd and sdk.mcp_servers == mcp
    assert sdk.strict_mcp_config and "--strict-mcp-config" in argv
    assert sdk.setting_sources == [] and flag("setting-sources") == ""
    assert sdk.resume == flag("resume") and sdk.session_id is None
    assert sdk.system_prompt == {"type": "preset", "preset": "claude_code",
                                 "append": flag("append-system-prompt"), "snapshot": False}
    assert sdk.model == flag("model") and sdk.effort == flag("effort")
    for name in ("agent", "agents", "dangerously-load-development-channels"):
        assert sdk.extra_args[name] == flag(name)
    assert sdk.tools == flag("tools").split(",")
    assert sdk.allowed_tools == argv[argv.index("--allowedTools") + 1:argv.index("--model")]
    assert sdk.settings == flag("settings")
    settings = json.loads(sdk.settings)
    assert ("sandbox" in settings) == shell
    guard = next(h["hooks"][0]["command"] for h in settings["hooks"]["PreToolUse"] if "Read" in h["matcher"])
    cwd.mkdir(exist_ok=True)
    mcp.touch()
    for path in (home / "config.toml", mcp):
        event = {"tool_name": "Read", "agent_type": "chief", "tool_input": {"file_path": str(path)}, "cwd": str(cwd)}
        result = subprocess.run(shlex.split(guard), input=json.dumps(event), capture_output=True, text=True)
        assert result.returncode == 2 and "Role credentials are private" in result.stderr


@pytest.fixture
def binary(instance, monkeypatch):
    cfg, home = instance
    binary = home.parent / ".local/bin/claude"
    binary.parent.mkdir(parents=True)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.setenv(key, "synthetic-secret")
    binary.write_text(f"#!{sys.executable}\n" + r'''
import json, os, sys, time
from pathlib import Path

def send(**frame):
    print(json.dumps(frame), flush=True)

if any(k in os.environ for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN")):
    Path(__file__).with_name("leaked").touch()
    sys.exit(8)
if "--version" in sys.argv:
    print("2.1.347 (Claude Code)")
    sys.exit()
if "agents" in sys.argv:
    print("[]")
    sys.exit()

if "--resume" in sys.argv and "--output-format" not in sys.argv:
    print("terminal resumed")
    sys.exit()
sid = next(a.split("=",1)[1] for a in sys.argv if a.startswith(("--session-id=", "--resume=")))
account = {"apiProvider": "firstParty", "subscriptionType": "Claude Pro", "email": "private@example.org"}
account.update(json.loads(os.environ.get("TEST_ACCOUNT", "{}")))
for line in sys.stdin:
    frame = json.loads(line)
    if frame["type"] == "control_request":
        send(type="control_response", response={"subtype":"success", "request_id":frame["request_id"],
             "response":{"account":account}})
    elif frame["type"] == "user":
        send(type="system", subtype="init", session_id=sid, apiKeySource=os.environ.get("TEST_SOURCE", "none"))
        text = frame["message"]["content"]
        if text == "wait":
            for _ in range(1000):
                if Path(__file__).with_name("go").exists():
                    break
                time.sleep(.01)
        if text == "exit":
            sys.exit()
        if text.startswith("overflow"):
            for _ in range(2050):
                send(type="stream_event", uuid="event", session_id=sid,
                     event={"type":"content_block_delta","delta":{"type":"text_delta","text":"word "}})
        send(type="stream_event", uuid="event", session_id=sid,
             event={"type":"content_block_delta","delta":{"type":"text_delta","text":"checking."}})
        send(type="assistant", message={"model":"opus","content":[{"type":"text","text":"checking."}]})
        send(type="control_request", request_id="p", request={"subtype":"can_use_tool",
             "tool_name":"Bash","input":{"command":"date","private":"never on wire"},
             "tool_use_id":"t","decision_reason":"date needs approval"})
    elif frame["type"] == "control_response":
        answer = frame["response"]["response"]
        Path(__file__).with_name("answer").write_text(answer["behavior"])
        if answer["behavior"] == "allow":
            assert answer["updatedInput"]["private"] == "never on wire"
        send(type="assistant",message={"model":"opus","content":[{"type":"text","text":answer["behavior"] + "."}]})
        send(type="result", subtype="success", is_error=False, duration_ms=1, duration_api_ms=1,
             num_turns=1, session_id=sid)
''')
    binary.chmod(0o755)
    return binary


def test_sdk_child_environment_and_conversation(instance, binary):
    cfg, home = instance
    with subprocess.Popen([sys.executable, "-m", "shape_manipulator.cli", "chief-host", "--allow-bash"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0) as proc:
        def read(kind=None):
            assert select.select([proc.stdout], [], [], 10)[0], kind
            line = proc.stdout.readline()
            assert b"private" not in line and b"never on wire" not in line and b"synthetic-secret" not in line
            frame = json.loads(line)
            assert kind is None or frame["type"] == kind, frame
            return frame

        def send(**frame):
            proc.stdin.write(json.dumps(frame).encode() + b"\n")

        try:
            sid = read("ready")["session"]
            assert cli._core(cfg).chief_launch(Caller.for_role("chief"))["session_id"] == sid
            # Even an empty claude agents listing cannot admit a second writer.
            terminal_env = dict(os.environ, PATH=str(binary.parent))
            for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN"):
                del terminal_env[key]
            denied = subprocess.run([sys.executable, "-m", "shape_manipulator.cli", "chief", "--resume", sid],
                                    capture_output=True, env=terminal_env)
            assert denied.returncode == 1 and b"already running" in denied.stderr
            for allow in (False, True):
                send(type="message", text="fixture")
                read("init")
                # The SDK schedules its permission callback separately from event delivery.
                events = {frame["type"]: frame for frame in (read(), read())}
                assert events["text"]["text"] == "checking."
                question = events["permission"]
                assert question["reason"] == "date needs approval" and question["text"] == "date"
                send(type="permission", id=question["id"], allow=allow)
                read("resolved")
                assert read("text")["text"] == ("allow." if allow else "deny.")
                read("end")
            proc.stdin.close()
            assert proc.wait(timeout=10) == 0
            log = proc.stderr.read()
            assert b"Removed ANTHROPIC_API_KEY" in log and b"synthetic-secret" not in log
            assert not binary.with_name("leaked").exists()
        finally:
            if proc.poll() is None:
                proc.kill()


@pytest.mark.parametrize("account", [{"subscriptionType": None}, {"apiProvider": "other"},
                                     {"apiKeySource": "apiKeyHelper"}])
def test_no_unverified_billing(binary, monkeypatch, account):
    monkeypatch.setenv("TEST_ACCOUNT", json.dumps(account))
    result = subprocess.run([sys.executable, "-m", "shape_manipulator.cli", "chief-host"], input=b"",
                            capture_output=True, timeout=10)
    assert result.returncode == 1
    assert "subscription" in json.loads(result.stdout)["text"]


def test_unexpected_init_source_stops_stream(binary, monkeypatch):
    monkeypatch.setenv("TEST_SOURCE", "apiKeyHelper")
    with subprocess.Popen([sys.executable, "-m", "shape_manipulator.cli", "chief-host"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        proc.stdin.write(b'{"type":"message","text":"fixture"}\n')
        proc.stdin.flush()
        try:
            assert proc.wait(timeout=10) == 1
            events = [json.loads(line) for line in proc.stdout]
            assert [event["type"] for event in events] == ["ready", "error"]
        finally:
            if proc.poll() is None:
                proc.kill()


@pytest.mark.parametrize("token", ["role-secret", "sk-test_0123456789abcdef", "github_pat_0123456789abcdef"])
def test_split_token_never_sent(capsys, token):
    chat = chief_host.Conversation(["role-secret"])
    chat.text("reply ")
    for char in token:
        chat.text(char)
    chat.text("", flush=True)
    assert "".join(json.loads(line)["text"] for line in capsys.readouterr().out.splitlines()) == "reply [redacted]"


HOST = [sys.executable, "-m", "shape_manipulator.cli", "chief-host"]


def wait_for(predicate):
    deadline = time.monotonic() + 10
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(.02)


def status():
    return json.loads(subprocess.check_output([*HOST, "--status"], timeout=8))


class Client:
    def __init__(self, proc):
        self.proc = proc
        self.stream = self.read("attached")["stream"]

    def send(self, kind, **fields):
        self.proc.stdin.write(chief_attach.encode({"type": kind, **fields}))

    def read(self, kind=None):
        assert select.select([self.proc.stdout], [], [], 10)[0], kind
        line = self.proc.stdout.readline()
        assert line and b"private" not in line and b"never on wire" not in line and b"synthetic-secret" not in line
        event = json.loads(line)
        assert kind is None or event["type"] == kind, event
        return event

    def through(self, kind):
        events = []
        while True:
            events.append(self.read())
            if events[-1]["type"] == kind:
                return events


@pytest.fixture
def detached(instance, binary):
    cfg, home = instance
    with ExitStack() as stack:
        def spawn(*options):
            proc = stack.enter_context(subprocess.Popen(
                [*HOST, *options], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0))
            stack.callback(lambda: proc.kill() if proc.poll() is None else None)
            return proc

        def start(*options):
            host = spawn("--serve")
            wait_for(lambda: (home / chief_attach.SOCKET).is_socket() or host.poll() is not None)
            assert host.poll() is None, host.communicate()
            client = Client(spawn("--attach", *options))
            client.read("caught_up")
            return host, client

        yield start, spawn
    assert not binary.with_name("leaked").exists()


@pytest.mark.parametrize("allow", [True, False])
def test_killed_relay_replay_permissions_and_takeover(detached, binary, allow):
    start, spawn = detached
    host, first = start()
    ready = first.read("ready")
    assert ready["seq"] == 1
    first.send("message", text="wait")
    assert first.read("user")["text"] == "wait"
    cursor = first.read("init")["seq"]
    first.proc.kill()
    first.proc.wait(timeout=5)
    wait_for(lambda: not status()["attached"])
    assert status()["busy"]
    binary.with_name("go").touch()
    wait_for(lambda: status()["pending"] == 1)

    second = Client(spawn("--reattach", "--stream", first.stream, "--after", str(cursor)))
    missed = second.through("caught_up")
    assert [e["seq"] for e in missed[:-1]] == [cursor + 1, cursor + 2]
    assert missed[-1]["through"] == cursor + 2 and missed[-1]["busy"] and missed[-1]["ready"]
    assert {e["type"] for e in missed[:-1]} == {"permission", "text"}
    question = next(e for e in missed if e["type"] == "permission")
    assert status()["session"] == ready["session"]
    third = Client(spawn("--reattach", "--after", str(cursor + 2)))
    assert third.read("permission")["id"] == question["id"]
    assert third.read("caught_up")["through"] == cursor + 2
    second.read("taken_over")
    assert second.proc.wait(timeout=5) == 0
    third.send("permission", id=question["id"], allow=allow)
    assert third.read("resolved")["seq"] == cursor + 3
    assert third.read("text")["text"] == ("allow." if allow else "deny.")
    third.read("end")
    third.send("stop")
    third.read("ended")
    assert host.wait(timeout=10) == 0


def test_detached_stop_denies_and_unlocks(detached, instance, binary):
    _, home = instance
    start, _ = detached
    host, attached = start()
    sid = attached.read("ready")["session"]
    attached.send("message", text="fixture")
    attached.through("permission")
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_OAUTH_TOKEN" and not k.startswith("ANTHROPIC_")}
    env["PATH"] = str(binary.parent)
    command = [sys.executable, "-m", "shape_manipulator.cli", "chief", "--resume", sid]
    refused = subprocess.run(command, env=env, capture_output=True, timeout=10)
    assert refused.returncode == 1 and b"already running" in refused.stderr
    attached.send("stop")
    assert attached.through("ended")[-1]["text"] == "Chief stopped."
    assert host.wait(timeout=10) == 0
    assert binary.with_name("answer").read_text() == "deny"
    assert not (home / chief_attach.SOCKET).exists()
    assert status()["running"] is False
    assert b"terminal resumed" in subprocess.check_output(command, env=env, timeout=10)


@pytest.mark.parametrize("pending", [True, False])
def test_detached_timeout(detached, binary, pending):
    assert cli.main(["config", "policy.chief_idle_seconds", "0"]) == 1
    assert config.load().policy["chief_idle_seconds"] == 43200
    assert cli.main(["config", "policy.chief_idle_seconds", "1"]) == 0
    start, _ = detached
    host, attached = start()
    attached.read("ready")
    if pending:
        attached.send("message", text="wait")
        attached.through("init")
    attached.proc.send_signal(signal.SIGHUP)
    attached.proc.wait(timeout=5)
    if pending:
        time.sleep(1.1)
        assert host.poll() is None  # A running turn has no detached deadline.
        binary.with_name("go").touch()
    assert host.wait(timeout=10) == 0
    last = status()
    assert not last["running"] and "timed out" in last["text"]
    if pending:
        assert "denied" in last["text"] and binary.with_name("answer").read_text() == "deny"


def test_reset_transcript_and_pending(detached, instance):
    cfg, _ = instance
    start, spawn = detached
    host, client = start()
    client.read("ready")
    client.send("message", text="overflow " + cfg.tokens["chief"] + " sk-test_0123456789abcdef")
    echo = client.read("user")
    assert echo["text"] == "overflow [redacted] [redacted]"
    client.proc.stdin.close()
    client.proc.wait(timeout=5)
    wait_for(lambda: status()["pending"] == 1)
    reconnect = Client(spawn("--reattach", "--after", "1"))
    reconnect.read("reset")
    events = reconnect.through("caught_up")
    assert events[0]["type"] == "ready" and events[1]["text"] == echo["text"]
    assert "".join(e["text"] for e in events if e["type"] == "text") == "word " * 2050 + "checking."
    assert sum(e["type"] == "permission" for e in events) == 1
    assert events[-1]["through"] > 2048 and events[-1]["busy"]
    reconnect.send("stop")
    assert host.wait(timeout=10) == 0


def test_private_socket_rejects_bad_frames(detached, instance):
    _, home = instance
    start, spawn = detached
    host, client = start()
    client.read("ready")
    assert stat.S_IMODE((home / chief_attach.SOCKET).stat().st_mode) == 0o600
    for bad in (b'{"type":"stop"}\n', b'{"type":"attach","after":true}\n',
                b'{"type":"status","type":"status"}\n', b'bad\n', b'\xff\n'):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(5)
            with chdir(home):
                sock.connect(chief_attach.SOCKET)
            sock.sendall(bad)
            assert not sock.recv(1)
    assert status()["attached"]
    client.send("stop", path="/tmp/bad")
    assert client.proc.wait(timeout=5) == 0
    assert status()["running"] and not status()["attached"]
    takeover = Client(spawn("--reattach"))
    takeover.through("caught_up")
    takeover.send("message", text="exit")
    assert "disconnected" in takeover.through("ended")[-1]["text"]
    assert host.wait(timeout=10) == 1
    assert not (home / chief_attach.SOCKET).exists()


def test_other_user_cannot_take_over(monkeypatch):
    async def foreign():
        with TemporaryFile() as transcript, monkeypatch.context() as patch:
            session = chief_session.Session(transcript)
            server, peer = socket.socketpair()
            with peer:
                reader, writer = await asyncio.open_connection(sock=server)
                peer.sendall(chief_attach.encode({"type": "attach", "existing": False,
                                                  "resume": None, "stream": None, "after": 0}))
                uid = os.getuid()
                patch.setattr(os, "getuid", lambda: uid + 1)
                await asyncio.wait_for(session.handle(reader, writer), 2)
                assert writer.is_closing() and not session.started.is_set()
    asyncio.run(foreign())


def test_crash_recovery_and_resume(detached, instance, monkeypatch):
    _, home = instance
    start, spawn = detached
    host, first = start()
    sid = first.read("ready")["session"]
    host.kill()
    host.wait(timeout=5)
    assert (home / chief_attach.SOCKET).is_socket() and not status()["running"]

    # Substitute the scheduler only. Exercise actual connection retries on the stale inode.
    jobs = []
    def kick(argv, **kwargs):
        assert argv[1] == "kickstart" and "-k" not in argv
        jobs.append(spawn("--serve"))
    with monkeypatch.context() as patch, socket.socket(socket.AF_UNIX) as probe:
        patch.setattr(subprocess, "run", kick)
        assert chief_attach.connect(home, probe, True)
    second = Client(spawn("--attach", "--resume", sid, "--keepalive"))
    second.read("caught_up")
    assert second.stream != first.stream
    assert second.read("ready")["session"] == sid
    second.proc.stdin.write(b"\n")
    stale = spawn("--reattach", "--stream", first.stream, "--after", "123")
    assert stale.wait(timeout=5) == 0 and json.loads(stale.stdout.read())["type"] == "absent"
    second.send("stop")
    second.read("ended")
    job, = jobs
    assert job.wait(timeout=10) == 0


def test_login_job_kickstart(instance, monkeypatch):
    _, home = instance
    calls = []
    def kick(argv, **kwargs):
        calls.append(argv)
        raise subprocess.CalledProcessError(1, argv)
    monkeypatch.setattr(subprocess, "run", kick)
    assert cli.main(["chief-host", "--status"]) == 0
    assert cli.main(["chief-host", "--reattach"]) == 0
    assert not calls
    assert cli.main(["chief-host", "--attach"]) == 1
    assert calls == [["launchctl", "kickstart", f"gui/{os.getuid()}/{launchd.job_label(home, 'chief-host')}"]]


@pytest.mark.parametrize("bad_account", [True, False])
def test_detached_auth_failure_ends_host(detached, instance, monkeypatch, bad_account):
    _, home = instance
    if bad_account:
        monkeypatch.setenv("TEST_ACCOUNT", '{"apiProvider":"other"}')
    else:
        monkeypatch.setenv("TEST_SOURCE", "apiKeyHelper")
    start, _ = detached
    host, client = start()
    if not bad_account:
        client.read("ready")
        client.send("message", text="fixture")
        client.read("user")
    reason = client.read("ended")["text"]
    assert ("subscription" if bad_account else "key-free") in reason
    assert host.wait(timeout=10) == 1
    assert not (home / chief_attach.SOCKET).exists()
    assert status()["text"] == reason


@pytest.mark.parametrize("line", [
    b'{"type":"stop"}', b'{"type":"stop","command":"date"}\n', b'{"type":"interrupt","path":"."}\n',
    b'{"type":"message","text":"\\ud800"}\n', b'{"type":"message","text":"  "}\n',
    b'{"type":"permission","id":"no","allow":true}\n',
    chief_attach.encode({"type": "permission", "id": str(uuid4()), "allow": 1}),
    chief_attach.encode({"type": "message", "text": "x" * chief_attach.FRAME_LIMIT}),
], ids=["partial", "command", "path", "surrogate", "blank", "invalid-id", "non-bool", "oversize"])
def test_invalid_chief_requests(line):
    assert not chief_attach.valid_request(chief_attach.decode(line))
