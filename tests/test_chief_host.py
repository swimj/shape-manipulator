"""Exercise the installed Python SDK against a local Claude protocol fixture."""

import json
import os
import select
import shlex
import subprocess
import sys
from uuid import uuid4

import pytest

from shape_manipulator import chief_host, chief_launch, cli, config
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
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-secret")
    binary.write_text(f"#!{sys.executable}\n" + r'''
import json, os, sys
from pathlib import Path

def send(**frame):
    print(json.dumps(frame), flush=True)

if "ANTHROPIC_API_KEY" in os.environ:
    Path(__file__).with_name("leaked").touch()
    sys.exit(8)
if "--version" in sys.argv:
    print("2.1.347 (Claude Code)")
    sys.exit()
if "agents" in sys.argv:
    print("[]")
    sys.exit()

sid = next(a.split("=",1)[1] for a in sys.argv if a.startswith("--session-id="))
account = {"apiProvider": "firstParty", "subscriptionType": "Claude Pro", "email": "private@example.org"}
account.update(json.loads(os.environ.get("TEST_ACCOUNT", "{}")))
for line in sys.stdin:
    frame = json.loads(line)
    if frame["type"] == "control_request":
        send(type="control_response", response={"subtype":"success", "request_id":frame["request_id"],
             "response":{"account":account}})
    elif frame["type"] == "user":
        send(type="system", subtype="init", session_id=sid, apiKeySource=os.environ.get("TEST_SOURCE", "none"))
        send(type="stream_event", uuid="event", session_id=sid,
             event={"type":"content_block_delta","delta":{"type":"text_delta","text":"checking."}})
        send(type="assistant", message={"model":"opus","content":[{"type":"text","text":"checking."}]})
        send(type="control_request", request_id="p", request={"subtype":"can_use_tool",
             "tool_name":"Bash","input":{"command":"date","private":"never on wire"},
             "tool_use_id":"t","decision_reason":"date needs approval"})
    elif frame["type"] == "control_response":
        answer = frame["response"]["response"]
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
            del terminal_env["ANTHROPIC_API_KEY"]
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
