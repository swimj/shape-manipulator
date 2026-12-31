"""Guidance crosses two write boundaries: run_started and run_steer_sending."""

import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from unittest.mock import Mock

import pytest

from shape_manipulator import codex_app, completion, config, dispatch
from shape_manipulator.core import Core, HandleError
from shape_manipulator.overview import snapshot
from shape_manipulator.steering import Steering
from shape_manipulator.store import Store

from test_dispatch_harvest import CHIEF, COMPLETION, SHAPER, FakeGh, app_world, approve, harvest_and_complete, propose, work_on, world


@pytest.fixture
def worker(world, monkeypatch):
    cfg, core, home, _ = app_world(world)
    cfg.implementer = {"model": "test", "reasoning_effort": "low", "service_tier": "default"}
    (home / "config.toml").write_text(config.render(cfg))
    server = Mock(spec=codex_app.AppServer)
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server)
    monkeypatch.setattr(codex_app, "set_thread_archived", Mock())
    server.next_message.return_value = {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}
    return cfg, core, home, server


def start(method):
    return {
        "config/read": {"config": {}},
        "model/list": {"data": [{"model": "test", "supportedReasoningEfforts": [{"reasoningEffort": "low"}, {"reasoningEffort": "medium"}]}]},
        "mcpServerStatus/list": {"data": []},
        "thread/start": {"thread": {"id": "thread"}, "model": "test", "reasoningEffort": "low"},
        "thread/name/set": {},
        "thread/inject_items": {},
        "turn/start": {"turn": {"id": "turn"}},
    }[method]


def guidance(core, pid):
    return core.packet_get(SHAPER, pid)["guidance"]


