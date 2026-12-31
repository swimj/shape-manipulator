"""Join packet threads and retry waiting plans in disposable instances."""

import json
import os
import pty
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
import tomlkit

from shape_manipulator import chief_events, cli, codex_app, config, dispatch, implementer
from shape_manipulator.overview import snapshot

from test_dispatch_harvest import CHIEF, FakeGh, propose
from test_research_threads import instance
from test_research_turn import CODEX, SM, provider, terminal, tool_calls, wait_for


@pytest.fixture
def waiting_plan(instance, archive_codex):
    cfg, core = instance
    pid = propose(core, "attached")
    core.packet_decide(CHIEF, pid, "go")
    core.store.append("run_started", actor="dispatcher", subject=pid, payload={
        "run_id": "planning", "thread_id": "thread", "worktree": cfg.project["repo_path"],
        "model": "planned", "reasoning_effort": "high", "service_tier": "priority",
    })
    core.store.append("run_blocked", actor="dispatcher", subject=pid, payload={
        "stop_reason": "plan_ready", "turn_id": "plan", "question": "The plan. Which order?",
    })
    return core._packet(pid)


def assert_waiting(cfg, core, plan, error):
    retry = cfg.attach_command(plan["handle"])
    assert "still waiting in Needs you" in error and retry in error
    assert core._packet(plan["id"]) == plan
    assert not core.store.events(kinds=["run_joined"])
    assert core.status(CHIEF, peek=True)["ready_for_you"][0]["plan"] == plan["question"]
    board = cli.board(cfg, core.store, cfg.instance_dir)
    assert "Needs you · attached plan ready to join" in board and retry in board
    packet, = snapshot(cfg)["packets"]
    assert packet["question"] == plan["question"] and packet["attach_command"] == retry
    seq = plan["blocked_seq"]
    page = chief_events.notice_page(cfg, seq, 10)
    assert page["waiting_seqs"] == [row["seq"] for row in page["needs_you"]] == [seq]
    assert page["notices"] == []
    assert core.store.verify() == []


def test_spawn_failure_keeps_the_same_plan_and_retry_settings(instance, waiting_plan, archive_codex):
    cfg, core = instance
    command = [*SM, "attach", waiting_plan["handle"]]
    executable = archive_codex / "codex"
    working = executable.read_text()
    # Keep execvp from falling through to a real installation after ENOENT.
    (archive_codex / "git").symlink_to(shutil.which("git"))
    executable.write_text("#!/no/such/interpreter\n")  # Passes which(), fails in Popen.
    failed = subprocess.run(command, env={**os.environ, "PATH": str(archive_codex)},
                            capture_output=True, text=True, timeout=10)
    assert failed.returncode == 2
    assert_waiting(cfg, core, waiting_plan, failed.stderr)

    core.store.rebuild_index()
    executable.write_text(working)
    retry = subprocess.run(command, capture_output=True, text=True, check=True, timeout=10)
    assert retry.stdout.splitlines()[-1] == "thread"
    assert not any(key in retry.stdout for key in ("model=", "model_reasoning_effort=", "service_tier="))
    assert core._packet(waiting_plan["id"])["joined"]
    assert core.store.verify() == []


@pytest.mark.parametrize("key", ["sandbox_workspace_write.network_access", "sandbox_workspace_write.writable_roots"])
def test_rejected_override_keeps_plan_without_turn_inspection(instance, waiting_plan, archive_codex, key):
    cfg, core = instance
    command = [*SM, "attach", waiting_plan["handle"]]
    rejected = archive_codex / "reject"
    rejected.write_text(key)
    master, slave = pty.openpty()
    try:
        # Unknown history normally consumes the plan in a terminal. An option
        # rejection is conclusive even if the app-server can't verify the turn.
        failed = subprocess.run(command, stdin=slave, stdout=slave, stderr=subprocess.PIPE, text=True, timeout=10)
    finally:
        os.close(slave)
        os.close(master)
    assert failed.returncode == 2 and key in failed.stderr and "compatible Codex CLI" in failed.stderr
    assert "private diagnostic" not in failed.stderr
    assert_waiting(cfg, core, waiting_plan, failed.stderr)
    rejected.unlink()
    subprocess.run(command, check=True, capture_output=True, timeout=10)
    assert core._packet(waiting_plan["id"])["joined"]
    assert len(core.store.events(kinds=["run_joined"])) == 1 and core.store.verify() == []


