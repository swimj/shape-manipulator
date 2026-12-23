import json
import os
import re
import subprocess
import sys
from datetime import datetime
from importlib.metadata import version
from pathlib import Path
from uuid import uuid4

import pytest

from shape_manipulator import chief_launch, cli, config
from shape_manipulator.core import Caller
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
    session = chief_launch.Session.select(home)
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
    session = chief_launch.Session.select(home, resume=token)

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


@pytest.mark.parametrize(("option", "listing", "process", "status", "source"), [
    ("--continue", "background", "", "running", "claude_agents"),
    ("--resume", "background", "", "running", "claude_agents"),
    ("--resume", "interactive", "", "running", "claude_agents"),
    ("--continue", "other", "", "not_running", "claude_agents"),
    ("--resume", "[]", "", "not_running", "claude_agents"),
    ("--continue", "unsupported", "transcript", "running", "ps"),
    ("--resume", "{}", "uuid", "running", "ps"),
    ("--continue", "[{}]", "other", "not_running", "ps"),
    ("--continue", "", "", "unknown", None),
])
def test_resume_checks_selected_session(tmp_path, monkeypatch, capsys, option, listing, process, status, source):
    home = tmp_path / "review"
    cfg, _ = config.init(home / "config.toml", project_name="project")
    monkeypatch.delenv("SM_HOME", raising=False)
    monkeypatch.setenv("SM_ROOT", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    cwd = home / "chief-code"
    sid = str(uuid4())
    projects = tmp_path / "Claude data/projects"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(projects.parent))
    transcript = projects / re.sub(r"[^a-zA-Z0-9]", "-", str(cwd)) / f"{sid}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(json.dumps({"type": "user", "cwd": str(cwd)}) + "\n")
    job_id = "12ab34cd"
    private = "PRIVATE-probe-output"
    commands = []
    probes = []

    def probe(argv, **kwargs):
        probes.append(argv)
        if argv == ["claude", "agents", "--json"]:
            if listing in ("other", "background", "interactive"):
                return json.dumps([{"kind": "interactive" if listing == "interactive" else "background",
                                    "sessionId": str(uuid4()) if listing == "other" else sid,
                                    "id": job_id, "name": private}])
            return listing
        if "ucomm=,args=" in argv:
            assert "-e" not in argv and "-E" not in argv
            return {
                "transcript": f"claude /bin/claude --resume {transcript} --system-prompt-snapshot off {private}",
                "uuid": f"2.1.330 /path/to/claude/versions/2.1.330 --session-id={sid} {private}",
                "other": (f"sm sm chief --resume {sid}\nclaude claude --resume {sid}0 {private}\n"
                          f"claude claude --resume {sid} --fork-session\n"
                          f"claude claude --resume /other/file --add-dir /scratch/{sid}.jsonl"),
                "": "",
            }[process]
        return ""  # Version probe and parent names.

    monkeypatch.setattr(chief_launch, "_probe", probe)
    monkeypatch.setattr(cli, "_interactive", lambda argv: commands.append(argv) or 0)
    args = [option, sid] if option == "--resume" else [option]
    result = cli.main(["-i", "review", "chief", *args])
    out = capsys.readouterr()
    record = cli._core(cfg).chief_launch(Caller.for_role("chief"))
    assert record["session_id"] == sid and record["running_session_check"] == {"status": status, "source": source}
    assert private not in json.dumps(record) + out.out + out.err + (home / "commands.jsonl").read_text()
    assert any("ucomm=,args=" in argv for argv in probes) == (source != "claude_agents")
    if status == "running":
        assert result == 1 and commands == [] and not (home / "mcp-chief.json").exists()
        assert f"chief conversation {sid} is still running" in out.err
        if listing == "interactive":
            assert "/exit" in out.err
        else:
            assert "in the background" in out.err
            assert f"claude stop {job_id if listing == 'background' else sid}" in out.err
        assert "sm -i review chief --continue" in out.err and "claude attach" in out.err and "--fork-session" in out.err
    else:
        assert result == 0 and len(commands) == 1
        assert commands[0][-4:] == ["--resume", sid if option == "--resume" else str(transcript),
                                    "--system-prompt-snapshot", "off"]


def test_host_timing_samples_are_recent_local_durations_only(tmp_path, monkeypatch):
    from shape_manipulator import chief_timing

    monkeypatch.setattr(chief_timing.time, "monotonic", lambda: 120.)
    chief_timing.sample(tmp_path, "stopped_status", 119.75, service_start=119.5)
    monkeypatch.setattr(chief_timing.time, "monotonic", lambda: 121.)
    chief_timing.sample(tmp_path, "host_connect", 120.25)
    timings = chief_timing.Timings(120.5)
    timings.opening(tmp_path)
    assert timings.ms == {"service_access": 250, "stopped_status": 250, "host_connect": 750}

    # Another launch cannot claim the earlier kick or an old status sample.
    later = chief_timing.Timings(140.)
    later.opening(tmp_path)
    assert not later.ms
    (tmp_path / ".chief-stopped_status").write_text('["private",120.0,null]')
    (tmp_path / ".chief-host_connect").unlink()
    (tmp_path / ".chief-host_connect").symlink_to("missing")
    invalid = chief_timing.Timings(120.5)
    invalid.opening(tmp_path)
    assert not invalid.ms
