"""Timer installation, wiki publication, audit, and read-only Mac snapshots."""
import io
import json
import os
import plistlib
from datetime import UTC, datetime, timedelta

import pytest

from shape_manipulator import agents, cli, config, launchd, wiki
from shape_manipulator.activity import RunActivity, TEXT_LIMIT
from shape_manipulator.core import Caller, Core, HandleError
from shape_manipulator.overview import snapshot
from shape_manipulator.store import Store


def test_kick_dispatcher_uses_only_the_installed_job_label(tmp_path, monkeypatch):
    home = tmp_path / "scratch instance"
    label, = (name for name in launchd.definitions(config.Config(), home) if name.endswith(".dispatcher"))
    calls = []

    def launchctl(argv, **kwargs):
        calls.append(argv)
        raise FileNotFoundError  # dev machines without launchctl still commit the lane release

    monkeypatch.setattr(launchd.subprocess, "run", launchctl)
    launchd.kick_dispatcher(home)
    assert calls == [["launchctl", "kickstart", f"gui/{os.getuid()}/{label}"]]
    assert not home.exists()


def test_launchagents_pin_instance_and_preserve_running_jobs(tmp_path, monkeypatch):
    home = tmp_path / "two words"
    claude_dir = tmp_path / "claude config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    cfg, _ = config.init(home / "config.toml", project_name="same-name")
    rendered = launchd.definitions(cfg, home)
    assert not set(rendered) & set(launchd.definitions(cfg, tmp_path / "another" / home.name))
    jobs = {name.split(".")[-1]: plistlib.loads(plist) for name, plist in rendered.items()}
    assert jobs["serve"]["KeepAlive"] and jobs["serve"]["RunAtLoad"]
    assert jobs["chief-host"]["ProgramArguments"][2:] == ["chief-host", "--serve"]
    assert not {"StartInterval", "KeepAlive", "RunAtLoad"}.intersection(jobs["chief-host"])
    assert {name: job["StartInterval"] for name, job in jobs.items() if name not in ("serve", "chief-host")} == {
        "chief-usage": 3600, "shaper": 86400, "shaper-check": 60, "dispatcher": 300, "harvester": 60,
        "collect": 300, "complete-merges": 60, "check-merges": 60, "compactor": 600, "wiki-rebuild": 604800,
        "reviewer": 604800, "research": 60}
    assert jobs["complete-merges"]["RunAtLoad"] is True
    assert jobs["complete-merges"]["ProgramArguments"][2:] == ["complete-merges"]
    assert jobs["collect"]["ProgramArguments"][2:] == ["collect"]
    assert jobs["check-merges"]["ProgramArguments"][2:] == ["check-merges"]
    assert jobs["research"]["ProgramArguments"][2:] == ["tick", "research"]
    assert jobs["reviewer"]["ProgramArguments"][2:] == ["tick", "reviewer"]
    assert jobs["chief-usage"]["ProgramArguments"][2:] == ["record-chief"]
    assert jobs["shaper"]["ProgramArguments"][2:] == ["tick", "shaper", "--custodial"]
    assert jobs["shaper-check"]["ProgramArguments"][2:] == ["check-shaper"]
    for name, job in jobs.items():
        env = {"SM_HOME": str(home.resolve())}
        if name in ("chief-usage", "chief-host"):
            env["CLAUDE_CONFIG_DIR"] = str(claude_dir)
        assert job["EnvironmentVariables"] == env
        assert job["ProgramArguments"][:2] == ["/bin/sh", str(home.resolve() / "launchd-sm")]
        cli.build_parser().parse_args(job["ProgramArguments"][2:])
        assert not any(token.encode() in rendered[job["Label"]] for token in cfg.tokens.values())

    loaded, calls = set(), []
    def launchctl(argv, **kwargs):
        command, target = argv[1:3]
        if command == "print":
            return type("Result", (), {"returncode": int(target.split("/")[-1] not in loaded)})
        calls.append(command)
        if command == "bootstrap":
            loaded.add(plistlib.loads(open(argv[3], "rb").read())["Label"])
        else:
            loaded.remove(target.split("/")[-1])
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(launchd.subprocess, "run", launchctl)
    launchd.install(cfg, home)
    launchd.install(cfg, home)
    assert calls == ["bootstrap"] * len(jobs)
    cfg.policy["shaper_custodial_interval_hours"] = 1
    with agents.locked(home, "shaper"), pytest.raises(agents.LockBusy):
        launchd.install(cfg, home)
    launchd.install(cfg, home)
    assert calls[-2:] == ["bootout", "bootstrap"]


