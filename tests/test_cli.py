"""The `sm` command, against a scratch instance."""

from __future__ import annotations

import io
import json
import re
import shlex
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from shape_manipulator import cli


@pytest.fixture(autouse=True)
def sm_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SM_HOME", str(tmp_path / "home"))
    assert cli.main(["init", "demo"]) == 0
    return tmp_path / "home"


def run(capsys, *argv) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def test_help_classifies_every_registered_command(monkeypatch):
    monkeypatch.setenv("COLUMNS", "100")
    parser = cli.build_parser()
    commands = next(action.choices for action in parser._actions if action.dest == "command")
    exceptions = {"client": "all instances", "init": "no instance required", "instances": "all instances", "upgrade": "all instances"}
    expected = {name: exceptions.get(name, "one instance") for name in commands}
    help_text = parser.format_help()
    labels = re.findall(r"^ +([\w-]+)\s+\[([^\]\n]+)\]", help_text, re.MULTILINE)
    assert sorted(labels) == sorted(expected.items())
    for name, subparser in commands.items():
        if expected[name] == "one instance":
            detail = " ".join(subparser.format_help().split())
            for term in ("selected instance", "-i PROJECT", "SM_INSTANCE", "unique prefix", "sole instance"):
                assert term in detail, name


def test_help_explains_selection_bulk_config_and_chief_sessions(capsys):
    def help_for(*command):
        with pytest.raises(SystemExit) as exc:
            cli.main([*command, "--help"])
        assert exc.value.code == 0
        return " ".join(capsys.readouterr().out.split())

    top = help_for()
    assert "unique prefix" in top
    assert "If omitted, sm uses SM_INSTANCE or the sole instance" in top
    assert "all instances with --all-instances" in top
    assert "--all-instances read a key for every instance listed by 'sm instances'" in help_for("config")
    chief = help_for("chief")
    assert "--continue continue this instance's most recent chief conversation" in chief
    assert "--resume SESSION_ID resume a chief conversation by session ID" in chief
    assert "working directory" not in chief


def test_init_writes_private_config(sm_home):
    cfg = sm_home / "config.toml"
    assert cfg.stat().st_mode & 0o777 == 0o600
    text = cfg.read_text()
    for role in ("chief", "shaper", "compactor"):
        assert f"{role} = " in text
    assert "implementer = " not in text  # the implementer gets no control-plane access


def test_init_is_idempotent(sm_home, capsys):
    before = (sm_home / "config.toml").read_text()
    assert run(capsys, "init", "demo")[0] == 0
    assert (sm_home / "config.toml").read_text() == before


def test_shaper_manual_force_and_custodial_modes(capsys):
    from shape_manipulator import config
    from shape_manipulator.store import Store

    def would_run(*flags):
        code, out, _ = run(capsys, "tick", "shaper", "--dry-run", *flags)
        assert code == 0
        return "<prompt>" in out

    assert not would_run() and not would_run("--custodial")
    assert would_run("--force")
    store = Store(config.load().db_path)
    store.append("gap_reported", actor="human:chief", subject="")
    assert not would_run() and would_run("--custodial")
    store.set_cursor("shaper", store.max_seq())
    store.append("run_recorded", actor="shaper:r", subject="", payload={"role": "shaper"})
    assert not would_run("--custodial")


def test_minute_check_uses_instance_policy_and_detaches_only_when_due(sm_home, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from shape_manipulator import agents, config
    from shape_manipulator.store import Store

    cfg = config.load()
    cfg.policy.update(shape_on_request=False, shaper_quiet_minutes=5)
    (sm_home / "config.toml").write_text(config.render(cfg))
    ticks = []
    monkeypatch.setattr(agents, "trigger_tick", lambda home, role: ticks.append((home, role)))
    assert cli.main(["check-shaper"]) == 0 and not ticks
    store = Store(cfg.db_path)
    six_minutes_ago = datetime.now(UTC) - timedelta(minutes=6)
    store.append("item_added", actor="human:chief", subject="idea", ts=six_minutes_ago.isoformat())
    assert cli.main(["check-shaper"]) == 0 and ticks == [(sm_home, "shaper")]


def test_incomplete_review_waits_for_next_wake(sm_home, monkeypatch):
    from shape_manipulator import agents, config
    from shape_manipulator.core import Caller, Core
    from shape_manipulator.store import Store

    Core(Store(config.load().db_path)).fast_track(Caller.for_role("chief"), "fix typo", "Typo", "S", "Fix typo.")
    monkeypatch.setattr(agents, "execute", lambda cfg, plan, timeout: agents.RunResult(plan.run_id, 1, "", 0))
    ticks = []
    monkeypatch.setattr(agents, "trigger_tick", lambda home, role: ticks.append(role))
    assert cli.main(["tick", "shaper"]) == 1 and not ticks
    assert cli.main(["check-shaper"]) == 0 and ticks == ["shaper"]


def test_handoff_stdin_and_body_validation(sm_home, capsys, monkeypatch, tmp_path):
    from shape_manipulator import command_log
    from shape_manipulator.core import HANDIN_BODY_BYTES
    from shape_manipulator.store import Store

    brief = tmp_path / "private findings.md"
    args = ["-i", "demo", "handoff", "--summary", "Private summary", "--source", "Private thread", "--body-file"]
    assert "No such file" in run(capsys, *args, str(brief))[2]
    for data, message in [(b" \n", "non-empty"), (b"\xff", "UTF-8"),
                          (b"a" * HANDIN_BODY_BYTES + b"b", "exceeds")]:
        brief.write_bytes(data)
        rc, _, err = run(capsys, *args, str(brief))
        assert rc and message in err
    store = Store(sm_home / "state.db")
    assert store.max_seq() == 0

    # The limit is in bytes, including on stdin. Preserve every byte of a valid write-up.
    data = ("私" * (HANDIN_BODY_BYTES // 3)).encode() + b"\r\n"
    assert len(data) == HANDIN_BODY_BYTES
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data + b"!")))
    assert "exceeds" in run(capsys, *args, "-")[2]
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
    rc, out, err = run(capsys, *args, "-")
    assert rc == 0 and not err
    event, = store.events()
    assert (out.strip(), event.actor, event.payload["body"]) == (event.subject, "outside:handoff", data.decode())
    assert store.query("SELECT * FROM items") == []
    records = command_log.recent(sm_home, "handoff", 20)
    assert len(records) == 6
    for record in records:
        assert set(record["args"].values()) == {command_log.REDACTED}
        assert all(secret not in str(record) for secret in ["Private", brief.name, "私"])


def test_add_status_call_events_verify(capsys):
    code, out, _ = run(capsys, "add", "dark", "mode")
    assert code == 0
    item = json.loads(out)["id"]

    code, out, _ = run(capsys, "call", "--role", "shaper", "packet_propose",
                       "--json", json.dumps({"title": "T", "size": "S", "body_md": "b",
                                             "item_ids": [item], "rationale": "r"}))
    assert code == 0
    pkt = json.loads(out)["id"]

    code, out, _ = run(capsys, "status", "--json")
    assert [p["id"] for p in json.loads(out)["awaiting_decision"]] == [pkt]

    code, out, _ = run(capsys, "call", "packet_decide", f"id={pkt}", "decision=go")
    assert code == 0 and json.loads(out)["state"] == "approved"

    code, out, _ = run(capsys, "events", "--payload")
    assert "packet_go" in out and "dark mode" in out

    assert run(capsys, "verify")[0] == 0
    assert run(capsys, "rebuild-index")[0] == 0
    assert run(capsys, "verify")[0] == 0


def test_deferred_packet_group_and_snapshot(capsys):
    from shape_manipulator import config
    from shape_manipulator.store import Store

    empty_digest = json.loads(run(capsys, "heartbeat")[1])["needs_you"]
    store = Store(config.load().db_path)
    store.append("packet_proposed", actor="shaper", subject="pkt_later",
                 payload={"handle": "42", "title": "Export notes", "body_md": "Include the date."})
    assert run(capsys, "call", "packet_decide", "id=42", "decision=defer", "note=After launch")[0] == 0
    code, board, _ = run(capsys, "status")
    assert code == 0 and "Deferred\n" in board and "Export notes" in board and "After launch" in board
    assert "Waiting for your decision" not in board
    status = json.loads(run(capsys, "status", "--json")[1])
    parked, = status["deferred"]
    assert parked["decision_note"] == "After launch"
    assert parked["handle"] == "42" and status["awaiting_decision"] == []
    snap = json.loads(run(capsys, "snapshot")[1])
    packet, = snap["packets"]
    assert (snap["version"], packet["state"], packet["body_md"]) == (1, "deferred", "Include the date.")
    assert json.loads(run(capsys, "heartbeat")[1])["needs_you"] == empty_digest
    assert run(capsys, "call", "packet_decide", "id=42", "decision=undefer")[0] == 0
    assert "Waiting for your decision" in run(capsys, "status")[1]


@pytest.mark.parametrize("action,prior,kind,state,note", [
    ("go", None, "packet_go", "approved", None),
    ("go", "packet_discuss", "packet_go", "approved", None),
    ("no-go", "packet_discuss", "packet_no_go", "rejected", "--don't build this"),
    ("defer", "packet_discuss", "packet_deferred", "deferred", "After launch"),
    ("undefer", "packet_deferred", "packet_undeferred", "proposed", None),
    ("dismiss", "run_failed", "packet_dismissed", "dismissed", "Closed deliberately"),
])
def test_app_decision_cli(sm_home, capsys, monkeypatch, action, prior, kind, state, note):
    from shape_manipulator import command_log, launchd
    from shape_manipulator.store import Store

    wakes = []
    monkeypatch.setattr(launchd, "kick_dispatcher", wakes.append)
    store = Store(sm_home / "state.db")
    pid = "pkt_later"
    store.append("packet_proposed", actor="shaper", subject=pid,
                 payload={"handle": "42", "title": "Export", "execution": "attached"})
    if prior:
        store.append(prior, actor="chief", subject=pid)
    snap = json.loads(run(capsys, "snapshot")[1])
    assert action in snap["packets"][0]["app_actions"]
    args = ["decide", "42" if prior else pid, action, "--seen-through", str(snap["through_seq"])]
    if note:
        args.append("--note=" + note)
    code, out, _ = run(capsys, *args)
    assert code == 0 and json.loads(out)["state"] == state
    event, = store.events(after=snap["through_seq"])
    assert (event.subject, event.actor, event.kind, event.payload) == (pid, "human:app", kind, {"note": note})
    assert store.query_one("SELECT execution FROM packets WHERE id=?", (pid,))[0] == "attached"
    assert wakes == ([sm_home] if action == "go" else [])
    log, = command_log.recent(sm_home, "decide", 1)
    assert log["args"]["action"] == action and log["exit_code"] == 0
    if note:
        assert log["args"]["note"] == command_log.REDACTED


@pytest.mark.parametrize("action", ["go", "no-go", "defer", "undefer", "dismiss", "rebase"])
def test_app_decision_refuses_unknown_and_wrong_state(sm_home, capsys, action):
    from shape_manipulator.store import Store

    store = Store(sm_home / "state.db")
    store.append("packet_proposed", actor="shaper", subject="pkt_topic", payload={"handle": "ab", "title": "Topic"})
    before = store.append("run_started", actor="dispatcher", subject="pkt_topic")
    flags = ["--note", "Closed"] if action == "dismiss" else []
    for ref in ("a", "pkt_top", "Topic"):
        code, _, err = run(capsys, "decide", ref, action, *flags)
        assert code and "no packet with id or handle" in err
    code, _, err = run(capsys, "decide", "ab", action, *flags)
    assert code and ("no open PR" if action == "rebase" else "running") in err
    assert store.max_seq() == before.seq