@pytest.mark.parametrize("mode", ["handoff", "attached"])
def test_requests_on_both_sides_of_run_start(worker, monkeypatch, mode):
    cfg, core, home, server = worker
    store = core.store
    pid = approve(core, mode)
    first = core.guidance_add(CHIEF, pid, "Revise this")["seq"]
    second = core.guidance_add(CHIEF, pid, "  Include β.\r\n\tKeep formatting.  ")["seq"]
    removed = core.guidance_add(CHIEF, pid, "Withdraw this")["seq"]
    before = Event()
    racing = Event()
    append = store.append

    def pause(kind, **kwargs):
        if kind == "run_started":
            before.set()
            assert racing.wait(5)
        return append(kind, **kwargs)

    monkeypatch.setattr(store, "append", pause)
    sent = []
    received = []
    with closing(Store(cfg.db_path)) as writer, ThreadPoolExecutor(1) as pool:
        chief = Core(writer)

        def after_start():
            assert before.wait(5)
            writer.conn.set_trace_callback(lambda sql: racing.set() if sql == "BEGIN IMMEDIATE" else None)
            # This writer starts before the run event is appended, but commits after it.
            with pytest.raises(HandleError, match="kickoff"):
                chief.guidance_edit(CHIEF, pid, first, "Too late")
            with pytest.raises(HandleError, match="kickoff"):
                chief.guidance_withdraw(CHIEF, pid, second)
            if mode == "attached":
                with pytest.raises(HandleError, match="attached"):
                    chief.guidance_add(CHIEF, pid, "Cannot steer")
                return
            held = chief.guidance_add(CHIEF, pid, "Held original")
            assert held["delivery"] == "steer"
            other = chief.guidance_add(CHIEF, pid, "Held withdrawal")
            chief.guidance_edit(CHIEF, pid, held["seq"], "  Held edit.\n")
            chief.guidance_withdraw(CHIEF, pid, other["seq"])

        attempts = pool.submit(after_start)

        def request(method, params, **kwargs):
            if method == "thread/start":
                # The plan exists, but the run has not been recorded.
                p = chief._packet(pid)
                assert p["state"] == "queued"
                chief.guidance_add(CHIEF, pid, "  Last entry.\n\t ")
                chief.guidance_edit(CHIEF, pid, first, "First edit")
                chief.guidance_withdraw(CHIEF, pid, removed)
                assert chief._packet(pid) == p
            elif method == "turn/start":
                attempts.result(timeout=5)
                received.append(params["input"][0]["text"])
                assert guidance(core, pid)[0]["status"] == "sending"
                if mode == "handoff":
                    assert all(s["turn_id"] is None for s in core.packet_get(CHIEF, pid)["steers"])
            return start(method)

        server.request.side_effect = request
        if mode == "handoff":
            def send(method, params):
                assert method == "turn/steer" and params["expectedTurnId"] == "turn"
                sent.append(params["input"][0]["text"])
                return 11

            server.start_request.side_effect = send
            def next_message(timeout):
                assert sent == ["  Held edit.\n"]  # even before the first notification
                if server.next_message.call_count == 1:
                    return {"id": 11, "result": {"turnId": "turn"}}
                return {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}
            server.next_message.side_effect = next_message

        dispatch.dispatch_once(cfg, store, home, cmd=FakeGh())

    run, = store.events(kinds=["run_started"])
    task, = received
    saved, = (home / "runs").glob("*.kickoff.txt")
    assert saved.read_bytes() == task.encode()
    assert pid not in task and "Held" not in task and "Too late" not in task
    assert "Revise this" not in task and "Withdraw this" not in task
    entries = guidance(core, pid)
    expected = ["kickoff", "kickoff", "withdrawn", "kickoff"]
    if mode == "handoff":
        expected += ["steered", "withdrawn"]
    else:
        server.start_request.assert_not_called()
    assert [g["status"] for g in entries] == expected
    assert all(g["actor"] == CHIEF.actor for g in entries)
    assert run.payload["guidance_seqs"] == [first, second, entries[3]["seq"]]
    sections = ["## Goal\nx", "use the last paragraph", "First edit", "  Include β.\r\n\tKeep formatting.  ", "  Last entry.\n\t "]
    assert all(task.count(s) == 1 for s in sections)
    assert [task.index(s) for s in sections] == sorted(task.index(s) for s in sections)
    assert snapshot(cfg, view="live")["packets"][0]["guidance"] == entries
    store.rebuild_index()
    assert guidance(core, pid) == entries and store.verify() == []


@pytest.mark.parametrize("route", ["default", "light", "complex"])
def test_cli_harness_receives_the_saved_kickoff_on_stdin(world, route):
    cfg, core, home, repo = world
    cfg.agents["implementer"] = [sys.executable, "-c",
        "import pathlib,sys; pathlib.Path('received').write_bytes(sys.stdin.buffer.read())"]
    (home / "config.toml").write_text(config.render(cfg))
    pid = propose(core)
    core.store.append("packet_go", actor=CHIEF.actor, subject=pid, payload={"route": route, "note": "use the last paragraph"})
    message = "  Preserve this.\r\n\tYes.  "
    core.guidance_add(CHIEF, pid, message)
    dispatch.dispatch_once(cfg, core.store, home, cmd=FakeGh())
    saved, = (home / "runs").glob("*.kickoff.txt")
    checkout = home / "worktrees" / pid / repo.name
    assert core._packet(pid)["worktree"] == str(checkout)
    assert saved.read_bytes() == (checkout / "received").read_bytes()
    assert not (repo / "received").exists()
    assert saved.read_bytes().count(message.encode()) == 1
    assert guidance(core, pid)[0]["status"] == "kickoff"
    with pytest.raises(HandleError, match="blocked without a resumable thread"):
        core.guidance_add(CHIEF, pid, "One more")
    assert core.store.verify() == []