@pytest.mark.parametrize("seconds", [None, 30])
def test_render_harvester_interval(tmp_path, seconds):
    home = config.root() / "demo"
    path = home / "config.toml"
    config.init(path, project_name="demo")
    if seconds is not None:
        with config.edit_config(path) as doc:
            doc["policy"]["harvest_interval_seconds"] = seconds
    output = tmp_path / "rendered"
    assert cli.main(["-i", "demo", "install-launchd", "--render-only", str(output)]) == 0
    plist = output / f"{launchd.job_label(home, 'harvester')}.plist"
    assert plistlib.loads(plist.read_bytes())["StartInterval"] == (60 if seconds is None else seconds)


@pytest.mark.parametrize("value", [0, -1, 29, 60.5, "60", True])
def test_render_rejects_invalid_harvester_interval(tmp_path, capsys, value):
    path = config.root() / "demo" / "config.toml"
    config.init(path, project_name="demo")
    with config.edit_config(path) as doc:
        doc["policy"]["harvest_interval_seconds"] = value
    output = tmp_path / "rendered"
    assert cli.main(["-i", "demo", "install-launchd", "--render-only", str(output)]) == 1
    assert "policy.harvest_interval_seconds must be an integer of at least 30 seconds" in capsys.readouterr().err
    assert not output.exists()


def test_compactions_publish_once_replay_and_keep_the_last_five(tmp_path):
    cfg, _ = config.init(tmp_path / "config.toml", project_name="demo")
    store = Store(cfg.db_path)
    core = Core(store)
    chief = Caller.for_role("chief")
    core.wiki_write(Caller.for_role("compactor"), "index.md", "seed\n", [])
    for n in range(7):
        gap = core.wiki_gap(chief, f"fact {n}", "source", "index.md")["seq"]
        caller = Caller.for_role("compactor", f"run_{n}")
        start = store.append("compaction_started", actor=caller.actor, subject="").seq
        page = {"path": "index.md", "content": f"fact {n}\n", "source_seqs": [gap]}
        summary = f"The index now documents fact {n}."
        with pytest.raises(HandleError):
            core.wiki_write(caller, "index.md", "partial!", [])
        with pytest.raises(HandleError):
            core.wiki_publish(caller, start, [page], [], summary)
        with pytest.raises(HandleError, match="summary"):
            core.wiki_publish(caller, start, [page], [gap], "  ")
        event = core.wiki_publish(caller, start, [page], [gap], summary)
        assert core.wiki_publish(caller, start, [page], [gap], "Retry") == event
        assert core.run_complete(Caller.for_role("shaper"), "shaper", event["seq"])
        assert core.wiki_read(Caller.for_role("shaper"))["content"] == page["content"]
    before = store.max_seq(), store.get_cursor("chief:status")
    view = snapshot(cfg)
    assert len(view["diffs"]) == 5
    assert [d["summary"] for d in view["diffs"]] == [f"The index now documents fact {n}." for n in range(6, 1, -1)]
    assert view["diffs"][0]["changes"]["index.md"].endswith("-fact 5\n+fact 6\n")
    assert (store.max_seq(), store.get_cursor("chief:status")) == before
    store.rebuild_index()
    assert snapshot(cfg) == view and store.verify() == []