def test_app_decision_requires_current_confirmation_and_dismiss_reason(sm_home, capsys):
    from shape_manipulator.store import Store

    store = Store(sm_home / "state.db")
    before = store.append("packet_proposed", actor="shaper", subject="pkt_a", payload={"handle": "k7"})
    store.append("packet_revised", actor="shaper", subject="pkt_a", payload={"body_md": "Revised brief"})
    code, _, err = run(capsys, "decide", "k7", "go", "--seen-through", str(before.seq))
    assert code and "changed" in err
    last = store.append("run_failed", actor="dispatcher", subject="pkt_a")
    for flags in ([], ["--note", "  "]):
        code, _, err = run(capsys, "decide", "k7", "dismiss", *flags)
        assert code and "note must be a non-empty string" in err
    assert store.max_seq() == last.seq


def test_app_priority_actions_and_status_follow_dispatch_order(sm_home, capsys, monkeypatch):
    from shape_manipulator import launchd
    from shape_manipulator.store import Store

    store = Store(sm_home / "state.db")
    wakes = []
    monkeypatch.setattr(launchd, "kick_dispatcher", wakes.append)
    for handle in ("42", "yg", "hx"):
        store.append("packet_proposed", actor="shaper", subject=f"pkt_{handle}", payload={"title": f"Build {handle}"})
    for handle in ("yg", "42", "hx"):
        store.append("packet_go", actor="chief", subject=f"pkt_{handle}")
    capsys.readouterr()
    snap = json.loads(run(capsys, "snapshot")[1])
    assert [(p["handle"], p["app_actions"]) for p in snap["packets"]] == [
        ("yg", []), ("42", ["urgent"]), ("hx", ["urgent"])]
    assert run(capsys, "decide", "hx", "urgent", "--seen-through", str(snap["through_seq"]))[0] == 0
    event, = store.events(after=snap["through_seq"])
    assert (event.actor, event.kind, event.payload) == ("human:app", "packet_reprioritized", {"action": "run-next"})
    packets = json.loads(run(capsys, "snapshot")[1])["packets"]
    assert [(p["handle"], p["urgent"], p["app_actions"]) for p in packets] == [
        ("hx", 0, []), ("yg", 0, ["urgent"]), ("42", 0, ["urgent"])]
    assert run(capsys, "decide", "yg", "run-next")[0] == 0
    assert run(capsys, "decide", "hx", "urgent")[0] == 0
    packets = json.loads(run(capsys, "snapshot")[1])["packets"]
    assert [(p["handle"], p["urgent"], p["app_actions"]) for p in packets] == [
        ("hx", 1, ["not-urgent"]), ("yg", 0, []), ("42", 0, ["urgent"])]
    board = run(capsys, "status")[1]
    assert "Build hx (urgent)" in board and "decide hx not-urgent" in board
    assert json.loads(run(capsys, "status", "--json")[1])["in_flight"][0]["can_clear_urgent"]
    assert "changed" in run(capsys, "decide", "hx", "not-urgent", "--seen-through", str(snap["through_seq"]))[2]
    assert run(capsys, "decide", "hx", "not-urgent")[0] == 0
    assert run(capsys, "decide", "hx", "before", "42")[0] == 0
    board = run(capsys, "status")[1].split("Approved, not dispatched yet")[1]
    assert board.index("Build yg") < board.index("Build hx") < board.index("Build 42")
    digest = json.loads(run(capsys, "status", "--json")[1])
    assert [p["handle"] for p in digest["in_flight"]] == ["yg", "hx", "42"]
    assert [a["action"] for a in digest["app_actions_since_last_look"]] == [
        "run-next", "run-next", "urgent", "not-urgent", "before 42"]
    assert wakes == [sm_home] * 5
    seq = store.max_seq()
    for invalid in (("before",), ("urgent", "42"), ("before", "42", "--note", "move")):
        assert run(capsys, "decide", "hx", *invalid)[0] != 0
    assert store.max_seq() == seq


def test_chief_sees_each_app_action_once(sm_home, capsys):
    from shape_manipulator.core import Caller, Core
    from shape_manipulator.store import Store

    store = Store(sm_home / "state.db")
    core = Core(store)
    chief = Caller.for_role("chief")
    store.append("packet_proposed", actor="shaper", subject="pkt_a", payload={"handle": "k7", "title": "Export dates"})
    core.packet_decide(chief, "k7", "discuss")
    assert run(capsys, "decide", "k7", "defer", "--note", "After launch")[0] == 0
    assert run(capsys, "decide", "k7", "undefer")[0] == 0
    deferred, restored = store.events()[-2:]
    expected = [dict(handle="k7", title="Export dates", action=action, note=e.payload["note"], ts=e.ts)
                for action, e in [("defer", deferred), ("undefer", restored)]]
    key = "app_actions_since_last_look"
    assert key not in core.status(Caller.for_role("shaper"))
    assert key not in core.status(Caller.for_role("research"))
    board = run(capsys, "status")[1]
    assert "Mac app actions" in board and "Export dates  · defer · After launch" in board
    assert json.loads(run(capsys, "status", "--json")[1])[key] == expected
    assert core.status(chief, peek=True)[key] == expected
    assert core.status(chief)[key] == expected
    assert core.status(chief)[key] == [] and "Mac app actions" not in run(capsys, "status")[1]
    assert run(capsys, "decide", "k7", "no-go")[0] == 0
    assert [a["action"] for a in core.status(chief)[key]] == ["no-go"]


def test_heartbeat_reports_committed_seq_and_open_tensions(capsys):
    from shape_manipulator import config
    from shape_manipulator.store import Store

    def heartbeat():
        code, out, _ = run(capsys, "-i", "demo", "heartbeat")
        assert code == 0 and len(out) < 100
        return json.loads(out)

    store = Store(config.load().db_path)
    empty = heartbeat()
    assert empty == {"seq": 0, "open_tensions": 0, "needs_you": empty["needs_you"]}
    assert len(bytes.fromhex(empty["needs_you"])) == 12
    with store.transaction():
        store.append("item_added", subject="itm_a", actor="chief", payload={"text": "Idea"})
        assert heartbeat() == empty  # independent read even while a writer holds the lock
    assert heartbeat() == {**empty, "seq": 1}
    store.append("tension_opened", subject="ten_a", actor="shaper")
    assert heartbeat() == {**empty, "seq": 2, "open_tensions": 1}
    store.append("tension_resolved", subject="ten_a", actor="chief")
    assert heartbeat() == {**empty, "seq": 3}
    store.close()


def test_snapshot_steering_windows_do_not_displace_recent_events(capsys):
    from shape_manipulator import config
    from shape_manipulator.store import Store

    store = Store(config.load().db_path)

    def append(kind, **payload):
        return store.append(kind, subject="pkt_test", actor="test", payload=payload)

    append("packet_proposed")
    append("run_started", run_id="r", thread_id="thread")
    for _ in range(40):
        store.append("shape_requested", subject="", actor="chief")
    append("run_steering_opened", run_id="r", turn_id="turn")
    request = append("run_steer_requested", run_id="r", thread_id="thread", turn_id="turn", message="Keep the label")
    append("run_steer_sending", steer_seq=request.seq)
    append("run_steer_result", steer_seq=request.seq, status="delivered")
    closed = append("run_steering_closed", run_id="r")
    store.close()

    view = json.loads(run(capsys, "snapshot")[1])
    assert view["through_seq"] == closed.seq
    assert [event["kind"] for event in view["events"]] == [
        "run_steer_result", "run_steer_sending", "run_steer_requested",
    ] + ["shape_requested"] * 37
    assert run(capsys, "verify")[0] == 0


def test_snapshot_run_recorded_details(capsys):
    from shape_manipulator import config
    from shape_manipulator.store import Store

    store = Store(config.load().db_path)
    proposal = store.append("packet_proposed", subject="pkt_test", actor="shaper", payload={"handle": "k7"})
    cases = [
        ({"role": "shaper", "duration_s": 182.4}, "", "Shaper run · 3 min", None),
        ({"role": "implementer", "duration_s": 480}, "pkt_test", "Implementer run · 8 min", "k7"),
        ({"role": "completion", "duration_s": 15.2}, "pkt_test", "Completion run · 15 s", "k7"),
        ({"role": "chief", "duration_s": 2520}, "", "Chief usage · 42 min", None),
        ({"role": "compactor"}, "", "Compactor run", None),
        ({"role": "research", "duration_s": 0}, "", "Research run · 0 s", None),
        ({"role": "unknown", "duration_s": 10}, "", "Run recorded", None),
        ({"duration_s": 10}, "", "Run recorded", None),
    ]
    expected = {proposal.seq: (None, "k7")}
    for payload, subject, detail, handle in cases:
        event = store.append("run_recorded", subject=subject, actor="test", payload=payload)
        expected[event.seq] = (detail, handle)
    store.close()

    code, out, _ = run(capsys, "snapshot")
    assert code == 0
    assert {e["seq"]: (e["detail"], e["handle"]) for e in json.loads(out)["events"]} == expected


def test_snapshot_reads_for_the_app_are_compact_and_plain_snapshot_is_full(capsys, monkeypatch):
    monkeypatch.setenv("SM_SNAPSHOT_REVISIONS_AFTER", "0")
    full = json.loads(run(capsys, "snapshot")[1])
    monkeypatch.setenv("SM_SNAPSHOT_SLIM", "1")
    live = run(capsys, "snapshot")[1]
    wiki = run(capsys, "snapshot", "--wiki")[1]
    for output in [live, wiki]:
        assert output == json.dumps(json.loads(output), separators=(",", ":"), ensure_ascii=False) + "\n"
    assert json.loads(wiki) == {"wiki_seq": 0, "wiki": [], "diffs": [], "rebuild": None}
    assert json.loads(live) == {k: v for k, v in full.items() if k not in {"wiki", "diffs", "rebuild"}} | {"wiki_seq": 0}


@pytest.mark.parametrize("slim", ["0", "1"])
def test_snapshot_catches_up_every_revision_after_cursor(capsys, monkeypatch, slim):
    from shape_manipulator import config
    from shape_manipulator.store import Store

    monkeypatch.setenv("SM_SNAPSHOT_SLIM", slim)
    store = Store(config.load().db_path)

    def append(kind, **payload):
        return store.append(kind, subject="pkt_first", actor="test", payload=payload)

    append("packet_proposed", handle="k7", title="Show dates")
    seen = append("packet_revised")
    before = append("packet_revised")
    append("packet_go")
    minor = append("packet_revised_after_go")
    withdrawn = append("packet_reproposed_after_go")
    append("packet_no_go")
    for _ in range(40):
        store.append("shape_requested", subject="", actor="chief")
    store.close()

    view = json.loads(run(capsys, "snapshot")[1])
    assert not view["packets"] and "packet_revisions" not in view
    assert all(event["kind"] == "shape_requested" for event in view["events"])
    monkeypatch.setenv("SM_SNAPSHOT_REVISIONS_AFTER", str(seen.seq))
    view = json.loads(run(capsys, "snapshot")[1])
    assert view["version"] == 1
    assert view["packet_revisions"] == [
        {"seq": e.seq, "ts": e.ts, "subject": e.subject, "kind": e.kind, "handle": "k7", "title": "Show dates"}
        for e in (before, minor, withdrawn)
    ]
    monkeypatch.setenv("SM_SNAPSHOT_REVISIONS_AFTER", str(view["through_seq"]))
    assert json.loads(run(capsys, "snapshot")[1])["packet_revisions"] == []


