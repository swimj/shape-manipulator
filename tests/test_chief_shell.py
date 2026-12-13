"""Exercise the actual shell hook and the sm environment from a chief launch."""

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from shape_manipulator import chief_config, chief_copy, cli, command_log, config


@pytest.fixture
def instance(tmp_path, isolated_root, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    home = isolated_root / "demo"
    cfg, _ = config.init(home / "config.toml", project_name="demo")
    chief_copy.prepare_memory(home)
    return home, cfg


@pytest.mark.parametrize("repo", [True, False])
def test_shell_approval_and_read_scope(instance, repo):
    home, cfg = instance
    if repo:
        cfg.project["repo_path"] = str(home.parent / "main checkout")
    rex = Path.home() / "Library/Application Support/rex/uploads"
    rex.mkdir(parents=True)
    cwd, argv, _ = cli.chief_command(cfg, home, prepare_uploads=True)
    settings = json.loads(argv[argv.index("--settings") + 1])
    permissions = settings["permissions"]
    sid = argv[argv.index("--session-id") + 1]
    uploads = Path.home() / ".claude/uploads" / sid
    other = uploads.parent / str(uuid4())
    other.mkdir()
    # An unconfigured instance can have a checkout left over from a previous launch.
    checkout = cwd / ".checkout-a"
    checkout.mkdir()
    (cwd / "current").symlink_to(checkout)
    (checkout / "README").write_text("published")
    (cwd / "memory/note").write_text("private")
    (cwd / "memory/link").symlink_to(home / "config.toml")
    (cwd / "memory/hard").hardlink_to(home / "config.toml")
    (home / "mcp-chief.json").write_text("private")
    handins = home / "handins"
    assert str(handins) in permissions["additionalDirectories"]
    assert f"Edit(/{handins}/**)" in permissions["deny"]
    assert str(handins) in settings["sandbox"]["filesystem"]["denyWrite"]
    (handins / "hin_example").mkdir()
    attachment = handins / "hin_example/data.json"
    attachment.write_text("{}")
    (uploads / "attachment").write_text("attached")
    (uploads / "link").symlink_to(other)
    (rex / "photo").touch()
    fs = settings["sandbox"]["filesystem"]
    assert {str(cwd / path) for path in (*chief_copy.CHECKOUT_SLOTS, "current")} <= set(fs["denyWrite"])
    if repo:
        assert cfg.project["repo_path"] in fs["denyWrite"]
    assert (str(checkout) in fs["denyRead"]) == (not repo)
    assert "Bash(sm mcp-config *)" in permissions["deny"]
    for action in ("Read", "Write"):
        assert str(home / "config.toml") in fs["deny" + action]
        assert str(home / "config.toml") not in fs["allow" + action]

    def check(tool, command, **overrides):
        hook, = [entry for entry in settings["hooks"]["PreToolUse"] if re.fullmatch(entry["matcher"], tool)]
        event = {"agent_type": "chief", "session_id": sid, "cwd": str(cwd),
                 "tool_name": tool, "tool_input": {"command": command}, **overrides}
        result = subprocess.run(shlex.split(hook["hooks"][0]["command"]), text=True,
                                capture_output=True, input=json.dumps(event))
        if result.returncode == 2:
            return "deny"
        assert result.returncode == 0, result.stderr
        if result.stdout:
            return json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"]
        return "normal checks"

    for tool in ("Edit", "Write"):
        assert check(tool, "", tool_input={"file_path": str(attachment)}) == "deny"
    for path in (home / "config.toml", cwd / "memory/link", cwd / "memory/hard"):
        for tool in ("Read", "Edit", "Write"):
            assert check(tool, "", tool_input={"file_path": str(path)}) == "deny"
        assert check("Grep", "", tool_input={"path": str(path), "pattern": "chief"}) == "deny"
    assert check("Grep", "", tool_input={"path": "memory", "pattern": "chief"}) == "deny"

    for tool in ("Bash", "Monitor"):
        # No hook ever grants permission. A simple command must also match a
        # Claude allow rule, or pass Claude's built-in read-only analysis.
        for command in ("sm status", "sm -i demo work", "sm config policy.handoff_lanes 2", "ls -la memory", "cat memory/note",
                        "grep -n private memory/note", "tail -n 10 memory/note",
                        f"cat {attachment}", f"head {uploads}/attachment", f"wc -c {shlex.quote(str(rex / 'photo'))}"):
            assert check(tool, command) == "normal checks", command
            assert f"Bash({command.split()[0]} *)" in permissions["allow"]
        for command in ("ls", "cat current/README", "git status", "git -C current log", "git diff", "git show"):
            assert check(tool, command) == ("normal checks" if repo else "ask"), command
        for command in (
            "touch marker", "sm status | tee marker", "sm status && touch marker", "sm status; touch marker",
            "sm status\ntouch marker", "sm status $(touch marker)", "sm status && (touch marker)",
            "sm status > marker", "cat memory/note >> marker", "git diff --output=marker", "rg --pre echo test",
            "ls ..", "rg token memory", "grep -R token memory", "grep -f../config.toml memory/note", "rg --follow secret",
            "ls ~/.ssh", f"grep token {other}/secret", f"cat {uploads}/link/secret", "cat $HOME/file",
            "cat /etc/hosts", "sm handoff --body-file ../config.toml",
        ):
            assert check(tool, command) == "ask", command
        for command in ("cat ../config.toml", f"cat memory/note {home}/config.toml", "cat memory/link",
                        "grep token memory/hard", "head ../mcp-chief.json"):
            assert check(tool, command) == "deny", command
        assert check(tool, f"cat {uploads}/attachment", session_id=str(uuid4())) == "ask"
        assert check(tool, "sm status", agent_type="investigator", agent_id="child") == "deny"


def test_shell_sm_uses_live_state_without_role_credentials(instance):
    home, cfg = instance
    cfg.policy["notify_command"] = ["example", "secret-argument"]
    cfg.agents["shaper"] = ["example", "secret-argument"]
    cwd, argv, _ = cli.chief_command(cfg, home)
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert "secret-argument" not in str(settings)
    assert not any(token in str(settings) for token in cfg.tokens.values())

    # The shell's sandbox denies the TOML. Make any attempt to load it fail
    # even on test hosts without Claude Code or a macOS sandbox.
    (home / "config.toml").unlink()
    env = {**os.environ, **settings["env"]}

    def sm(*args):
        return subprocess.run([sys.executable, "-I", "-m", "shape_manipulator.cli", *args],
                              cwd=cwd, env=env, text=True, capture_output=True)

    assert "demo: 0 ideas" in sm("status").stdout
    assert sm("add", "an idea").returncode == 0
    assert "demo: 1 idea" in sm("-i", "demo", "status").stdout
    statuses = command_log.recent(home, "status", 10)
    assert [row["caller"] for row in statuses] == ["chief", "chief"]
    assert "policy.chief_shell = true" in sm("config").stdout
    for args in (("mcp-config", "chief"), ("call", "status", "--role", "shaper"), ("-i", "other", "status"),
                 ("config", "policy.chief_shell", "false"), ("init", "demo", "--force"), ("call", "pr_read")):
        result = sm(*args)
        assert result.returncode and not result.stdout and "chief shell" in result.stderr


def test_chief_config_live_edits_without_mcp(instance, tmp_path, monkeypatch):
    home, cfg = instance
    other = home.parent / "other"
    config.init(other / "config.toml", project_name="other")
    monkeypatch.chdir(tmp_path)
    endpoint = None

    def interactive(argv):
        nonlocal endpoint
        settings = json.loads(argv[argv.index("--settings") + 1])
        endpoint = settings["env"][chief_config.SOCKET_ENV]
        assert Path(endpoint).is_socket()
        assert settings["sandbox"]["network"] == {"allowUnixSockets": [endpoint]}

        def sm(*args, chief=True, code=0):
            env = {**os.environ, **settings["env"]} if chief else os.environ
            result = subprocess.run([sys.executable, "-I", "-m", "shape_manipulator.cli", *args],
                                    text=True, env=env, capture_output=True, timeout=15)
            assert result.returncode == code, result.stderr
            assert not any(token in result.stdout + result.stderr for token in cfg.tokens.values())
            return result.stderr if code else result.stdout

        # An edit from Justin's terminal after launch must be visible to the chief.
        key = "policy.handoff_lanes"
        sm("-i", "demo", "config", key, "2", chief=False)
        assert sm("config", key) == f"{key} = 2\n"
        assert sm("-i", "demo", "config", key, "3") == f"{key} = 3\n"
        assert sm("config", key) == f"{key} = 3\n"
        assert "review" in sm("config", "merge_policy", "auto", code=1)
        rows = command_log.recent(home, "config", 20)
        assert [row.get("caller") for row in rows] == ["chief"] * 4 + [None]
        assert rows[0]["exit_code"] == 1 and rows[2]["exit_code"] == 0
        assert "own instance" in sm("config", "--all-instances", key, "1", code=2)
        assert "own instance" in sm("-i", "other", "config", key, "1", code=2)
        assert not command_log.recent(other, None, 20)
        assert config.load(home / "config.toml").handoff_lanes == 3
        # The normal --restart path saves even if no LaunchAgent is installed.
        assert "not managed" in sm("config", key, "1", "--restart", code=1)
        assert sm("config", key) == f"{key} = 1\n"
        assert sm("config", "merge_policy", "auto") == "project.merge_policy = auto\n"
        return 0

    monkeypatch.setattr(cli, "_interactive", interactive)
    assert cli.main(["-i", "demo", "chief"]) == 0
    assert not Path(endpoint).exists()
    saved = config.load(home / "config.toml")
    assert saved.merge_policy == "auto" and saved.tokens == cfg.tokens
    assert "caller" not in command_log.recent(home, "chief", 1)[0]


def test_chief_config_uses_catalog_and_rejects_private_requests(instance, tmp_path, monkeypatch, capsys):
    home, cfg = instance
    codex = tmp_path / "codex"
    codex.write_text(f"#!{sys.executable}\n" + """
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    if "id" in msg:
        result = {"data": [{"model": "demo", "defaultReasoningEffort": "high",
                            "supportedReasoningEfforts": [{"reasoningEffort": "high"}]}]}
        print(json.dumps({"id": msg["id"], "result": result}), flush=True)
""")
    codex.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    path = home / "config.toml"
    with config.edit_config(path) as doc:
        doc["implementer"] = {"model": "first", "reasoning_effort": "high", "service_tier": "default"}
    with chief_config.listen(home) as endpoint:
        def run(*args, code=0):
            assert chief_config.request(endpoint, list(args)) == code
            result = capsys.readouterr()
            return result.out + result.err

        # Even a direct socket client only has the CLI's public config keys.
        for args in (("roles.chief",), ("mcp-config", "chief"), ("--all-instances", "merge_policy", "auto")):
            run(*args, code=2)
        before = path.read_bytes()
        assert "Unsupported" in run("routes.light", "unknown", code=1)
        assert before == path.read_bytes()
        run("implementer.model", "demo")
        run("routes.light", "demo")
        assert '"reasoning_effort": "high"' in run("routes.light")
        assert config.load(path).implementer["model"] == "demo"
        run("routes.light", "--clear")
        assert "light" not in config.load(path).routes
        with config.edit_config(path) as doc:
            doc["implementer"]["model"] = cfg.tokens["chief"]
        assert run("implementer.model") == "implementer.model = [redacted]\n"
