"""Exercise the installed Python SDK against a local Claude protocol fixture."""

import asyncio
import base64
import io
import json
import os
import re
import select
import shlex
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, chdir, closing
from importlib.metadata import version
from tempfile import TemporaryFile
from uuid import uuid4

import pytest
from PIL import Image

from shape_manipulator import (
    agents, chief_attach, chief_guidance, chief_host, chief_launch, chief_session, chief_uploads, cli, config,
    implementer, launchd, server_restart, upgrade,
)
from shape_manipulator.core import Caller
from shape_manipulator.store import Store


@pytest.fixture
def instance(tmp_path, monkeypatch):
    home = tmp_path / "demo"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SM_HOME", str(home))
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    cfg, _ = config.init(home / "config.toml", project_name="demo")
    return cfg, home


@pytest.mark.parametrize("shell", [True, False])
@pytest.mark.parametrize("mode, expected", [("auto", "auto"), ("manual", "default")])
def test_shared_launch(instance, shell, mode, expected):
    cfg, home = instance
    cfg.policy["chief_permission_mode"] = mode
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
    assert sdk.permission_mode == flag("permission-mode") == expected
    assert "permission-mode" not in sdk.extra_args
    assert "dangerously-load-development-channels" not in sdk.extra_args
    for name in ("agent", "agents"):
        assert sdk.extra_args[name] == flag(name)
    assert sdk.tools == flag("tools").split(",")
    assert sdk.allowed_tools == argv[argv.index("--allowedTools") + 1:argv.index("--model")]
    assert sdk.settings == flag("settings")
    settings = json.loads(sdk.settings)
    assert "defaultMode" not in settings["permissions"]
    assert settings["permissions"].get("ask", []) == (["mcp__chief_settings__change"] if shell else [])
    assert all(hook["onFailure"] == "block" for rule in settings["hooks"]["PreToolUse"] for hook in rule["hooks"])
    assert ("sandbox" in settings) == shell
    guard = next(h["hooks"][0]["command"] for h in settings["hooks"]["PreToolUse"] if "Read" in h["matcher"])
    cwd.mkdir(parents=True, exist_ok=True)
    mcp.touch()
    for path in (home / "config.toml", mcp):
        event = {"tool_name": "Read", "agent_type": "chief", "tool_input": {"file_path": str(path)}, "cwd": str(cwd)}
        result = subprocess.run(shlex.split(guard), input=json.dumps(event), capture_output=True, text=True)
        assert result.returncode == 2 and "Role credentials are private" in result.stderr


def test_fingerprint_tracks_the_effective_launch(instance, monkeypatch):
    cfg, home = instance
    session = chief_launch.Session.select(home)

    def launch(**options):
        return cli.chief_launch_config(cfg, home, hosted=True, session=session, **options)

    boot = launch(launch_id=17, prepare_uploads=True, read_socket="/tmp/first", scratch=home / ".chief-first",
                  snapshot={"ref": "main", "commit": "abc", "checked_at": "yesterday"})
    session = chief_launch.Session.select(home, resume=session.id)
    cfg.policy["handoff_lanes"] = 3
    cfg.policy["chief_live_notices"] = True
    assert "UserPromptSubmit" in launch().settings["hooks"]
    assert "dangerously-load-development-channels" not in launch().flags
    headers = cli.mcp_client_config(cfg, "chief", chief_channel=True, hosted=True)["mcpServers"]["sm"]["headers"]
    assert headers["X-SM-Surface"] == "hosted" and "X-SM-Channel" not in headers
    resumed = launch(launch_id=18, read_socket="/tmp/next", scratch=home / ".chief-next")
    assert boot.settings != resumed.settings and boot.fingerprint == resumed.fingerprint == launch().fingerprint
    with monkeypatch.context() as change:
        change.setattr(cli, "version", lambda _: "new install")
        assert launch().fingerprint != boot.fingerprint
    with monkeypatch.context() as change:
        change.setitem(cfg.policy, "chief_shell", False)
        assert launch().fingerprint != boot.fingerprint
    with monkeypatch.context() as change:
        change.setitem(cfg.policy, "chief_permission_mode", "manual")
        assert launch().fingerprint != boot.fingerprint
    with monkeypatch.context() as change:
        change.setitem(cfg.policy, "chief_idle_seconds", 1800)
        assert launch().fingerprint != boot.fingerprint
    with monkeypatch.context() as change:
        change.setitem(cfg.project, "worktree_root", str(home / "elsewhere"))
        assert launch().fingerprint != boot.fingerprint
    with monkeypatch.context() as change:
        change.setattr(chief_guidance, "tools_version", lambda _: "new definitions")
        assert launch().fingerprint != boot.fingerprint
    with monkeypatch.context() as change:
        prompt = agents.prompt
        change.setattr(agents, "prompt", lambda name: prompt(name) + ("new text" if name == "chief.md" else ""))
        assert launch().fingerprint != boot.fingerprint
    assert launch().fingerprint == boot.fingerprint
    (home.parent / "Library/Application Support/rex/uploads").mkdir(parents=True)
    assert launch().fingerprint != boot.fingerprint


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
if os.environ.get("TEST_CAPTURE_TOOLS"):
    Path(__file__).with_name("tools").write_text(sys.argv[sys.argv.index("--agents") + 1])
    mode, = [a.split("=",1)[1] for a in sys.argv if a.startswith("--permission-mode=")]
    Path(__file__).with_name("mode").write_text(mode)