def test_heartbeat_fingerprints_packet_ids_and_states(capsys):
    from shape_manipulator import config, projector
    from shape_manipulator.store import Store

    store = Store(config.load().db_path)

    def fingerprint():
        return json.loads(run(capsys, "heartbeat")[1])["needs_you"]

    empty = fingerprint()
    store.append("packet_proposed", subject="pkt_aa", actor="chief", payload={"go_on_clear": True})
    assert fingerprint() == empty
    store.append("packet_flagged", subject="pkt_aa", actor="shaper")
    flagged = fingerprint()
    assert flagged != empty
    store.append("packet_revised", subject="pkt_aa", actor="shaper")
    proposed = fingerprint()
    assert proposed not in (empty, flagged)
    store.append("packet_discuss", subject="pkt_aa", actor="chief", payload={"note": "Include dates"})
    assert fingerprint() == empty
    assert not store.query(f"SELECT id FROM packets INDEXED BY packets_needing_you WHERE {projector.NEEDS_YOU}")
    packet, = json.loads(run(capsys, "snapshot")[1])["packets"]
    assert (packet["state"], packet["decision_note"]) == ("discuss", "Include dates")
    assert "Waiting on shaper" in run(capsys, "work")[1]
    store.append("packet_revised", subject="pkt_aa", actor="shaper")
    assert fingerprint() == proposed
    store.append("packet_go", subject="pkt_aa", actor="chief")
    store.append("packet_queued", subject="pkt_aa", actor="dispatcher")
    assert fingerprint() == empty  # queued hand-off
    store.append("packet_proposed", subject="pkt_bb", actor="shaper", payload={"execution": "attached"})
    assert fingerprint() not in (empty, proposed)  # same state, different packet
    store.append("packet_go", subject="pkt_bb", actor="chief")
    store.append("packet_queued", subject="pkt_bb", actor="dispatcher")
    assert fingerprint() == empty  # the implementer starts attached work automatically
    store.append("run_started", subject="pkt_bb", actor="dispatcher")
    store.append("run_blocked", subject="pkt_bb", actor="dispatcher", payload={"stop_reason": "plan_ready"})
    ready = fingerprint()
    assert ready != empty
    store.append("run_joined", subject="pkt_bb", actor="human:attach")
    assert fingerprint() == empty
    store.append("run_blocked", subject="pkt_aa", actor="dispatcher")
    blocked = fingerprint()
    assert blocked not in (empty, ready)
    store.append("run_failed", subject="pkt_aa", actor="dispatcher")
    assert fingerprint() not in (empty, blocked)
    code, _, _ = run(capsys, "call", "packet_dismiss", "id=aa", "note=Handled by another packet")
    assert code == 0 and fingerprint() == empty
    view = json.loads(run(capsys, "snapshot")[1])
    assert "pkt_aa" not in [p["id"] for p in view["packets"]]
    assert (view["events"][0]["kind"], view["events"][0]["subject"]) == ("packet_dismissed", "pkt_aa")
    store.close()


def test_refused_role_exits_nonzero(capsys):
    code, _, err = run(capsys, "call", "--role", "shaper", "packet_decide", "id=pkt_x", "decision=go")
    assert code == 2 and "may not call packet_decide" in err


def test_inspect_by_numeric_handle(capsys):
    from shape_manipulator import config
    from shape_manipulator.store import Store

    store = Store(config.load().db_path)
    store.append("packet_proposed", subject="pkt_12", actor="shaper")
    code, out, _ = run(capsys, "call", "event_query", "subject=12")
    assert code == 0 and json.loads(out)["events"][0]["subject"] == "pkt_12"
    code, out, _ = run(capsys, "call", "handoff_run", "id=12")
    assert code == 0 and json.loads(out)["packet_id"] == "pkt_12"
    store.append("packet_go", subject="pkt_12", actor="human:chief")
    code, out, _ = run(capsys, "call", "guidance_add", "packet_id=12", 'message="quoted"')
    assert code == 0
    seq = json.loads(out)["seq"]
    assert store.query_one("SELECT message FROM kickoff_guidance WHERE seq=?", (seq,))[0] == '"quoted"'
    assert run(capsys, "call", "guidance_edit", "packet_id=12", f"seq={seq}", "message=  true  ")[0] == 0
    assert store.query_one("SELECT message FROM kickoff_guidance WHERE seq=?", (seq,))[0] == "  true  "
    assert run(capsys, "call", "guidance_withdraw", "packet_id=12", f"seq={seq}")[0] == 0


def test_link_reports_an_unknown_packet(capsys):
    code, _, err = run(capsys, "link", "unknown", "13")
    assert code == 2 and "no packet with id or handle" in err


def test_named_instances(isolated_root, monkeypatch, capsys):
    monkeypatch.delenv("SM_HOME")
    assert run(capsys, "init", "app-one")[0] == 0
    assert run(capsys, "init", "app-two")[0] == 0
    assert (isolated_root / "app-one" / "config.toml").is_file()

    code, out, _ = run(capsys, "instances")
    assert "app-one" in out and "app-two" in out
    ports = {line.split()[0]: line.split()[1] for line in out.strip().splitlines()}
    assert ports["app-one"] != ports["app-two"]  # each instance gets its own port

    code, _, err = run(capsys, "status")  # two instances: must pick one
    assert code == 2 and "sm -i" in err

    code, out, _ = run(capsys, "-i", "app-one", "add", "only in app-one")
    assert code == 0
    _, out, _ = run(capsys, "-i", "app-two", "status", "--json")
    assert json.loads(out)["items"]["open"] == 0
    _, out, _ = run(capsys, "-i", "app-one", "status", "--json")
    assert json.loads(out)["items"]["open"] == 1


def test_instance_prefix_and_literal_init(isolated_root, monkeypatch, capsys):
    monkeypatch.delenv("SM_HOME")
    for name in ("csa", "sm-dev"):
        assert run(capsys, "init", name)[0] == 0
    assert "csa: 0 ideas" in run(capsys, "-i", "c", "status")[1]
    monkeypatch.setenv("SM_INSTANCE", "c")
    assert "csa: 0 ideas" in run(capsys, "status")[1]
    assert "sm-dev: 0 ideas" in run(capsys, "--instance", "s", "status")[1]

    assert run(capsys, "init", "c")[0] == 0
    assert (isolated_root / "c" / "config.toml").is_file()
    assert "c: 0 ideas" in run(capsys, "-i", "c", "status")[1]
    assert "csa: 0 ideas" in run(capsys, "-i", "cs", "status")[1]


def test_invalid_instance_selection(isolated_root, monkeypatch, capsys):
    from shape_manipulator import command_log

    monkeypatch.delenv("SM_HOME")
    for name in ("cx", "csa", "sm-dev"):
        assert run(capsys, "init", name)[0] == 0
    code, _, err = run(capsys, "-i", "c", "status")
    assert code == 2 and "ambiguous" in err and "csa, cx" in err and "sm-dev" not in err
    code, _, err = run(capsys, "-i", "zzz", "status")
    assert code == 2 and "unknown instance" in err and "zzz" in err
    assert not (isolated_root / "zzz").exists()
    monkeypatch.setenv("SM_INSTANCE", "cx")
    code, _, err = run(capsys, "-i", "cs", "config", "--all-instances", "merge_policy")
    assert code == 2 and "cannot be combined with -i" in err
    assert command_log.recent(isolated_root / "csa", "config", 1)[0]["exit_code"] == 2
    assert not command_log.recent(isolated_root / "cx", "config", 1)


def test_sm_home_overrides_both_selectors(monkeypatch, capsys):
    monkeypatch.setenv("SM_INSTANCE", "unknown")
    assert "demo: 0 ideas" in run(capsys, "status")[1]
    assert "demo: 0 ideas" in run(capsys, "-i", "other", "status")[1]


def test_home_resolves_environment_without_cli_selection(isolated_root, monkeypatch):
    from shape_manipulator import config

    monkeypatch.delenv("SM_HOME")
    config.init(isolated_root / "csa" / "config.toml")
    monkeypatch.setenv("SM_INSTANCE", "c")
    assert config.home() == isolated_root / "csa"
    monkeypatch.setenv("SM_INSTANCE", "zzz")
    with pytest.raises(config.InstanceError, match="unknown instance"):
        config.home()


def test_prefix_keeps_full_name_in_output_and_history(isolated_root, tmp_path, monkeypatch, capsys):
    import plistlib
    from shape_manipulator import command_log
    from shape_manipulator.store import Store

    monkeypatch.delenv("SM_HOME")
    assert run(capsys, "init", "csa")[0] == 0
    home = isolated_root / "csa"
    store = Store(home / "state.db")
    store.append("packet_proposed", actor="shaper", subject="pkt_aa", payload={"title": "Example"})
    store.append("run_started", actor="dispatcher", subject="pkt_aa",
                 payload={"thread_id": "thread", "worktree": str(tmp_path)})
    store.close()
    code, out, _ = run(capsys, "-i", "c", "status")
    assert code == 0 and "sm -i csa attach aa" in out
    entry, = command_log.recent(home, "status", 1)
    assert entry["exit_code"] == 0 and entry["args"] == {}
    assert not (isolated_root / "c").exists()

    preview = tmp_path / "plists"
    assert run(capsys, "-i", "c", "install-launchd", "--render-only", str(preview))[0] == 0
    serve, = preview.glob("*.serve.plist")
    job = plistlib.loads(serve.read_bytes())
    assert ".csa." in job["Label"] and job["EnvironmentVariables"]["SM_HOME"] == str(home.resolve())


def test_single_instance_is_picked_automatically(isolated_root, monkeypatch, capsys):
    monkeypatch.delenv("SM_HOME")
    assert run(capsys, "init", "solo")[0] == 0
    assert run(capsys, "add", "hello")[0] == 0
    assert (isolated_root / "solo" / "state.db").is_file()


def test_mcp_config_name(capsys):
    _, out, _ = run(capsys, "mcp-config", "chief", "--name", "sm-demo")
    assert list(json.loads(out)["mcpServers"]) == ["sm-demo"]