@pytest.mark.parametrize("latest", ["plan", "continued", None])
def test_quick_error_in_terminal_checks_the_latest_turn(instance, waiting_plan, archive_codex, latest):
    cfg, core = instance
    executable = archive_codex / "codex"
    executable.write_text(f"""#!{sys.executable}
import json, sys
if sys.argv[1] == "resume":
    sys.exit(13)
latest = {latest!r}
if not latest:
    sys.exit(1)  # History unavailable.
for line in sys.stdin:
    req = json.loads(line)
    if "id" not in req:
        continue
    result = {{}}
    if req["method"] == "thread/turns/list":
        assert req["params"]["threadId"] == "thread"
        result = {{"data": [{{"status": "completed", "id": latest}}]}}
    print(json.dumps({{"id": req["id"], "result": result}}), flush=True)
""")
    master, slave = pty.openpty()
    try:
        failed = subprocess.run([*SM, "attach", waiting_plan["handle"]], stdin=slave, stdout=slave,
                                stderr=subprocess.PIPE, text=True, timeout=10)
    finally:
        os.close(slave)
        os.close(master)
    assert failed.returncode == 13
    if latest == "plan":
        assert_waiting(cfg, core, waiting_plan, failed.stderr)
    else:
        assert core._packet(waiting_plan["id"])["joined"]
        assert "still waiting" not in failed.stderr


def test_competing_attach_and_late_error_leave_the_live_session_joined(instance, waiting_plan, archive_codex):
    cfg, core = instance
    command = [*SM, "attach", waiting_plan["handle"]]
    (archive_codex / "codex").write_text('#!/bin/sh\necho "$@"\nread line\nexit 17\n')
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as first:
        try:
            initial = first.stdout.readline()
            assert "sandbox_workspace_write.network_access=true" in initial and "model=" not in initial
            # A second terminal can open before the first exits. It must see
            # the join under the lock and leave the thread settings alone.
            second = subprocess.run(command, input="", capture_output=True, text=True, timeout=10)
            assert second.returncode == 17 and second.stdout == initial
            assert "still waiting" not in second.stderr
            assert first.poll() is None and core._packet(waiting_plan["id"])["joined"]
        finally:
            _, stderr = first.communicate("\n", timeout=10)
    assert first.returncode == 17 and "still waiting" not in stderr
    assert not core.status(CHIEF, peek=True)["ready_for_you"]
    assert core.store.verify() == []


