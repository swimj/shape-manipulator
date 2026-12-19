import json
import os
import re
import sqlite3
from datetime import date
from pathlib import Path
from uuid import uuid4

import pytest

from shape_manipulator import chief_attach, chief_tokens, chief_usage, cli, config, overview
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
    assert status() == {**stopped, **end}
    assert chief_attach.last_end(home) == end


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


def result(tool_id, second, content):
    return {"type": "user", "timestamp": f"2026-11-27T12:00:{second:02}Z",
            "toolUseResult": {"stdout": "SECRET RAW " * 12000, "file": {"path": "/private/SECRET"}},
            "message": {"content": [{"type": "tool_result", "tool_use_id": tool_id, "content": content}]}}


def measured(mid, second, cwd, *blocks, reads=0, short=0, hour=0, uncached=10, output=20):
    row = response(mid, second, cwd, *blocks, output=output)
    row["message"]["usage"].update(input_tokens=uncached, cache_read_input_tokens=reads,
                                   cache_creation_input_tokens=short + hour, cache_creation={
                                       "ephemeral_1h_input_tokens": hour, "ephemeral_5m_input_tokens": short})
    return row


def boundary(trigger="manual"):
    return {"type": "system", "subtype": "compact_boundary", "uuid": "boundary",
            "timestamp": "2026-11-27T12:00:05Z",
            "compactMetadata": {"trigger": trigger, "preTokens": 99999, "postTokens": 88888}}