def test_wiki_snapshot_sequence_tracks_only_changes_to_its_content(tmp_path):
    cfg, _ = config.init(tmp_path / "config.toml")
    store = Store(cfg.db_path)

    def observe(expected_seq):
        live = snapshot(cfg, view="live")
        wiki = snapshot(cfg, view="wiki")
        assert live.pop("wiki_seq") == wiki.pop("wiki_seq") == expected_seq
        assert wiki.keys() == {"wiki", "diffs", "rebuild"}
        assert live.keys().isdisjoint(wiki)
        assert live | wiki == snapshot(cfg)
        return wiki

    assert observe(0) == {"wiki": [], "diffs": [], "rebuild": None}
    written = store.append("page_written", actor="compactor", subject="topic.md", payload={"content": "First"})
    assert observe(written.seq)["wiki"] == [{"path": "topic.md", "content": "First"}]
    published = store.append("wiki_compacted", actor="compactor", subject="run", payload={
        "pages": [{"path": "topic.md", "content": "Updated"}], "summary": "Clarified topic",
    })
    store.append("gap_reported", actor="chief", subject="topic.md")
    store.append("compaction_started", actor="compactor", subject="run2")
    wiki = observe(published.seq)
    assert wiki["wiki"][0]["content"] == "Updated" and wiki["diffs"][0]["summary"] == "Clarified topic"
    deleted = store.append("page_deleted", actor="compactor", subject="topic.md")
    assert observe(deleted.seq)["wiki"] == []
    compared = store.append("rebuild_diffed", actor="compactor", subject="comparison", payload={"changes": {"x": "+new"}})
    store.append("shape_requested", actor="chief", subject="")
    assert observe(compared.seq)["rebuild"]["changes"] == {"x": "+new"}


def test_conflict_and_late_arrivals_leave_pending_work():
    store = Store(":memory:")
    core = Core(store)
    caller = Caller.for_role("compactor", "run_trial")
    start = store.append("compaction_started", actor=caller.actor, subject="").seq
    seq = core.wiki_gap(Caller.for_role("chief"), "a fact", "source")["seq"]
    assert core.wiki_pending(caller, start)["gaps"] == []
    core.wiki_publish(caller, start, [], [], "No sources were pending at the start.")
    assert core.wiki_pending(caller)["gaps"][0]["seq"] == seq
    caller = Caller.for_role("compactor", "run_retry")
    start = store.append("compaction_started", actor=caller.actor, subject="").seq
    core.wiki_write(Caller.for_role("compactor"), "index.md", "manual update", [])
    with pytest.raises(HandleError, match="changed"):
        core.wiki_publish(caller, start, [], [seq], "The index already covers this fact.")
    assert core.wiki_pending(caller)["gaps"][0]["seq"] == seq
    assert core.wiki_read(caller)["content"] == "manual update"


def test_failed_deletion_rolls_back_the_entire_publication(monkeypatch):
    store = Store(":memory:")
    core = Core(store)
    writer = Caller.for_role("compactor")
    core.wiki_write(writer, "index.md", "See log.md", [])
    core.wiki_write(writer, "log.md", "Old log", [])
    gap = core.wiki_gap(Caller.for_role("chief"), "detail", "source")["seq"]
    caller = Caller.for_role("compactor", "run_delete")
    start = store.append("compaction_started", actor=caller.actor, subject="").seq
    append = store.append

    def fail_deletion(kind, **kwargs):
        if kind == "page_deleted":
            raise OSError("write failed")
        return append(kind, **kwargs)

    monkeypatch.setattr(store, "append", fail_deletion)
    with pytest.raises(OSError, match="write failed"):
        core.wiki_publish(caller, start, [{"path": "index.md", "content": "New index", "source_seqs": [gap]}],
                          [gap], "Removed the log.", delete_paths=["log.md"])
    assert store.max_seq() == start and store.get_cursor("compactor") == 0
    assert dict(store.query("SELECT path, content FROM wiki_pages")) == {"index.md": "See log.md", "log.md": "Old log"}
    assert [r["seq"] for r in core.wiki_pending(caller)["gaps"]] == [gap]
    assert store.verify() == []


def test_compactor_reports_no_edits_alongside_legacy_diff(tmp_path, monkeypatch, capsys):
    cfg, _ = config.init(tmp_path / "config.toml")
    store = Store(cfg.db_path)
    store.append("wiki_compacted", actor="compactor:legacy", subject="legacy", payload={})
    summary = "The wiki already covers the current work."

    def publish(cfg, run, timeout):
        caller = Caller.for_role("compactor", run.run_id)
        start = store.events(kinds=["compaction_started"])[-1].seq
        Core(store).wiki_publish(caller, start, [], [], summary)
        return agents.RunResult(run.run_id, 0, "done", 1)

    monkeypatch.setattr(agents, "execute", publish)
    assert wiki.compact(cfg, store, tmp_path, force=True, scheduled=False, dry_run=False, timeout=1) == 0
    assert summary in capsys.readouterr().out
    current, legacy = snapshot(cfg)["diffs"]
    assert current["summary"] == summary and current["changes"] == {}
    assert legacy["summary"] is None