def test_chief_dry_run_research_tools(sm_home, tmp_path, capsys):
    from shape_manipulator import config
    from shape_manipulator.core import HANDLES

    cfg = config.load()
    cfg.project.update(repo_path=str(tmp_path / "main checkout"))
    (sm_home / "config.toml").write_text(config.render(cfg))
    code, out, _ = run(capsys, "chief", "--dry-run")
    assert code == 0
    copy = sm_home / "chief-code"
    assert out.splitlines()[0] == f"cd {copy}/.shell"
    argv = shlex.split(out.splitlines()[1])
    assert "--strict-mcp-config" in argv and "--add-dir" not in argv
    builtins = {
        "Agent", "Read", "Grep", "Glob", "Edit", "Write", "AskUserQuestion", "WebSearch", "WebFetch",
        "TaskStop", "ScheduleWakeup", "Bash", "Monitor",
    }
    assert set(argv[argv.index("--tools") + 1].split(",")) == builtins
    assert argv[argv.index("--agent") + 1] == "chief"
    definitions = json.loads(argv[argv.index("--agents") + 1])
    assert set(definitions) == {"chief", "investigator"}
    allowed = argv[argv.index("--allowedTools") + 1 : argv.index("--model")]
    packet_files = {"mcp__packet_files__read", "mcp__packet_files__search"}
    assert set(allowed) == {"Agent(investigator)", "mcp__sm", "WebSearch", "WebFetch", *packet_files}
    investigator = definitions["investigator"]
    assert investigator["model"] == "inherit" and str(copy / "current") in investigator["prompt"]
    reads = {name for name, spec in HANDLES.items() if "chief" in spec.roles and not spec.writes}
    # Reserved for the main chief.
    reads -= {"chief_launch", "chief_refresh", "chief_reload", "research_get", "research_thread_servers",
              "candidate_list", "arc_get", "pr_land_preview", "deployment_status", "notes_read"}
    reads -= {"service_logs", "service_status"}  # No managed service.
    reads -= {"diagnostic_list", "diagnostic_call"}
    reads -= {"project_list", "project_history"}
    assert set(investigator["tools"]) == {
        "Read", "Grep", "Glob", "WebFetch", "WebSearch", *packet_files, *("mcp__sm__" + h for h in reads),
    }
    assert "mcp__sm__pr_read" in investigator["tools"]
    chief_handles = {f"mcp__sm__{h}" for h, spec in HANDLES.items() if "chief" in spec.roles and h != "pr_read"}
    chief_handles -= {"mcp__sm__service_" + name for name in ("status", "logs", "deploy", "restart", "rollback")}
    chief_handles -= {"mcp__sm__diagnostic_list", "mcp__sm__diagnostic_call"}
    assert set(definitions["chief"]["tools"]) == ((builtins - {"Agent"}) | chief_handles |
                                                  {"Agent(investigator)", "mcp__chief_settings__change"})
    assert set(investigator["mcpServers"][0]) == {"packet_files"}
    assert set(definitions["chief"]["mcpServers"][0]) == {"chief_settings"}
    assert packet_files.isdisjoint(definitions["chief"]["tools"])
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS" not in settings["env"]
    assert settings["env"]["CLAUDE_CODE_FORK_SUBAGENT"] == "0"
    session_id = argv[argv.index("--session-id") + 1]
    assert str(UUID(session_id)) == session_id
    permissions = settings["permissions"]
    assert permissions["blockReadsOutsideWorkingDirectories"] and permissions["blockWritesOutsideWorkingDirectories"]
    assert "Edit(~/.claude/uploads/**)" in permissions["deny"]
    assert permissions["additionalDirectories"] == [str(Path.home() / ".claude/uploads" / session_id),
                                                     str(sm_home / "handins"), str(copy / "memory"),
                                                     str(copy / ".checkout-a"), str(copy / ".checkout-b"),
                                                     str(copy / "current")]
    assert not copy.exists()


def test_unconfigured_chief_can_delegate_without_a_checkout(capsys):
    code, out, _ = run(capsys, "chief", "--dry-run")
    assert code == 0 and "--add-dir" not in out
    argv = shlex.split(out.splitlines()[1])
    agent = json.loads(argv[argv.index("--agents") + 1])["investigator"]
    assert "no code copy" in agent["prompt"] and "mcp__sm__status" in agent["tools"]


@pytest.mark.parametrize(("old_files", "new_files"), [(True, False), (False, True), (True, True)])
def test_chief_launch_migrates_memory_once(sm_home, monkeypatch, capsys, old_files, new_files):
    legacy, memory = sm_home / "chief-memory", sm_home / "chief-code/memory"
    legacy.mkdir()
    memory.mkdir(parents=True)
    if old_files:
        (legacy / "MEMORY.md").write_text("old index")
        (legacy / ".topics").mkdir()
        (legacy / ".topics/notes.md").write_text("old topic")
    if new_files:
        (memory / "MEMORY.md").write_text("new index")
    monkeypatch.chdir(sm_home)
    launches = []
    monkeypatch.setattr(cli, "_interactive", lambda argv: launches.append((Path.cwd(), argv)) or 0)
    assert run(capsys, "chief", "--dry-run")[0] == 0 and legacy.exists()
    code, _, err = run(capsys, "chief")
    assert code == 0 and not legacy.exists()
    if old_files and new_files:
        imported, = memory.glob("imported-chief-memory-*")
        assert str(imported) in err
    else:
        imported = memory
    if old_files:
        assert (imported / "MEMORY.md").read_text() == "old index"
        assert (imported / ".topics/notes.md").read_text() == "old topic"
    if new_files:
        assert (memory / "MEMORY.md").read_text() == "new index"
    before = set(memory.rglob("*"))
    assert run(capsys, "chief", "--continue") == (0, "", "")
    assert set(memory.rglob("*")) == before and not legacy.exists()
    assert len(launches) == 2
    assert all(cwd == memory.parent / ".shell" and "--add-dir" not in argv for cwd, argv in launches)
    for _, argv in launches:
        session_id = argv[argv.index("--session-id") + 1]
        assert list((Path.home() / ".claude/uploads" / session_id).iterdir()) == []


@pytest.mark.parametrize("linked", ["chief-memory", "chief-code", "chief-code/memory"])
def test_chief_refuses_linked_memory_paths(sm_home, tmp_path, capsys, linked):
    outside = tmp_path / "other"
    outside.mkdir()
    (outside / "note").write_text("other memory")
    path = sm_home / linked
    path.parent.mkdir(exist_ok=True)
    path.symlink_to(outside, target_is_directory=True)
    code, _, err = run(capsys, "chief")
    assert code == 1 and str(path) in err
    assert path.is_symlink() and list(outside.iterdir()) == [outside / "note"]


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("bash_args", [[], ["--no-bash"]])
@pytest.mark.parametrize("mode, expected_mode", [(None, "auto"), ("manual", "default")])
def test_chief_dry_run_selects_session(sm_home, capsys, monkeypatch, resume, bash_args, mode, expected_mode):
    from shape_manipulator import config

    cfg = config.load()
    sid = str(uuid4())
    workspace = sm_home / "chief-code"
    slug = re.sub(r"[^a-zA-Z0-9]", "-", str(workspace))
    projects = Path.home() / ".claude/projects"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(projects.parent))
    transcript = projects / slug / f"{sid}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(json.dumps({"type": "user", "cwd": str(workspace),
                                      "permissionMode": "auto" if mode else "default"}) + "\n")
    cfg.project.update(repo_path="/tmp/code")
    if mode:
        cfg.policy["chief_permission_mode"] = mode
    else:
        del cfg.policy["chief_permission_mode"]
    (sm_home / "config.toml").write_text(config.render(cfg))
    cfg = config.load()
    code, plain, _ = run(capsys, "chief", "--dry-run", *bash_args)
    assert code == 0
    assert f"--permission-mode {expected_mode}" in plain
    _, argv, _ = cli.chief_command(cfg, sm_home)
    assert argv[-1].splitlines()[-1] in plain
    assert "--add-dir" not in plain
    assert "--continue" not in plain and "--resume" not in plain and "--system-prompt-snapshot" not in plain
    session_args = ["--resume", sid] if resume else ["--continue"]
    code, resumed, _ = run(capsys, "chief", "--dry-run", *bash_args, *session_args)
    assert code == 0
    resumed_cmd = shlex.split(resumed.splitlines()[1])
    assert resumed_cmd[resumed_cmd.index("--permission-mode") + 1] == expected_mode
    assert resumed_cmd[-4:] == ["--resume", sid if resume else str(transcript), "--system-prompt-snapshot", "off"]
    assert "--session-id" not in resumed_cmd and "--add-dir" not in resumed_cmd
    settings = json.loads(resumed_cmd[resumed_cmd.index("--settings") + 1])
    uploads = Path.home() / ".claude/uploads" / sid
    expected = [uploads, sm_home / "handins"]
    if not bash_args:
        expected.extend(workspace / name for name in ("memory", ".checkout-a", ".checkout-b", "current"))
    assert settings["permissions"]["additionalDirectories"] == list(map(str, expected))
    start, = settings["hooks"]["SessionStart"]
    assert str(uploads) in subprocess.check_output(shlex.split(start["hooks"][0]["command"]), text=True)
    assert not uploads.parent.exists()
    assert argv[-1].splitlines()[-1] in resumed


def test_chief_continue_and_resume_are_mutually_exclusive(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["chief", "--continue", "--resume", "abc"])
    assert exc.value.code == 2
    assert "argument --resume: not allowed with argument --continue" in capsys.readouterr().err


def test_chief_identity_warnings_and_legacy_hooks(sm_home, monkeypatch, tmp_path):
    from shape_manipulator import chief_launch, chief_reads, config

    sid = str(uuid4())
    job = "cafefeed"
    binary = tmp_path / "claude"
    binary.write_text("#!/bin/sh\n" + "echo '" + json.dumps([{
        "kind": "background", "sessionId": sid, "id": job}]) + "'\n")
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    memory = sm_home / "chief-code/memory"
    memory.mkdir(parents=True)
    # No boot record, code copy or attachment grant to trigger a facts hook.
    (sm_home / "handins").symlink_to(tmp_path)
    cwd, argv, _ = cli.chief_command(config.load(), sm_home, session=chief_launch.Session("resume", "picker", "picker"))
    hooks = json.loads(argv[argv.index("--settings") + 1])["hooks"]
    start, = hooks["SessionStart"][0]["hooks"]
    read = next(rule["hooks"][0] for rule in hooks["PreToolUse"] if re.fullmatch(rule["matcher"], "Read"))
    event = {"session_id": sid, "tool_name": "Read", "tool_input": {"file_path": str(memory / "note")}, "cwd": str(cwd)}

    def invoke(command, **fields):
        return subprocess.run(command, input=json.dumps(event | fields), capture_output=True, text=True)

    guard = shlex.split(read["command"])
    for command in (guard, guard[:-1], [sys.executable, "-I", chief_reads.__file__, str(memory), "wiki"]):
        result = invoke(command)
        assert result.returncode == 2
        assert "missing sm's chief launch arguments" in result.stderr
        assert "claude attach" in result.stderr and "background resume" in result.stderr
        assert f"claude stop {job}" in result.stderr and f"sm -i {sm_home.name} chief --continue" in result.stderr
    assert "missing sm's chief launch arguments" in invoke(guard, agent_type="investigator").stderr
    subagent = invoke(guard, agent_id="child", agent_type="other")
    assert subagent.returncode == 2 and "Only the main chief and the investigator" in subagent.stderr
    assert "claude stop" not in subagent.stderr
    command = shlex.split(start["command"])
    good = invoke(command, hook_event_name="SessionStart", agent_type="chief")
    assert good.returncode == 0 and not good.stdout and not good.stderr
    warning = invoke(command, hook_event_name="SessionStart")
    assert warning.returncode == 0
    payload = json.loads(warning.stdout)
    assert payload["systemMessage"] == payload["hookSpecificOutput"]["additionalContext"] == result.stderr.strip()