@pytest.mark.parametrize("stage", ["thread/start", "turn/completed"])
def test_failure_only_counts_kickoff_if_turn_was_accepted(worker, stage):
    cfg, core, home, server = worker
    pid = approve(core)
    core.guidance_add(CHIEF, pid, "Measure twice")

    def request(method, params, **kwargs):
        if method == stage:
            raise codex_app.AppServerError("thread refused")
        return start(method)

    server.request.side_effect = request
    server.next_message.return_value = {"method": "turn/completed", "params": {"turn": {"status": "failed"}}}
    dispatch.dispatch_once(cfg, core.store, home, cmd=FakeGh())
    assert core._packet(pid)["state"] == "failed"
    entry, = guidance(core, pid)
    if stage == "thread/start":
        assert entry["status"] == "undelivered" and "thread refused" in entry["reason"]
        assert not core.store.events(kinds=["run_started"])
    else:
        assert entry["status"] == "kickoff"
    assert core.store.verify() == []


@pytest.mark.parametrize("interruption", ["minor", "reapprove", "restart"])
def test_reclaim_keeps_guidance_and_approval_order(worker, interruption):
    cfg, core, home, server = worker
    store = core.store
    pid = approve(core)
    second = approve(core)
    original = core._packet(pid)
    seq = core.guidance_add(CHIEF, pid, "Keep the shortcut.")["seq"]
    assert core._packet(pid) == original
    assert dispatch.next_packet(store)["id"] == pid
    tasks = []
    opened = []

    def request(method, params, **kwargs):
        if method == "thread/start" and not opened:
            opened.append(method)
            if interruption == "restart":
                raise RuntimeError("lost dispatcher")
            core.packet_revise(SHAPER, pid, "Revised brief", "More detail", minor=interruption == "minor")
            assert guidance(core, pid)[0]["status"] == "waiting"
        if method == "turn/start":
            tasks.append(params["input"][0]["text"])
        return start(method)

    server.request.side_effect = request
    if interruption == "restart":
        with pytest.raises(RuntimeError, match="lost dispatcher"):
            dispatch.dispatch_once(cfg, store, home, cmd=FakeGh())
        assert core._packet(pid)["state"] == "queued"
        assert not store.events(kinds=["run_started"])
        store.rebuild_index()
        with closing(Store(cfg.db_path)) as restarted:
            dispatch.dispatch_once(cfg, restarted, home, cmd=FakeGh())
    else:
        if interruption == "reapprove":
            # Do not let the unrelated approval run while this one awaits a fresh go.
            core.packet_revise(SHAPER, second, "Other", "Changed", minor=False)
        dispatch.dispatch_once(cfg, store, home, cmd=FakeGh())
        if interruption == "reapprove":
            assert core._packet(pid)["state"] == "proposed" and not tasks
            core.packet_decide(CHIEF, pid, "go", note="Fresh decision")
            dispatch.dispatch_once(cfg, store, home, cmd=FakeGh())
        else:
            assert core._packet(pid)["approved_seq"] == original["approved_seq"]
        assert "Revised brief" in tasks[0]
    task, = tasks
    assert task.count("Keep the shortcut.") == 1
    assert ("Fresh decision" if interruption == "reapprove" else "use the last paragraph") in task
    entry, = guidance(core, pid)
    assert (entry["seq"], entry["status"]) == (seq, "kickoff")
    assert len(store.events(kinds=["run_started"])) == 1 and store.verify() == []