account = {"apiProvider": "firstParty", "subscriptionType": "Claude Pro", "email": "private@example.org"}
account.update(json.loads(os.environ.get("TEST_ACCOUNT", "{}")))
for line in sys.stdin:
    frame = json.loads(line)
    if frame["type"] == "control_request":
        send(type="control_response", response={"subtype":"success", "request_id":frame["request_id"],
             "response":{"account":account}})
    elif frame["type"] == "user":
        if os.environ.get("TEST_CAPTURE_TOOLS"):
            Path(__file__).with_name("user").touch()
        send(type="system", subtype="init", session_id=sid, apiKeySource=os.environ.get("TEST_SOURCE", "none"))
        text = frame["message"]["content"]
        if isinstance(text, list):
            Path(__file__).with_name("content").write_text(json.dumps(text))
            send(type="result", subtype="success", is_error=False, duration_ms=1, duration_api_ms=1,
                 num_turns=1, session_id=sid)
            continue
        if text == "wait":
            for _ in range(1000):
                if Path(__file__).with_name("go").exists():
                    break
                time.sleep(.01)
        if text == "exit":
            sys.exit()
        scripted = Path(__file__).with_name("reply")
        if scripted.exists():
            for part in json.loads(scripted.read_text()):
                if part is None:
                    for _ in range(1000):
                        if Path(__file__).with_name("go").exists():
                            break
                        time.sleep(.01)
                else:
                    send(type="stream_event", uuid="event", session_id=sid,
                         event={"type":"content_block_delta","delta":{"type":"text_delta","text":part}})
            send(type="result", subtype="success", is_error=False, duration_ms=1, duration_api_ms=1,
                 num_turns=1, session_id=sid)
            continue
        if text == "fixture":
            send(type="rate_limit_event", session_id=sid, uuid="malformed", rate_limit_info={})
            send(type="rate_limit_event", session_id="wrong", uuid="other", rate_limit_info={"status":"allowed"})
            send(type="rate_limit_event", session_id=sid, uuid="rate", rate_limit_info={
                "status":"rejected", "rateLimitType":"five_hour", "resetsAt":2000000000,
                "overageStatus":"allowed", "overageResetsAt":2000000500, "isUsingOverage":True,
                "overageDisabledReason":"private", "account":"private@example.org",
                "unifiedWindows":{
                    "five_hour":{"status":"rejected", "utilization":1, "resetsAt":2000000000},
                    "seven_day":{"status":"allowed", "utilization":.3, "resetsAt":2000001000},
                    "private":{"utilization":.5}
                }})
        if text.startswith("overflow"):
            for _ in range(2050):
                send(type="stream_event", uuid="event", session_id=sid,
                     event={"type":"content_block_delta","delta":{"type":"text_delta","text":"word "}})
        send(type="stream_event", uuid="event", session_id=sid,
             event={"type":"content_block_delta","delta":{"type":"text_delta","text":"checking."}})
        send(type="assistant", message={"model":"opus","content":[{"type":"text","text":"checking."}]})
        request = {"subtype":"can_use_tool", "tool_name":"Bash", "tool_use_id":"t",
                   "input":{"command":"date","private":"never on wire"}, "decision_reason":"date needs approval"}
        if text in ("Bash", "Monitor"):
            import re, shlex, subprocess
            settings = json.loads(sys.argv[sys.argv.index("--settings") + 1])
            hook, = [h for h in settings["hooks"]["PreToolUse"] if re.fullmatch(h["matcher"], text)]
            inputs = {"command":"ls /tmp; ls /tmp | cat", "description":"Show files", "private":"never on wire"}
            event = {"tool_name":text, "tool_input":inputs, "cwd":os.getcwd(), "agent_type":"chief"}
            raw = subprocess.check_output(shlex.split(hook["hooks"][0]["command"]), input=json.dumps(event).encode())
            output = json.loads(raw)["hookSpecificOutput"]
            assert output["permissionDecision"] == "allow"
            send(type="result", subtype="success", is_error=False, duration_ms=1, duration_api_ms=1,
                 num_turns=1, session_id=sid)
            continue
        if text == "settings":
            request.update(tool_name="mcp__chief_settings__change", input={"args":["policy.handoff_lanes","2"]},
                           decision_reason="Confirm settings change")
        if text in ("network Bash", "network Monitor"):
            request.update(tool_name=text.split()[1], decision_reason="Classifier reviewed command")
            request["input"].update(command="make test", allowed_domains=["example.org", "cdn.example.org:443"])
        send(type="control_request", request_id="p", request=request)
    elif frame["type"] == "control_response":
        answer = frame["response"]["response"]
        Path(__file__).with_name("answer").write_text(answer["behavior"])
        if answer["behavior"] == "allow":
            assert answer["updatedInput"] == request["input"]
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
            store = Store(cfg.db_path)
            change, = store.events(kinds=["chief_limit_changed"])
            store.close()
            assert change.subject == "hosted"
            assert change.payload == dict(
                status="rejected", rate_limit_type="five_hour", resets_at=2000000000,
                overage_status="allowed", overage_resets_at=2000000500, is_using_overage=True,
                windows=dict(five_hour=dict(status="rejected", used_percentage=100, resets_at=2000000000),
                             seven_day=dict(status="allowed", used_percentage=30, resets_at=2000001000)))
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
        self.attached = self.read("attached")
        self.stream = self.attached["stream"]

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
            # A killed predecessor leaves a socket inode until the new listener binds.
            wait_for(lambda: chief_attach.query(home, "status") or host.poll() is not None)
            assert host.poll() is None, host.communicate()
            client = Client(spawn("--attach", *options))
            client.read("caught_up")
            return host, client

        yield start, spawn
    assert not binary.with_name("leaked").exists()