def test_compactor_runs_for_open_questions_and_revisits_recent_notes(tmp_path, monkeypatch):
    cfg, _ = config.init(tmp_path / "config.toml")
    store = Store(cfg.db_path)
    core = Core(store)
    writer = Caller.for_role("compactor")
    core.wiki_write(writer, "index.md", "See architecture.md.", [])
    core.wiki_write(writer, "architecture.md", "## Recently changed\nReads use a snapshot.", [])
    store.append("run_started", actor="dispatcher:r", subject="p")
    assert not wiki.due(store, cfg, scheduled=True)
    question = store.append("tension_opened", actor="shaper:r", subject="t", payload={"title": "Which snapshot?"})

    def publish(cfg, run, timeout):
        context = json.loads(run.task.split("\n", 1)[1])
        assert context["recent_note_pages"] == ["architecture.md"]
        assert [t["id"] for t in context["open_tensions"]] == [question.subject]
        assert "in_flight" not in context
        start, = store.events(kinds=["compaction_started"])
        core.wiki_publish(Caller.for_role("compactor", run.run_id), start.seq, [
            {"path": "architecture.md", "content": "Reads use a snapshot.", "source_seqs": []},
            {"path": "open-questions.md", "content": "Which snapshot?", "source_seqs": [question.seq]},
        ], [], "The wiki describes snapshot reads and the outstanding question.")
        return agents.RunResult(run.run_id, 0, "done", 1)

    monkeypatch.setattr(agents, "execute", publish)
    assert wiki.compact(cfg, store, tmp_path, force=False, scheduled=True, dry_run=False, timeout=1) == 0
    assert core.wiki_read(writer, "architecture.md")["content"] == "Reads use a snapshot."


def test_compactor_schedule_request_threshold_and_elapsed_day():
    store = Store(":memory:")
    cfg = config.Config()
    assert not wiki.due(store, cfg, scheduled=True)
    stamp = datetime.now(UTC) - timedelta(hours=23)
    store.append("wiki_compacted", actor="compactor:r", subject="", ts=stamp.isoformat(), payload={})
    for _ in range(4):
        store.append("packet_merged", actor="harvester:r", subject="p")
    assert not wiki.due(store, cfg, scheduled=True)
    assert wiki.due(store, cfg, scheduled=False)
    cfg.policy["compactor_interval_hours"] = 22
    assert wiki.due(store, cfg, scheduled=True)
    cfg.policy["compactor_interval_hours"] = 24
    store.append("packet_merged", actor="harvester:r", subject="p")
    assert wiki.due(store, cfg, scheduled=True)
    cfg.policy["compactor_pending_threshold"] = 6
    store.append("compact_requested", actor="human:chief", subject="")
    assert wiki.due(store, cfg, scheduled=True)


def test_failed_compactor_leaves_sources_for_retry(tmp_path, monkeypatch):
    cfg, _ = config.init(tmp_path / "config.toml")
    store = Store(cfg.db_path)
    store.append("packet_merged", actor="harvester:r", subject="p")
    monkeypatch.setattr(agents, "execute", lambda c, p, timeout: agents.RunResult(p.run_id, 0, "done", 1))
    assert wiki.compact(cfg, store, tmp_path, force=False, scheduled=False, dry_run=False, timeout=1) == 1
    assert store.query_one("SELECT COUNT(*) FROM pending_deltas")[0] == 1
    assert not store.query("SELECT * FROM wiki_diffs")
    assert store.query_one("SELECT exit_code FROM runs")[0] == 1


