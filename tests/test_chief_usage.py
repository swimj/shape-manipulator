import json
import os
import re
import sqlite3
from pathlib import Path
from uuid import uuid4

import pytest

from shape_manipulator import chief_attach, chief_usage, cli, config, overview
from shape_manipulator.core import Caller, Core
from shape_manipulator.store import Store


def transcript(projects, cwd, name="session"):
    slug = re.sub(r"[^a-zA-Z0-9]", "-", str(cwd))
    directory = projects / (slug if len(slug) <= 200 else slug[:200] + "-hash")
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{name}.jsonl"


@pytest.fixture
def instance(tmp_path, monkeypatch):
    home = tmp_path / ".sm" / "two words"
    claude = tmp_path / ".claude"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SM_HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    cfg, _ = config.init(home / "config.toml", project_name="trial")
    store = Store(cfg.db_path)
    yield store, home, claude / "projects"
    store.close()


def append(path, *rows):
    with path.open("ab") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False).encode() + b"\n")


def tool(id, name, **args):
    return {"type": "tool_use", "id": id, "name": name, "input": args}


def response(id, second, cwd, *blocks, output=20, model="claude-opus-5-5"):
    return {"type": "assistant", "cwd": str(cwd), "timestamp": f"2026-11-27T12:00:{second:02}Z",
            "message": {"id": id, "model": model, "content": list(blocks), "usage": {
                "input_tokens": 100, "output_tokens": output, "cache_read_input_tokens": 1000,
                "cache_creation_input_tokens": 30, "cache_creation": {"ephemeral_1h_input_tokens": 10},
            }}}