@pytest.mark.parametrize("merged", [False, True])
def test_harvest_during_failed_launch_keeps_its_outcome(instance, waiting_plan, archive_codex, merged):
    _, core = instance
    pid = waiting_plan["id"]
    (archive_codex / "codex").write_text('#!/bin/sh\necho starting\nread line\nexit 1\n')
    with subprocess.Popen([*SM, "attach", pid], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as client:
        assert client.stdout.readline().strip() == "starting"
        core.store.append("pr_opened", actor="harvester", subject=pid, payload={"pr_url": "https://gh/pr/1"})
        if merged:
            core.store.append("packet_merged", actor="harvester", subject=pid)
        outcome = core._packet(pid)
        _, stderr = client.communicate("\n", timeout=10)
    assert client.returncode == 1 and "still waiting" not in stderr
    assert core._packet(pid) == outcome and not core.store.events(kinds=["run_joined"])
    assert core.store.verify() == []


@CODEX
def test_archived_handoff_restores_settings_and_git_access(instance, provider, codex_config):
    _, core = instance
    requests, progress, release = provider
    (codex_config.parent / "AGENTS.md").write_text("Always say PERSONAL_GLOBAL_5682.")
    personal = tomlkit.loads(codex_config.read_text())
    del personal["notify"]
    # Simulate an initialized CLI. On first use Codex saves its screen reader check.
    personal["tui"] = {"screen_reader_detection_done": True}
    personal.update(model="gpt-6.1-terra", model_reasoning_effort="medium", service_tier="default")
    codex_config.write_text(tomlkit.dumps(personal))
    with config.edit_config(config.home() / "config.toml") as doc:
        doc["implementer"]["service_tier"] = "priority"
    cfg = config.load()
    pid = propose(core, "handoff")
    core.packet_decide(CHIEF, pid, "go")
    progress.set()
    release.set()
    dispatch.dispatch_once(cfg, core.store, cfg.instance_dir, cmd=FakeGh())
    assert "PERSONAL_GLOBAL_5682" in json.dumps(requests[0])
    started, = core.store.events(kinds=["run_started"])
    run = started.payload
    assert (run["model"], run["reasoning_effort"], run["service_tier"]) == ("gpt-6.3-astra", "medium", "priority")
    worktree = Path(run["worktree"])
    codex_app.set_thread_archived(implementer.app_server_argv(cfg), worktree, run["thread_id"], archived=True)
    with config.edit_config(cfg.instance_dir / "config.toml") as doc:
        doc["implementer"] = {"model": "gpt-6.1-terra", "reasoning_effort": "low", "service_tier": "default"}

    before = codex_config.read_bytes()
    count = len(requests)
    with terminal(f"sm attach {pid}") as (expect, send):
        expect(b"Findings789")
        send(b"Continue123")
        time.sleep(0.3)
        send(b"\r")
        expect(b"state=done")
    assert codex_config.read_bytes() == before
    joined = requests[count]
    assert joined["model"] == run["model"] and joined["reasoning"]["effort"] == run["reasoning_effort"]
    assert joined["service_tier"] == run["service_tier"]
    # Inspect the resumed turn even where macOS disallows a nested sandbox.
    rollout, = (codex_config.parent / "sessions").rglob(f"*{run['thread_id']}*.jsonl")
    contexts = [r["payload"] for r in map(json.loads, rollout.read_text().splitlines()) if r["type"] == "turn_context"]
    assert len(contexts) >= 2
    policy = contexts[-1]["sandbox_policy"]
    assert policy["type"] == "workspace-write" and policy["network_access"] is True
    project = dispatch.Project.from_config(cfg, cfg.instance_dir)
    assert policy["writable_roots"] == [*project.git_writable_roots(worktree), str(cfg.instance_dir / "artifacts")]
    assert core._packet(pid)["joined"] and core.store.verify() == []


@CODEX
def test_attached_retry_and_rejoin_keep_thread_settings(instance, provider, codex_config):
    _, core = instance
    requests, progress, release = provider
    (codex_config.parent / "AGENTS.md").write_text("Always say PERSONAL_GLOBAL_5682.")
    personal = tomlkit.loads(codex_config.read_text())
    del personal["notify"]
    personal["tui"] = {"screen_reader_detection_done": True}
    defaults = {"model": "gpt-6.1-terra", "model_reasoning_effort": "medium", "service_tier": "priority"}
    personal.update(defaults)
    codex_config.write_text(tomlkit.dumps(personal))
    plan = {"model": "gpt-6.3-astra", "reasoning_effort": "high"}
    with config.edit_config(config.home() / "config.toml") as doc:
        doc["routes"] = {"complex": plan}
        doc["implementer"] = {"model": "gpt-6.1-terra", "reasoning_effort": "low", "service_tier": "default"}
    cfg = config.load()
    pid = propose(core, "attached")
    core.packet_decide(CHIEF, pid, "go", implementer=plan)
    progress.set()
    release.set()
    result = dispatch.dispatch_once(cfg, core.store, cfg.instance_dir, cmd=FakeGh())
    assert core._packet(pid)["stop_reason"] == "plan_ready", result
    assert "PERSONAL_GLOBAL_5682" in json.dumps(requests[0])
    started, = core.store.events(kinds=["run_started"])
    assert started.payload["requested_implementer"] == plan
    assert started.payload["requested_implementer"] == plan
    assert {key: started.payload[key] for key in plan} == plan
    assert started.payload["service_tier"] == "default"
    assert requests[0]["model"] == plan["model"] and requests[0]["reasoning"]["effort"] == "high"

    waiting = core._packet(pid)
    notes = cfg.instance_dir / "conversation-notes" / waiting["run_id"] / "notes.md"
    assert str(notes) in json.dumps(requests[0])
    before = codex_config.read_bytes()
    failed = subprocess.run([*SM, "attach", pid], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
    assert failed.returncode != 0
    assert "deprecated" not in failed.stderr
    assert_waiting(cfg, core, waiting, failed.stderr)
    lookup = (implementer.app_server_argv(cfg), Path(waiting["worktree"]), waiting["thread_id"], waiting["blocked_turn_id"])
    assert codex_app.still_at_plan(*lookup)
    with config.edit_config(cfg.instance_dir / "config.toml") as doc:
        del doc["routes"]["complex"]
        doc["implementer"]["service_tier"] = "priority"

    def ask(send, prompt):
        count = len(requests)
        send(prompt)
        time.sleep(0.3)
        send(b"\r")
        wait_for(lambda: len(requests) > count)
        return requests[-1]

    with terminal(f"sm attach {pid}") as (expect, send):
        expect(b"Findings789")
        wait_for(lambda: core._packet(pid)["joined"])
        joined = core._packet(pid)
        assert joined["state"] == "running" and not joined["question"] and not joined["stop_reason"]
        assert not core.status(CHIEF, peek=True)["ready_for_you"]
        page = chief_events.notice_page(cfg, waiting["blocked_seq"], 10)
        assert not page["needs_you"] and not page["waiting_seqs"] and not page["notices"]
        retry = ask(send, b"Continue123")
        assert "PERSONAL_GLOBAL_5682" in json.dumps(retry)
        assert retry["model"] == plan["model"] and retry["reasoning"]["effort"] == "high"
        assert retry.get("service_tier") is None
        expect(b"state=done")
        assert codex_config.read_bytes() == before
        send(b"/model")
        time.sleep(0.3)
        send(b"\r")
        expect(b"Select Model and Effort")
        send(b"\x1b[B\r")
        expect(b"Select Reasoning Level")
        send(b"\r")
        expect(b"gpt-")
        changed = ask(send, b"Change456")
        assert changed["model"] != plan["model"]
    assert not codex_app.still_at_plan(*lookup)

    # Restore unrelated personal defaults even if the TUI saved the selection globally.
    personal = tomlkit.loads(codex_config.read_text())
    personal.update(defaults)
    codex_config.write_text(tomlkit.dumps(personal))
    before = codex_config.read_bytes()
    with terminal(f"sm attach {pid}") as (expect, send):
        expect(b"Change456")
        later = ask(send, b"Rejoin789")
        assert str(notes) in json.dumps(later) and "Append in order" in json.dumps(later)
        assert later["model"] == changed["model"]
        assert later["reasoning"]["effort"] == changed["reasoning"]["effort"]
        expect(b"state=done")
    assert codex_config.read_bytes() == before
    assert core.store.verify() == []


@CODEX
@pytest.mark.parametrize("instance", ["outside_tmp"], indirect=True)
def test_handoff_shell_can_record_but_not_write_instance(instance, provider, tool_calls, codex_config):
    from test_research_turn import shell_output

    cfg, core = instance
    requests, progress, release = provider
    pid = propose(core, "handoff")
    core.packet_decide(CHIEF, pid, "go")
    outside = cfg.instance_dir / "outside"
    personal = tomlkit.loads(codex_config.read_text())
    del personal["notify"]
    codex_config.write_text(tomlkit.dumps(personal))
    repo = Path(__file__).resolve().parents[1]
    tool_calls[1] = "exec_command", {"cmd": f"""unset PYTEST_CURRENT_TEST
mkdir ops
cp '{repo}/ops/pytest_timings.py' ops/
cp '{repo}/conftest.py' .
echo 'def test_ok(): pass' > test_example.py
'{sys.executable}' -m pytest --confcutdir=. test_example.py
touch '{outside}'"""}
    progress.set()
    release.set()
    dispatch.dispatch_once(cfg, core.store, cfg.instance_dir, cmd=FakeGh())
    started, = core.store.events(kinds=["run_started"])
    assert not outside.exists()
    output = shell_output(requests)
    assert "1 passed" in output, output
    record, = (cfg.instance_dir / "artifacts/test-times").glob("*/run.json")
    meta = json.loads(record.read_text())
    assert meta["packet"] == pid and meta["run_id"] == started.payload["run_id"]
    assert meta["source"] == "agent" and meta["role"] == "implementer"