@pytest.mark.parametrize("failure", ["rejected", "crash", "lost_ack"])
def test_failed_kickoff_settles_held_steer_and_never_repeats_uncertain_delivery(worker, monkeypatch, failure):
    cfg, core, home, server = worker
    store = core.store
    pid = approve(core)
    core.guidance_add(CHIEF, pid, "Opening guidance")
    accepted = []
    attempts = []

    def request(method, params, **kwargs):
        if not attempts and method == "thread/name/set":
            core.guidance_add(CHIEF, pid, "Too early for a turn")
            if failure == "crash":
                raise RuntimeError("dispatcher died before turn/start")
        if method == "turn/start":
            attempts.append(params)
            if len(attempts) == 1 and failure == "rejected":
                raise codex_app.AppServerError("turn refused")
            accepted.append(params)
            if failure == "lost_ack":
                raise codex_app.AppServerDisconnected("lost ack")
        return start(method)

    server.request.side_effect = request
    history = Mock()
    history.request.return_value = {"thread": {"turns": []}}
    monkeypatch.setattr(dispatch, "AppServer", lambda *a, **kw: history)
    if failure == "crash":
        with pytest.raises(RuntimeError, match="dispatcher died"):
            dispatch.dispatch_once(cfg, store, home, cmd=FakeGh())
        assert guidance(core, pid)[1]["status"] == "waiting"
    else:
        dispatch.dispatch_once(cfg, store, home, cmd=FakeGh())
    if failure == "lost_ack":
        assert guidance(core, pid)[0]["status"] == "unconfirmed"
        history.request.return_value["thread"]["turns"].append({
            "id": "turn", "itemsView": "full", "status": "completed",
            "items": [{"type": "userMessage", "clientId": attempts[0]["clientUserMessageId"]}],
        })
    assert dispatch.dispatch_once(cfg, store, home, cmd=FakeGh()) == "nothing to dispatch"
    assert core._packet(pid)["state"] == "failed"
    opening, held = guidance(core, pid)
    assert held["status"] == "undelivered" and held["reason"]
    assert "Too early for a turn" not in completion.task_text(core.packet_get(CHIEF, pid), [], {}, [])
    if failure == "rejected":
        assert opening["status"] == "undelivered" and opening["reason"] == "turn refused"
        # A new queue attempt can take a known rejection. It cannot take the previous run's held steer.
        store.append("packet_queued", actor="dispatcher:retry", subject=pid)
        dispatch.dispatch_once(cfg, store, home, cmd=FakeGh())
    if failure == "crash":
        assert not attempts and opening["status"] == "undelivered" and opening["reason"]
    else:
        only, = accepted
        assert only["input"][0]["text"].count("Opening guidance") == 1
        assert "Too early for a turn" not in only["input"][0]["text"]
        assert guidance(core, pid)[0]["status"] == "kickoff"
    server.start_request.assert_not_called()
    assert store.verify() == []


def test_edit_and_withdraw_beat_send_claim_then_lock(world, monkeypatch):
    cfg, core, home, _ = world
    store = core.store
    pid = approve(core)
    store.append("run_started", actor="dispatcher", subject=pid, payload={"run_id": "r", "thread_id": "thread"})
    held = core.guidance_add(CHIEF, pid, "Replace me")["seq"]
    delivery = Steering(store, pid, "r", "dispatcher", home / "runs")
    delivery.runs_dir.mkdir(exist_ok=True)
    delivery.open("turn")
    withdraw = core.guidance_add(CHIEF, pid, "Remove me")["seq"]
    query = store.query

    def race(sql, params=()):
        rows = query(sql, params)
        if "status='pending'" in sql and rows:
            with closing(Store(cfg.db_path)) as other:
                chief = Core(other)
                chief.guidance_edit(CHIEF, pid, held, "Corrected")
                chief.guidance_withdraw(CHIEF, pid, withdraw)
        return rows

    monkeypatch.setattr(store, "query", race)
    connection = Mock()
    connection.start_request.return_value = 1
    delivery.poll("turn", connection)
    with pytest.raises(HandleError, match="sending"):
        core.guidance_withdraw(CHIEF, pid, held)
    with pytest.raises(HandleError, match="sending"):
        core.guidance_edit(CHIEF, pid, held, "Too late")
    delivery.poll("turn", connection)
    connection.start_request.assert_called_once()
    assert connection.start_request.call_args.args[1]["input"][0]["text"] == "Corrected"
    delivery.close("finished")
    assert [g["status"] for g in guidance(core, pid)] == ["unconfirmed", "withdrawn"]
    with pytest.raises(HandleError, match="unconfirmed"):
        core.guidance_edit(CHIEF, pid, held, "Don't retry")
    with pytest.raises(HandleError, match="no active"):
        core.guidance_add(CHIEF, pid, "After close")
    assert store.verify() == []