def test_tool_bytes_calls_and_cost(instance, capsys):
    store, home, projects = instance
    cwd = home / "chief-code"
    path = transcript(projects, cwd)
    preview = "<persisted-output>preview é…</persisted-output>"
    wiki = '{"items":[1,2]}'
    read = tool("t1", "Read", file_path="/private/SECRET")
    bash = tool("t2", "Bash", command="SECRET argument")
    append(path, measured("a", 0, cwd, read, bash, short=90, output=1))
    assert chief_usage.record(store, home) == 1
    append(path, measured("a", 1, cwd, read, bash, short=90),
           result("t1", 2, "é"), result("t2", 3, preview))
    assert chief_usage.record(store, home) == 1
    append(path, measured("b", 4, cwd, tool("t3", "mcp__sm__wiki_read"), reads=90, hour=100),
           result("t3", 5, [{"type": "text", "text": wiki}]),
           measured("c", 6, cwd, tool("t4", "Read"), reads=190, short=50, hour=50),
           result("t4", 7, "SECRET result"), measured("d", 8, cwd, reads=290, hour=100))
    chief_usage.record(store, home)
    seq = store.max_seq()
    report = chief_tokens.report(Path(store.path), 1, date(2026, 11, 27))
    calls = report["timeline"]
    assert [c["id"] for c in calls] == list("abcd")
    assert calls[0]["start_input"] == 100 and calls[0]["output"] == 20
    assert calls[0]["ts"] == "2026-11-27T12:00:00.000000Z"
    assert calls[2]["writes_5m"] == calls[2]["writes_1h"] == 50
    assert calls[2]["estimated_usd"] == pytest.approx((40 + 400 + 38 + 250 + 400) / 1e6)
    assert report["summary"] == pytest.approx(dict(
        calls=4, measured=4, priced=4, median_input=250, p90_input=400, cache_hit_share=.57,
        estimated_usd_per_call=(4 * 440 + 570 * .2 + 140 * 5 + 250 * 8) / 4e6))
    assert [(r["name"], r["bytes"], r["items"], r["session"], r["next_call"]) for r in report["results"]] == [
        ("Bash", len(preview.encode()), None, "session", "b"),
        ("mcp__sm__wiki_read", len(wiki), 2, "session", "c"),
        ("Read", 13, None, "session", "d"), ("Read", 2, None, "session", "b")]
    assert next(t for t in report["tools"] if t["name"] == "Read") == dict(
        name="Read", results=2, bytes=15, unknown_sizes=0)
    assert not chief_tokens.report(Path(store.path), 1, date(2026, 11, 28))["timeline"]
    payload = json.dumps([e.payload for e in store.events(kinds=["chief_context_measured"])])
    projection = str([tuple(row) for row in store.query("SELECT * FROM chief_context")])
    for secret in ("SECRET", "preview", "private", "stdout", "command", "file_path", str(path), "[1,2]"):
        assert secret not in payload + projection + json.dumps(report)
    assert cli.main(["chief-tokens", "--days", "0"]) == 2
    assert cli.main(["chief-tokens", "--days", "100000", "--calls"]) == 0
    text = capsys.readouterr().out
    assert "Known bytes" in text and "p90 400" in text and "write 5m 50  1h 50" in text
    assert cli.main(["chief-tokens", "--days", "100000", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["timeline"] == calls
    assert store.max_seq() == seq


@pytest.mark.parametrize("trigger", ["manual", "auto", None])
def test_compaction_and_cache_rewrites(instance, trigger):
    store, home, projects = instance
    cwd = home / "chief-code"
    path = transcript(projects, cwd)
    after = measured("b", 6, cwd, tool("s", "Bash"), hour=56000)
    after["timestamp"] = "2026-11-27T13:01:00Z"
    lookup = result("s", 7, "x" * 50000)
    lookup["timestamp"] = "2026-11-27T13:01:01Z"
    growth = measured("c", 8, cwd, reads=56000, hour=24000)
    growth["timestamp"] = "2026-11-27T14:05:00Z"
    cold = measured("d", 9, cwd, short=81000)
    cold["timestamp"] = "2026-11-27T15:06:00Z"
    warm = measured("e", 10, cwd, short=82000)
    warm["timestamp"] = "2026-11-27T15:07:00Z"
    expired = measured("f", 11, cwd, hour=83000)
    expired["timestamp"] = "2026-11-27T15:13:00Z"
    append(path, measured("a", 1, cwd, hour=50000), boundary(trigger),
           {"type": "user", "isCompactSummary": True, "message": {"content": "é secret"}})
    chief_usage.record(store, home)
    append(path, after, lookup, growth, cold, warm, expired)
    chief_usage.record(store, home)
    report = chief_tokens.report(Path(store.path), 1, date(2026, 11, 27))
    a, compact, b, c, d, e, f = report["timeline"]
    assert compact["trigger"] == trigger and compact["ts"] == "2026-11-27T12:00:05.000000Z"
    assert compact["before"] == 50010 and compact["after"] == compact["start_input"] == 56010
    assert compact["summary_bytes"] == 9 and compact["rapid"]
    assert compact["refill"][0] == dict(call="c", input=80010, results=[dict(id="s", name="Bash", bytes=50000)])
    assert [r["expiry_gap_s"] for r in (a, b, c, d, e, f)] == [None, None, None, 3660, None, 360]
    assert d["estimated_write_usd"] == pytest.approx(.405)
    assert d["estimated_usd"] == pytest.approx(.40544)
    text = chief_tokens.render(report)
    assert "rapid refill" in text and "Bash 50000 bytes" in text and "likely expiry" in text


def test_backfill_already_processed_and_resume(instance, monkeypatch, capsys):
    store, home, projects = instance
    cwd = home / "chief-code"
    path = transcript(projects, cwd)
    append(path, measured("m", 1, cwd, tool("t", "Read"), short=12), result("t", 2, "ok"),
           measured("n", 3, cwd, reads=12), boundary(), measured("o", 6, cwd, hour=3))

    def totals():
        assert cli.main(["spend"]) == cli.main(["runs"]) == 0
        return capsys.readouterr().out

    with monkeypatch.context() as patch:
        patch.setattr(chief_usage, "Measurements", lambda *args: None)
        assert chief_usage.record(store, home) == 1
    before = totals()
    assert not store.query("SELECT * FROM chief_context")
    assert chief_usage.record(store, home) == 0
    assert totals() == before
    assert len(store.events(kinds=["chief_context_measured"])) == 1
    seq = store.max_seq()
    copy = transcript(projects, cwd, "resumed")
    copy.write_bytes(path.read_bytes())
    for _ in range(2):
        assert chief_usage.record(store, home) == 0 and store.max_seq() == seq
    assert totals() == before
    path.unlink()
    copy.unlink()
    store.rebuild_index()
    assert store.verify() == []
    report = chief_tokens.report(Path(store.path), 1, date(2026, 11, 27))
    assert [r["id"] for r in report["timeline"]] == ["m", "n", "boundary", "o"]
    assert len(report["results"]) == 1 and report["results"][0]["next_call"] == "n"


def test_unknowns_and_main_chief_only(instance):
    store, home, projects = instance
    cwd = home / "chief-code"
    path = transcript(projects, cwd)
    unknown = response("a", 0, cwd, model="other-model")
    del unknown["message"]["usage"]["cache_creation"]
    append(path, {"type": "agent-setting", "agentSetting": "chief"},
           dict(unknown, entrypoint="sdk-py"), dict(response("side", 1, cwd), isSidechain=True),
           boundary(), result("orphan", 6, None), response("b", 7, cwd),
           dict(boundary(), uuid="no-call", timestamp="2026-11-27T12:00:08Z"))
    append(transcript(projects, cwd, "other"), dict(response("other", 1, cwd), entrypoint="sdk-py"))
    nested = path.with_suffix("") / "subagents"
    nested.mkdir(parents=True)
    append(nested / "agent-1.jsonl", response("investigator", 2, cwd))
    (nested / "agent-1.meta.json").write_text('{"agentType":"investigator"}')
    chief_usage.record(store, home)
    report = chief_tokens.report(Path(store.path), 1, date(2026, 11, 27))
    a, compact, b, last = report["timeline"]
    assert a["writes_5m"] is a["writes_1h"] is a["estimated_usd"] is None
    assert compact["start_input"] is None and compact["after"] == 1130
    assert last["id"] == "no-call" and last["after"] is None
    result_row, = report["results"]
    assert result_row["name"] is result_row["bytes"] is None
    assert "unknown" in chief_tokens.render(report)


def test_undated_result_crosses_window_and_poll(instance):
    store, home, projects = instance
    cwd = home / "chief-code"
    path = transcript(projects, cwd)
    image = result("img", 2, [{"type": "image", "source": {"type": "base64", "data": "YWJjZA=="}}])
    del image["timestamp"]
    append(path, measured("a", 1, cwd, tool("img", "Read"), hour=500), image)
    chief_usage.record(store, home)
    append(path, dict(measured("b", 3, cwd, hour=550), timestamp="2026-11-28T00:01:00Z"))
    chief_usage.record(store, home)
    report = chief_tokens.report(Path(store.path), 1, date(2026, 11, 28))
    call, = report["timeline"]
    assert call["id"] == "b" and call["expiry_gap_s"] and not call["first"]
    item, = report["results"]
    assert item["bytes"] == 4 and item["ts"] is None and item["next_call"] == "b"
    assert "YWJjZA==" not in json.dumps([e.payload for e in store.events()])
