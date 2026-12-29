"""Managed service actions through the authenticated chief tools."""

import json
import os
import threading
import time

import pytest

from shape_manipulator import agents, cli, config, research, service
from shape_manipulator.core import HANDLES, Caller, Core, HandleError
from shape_manipulator.inspection import ARTIFACT_BYTES

from test_mcp_server import call, connected_chief, free_port, payload, serving
from test_service import app, bad_health


@pytest.fixture
def core(app):
    app.cfg.port = free_port()
    return Core(app.store, project=app.cfg.project, instance_dir=app.home)


def finish(app):
    # The receipt means the worker already owns the lock. Wait for the entire
    # operation, including notification and pruning, before touching the fixture.
    with agents.locked(app.home, "service", wait=True):
        pass


def test_chief_service_lifecycle_over_mcp(app, core):
    cfg = app.cfg

    def change(action, **args):
        receipt = payload(call(cfg, "chief", "service_" + action, args))
        assert receipt["state"] == "started" and receipt["action"] == action
        finish(app)
        events = app.store.events(after=receipt["seq"] - 1)
        assert events[0].kind == f"service_{action}_started"
        assert all(e.actor == ("system:service" if e.payload.get("automatic") else "human:chief") for e in events)
        status = payload(call(cfg, "chief", "service_status"))
        assert status["last_event"]["seq"] == events[-1].seq
        assert status["last_action"]["actor"] == "human:chief"
        assert status["running"]
        return status

    with serving(cfg, core), connected_chief(cfg) as notices:
        assert {t.name for t in call(cfg, "chief", "__list__").tools} == set(HANDLES) - {
            "diagnostic_list", "diagnostic_call", "handin_submit", "pending_handin_list", "pending_handin_get"}
        assert not payload(call(cfg, "chief", "service_status"))["running"]
        assert call(cfg, "chief", "service_deploy", {"commit": "HEAD"}).is_error
        assert call(cfg, "shaper", "service_deploy").is_error
        assert app.store.max_seq() == 0 and not app.actions

        second = app.commit(feature="next")
        status = change("deploy", commit=app.first[:12])
        assert next(notices)["params"]["content"] == f"sm event. Service deployed: {app.first[:7]}, healthy."
        first = status["current"]
        assert first.startswith(app.first) and status["previous"] is None
        assert status["last_deploy"]["kind"] == "service_deploy_succeeded"
        assert status["deploy_target"]["commit"] == app.first
        assert status["deploy_target"]["commit_subject"] == "test release"
        assert payload(call(cfg, "chief", "service_logs", {"lines": 1}))["log_tail"] == f"ready {app.first}\n"

        status = change("deploy")
        assert next(notices)["params"]["content"] == f"sm event. Service deployed: {second[:7]}, healthy."
        assert status["current"].startswith(second) and status["previous"] == first
        old = app.process
        status = change("restart")
        assert next(notices)["params"]["content"] == f"sm event. Service restarted: {second[:7]}, healthy."
        assert old.poll() is not None and status["last_action"]["kind"] == "service_restarted"
        status = change("rollback")
        assert next(notices)["params"]["content"] == f"sm event. Service rolled back to {app.first[:7]}."
        assert status["current"] == first and status["previous"].startswith(second)
        assert status["last_event"]["kind"] == "service_rolled_back"

        broken = bad_health(app)
        status = change("deploy")
        assert next(notices)["params"]["content"] == (
            f"sm event. Service deploy failed at health ({broken[:7]}). "
            f"Automatically rolled back to {app.first[:7]}. See service_status."
        )
        assert status["current"] == first and status["previous"].startswith(second)
        assert status["last_deploy"] == status["last_action"]
        assert status["last_deploy"]["kind"] == "service_deploy_failed"
        assert status["last_deploy"]["commit"] == broken and status["last_deploy"]["step"] == "health"
        assert "health check failed" in status["last_deploy"]["reason"]
        assert status["last_event"]["kind"] == "service_rolled_back" and status["last_event"]["automatic"]
        assert "automatically rolled back" in app.notice.read_text()
        assert not agents.has_work(app.store, "shaper")
        assert app.store.verify() == []


def test_slow_deploy_allows_mcp_reads_and_refuses_other_changes(app, core, monkeypatch):
    entered, proceed = threading.Event(), threading.Event()
    checkout = service._checkout

    def pause(*args):
        entered.set()
        assert proceed.wait(15)
        checkout(*args)

    monkeypatch.setattr(service, "_checkout", pause)
    cfg = app.cfg
    with serving(cfg, core):
        try:
            receipt = payload(call(cfg, "chief", "service_deploy"))
            assert entered.wait(5)
            status = payload(call(cfg, "chief", "service_status"))
            assert status["last_deploy"]["seq"] == receipt["seq"]
            assert status["deploy_target"]["commit"] == app.first
            assert status["last_action"]["kind"] == "service_deploy_target"
            assert payload(call(cfg, "chief", "item_list"))["items"] == []
            before = app.store.max_seq()
            for action in ("deploy", "restart", "rollback"):
                result = call(cfg, "chief", "service_" + action)
                assert result.is_error and "already running" in result.content[0].text
            with pytest.raises(config.LockBusy):
                app.service.deploy()
            assert app.store.max_seq() == before
        finally:
            proceed.set()
            finish(app)
        assert payload(call(cfg, "chief", "service_status"))["last_deploy"]["kind"] == "service_deploy_succeeded"
        with agents.locked(app.home, "service"):
            assert "already running" in call(cfg, "chief", "service_deploy").content[0].text


