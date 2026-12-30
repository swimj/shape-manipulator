"""CLI dispatch writes private, best-effort operational history beside the event store."""

import json
import os
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest

from shape_manipulator import cli, command_log, config, upgrade
from shape_manipulator.store import Store


def test_commands_record_completion_in_selected_instance(capsys):
    for name in ("a", "b"):
        assert cli.main(["init", name]) == 0
    a, b = (config.root() / name for name in ("a", "b"))
    assert cli.main(["-i", "b", "config", "merge_policy", "auto"]) == 0
    assert cli.main(["-i", "b", "wiki-rebuild", "--yes"]) == 2
    assert cli.main(["-i", "b", "verify"]) == 0
    assert cli.main(["-i", "b", "rebuild-index"]) == 0
    assert cli.main(["-i", "b", "wiki-unwrap", "--yes"]) == 0
    assert Store(b / "state.db").max_seq() == 0
    capsys.readouterr()
    assert cli.main(["-i", "b", "call", "command_history", "limit=2"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [row["command"] for row in rows] == ["wiki-unwrap", "rebuild-index"]
    failed, = command_log.recent(b, "wiki-rebuild", 1)
    assert failed["exit_code"] == 2 and failed["error"] == "--yes requires --apply"
    update, = command_log.recent(b, "config", 1)
    assert update["args"] == {"key": "merge_policy", "value": "auto"}
    assert update["exit_code"] == 0 and update["error"] is None and update["duration_s"] >= 0
    assert datetime.fromisoformat(update["ts"]).tzinfo == UTC
    assert [r["command"] for r in command_log.recent(a, None, 50)] == ["init"]
    assert (b / command_log.FILENAME).stat().st_mode & 0o777 == 0o600


def test_arguments_and_errors_cannot_echo_secrets(tmp_path, monkeypatch, capsys):
    home = tmp_path / "instance"
    monkeypatch.setenv("SM_HOME", str(home))
    config.init(home / "config.toml")
    # A generated token can start with "-", which argparse treats as an option.
    secret = "test-chief-token"
    monkeypatch.setitem(config.EFFORT_GUIDES, secret, "Test model")
    with config.edit_config(home / "config.toml") as doc:
        doc["roles"]["chief"] = secret
        doc["implementer"] = {"model": "demo", "reasoning_effort": "low", "service_tier": "default"}
    assert cli.main(["add", "Bearer", secret]) == 0
    assert cli.main(["call", "intake_add", "--json", json.dumps({"text": secret})]) == 0
    assert cli.main(["call", "intake_add", f"text={secret}"]) == 0
    assert cli.main(["mcp-config", "chief", "--run-id", secret, "--name", secret]) == 0
    assert cli.main(["config", "--offline", "implementer.model", secret]) == 0
    assert cli.main(["rebase", secret]) == 2
    with pytest.raises(SystemExit, match=secret):
        cli.main(["call", "intake_add", secret])
    assert secret in capsys.readouterr().out
    log = (home / command_log.FILENAME).read_text()
    assert secret not in log
    assert command_log.REDACTED in log
    rows = command_log.recent(home, None, 20)
    assert len(rows) == 7 and rows[0]["exit_code"] == 1 and rows[0]["error"]
    assert rows[1]["exit_code"] == 2 and rows[1]["args"]["packet"] == command_log.REDACTED
    assert rows[4]["args"]["handle"] == "intake_add"

    # argparse may echo the rejected value on stderr, including an invalid choice.
    with pytest.raises(SystemExit) as exc:
        cli.main(["config", secret, "value"])
    assert exc.value.code == 2 and secret in capsys.readouterr().err
    assert secret not in (home / command_log.FILENAME).read_text()
    invalid = command_log.recent(home, "config", 1)[0]
    assert invalid["exit_code"] == 2 and invalid["error"] == "Invalid command arguments"


def test_upgrade_records_global_result_for_each_instance(monkeypatch):
    a, b = (config.root() / name for name in ("a", "b"))
    for home in a, b:
        config.init(home / "config.toml")
    monkeypatch.setattr(upgrade, "version", lambda _: "1.0.0")
    monkeypatch.setattr(upgrade, "latest_tag", lambda: "v1.0.0")
    monkeypatch.setattr(upgrade, "_prepare", lambda home, **kw: int(home == a))
    assert cli.main(["upgrade"]) == 1
    for home in a, b:
        row, = command_log.recent(home, None, 20)
        assert row["command"] == "upgrade" and row["exit_code"] == 1 and row["error"]


@pytest.mark.parametrize("argv", [
    ["check-shaper"], ["tick", "shaper"], ["record-chief"], ["harvest", "--once"], ["dispatch", "--once"],
    ["heartbeat"], ["snapshot"], ["snapshot", "--wiki"], ["serve"], ["wiki-rebuild", "--scheduled"], ["instances"],
])
def test_background_commands_skip_history(argv, tmp_path, monkeypatch):
    monkeypatch.setenv("SM_HOME", str(tmp_path))
    config.init(tmp_path / "config.toml")
    monkeypatch.setattr(cli, "_run", lambda args: 0)
    assert cli.main(argv) == 0
    assert not (tmp_path / command_log.FILENAME).exists()


def test_logging_failure_preserves_stdout_stderr_and_status(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SM_HOME", str(tmp_path))
    config.init(tmp_path / "config.toml")
    # Both an actual I/O failure and an unexpected recorder exception are immaterial.
    (tmp_path / command_log.FILENAME).mkdir()
    for attempt in range(2):
        if attempt:
            def broken(*args):
                raise RuntimeError("logger unavailable")
            monkeypatch.setattr(command_log, "record", broken)
        assert cli.main(["config", "merge_policy", "auto"]) == 0
        assert capsys.readouterr() == ("project.merge_policy = auto\n", "")
        assert cli.main(["wiki-rebuild", "--yes"]) == 2
        assert capsys.readouterr() == ("", "error: --yes requires --apply\n")


def test_rotation_filter_and_recovery(tmp_path, monkeypatch):
    config.init(tmp_path / "config.toml")
    assert command_log.recent(tmp_path, None, 20) == []
    path = tmp_path / command_log.FILENAME

    def append(i):
        line = json.dumps({"command": "odd" if i % 2 else "even", "i": i}).encode() + b"\n"
        command_log._append(tmp_path, line)

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(append, range(40)))
    assert sorted(r["i"] for r in command_log.recent(tmp_path, None, 50)) == list(range(40))
    monkeypatch.setattr(command_log, "MAX_BYTES", 95)
    for i in range(40, 55):
        append(i)
    assert all(p.stat().st_size <= 95 for p in tmp_path.glob("commands.jsonl*"))
    rows = command_log.recent(tmp_path, "odd", 2)
    assert [row["i"] for row in rows] == [53, 51]
    with path.open("ab") as f:
        f.write(b'{"')
    append(55)
    assert command_log.recent(tmp_path, None, 1) == [{"command": "odd", "i": 55}]


def test_interactive_session_keeps_output_and_exit_status(tmp_path, monkeypatch):
    home = tmp_path / "instance"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SM_HOME", str(home))
    config.init(home / "config.toml")
    client = tmp_path / "claude"
    client.write_text('#!/bin/sh\nprintf "session stdout\\n"\nprintf "session stderr\\n" >&2\nexit 17\n')
    client.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    result = subprocess.run([sys.executable, "-m", "shape_manipulator.cli", "chief"], capture_output=True, text=True)
    assert (result.returncode, result.stdout, result.stderr) == (17, "session stdout\n", "session stderr\n")
    row, = command_log.recent(home, None, 20)
    assert row["command"] == "chief" and row["exit_code"] == 17 and row["error"]

    client.write_text("#!/bin/sh\nkill -TERM $$\n")
    result = subprocess.run([sys.executable, "-m", "shape_manipulator.cli", "chief"], capture_output=True, text=True)
    assert (result.returncode, result.stdout, result.stderr) == (-signal.SIGTERM, "", "")
    assert command_log.recent(home, "chief", 1)[0]["exit_code"] == 128 + signal.SIGTERM