def test_host_displays_settings_and_extra_host_approvals(detached, binary):
    start, _ = detached
    host, client = start()
    client.read("ready")
    for tool in ("Bash", "Monitor"):
        client.send("message", text=tool)
        assert all(e["type"] != "permission" for e in client.through("end"))
    for message in ("settings", "network Bash", "network Monitor"):
        for allow in (False, True):
            client.send("message", text=message)
            question = client.through("permission")[-1]
            if message == "settings":
                assert question["reason"] == "Confirm settings change"
                assert question["text"] == "sm config policy.handoff_lanes 2"
            else:
                assert "example.org, cdn.example.org:443" in question["reason"]
                assert "Classifier reviewed command" in question["reason"]
                assert question["text"] == "make test"
            client.send("permission", id=question["id"], allow=allow)
            assert any(e["type"] == "resolved" and e["id"] == question["id"] for e in client.through("end"))
            assert binary.with_name("answer").read_text() == ("allow" if allow else "deny")
    client.send("stop")
    assert host.wait(timeout=10) == 0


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

    assert status()["if_detached"]
    second = Client(spawn("--reattach", "--if-detached", "--stream", first.stream, "--after", str(cursor)))
    missed = second.through("caught_up")
    assert [e["seq"] for e in missed[:-1]] == [cursor + 1, cursor + 2]
    assert missed[-1]["through"] == cursor + 2 and missed[-1]["busy"] and missed[-1]["ready"]
    assert {e["type"] for e in missed[:-1]} == {"permission", "text"}
    question = next(e for e in missed if e["type"] == "permission")
    assert status()["session"] == ready["session"]
    # A competing automatic retry must not disconnect the owner even if it
    # saw a detached host when it checked status.
    racing = spawn("--reattach", "--if-detached", "--stream", first.stream, "--after", str(cursor))
    assert json.loads(racing.communicate(timeout=5)[0]) == {"type": "absent", "running": True, "reason": "attached"}
    assert racing.returncode == 0 and status()["attached"]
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


def test_resumed_history_is_disjoint_from_live_and_replay(detached, instance, monkeypatch):
    cfg, home = instance
    start, spawn = detached
    sid = str(uuid4())
    cwd = str(home.resolve() / "chief-code")
    claude = home.parent / "config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    path = claude / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", cwd) / f"{sid}.jsonl"
    path.parent.mkdir(parents=True)

    def message(text):
        return chief_attach.encode({"sessionId": sid, "cwd": cwd, "type": "user", "message": {"content": text}})

    path.write_bytes(message("earlier " + cfg.tokens["chief"]) + message("sk-test_0123456789abcdef"))
    before = path.stat().st_size
    host, client = start("--resume", sid)
    assert client.attached["protocol"] == chief_attach.PROTOCOL
    ready = client.read("ready")
    assert ready["before"] == before
    client.send("message", text="Bash")
    live = client.through("end")
    with path.open("ab") as f:
        f.write(message("Bash"))  # Claude has now persisted the echoed turn.
    client.send("history", before=before)
    page = client.read("history")
    assert page == {"type": "history", "before": before, "next_before": 0, "frames": [
        {"type": "user", "text": "earlier [redacted]"}, {"type": "user", "text": "[redacted]"}]}

    # The page never advances --after or appears in a discovery replay.
    again = Client(spawn("--reattach", "--stream", client.stream, "--after", str(live[-1]["seq"])))
    assert again.read("caught_up")["through"] == live[-1]["seq"]
    rediscovered = Client(spawn("--reattach"))
    assert rediscovered.through("caught_up")[:-1] == [ready, *live]
    rediscovered.send("history", before=before)
    assert rediscovered.read() == page
    rediscovered.send("stop")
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
    assert attached.through("ended")[-1]["text"] == "Chief host stopped."
    assert host.wait(timeout=10) == 0
    assert binary.with_name("answer").read_text() == "deny"
    assert not (home / chief_attach.SOCKET).exists()
    stopped = status()
    assert stopped["running"] is False and stopped["session"] == sid
    assert stopped["deliberate_stop"] is True
    rejected = subprocess.check_output([*HOST, "--attach", "--resume", sid, "--stream", stopped["stream"],
                                        "--if-detached"], timeout=5)
    assert json.loads(rejected)["type"] == "absent"
    second, resumed = start("--resume", stopped["session"])
    assert resumed.stream != attached.stream and resumed.read("ready")["session"] == sid
    resumed.send("stop")
    resumed.read("ended")
    assert second.wait(timeout=10) == 0
    assert b"terminal resumed" in subprocess.check_output(command, env=env, timeout=10)


def test_tab_cannot_resume_conversation_locked_by_terminal(detached, instance):
    _, home = instance
    start, _ = detached
    sid = str(uuid4())
    with agents.locked(home, f"chief-{sid}"):
        host, client = start("--resume", sid)
        end = client.read("ended")
        assert end["session"] == sid and "already running" in end["text"]
        assert host.wait(timeout=10) == 1


@pytest.mark.parametrize("key, value", [("policy.chief_effort", "high"), ("policy.chief_permission_mode", "manual")])
def test_only_chief_role_edits_stop_the_idle_host(detached, instance, key, value):
    start, _ = detached
    host, client = start()
    sid = client.read("ready")["session"]
    assert cli.main(["config", "policy.shaper_model", "sonnet"]) == 0
    assert not select.select([client.proc.stdout], [], [], .25)[0]
    assert cli.main(["config", key, value]) == 0
    assert host.wait(timeout=10) == 0
    assert chief_attach.handover(client.read("ended"), client.stream, sid)