@pytest.mark.parametrize(("configured", "flags", "enabled"), [
    (None, [], True), ("true", ["--no-bash"], False), ("false", [], False),
    ("false", ["--allow-bash"], True), (None, ["--allow-bash"], True),
])
def test_chief_shell_permissions(sm_home, capsys, configured, flags, enabled):
    from shape_manipulator import config

    if configured:
        assert run(capsys, "config", "policy.chief_shell", configured) == (0, f"policy.chief_shell = {configured} (saved)\n", "")
    before = (sm_home / "config.toml").read_bytes()
    code, out, _ = run(capsys, "chief", "--dry-run", *flags)
    cwd = sm_home / "chief-code"
    assert code == 0 and out.splitlines()[0] == f"cd {cwd / '.shell' if enabled else cwd}"
    assert (sm_home / "config.toml").read_bytes() == before
    argv = shlex.split(out.splitlines()[1])
    definitions = json.loads(argv[argv.index("--agents") + 1])
    shell = {"Bash", "Monitor"}
    for tools in (argv[argv.index("--tools") + 1].split(","), definitions["chief"]["tools"]):
        assert shell.intersection(tools) == (shell if enabled else set())
    assert shell.isdisjoint(definitions["investigator"]["tools"])
    allowed = argv[argv.index("--allowedTools") + 1 : argv.index("--model")]
    assert shell.isdisjoint(allowed)
    assert argv[argv.index("--permission-mode") + 1] == "auto"
    settings = json.loads(argv[argv.index("--settings") + 1])
    permissions = settings["permissions"]
    assert "defaultMode" not in permissions
    assert not any(token in out for token in config.load().tokens.values())
    assert not (sm_home / "chief-code").exists()
    if not enabled:
        assert "sandbox" not in settings and "allow" not in permissions
        assert "mcpServers" not in definitions["chief"]
        assert "mcp__chief_settings__change" not in definitions["chief"]["tools"]
        return
    assert "allow" not in permissions
    assert permissions["ask"] == ["mcp__chief_settings__change"]
    sandbox = settings["sandbox"]
    assert sandbox["enabled"] and sandbox["failIfUnavailable"]
    assert sandbox["autoAllowBashIfSandboxed"] and not sandbox["allowUnsandboxedCommands"]
    assert not sandbox["excludedCommands"]
    files = sandbox["filesystem"]
    assert {"~/.claude/uploads", "~/Library/Application Support/rex/uploads"} <= set(files["denyWrite"])
    assert {str(sm_home / x) for x in ("config.toml", "mcp-chief.json")} <= set(files["denyRead"])
    assert str(sm_home / "config.toml") not in files["allowRead"]


def test_chief_permission_mode_existing_instance_and_invalid_settings(sm_home, capsys):
    from shape_manipulator import config

    key = "policy.chief_permission_mode"
    path = sm_home / "config.toml"
    before = path.read_bytes()
    assert run(capsys, "config", key) == (0, f"{key} = auto (default)\n", "")
    for value in ("default", "bypassPermissions", "dontAsk", "other"):
        code, _, err = run(capsys, "config", key, value)
        assert code == 1 and "auto or manual" in err
    assert path.read_bytes() == before
    assert run(capsys, "config", key, "manual") == (0, f"{key} = manual (saved)\n", "")
    assert run(capsys, "config", key) == (0, f"{key} = manual (saved)\n", "")
    assert run(capsys, "config", key, "auto") == (0, f"{key} = auto (saved)\n", "")
    with config.edit_config(path) as doc:
        doc["policy"]["chief_permission_mode"] = True
    code, out, err = run(capsys, "chief", "--dry-run")
    assert code and not out and f"{key} must be auto or manual" in err


@pytest.mark.parametrize(("key", "default", "changed"), [
    ("policy.chief_shell", "true", "false"),
])
def test_chief_boolean_per_instance_and_bulk_config(monkeypatch, capsys, key, default, changed):
    monkeypatch.delenv("SM_HOME")
    for name in ("first", "second"):
        assert run(capsys, "init", name)[0] == 0
    assert run(capsys, "-i", "first", "config", key, changed)[0] == 0
    assert run(capsys, "config", "--all-instances", key) == (
        0, f"first: {key} = {changed} (saved)\nsecond: {key} = {default} (default)\n", "")
    assert run(capsys, "config", "--all-instances", key, default)[0] == 0
    assert run(capsys, "-i", "first", "config", key) == (0, f"{key} = {default} (saved)\n", "")


def test_chief_shell_existing_instance_and_invalid_settings(sm_home, capsys):
    from shape_manipulator import config

    path = sm_home / "config.toml"
    assert run(capsys, "config", "policy.chief_shell") == (0, "policy.chief_shell = true (default)\n", "")
    assert "Bash" in run(capsys, "chief", "--dry-run")[1]
    before = path.read_bytes()
    assert run(capsys, "config", "policy.chief_shell", "no")[0] == 1
    assert path.read_bytes() == before
    with config.edit_config(path) as doc:
        doc["policy"]["chief_shell"] = "false"
    code, out, err = run(capsys, "chief", "--dry-run")
    assert code and not out and "policy.chief_shell must be true or false" in err


def test_chief_memory_and_write_guard_are_per_instance(sm_home, tmp_path):
    from shape_manipulator import config

    cfg = config.load()
    cfg.project.update(repo_path=str(tmp_path / "ordinary repo"))
    for home in (sm_home, tmp_path / "second chief's instance"):
        cwd, argv, _ = cli.chief_command(cfg, home)
        settings = json.loads(argv[argv.index("--settings") + 1])
        memory = home / "chief-code/memory"
        memory.mkdir(parents=True)
        assert settings["autoMemoryEnabled"] and settings["autoMemoryDirectory"] == str(memory)
        hook, = [h for h in settings["hooks"]["PreToolUse"] if h["matcher"] == "^(Edit|Write)$"]
        guard = shlex.split(hook["hooks"][0]["command"])
        (memory / "elsewhere").symlink_to(tmp_path, target_is_directory=True)
        for path, allowed in ((memory / "MEMORY.md", True), (memory / "elsewhere/file", False),
                              (home / "chief-memory/old.md", False), (memory / "../current/README.md", False),
                              (home / "chief-code/current/README.md", False),
                              (tmp_path / "ordinary repo/note", False), ("~/note.md", False)):
            event = {"cwd": str(cwd), "tool_input": {"file_path": str(path)}}
            result = subprocess.run(guard, input=json.dumps(event), text=True, capture_output=True)
            assert result.returncode == (0 if allowed else 2)


def chief_read_check(cfg, home, *, hosted=False):
    cwd, argv, _ = cli.chief_command(cfg, home, hosted=hosted)
    rules = json.loads(argv[argv.index("--settings") + 1])["hooks"]["PreToolUse"]
    hook, = [r for r in rules if re.fullmatch(r["matcher"], "Read") and re.fullmatch(r["matcher"], "mcp__sm__pr_read")]
    guard = shlex.split(hook["hooks"][0]["command"])

    def check(agent, name, allowed, *, session_id=None, agent_id=None, **args):
        assert re.fullmatch(hook["matcher"], name)
        event = {"agent_type": agent, "cwd": str(cwd), "tool_name": name, "tool_input": args}
        if session_id is not None:
            event["session_id"] = session_id
        if agent == "investigator" and agent_id is None:
            agent_id = "investigator-child"
        if agent_id is not None:
            event["agent_id"] = agent_id
        result = subprocess.run(guard, input=json.dumps(event), text=True, capture_output=True)
        assert result.returncode == (0 if allowed else 2), (event, result.stderr)
        if allowed:
            assert not result.stderr
            return result.stdout
        return result.stderr

    return check


@pytest.mark.parametrize("hosted", [False, True])
def test_investigator_status_leaves_arrivals_for_the_chief(sm_home, hosted):
    from shape_manipulator import config
    from shape_manipulator.core import Caller, Core
    from shape_manipulator.store import Store

    cfg = config.load()
    check = chief_read_check(cfg, sm_home, hosted=hosted)
    store = Store(cfg.db_path)
    core = Core(store)
    chief = Caller("chief", "human:chief", hosted=hosted)
    now = datetime(2026, 12, 10, tzinfo=UTC)
    core.clock = lambda: now
    item = core.intake_add(chief, "Review exports")["id"]
    core.item_hold(chief, item, "Wait for launch", 1)
    store.append("research_asked", actor=chief.actor, subject="q-1", payload={"question": "Which format?"})
    store.append("research_started", actor="sm:research", subject="q-1", payload={"run_id": "run-1"})
    store.append("research_finished", actor="sm:research", subject="q-1", payload={"state": "answered"})
    store.append("packet_proposed", actor="shaper", subject="pkt_a", payload={"handle": "k7", "title": "Export"})
    store.append("packet_go", actor="human:app", subject="pkt_a", payload={})
    store.append("pr_feedback_finished", actor="dispatcher", subject="pkt_a", payload={"outcome": "answered"})
    store.append("packet_merged", actor="harvester", subject="pkt_a", payload={"pr_url": "u"})
    now += timedelta(days=1)

    tool = "mcp__sm__status"
    before = store.max_seq()
    for args in ({}, {"peek": False, "since_seq": 0, "guidance_version": "g", "tools_version": "t"}, {"peek": True}):
        output = json.loads(check("investigator", tool, True, **args))["hookSpecificOutput"]
        assert output["hookEventName"] == "PreToolUse" and output["permissionDecision"] == "allow"
        assert output["updatedInput"] == {**args, "peek": True}
        core.status(chief, **output["updatedInput"])
        assert store.max_seq() == before
        assert not store.query("SELECT role FROM cursors WHERE role LIKE 'chief:%'")

    check("chief", tool, False, agent_id="child")
    assert check("chief", tool, True, peek=True) == ""
    preview = core.status(chief, peek=True)
    assert store.max_seq() == before
    assert check("chief", tool, True) == ""
    digest = core.status(chief)
    assert digest["research"]["answered"][0]["new_since_last_look"]
    assert digest["app_actions_since_last_look"][0]["action"] == "go"
    assert digest["pr_feedback_since_last_look"][0]["outcome"] == "answered"
    assert digest["holds_due_since_last_look"][0]["id"] == item
    assert digest["completions_since_last_look"][0]["packet_id"] == "pkt_a"
    assert len(store.events(kinds=["item_revisit_due"])) == 1
    seen = core.status(chief)
    assert seen["research"]["answered"] == []
    for key in digest:
        if key.endswith("_since_last_look"):
            assert digest[key] == preview[key] and seen[key] == []


def test_service_guard_reserves_changes_for_the_main_chief(sm_home):
    from shape_manipulator import config

    cfg = config.load()
    cfg.service_runbook = "ops/service.toml"
    check = chief_read_check(cfg, sm_home)
    for action in ("status", "deploy", "restart", "rollback", "logs"):
        tool = "mcp__sm__service_" + action
        check("chief", tool, True)
        check("investigator", tool, action == "logs")
        check("chief", tool, False, agent_id="subagent")