def test_guidance_refuses_invalid_requests_and_redirects_to_existing_paths(world):
    _, core, home, _ = world
    pid, other = approve(core), approve(core)
    seq = core.guidance_add(CHIEF, pid, "Keep me")["seq"]
    for message, reason in [(pid, "sm ids"), ("   ", "non-empty")]:
        with pytest.raises(HandleError, match=reason):
            core.guidance_add(CHIEF, pid, message)
        with pytest.raises(HandleError, match=reason):
            core.guidance_edit(CHIEF, pid, seq, message)
    with pytest.raises(HandleError, match="no guidance"):
        core.guidance_withdraw(CHIEF, other, seq)
    core.guidance_withdraw(CHIEF, pid, seq)
    with pytest.raises(HandleError, match="withdrawn"):
        core.guidance_edit(CHIEF, pid, seq, "Too late")
    store = core.store
    store.append("run_started", actor="dispatcher", subject=pid, payload={"run_id": "r", "thread_id": "thread"})
    delivery = Steering(store, pid, "r", "dispatcher", home / "runs")
    delivery.open("turn")
    shaper = core.run_steer(SHAPER, pid, "A fact")
    with pytest.raises(HandleError, match="Justin's own"):
        core.guidance_withdraw(CHIEF, pid, shaper["seq"])
    for kind, reason in [("run_blocked", "tension_resolve"), ("pr_opened", "pr_feedback"),
                         ("pr_merge_blocked", "pr_feedback"), ("run_failed", "failed")]:
        store.append(kind, actor="dispatcher", subject=pid)
        with pytest.raises(HandleError, match=reason):
            core.guidance_add(CHIEF, pid, "New goal")
    assert len(guidance(core, pid)) == 2


def test_harvest_includes_only_received_guidance_once(worker):
    cfg, core, home, server = worker
    pid, gh = approve(core), FakeGh()
    core.guidance_add(CHIEF, pid, "Opening")
    withdrawn = core.guidance_add(CHIEF, pid, "Omitted")
    core.guidance_withdraw(CHIEF, pid, withdrawn["seq"])

    def request(method, params, **kwargs):
        if method == "turn/start":
            core.guidance_add(CHIEF, pid, "During turn")
        return start(method)

    def next_message(timeout):
        if server.next_message.call_count == 1:
            return {"id": 10, "result": {"turnId": "turn"}}
        core.guidance_add(CHIEF, pid, "Missed the turn")
        return {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}

    server.request.side_effect = request
    server.start_request.return_value = 10
    server.next_message.side_effect = next_message
    dispatch.dispatch_once(cfg, core.store, home, cmd=gh)
    work_on(home / "worktrees" / pid / "repo", "feature/guidance")
    gh.open("feature/guidance")["state"] = "MERGED"
    tasks = []

    def write(packet, prs):
        tasks.append(completion.task_text(packet, prs, {}, []))
        return COMPLETION

    harvest_and_complete(cfg, core.store, home, cmd=gh, write_completion=write)
    task, = tasks
    assert task.count("Opening") == task.count("During turn") == 1
    assert task.index("Opening") < task.index("During turn") < task.index("Merged pull requests")
    assert "Omitted" not in task and "Missed the turn" not in task
    page, = snapshot(cfg)["packets"]
    assert page["state"] == "merged" and page["guidance"] == guidance(core, pid)
    assert [g["status"] for g in page["guidance"]] == ["kickoff", "withdrawn", "steered", "undelivered"]
    assert page["guidance"][-1]["reason"]
    assert core.store.verify() == []