@pytest.mark.parametrize("attached", [True, False])
def test_idle_settings_change_resumes_with_new_grants_and_history(detached, instance, binary, monkeypatch, attached):
    cfg, home = instance
    start, _ = detached
    claude = home.parent / "config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.setenv("TEST_CAPTURE_TOOLS", "1")
    host, first = start()
    sid = first.read("ready")["session"]
    assert "Bash" in json.loads(binary.with_name("tools").read_text())["chief"]["tools"]
    assert binary.with_name("mode").read_text() == "auto"
    first.send("message", text="Bash")
    live = first.through("end")
    # Stand in for Claude Code persisting the completed turn on the mini.
    cwd = str(home.resolve() / "chief-code")
    path = claude / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", cwd) / f"{sid}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"".join(chief_attach.encode({
        "cwd": cwd, "sessionId": sid, "type": "user" if event["type"] == "user" else "assistant",
        "message": {"content": event["text"]},
    }) for event in live if event["type"] in ("user", "text")))

    if attached:
        assert cli.main(["config", "policy.chief_shell", "false"]) == 0
    else:
        # Switching to the Settings tab detaches before the app saves its batch.
        first.proc.stdin.close()
        first.proc.wait(timeout=5)
        wait_for(lambda: not status()["attached"])
        revision = cli.settings_view(cfg, home)["revision"]
        edits = json.dumps({"policy.chief_shell": {"value": "false"}, "policy.chief_permission_mode": {"value": "manual"}})
        assert cli.main(["-i", home.name, "config", "--if-current", revision, "--batch", edits]) == 0
    assert host.wait(timeout=10) == 0
    if attached:
        end = first.read("ended")
    else:
        end = json.loads(subprocess.check_output(
            [*HOST, "--reattach", "--stream", first.stream, "--after", str(live[-1]["seq"])], timeout=5))
        assert end["type"] == "absent"
    assert chief_attach.handover(end, first.stream, sid)
    job, resumed = start("--resume", sid, "--stream", first.stream)
    assert resumed.stream != first.stream and resumed.attached["continued_from"] == first.stream
    ready = resumed.read("ready")
    assert ready["session"] == sid and ready["before"] == path.stat().st_size
    assert "Bash" not in json.loads(binary.with_name("tools").read_text())["chief"]["tools"]
    assert binary.with_name("mode").read_text() == ("auto" if attached else "default")
    resumed.send("history", before=ready["before"])
    assert resumed.read("history")["frames"] == [
        {"type": "user", "text": "Bash"}, {"type": "text", "text": "checking."}]
    assert cli.main(["config", "policy.handoff_lanes", "2"]) == 0
    assert chief_attach.query(home, "upgrade", sm_version=version("shape-manipulator")) == {"type": "current"}
    assert not select.select([resumed.proc.stdout], [], [], .25)[0]
    assert status()["stream"] == resumed.stream
    resumed.send("stop")
    assert "reason" not in resumed.read("ended")
    assert job.wait(timeout=10) == 0


@pytest.mark.parametrize("change", ["instructions", "tool"])
def test_server_start_reports_changes_to_cached_definitions(detached, monkeypatch, change):
    from shape_manipulator import mcp_server

    start, _ = detached
    host, client = start()
    sid = client.read("ready")["session"]
    # The server in this process can load new Python definitions while the
    # already running host process still has the original modules imported.
    monkeypatch.setattr("uvicorn.run", lambda *a, **kw: None)
    assert cli.main(["serve"]) == 0
    assert not select.select([client.proc.stdout], [], [], .25)[0]
    assert status()["stream"] == client.stream
    if change == "instructions":
        monkeypatch.setattr(mcp_server, "INSTRUCTIONS", mcp_server.INSTRUCTIONS + " New instructions.")
    else:
        tool = next(t for t in mcp_server.registered_tools() if t.name == "packet_get")
        monkeypatch.setattr(tool, "description", tool.description + " New description.")
    assert cli.main(["serve"]) == 0
    assert chief_attach.handover(client.read("ended"), client.stream, sid)
    assert host.wait(timeout=10) == 0


@pytest.mark.parametrize("pending", [False, True])
def test_service_change_waits_for_turn_and_approval(detached, instance, binary, monkeypatch, pending):
    _, home = instance
    start, _ = detached
    monkeypatch.setenv("TEST_CAPTURE_TOOLS", "1")
    host, client = start()
    sid = client.read("ready")["session"]
    client.send("message", text="wait")
    client.through("init")
    if pending:
        binary.with_name("go").touch()
        question = client.through("permission")[-1]
    with config.edit_config(home / "config.toml") as doc:
        doc["service"] = {"runbook": "ops/service.toml"}
    if pending:
        chief_attach.notify(home)
    else:
        # No signal. Only the idle point at the end of this turn can see the edit.
        binary.with_name("go").touch()
        question = client.through("permission")[-1]
    assert status()["pending"] == 1 and not binary.with_name("answer").exists()
    client.send("permission", id=question["id"], allow=True)
    events = client.through("end")
    assert any(e.get("text") == "allow." for e in events)
    assert chief_attach.handover(client.read("ended"), client.stream, sid)
    assert host.wait(timeout=10) == 0
    job, resumed = start("--resume", sid, "--stream", client.stream)
    assert resumed.read("ready")["session"] == sid
    definitions = json.loads(binary.with_name("tools").read_text())
    assert "mcp__sm__service_deploy" in definitions["chief"]["tools"]
    assert "mcp__sm__service_logs" in definitions["investigator"]["tools"]
    resumed.send("stop")
    assert job.wait(timeout=10) == 0