@pytest.mark.parametrize("hosted", [False, True])
@pytest.mark.parametrize("with_repo", [False, True])
def test_unknown_attachment_folder_refusal(sm_home, tmp_path, hosted, with_repo):
    from shape_manipulator import config

    cfg = config.load()
    if with_repo:
        cfg.project.update(repo_path=str(tmp_path / "repo"))
    check = chief_read_check(cfg, sm_home, hosted=hosted)
    folder = tmp_path / "New App" / "uploads"
    path = folder / "private.txt"
    message = check("chief", "Read", False, file_path=str(path))
    folder.mkdir(parents=True)
    path.write_text("private contents")
    assert check("chief", "Read", False, file_path=str(path)) == message
    assert str(folder) in message and "chief has no access" in message
    assert path.name not in message and "private contents" not in message
    assert "If this is an attachment" in message and "new app" in message
    if not with_repo:
        assert "no published code copy" in message
    if hosted:
        assert "paperclip" in message
        assert "terminal" not in message and "sm chief" not in message and "--continue" not in message
    else:
        assert "attach it through Claude Code" in message

    investigator = check("investigator", "Read", False, file_path=str(path))
    assert "The investigator can read" in investigator
    assert "attach it" not in investigator and "paperclip" not in investigator


def test_hosted_chief_reads_only_its_own_regular_uploads(sm_home):
    from shape_manipulator import chief_reads, chief_uploads, config

    check = chief_read_check(config.load(), sm_home, hosted=True)
    sid = str(uuid4())
    root = chief_reads.session_uploads(sid, prepare=True)
    ref, = chief_uploads.save(sid, [{"name": "note.md", "size": 4}], b"note")
    note = root / ref
    check("chief", "Read", True, session_id=sid, file_path=str(note))
    check("chief", "Read", False, session_id=str(uuid4()), file_path=str(note))
    check("investigator", "Read", False, session_id=sid, file_path=str(note))
    check("chief", "Read", False, session_id=sid, agent_id="child", file_path=str(note))
    outside = root.parent / "other.md"
    outside.write_text("private")
    (root / "alias").symlink_to(note)
    (root / "escape").symlink_to(outside)
    for path in (outside, root / ".." / outside.name, root / "alias", root / "escape"):
        check("chief", "Read", False, session_id=sid, file_path=str(path))
    (root / "alias").unlink()
    (root / "escape").unlink()
    link = root / "hardlink"
    link.hardlink_to(outside)
    assert "hard link" in check("chief", "Read", False, session_id=sid, file_path=str(link))
    for tool in ("Grep", "Glob"):
        assert "hard link" in check("chief", tool, False, session_id=sid, path=str(root), pattern="*")


def test_chief_session_uploads(sm_home):
    from shape_manipulator import config

    cfg = config.load()
    (sm_home / "chief-code/memory").mkdir(parents=True)
    check = chief_read_check(cfg, sm_home)
    sid = str(uuid4())
    uploads = Path.home() / ".claude/uploads"
    own, other = uploads / sid, uploads / str(uuid4())
    # Missing uploads are a normal file-tool lookup, including before the folder exists.
    check("chief", "Read", True, session_id=sid, file_path=f"~/.claude/uploads/{sid}/missing")
    assert not own.exists()
    own.mkdir(parents=True)
    other.mkdir()
    (own / "note").write_text("attached")
    (own / "link").symlink_to(other, target_is_directory=True)
    for tool, key, args in (("Read", "file_path", {}), ("Grep", "path", {"pattern": "note"}),
                            ("Glob", "path", {"pattern": "*.md"})):
        suffix = "note" if tool == "Read" else ""
        valid = {key: str(own / suffix), **args}
        check("chief", tool, True, session_id=sid, **valid)
        check("investigator", tool, False, session_id=sid, **valid)
        check("chief", tool, False, session_id=sid, agent_id="child", **valid)
        for invalid in (None, "", ".", "..", str(own), other.name):
            assert "this session's own" in check("chief", tool, False, session_id=invalid, **valid)
        for outside in (other / suffix, uploads, own / ".." / other.name / suffix, own / "link" / suffix):
            check("chief", tool, False, session_id=sid, **{key: str(outside), **args})
    for pattern in (str(other / "*"), "../*", "~/.claude/uploads/*"):
        check("chief", "Glob", False, session_id=sid, path=str(own), pattern=pattern)
        check("chief", "Grep", False, session_id=sid, path=str(own), pattern="note", glob=pattern)
    check("chief", "Glob", False, session_id=sid, path=str(own), pattern="link/*.md")
    own.rename(uploads / "original")
    own.symlink_to(other, target_is_directory=True)
    check("chief", "Read", False, session_id=sid, file_path=str(own / "note"))


@pytest.mark.parametrize("linked", [".claude", "uploads", "session"])
def test_chief_launch_skips_linked_upload_directories(sm_home, tmp_path, linked):
    from shape_manipulator import config

    sid = str(uuid4())
    claude = Path.home() / ".claude"
    directory = {".claude": claude, "uploads": claude / "uploads", "session": claude / "uploads" / sid}[linked]
    directory.parent.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    directory.symlink_to(outside, target_is_directory=True)
    from shape_manipulator.chief_launch import Session

    cfg = config.load()
    _, argv, _ = cli.chief_command(cfg, sm_home, session=Session.select(sm_home, resume=sid), prepare_uploads=True)
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert settings["permissions"]["additionalDirectories"] == [str(sm_home / "handins"),
                                                                  str(sm_home / "chief-code/memory")]
    assert not list(outside.iterdir())


@pytest.mark.parametrize("allow_bash", [False, True])
def test_chief_rex_uploads(sm_home, capsys, allow_bash):
    from shape_manipulator import config

    cfg = config.load()
    (sm_home / "config.toml").write_text(config.render(cfg))
    rex = Path.home() / "Library/Application Support/rex/uploads"
    image = rex / "phone" / "screenshot.png"
    check_before_upload = chief_read_check(cfg, sm_home)
    image.parent.mkdir(parents=True)
    image.touch()
    assert "relaunch with sm chief --continue" in check_before_upload("chief", "Read", False, file_path=str(image))

    code, out, _ = run(capsys, "chief", "--dry-run", *([] if allow_bash else ["--no-bash"]))
    assert code == 0
    argv = shlex.split(out.splitlines()[1])
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert str(rex) in settings["permissions"]["additionalDirectories"]
    assert "Edit(~/Library/Application Support/rex/uploads/**)" in settings["permissions"]["deny"]
    if allow_bash:
        assert "~/Library/Application Support/rex/uploads" in settings["sandbox"]["filesystem"]["denyWrite"]
    write_rule, = [r for r in settings["hooks"]["PreToolUse"] if re.fullmatch(r["matcher"], "Write")]
    (sm_home / "chief-code/memory").mkdir(parents=True)
    for name in ("Edit", "Write"):
        assert re.fullmatch(write_rule["matcher"], name)
        event = {"tool_name": name, "tool_input": {"file_path": str(image)}}
        result = subprocess.run(shlex.split(write_rule["hooks"][0]["command"]), input=json.dumps(event),
                                text=True, capture_output=True)
        assert result.returncode == 2

    check = chief_read_check(cfg, sm_home)
    (rex / "elsewhere").symlink_to(sm_home, target_is_directory=True)
    for tool, key, suffix, args in (("Read", "file_path", "screenshot.png", {}),
                                    ("Grep", "path", "", {"pattern": "image"}),
                                    ("Glob", "path", "", {"pattern": "**/*.png"})):
        request = {key: str(image.parent / suffix), **args}
        assert check("chief", tool, True, **request) == ""
        assert "reserved for the main chief" in check("investigator", tool, False, **request)
        for agent in ("chief", "other"):
            assert "subagent has no file-read access" in check(agent, tool, False, agent_id="child", **request)
        for path, reason in ((rex / "elsewhere" / suffix, "symlink"), (rex / "phone/.." / suffix, ".. component")):
            assert reason in check("chief", tool, False, **{key: str(path), **args})
    for pattern, reason in (("../*", "relative glob"), (str(sm_home / "*"), "relative glob"),
                            ("~/*", "relative glob"), ("elsewhere/*", "symlink")):
        assert reason in check("chief", "Glob", False, path=str(rex), pattern=pattern)
        assert reason in check("chief", "Grep", False, path=str(rex), pattern="note", glob=pattern)
    rex.rename(rex.with_name("original"))
    rex.symlink_to(sm_home, target_is_directory=True)
    assert "symlink" in check("chief", "Read", False, file_path=str(image))


@pytest.mark.parametrize("component", ["Library", "Application Support", "rex", "uploads"])
def test_chief_skips_rex_grant_with_symlink_component(sm_home, component):
    from shape_manipulator import config

    rex = Path.home() / "Library/Application Support/rex/uploads"
    path = next(p for p in (rex, *rex.parents) if p.name == component)
    outside = sm_home / "elsewhere"
    outside.mkdir()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(outside, target_is_directory=True)
    rex.mkdir(parents=True, exist_ok=True)
    _, argv, _ = cli.chief_command(config.load(), sm_home, prepare_uploads=True)
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert str(rex) not in settings["permissions"]["additionalDirectories"]
    assert "--rex-uploads" not in str(settings["hooks"])


def test_checkout_refusal_points_to_published_copy(sm_home, tmp_path):
    from shape_manipulator import config

    cfg = config.load()
    repo = tmp_path / "main checkout"
    alias = tmp_path / "configured checkout"
    alias.symlink_to(repo, target_is_directory=True)
    cfg.project.update(repo_path=str(alias))
    check = chief_read_check(cfg, sm_home)
    current = sm_home / "chief-code/current"
    path = repo / "notes.md"
    repo.mkdir()
    path.touch()
    message = check("chief", "Read", False, file_path=str(path))
    assert message == check("chief", "Read", False, file_path=str(alias / path.name))
    assert "chief can read files under" in message and f"published copy at {current}" in message
    assert "Ask the investigator" not in message
    current.mkdir(parents=True)
    (current / path.name).touch()
    message = check("chief", "Read", False, file_path=str(path))
    assert "repo checkout" in message and str(current) in message
    assert "Ask the investigator" not in message
    (current / path.name).unlink()
    (current / path.name).symlink_to(sm_home / "config.toml")
    assert "Ask the investigator" not in check("chief", "Read", False, file_path=str(path))
    assert "Ask the investigator" not in check("chief", "Read", False, file_path=str(sm_home / "config.toml"))


@pytest.mark.parametrize("shell", [True, False])
def test_unconfigured_chief_cannot_read_a_leftover_checkout(sm_home, shell):
    from shape_manipulator import config

    copy = sm_home / "chief-code/current"
    copy.mkdir(parents=True)
    (copy.parent / "memory").mkdir()
    cfg = config.load()
    cfg.policy["chief_shell"] = shell
    check = chief_read_check(cfg, sm_home)
    check("chief", "Grep", True, path=str(copy.parent / "memory") if shell else "memory")
    check("chief", "Grep", False)
    for agent in ("chief", "investigator"):
        check(agent, "Read", False, file_path=str(copy / "source"))


