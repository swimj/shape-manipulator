import json
import os
import subprocess
import sys
from datetime import datetime
from importlib.metadata import version
from pathlib import Path

from shape_manipulator import chief_launch, config
from shape_manipulator.dispatch import CommandError


def test_boot_environment_and_binaries(tmp_path, monkeypatch):
    home = tmp_path / "demo"
    cfg, _ = config.init(home / "config.toml", project_name="demo")
    cwd = home / "chief-code"
    binary = cwd / "bin/claude"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\necho '2.1.345 (Claude Code)'\n")
    binary.chmod(0o755)
    monkeypatch.setattr(sys, "argv", ["/opt/sm/bin/sm"])
    monkeypatch.setenv("PATH", "bin:/usr/bin")
    monkeypatch.setenv("TERM_PROGRAM", "Rex")
    monkeypatch.setenv("TERM", "xterm-256color")
    for key in ("SSH_CONNECTION", "SSH_TTY", "TMUX", "REX_SESSION", "ANTHROPIC_API_KEY"):
        monkeypatch.setenv(key, "private-value")
    parent = os.getppid()
    probe = chief_launch._probe

    def with_parents(argv, **kwargs):
        if argv[0] == "/bin/ps":
            assert argv[-1] == "pid=,ppid=,ucomm="
            return f"{parent} 111 zsh\n111 1 Rex\n1 0 launchd\n999 1 unrelated"
        return probe(argv, **kwargs)

    monkeypatch.setattr(chief_launch, "_probe", with_parents)
    session = chief_launch.Session.select(cfg, home)
    boot = chief_launch.build(cfg, home, session, False, None, None)
    assert boot["sm"] == {"version": version("shape-manipulator"), "executable": sys.argv[0],
                          "package": str(Path(chief_launch.__file__).parent)}
    assert boot["claude"] == {"version": "2.1.345", "executable": str(binary)}
    assert boot["instance"] == cfg.name and boot["instance_dir"] == str(home)
    assert boot["working_directory"] == str(cwd) and boot["session_id"] == session.id
    assert datetime.fromisoformat(boot["launched_at"]).utcoffset().total_seconds() == 0
    assert boot["parent_processes"] == ["zsh", "Rex", "launchd"]
    for key, expected in {"PATH": "bin:/usr/bin", "TERM_PROGRAM": "Rex", "TERM": "xterm-256color",
                          "SSH_CONNECTION": True, "SSH_TTY": True, "TMUX": True, "REX_SESSION": True}.items():
        assert boot["environment"][key] == expected
    assert "ANTHROPIC_API_KEY" not in boot["environment"] and "private-value" not in json.dumps(boot)


def test_secrets_and_failed_probes(tmp_path, monkeypatch):
    home = tmp_path / "demo"
    cfg, _ = config.init(home / "config.toml", project_name="demo")
    (home / "chief-code").mkdir()
    claude = tmp_path / "claude"
    claude.touch(mode=0o755)
    token = cfg.tokens["chief"]
    api_key = "sk-test_API_SECRET_ABCDEFGHIJKLMN"
    monkeypatch.setenv("PATH", f"{tmp_path}:/{api_key}/bin")
    monkeypatch.setenv("TERM", token)
    monkeypatch.setenv("TERM_PROGRAM", api_key)
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "A" * 43)
    monkeypatch.setenv("TMUX", token)
    session = chief_launch.Session.select(cfg, home, resume=token)

    def unavailable(argv, **kwargs):
        assert 0 < kwargs["timeout"] <= 1
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", unavailable)
    error = CommandError(f"git fetch --no-tags … failed: https://user:{token}@host")
    boot = chief_launch.build(cfg, home, session, False, None, error)
    assert boot["publish"] == {"status": "failed", "error": "git fetch failed"}
    assert boot["claude"]["version"] == "unknown" and boot["parent_processes"] == []
    assert boot["session_id"] is None and boot["environment"]["TMUX"] is True
    for secret in (token, api_key, "A" * 43):
        assert secret not in json.dumps(boot)
