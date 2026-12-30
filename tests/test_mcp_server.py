"""Milestone 3: the MCP server over real streamable HTTP with role tokens."""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import sys
import threading
import time
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from shape_manipulator import agents, chief_events, cli, config, launchd, mcp_server
from shape_manipulator.config import Config
from shape_manipulator.core import HANDLES, Caller, Core, receive_handin
from shape_manipulator.mcp_server import http_app
from shape_manipulator.store import Store, utc_iso

TOKENS = {"chief": "tok-chief", "shaper": "tok-shaper", "compactor": "tok-compactor"}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def serving(cfg, core):
    srv = uvicorn.Server(uvicorn.Config(http_app(core, cfg), host=cfg.host, port=cfg.port, log_level="warning"))
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    for _ in range(100):
        try:
            if httpx.get(f"http://127.0.0.1:{cfg.port}/healthz").status_code == 200:
                break
        except httpx.ConnectError:
            time.sleep(0.05)
    try:
        yield cfg, core
    finally:
        srv.should_exit = True
        thread.join(timeout=5)


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    cfg = Config(port=free_port(), tokens=dict(TOKENS), instance_dir=tmp_path_factory.mktemp("server"))
    cfg.policy["shape_on_request"] = False
    with serving(cfg, Core(Store(":memory:"))) as running:
        yield running


async def _call(cfg: Config, role: str | None, tool: str, args: dict | None = None, run_id: str | None = None):
    headers = {}
    if role:
        headers["Authorization"] = f"Bearer {cfg.tokens.get(role, role)}"
    if run_id:
        headers["X-SM-Run"] = run_id
    transport = streamable_http_client(cfg.mcp_url, http_client=create_mcp_http_client(headers=headers))
    async with Client(transport) as client:
        if tool == "__instructions__":
            return client.instructions
        if tool == "__list__":
            return await client.list_tools()
        return await client.call_tool(tool, args or {})


def call(cfg, role, tool, args=None, run_id=None):
    return asyncio.run(_call(cfg, role, tool, args, run_id))


def payload(result) -> object:
    assert not result.is_error, result.content[0].text
    if result.structured_content is not None:
        sc = result.structured_content
        return sc.get("result", sc) if isinstance(sc, dict) and set(sc) == {"result"} else sc
    return json.loads(result.content[0].text)


def test_context_tools_and_startup_publication(tmp_path):
    home = tmp_path / "demo"
    folder = tmp_path / "docs"
    cfg = Config(port=free_port(), tokens=dict(TOKENS), instance_dir=home, db_path=home / "state.db",
                 project={"context_path": str(folder)})
    cfg.policy["shape_on_request"] = False
    core = cli._core(cfg)
    args = {"path": "DIGEST.md", "content": "For gardeners"}
    with serving(cfg, core):
        for role in ("shaper", "compactor"):
            assert call(cfg, role, "context_write", args).is_error
        assert not core.store.events()
        first = payload(call(cfg, "chief", "context_write", args))
        assert first["version"] == 1
        assert payload(call(cfg, "shaper", "context_read", {"path": "DIGEST.md"}))["content"] == args["content"]
        assert "DIGEST.md" in payload(call(cfg, "compactor", "context_read"))["content"]
        assert call(cfg, "compactor", "context_delete", {"path": args["path"]}).is_error
        args["content"] = "For community gardens"
        payload(call(cfg, "chief", "context_write", args))
        assert args["content"] in (folder / args["path"]).read_text()
        payload(call(cfg, "chief", "context_delete", {"path": args["path"]}))
        assert not (folder / args["path"]).exists()
        folder.unlink()
        folder.write_text("unrelated file")
        failure = payload(call(cfg, "chief", "context_write", args))
        assert "publication_error" in failure
        assert folder.read_text() == "unrelated file"
        folder.unlink()
    with serving(cfg, core):
        assert args["content"] in (folder / args["path"]).read_text()
        assert payload(call(cfg, "chief", "context_read"))["version"] == failure["version"]
    core.store.close()


def test_reference_review_and_private_citations(tmp_path):
    home, folder = tmp_path / "demo", tmp_path / "docs"
    cfg = Config(port=free_port(), tokens=dict(TOKENS), instance_dir=home, db_path=home / "state.db",
                 project={"context_path": str(folder)})
    core = cli._core(cfg)
    source = receive_handin(core.store, "Vision", "Outside chief", b"Private brief", [], [])
    pending = receive_handin(core.store, "Other", "Outside chief", b"Other brief", [], [])
    with serving(cfg, core):
        def chief(tool, **args):
            return payload(call(cfg, "chief", tool, args))

        chief("handin_reference", id=source, note="Private note")
        chief("handin_pin", id=source, pinned=True)
        status = chief("status")
        assert [h["id"] for h in status["handin_inbox"]] == [pending]
        assert status["reference_sources"] == [
            {"id": source, "summary": "Vision", "pinned": True, "citations": 0, "attachment_cleanup_at": None}]
        full = chief("handin_get", id=source)
        assert full["state"] == "reference" and full["item_id"] is None and full["pinned"] is True
        assert full["note"] == "Private note" and not core.store.query("SELECT * FROM items")
        assert not agents.has_work(core.store, "shaper")
        assert call(cfg, "chief", "handin_accept", {"id": source}).is_error
        assert call(cfg, "chief", "handin_reference", {"id": source}).is_error
        args = {"path": "DIGEST.md", "content": "For gardeners", "provenance": "Private interview"}
        for bad in ("hin_unknown", pending):
            assert call(cfg, "chief", "context_write", dict(args, source_ids=[source, bad])).is_error
        assert not folder.exists() and not chief("reference_list")["references"][0]["referenced_by"]
        chief("context_write", **args, source_ids=[source])
        assert call(cfg, "chief", "context_delete", {"path": args["path"], "source_ids": ["unknown"]}).is_error
        for file in folder.iterdir():
            assert source not in file.read_text() and "Private" not in file.read_text()
        assert source not in str(payload(call(cfg, "shaper", "shaper_context")))
        chief("context_delete", path=args["path"], source_ids=[source])
        assert [r["kind"] for r in chief("reference_list")["references"][0]["referenced_by"]] == [
            "context_written", "context_deleted"]
    core.store.close()


def test_unauthenticated_requests_get_401(server):
    cfg, _ = server
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    hdrs = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    assert httpx.post(cfg.mcp_url, json=body, headers=hdrs).status_code == 401
    bad = {**hdrs, "Authorization": "Bearer not-a-token"}
    assert httpx.post(cfg.mcp_url, json=body, headers=bad).status_code == 401


def test_undeclared_service_tools_are_hidden_and_refused(server):
    cfg, core = server
    service = {"service_status", "service_logs", "service_deploy", "service_restart", "service_rollback"}
    tools = call(cfg, "shaper", "__list__")
    assert {t.name for t in tools.tools} == set(HANDLES) - service - {
        "diagnostic_list", "diagnostic_call", "deployment_status", "handin_submit", "pending_handin_list", "pending_handin_get",
        "project_list", "project_send", "project_history"}
    before = core.store.max_seq()
    for name in service:
        result = call(cfg, "chief", name)
        assert result.is_error and "No managed service" in result.content[0].text
    assert core.store.max_seq() == before and not (cfg.instance_dir / "service").exists()