@pytest.mark.parametrize("grant", ["wiki", "transition"])
def test_chief_read_hook_accepts_older_launch_arguments(sm_home, grant):
    from shape_manipulator import chief_reads, config

    memory = sm_home / "chief-code/memory"
    memory.mkdir(parents=True)
    code = memory.parent / "current"
    code.mkdir()
    rex = Path.home() / "Library/Application Support/rex/uploads"
    rex.mkdir(parents=True)
    for paths in ([], [str(code)], [str(code), str(config.load().db_path)]):
        guard = [sys.executable, "-I", chief_reads.__file__, str(memory), grant, *paths]
        for agent, path, status in (("chief", memory, 0), ("investigator", code, 0 if paths else 2),
                                    ("chief", code, 0 if grant == "transition" else 2), ("chief", rex, 2)):
            event = {"agent_type": agent, "cwd": str(memory.parent), "tool_name": "Grep",
                     "tool_input": {"path": str(path), "pattern": "test"}}
            result = subprocess.run(guard, input=json.dumps(event), text=True, capture_output=True)
            assert result.returncode == status, result.stderr


@pytest.mark.parametrize("project", [{}, {"transition": False}, {"transition": True}])
def test_chief_and_investigator_read_scopes(sm_home, tmp_path, project):
    from shape_manipulator import config

    cfg = config.load()
    cfg.project.update(**project, repo_path=str(tmp_path / "main checkout"))
    assert "transition" not in config.render(cfg)
    check = chief_read_check(cfg, sm_home)
    assert "Only the investigator can call pr_read" in check("chief", "mcp__sm__pr_read", False, id="k7")
    check("investigator", "mcp__sm__pr_read", True, id="k7")
    memory, copy = sm_home / "chief-code/memory", sm_home / "chief-code/current"
    slot = copy.parent / ".checkout-a"
    slot.mkdir(parents=True)
    copy.symlink_to(slot)
    memory.mkdir()
    (slot / "outside").symlink_to(memory)
    for name, args in [("Read", {"file_path": str(copy / "source")}), ("Grep", {"path": str(copy)}),
                       ("Glob", {"path": str(copy), "pattern": "**/*.md"})]:
        check("investigator", name, True, agent_id="child", **args)
        check("chief", name, True, **args)
    check("chief", "Read", True, file_path=str(memory / "prefs"))
    check("chief", "Grep", True, path="memory")
    check("chief", "Glob", True, path="memory", pattern="*.md")
    check("chief", "Grep", True)
    (slot / "escape").symlink_to(sm_home)
    check("chief", "Read", False, file_path=str(copy / "escape/config.toml"))
    check("chief", "Read", False, file_path=str(copy / "../memory/prefs"))
    check("chief", "Glob", False, path=str(copy), pattern="../*")
    check("investigator", "Read", False, agent_id="child", file_path=str(memory / "prefs"))
    check("investigator", "Read", False, file_path=str(copy / "outside/prefs"))
    check("investigator", "Read", False, file_path=str(sm_home / "config.toml"))
    check("investigator", "Grep", False)  # Default path is the session cwd.
    check("investigator", "Glob", False, path=str(copy), pattern=str(memory / "*"))
    check("investigator", "Glob", False, path=str(copy), pattern="../memory/*")
    # An already running session follows publication switches and loses access to the standby slot.
    new = copy.parent / ".checkout-b"
    new.mkdir()
    copy.unlink()
    copy.symlink_to(new)
    check("investigator", "Read", True, file_path=str(copy / "source"))
    check("investigator", "Read", False, file_path=str(slot / "source"))
    copy.unlink()
    copy.symlink_to(memory)
    check("investigator", "Read", False, file_path=str(copy / "prefs"))


@pytest.mark.parametrize("terminal", ["packet_merged", "packet_abandoned"])
def test_worktree_read_hook_follows_live_packets(sm_home, tmp_path, terminal):
    from shape_manipulator import config
    from shape_manipulator.store import Store

    cfg = config.load()
    cfg.project.update(repo_path=str(tmp_path / "main checkout"))
    cfg.db_path = tmp_path / "project state.sqlite"
    check = chief_read_check(cfg, sm_home)
    memory = sm_home / "chief-code/memory"
    memory.mkdir(parents=True)
    db = Store(cfg.db_path)
    tree = sm_home / "worktrees/pkt_example/repo"
    tree.mkdir(parents=True)
    note = tree / "spike.md"
    note.touch()
    (tree / "other").symlink_to(sm_home)
    unknown = tree.parent / "unknown"
    unknown.mkdir()
    (unknown / "spike.md").touch()
    db.append("packet_proposed", subject="pkt_example", actor="test", payload={"execution": "attached"})
    db.append("run_started", subject="pkt_example", actor="test", payload={"worktree": str(tree)})
    for name, args in [("Read", {"file_path": str(note)}), ("Grep", {"path": str(tree)}),
                       ("Glob", {"path": str(tree), "pattern": "**/*.md"})]:
        check("investigator", name, True, **args)
        assert "Ask the investigator" in check("chief", name, False, **args)
    check("investigator", "Read", False, file_path=str(unknown / "spike.md"))
    check("investigator", "Read", False, file_path=str(tree / "../repo/spike.md"))
    check("investigator", "Grep", False, path=str(tree / "other"))
    check("investigator", "Glob", False, path=str(tree), pattern=str(memory / "*"))
    check("investigator", "Glob", False, path=str(tree), pattern="../*")
    for kind in ("run_blocked", "run_joined", "pr_opened", "pr_merge_blocked"):
        db.append(kind, subject="pkt_example", actor="test")
        check("investigator", "Read", True, file_path=str(note))
    db.append(terminal, subject="pkt_example", actor="test")
    check("investigator", "Read", False, file_path=str(note))
    assert "Ask the investigator" not in check("chief", "Read", False, file_path=str(note))
    db.close()


def test_chief_prompt_renders(sm_home):
    from shape_manipulator import cli, config

    cfg = config.load(sm_home / "config.toml")
    cfg.project = {"name": "demo", "repo_path": "/tmp"}
    _, argv, _ = cli.chief_command(cfg, sm_home)
    prompt = argv[-1]
    stamp = prompt.splitlines()[-1]
    assert re.fullmatch(r"sm chief guidance version: [0-9a-f]{64}", stamp)
    assert "**demo**" in prompt and "wiki_gap" in prompt and "{" not in prompt
    assert "## Product" in prompt and "## Release vision — <name>" in prompt
    assert "investigator" in prompt
    assert "Bash and Monitor" in prompt and "$SM_CHIEF_SCRATCH" in prompt and "tests" in prompt
    assert "Do not change the project's code" in prompt and "only through approved packets" in prompt
    assert "app_actions_since_last_look" in prompt
    assert "~/.claude/uploads/<session-id>/" in prompt
    assert "~/Library/Application Support/rex/uploads/" in prompt


def test_work_and_status_show_the_board(capsys):
    from shape_manipulator import config
    from shape_manipulator.core import Caller, Core
    from shape_manipulator.store import Store

    cfg = config.load()
    core = Core(Store(cfg.db_path))
    chief, shaper = Caller.for_role("chief"), Caller.for_role("shaper", "t")
    a = core.intake_add(chief, "a")["id"]
    b = core.intake_add(chief, "b")["id"]
    proposed = core.packet_propose(shaper, "Waiting one", "S", "body", [a], "r")
    waiting, waiting_handle = proposed["id"], proposed["handle"]
    revision = core.packet_revise(shaper, waiting_handle, "updated body", "clarified scope")
    approved = core.packet_propose(shaper, "Approved one", "M", "body", [b], "r", execution="attached")["id"]
    core.packet_decide(chief, approved, "go")
    core.tension_open(shaper, "Which shelf?", "body", [])
    lesson = core.intervention_log(chief, waiting, "Redid the labels", "Copy was still in review")["id"]
    dropped = core.intervention_log(chief, waiting, "Replaced old icons", "Artwork was changing")["id"]
    core.lesson_close(chief, dropped, "dropped", "Artwork is final")

    for argv in (("work",), ("status",)):
        code, out, _ = run(capsys, *argv)
        assert code == 0
        assert "0 ideas in intake, 1 open question, 0 wiki gaps" in out
        assert "Waiting for your decision" in out and f"  {waiting_handle}  " in out and waiting not in out
        assert "Waiting one (revised)" in out
        assert "Approved, not dispatched yet" in out and "dispatch --once" in out and "attached" in out
        assert "Which shelf?" in out
        assert "Active lessons" in out and f"#{lesson}  packet {waiting_handle}" in out
        assert "Redid the labels" in out and "Copy was still in review" in out and "Replaced old icons" not in out
    code, out, _ = run(capsys, "status", "--json")
    status = json.loads(out)
    proposal, = status["awaiting_decision"]
    active = status["active_lessons"]
    assert [entry["id"] for entry in active] == [lesson]
    assert proposal["id"] == waiting and proposal["revised_seq"] == revision["seq"]
    code, out, _ = run(capsys, "snapshot")
    assert code == 0
    snapshot = json.loads(out)
    packets = {p["id"]: p for p in snapshot["packets"]}
    assert snapshot["active_lessons"] == active
    assert packets[waiting]["revised_seq"] == revision["seq"] and packets[approved]["revised_seq"] is None
    code, _, err = run(capsys, "attach", waiting_handle.upper())
    assert code == 2 and "not started yet" in err


def test_config_with_legacy_front_role_explains_the_rename(tmp_path):
    from shape_manipulator import config

    path = tmp_path / "config.toml"
    path.write_text('[roles]\nfront = "tok"\n')
    with pytest.raises(SystemExit, match="rename `front =` to `chief =`"):
        config.load(path)


@pytest.mark.parametrize(("execution", "state", "by_id"), [
    ("attached", "blocked", False), ("handoff", "blocked", True),
    ("handoff", "running", False), ("handoff", "pr_open", True),
])
def test_attach_execs_in_worktree_and_records_join(sm_home, tmp_path, archive_codex, execution, state, by_id):
    from shape_manipulator import config
    from shape_manipulator.store import Store

    cfg = config.load()
    repo = tmp_path / 'project "🔧"'
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                    "commit", "-q", "--allow-empty", "-m", "base"], cwd=repo, check=True)
    cfg.project["repo_path"] = str(repo)
    (sm_home / "config.toml").write_text(config.render(cfg))
    store = Store(cfg.db_path)
    pid = "pkt_x1"
    worktree = tmp_path / "working tree"
    subprocess.run(["git", "worktree", "add", "--quiet", "--detach", str(worktree)], cwd=repo, check=True)
    store.append("packet_proposed", actor="shaper", subject=pid, payload={"execution": execution})
    # Missing harness is how pre-upgrade app-server runs appear in the event log.
    store.append("run_started", actor="dispatcher", subject=pid,
                 payload={"run_id": "old-run", "thread_id": "thread", "worktree": str(worktree)})
    if state == "blocked":
        store.append("run_blocked", actor="dispatcher", subject=pid, payload={"question": "Which order?"})
    if state == "pr_open":
        store.append("pr_opened", actor="harvester", subject=pid, payload={"pr_url": "https://gh/pr/1"})
    handle, harness = store.query_one("SELECT handle,harness FROM packets")
    assert harness == "codex"
    command = [sys.executable, "-m", "shape_manipulator.cli", "attach", pid if by_id else handle.upper()]
    if state == "pr_open":
        (archive_codex / "archived" / "thread").touch()
        error = archive_codex / "error"
        error.touch()
        failed = subprocess.run(command, capture_output=True, text=True)
        assert failed.returncode == 2 and "archive unavailable" in failed.stderr
        assert not store.events(kinds=["run_joined"])
        error.unlink()
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    git_dir = (worktree / ".git").read_text().removeprefix("gitdir: ").rstrip("\n")
    roots = json.dumps([str(repo / ".git"), git_dir, str(sm_home / "artifacts")], ensure_ascii=False)
    assert result.stdout.splitlines() == [
        str(worktree), "resume", "--no-daemon", "-c", "sandbox_workspace_write.network_access=true",
        "-c", f"sandbox_workspace_write.writable_roots={roots}", "-c", artifact_option(sm_home, pid, store), "thread",
    ]
    assert (archive_codex / "calls").read_text().splitlines() == (
        ["thread/unarchive thread"] * 2 if state == "pr_open" else [])
    joined, = store.events(kinds=["run_joined"])
    assert (joined.subject, joined.actor) == (pid, "human:attach")
    assert joined.payload == {"thread_id": "thread"}
    assert store.query_one("SELECT state FROM packets")[0] == ("pr_open" if state == "pr_open" else "running")
    assert store.verify() == []