@pytest.mark.parametrize("attached", [True, False])
def test_idle_upgrade_and_guarded_resume(detached, instance, attached):
    _, home = instance
    start, spawn = detached
    host, first = start()
    sid = first.read("ready")["session"]
    first.send("message", text="before")
    permission = first.through("permission")[-1]
    first.send("permission", id=permission["id"], allow=True)
    cursor = first.through("end")[-1]["seq"]
    if not attached:
        first.proc.stdin.close()
        first.proc.wait(timeout=5)
        wait_for(lambda: not status()["attached"])
    # Both the versioned request and the original installer use this handover.
    reply = chief_attach.query(home, "upgrade", **({"sm_version": "99.0.0"} if attached else {}))
    assert reply["type"] == "ended" and reply["reason"] == "upgrade"
    assert reply["session"] == sid and reply["stream"] == first.stream
    if attached:
        assert first.read("ended") == reply
    assert not (home / chief_attach.SOCKET).exists()
    with agents.locked(home, f"chief-{sid}"):
        assert host.wait(timeout=10) == 0
    end = json.loads((home / chief_attach.LAST_END).read_bytes())
    assert {"type": "ended", **end} == reply
    assert status() == {"type": "status", "running": False, **end}

    def absent(*args):
        frame = json.loads(subprocess.check_output([*HOST, *args], timeout=5))
        assert frame["type"] == "absent"
        return frame

    assert "reason" not in absent("--reattach")
    assert "reason" not in absent("--reattach", "--stream", str(uuid4()))
    assert absent("--reattach", "--stream", first.stream, "--after", str(cursor)) == {
        "type": "absent", "running": False, **end}
    # Stand in for launchd. Only the recorded stream and session can claim the handover.
    job = spawn("--serve")
    wait_for(lambda: (home / chief_attach.SOCKET).is_socket())
    assert absent("--reattach", "--stream", first.stream)["reason"] == "upgrade"
    absent("--attach", "--resume", sid, "--stream", str(uuid4()))
    absent("--attach", "--resume", str(uuid4()), "--stream", first.stream)
    assert not status()["running"]
    resumed = Client(spawn("--attach", "--resume", sid, "--stream", first.stream))
    assert resumed.stream != first.stream
    assert resumed.attached["continued_from"] == first.stream and resumed.attached["session"] == sid
    assert resumed.read("caught_up")["through"] == 0
    ready = resumed.read("ready")
    assert ready["seq"] == 1 and ready["session"] == sid
    assert not (home / chief_attach.LAST_END).exists()

    # A rival won between discovery and automatic resume, even with a matching continuation.
    assert absent("--attach", "--resume", sid, "--stream", first.stream, "--if-detached")["reason"] == "attached"
    assert status()["attached"]

    # Losing the new hello still permits reattach using the old cursor.
    second = Client(spawn("--reattach", "--stream", first.stream, "--after", str(cursor)))
    assert second.stream == resumed.stream and second.read("ready") == ready
    assert second.read("caught_up")["through"] == 1
    second.send("message", text="after")
    events = second.through("permission")
    assert [e["text"] for e in events if e["type"] == "user"] == ["after"]
    second.send("permission", id=events[-1]["id"], allow=True)
    second.through("end")
    second.send("stop")
    second.read("ended")
    assert job.wait(timeout=10) == 0
    assert "reason" not in absent("--reattach", "--stream", resumed.stream)
    absent("--attach", "--resume", sid, "--stream", first.stream)


def test_legacy_status_uses_launch_version(instance, monkeypatch, capsys):
    cfg, home = instance
    session = chief_launch.Session.select(home)
    monkeypatch.setattr(chief_launch, "version", lambda _: "0.49.0")
    chief_launch.record(cfg, home, session, False, None, None, chief_launch.SessionCheck("not_checked"))
    # A newer failed attempt to open the same conversation isn't the live host.
    monkeypatch.setattr(chief_launch, "version", lambda _: "99.0.0")
    chief_launch.record(cfg, home, session, False, None, None, chief_launch.SessionCheck("running", "sm"))
    legacy = {"type": "status", "running": True, "session": session.id}
    monkeypatch.setattr(chief_attach, "query", lambda *args: legacy)
    assert cli.main(["chief-host", "--status"]) == 0
    assert json.loads(capsys.readouterr().out)["sm_version"] == "0.49.0"


def test_upgrade_requires_private_record_and_matching_ids(instance, monkeypatch, capsys):
    _, home = instance
    stream, sid = str(uuid4()), str(uuid4())
    path = home / chief_attach.LAST_END
    # A newer relay may find a record from the host it just upgraded.
    # Legacy prose alone cannot authorize an automatic launch.
    launchd._replace_file(path, chief_attach.encode({"stream": stream, "session": sid,
                                                    "text": "Chief host timed out while detached."}))
    assert not chief_attach.can_resume(home, stream, sid)
    launchd._replace_file(path, chief_attach.encode({"stream": stream, "session": sid, "reason": "upgrade"}))
    assert chief_attach.can_resume(home, stream, sid)
    assert not chief_attach.can_resume(home, str(uuid4()), sid)
    path.chmod(0o644)
    assert not chief_attach.can_resume(home, stream, sid)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected kickstart"))
    assert cli.main(["chief-host", "--attach", "--resume", sid, "--stream", stream]) == 0
    assert "reason" not in json.loads(capsys.readouterr().out)
    assert cli.main(["chief-host", "--attach", "--if-detached"]) == 2
    assert cli.main(["chief-host", "--status", "--if-detached"]) == 2
    assert cli.main(["chief-host", "--attach", "--stream", stream]) == 2
    assert cli.main(["chief-host", "--attach", "--stream", stream, "--resume", sid, "--after", "1"]) == 2
    assert cli.main(["chief-host", "--reattach", "--stream", stream, "--resume", sid]) == 2


@pytest.mark.parametrize("pending", [False, True])
def test_upgrade_waits_for_working_chief(detached, instance, binary, pending, monkeypatch, capsys, launchctl):
    _, home = instance
    start, _ = detached
    host, client = start()
    client.read("ready")
    client.send("message", text="wait")
    client.through("init")
    if pending:
        binary.with_name("go").touch()
        question = client.through("permission")[-1]
    before = status()
    assert before["busy"] and before["pending"] == int(pending)
    monkeypatch.setattr(upgrade, "managed_instances", lambda: [home])
    monkeypatch.setattr(implementer, "settings", lambda *a, **kw: None)
    monkeypatch.setattr(server_restart, "version", lambda _: "99.0.0")
    assert cli.main(["upgrade", "--finish"]) == 0
    output = capsys.readouterr().out
    assert "server restarted on sm 99.0.0" in output
    why = "approval pending" if pending else "turn running"
    assert f"demo: chief host is still on the old version ({why})" in output
    assert status() == before and before["sm_version"] == version("shape-manipulator")
    assert not binary.with_name("answer").exists() and not (home / chief_attach.LAST_END).exists()
    if not pending:
        binary.with_name("go").touch()
        question = client.through("permission")[-1]
    client.send("permission", id=question["id"], allow=True)
    client.through("end")
    assert binary.with_name("answer").read_text() == "allow"
    assert chief_attach.handover(client.read("ended"), client.stream, before["session"])
    assert host.wait(timeout=10) == 0