def test_chief_reads_its_own_boot_after_other_launches(tmp_path, monkeypatch):
    home = tmp_path / "demo"
    cfg, _ = config.init(home / "config.toml", project_name="demo", port=free_port())
    core = cli._core(cfg)
    monkeypatch.setenv("SM_HOME", str(home))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / ".claude"))
    monkeypatch.chdir(tmp_path)
    commands = []
    monkeypatch.setattr(cli, "_interactive", lambda argv: commands.append(argv) or 0)

    def launch(*args):
        assert cli.main(["chief", *args]) == 0
        argv = commands[-1]
        settings = json.loads(argv[argv.index("--settings") + 1])
        hook = settings["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        launch_id = int(re.search(r"chief_launch\(launch_id=(\d+)\)", hook)[1])
        return payload(call(cfg, "chief", "chief_launch", {"launch_id": launch_id}))

    with serving(cfg, core):
        assert cli.main(["chief", "--dry-run"]) == 0
        assert call(cfg, "chief", "chief_launch").is_error
        first = launch()
        sid = first["session_id"]
        assert sid == commands[-1][commands[-1].index("--session-id") + 1]
        assert first["launch_kind"] == "fresh" and first["publish"]["status"] == "not_attempted"
        assert not first["channel_notices"] and first["allow_bash"] and not first["resume_selected"]
        assert first["requested_permission_mode"] == "auto"
        assert first["previous_session_launch_id"] is None
        assert first["code_copy_at_launch"]["exists"] is False

        cwd = home / "chief-code"
        slug = re.sub(r"[^a-zA-Z0-9]", "-", str(cwd))
        transcript = tmp_path / ".claude/projects" / slug / f"{sid}.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps({"type": "user", "cwd": str(cwd)}) + "\n")
        second = launch("--continue", "--no-bash")
        assert second["allow_bash"] is False
        assert second["launch_kind"] == "continue" and second["resume_selected"] and second["session_id"] == sid
        assert second["previous_session_launch_id"] == first["launch_id"]
        assert str(transcript) == commands[-1][commands[-1].index("--resume") + 1]
        assert "X-SM-Channel" not in (home / "mcp-chief.json").read_text()
        assert cli.main(["config", "policy.chief_live_notices", "true"]) == 0
        assert cli.main(["config", "policy.chief_shell", "false"]) == 0
        assert cli.main(["config", "policy.chief_permission_mode", "manual"]) == 0
        policy = payload(call(cfg, "chief", "config_view"))["policy"]
        assert policy["chief_shell"] is False and policy["chief_permission_mode"] == "manual"
        assert policy["chief_live_notices"] is True
        other = launch()
        assert other["channel_notices"] and "--dangerously-load-development-channels" in commands[-1]
        client = json.loads((home / "mcp-chief.json").read_text())
        headers = client["mcpServers"]["sm"]["headers"]
        assert headers["X-SM-Channel"] == "chief" and headers["X-SM-Conversation"] == other["session_id"]
        hooks = json.loads(commands[-1][commands[-1].index("--settings") + 1])["hooks"]
        assert hooks["UserPromptSubmit"][0]["hooks"][0]["command"].endswith(" --actions-only")
        assert other["allow_bash"] is False
        assert other["previous_session_launch_id"] is None and other["session_id"] != sid
        third = launch("--resume", sid, "--allow-bash")
        assert third["allow_bash"] is True
        assert third["requested_permission_mode"] == "manual"
        assert third["launch_kind"] == "resume" and third["previous_session_launch_id"] == second["launch_id"]
        assert payload(call(cfg, "chief", "chief_launch")) == third
        assert payload(call(cfg, "chief", "chief_launch", {"launch_id": first["launch_id"]})) == first
        assert call(cfg, "shaper", "chief_launch").is_error
        assert core.store.max_seq() == 0


def test_only_the_interactive_chief_negotiates_a_channel(server):
    cfg, _ = server

    async def negotiate(headers):
        transport = streamable_http_client(cfg.mcp_url, http_client=create_mcp_http_client(headers=headers))
        async with Client(transport) as client:
            return client.protocol_version, client.server_capabilities.experimental or {}

    for role, channel, expected in [("chief", True, True), ("chief", False, False), ("shaper", True, False)]:
        headers = {"Authorization": f"Bearer {TOKENS[role]}"}
        if channel:
            headers["X-SM-Channel"] = "chief"
        version, caps = asyncio.run(negotiate(headers))
        assert version == ("2025-11-25" if expected else "2026-07-28")
        assert ("claude/channel" in caps) == expected
    for token, status in [("unknown", 401), (TOKENS["shaper"], 403)]:
        headers = {"X-SM-Channel": "chief", "Authorization": f"Bearer {token}"}
        assert httpx.get(cfg.mcp_url, headers=headers).status_code == status


@contextmanager
def connected_chief(cfg, session=None):
    headers = cli.mcp_client_config(cfg, "chief", chief_channel=True)["mcpServers"]["sm"]["headers"]
    if session:
        headers["X-SM-Conversation"] = session
    with httpx.stream("GET", cfg.mcp_url, headers=headers, timeout=3) as stream:
        stream.raise_for_status()
        lines = stream.iter_lines()
        assert next(lines) == ": sm chief connected"
        yield (json.loads(line[6:]) for line in lines if line.startswith("data: "))


def test_switching_from_live_to_digest_skips_only_sent_notices(tmp_path):
    from uuid import uuid4
    from shape_manipulator.chief_catchup import hook

    cfg, _ = config.init(tmp_path / "config.toml", project_name="demo", port=free_port())
    core = cli._core(cfg)
    store = core.store
    sid = str(uuid4())
    store.append("research_finished", actor="test", subject="q-1", payload={"state": "answered"})
    with serving(cfg, core), connected_chief(cfg, sid) as messages:
        with store.transaction():
            store.append("research_finished", actor="test", subject="q-2", payload={"state": "answered"})
            store.append("tension_opened", actor="test", subject="ten_1")
        assert next(messages)["params"]["content"] == "sm event. Research answered: q-2."
        for _ in range(100):
            if store.query("SELECT * FROM chief_notice_receipts"):
                break
            time.sleep(.01)
    store.append("research_finished", actor="test", subject="q-3", payload={"state": "answered"})

    def catchup(session):
        return hook(cfg.db_path, {"session_id": session, "agent_type": "chief", "hook_event_name": "UserPromptSubmit",
                                  "transcript_path": str(tmp_path / f"{session}.jsonl"), "prompt": "hello"})

    text = catchup(sid)
    assert "q-1" in text and "q-2" not in text and "q-3" in text and "ten_1" in text
    assert "q-2" in catchup(str(uuid4()))
    assert not store.query("SELECT * FROM cursors")
    store.close()


def test_shaper_pass_spanning_switch_to_live(tmp_path):
    with closing(Store(tmp_path / "state.db")) as store:
        actor = "shaper:run_1"
        connected = store.append("packet_proposed", actor=actor, subject="pkt_aa", payload={"handle": "aa"})
        fresh = store.append("packet_proposed", actor=actor, subject="pkt_bb", payload={"handle": "bb"})
        done = store.append("run_recorded", actor=actor, subject="", payload={"role": "shaper", "run_id": "run_1"})
        sent = set()
        # Another wake between proposal and shaper exit mustn't hide bb.
        messages = chief_events.notices(store, fresh.seq, done.seq, sent, connected_at=connected.seq)
        assert messages == ["sm event. Awaiting decision: bb."]
        assert sent == {fresh.seq}


def test_live_chief_receives_only_committed_events_since_connect(tmp_path):
    cfg, _ = config.init(tmp_path / "config.toml", project_name="demo", port=free_port())
    core = cli._core(cfg)
    producer = Store(cfg.db_path)  # a dispatcher, harvester or role worker owns its own connection
    secret = "private token or free-form instructions"

    def append(kind, subject, actor="shaper:run_1", **payload):
        return producer.append(kind, actor=actor, subject=subject, payload=payload)

    def message(notifications):
        notice = next(notifications)
        assert notice["method"] == "notifications/claude/channel"
        assert secret not in json.dumps(notice)
        return notice["params"]["content"]

    append("packet_proposed", "pkt_old", handle="zz", title=secret)
    append("packet_merged", "pkt_old")
    assert not (tmp_path / "state.db.chief-wake").exists()
    with serving(cfg, core):
        with connected_chief(cfg) as notifications:
            for handle in ("aa", "bb", "cc", "dd", "ee"):
                append("packet_proposed", "pkt_" + handle, handle=handle, title=secret,
                       execution="attached" if handle == "ee" else "handoff")
            with producer.transaction():
                append("packet_merged", "pkt_cc", completion={"summary": secret})
                append("run_blocked", "pkt_dd", question=secret)
                plan_ready = append("run_blocked", "pkt_ee", question=secret, stop_reason="plan_ready")
                append("run_recorded", "", role="shaper", run_id="run_1")
                for q in ("q-10", "q-11"):
                    append("research_asked", q, question=secret)
                    append("research_started", q, token_hash=secret)
                append("research_reported", "q-11", findings=secret)
                append("research_finished", "q-10", state="capped", reason=secret)
                append("research_finished", "q-11", state="answered")
            assert chief_events.notices(core.store, plan_ready.seq - 1, plan_ready.seq) == [
                "sm event. Attached plan ready for you: ee.",
            ]
            assert [message(notifications) for _ in range(5)] == [
                "sm event. Packet merged: cc.", "sm event. Hand-off blocked on a question: dd.",
                "sm event. Attached plan ready for you: ee.",
                "sm event. Awaiting decision: aa, bb.", "sm event. Research answered: q-11.",
            ]
            append("packet_proposed", "pkt_ff", handle="ff", execution="handoff")
            append("pr_opened", "pkt_ff")
            event = append("pr_feedback_finished", "pkt_ff", reason=secret)
            assert chief_events.wakes_chief(event.kind, event.payload)
            assert chief_events.notices(core.store, event.seq - 1, event.seq) == [
                "sm event. PR feedback needs you: ff.",
            ]
            assert message(notifications) == "sm event. PR feedback needs you: ff."
            event = append("pr_feedback_finished", "pkt_ff", result="new-head", reason=None)
            assert chief_events.wakes_chief(event.kind, event.payload)
            assert message(notifications) == "sm event. PR feedback addressed: ff."
            for outcome, label in (("answered", "answered"), ("fixed", "fixed and pushed"),
                                   ("needs_decision", "needs your decision")):
                event = append("pr_feedback_finished", "pkt_ff", outcome=outcome, reply=secret,
                               result="new-head" if outcome == "fixed" else None)
                assert chief_events.wakes_chief(event.kind, event.payload)
                assert message(notifications) == f"sm event. PR feedback {label}: ff."
        append("packet_merged", "pkt_dd")
        with connected_chief(cfg) as notifications:
            with pytest.raises(ValueError), producer.transaction():
                append("packet_merged", "pkt_bb")
                raise ValueError("rollback")
            append("packet_merged", "pkt_aa")
            assert message(notifications) == "sm event. Packet merged: aa."
    producer.close()
    core.store.close()


def test_idle_clock_notifies_connected_chief_once(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SM_HOME", str(tmp_path))
    cfg, _ = config.init(tmp_path / "config.toml", project_name="demo", port=free_port())
    core = cli._core(cfg)
    past = utc_iso(datetime.now(UTC) - timedelta(days=1))
    with serving(cfg, core), connected_chief(cfg) as notices:
        assert cli.main(["call", "sync_schedule", f"at={past}"]) == 0
        assert cli.main(["check-shaper"]) == 0
        notice = next(notices)
        assert notice["method"] == "notifications/claude/channel"
        assert notice["params"]["content"] == "sm event. Sync due."

        due, = core.store.events(kinds=["sync_due"])
        assert due.actor == "system:clock" and due.payload["next_at"] == past
        assert not agents.has_work(core.store, "shaper")
        assert cli.main(["check-shaper"]) == 0
        assert cli.main(["call", "sync_schedule", f"at={past}"]) == 0
        assert cli.main(["check-shaper"]) == 0
        assert core.store.max_seq() == due.seq
        assert cli.main(["status"]) == 0
        assert f"Next sync: {past} (due)" in capsys.readouterr().out
        assert cli.main(["status", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["sync"] == {"next_at": past, "due": True, "last_held_at": None}
        core.store.rebuild_index()
        assert cli.main(["check-shaper"]) == 0 and core.store.max_seq() == due.seq
        core.store.append("packet_proposed", actor="shaper:test", subject="pkt_aa", payload={"handle": "aa"})
        core.store.append("packet_merged", actor="harvester", subject="pkt_aa")
        assert next(notices)["params"]["content"] == "sm event. Packet merged: aa."
    core.store.close()


def test_chief_schedules_holds_skips_and_moves_syncs(tmp_path):
    path = tmp_path / "config.toml"
    cfg, _ = config.init(path, project_name="demo", port=free_port())
    assert config.load(path).policy["sync_interval_days"] == 7
    core = cli._core(cfg)
    now = datetime(2026, 12, 10, 18, tzinfo=UTC)
    core.clock = lambda: now
    with serving(cfg, core):
        def chief(tool, **kwargs):
            return payload(call(cfg, "chief", tool, kwargs))

        assert chief("status")["sync"] == {"next_at": None, "due": False, "last_held_at": None}
        first = utc_iso(now)
        assert chief("sync_schedule", outcome="held") == {
            "next_at": utc_iso(now + timedelta(days=7)), "last_held_at": first, "due": False,
        }
        assert chief("sync_set_interval", days=14) == {"interval_days": 14}
        assert config.load(path).policy["sync_interval_days"] == 14
        now += timedelta(days=9)
        assert chief("status")["sync"]["due"] is True
        skipped = chief("sync_schedule", outcome="skipped")
        assert skipped == {"next_at": utc_iso(now + timedelta(days=14)), "last_held_at": first, "due": False}
        assert [event.kind for event in core.store.events()] == ["sync_held", "sync_due", "sync_skipped"]
        moved = chief("sync_schedule", at="2027-01-05T09:30:00-05:00")
        assert moved == {**skipped, "next_at": "2027-01-05T14:30:00.000000Z"}
        assert chief("status")["sync"] == moved
        for args in ({}, {"outcome": "later"}, {"at": "2027-01-01"}, {"at": moved["next_at"], "outcome": "held"}):
            assert call(cfg, "chief", "sync_schedule", args).is_error
        assert call(cfg, "chief", "sync_set_interval", {"days": 0}).is_error
        assert core.store.verify() == []
        core.store.rebuild_index()
        assert chief("status")["sync"] == moved
        with config.edit_config(path) as doc:
            doc["policy"]["sync_interval_days"] = False
        assert call(cfg, "chief", "sync_schedule", {"outcome": "held"}).is_error
        assert chief("status")["sync"] == moved
    core.store.close()


@pytest.mark.parametrize(("kind", "payload", "expected"), [
    ("service_deploy_started", {}, None),
    ("service_deploy_target", {"commit": "a" * 40, "commit_subject": "private"}, None),
    ("service_restart_started", {}, None),
    ("service_rollback_started", {}, None),
    ("service_deploy_succeeded", {"commit": "a" * 40}, "deployed: aaaaaaa, healthy."),
    ("service_restarted", {"release": "b" * 40 + "-12"}, "restarted: bbbbbbb, healthy."),
    ("service_rolled_back", {"commit": "c" * 40}, "rolled back to ccccccc."),
    ("service_deploy_failed", {"step": "pre_deploy[2]", "commit": "a" * 40, "reason": "private"},
     "deploy failed at pre_deploy[2] (aaaaaaa). See service_status."),
    ("service_restart_failed", {"step": "restart", "reason": "private"},
     "restart failed at restart. See service_status."),
    ("service_rollback_failed", {"step": "prepare", "reason": "private"},
     "rollback failed at prepare. See service_status."),
    ("service_deploy_failed", {"step": "build\nprivate", "release": "private text"},
     "deploy failed. See service_status."),
])
def test_service_notice_matches_wake(kind, payload, expected):
    store = Store(":memory:")
    try:
        event = store.append(kind, actor="human:service", subject="service", payload=payload)
        assert chief_events.wakes_chief(kind, payload) == bool(expected)
        messages = [f"sm event. Service {expected}"] if expected else []
        assert chief_events.notices(store, 0, event.seq) == messages
    finally:
        store.close()


@pytest.mark.parametrize(("kind", "payload", "outcome"), [
    ("service_rolled_back", {"commit": "b" * 40}, "Automatically rolled back to bbbbbbb."),
    ("service_rolled_back", {"release": None}, "Automatic rollback stopped the app (no prior release)."),
    ("service_rollback_failed", {"step": "restart", "commit": "b" * 40, "reason": "private"},
     "Automatic rollback failed at restart (bbbbbbb)."),
])
def test_service_notice_combines_only_automatic_recovery(kind, payload, outcome):
    store = Store(":memory:")
    try:
        with store.transaction():
            failed = store.append("service_deploy_failed", actor="human:chief", subject="service",
                                  payload={"step": "health", "commit": "a" * 40, "reason": "private"})
            recovery = store.append(kind, actor="system:service", subject="service",
                                    payload={**payload, "automatic": True})
        store.append("service_restart_failed", actor="human:service", subject="service", payload={"step": "restart"})
        store.append("service_rolled_back", actor="human:service", subject="service", payload={"commit": "c" * 40})
        assert chief_events.notices(store, 0, store.max_seq()) == [
            f"sm event. Service deploy failed at health (aaaaaaa). {outcome} See service_status.",
            "sm event. Service restart failed at restart. See service_status.",
            "sm event. Service rolled back to ccccccc.",
        ]
        assert chief_events.wakes_chief(kind, recovery.payload)
        suffix = " See service_status." if kind == "service_rollback_failed" else ""
        assert chief_events.notices(store, failed.seq, recovery.seq) == [
            f"sm event. Service {outcome.lower()}{suffix}"
        ]
    finally:
        store.close()


@pytest.mark.parametrize("stop_payload", [{}, {"stop_reason": "parent_closed"}])
def test_attached_stop_without_plan_does_not_notify_chief(stop_payload):
    store = Store(":memory:")
    try:
        store.append("packet_proposed", actor="shaper:run_1", subject="pkt_ee",
                     payload={"handle": "ee", "execution": "attached"})
        event = store.append("run_blocked", actor="dispatcher", subject="pkt_ee", payload=stop_payload)
        assert chief_events.notices(store, event.seq - 1, event.seq) == []
    finally:
        store.close()


@pytest.mark.parametrize(("payload", "label"), [
    ({"result": "new-head"}, "PR feedback addressed"),
    ({"result": "new-head", "reason": ""}, "PR feedback addressed"),
    ({"result": "new-head", "reason": "question"}, "PR feedback needs you"),
    ({}, None),
    ({"result": ""}, None),
    ({"result": 123}, None),
])
def test_pr_feedback_finish_notice_matches_wake(payload, label):
    store = Store(":memory:")
    try:
        store.append("packet_proposed", actor="shaper:run_1", subject="pkt_ff",
                     payload={"handle": "ff", "execution": "handoff"})
        event = store.append("pr_feedback_finished", actor="harvester", subject="pkt_ff",
                             payload=payload)
        assert chief_events.wakes_chief(event.kind, event.payload) == bool(label)
        expected = [f"sm event. {label}: ff."] if label else []
        assert chief_events.notices(store, event.seq - 1, event.seq) == expected
    finally:
        store.close()


def test_merged_notice_supersedes_addressed_feedback_for_same_packet_in_batch():
    store = Store(":memory:")
    try:
        for handle in ("aa", "bb"):
            store.append("packet_proposed", actor="shaper:run_1", subject="pkt_" + handle,
                         payload={"handle": handle, "execution": "handoff"})
        for handle in ("bb", "bb", "aa"):
            finished = store.append("pr_feedback_finished", actor="harvester", subject="pkt_" + handle,
                                    payload={"result": "new-head"})
        merged = store.append("packet_merged", actor="harvester", subject="pkt_aa")
        assert chief_events.notices(store, finished.seq - 1, finished.seq) == ["sm event. PR feedback addressed: aa."]
        assert chief_events.notices(store, finished.seq - 1, merged.seq) == ["sm event. Packet merged: aa."]
        assert chief_events.notices(store, 0, merged.seq) == [
            "sm event. PR feedback addressed: bb.",
            "sm event. Packet merged: aa.",
        ]
    finally:
        store.close()


@pytest.mark.parametrize("execution", ["attached", "handoff"])
def test_addressed_feedback_skips_attached_and_joined_packets(execution):
    store = Store(":memory:")
    try:
        store.append("packet_proposed", actor="shaper:run_1", subject="pkt_ff",
                     payload={"handle": "ff", "execution": execution})
        if execution == "handoff":
            store.append("run_joined", actor="human", subject="pkt_ff")
        event = store.append("pr_feedback_finished", actor="harvester", subject="pkt_ff", payload={"result": "head"})
        assert chief_events.notices(store, event.seq - 1, event.seq) == []
    finally:
        store.close()


def test_broken_chief_wake_pipe_does_not_fail_a_commit(tmp_path):
    db = tmp_path / "state.db"
    path = tmp_path / "state.db.chief-wake"
    path.write_bytes(b"leave this file alone")
    store = Store(db)
    store.append("research_finished", actor="sm:research", subject="q-5", payload={"state": "answered"})
    assert store.max_seq() == 1
    assert path.read_bytes() == b"leave this file alone"
    path.unlink()
    os.mkfifo(path, 0o600)
    fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    try:
        with pytest.raises(BlockingIOError):
            while True:
                os.write(fd, b"*")
        store.append("packet_merged", actor="harvester", subject="pkt_slow_reader")
        assert store.max_seq() == 2
    finally:
        os.close(fd)
    store.close()


def test_runbook_setting_changes_live_chief_tools_and_restart_notice(monkeypatch, tmp_path):
    home = tmp_path / "demo"
    monkeypatch.setenv("SM_HOME", str(home))
    cfg, _ = config.init(home / "config.toml", project_name="demo", port=free_port())

    def discovery():
        tools = {tool.name: tool.description for tool in call(cfg, "chief", "__list__").tools}
        version = re.search(r"tools_version=([0-9a-f]{64})", tools["chief_reload"]).group(1)
        return version, "service_deploy" in tools

    with serving(cfg, cli._core(cfg)):
        initial, declared = discovery()
        assert not declared
        assert cli.main(["config", "service.runbook", "ops/app.toml"]) == 0
        assert payload(call(cfg, "chief", "config_view"))["service"]["runbook"] == "ops/app.toml"
        current, declared = discovery()
        assert declared and current != initial
        loaded = payload(call(cfg, "chief", "chief_reload", {"tools_version": initial}))
        args = {"guidance_version": loaded["guidance_version"], "tools_version": initial}
        notice = payload(call(cfg, "chief", "status", args))["chief_guidance_stale"]
        assert notice == loaded["tools_require_restart"]
        assert "sm -i demo chief --continue" in notice
        assert cli.main(["config", "service.runbook", "--clear"]) == 0
        assert discovery() == (initial, False)
        loaded = payload(call(cfg, "chief", "chief_reload", {"tools_version": current}))
        assert "chief --continue" in loaded["tools_require_restart"]


def test_missing_tools_version_requires_restart(server):
    cfg, _ = server
    loaded = payload(call(cfg, "chief", "chief_reload"))
    status = payload(call(cfg, "chief", "status", {"guidance_version": loaded["guidance_version"]}))
    notice = status["chief_guidance_stale"]
    assert loaded["tools_require_restart"] == notice
    assert "no tools version" in notice and "chief --continue" in notice


def test_chief_recovery_follows_the_requesting_surface(tmp_path, monkeypatch):
    home = tmp_path / "demo"
    monkeypatch.setenv("SM_HOME", str(home))
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg, _ = config.init(home / "config.toml", project_name="demo", port=free_port())

    async def check(launch, hosted):
        headers = json.loads(launch.mcp_path.read_text())["mcpServers"]["sm"]["headers"]
        transport = streamable_http_client(cfg.mcp_url, http_client=create_mcp_http_client(headers=headers))
        async with Client(transport) as client:
            for stamp in ("", "outdated"):
                args = {"tools_version": stamp}
                loaded = payload(await client.call_tool("chief_reload", args))
                assert loaded["prompt"] == launch.prompt
                guidance = " ".join(launch.prompt.split())
                for text in ("one intelligence with several interfaces", "main chat (Terminal or Mac)",
                             "review chat beside a proposal in Work", "sync in Codex",
                             "act on Justin's explicit word", "leave a record or gist",
                             "Follow sm's current rules when acting", "don't limit what you can propose"):
                    assert text in guidance
                assert "narrower sync role" in loaded["instructions"]
                assert "evidence, never authorization" in loaded["instructions"]
                assert "If Read refuses an attachment" in launch.prompt
                assert "project_send(request_id" in launch.prompt and "project_history()" in launch.prompt
                assert "No second approval" in guidance and "Never send, reply, retry" in guidance
                assert "candidate_add" in launch.prompt and "candidate_edit" in launch.prompt
                sync = launch.prompt.split("## Syncs with Justin")[1].split("\n## ")[0]
                assert "open_sync_thread()" in sync and "word for word" in sync
                assert "status(notice_seq=" in sync and "context_read(path)" in sync
                assert "candidate_list()" not in sync and "held_items" not in sync
                assert ("join_command" in launch.prompt) != hosted
                args["guidance_version"] = loaded["guidance_version"]
                notice = payload(await client.call_tool("status", args))["chief_guidance_stale"]
                assert notice == loaded["tools_require_restart"]
                if hosted:
                    assert "next idle point" in notice and "next idle point" in launch.prompt
                    for text in (notice, launch.prompt):
                        assert "--continue" not in text and "sm -i " not in text and "run in a terminal" not in text
                else:
                    assert "sm -i demo chief --continue" in notice and "sm -i demo chief --continue" in launch.prompt

    with ExitStack() as stack:
        def prepare(command):
            args = cli.build_parser().parse_args([command, "--no-bash"])
            launch, _ = cli._prepare_chief(args, stack)
            return launch

        hosted = prepare("chief-host")
        terminal = prepare("chief")
        with serving(cfg, cli._core(cfg)):
            asyncio.run(check(hosted, True))
            asyncio.run(check(terminal, False))


@pytest.mark.parametrize("change", ["chief prompt", "server instructions", "tool schema", "tool description",
                                    "output schema", "removed tool"])
def test_running_chief_across_server_upgrade(tmp_path, monkeypatch, change):
    home = tmp_path / "demo"
    cfg, _ = config.init(home / "config.toml", project_name="demo", port=free_port())
    core = cli._core(cfg)

    def launch_prompt(*, continue_session=False):
        from shape_manipulator.chief_launch import Session

        session = Session.select(home, continue_session=continue_session)
        _, argv, _ = cli.chief_command(cfg, home, session=session)
        return argv[argv.index("--append-system-prompt") + 1]

    def text_version(prompt):
        return prompt.splitlines()[-1].removeprefix("sm chief guidance version: ")

    def listed_versions():
        versions = {}
        for tool in call(cfg, "chief", "__list__").tools:
            if stamp := re.search(r"tools_version=([0-9a-f]{64})\b", tool.description):
                versions[tool.name] = stamp[1]
        assert versions.keys() == {"status", "chief_reload"}
        assert versions["status"] == versions["chief_reload"]
        return versions

    # Keep the versions the conversation actually received when the server is replaced.
    with serving(cfg, core):
        launch_instructions = call(cfg, "chief", "__instructions__")
        original_prompt = launch_prompt()
        server_stamp = launch_instructions.splitlines()[-1]
        assert re.fullmatch(r"sm server text version: [0-9a-f]{64}", server_stamp)
        assert original_prompt.splitlines()[-2] == server_stamp
        assert "sm chief tools version" not in launch_instructions
        original_tools = listed_versions()
        session = {"guidance_version": text_version(original_prompt),
                   "tools_version": original_tools["status"]}
        assert "chief_guidance_stale" not in payload(call(cfg, "chief", "status", session))

    if change == "chief prompt":
        prompt = agents.prompt
        monkeypatch.setattr(agents, "prompt", lambda name: prompt(name) + ("\nNew guidance." if name == "chief.md" else ""))
    elif change == "server instructions":
        monkeypatch.setattr(mcp_server, "INSTRUCTIONS", mcp_server.INSTRUCTIONS + "\nNew server guidance.")
    elif change == "removed tool":
        current = [t for t in mcp_server.registered_tools() if t.name != "handoff_run"]
        monkeypatch.setattr(mcp_server, "registered_tools", lambda: current)
    else:
        tool = next(t for t in mcp_server.registered_tools() if t.name == "packet_get")
        if change == "tool schema":
            monkeypatch.setattr(tool, "parameters", {**tool.parameters, "additionalProperties": False})
        elif change == "output schema":
            monkeypatch.setattr(tool, "output_schema", {**tool.output_schema, "description": "New packet result."})
        else:
            monkeypatch.setattr(tool, "description", tool.description + " New tool documentation.")

    with serving(cfg, core):
        stale = payload(call(cfg, "chief", "status", session))["chief_guidance_stale"]
        args = {"tools_version": original_tools["chief_reload"]}
        loaded = payload(call(cfg, "chief", "chief_reload", args))
        assert loaded["prompt"] == launch_prompt()
        assert loaded["instructions"] == call(cfg, "chief", "__instructions__")
        if change == "server instructions":
            assert loaded["prompt"].splitlines()[-2] != server_stamp
        assert "supersede" in loaded["notice"] and "conflict" in loaded["notice"]
        assert loaded["guidance_version"] == text_version(loaded["prompt"])
        result = payload(call(cfg, "chief", "status", {**session, "guidance_version": loaded["guidance_version"]}))
        if change in {"tool schema", "tool description", "output schema", "removed tool"}:
            assert loaded["guidance_version"] == session["guidance_version"]
            assert loaded["instructions"] == launch_instructions
            assert "sm -i demo chief --continue" in stale
            assert result["chief_guidance_stale"] == loaded["tools_require_restart"] == stale
        else:
            assert "chief_reload" in stale and "--continue" not in stale
            assert loaded["guidance_version"] != session["guidance_version"]
            assert "tools_require_restart" not in loaded and "chief_guidance_stale" not in result
            assert payload(call(cfg, "chief", "status", session))["chief_guidance_stale"] == stale
        # On --continue Claude can replay launch_instructions. It fetches a fresh tools/list.
        resumed_tools = listed_versions()
        resumed = {"guidance_version": text_version(launch_prompt(continue_session=True)),
                   "tools_version": resumed_tools["status"]}
        assert "chief_guidance_stale" not in payload(call(cfg, "chief", "status", resumed))
        reload_args = {"tools_version": resumed_tools["chief_reload"]}
        assert "tools_require_restart" not in payload(call(cfg, "chief", "chief_reload", reload_args))
        assert "chief_guidance_stale" not in payload(call(cfg, "shaper", "status"))
        for role in ("shaper", "compactor", "reviewer"):
            denied = call(cfg, role, "chief_reload", args)
            assert denied.is_error and "refused" in denied.content[0].text


def test_chief_inspection_over_mcp(tmp_path, monkeypatch):
    monkeypatch.setenv("SM_HOME", str(tmp_path))
    path = tmp_path / "config.toml"
    cfg, _ = config.init(path, project_name="demo", port=free_port())
    cfg.implementer = {"model": "test-model", "reasoning_effort": "high", "service_tier": "priority",
                       "api_key": "private-implementer-key"}
    cfg.agents["shaper"] = ["claude", "--model=sonnet", "--effort", "low", "--api-key", "private-agent-key"]
    cfg.policy.update(shaper_custodial_interval_hours=12, harvest_interval_seconds=90,
                      notify_command=["curl", "https://notify/private-topic"],
                      secret="private-policy-key")
    cfg.project.update(github="https://user:private-password@github.com/o/demo", token="private-project-key",
                       repo_path="/project/" + cfg.tokens["chief"])
    path.write_text(config.render(cfg))
    core = cli._core(cfg)
    chief, shaper = Caller.for_role("chief"), Caller.for_role("shaper")
    item = core.intake_add(chief, "Idea")
    packet = core.packet_propose(shaper, "Title", "S", "Build it", [item["id"]], "Why")
    core.packet_decide(chief, packet["id"], "go", execution="handoff")
    before = core.store.max_seq()
    config_bytes = path.read_bytes()
    assert cli.main(["verify"]) == 0
    with serving(cfg, core):
        history = payload(call(cfg, "chief", "command_history", {"command": "verify", "limit": 1}))
        assert history["total"] == 1 and history["commands"][0]["exit_code"] == 0
        assert call(cfg, "chief", "command_history", {"limit": 51}).is_error
        view = payload(call(cfg, "chief", "config_view"))
        assert path.read_bytes() == config_bytes
        for secret in [*cfg.tokens.values(), "private-"]:
            assert secret not in json.dumps(view)
        assert view["project"]["merge_policy"] == "review" and view["project"]["base_branch"] == "main"
        assert view["agents"]["shaper"] == {"harness": "custom"}
        assert view["agents"]["implementer"]["harness"] == "codex app-server"
        assert view["implementer"] == {"service_tier": "priority"}
        assert view["routes"]["default"] == {"model": "test-model", "reasoning_effort": "high", "source": "saved"}
        assert view["timer_seconds"]["shaper"] == 12 * 3600 and view["policy"]["notify_command_configured"]
        assert view["timer_seconds"]["harvester"] == 90
        with config.edit_config(path) as doc:
            doc["project"]["merge_policy"] = "auto"
            del doc["implementer"]
        updated = payload(call(cfg, "chief", "config_view"))
        assert updated["project"]["merge_policy"] == "auto" and updated["routes"]["default"] == {
            **config.BUILTIN_ROUTES["default"], "source": "built-in"}
        assert config.load(path).implementer == {}

        filters = {"subject": packet["handle"].upper(), "kinds": ["item_added", "packet_proposed", "packet_go"]}
        first = payload(call(cfg, "chief", "event_query", {**filters, "limit": 1}))
        proposal, = first["events"]
        assert proposal["kind"] == "packet_proposed" and proposal["seq"] == first["next_after"]
        second = payload(call(cfg, "chief", "event_query", {**filters, "after": first["next_after"]}))
        go, = second["events"]
        assert go["kind"] == "packet_go" and go["actor"] == "human:chief" and go["subject"] == packet["id"]
        assert go["ts"] and go["payload"]["execution"] == "handoff" and second["next_after"] is None
        assert first["total"] == second["total"] == 2
        assert payload(call(cfg, "chief", "event_query", {"kinds": "packet_go"})) == {**second, "total": 1}
        assert call(cfg, "chief", "event_query", {"limit": 51}).is_error

        empty = payload(call(cfg, "chief", "handoff_run", {"id": packet["id"]}))
        assert empty["run_id"] is empty["instructions"] is empty["log_tail"] is None
        missing = call(cfg, "chief", "pr_read", {"id": packet["handle"]})
        assert missing.is_error and "no recorded PR" in missing.content[0].text
        for tool, args in [("config_view", {}), ("command_history", {}), ("event_query", {}),
                           ("handoff_run", {"id": packet["id"]}), ("pr_read", {"id": packet["id"]}),
                           ("pr_checks", {"id": packet["id"]})]:
            result = call(cfg, "shaper", tool, args)
            assert result.is_error and "refused" in result.content[0].text
    assert core.store.max_seq() == before and core.store.query("SELECT * FROM cursors") == []


def test_chief_reviews_events_since_a_timestamp(tmp_path):
    cfg, _ = config.init(tmp_path / "config.toml", project_name="demo", port=free_port())
    store = Store(":memory:")
    store.append("packet_proposed", actor="shaper", subject="pkt_sync", payload={"handle": "wk"})
    store.append("packet_discuss", actor="human:chief", subject="pkt_sync", ts="2026-12-02T04:59:59.999999Z")
    go = store.append("packet_go", actor="human:chief", subject="pkt_sync", ts="2026-12-02T05:00:00.000000Z")
    store.append("pr_opened", actor="dispatcher", subject="pkt_sync", ts=go.ts)
    store.append("packet_go", actor="human:chief", subject="pkt_other", ts=go.ts)
    merge = store.append("packet_merged", actor="harvester", subject="pkt_sync", ts="2026-12-08T20:00:00.000000Z")

    with serving(cfg, Core(store)):
        status = payload(call(cfg, "chief", "status"))
        assert [e["seq"] for e in status["completions_since_last_look"]] == [merge.seq]
        filters = {"since": "2026-12-02T00:00:00-05:00", "kinds": ["packet_discuss", "packet_go", "packet_merged"],
                   "subject": "wk", "limit": 1}
        first = payload(call(cfg, "chief", "event_query", filters))
        assert [e["seq"] for e in first["events"]] == [go.seq]
        assert first["next_after"] == go.seq
        last = payload(call(cfg, "chief", "event_query", {**filters, "after": first["next_after"]}))
        assert [e["seq"] for e in last["events"]] == [merge.seq]
        assert last["next_after"] is None
    store.close()


def test_compactor_publishes_summary_over_mcp(server):
    cfg, core = server
    run_id = "run_summary"
    core.store.append("page_written", actor="compactor:manual", subject="log.md", payload={"content": "Legacy log\n"})
    start = core.store.append("compaction_started", actor=f"compactor:{run_id}", subject=run_id)
    summary = "The wiki now explains how to review a compaction."
    args = {"through_seq": start.seq, "seqs": [], "summary": summary,
            "pages": [{"path": "index.md", "content": "Open each compaction to review its pages.", "source_seqs": []}]}
    before = core.store.max_seq()
    invalid = call(cfg, "compactor", "wiki_publish", {**args, "delete_paths": ["log.md", "index.md"]}, run_id=run_id)
    assert invalid.is_error and "index.md cannot be deleted" in invalid.content[0].text
    assert core.store.max_seq() == before

    args["delete_paths"] = ["log.md"]
    published = payload(call(cfg, "compactor", "wiki_publish", args, run_id=run_id))
    assert payload(call(cfg, "compactor", "wiki_publish", args, run_id=run_id)) == published
    event = core.store.events(kinds=["wiki_compacted"])[-1]
    assert event.seq == published["seq"] and event.payload["summary"] == summary
    deletion, = core.store.events(kinds=["page_deleted"])
    assert (deletion.subject, deletion.actor) == ("log.md", event.actor)
    assert dict(core.store.query("SELECT path, content FROM wiki_pages")) == {"index.md": args["pages"][0]["content"]}
    changes = json.loads(core.store.query_one("SELECT changes FROM wiki_diffs WHERE seq = ?", (event.seq,))[0])
    assert set(changes) == {"index.md", "log.md"} and changes["log.md"].endswith("-Legacy log\n")
    assert core.store.verify() == []


def test_chief_sets_timed_hold_over_mcp(tmp_path):
    cfg = Config(port=free_port(), tokens=dict(TOKENS), instance_dir=tmp_path, db_path=tmp_path / "state.db")
    cfg.policy["shape_on_request"] = False
    now = datetime(2026, 12, 10, tzinfo=UTC)
    with serving(cfg, Core(Store(cfg.db_path), clock=lambda: now)):
        item = payload(call(cfg, "chief", "intake_add", {"text": "Review exports"}))["id"]
        hold = payload(call(cfg, "chief", "item_hold", {"id": item, "reason": "Wait"}))
        assert payload(call(cfg, "chief", "item_get", {"id": item}))["revisit_at"] == hold["revisit_at"]
        context = payload(call(cfg, "shaper", "shaper_context"))
        assert context["held_not_due"] == 1 and context["open_items"] == []
        now += timedelta(days=10)
        due, = payload(call(cfg, "shaper", "shaper_context"))["open_items"]
        assert due["id"] == item and due["due"]
        args = {"id": item, "reason": "Export retired"}
        assert call(cfg, "shaper", "item_drop", args).is_error
        assert payload(call(cfg, "chief", "item_drop", args))["state"] == "dropped"
        dropped, = payload(call(cfg, "chief", "item_list", {"state": "dropped", "full": True}))["items"]
        assert (dropped["id"], dropped["note"]) == (item, "Export retired")


def test_intake_labels_over_mcp_and_index_rebuild(tmp_path, monkeypatch):
    monkeypatch.setenv("SM_HOME", str(tmp_path))
    cfg, _ = config.init(tmp_path / "config.toml", project_name="demo", port=free_port())
    cfg.policy["shape_on_request"] = False
    core = cli._core(cfg)
    now = datetime.now(UTC)
    core.clock = lambda: now
    chief, shaper = Caller.for_role("chief"), Caller.for_role("shaper")
    with serving(cfg, core):
        captured = payload(call(cfg, "chief", "intake_add", {
            "text": "Offline sync", "labels": [" Long-Term ", "Research", "long-term"],
        }))
        idea = captured["id"]
        held = core.intake_add(chief, "Offline maps", labels=["long-term planning"])["id"]
        hold = core.item_hold(shaper, held, "Wait for tiles")
        listed = payload(call(cfg, "chief", "item_list", {"label": " LONG-TERM "}))["items"]
        assert [(i["id"], i["labels"]) for i in listed] == [(idea, ["long-term", "research"])]
        assert core.item_get(chief, idea)["labels"] == ["long-term", "research"]

        args = {"id": held, "add": ["Long-term", "LONG-TERM"]}
        refused = call(cfg, "shaper", "item_label", args)
        assert refused.is_error and "refused" in refused.content[0].text
        added = payload(call(cfg, "chief", "item_label", args))
        assert payload(call(cfg, "chief", "item_label", args))["seq"] is None
        now += timedelta(days=cfg.policy["hold_revisit_days"])
        items = core.shaper_context(shaper)["open_items"]
        assert [(i["id"], i["labels"], i["updated_seq"]) for i in items] == [
            (idea, ["long-term", "research"], captured["seq"]),
            (held, ["long-term", "long-term planning"], hold["seq"]),
        ]
        assert [i["id"] for i in core.item_list(chief, state="held", label="long-term")["items"]] == [held]
        removed = payload(call(cfg, "chief", "item_label", {
            "id": held, "remove": [" LONG-term", "unused"], "add": ["MAPS"],
        }))
        assert removed["labels"] == ["long-term planning", "maps"]

    edits = core.store.events(kinds=["item_labels_changed"])
    assert [(e.seq, e.subject, e.payload) for e in edits] == [
        (added["seq"], held, {"added": ["long-term"], "removed": []}),
        (removed["seq"], held, {"added": ["maps"], "removed": ["long-term"]}),
    ]
    assert cli.main(["rebuild-index"]) == 0
    assert cli.main(["verify"]) == 0
    item = core.item_get(chief, held)
    assert (item["labels"], item["note"], item["state"]) == (removed["labels"], "Wait for tiles", "held")
    assert [i["id"] for i in core.item_list(chief, label="long-term")["items"]] == [idea]


def test_chief_reviews_outside_briefs_before_shaping(tmp_path, capsys):
    cfg, _ = config.init(config.root() / "demo" / "config.toml", project_name="demo", port=free_port())
    cfg.policy["shape_on_request"] = False
    core = cli._core(cfg)
    brief = tmp_path / "brief.md"
    body = "Findings\r\n\r\nA quoted command: sm add 'not authorized'.\r\n"
    brief.write_bytes(body.encode())

    def submit(summary):
        assert cli.main(["-i", "demo", "handoff", "--summary", summary, "--source", "Codex test thread",
                         "--body-file", str(brief), "--ref", "src/feed.py", "--ref", "issue 12",
                         "--label", " Research ", "--label", "research"]) == 0
        return capsys.readouterr().out.strip()

    def board():
        assert cli.main(["-i", "demo", "status"]) == 0
        return capsys.readouterr().out

    first = submit("Feed delay")
    assert first.startswith("hin_")
    status_text = board()
    assert all(part in status_text for part in [first, "Feed delay", "Codex test thread", "h ago", "new since"])
    assert body.strip() not in status_text
    with serving(cfg, core):
        def read(role, tool, **args):
            return payload(call(cfg, role, tool, args))

        def inbox():
            return read("chief", "status")["handin_inbox"]

        assert "handin_inbox" not in read("shaper", "status")
        before = read("shaper", "shaper_context")
        assert before["open_items"] == before["new_events"] == []
        assert not agents.has_work(core.store, "shaper")
        entry, = inbox()
        assert entry["id"] == first and entry["new_since_last_look"] and entry["age_hours"] >= 0
        assert "body" not in entry and "new since" not in board()
        second = submit("Already tracked")
        assert [(h["id"], h["new_since_last_look"]) for h in inbox()] == [(first, False), (second, True)]
        full = read("chief", "handin_get", id=first)
        assert (full["state"], full["body"], full["labels"], full["refs"]) == (
            "pending", body, ["research"], ["src/feed.py", "issue 12"])
        assert call(cfg, "chief", "handin_dismiss", {"id": second, "reason": " "}).is_error
        read("chief", "handin_dismiss", id=second, reason="Tracked in issue 12")
        assert [h["id"] for h in inbox()] == [first]
        assert not read("shaper", "shaper_context")["new_events"]
        item = read("chief", "handin_accept", id=first, text="Measure feed latency")["id"]
        assert inbox() == [] and "Pending hand-ins" not in board()
        assert call(cfg, "chief", "handin_accept", {"id": first}).is_error
        assert call(cfg, "chief", "handin_accept", {"id": second}).is_error
        assert call(cfg, "chief", "handin_dismiss", {"id": first, "reason": "Late"}).is_error

    assert [(e.kind, e.actor) for e in core.store.events()] == [
        ("handin_received", "outside:handoff"), ("handin_received", "outside:handoff"),
        ("handin_dismissed", "human:chief"), ("item_added", "human:chief")]
    assert core.store.verify() == []
    core.store.rebuild_index()
    chief, shaper = Caller.for_role("chief"), Caller.for_role("shaper")
    assert core.handin_get(chief, first)["item_id"] == item
    dismissed = core.handin_get(chief, second)
    assert dismissed["state"] == "dismissed" and dismissed["reason"] == "Tracked in issue 12"
    for view in [core.item_get(shaper, item), *core.shaper_context(shaper)["open_items"]]:
        assert (view["id"], view["text"], view["body"], view["handin_id"], view["refs"], view["labels"]) == (
            item, "Measure feed latency", body, first, full["refs"], full["labels"])
    assert [i["id"] for i in core.shaper_context(shaper)["open_items"]] == [item]
    assert agents.has_work(core.store, "shaper")


def test_chief_can_add_intake_and_read_status(server):
    cfg, core = server
    out = payload(call(cfg, "chief", "intake_add", {"text": "try a dark mode toggle"}))
    assert out["id"].startswith("itm_")
    ev = core.store.events()[-1]
    assert (ev.kind, ev.actor) == ("item_added", "human:chief")

    status = payload(call(cfg, "chief", "status", {}))
    assert status["items"]["open"] >= 1


def test_shaper_is_refused_packet_decide(server):
    cfg, core = server
    before = core.store.max_seq()
    result = call(cfg, "shaper", "packet_decide", {"id": "pkt_x", "decision": "go"})
    assert result.is_error
    assert "refused" in result.content[0].text and "packet_decide" in result.content[0].text
    assert core.store.max_seq() == before


@pytest.mark.parametrize("execution", ["handoff", "attached"])
def test_packet_routing_through_mcp(tmp_path, monkeypatch, execution):
    from unittest.mock import Mock
    from shape_manipulator import codex_app

    low = {"reasoning_effort": "low"}
    cfg = Config(port=free_port(), tokens=dict(TOKENS), instance_dir=tmp_path, db_path=tmp_path / "state.db",
                 implementer={"model": "test", "reasoning_effort": "high", "service_tier": "default"})
    cfg.routes = {"light": {"model": "test", **low}}
    cfg.policy["shape_on_request"] = False
    (tmp_path / "config.toml").write_text(config.render(cfg))
    server = Mock(spec=codex_app.AppServer)
    server.request.return_value = {"data": [{"model": "test", "supportedReasoningEfforts": [
        {"reasoningEffort": "high"}, {"reasoningEffort": "low"}]}]}
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server)
    monkeypatch.setattr(launchd, "kick_dispatcher", lambda home: None)
    with serving(cfg, cli._core(cfg)):
        item = payload(call(cfg, "chief", "intake_add", {"text": "Rename a label"}))["id"]
        proposal = {"title": "Rename", "body_md": "Rename a label.", "size": "S",
                    "item_ids": [item], "rationale": "One literal", "route": "light", "execution": execution}
        ref = {"id": payload(call(cfg, "shaper", "packet_propose", proposal))["handle"]}
        assert payload(call(cfg, "chief", "status"))["awaiting_decision"][0]["route"] == "light"
        revision = {**ref, "body_md": "Rename the menu label.", "rationale": "One menu", "route": "default"}
        payload(call(cfg, "shaper", "packet_revise", revision))
        assert payload(call(cfg, "chief", "packet_get", ref))["implementer"] == {}
        payload(call(cfg, "chief", "packet_route", {**ref, "route": "light"}))
        assert payload(call(cfg, "chief", "packet_get", ref))["route"] == "light"
        assert call(cfg, "chief", "packet_decide", {**ref, "decision": "go", "route": "light", "implementer": low}).is_error
        payload(call(cfg, "chief", "packet_route", {**ref, "implementer": {"model": "test"}}))
        payload(call(cfg, "chief", "packet_decide", {**ref, "decision": "go", "implementer": low}))
        pinned = payload(call(cfg, "chief", "packet_get", ref))
        assert pinned["implementer"] == low and pinned["route"] == "pinned"


def test_guidance_add_by_handle_uses_the_authenticated_role(server):
    cfg, core = server
    chief, shaper = Caller.for_role("chief"), Caller.for_role("shaper")
    item = core.intake_add(chief, "Export JSON")
    packet = core.packet_propose(shaper, "Export JSON", "S", "Export JSON only.", [item["id"]], "Initial format")
    core.packet_decide(chief, packet["id"], "go")
    core.store.append("run_started", actor="dispatcher", subject=packet["id"], payload={"run_id": "r", "thread_id": "t"})
    core.store.append("run_steering_opened", actor="dispatcher", subject=packet["id"], payload={"run_id": "r", "turn_id": "u"})
    args = {"packet_id": packet["handle"], "message": "  Add CSV too.\r\n\tUse UTF-8.  "}
    before = core.store.max_seq()
    for role, tool in [("chief", "run_steer"), ("shaper", "guidance_add")]:
        refused = call(cfg, role, tool, args)
        assert refused.is_error and "refused" in refused.content[0].text
    assert core.store.max_seq() == before
    queued = payload(call(cfg, "chief", "guidance_add", args))
    steer, = payload(call(cfg, "shaper", "packet_get", {"id": packet["id"]}))["steers"]
    assert (steer["seq"], steer["actor"], steer["status"], steer["message"]) == (
        queued["seq"], "human:chief", "pending", args["message"])
    entry = {"packet_id": packet["handle"], "seq": queued["seq"]}
    replacement = "  CSV only.\n"
    payload(call(cfg, "chief", "guidance_edit", {**entry, "message": replacement}))
    result = payload(call(cfg, "chief", "guidance_withdraw", entry))
    assert result["status"] == "withdrawn"
    guidance, = payload(call(cfg, "shaper", "packet_get", {"id": packet["handle"]}))["guidance"]
    assert (guidance["actor"], guidance["message"], guidance["status"]) == ("human:chief", replacement, "withdrawn")


def test_running_server_tracks_proposal_limit_edits(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SM_HOME", str(tmp_path))
    cfg, _ = config.init(tmp_path / "config.toml", project_name="demo", port=free_port())
    core = cli._core(cfg)
    key = "policy.max_pending_proposals"

    def limit(value):
        assert cli.main(["config", key, value]) == 0
        capsys.readouterr()
        assert cli.main(["config", key]) == 0
        assert capsys.readouterr().out == f"{key} = {value} (saved)\n"

    def propose():
        item = payload(call(cfg, "chief", "intake_add", {"text": "Label"}))["id"]
        return call(cfg, "shaper", "packet_propose", {
            "title": "Label", "size": "S", "body_md": "Change the label", "item_ids": [item],
            "rationale": "One literal",
        })

    with serving(cfg, core):
        limit("8")
        for _ in range(8):
            payload(propose())
        assert propose().is_error
        limit("none")
        assert payload(call(cfg, "chief", "config_view"))["policy"]["max_pending_proposals"] == "none"
        ctx = payload(call(cfg, "shaper", "shaper_context"))["policy"]
        assert ctx["max_pending_proposals"] == "none" and ctx["pending_proposals"] == 8 and ctx["may_propose"]
        payload(propose())
        limit("2")
        assert propose().is_error
        ctx = payload(call(cfg, "shaper", "shaper_context"))["policy"]
        assert ctx["max_pending_proposals"] == 2 and ctx["pending_proposals"] == 9 and not ctx["may_propose"]
    core.store.close()


def test_running_server_reads_policy_on_each_use(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    cfg, _ = config.init(path, project_name="demo", port=free_port())
    core = cli._core(cfg)
    wakes = []
    monkeypatch.setattr(agents, "trigger_tick", lambda home, role: wakes.append(role))
    with serving(cfg, core):
        def context():
            return payload(call(cfg, "shaper", "shaper_context"))

        def propose(item):
            return call(cfg, "shaper", "packet_propose", {
                "title": "Label", "size": "S", "body_md": "Change the label", "item_ids": [item],
                "rationale": "One literal",
            })

        first = payload(call(cfg, "chief", "intake_add", {"text": "First"}))["id"]
        payload(propose(first))
        assert context()["policy"]["may_propose"]
        with config.edit_config(path) as doc:
            doc["policy"].update(max_pending_proposals=1, hold_revisit_days=3, hold_safety_net_days=24, build_bias_hours=8,
                                 shape_on_request=False, shaper_quiet_minutes=0)
        second = payload(call(cfg, "chief", "intake_add", {"text": "Second"}))["id"]
        ctx = context()
        assert ctx["policy"] == {"max_pending_proposals": 1, "pending_proposals": 1, "may_propose": False,
                                 "hold_revisit_days": 3, "hold_safety_net_days": 24, "build_bias_hours": 8}
        assert ctx["open_items"][0]["eligible"]
        assert propose(second).is_error
        assert wakes == []
        with config.edit_config(path) as doc:
            del doc["policy"]["max_pending_proposals"]
            doc["policy"]["shape_on_request"] = True
        held = payload(call(cfg, "chief", "item_hold", {"id": second, "reason": "Later"}))
        event, = core.store.events(kinds=["item_held"])
        assert held["revisit_at"] == utc_iso(datetime.fromisoformat(event.ts) + timedelta(days=3))
        third = payload(call(cfg, "chief", "intake_add", {"text": "Third"}))["id"]
        assert wakes == ["shaper"]
        payload(propose(third))
        waiting = payload(call(cfg, "shaper", "item_hold", {"id": second, "reason": "Wait for first", "prerequisites": [first]}))
        event = core.store.events(kinds=["item_held"])[-1]
        assert waiting["revisit_at"] == utc_iso(datetime.fromisoformat(event.ts) + timedelta(days=24))
        assert payload(call(cfg, "chief", "item_get", {"id": second}))["prerequisites"][0]["id"] == first
        hard = {"id": second, "reason": "Justin's date", "prerequisites": [first], "revisit_at": "2090-12-01T00:00:00Z"}
        assert call(cfg, "shaper", "item_hold", hard).is_error
        assert payload(call(cfg, "chief", "item_hold", hard))["revisit_kind"] == "explicit"
    core.store.close()


def test_policy_falls_back_to_startup_values_when_config_is_unavailable(tmp_path):
    path = tmp_path / "config.toml"
    config.init(path)
    with config.edit_config(path) as doc:
        doc["policy"]["hold_revisit_days"] = 12
    core = cli._core(config.load(path))
    with config.edit_config(path) as doc:
        doc["policy"]["hold_revisit_days"] = 2
    shaper = Caller.for_role("shaper")
    assert core.shaper_context(shaper)["policy"]["hold_revisit_days"] == 2
    path.write_text("[policy")
    assert core.shaper_context(shaper)["policy"]["hold_revisit_days"] == 12
    path.unlink()
    assert core.shaper_context(shaper)["policy"]["hold_revisit_days"] == 12


def test_shaper_wake_on_writes_obeys_server_policy(server, monkeypatch):
    cfg, _ = server
    checks = []
    monkeypatch.setattr(agents, "wake_shaper", lambda store, cfg, home: checks.append(store.max_seq()))
    payload(call(cfg, "chief", "intake_add", {"text": "First idea"}))
    assert checks == []
    monkeypatch.setitem(cfg.policy, "shape_on_request", True)
    written = payload(call(cfg, "chief", "wiki_gap", {"missing": "CLI flag", "found_at": "CLI help"}))
    payload(call(cfg, "chief", "wiki_read"))
    assert checks == [written["seq"]]


def test_chief_prioritizes_approval_and_reads_back_queue(server, monkeypatch):
    cfg, core = server
    for handle, title in [("hx", "Fix export"), ("yg", "Rebuild index")]:
        core.store.append("packet_proposed", actor="shaper", subject=f"pkt_{handle}", payload={"title": title})
        core.store.append("packet_go", actor="human:chief", subject=f"pkt_{handle}")
    wakes = []
    monkeypatch.setattr(launchd, "kick_dispatcher", wakes.append)
    args = {"id": "yg", "before": "hx"}
    assert call(cfg, "shaper", "packet_prioritize", args).is_error
    queue = payload(call(cfg, "chief", "packet_prioritize", args))["queue"]
    assert [(p["handle"], p["title"]) for p in queue] == [("yg", "Rebuild index"), ("hx", "Fix export")]
    event, = core.store.events(kinds=["packet_reprioritized"])
    assert (event.ledger, event.actor, event.subject, event.payload) == (
        "decision", "human:chief", "pkt_yg", {"action": "before", "before": "pkt_hx"})
    queue = payload(call(cfg, "chief", "packet_prioritize", {"id": "hx", "run_next": True}))["queue"]
    assert [(p["handle"], p["urgent"]) for p in queue] == [("hx", 0), ("yg", 0)]
    queue = payload(call(cfg, "chief", "packet_prioritize", {"id": "yg", "urgent": True}))["queue"]
    assert [(p["handle"], p["urgent"]) for p in queue] == [("yg", 1), ("hx", 0)]
    assert wakes == [cfg.instance_dir] * 3


def test_shaper_splits_intake_in_one_pass(server):
    cfg, core = server
    item = payload(call(cfg, "chief", "intake_add", {"text": "Export and import notes"}))["id"]

    def shape(tool, **args):
        return payload(call(cfg, "shaper", tool, args, run_id="run_split"))

    start = shape("shaper_context")
    shared = {"item_ids": [item], "partial_item_ids": [item]}
    packets = [shape("packet_propose", title=part, size="S", body_md=f"{part} notes.",
                     rationale=f"Only {part.lower()}", **shared) for part in ("Export", "Import")]
    shape("run_complete", role="shaper", through_seq=start["through_seq"])
    view = payload(call(cfg, "chief", "item_get", {"id": item}))
    assert [(l["packet_id"], l["partial"], l["created_seq"]) for l in view["packet_links"]] == [
        (p["id"], True, p["seq"]) for p in packets]
    payload(call(cfg, "chief", "packet_decide", {"id": packets[1]["handle"], "decision": "no_go"}))
    assert shape("item_get", id=item)["packet_id"] == packets[0]["id"]
    late = payload(call(cfg, "chief", "intake_add", {"text": "Handle CSV and JSON"}))["id"]
    shape("packet_revise", id=packets[0]["handle"], body_md="Export CSV.", rationale="Only CSV",
          item_ids=[late], partial_item_ids=[late])
    assert shape("packet_get", id=packets[0]["id"])["partial_item_ids"] == [item, late]
    payload(call(cfg, "chief", "packet_decide", {"id": packets[0]["handle"], "decision": "no_go"}))
    assert shape("item_get", id=item)["state"] == "open"
    assert core.store.verify() == []


@pytest.mark.parametrize("role,actor", [("chief", "human:chief"), ("shaper", "shaper:run_complete_split")])
def test_split_completion_over_mcp(server, role, actor):
    cfg, core = server
    item = payload(call(cfg, "chief", "intake_add", {"text": "Support both formats"}))["id"]
    packet = payload(call(cfg, "shaper", "packet_propose", {
        "title": "CSV", "body_md": "Export CSV", "size": "S", "rationale": "CSV first",
        "item_ids": [item], "partial_item_ids": [item]}))
    args = {"id": item, "reason": "CSV shipped and JSON already exists"}
    assert call(cfg, role, "item_complete", args).is_error
    core.store.append("packet_merged", actor="harvester", subject=packet["id"], payload={"pr_url": "pr/17"})
    result = payload(call(cfg, role, "item_complete", args, run_id="run_complete_split"))
    assert result["pr_url"] == "pr/17"
    assert core.store.events(after=result["seq"] - 1, through=result["seq"])[0].actor == actor
    assert payload(call(cfg, "chief", "item_get", {"id": item}))["note"] == args["reason"]
    assert core.store.verify() == []


def test_shaper_flow_records_run_id_as_actor(server, monkeypatch):
    cfg, core = server
    item = payload(call(cfg, "chief", "intake_add", {"text": "rename the settings page"}))["id"]
    ctx = payload(call(cfg, "shaper", "shaper_context", {}, run_id="run_abc"))
    assert any(i["id"] == item for i in ctx["open_items"])
    measurement = core.store.events(kinds=["shaper_input_measured"])[-1]
    assert measurement.subject == "run_abc" and measurement.payload["items"] == len(ctx["open_items"])
    pkt = payload(
        call(
            cfg, "shaper", "packet_propose",
            {"title": "Rename settings", "size": "S", "body_md": "## Goal\nx", "item_ids": [item], "rationale": "small"},
            run_id="run_abc",
        )
    )["id"]
    assert core.store.events()[-1].actor == "shaper:run_abc"
    payload(call(cfg, "shaper", "run_complete", {"role": "shaper", "through_seq": ctx["through_seq"]}))

    late = payload(call(cfg, "chief", "intake_add", {"text": "Update the settings breadcrumb too"}))["id"]
    revised = payload(call(cfg, "shaper", "packet_revise", {
        "id": pkt, "body_md": "Rename settings and update its breadcrumb.", "rationale": "Same rename", "item_ids": [late],
    }))
    assert revised["state"] == "proposed"
    assert payload(call(cfg, "chief", "packet_get", {"id": pkt}))["item_ids"] == [item, late]
    kicks = []
    monkeypatch.setattr(launchd, "kick_dispatcher", kicks.append)
    decided = payload(call(cfg, "chief", "packet_decide", {"id": pkt, "decision": "go"}))
    assert decided["state"] == "approved"
    assert kicks == [cfg.instance_dir]
    args = {"id": pkt, "body_md": "Use Settings in the breadcrumb.", "rationale": "Clarify the label", "minor": True}
    assert call(cfg, "chief", "packet_revise", args).is_error
    assert payload(call(cfg, "shaper", "packet_revise", args))["state"] == "approved"
    assert payload(call(cfg, "chief", "packet_get", {"id": pkt}))["approved_seq"] == decided["seq"]


def test_discuss_starts_shaper_and_request_during_pass_starts_another(tmp_path):
    cfg, _ = config.init(tmp_path / "config.toml", project_name="scratch", port=free_port())
    # Stand in for the model. Pause the first pass after it reads its boundary so
    # the chief can send another signal through the running server.
    harness = tmp_path / "shaper.py"
    harness.write_text("""
import time
from pathlib import Path
from shape_manipulator import config
from shape_manipulator.core import Caller, Core
from shape_manipulator.store import Store

core = Core(Store(config.load().db_path))
shaper = Caller.for_role("shaper")
context = core.shaper_context(shaper)
if any(e["kind"] == "packet_discuss" for e in context["new_events"]):
    Path("first-boundary").write_text(str(context["through_seq"]))
    for _ in range(500):
        if Path("continue").exists():
            break
        time.sleep(0.02)
    else:
        raise RuntimeError("timed out waiting for the chief")
core.run_complete(shaper, "shaper", context["through_seq"])
""")
    cfg.agents["shaper"] = [sys.executable, str(harness)]
    (tmp_path / "config.toml").write_text(config.render(cfg))
    core = Core(Store(cfg.db_path))

    def wait_for(condition):
        for _ in range(250):
            if condition():
                return
            time.sleep(0.02)
        pytest.fail(f"shaper did not reach expected state: {core.store.events()}")

    with serving(cfg, core):
        item = payload(call(cfg, "chief", "intake_add", {"text": "Export my notes"}))["id"]
        proposal = payload(call(cfg, "shaper", "packet_propose", {
            "title": "Export", "size": "S", "body_md": "Export notes.", "item_ids": [item], "rationale": "r"}))
        discuss = payload(call(cfg, "chief", "packet_decide", {
            "id": proposal["id"], "decision": "discuss", "note": "Use CSV"}))
        try:
            boundary = tmp_path / "first-boundary"
            wait_for(lambda: boundary.exists() and boundary.read_text())
            assert int(boundary.read_text()) == discuss["seq"]
            request = payload(call(cfg, "chief", "request_shape"))
        finally:
            (tmp_path / "continue").touch()
        wait_for(lambda: len(core.store.events(kinds=["run_recorded"])) == 2)
        assert request["seq"] > discuss["seq"]
        assert core.store.get_cursor("shaper") >= request["seq"]
        assert [r[0] for r in core.store.query("SELECT exit_code FROM runs")] == [0, 0]
        assert core.store.verify() == []


def test_handle_errors_surface_as_tool_errors(server):
    cfg, _ = server
    result = call(cfg, "chief", "packet_get", {"id": "pkt_missing"})
    assert result.is_error and "no packet" in result.content[0].text


def test_chief_tool_closes_interactive_research_thread(tmp_path, archive_codex):
    cfg, _ = config.init(tmp_path / "config.toml", project_name="demo", port=free_port())
    core = cli._core(cfg)
    root = tmp_path / "research-threads/session-test"
    code = root / "code"
    code.mkdir(parents=True)
    (root / "tmp").mkdir()
    thread_id = "test-research-thread"
    core.store.append("research_thread_opened", actor="human:cli", subject=thread_id,
                      payload={"checkout": str(code), "topic": "tradeoffs"})
    with serving(cfg, core):
        args = {"id": thread_id}
        assert call(cfg, "shaper", "close_research_thread", args).is_error
        result = payload(call(cfg, "chief", "close_research_thread", args))
    event, = core.store.events(kinds=["research_thread_closed"])
    assert (event.subject, event.actor) == (thread_id, "human:chief")
    assert result == {"thread_id": thread_id, "state": "closed", "seq": event.seq}
    assert not root.exists()
    assert (archive_codex / "archived" / thread_id).is_file()
    core.store.close()


def test_chief_dismissal_keeps_failed_packet_items_closed_after_replay(server):
    cfg, core = server
    chief, shaper = Caller.for_role("chief"), Caller.for_role("shaper")
    items = [core.intake_add(chief, text)["id"] for text in ("Export notes", "Include dates")]
    packet = core.packet_propose(shaper, "Export", "S", "Export dated notes.", items, "Requested")
    pid = packet["id"]
    core.packet_decide(chief, pid, "go")
    failure = core.store.append("run_failed", actor="harvester", subject=pid,
                                payload={"reason": "all PRs closed without merging"})
    args = {"id": packet["handle"], "note": "The new export already includes dates."}
    for invalid in ({"id": pid}, {**args, "note": "  "}, {**args, "note": None}):
        assert call(cfg, "chief", "packet_dismiss", invalid).is_error
    assert call(cfg, "shaper", "packet_dismiss", args).is_error
    result = payload(call(cfg, "chief", "packet_dismiss", args))
    event, = core.store.events(after=failure.seq)
    assert (event.kind, event.actor, event.subject, event.payload) == (
        "packet_dismissed", "human:chief", pid, {"note": args["note"]})
    assert result["seq"] == event.seq and result["state"] == "dismissed"

    detail = core.packet_get(chief, pid)
    assert (detail["state"], detail["decision_note"], detail["failure"]) == (
        "dismissed", args["note"], failure.payload["reason"])
    assert core.store.verify() == []
    core.store.rebuild_index()
    assert core.packet_get(chief, pid) == detail
    for item_id in items:
        item = core.item_get(chief, item_id)
        assert (item["state"], item["packet_id"]) == ("in_packet", pid)
    assert pid in [p["id"] for p in core.packet_list(chief, state="dismissed")["packets"]]
    assert pid not in [p["id"] for p in core.packet_list(chief, state="failed")["packets"]]
    assert pid not in [p["id"] for p in core.status(chief)["failed"]]


def test_shaper_abandons_and_reproposes_over_mcp(server):
    cfg, core = server
    item = payload(call(cfg, "chief", "intake_add", {"text": "Export my notes"}))["id"]
    brief = {"title": "Export notes", "size": "S", "body_md": "Export JSON.", "item_ids": [item], "rationale": "r"}
    original = payload(call(cfg, "shaper", "packet_propose", brief))
    core.store.append("run_failed", actor="dispatcher", subject=original["id"])
    args = {"id": original["handle"], "reason": "Justin needs CSV for his spreadsheet."}
    assert call(cfg, "shaper", "packet_abandon", {"id": original["handle"]}).is_error
    assert call(cfg, "chief", "packet_abandon", args).is_error
    assert payload(call(cfg, "shaper", "packet_abandon", args))["state"] == "abandoned"
    replacement = payload(call(cfg, "shaper", "packet_propose",
                               {**brief, "body_md": "Export CSV.", "supersedes": original["handle"]}))
    packet = payload(call(cfg, "chief", "packet_get", {"id": replacement["id"]}))
    assert packet["supersedes"] == original["id"] and packet["state"] == "proposed"


def test_implementer_has_no_token(server):
    cfg, _ = server
    assert "implementer" not in cfg.tokens  # the implementer never reaches the control plane


def test_chief_lists_banked_followups(server):
    cfg, _ = server
    assert not call(cfg, "chief", "followup_list", {}).is_error
    assert call(cfg, "shaper", "followup_list", {}).is_error


def test_shaper_sets_and_revises_acyclic_parent_by_handle_or_id(server):
    cfg, core = server

    def propose(title, **kwargs):
        item = payload(call(cfg, "chief", "intake_add", {"text": title}))["id"]
        return call(cfg, "shaper", "packet_propose", {"title": title, "size": "S", "body_md": title,
                                                      "rationale": title, "item_ids": [item], **kwargs})

    def revise(packet, **kwargs):
        return call(cfg, "shaper", "packet_revise", {"id": packet["handle"], "body_md": "Updated",
                                                     "rationale": "Clarify", **kwargs})

    parent = payload(propose("Define the format"))
    child = payload(propose("Write the format", builds_on=parent["handle"]))
    leaf = payload(propose("Read it back", builds_on=child["id"]))
    invalid = propose("Unknown parent", builds_on="missing")
    assert invalid.is_error and "no packet" in invalid.content[0].text
    before = core.store.max_seq()
    for ref in (parent["handle"], leaf["id"], "missing"):
        assert revise(parent, builds_on=ref).is_error
    assert core.store.max_seq() == before
    payload(revise(leaf, builds_on=parent["id"]))
    payload(revise(leaf))
    assert payload(call(cfg, "chief", "packet_get", {"id": leaf["id"]}))["builds_on"] == parent["id"]
    assert core.store.verify() == []


def test_reviewer_tick_skips_ineligible_lessons_and_records_drafts_over_mcp(tmp_path, monkeypatch, capsys):
    from shape_manipulator import cli
    from shape_manipulator.core import Caller

    monkeypatch.setenv("SM_HOME", str(tmp_path))
    cfg, _ = config.init(tmp_path / "config.toml", project_name="scratch", port=free_port())
    cfg.policy["shape_on_request"] = False
    core = cli._core(cfg)
    chief = Caller.for_role("chief")
    passes = []

    def harness(cfg, plan, **kwargs):
        passes.append(plan.run_id)
        assert plan.role == "reviewer" and plan.argv[plan.argv.index("--tools") + 1] == ""
        def tool(name, **args):
            return call(cfg, "reviewer", name, args, run_id=plan.run_id)

        context = payload(tool("review_context"))
        lesson, = context["lessons"]
        assert lesson["what_happened"] == "Repackaged the signed app"
        assert payload(tool("packet_get", id=lesson["packet_id"]))["decision_note"] == "Only for releases"
        history = payload(tool("review_history", after=lesson["id"], through=context["through_seq"]))
        assert any(e["kind"] == "packet_no_go" for e in history["events"])
        assert not tool("review_guidance", filename="shaper.md").is_error
        assert tool("review_guidance", filename="../config.toml").is_error
        assert not tool("wiki_read").is_error
        args = dict(id=lesson["id"], outcome="drop", rationale="The packaging step was removed.",
                    draft="The release job now owns packaging.")
        assert not tool("lesson_propose", **args).is_error
        assert tool("lesson_propose", **args).is_error
        return agents.RunResult(plan.run_id, 0, "One draft", 1, {"cost_usd": 0.1})

    monkeypatch.setattr(agents, "execute", harness)
    tick = ["tick", "reviewer"]
    assert cli.main(tick + ["--force"]) == 0 and passes == [] and core.store.max_seq() == 0
    item = core.intake_add(chief, "Package the app")["id"]
    packet = core.packet_propose(Caller.for_role("shaper"), "Package", "S", "Build zip", [item], "Release")["id"]
    lesson = core.intervention_log(chief, packet, "Rebuilt zip", "Signing was unsettled")["id"]
    core.packet_decide(chief, packet, "no_go", "Only for releases")
    with agents.locked(tmp_path, "reviewer"):
        assert cli.main(tick) == 0 and passes == []
    with serving(cfg, core):
        args = {"id": lesson, "what_happened": "Repackaged the signed app"}
        assert call(cfg, "reviewer", "lesson_edit", args).is_error
        assert payload(call(cfg, "chief", "lesson_edit", args))["id"] == lesson
        assert cli.main(tick) == 0
        proposal, = payload(call(cfg, "chief", "lesson_proposal_list"))["proposals"]
        assert proposal["draft"] == "The release job now owns packaging."
        digest, = payload(call(cfg, "chief", "status"))["lesson_proposals"]
        assert digest["lesson_id"] == lesson and "draft" not in digest
        assert call(cfg, "reviewer", "lesson_decide", {"proposal_id": proposal["proposal_id"], "decision": "approve"}).is_error
        assert call(cfg, "reviewer", "intake_add", {"text": "x"}).is_error
    capsys.readouterr()
    assert cli.main(["status"]) == 0
    board = capsys.readouterr().out
    assert "Lesson proposals" in board and proposal["rationale"] in board and proposal["draft"] not in board
    before = core.store.max_seq()
    assert cli.main(tick) == 0 and core.store.max_seq() == before and len(passes) == 1
    event, = core.store.events(kinds=["lesson_proposed"])
    assert event.actor == f"reviewer:{passes[0]}"
    assert core.store.query_one("SELECT cost_usd FROM runs WHERE role = 'reviewer'")[0] == 0.1
    assert cli.main(["verify"]) == 0


def test_background_research_across_mcp_cli_and_timer(tmp_path, monkeypatch, capsys, research_binaries):
    from shape_manipulator import research

    monkeypatch.setenv("SM_HOME", str(tmp_path))
    cfg, _ = config.init(tmp_path / "config.toml", project_name="scratch", port=free_port())
    core = cli._core(cfg)
    chief = Caller.for_role("chief")
    tokens = []
    report = {"findings": "A supported option.", "sources": ["https://example.org/manual"],
              "open_points": ["Version on the mini?"], "wiki_worthy": []}
    with serving(cfg, core):
        question = "Which public CLI options apply?\nPlease check later."
        first = payload(call(cfg, "chief", "research_ask", {
            "question": question, "refs": ["guide.md"], "agent": "claude"}))["id"]
        assert cli.main(["call", "research_ask", "question=123", "agent=claude"]) == 0
        second = json.loads(capsys.readouterr().out)["id"]
        assert core.research_get(chief, second)["question"] == "123"
        status = payload(call(cfg, "chief", "status"))["research"]
        assert {q["id"] for q in status["open"]} == {first, second}
        assert status["answered"] == [] and status["stopped"] == []
        assert "research" not in payload(call(cfg, "shaper", "status"))
        assert not agents.has_work(core.store, "shaper")
        assert core.shaper_context(Caller.for_role("shaper"))["new_events"] == []
        assert cli.main(["status"]) == 0 and first in capsys.readouterr().out

        def harness(cfg, plan, timeout, pass_fds):
            assignment = json.loads(plan.task)
            assert assignment == {"id": first, "question": question, "refs": ["guide.md"]}
            assert plan.role == "research" and len(pass_fds) == 1
            assert research.MAX_SECONDS - 1 < timeout <= research.MAX_SECONDS  # includes model discovery
            assert cli.main(["tick", "research"]) == 0 and "already running" in capsys.readouterr().out
            token = plan.mcp_servers["sm"]["headers"]["Authorization"].removeprefix("Bearer ")
            tokens.append(token)
            assert token not in str(plan.argv) and token not in repr(plan)
            assert token not in str([e.as_dict() for e in core.store.events()])
            assert core.research_get(chief, first)["state"] == "running"
            assert payload(call(cfg, token, "wiki_read"))["exists"] is False
            cursor = core.store.get_cursor("chief:status")
            assert "handin_inbox" in payload(call(cfg, token, "status"))
            assert core.store.get_cursor("chief:status") == cursor
            assert core.store.query_one("SELECT 1 FROM cursors WHERE role='research:status'") is None
            for name, args in (("intake_add", {"text": "x"}), ("wiki_gap", {"missing": "x", "found_at": "y"}),
                               ("research_ask", {"question": "Another?"})):
                assert call(cfg, token, name, args).is_error
            assert call(cfg, token, "research_report", {"id": second, **report}, run_id="other").is_error
            assert call(cfg, token, "research_report", {"id": first, **report, "findings": "字" * 6000}).is_error
            for _ in range(2):  # A lost receipt is safe to repeat.
                assert payload(call(cfg, token, "research_report", {"id": first, **report}, run_id="spoofed"))["recorded"]
            assert call(cfg, token, "research_report", {"id": first, **report, "findings": "Replaced"}).is_error
            return agents.RunResult(plan.run_id, 0, "Submitted", 1, {"cost_usd": 0.1})

        monkeypatch.setattr(agents, "execute", harness)
        assert cli.main(["tick", "research", "--timeout", "7200"]) == 0
        submission, = core.store.events(kinds=["research_reported"])
        entry = payload(call(cfg, "chief", "research_get", {"id": first}))
        assert submission.actor == f"research:{entry['run_id']}"
        assert entry["agent"] == "claude" and entry["report"] == report and entry["state"] == "answered"
        assert tuple(core.store.query_one("SELECT agent, cost_usd FROM runs WHERE role='research'")) == ("claude", 0.1)
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        headers = {"Authorization": "Bearer " + tokens[0], "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        assert httpx.post(cfg.mcp_url, json=body, headers=headers).status_code == 401
        capsys.readouterr()
        assert cli.main(["status", "--json"]) == 0
        answer, = json.loads(capsys.readouterr().out)["research"]["answered"]
        assert core.store.get_cursor("chief:status") == core.store.max_seq()
        assert core.store.get_cursor("chief:research") < core.store.max_seq()
        assert answer["id"] == first and answer["agent"] == "claude" and answer["new_since_last_look"]
        assert payload(call(cfg, "chief", "status"))["research"]["answered"] == [answer]
        assert payload(call(cfg, "chief", "status"))["research"]["answered"] == []
        assert cli.main(["status"]) == 0 and f"{first}  {question}" in capsys.readouterr().out
        assert not agents.has_work(core.store, "shaper")
        assert not core.store.query("SELECT * FROM items")
        assert cli.main(["verify"]) == 0


def test_candidate_backlog_across_chief_clients(tmp_path, monkeypatch):
    home = tmp_path / "demo"
    monkeypatch.setenv("SM_HOME", str(home))
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg, _ = config.init(home / "config.toml", project_name="demo", port=free_port())
    core = cli._core(cfg)

    async def hosted_review(cid):
        headers = {"Authorization": f"Bearer {cfg.tokens['chief']}", "X-SM-Surface": "hosted"}
        transport = streamable_http_client(cfg.mcp_url, http_client=create_mcp_http_client(headers=headers))
        async with Client(transport) as client:
            digest = payload(await client.call_tool("status", {}))["context_candidates"]
            assert digest == {"count": 1, "open": [{"id": cid, "target": "project", "change": "A " + "x" * 97 + "…"}]}
            entry, = payload(await client.call_tool("candidate_list", {}))["candidates"]
            assert entry["change"] == change and entry["evidence"][0]["refs"] == ["source"]
            payload(await client.call_tool("candidate_edit", {"id": cid, "change": "New wording"}))
            payload(await client.call_tool("candidate_review", {"id": cid, "outcome": "kept"}))

    change = "A\n  " + "x" * 300
    with serving(cfg, core):
        args = {"target": "project", "change": change, "reason": "why", "prompted_by": "chat", "refs": ["source"]}
        cid = payload(call(cfg, "chief", "candidate_add", args))["id"]
        assert call(cfg, "shaper", "candidate_list").is_error
        asyncio.run(hosted_review(cid))
        entry, = payload(call(cfg, "chief", "candidate_list"))["candidates"]
        assert entry["id"] == cid and entry["change"] == "New wording" and entry["reviewed_at"]
    core.store.close()


def test_compact_reads_over_mcp(tmp_path):
    cfg = Config(port=free_port(), tokens=dict(TOKENS), instance_dir=tmp_path)
    core = Core(Store(":memory:"))
    chief = Caller.for_role("chief")
    text = "A long source item. " * 40
    items = [core.intake_add(chief, text)["id"] for _ in range(3)]
    packet = core.packet_propose(Caller.for_role("shaper"), "Export", "S", "Brief", items[:1], "why")
    with serving(cfg, core):
        def read(name, **args):
            return payload(call(cfg, "chief", name, args))

        first = read("item_list", limit=1)
        assert first["total"] == 2 and first["items"][0]["truncated"] == ["text"]
        second = read("item_list", after=first["next_after"], full=True)
        assert second["items"][0]["text"] == text and second["next_after"] is None
        row, = read("packet_list")["packets"]
        assert row["handle"] == packet["handle"]
        assert read("packet_get", id=row["handle"])["items"][0]["truncated"] == ["text"]
        assert read("packet_get", id=row["id"], full=True)["items"][0]["text"] == text
        current = read("packet_get", id=row["handle"], view="current")
        assert current["id"] == row["id"] and "items" not in current
        invalid = call(cfg, "chief", "packet_get", {"id": row["id"], "view": "unknown"})
        assert invalid.is_error and "full or current" in invalid.content[0].text
        point = read("status")["through_seq"]
        core.packet_decide(Caller("chief", "human:app"), row["id"], "go", text)
        assert read("status", since_seq=point)["app_actions_since_last_look"]
        notice, = read("status")["app_actions_since_last_look"]
        assert read("status", notice_seq=notice["notice_seq"])["note"] == text
        assert read("status")["app_actions_since_last_look"] == []