def test_hourly_chief_runs_and_resumed_transcript(instance, capsys):
    store, home, projects = instance
    cwd, memory = home / "chief-code", home / "chief-code/memory"
    slot = cwd / ".checkout-a"
    slot.mkdir(parents=True)
    memory.mkdir()
    (cwd / "current").symlink_to(slot)
    (slot / "notes").symlink_to(memory)
    path = transcript(projects, cwd)

    read = tool("read", "Read", file_path="current/spec.md")
    first = response("m1", 4, cwd, read)
    append(path, {"type": "user", "cwd": str(cwd), "timestamp": "2026-11-27T12:00:00Z"},
           first, response("m1", 5, cwd, tool("search", "Grep", path=str(cwd / "current")),
                           tool("default", "Glob"), tool("memory", "Read", file_path=str(memory / "é.md")),
                           tool("link", "Read", file_path="current/notes/é.md"),
                           tool("memory-search", "Grep", path="memory"), tool("wiki", "mcp__sm__wiki_read")))
    original = path.read_bytes()
    assert cli.main(["record-chief"]) == 0
    event, = store.events(kinds=["run_recorded"])
    p = event.payload
    assert event.kind == "run_recorded" and event.actor == f"chief:{p['run_id']}"
    assert [p[k] for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")] == [100, 20, 1000, 30]
    assert (p["num_turns"], p["duration_s"], p["code_reads"]) == (1, 5, 3)
    assert p["cost_usd"] == pytest.approx((400 + 400 + 200 + 20 * 5 + 10 * 8) / 1_000_000)
    assert p["cost_source"] == "model_price_estimate" and p["through_offset"] == len(original)
    assert path.read_bytes() == original
    assert chief_usage.record(store, home) == 0
    assert cli.main(["runs"]) == 0 and "code reads 3" in capsys.readouterr().out

    # A later block finishes the same response. Its repeated tool and input tokens are already accounted for.
    append(path, response("m1", 7, cwd, read, tool("another", "Read", file_path=".checkout-a/file"), output=25))
    assert chief_usage.record(store, home) == 1
    second = store.events(kinds=["run_recorded"])[-1].payload
    assert [second[k] for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")] == [0, 5, 0, 0]
    assert (second["num_turns"], second["duration_s"], second["code_reads"]) == (0, 2, 1)
    assert second["from_offset"] == len(original) and second["cost_usd"] == pytest.approx(.0001)

    resumed = transcript(projects, cwd, "resumed")
    append(resumed, first, response("m2", 10, cwd, tool("g", "Glob", path="current/src")))
    assert chief_usage.record(store, home) == 1
    third = store.events(kinds=["run_recorded"])[-1].payload
    assert (third["transcript"], third["from_offset"], third["num_turns"], third["code_reads"]) == (resumed.name, 0, 1, 1)
    assert third["duration_s"] == 0  # copied history supplies no new elapsed time
    core = Core(store)
    totals, = core.status(Caller.for_role("chief"))["runs"]["totals_by_role"]
    assert totals["code_reads"] == 5 and totals["output_tokens"] == 45
    assert [r["code_reads"] for r in overview.snapshot(config.load())["runs"]] == [1, 1, 3]
    assert store.verify() == []
    store.rebuild_index()
    assert chief_usage.record(store, home) == 0 and len(store.events(kinds=["run_recorded"])) == 3


@pytest.mark.parametrize("trailing", [b'{"type":"assistant"', b'{}', b'\xff\n', b'bad json\n', b'null\n'])
def test_retry_from_last_good_byte(instance, trailing):
    store, home, projects = instance
    memory = home / "chief-memory"
    path = transcript(projects, memory)
    append(path, response("m1", 0, memory, tool("default", "Grep")))
    offset = path.stat().st_size
    with path.open("ab") as stream:
        stream.write(trailing)
    assert chief_usage.record(store, home) == 1
    first, = store.events(kinds=["run_recorded"])
    assert first.payload["through_offset"] == offset and first.payload["code_reads"] == 0
    assert chief_usage.record(store, home) == 0
    assert store.query_one("SELECT byte_offset FROM chief_transcript_cursors")[0] == offset
    # The transcript writer finishes or repairs the final line.
    with path.open("rb+") as stream:
        stream.truncate(offset)
    append(path, response("m2", 2, memory, tool("memory", "Read", file_path="README.md")))
    assert chief_usage.record(store, home) == 1
    assert store.events(kinds=["run_recorded"])[-1].payload["from_offset"] == offset


def test_cursor_and_run_commit_together(instance):
    store, home, projects = instance
    memory = home / "chief-memory"
    append(transcript(projects, memory), response("m1", 0, memory))
    store.conn.execute("""CREATE TEMP TRIGGER fail BEFORE INSERT ON chief_transcript_cursors
                          BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        chief_usage.record(store, home)
    assert store.events() == [] and not store.query("SELECT * FROM chief_usage_receipts")
    store.conn.execute("DROP TRIGGER fail")
    assert chief_usage.record(store, home) == 1 and chief_usage.record(store, home) == 0


def test_live_writer_finishes_line_after_cursor_check(instance):
    store, home, projects = instance
    cwd = home / "chief-code"
    path = transcript(projects, cwd)
    append(path, {"type": "user", "cwd": str(cwd), "timestamp": "2026-11-27T12:00:01Z"})
    offset = path.stat().st_size
    line = json.dumps(response("réponse", 5, cwd), ensure_ascii=False).encode() + b"\n"
    split = line.index("é".encode()) + 1
    with path.open("ab") as writer:
        writer.write(line[:split])
        writer.flush()
        assert chief_usage.record(store, home) == 0
        assert store.query_one("SELECT byte_offset FROM chief_transcript_cursors")[0] == offset
        writer.write(line[split:])
    assert chief_usage.record(store, home) == 1
    assert store.events(kinds=["run_recorded"])[0].payload["duration_s"] == 4


def test_only_chief_sessions_in_either_mode(instance):
    store, home, projects = instance
    code, memory = home / "chief-code", home / "chief-memory"
    other = home.parent / "two-words" / "chief-code"  # same sanitized spelling
    append(transcript(projects, other, "other"), response("other", 1, other))
    nested = transcript(projects, code).parent / "session" / "subagents"
    nested.mkdir(parents=True)
    append(nested / "agent.jsonl", response("subagent", 1, code))
    append(transcript(projects, code), response("chief", 1, code))
    append(transcript(projects, memory), response("chief2", 2, memory, tool("g", "Glob"), model="new-model"))
    assert chief_usage.record(store, home) == 2
    wiki = store.events(kinds=["run_recorded"])[-1].payload
    assert wiki["cost_usd"] is None and wiki["cost_source"] == "unknown_model"
    assert wiki["input_tokens"] == 100 and wiki["code_reads"] == 0


def test_stopped_tab_status_ignores_terminal_conversations(instance, capsys):
    _, home, projects = instance

    def status():
        assert cli.main(["chief-host", "--status"]) == 0
        return json.loads(capsys.readouterr().out)

    stopped = {"type": "status", "running": False}
    assert status() == stopped
    path = transcript(projects, home / "chief-code", str(uuid4()))
    append(path, {"type": "user", "cwd": str(home / "chief-code"), "entrypoint": "cli"})
    assert status() == stopped

    end = {"session": str(uuid4()), "stream": str(uuid4()), "reason": "upgrade"}
    record = home / chief_attach.LAST_END
    record.touch(mode=0o600)
    record.write_bytes(chief_attach.encode(end))
    os.utime(record, (20, 20))
    os.utime(path, (30, 30))
    assert chief_usage.latest_conversation(home) == path
    expected_end = {**end, "deliberate_stop": False}
    assert status() == {**stopped, **expected_end}
    assert chief_attach.last_end(home) == expected_end


def test_continue_across_memory_migration(instance):
    _, home, projects = instance
    legacy, workspace = home / "chief-memory", home / "chief-code"
    cfg = config.load()

    def session(cwd, name, stamp, entrypoint="cli"):
        path = transcript(projects, cwd, name)
        append(path, {"type": "agent-setting", "agentSetting": "chief"},
               {"type": "user", "cwd": str(cwd), "entrypoint": entrypoint})
        os.utime(path, (stamp, stamp))
        return path

    def launch(**kwargs):
        from shape_manipulator.chief_launch import Session

        _, argv, _ = cli.chief_command(cfg, home, session=Session.select(home, **kwargs))
        settings = json.loads(argv[argv.index("--settings") + 1])
        target = Path(argv[argv.index("--resume") + 1])
        uploads = Path.home() / ".claude/uploads" / target.stem
        assert settings["permissions"]["additionalDirectories"] == [
            str(uploads), str(home / "handins"), str(workspace / "memory")]
        return argv[argv.index("--append-system-prompt") + 2:]

    old = session(legacy, str(uuid4()), 20)
    session(legacy, "noninteractive", 30, entrypoint="sdk-cli")
    session(home.parent / "two-words/chief-memory", "other-instance", 40)  # Same Claude project slug.
    current = session(workspace, str(uuid4()), 10)
    assert launch(continue_session=True) == ["--resume", str(old), "--system-prompt-snapshot", "off"]
    assert launch(resume=current.stem) == ["--resume", current.stem, "--system-prompt-snapshot", "off"]
    hosted = session(workspace / ".shell", str(uuid4()), 45, entrypoint="sdk-py")
    other = transcript(projects, workspace, str(uuid4()))
    append(other, {"type": "user", "cwd": str(workspace), "entrypoint": "sdk-py"})
    assert launch(continue_session=True) == ["--resume", str(hosted), "--system-prompt-snapshot", "off"]
    os.utime(current, (50, 50))
    assert launch(continue_session=True) == ["--resume", str(current), "--system-prompt-snapshot", "off"]


@pytest.mark.parametrize("mode", ["chief-code", "chief-code/.shell", "chief-memory"])
def test_investigator_transcript_counts_separately_in_chief_totals(instance, mode):
    store, home, projects = instance
    cwd = home / mode
    path = transcript(projects, cwd)
    append(path, response("chief", 1, cwd, tool("search", "Grep")))
    nested = path.with_suffix("") / "subagents"
    nested.mkdir(parents=True)
    sidechain = nested / "agent-123.jsonl"
    read = tool("read", "Read", file_path=str(home / "chief-code/current/readme"))
    append(sidechain, response("research", 2, cwd, read))
    meta = sidechain.with_suffix(".meta.json")
    meta.write_text("{")
    assert chief_usage.record(store, home) == 1  # Metadata may appear after transcript lines.
    searches = int(mode != "chief-memory")
    assert store.events(kinds=["run_recorded"])[-1].payload["code_reads"] == searches
    meta.write_text(json.dumps({"agentType": "investigator"}))
    assert chief_usage.record(store, home) == 1
    e = store.events(kinds=["run_recorded"])[-1]
    assert (e.subject, e.payload["role"], e.payload["transcript"]) == ("investigator", "chief", sidechain.name)
    assert (e.payload["code_reads"], e.payload["input_tokens"], e.payload["num_turns"]) == (1, 100, 1)
    append(sidechain, response("research", 3, cwd, read, output=25))
    assert chief_usage.record(store, home) == 1 and chief_usage.record(store, home) == 0
    total, = Core(store).status(Caller.for_role("chief"))["runs"]["totals_by_role"]
    assert (total["input_tokens"], total["output_tokens"], total["code_reads"]) == (2260, 45, 1 + searches)
    assert store.verify() == []


def test_long_project_directory(instance):
    store, home, projects = instance
    home = home / ("a" * 180)
    for mode in ("chief-code", "chief-memory"):
        cwd = home / mode
        append(transcript(projects, cwd, mode), response(mode, 1, cwd, tool(mode, "Grep")))
    assert chief_usage.record(store, home) == 2
    assert sorted(e.payload["code_reads"] for e in store.events(kinds=["run_recorded"])) == [0, 1]


def test_launch_settings_follow_resume_and_transcript_model(instance, monkeypatch):
    from shape_manipulator import chief_launch

    store, home, projects = instance
    cfg = config.load()
    session = chief_launch.Session.select(home)
    cwd = home / "chief-code"
    path = transcript(projects, cwd, session.id)
    timestamps = iter(["2026-11-27T12:00:00Z", "2026-11-27T12:00:05Z"])
    monkeypatch.setattr(chief_launch, "now_iso", lambda: next(timestamps))
    for effort in ("medium", "high"):
        cfg.policy["chief_effort"] = effort
        chief_launch.record(cfg, home, session, True, None, None, chief_launch.SessionCheck("not_checked"))
        session = chief_launch.Session.select(home, resume=session.id)
    first = response("one", 2, cwd)
    append(path, first, response("two", 6, cwd, model="claude-sonnet-5-5"), first)
    with config.edit_config(home / "config.toml") as doc:
        doc["policy"]["chief_effort"] = "max"
    assert chief_usage.record(store, home) == 2
    assert [(e.payload["agent"], e.payload["model"], e.payload["effort"]) for e in store.events(kinds=["run_recorded"])] == [
        ("claude", "claude-opus-5-5", "medium"), ("claude", "claude-sonnet-5-5", "high")]
    store.rebuild_index()
    assert chief_usage.record(store, home) == 0 and store.verify() == []