def test_pending_permission_alone_prevents_upgrade(tmp_path):
    async def pending():
        with TemporaryFile() as transcript:
            session = chief_session.Session(tmp_path, transcript)
            session.chat = chief_host.Conversation([], session.publish)
            session.client = object()
            session.timeout = 60
            session.started.set()
            key = str(uuid4())
            decision = session.chat.pending[key] = asyncio.get_running_loop().create_future()
            session.publish("permission", id=key)
            before = session.status()
            assert not before["busy"] and before["pending"] == 1
            assert session.upgrade() == "approval pending"
            assert session.status() == before and not session.stopped.is_set() and not decision.done()

    asyncio.run(pending())


def test_idle_timer_retries_invalid_settings_and_detects_an_unannounced_edit(instance, monkeypatch):
    cfg, home = instance
    monkeypatch.setattr(chief_session, "RECHECK_SECONDS", .03)

    async def exercise():
        with TemporaryFile() as transcript:
            session = chief_session.Session(home, transcript)
            session.launch = cli.chief_launch_config(cfg, home, hosted=True)
            session.chat = chief_host.Conversation([], session.publish)
            session.timeout = 60
            assert session.upgrade() == "still starting"
            path = home / "config.toml"
            path.write_text("[policy")
            checks = asyncio.Queue()
            check = session.launch_changed

            def observed():
                try:
                    return check()
                finally:
                    session.loop.call_soon_threadsafe(checks.put_nowait, None)

            monkeypatch.setattr(session, "launch_changed", observed)
            task = asyncio.create_task(session.drive(object()))
            await checks.get()
            path.write_text(config.render(cfg))
            await checks.get()
            assert not session.stopped.is_set()
            with config.edit_config(path) as doc:
                doc["service"] = {"runbook": "ops/service.toml"}
            await task
            assert session.reason == "upgrade"

    asyncio.run(asyncio.wait_for(exercise(), 5))


def test_successor_does_not_immediately_restart_on_unstable_inputs(instance, monkeypatch):
    _, home = instance

    async def exercise():
        with TemporaryFile() as transcript:
            session = chief_session.Session(home, transcript)
            session.chat = chief_host.Conversation([], session.publish)
            session.timeout = 60
            session.continued_from = str(uuid4())
            # Even if every comparison would find a change, the guarded
            # successor doesn't check on startup. A real signal still works.
            monkeypatch.setattr(session, "launch_changed", lambda: True)
            task = asyncio.create_task(session.drive(object()))
            assert not (await asyncio.wait([task], timeout=.1))[0]
            session.recheck.set()
            await task
            assert session.reason == "upgrade"

    asyncio.run(asyncio.wait_for(exercise(), 5))


@pytest.mark.parametrize("race", ["turn", "approval", "stop"])
def test_idle_check_revalidates_after_reading_inputs(instance, monkeypatch, race):
    _, home = instance

    async def exercise():
        with TemporaryFile() as transcript:
            session = chief_session.Session(home, transcript)
            session.timeout = 60
            session.chat = chat = chief_host.Conversation([], session.publish)
            started, checked = asyncio.Event(), asyncio.Event()
            release = threading.Event()
            upgrade = session.upgrade

            def changed():
                session.loop.call_soon_threadsafe(started.set)
                return release.wait(3)

            def attempt():
                checked.set()
                return upgrade()

            monkeypatch.setattr(session, "launch_changed", changed)
            monkeypatch.setattr(session, "upgrade", attempt)
            task = asyncio.create_task(session.drive(object()))
            await started.wait()
            if race == "turn":
                chat.busy = True
            elif race == "approval":
                key = str(uuid4())
                answer = chat.pending[key] = session.loop.create_future()
                session.publish("permission", id=key)
            else:
                session.stop("Stopped")
            release.set()
            if race != "stop":
                await checked.wait()
                assert not session.stopped.is_set()
                if race == "turn":
                    chat.busy = False
                    session.publish("end")
                else:
                    assert not answer.done()
                    chat.pending.pop(key).set_result(True)
                    session.publish("resolved", id=key)
            await task
            assert session.reason == ("Stopped" if race == "stop" else "upgrade")

    asyncio.run(asyncio.wait_for(exercise(), 5))


@pytest.mark.parametrize("message_first", [True, False])
def test_message_racing_upgrade(detached, instance, binary, message_first):
    _, home = instance
    start, _ = detached
    host, client = start()
    ready = client.read("ready")
    # Queue both frames directly, without waiting for either acknowledgement.
    with socket.socket(socket.AF_UNIX) as chat, socket.socket(socket.AF_UNIX) as control:
        for sock in (chat, control):
            sock.settimeout(10)
            with chdir(home):
                sock.connect(chief_attach.SOCKET)
        chat.sendall(chief_attach.encode({"type": "attach", "protocol": chief_attach.PROTOCOL,
                                          "existing": True, "resume": None,
                                          "stream": client.stream, "after": ready["seq"]}))
        with chat.makefile("rb") as events, control.makefile("rb") as replies:
            def read():
                return json.loads(events.readline())

            assert read()["type"] == "attached" and read()["type"] == "caught_up"
            actions = [(chat, {"type": "message", "text": "wait"}), (control, {"type": "upgrade"})]
            for sock, frame in actions if message_first else reversed(actions):
                sock.sendall(chief_attach.encode(frame))
            result = json.loads(replies.readline())
            if result["type"] == "refused":
                assert result["reason"] == "turn running"
                assert read()["type"] == "user" and read()["type"] == "init"
                binary.with_name("go").touch()
                while (event := read())["type"] != "permission":
                    assert event["type"] == "text"
                chat.sendall(chief_attach.encode({"type": "permission", "id": event["id"], "allow": True}))
                while (event := read())["type"] != "end":
                    assert event["type"] in ("text", "resolved")
                chat.sendall(chief_attach.encode({"type": "stop"}))
            else:
                assert result["reason"] == "upgrade" and read() == result  # No user echo.
    assert host.wait(timeout=10) == 0