def test_investigators_get_only_the_log_reader(app, core, research_binaries):
    cfg = app.cfg
    launch = cli.chief_launch_config(cfg, app.home)
    definitions = json.loads(launch.flags["agents"])
    background = research.plan_run(cfg, app.home, {"id": "q-1"}, "dummy", "run_test")
    worker = json.loads(background.argv[background.argv.index("--agents") + 1])["investigator"]

    def tools(agent):
        return {t.removeprefix("mcp__sm__service_") for t in agent["tools"] if t.startswith("mcp__sm__service_")}

    assert tools(definitions["chief"]) == {"deploy", "restart", "rollback", "status", "logs"}
    assert tools(definitions["investigator"]) == tools(worker) == {"logs"}
    sandbox = launch.settings["sandbox"]["filesystem"]
    assert all(str(app.root) in sandbox[key] for key in ("denyRead", "denyWrite"))
    assert str(app.root) not in str(launch.settings["permissions"]["additionalDirectories"])

    token = research.TOKEN_PREFIX + "test"
    q = core.research_ask(Caller.for_role("chief"), "What failed?", agent="claude")["id"]
    app.store.append("research_started", actor="sm:research", subject=q,
                     payload={"token_hash": research.token_hash(token), "run_id": "run_test",
                              "expires_at": time.time() + 60})
    log = app.service.log
    log.write_text("earlier\n" + "ready\n" * 40)
    with serving(cfg, core):
        assert payload(call(cfg, token, "service_logs"))["log_tail"] == "ready\n" * 40
        assert payload(call(cfg, "chief", "service_logs", {"lines": 1}))["log_tail"] == "ready\n"
        for action in ("deploy", "restart", "rollback", "status"):
            assert call(cfg, token, "service_" + action, run_id="chief").is_error
        for lines in (0, -1, 201):
            assert call(cfg, token, "service_logs", {"lines": lines}).is_error
        log.write_text("private prefix" + "x" * ARTIFACT_BYTES)
        tail = payload(call(cfg, token, "service_logs"))["log_tail"]
        assert "truncated" in tail and "private" not in tail

        with config.edit_config(app.home / "config.toml") as doc:
            del doc["service"]
        assert not any(t.name.startswith("service_") for t in call(cfg, "chief", "__list__").tools)
        assert "No managed service" in call(cfg, token, "service_logs").content[0].text
        assert "No managed service" in call(cfg, "chief", "service_deploy").content[0].text
        assert not app.actions


@pytest.mark.parametrize("directory", ["data", "releases"])
def test_log_reads_refuse_links_into_private_directories(app, core, directory):
    log = app.service.log
    private = app.root / directory / log.name
    private.write_text("private")
    log.unlink(missing_ok=True)
    for role in ("chief", "research"):
        reader = Caller.for_role(role)
        assert core.service_logs(reader)["log_tail"] == ""
        log.symlink_to(private)
        with pytest.raises(HandleError):
            core.service_logs(reader)
        log.unlink()
        os.link(private, log)
        with pytest.raises(HandleError):
            core.service_logs(reader)
        log.unlink()
        log.parent.rmdir()
        log.parent.symlink_to(private.parent, target_is_directory=True)
        with pytest.raises(HandleError):
            core.service_logs(reader)
        log.parent.unlink()
        log.parent.mkdir()


@pytest.mark.parametrize("action", ["restart", "rollback"])
def test_failed_chief_action_keeps_its_own_diagnostic(app, core, action):
    chief = Caller.for_role("chief")
    app.service.deploy()
    current = app.service.deploy()["release"]
    assert all(e.actor == "human:service" for e in app.store.events())
    app.fail_kicks = 1
    receipt = core.call(chief, "service_" + action)
    finish(app)
    status = core.service_status(chief)
    failed = status["last_action"]
    assert failed["kind"] == f"service_{action}_failed" and failed["actor"] == "human:chief"
    assert failed["seq"] > receipt["seq"] and failed["step"] == "restart" and "7" in failed["reason"]
    assert status["current"] == current and status["needs_you"] and status["running"]
    if action == "rollback":
        assert status["last_event"]["actor"] == "system:service"
        assert status["last_event"]["kind"] == "service_rolled_back"
    else:
        assert status["last_event"] == failed