def test_snapshot_shows_packet_handles(tmp_path):
    cfg, _ = config.init(tmp_path / "config.toml", project_name="demo")
    core = Core(Store(cfg.db_path))
    item = core.intake_add(Caller.for_role("chief"), "a")["id"]
    packet = core.packet_propose(Caller.for_role("shaper", "t"), "T", "S", "b", [item], "r")
    view = snapshot(cfg)
    assert [p["handle"] for p in view["packets"]] == [packet["handle"]]
    assert view["events"][0]["subject"] == packet["id"] and view["events"][0]["handle"] == packet["handle"]
    assert view["events"][1]["handle"] is None  # an intake event has no packet handle


def test_snapshot_lists_only_available_app_actions(tmp_path):
    cfg, _ = config.init(tmp_path / "config.toml", project_name="demo")
    store = Store(cfg.db_path)
    open_pr = {"pr_url": "https://github.com/o/r/pull/1", "pr_state": "OPEN"}
    conflicting_pr = {**open_pr, "pr_conflicting": True}
    proposals = ["go", "no-go", "defer"]
    cases = [
        ("proposal", [], proposals),
        ("discussion", [("packet_discuss", {})], proposals),
        ("parked", [("packet_deferred", {})], ["undefer"]),
        ("claimed", [("packet_queued", {})], []),
        ("already-started", [("run_started", {}), ("packet_go", {})], []),
        ("approved", [("packet_go", {})], []),
        ("failed", [("run_failed", {})], ["dismiss"]),
        ("running", [("run_started", {})], []),
        ("open", [("pr_opened", open_pr)], []),
        ("conflicting", [("pr_opened", conflicting_pr)], ["rebase"]),
        ("needs-restack", [("pr_opened", open_pr), ("pr_restack_pending", {"attention": True})], ["rebase"]),
        ("needs-merge", [("pr_merge_blocked", open_pr)], ["rebase"]),
        ("closed", [("pr_opened", {**conflicting_pr, "pr_state": "CLOSED"})], []),
        ("attached", [("pr_opened", conflicting_pr)], []),
        ("joined", [("pr_opened", conflicting_pr), ("run_joined", {})], []),
        ("rebasing", [("pr_opened", conflicting_pr), ("pr_rebase_requested", {"job": {"stage": "requested"}})], []),
        ("revising", [("pr_merge_blocked", open_pr), ("pr_feedback_requested", {"job": {"kind": "feedback", "stage": "queued"}})], []),
    ]
    for pid, events, _ in cases:
        store.append("packet_proposed", actor="test", subject=pid,
                     payload={"execution": "attached" if pid == "attached" else "handoff"})
        for kind, payload in events:
            store.append(kind, actor="test", subject=pid, payload=payload)
    assert {p["id"]: p["app_actions"] for p in snapshot(cfg)["packets"]} == {
        pid: actions for pid, _, actions in cases
    }


def test_snapshot_waiting_approval_keeps_run_next(tmp_path):
    cfg, _ = config.init(tmp_path / "config.toml", project_name="demo")
    store = Store(cfg.db_path)
    store.append("packet_proposed", actor="shaper", subject="parent")
    store.append("packet_proposed", actor="shaper", subject="child", payload={"builds_on": "parent"})
    store.append("packet_go", actor="chief", subject="child")
    child, = [p for p in snapshot(cfg)["packets"] if p["state"] == "approved"]
    assert child["app_actions"] == ["urgent"]
    assert child["parent_state"] == "proposed"

    store.append("packet_go", actor="chief", subject="parent")
    assert [(p["id"], p["app_actions"]) for p in snapshot(cfg)["packets"]] == [
        ("parent", []), ("child", ["urgent"])]


def test_snapshot_recent_steers_follow_packet_state(tmp_path):
    cfg, _ = config.init(tmp_path / "config.toml", project_name="demo")
    store = Store(cfg.db_path)
    outcomes = {"failed": "run_failed", "merged": "packet_merged", "dismissed": "packet_dismissed",
                "abandoned": "packet_abandoned", "rejected": "packet_no_go"}
    for packet in ["running", *outcomes]:
        store.append("packet_proposed", actor="shaper", subject=packet)
        store.append("run_started", actor="dispatcher", subject=packet)
        store.append("run_steer_requested", actor="human:chief", subject=packet)
    for packet, outcome in outcomes.items():
        store.append(outcome, actor="test", subject=packet)

    view = snapshot(cfg)
    assert [s["packet_id"] for s in view["recent_steers"]] == ["failed", "running"]
    assert {e["subject"] for e in view["events"] if e["kind"] == "run_steer_requested"} == {"running", *outcomes}


