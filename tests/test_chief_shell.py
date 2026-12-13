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

from shape_manipulator import chief_copy, cli, command_log, config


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
    (uploads / "attachment").write_text("attached")
    (uploads / "link").symlink_to(other)
    (rex / "photo").touch()
    fs = settings["sandbox"]["filesystem"]
    assert {str(cwd / path) for path in (*chief_copy.CHECKOUT_SLOTS, "current")} <= set(fs["denyWrite"])
    if repo:
        assert cfg.project["repo_path"] in fs["denyWrite"]
    assert (str(checkout) in fs["denyRead"]) == (not repo)
    assert "Bash(sm mcp-config *)" in permissions["deny"]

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

    for tool in ("Bash", "Monitor"):
        # No hook ever grants permission. A simple command must also match a
        # Claude allow rule, or pass Claude's built-in read-only analysis.
        for command in ("sm status", "sm -i demo work", "ls -la memory", "cat memory/note",
                        "grep -n private memory/note", "tail -n 10 memory/note",
                        f"head {uploads}/attachment", f"wc -c {shlex.quote(str(rex / 'photo'))}"):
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
    assert len(command_log.recent(home, "status", 10)) == 2
    assert "policy.chief_shell = true" in sm("config").stdout
    for args in (("mcp-config", "chief"), ("call", "status", "--role", "shaper"), ("-i", "other", "status"),
                 ("config", "policy.chief_shell", "false"), ("init", "demo", "--force"), ("call", "pr_read")):
        result = sm(*args)
        assert result.returncode and not result.stdout and "chief shell" in result.stderr