@pytest.mark.parametrize("response", [None, {"type": "future"}, {"type": "attached", "stream": str(uuid4())},
                                      {"type": "attached", "stream": str(uuid4()), "protocol": 2},
                                      {"type": "attached", "stream": str(uuid4()), "protocol": 1},
                                      {"type": "attached", "stream": str(uuid4()), "protocol": chief_attach.PROTOCOL + 1}])
def test_relay_reports_incompatible_handshake(response, capsys):
    relay, host = socket.socketpair()
    with relay, host:
        if response:
            host.sendall(chief_attach.encode(response))
        host.shutdown(socket.SHUT_WR)
        assert not chief_attach.handshake(relay, {"type": "attach"})
    error = json.loads(capsys.readouterr().out)
    assert error["type"] == "error" and "Incompatible chief host protocol" in error["text"]


@pytest.mark.parametrize("pending", [True, False])
def test_detached_timeout(detached, binary, pending):
    assert cli.main(["config", "policy.chief_idle_seconds", "0"]) == 1
    assert config.load().policy["chief_idle_seconds"] == "off"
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
    assert last["deliberate_stop"] is False
    job, resumed = start("--resume", last["session"], "--stream", last["stream"], "--if-detached")
    assert resumed.read("ready")["session"] == last["session"]
    assert not resumed.attached.get("continued_from")
    resumed.send("stop")
    resumed.read("ended")
    assert job.wait(timeout=10) == 0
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
    # Even beyond the in-memory window, a stream cursor receives only its suffix.
    delta = Client(spawn("--reattach", "--stream", client.stream, "--after", str(echo["seq"])))
    missed = delta.through("caught_up")
    assert [e["seq"] for e in missed[:-1]] == list(range(echo["seq"] + 1, missed[-1]["through"] + 1))
    assert sum(e["type"] == "permission" for e in missed) == 1
    assert "".join(e["text"] for e in missed if e["type"] == "text") == "word " * 2050 + "checking."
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
                b'{"type":"attach","existing":true,"resume":null,"stream":null,"after":0}\n',
                b'{"type":"attach","protocol":1,"existing":true,"resume":null,"stream":null,"after":0}\n',
                b'{"type":"attach","protocol":2,"existing":true,"resume":null,"stream":null,"after":0}\n',
                b'{"type":"upgrade","path":"/tmp"}\n', b'{"type":"upgrade","type":"upgrade"}\n',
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


@pytest.mark.parametrize("hello", [{"type": "attach", "protocol": chief_attach.PROTOCOL,
                                    "existing": False, "resume": None, "stream": None, "after": 0},
                                   {"type": "upgrade"}])
def test_other_user_cannot_take_over_or_upgrade(monkeypatch, tmp_path, hello):
    async def foreign():
        with TemporaryFile() as transcript, monkeypatch.context() as patch:
            session = chief_session.Session(tmp_path, transcript)
            server, peer = socket.socketpair()
            with peer:
                reader, writer = await asyncio.open_connection(sock=server)
                peer.sendall(chief_attach.encode(hello))
                uid = os.getuid()
                patch.setattr(os, "getuid", lambda: uid + 1)
                patch.setattr(session, "upgrade", lambda: pytest.fail("foreign upgrade request"))
                await asyncio.wait_for(session.handle(reader, writer), 2)
                assert writer.is_closing() and not session.started.is_set() and not session.stopped.is_set()
    asyncio.run(foreign())


def test_crash_recovery_and_resume(detached, instance, monkeypatch):
    cfg, home = instance
    start, spawn = detached
    host, first = start()
    sid = first.read("ready")["session"]
    host.kill()
    host.wait(timeout=5)
    assert (home / chief_attach.SOCKET).is_socket()
    assert status() == {"type": "status", "running": False, "stream": first.stream, "session": sid,
                        "deliberate_stop": False}
    assert not chief_attach.last_end(home)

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
    core = cli._core(cfg)
    with closing(core.store):
        timings = core.chief_launch(Caller.for_role("chief"))["timings_ms"]
        assert timings["host_connect"] >= timings["process_to_listener"]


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
    cfg, home = instance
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
    core = cli._core(cfg)
    with closing(core.store):
        timings = core.chief_launch(Caller.for_role("chief"))["timings_ms"]
        assert "subscription_check" in timings
        assert ("process_to_ready" in timings) is not bad_account


@pytest.mark.parametrize("line", [
    b'{"type":"stop"}', b'{"type":"stop","command":"date"}\n', b'{"type":"interrupt","path":"."}\n',
    b'{"type":"message","text":"\\ud800"}\n', b'{"type":"message","text":"  "}\n',
    b'{"type":"permission","id":"no","allow":true}\n',
    chief_attach.encode({"type": "permission", "id": str(uuid4()), "allow": 1}),
    chief_attach.encode({"type": "message", "text": "x" * chief_attach.FRAME_LIMIT}),
], ids=["partial", "command", "path", "surrogate", "blank", "invalid-id", "non-bool", "oversize"])
def test_invalid_chief_requests(line):
    assert not chief_attach.valid_request(chief_attach.decode(line))