@pytest.mark.parametrize("recorded", [
    pytest.param({"model": 'run-"model"', "reasoning_effort": "xhigh", "service_tier": "priority"}, id="recorded"),
    pytest.param({}, id="legacy-with-active-override"),
    pytest.param({"model": "", "reasoning_effort": "high", "service_tier": "default"}, id="partial-record"),
])
def test_terminal_attach_leaves_settings_to_the_thread(sm_home, tmp_path, archive_codex, recorded):
    from shape_manipulator import config
    from shape_manipulator.store import Store

    cfg = config.load()
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    cfg.project["repo_path"] = str(repo)
    cfg.implementer = {
        "model": "instance-model", "reasoning_effort": "low", "service_tier": "default",
        "overrides": {"service_tier": {"value": "fast", "until": datetime.now(UTC) + timedelta(hours=1)}},
    }
    (sm_home / "config.toml").write_text(config.render(cfg))
    store = Store(cfg.db_path)
    pid = "pkt_x1"
    store.append("packet_proposed", actor="shaper", subject=pid)
    store.append("run_started", actor="dispatcher", subject=pid,
                 payload={"worktree": str(repo), "thread_id": "thread", "model": "earlier-model"})
    store.append("run_started", actor="dispatcher", subject=pid, payload={"resumed": True, **recorded})
    # A reply claim clears the packet projection before Codex reports the next turn's settings.
    store.append("run_resumed", actor="dispatcher", subject=pid, payload={"run_id": "reply"})

    roots = json.dumps([str(repo / ".git")] * 2 + [str(sm_home / "artifacts")])
    for _ in range(2):  # First join and hand-off rejoin.
        result = subprocess.run([sys.executable, "-m", "shape_manipulator.cli", "attach", pid],
                                capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == [
            str(repo), "resume", "--no-daemon", "-c", "sandbox_workspace_write.network_access=true",
            "-c", f"sandbox_workspace_write.writable_roots={roots}", "-c", artifact_option(sm_home, pid, store), "thread",
        ]


@pytest.mark.parametrize("legacy", [False, True])
def test_attached_first_join_and_rejoin_after_replay(sm_home, tmp_path, archive_codex, legacy):
    from shape_manipulator import config
    from shape_manipulator.overview import snapshot
    from shape_manipulator.store import Store

    cfg = config.load()
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    cfg.project["repo_path"] = str(repo)
    cfg.implementer = {"model": "instance", "reasoning_effort": "low", "service_tier": "fast"}
    (sm_home / "config.toml").write_text(config.render(cfg))
    store = Store(cfg.db_path)
    pid = "pkt_a1"
    store.append("packet_proposed", actor="shaper", subject=pid, payload={"route": "complex"})
    go = {"execution": "attached"}
    if legacy:
        go["route"] = "default"  # An explicit reset written by an older chief.
    store.append("packet_go", actor="human:chief", subject=pid, payload=go)
    settings = {} if legacy else {"model": "planned", "reasoning_effort": "high", "service_tier": "default"}
    store.append("run_started", actor="dispatcher", subject=pid,
                 payload={"run_id": "plan", "thread_id": "thread", "worktree": str(repo), **settings})
    store.append("run_blocked", actor="dispatcher", subject=pid, payload={"stop_reason": "plan_ready"})
    store.rebuild_index()
    packet, = snapshot(cfg)["packets"]
    assert "route" not in packet and packet.get("model") == settings.get("model")
    assert packet["model"] == settings.get("model")

    writable = [str(repo / ".git")] * 2 + [str(sm_home / "artifacts")]
    if not legacy:
        notes = sm_home / "conversation-notes/plan"
        notes.mkdir(parents=True)
        writable.append(str(notes))
    roots = json.dumps(writable)
    base = [str(repo), "resume", "--no-daemon", "-c", "sandbox_workspace_write.network_access=true",
            "-c", f"sandbox_workspace_write.writable_roots={roots}", "-c", artifact_option(sm_home, pid, store)]
    for _ in range(2):
        result = subprocess.run([sys.executable, "-m", "shape_manipulator.cli", "attach", pid],
                                capture_output=True, text=True, check=True)
        assert result.stdout.splitlines() == [*base, "thread"]
        store.rebuild_index()
    assert len(store.events(kinds=["run_joined"])) == 2
    assert store.verify() == []


def test_terminal_attach_rejects_git_dir_outside_project(sm_home, tmp_path, archive_codex):
    from shape_manipulator import config
    from shape_manipulator.store import Store

    cfg = config.load()
    repo, unrelated = tmp_path / "repo", tmp_path / "unrelated"
    for path in (repo, unrelated):
        subprocess.run(["git", "init", "-q", str(path)], check=True)
    cfg.project["repo_path"] = str(repo)
    (sm_home / "config.toml").write_text(config.render(cfg))
    store = Store(cfg.db_path)
    pid = "pkt_x1"
    store.append("packet_proposed", actor="shaper", subject=pid)
    store.append("run_started", actor="dispatcher", subject=pid,
                 payload={"thread_id": "thread", "worktree": str(unrelated)})
    archived = archive_codex / "archived" / "thread"
    archived.touch()
    result = subprocess.run([sys.executable, "-m", "shape_manipulator.cli", "attach", pid],
                            capture_output=True, text=True)
    assert result.returncode == 2 and f"{unrelated / '.git'} is outside {repo / '.git'}" in result.stderr
    assert archived.exists() and not store.events(kinds=["run_joined"])


def test_attach_rejects_retired_app_flag(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["attach", "k7", "--app"])
    assert exc.value.code == 2
    assert "unrecognized arguments: --app" in capsys.readouterr().err


def test_attach_requires_thread_worktree_and_supported_harness(capsys, tmp_path):
    from shape_manipulator import config
    from shape_manipulator.store import Store

    store = Store(config.load().db_path)
    pid = "pkt_x1"
    store.append("packet_proposed", actor="shaper", subject=pid)
    store.append("run_started", actor="human:work", subject=pid, payload={"run_id": "attached"})
    assert "legacy run" in run(capsys, "attach", pid)[2]
    store.append("run_started", actor="dispatcher", subject=pid, payload={"thread_id": "t"})
    assert "no recorded worktree" in run(capsys, "attach", pid)[2]
    store.append("run_started", actor="dispatcher", subject=pid, payload={"worktree": str(tmp_path), "harness": "other"})
    code, _, error = run(capsys, "attach", pid)
    assert code and "recorded harness 'other'" in error
    assert not store.events(kinds=["run_joined"])


def test_work_has_no_launch_option():
    with pytest.raises(SystemExit) as exc:
        cli.main(["work", "--launch"])
    assert exc.value.code != 0


@pytest.mark.parametrize("agent", ["chief", "investigator"])
def test_handin_read_scope(sm_home, tmp_path, agent):
    from shape_manipulator import config

    root = sm_home / "handins"
    folder = root / "hin_example"
    folder.mkdir(parents=True)
    image = folder / "1.png"
    image.touch()
    check = chief_read_check(config.load(), sm_home)
    assert check(agent, "Read", True, file_path=str(image)) == ""
    assert check(agent, "Grep", True, path=str(folder), pattern="image") == ""
    assert check(agent, "Glob", True, path=str(root), pattern="**/*.png") == ""
    assert str(root) in check(agent, "Read", False, file_path=str(sm_home / "other"))
    assert ".. component" in check(agent, "Read", False, file_path=str(folder / "../hin_example/1.png"))
    assert "relative glob" in check(agent, "Glob", False, path=str(folder), pattern="../*")
    check("chief", "Read", False, agent_id="child", file_path=str(image))
    check("other", "Read", False, agent_id="child", file_path=str(image))

    link = folder / "escape"
    link.symlink_to(tmp_path)
    assert "symlink" in check(agent, "Read", False, file_path=str(link / "secret"))
    assert "symlink" in check(agent, "Glob", False, path=str(folder), pattern="escape/*")
    assert "symlink" in check(agent, "Grep", False, path=str(link), pattern="secret")
    link.unlink()
    secret = tmp_path / "secret"
    secret.touch()
    link.hardlink_to(secret)
    assert "hard link" in check(agent, "Read", False, file_path=str(link))
    assert "hard link" in check(agent, "Grep", False, path=str(folder), pattern="secret")
    link.unlink()
    link.hardlink_to(sm_home / "config.toml")
    assert "credentials" in check(agent, "Read", False, file_path=str(link))
    link.unlink()
    root.rename(sm_home / "original")
    root.symlink_to(tmp_path)
    assert "symlink" in check(agent, "Read", False, file_path=str(root / "secret"))
    _, argv, _ = cli.chief_command(config.load(), sm_home, prepare_uploads=True)
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert str(root) not in settings["permissions"]["additionalDirectories"]


def test_slim_snapshot_keeps_selected_no_go_outside_work(capsys, monkeypatch):
    from shape_manipulator import config
    from shape_manipulator.store import Store

    store = Store(config.load().db_path)
    store.append("packet_proposed", actor="shaper", subject="pkt_review",
                 payload={"handle": "k7", "title": "Export", "body_md": "Include the date."})
    store.close()
    monkeypatch.setenv("SM_SNAPSHOT_SLIM", "1")
    monkeypatch.setenv("SM_SNAPSHOT_PACKET", "pkt_review")
    assert "selected_rejection" not in json.loads(run(capsys, "snapshot")[1])
    assert run(capsys, "call", "packet_decide", "id=k7", "decision=no_go", "note=Out of scope")[0] == 0
    view = json.loads(run(capsys, "snapshot")[1])
    assert view["packets"] == []
    packet = view["selected_rejection"]
    assert (packet["id"], packet["state"], packet["decision_note"]) == ("pkt_review", "rejected", "Out of scope")
    assert packet["body_md"] == "Include the date." and "app_actions" not in packet
    monkeypatch.setenv("SM_SNAPSHOT_PACKET", "pkt_other")
    assert "selected_rejection" not in json.loads(run(capsys, "snapshot")[1])


def artifact_option(home, pid, store):
    run_id, = store.query_one("SELECT run_id FROM packets WHERE id=?", (pid,))
    context = dict(path=str(home / "artifacts"), packet=pid, run_id=run_id, role="implementer")
    return "shell_environment_policy.set.SM_RUN_ARTIFACTS=" + json.dumps(json.dumps(context))