def test_snapshot_limits_recent_steers_after_filtering(tmp_path):
    cfg, _ = config.init(tmp_path / "config.toml", project_name="demo")
    store = Store(cfg.db_path)
    for packet in ("open", "closed"):
        store.append("packet_proposed", actor="shaper", subject=packet)
        store.append("run_started", actor="dispatcher", subject=packet)
    open_steers = [store.append("run_steer_requested", actor="shaper", subject="open").seq for _ in range(21)]
    store.append("run_steer_requested", actor="shaper", subject="closed")
    store.append("packet_merged", actor="harvester", subject="closed")

    assert [s["seq"] for s in snapshot(cfg)["recent_steers"]] == list(reversed(open_steers[1:]))


def test_snapshot_running_handoff_reads_only_current_run_activity(tmp_path):
    cfg, _ = config.init(tmp_path / "instance" / "config.toml", project_name="demo")
    cfg.db_path = tmp_path / "elsewhere" / "state.db"
    store = Store(cfg.db_path)
    for pid, execution in (("p", "handoff"), ("a", "attached")):
        store.append("packet_proposed", actor="shaper", subject=pid, payload={"execution": execution})
    started = store.append("run_started", actor="dispatcher", subject="p",
                           payload={"run_id": "r1", "worktree": "/wt", "thread_id": "t"})
    store.append("run_started", actor="human", subject="a", payload={"run_id": "attached"})
    packet, attached = snapshot(cfg)["packets"]
    assert packet["activity"] == [] and "activity" not in attached
    assert (packet["run_started_at"], packet["worktree"], packet["thread_id"]) == (started.ts, "/wt", "t")

    feed = cfg.instance_dir / "runs" / "r1.activity.jsonl"
    activity = RunActivity(io.StringIO(), feed, tmp_path)
    for i in range(100):
        activity.record("agent", f"step {i}\n" + "📦" * 800)
    # A short bad line and an unfinished write cannot displace the last complete entry.
    with feed.open("ab") as f:
        f.write(b'invalid\n{"text":')
    entries = snapshot(cfg)["packets"][0]["activity"]
    assert [e["text"].split()[:2] for e in entries] == [["step", str(i)] for i in range(80, 100)]
    assert all(len(e["text"]) == TEXT_LIMIT and e["text"].endswith("…") for e in entries)
    assert [e["ts"] for e in entries] == [json.loads(line)["ts"] for line in feed.read_bytes().splitlines()[80:100]]
    store.append("run_blocked", actor="dispatcher", subject="p")
    assert "activity" not in snapshot(cfg)["packets"][0]
    resumed = store.append("run_resumed", actor="dispatcher", subject="p", payload={"run_id": "r2"})
    packet = snapshot(cfg)["packets"][0]
    assert (packet["run_started_at"], packet["activity"]) == (resumed.ts, [])


def test_snapshot_backlog_shows_open_and_held_intake_newest_first(tmp_path):
    cfg, _ = config.init(tmp_path / "config.toml", project_name="demo")
    store = Store(cfg.db_path)
    core = Core(store)
    chief, shaper = Caller.for_role("chief"), Caller.for_role("shaper")
    yesterday = datetime.now(UTC) - timedelta(days=1)
    held = store.append("item_added", actor=chief.actor, subject="itm_old", ts=yesterday.isoformat(),
                        payload={"text": "Archive reports"}).subject
    packed = core.intake_add(chief, "Export reports")["id"]
    subsumed = core.intake_add(chief, "Search by name")["id"]
    search = core.intake_add(chief, "Search reports")["id"]
    newest = core.intake_add(chief, "Pin a report")["id"]
    core.item_hold(shaper, held, "Waiting for storage")
    core.packet_propose(shaper, "Export", "S", "Add export", [packed], "Ready")
    core.item_subsume(shaper, subsumed, search, "Covered by report search")
    scope = core.tension_open(shaper, "Scope", "Which reports?", [held, search, packed])
    timing = core.tension_open(shaper, "Timing", "How often?", [held])
    resolved = core.tension_open(shaper, "Pin limit", "How many pins?", [newest])
    core.tension_resolve(chief, resolved["id"], "One")

    view = snapshot(cfg)
    scope_question = {"id": scope["id"], "title": "Scope", "body": "Which reports?"}
    timing_question = {"id": timing["id"], "title": "Timing", "body": "How often?"}
    assert view["tensions"] == [scope_question, timing_question]
    assert view["backlog"] == [
        {"id": newest, "text": "Pin a report", "state": "open", "age_hours": pytest.approx(0, abs=0.02),
         "hold_reason": None, "tensions": []},
        {"id": search, "text": "Search reports", "state": "open", "age_hours": pytest.approx(0, abs=0.02),
         "hold_reason": None, "tensions": [scope_question]},
        {"id": held, "text": "Archive reports", "state": "held", "age_hours": pytest.approx(24, abs=0.02),
         "hold_reason": "Waiting for storage", "tensions": [scope_question, timing_question]},
    ]