def test_upload_over_relay_to_sdk(detached, instance, binary):
    _, home = instance
    start, _ = detached
    host, client = start("--keepalive")
    sid = client.read("ready")["session"]
    root = home.parent / ".claude/uploads" / sid
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    screenshot = io.BytesIO()
    Image.new("RGB", (32, 24), "gold").save(screenshot, "PNG")
    png = screenshot.getvalue()
    # Opaque data exceeds a frame and even contains what looks like a stop request.
    note = b'\n{"type":"stop"}\n' + b"ab\0\xff" * (chief_attach.FRAME_LIMIT // 4)
    files = [{"name": "screen.png", "size": len(png)}, {"name": "notes.md", "size": len(note)}]
    client.send("upload", text="what's in this?", files=files)
    client.proc.stdin.write(png[:3])
    client.proc.stdin.write(png[3:] + note + b"\n")
    user = client.read("user")
    assert all(value in user["text"] for value in ("what's in this?", "screen.png", "notes.md"))
    assert sid not in user["text"] and "base64" not in user["text"]
    client.through("end")
    image, text = json.loads(binary.with_name("content").read_text())
    assert image == {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                 "data": base64.b64encode(png).decode()}}
    assert text["type"] == "text" and chief_uploads.display_text(text["text"]) == user["text"]
    path, = root.glob("*notes.md")
    assert str(path) in text["text"] and path.read_bytes() == note
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    # Empty files and an empty prompt are valid. A repeated name cannot clobber the first.
    client.send("upload", text="", files=[{"name": "notes.md", "size": 0}])
    assert "notes.md" in client.read("user")["text"]
    client.through("end")
    assert sorted(p.stat().st_size for p in root.glob("*notes.md")) == [0, len(note)]
    client.send("stop")
    assert host.wait(timeout=10) == 0


def test_incomplete_upload_on_disconnect(detached, instance):
    _, home = instance
    start, spawn = detached
    host, client = start()
    sid = client.read("ready")["session"]
    client.send("upload", text="ignore", files=[{"name": "test", "size": 999}])
    client.proc.stdin.write(b'\n{"type":"stop"}\n')
    client.proc.stdin.close()
    assert client.proc.wait(timeout=5) == 0
    assert not list((home.parent / ".claude/uploads" / sid).iterdir())
    resumed = Client(spawn("--reattach"))
    assert [frame["type"] for frame in resumed.through("caught_up")] == ["ready", "caught_up"]
    resumed.send("stop")
    assert host.wait(timeout=10) == 0


def test_host_rechecks_references_and_keeps_chat_usable(detached, instance, binary):
    _, home = instance
    start, spawn = detached
    host, client = start()
    sid = client.read("ready")["session"]
    root = home.parent / ".claude/uploads" / sid
    outside = root.parent / chief_uploads.filename("outside.md")
    outside.write_text("no grant")
    # A direct client bypasses the SSH upload header.
    for ref in [str(outside), "../" + outside.name, "sub/" + outside.name]:
        client.send("message", text="escape", attachments=[ref])
        assert client.proc.wait(timeout=5) == 0
        client = Client(spawn("--reattach"))
        client.through("caught_up")
    for kind in ("missing", "symlink", "hardlink", "directory", "fifo", "oversize"):
        item = root / chief_uploads.filename(kind)
        if kind == "symlink":
            item.symlink_to(outside)
        elif kind == "hardlink":
            item.hardlink_to(outside)
        elif kind == "directory":
            item.mkdir()
        elif kind == "fifo":
            os.mkfifo(item)
        elif kind == "oversize":
            with item.open("wb") as out:
                out.truncate(chief_uploads.MAX_FILE_BYTES + 1)
        client.send("message", text="", attachments=[item.name])
        assert client.read("error")["busy"] is False
    assert not binary.with_name("content").exists()
    client.send("upload", text="", files=[{"name": "ok.md", "size": 0}])
    client.through("end")
    client.send("stop")
    assert host.wait(timeout=10) == 0


@pytest.mark.parametrize("failed", ["version", "parents"])
def test_host_can_chat_while_diagnostic_probes_are_pending_or_failed(instance, detached, monkeypatch, failed):
    cfg, home = instance
    # Hold each probe past ready without relying on wall-clock thresholds.
    monkeypatch.setenv("FAILED_PROBE", failed)
    monkeypatch.setitem(globals(), "HOST", [sys.executable, "-c", """
import os, time
from shape_manipulator import chief_launch, cli, config
home = config.home()
def probe(argv, **kwargs):
    version = "--version" in argv
    if "agents" in argv:
        return "[]"
    if version == (os.environ["FAILED_PROBE"] == "version"):
        (home / "waiting").touch()
        for _ in range(500):
            if (home / "release").exists():
                break
            time.sleep(.02)
        return "private probe failure"
    return "2.1.347" if version else f"{os.getppid()} 1 launchd"
chief_launch._probe = probe
raise SystemExit(cli.main())
""", "chief-host"])
    assert not status()["running"]
    start, _ = detached
    sid = str(uuid4())
    host, client = start("--resume", sid)
    assert client.read("ready")["session"] == sid
    wait_for((home / "waiting").exists)
    core = cli._core(cfg)
    try:
        def boot():
            return core.chief_launch(Caller.for_role("chief"))

        assert "pending" in boot()["diagnostic_probes"]
        client.send("message", text="Bash")
        client.through("end")
        (home / "release").touch()
        wait_for(lambda: "timings_ms" in boot())
        record = boot()
        assert "unavailable" in record["diagnostic_probes"]
        assert record["claude"]["version"] == ("unknown" if failed == "version" else "2.1.347")
        assert record["parent_processes"] == ([] if failed == "parents" else ["launchd"])
        assert "private probe failure" not in json.dumps(record)
        ms = record["timings_ms"]
        assert all(type(v) is float and v >= 0 for v in ms.values())
        assert {"stopped_status", "process_to_listener", "listener_to_selection", "initial_replay",
                "config", "session_check", "session_lock", "workspace", "scratch", "read_socket",
                "diagnostics", "diagnostic_probes", "sdk_import", "tool_schemas", "runtime_wait",
                "launch_config", "mcp_config", "history_pin", "claude_start", "subscription_check"} <= ms.keys()
        assert ms["process_to_ready"] >= ms["selection_to_ready"] >= ms["claude_start"]
        assert "publish" not in ms and "fetch" not in ms
        client.send("message", text="Bash")
        client.through("end")
        client.send("stop")
        assert host.wait(timeout=10) == 0
        assert boot() == record
    finally:
        (home / "release").touch()
        core.store.close()