def test_packet_details_keep_parent_outside_snapshot_and_settings_after_merge(tmp_path):
    cfg, _ = config.init(tmp_path / "config.toml", project_name="demo")
    store = Store(cfg.db_path)
    for i in range(11):
        store.append("packet_proposed", actor="shaper", subject=str(i))
        store.append("packet_merged", actor="harvester", subject=str(i))
    store.append("packet_proposed", actor="shaper", subject="child", payload={"builds_on": "0", "route": "complex"})
    store.append("packet_go", actor="chief", subject="child", payload={"note": "Keep it small"})
    store.append("run_started", actor="dispatcher", subject="child", payload={"model": "test", "reasoning_effort": "high"})
    handle = store.query_one("SELECT handle FROM packets WHERE id='0'")["handle"]
    for state in ("running", "merged"):
        packets = snapshot(cfg, view="live")["packets"]
        assert "0" not in {p["id"] for p in packets}
        child = packets[0]
        assert child["state"] == state
        assert (child["builds_on"], child["parent_handle"], child["parent_state"]) == ("0", handle, "merged")
        assert (child["route"], child["model"], child["reasoning_effort"]) == ("complex", "test", "high")
        assert child["decision_note"] == "Keep it small"
        if state == "running":
            store.append("packet_merged", actor="harvester", subject="child")


def test_snapshot_preserves_merged_details_after_wiki_ingestion(tmp_path):
    cfg, _ = config.init(tmp_path / "config.toml", project_name="demo")
    store = Store(cfg.db_path)
    actor = "harvester:r"
    store.append("packet_proposed", actor="shaper:r", subject="p", payload={"title": "Search"})
    prs = ["https://github.com/org/demo/pull/8", "https://github.com/org/demo/pull/9"]
    record = {"summary": "Search includes archived pages.", "changes": ["Index archived pages."],
              "decisions": ["Include archives by default."], "follow_ups": ["Add a date filter."], "prs": prs}
    delta = [{"page": "search.md", "change": "Search includes the archive."}]
    event = store.append("packet_merged", actor=actor, subject="p",
                         payload={"completion": record, "wiki_delta": delta, "pr_url": prs[-1]})

    details = {**record, "wiki_delta": delta, "harvested_at": event.ts, "wiki_pending": True}
    assert snapshot(cfg)["packets"][0]["completion"] == details
    Core(store).wiki_mark_ingested(Caller.for_role("compactor"), [event.seq])
    store.rebuild_index()
    assert snapshot(cfg)["packets"][0]["completion"] == {**details, "wiki_pending": False}

    store.append("packet_proposed", actor="shaper:r", subject="older-format", payload={"title": "Fix links"})
    store.append("packet_merged", actor=actor, subject="older-format", payload={"pr_url": prs[0]})
    latest, previous = snapshot(cfg)["packets"]
    assert latest["pr_url"] == prs[0] and latest["completion"]["summary"] == ""
    assert previous["id"] == "p"
    assert "hand_checks" not in previous["completion"]
    old, = Core(store).followup_list(Caller.for_role("chief"))
    assert old["packet"] == "p" and old["prs"] == prs and old["follow_ups"] == record["follow_ups"]
    assert not store.events(kinds=["handin_received", "item_added"])
