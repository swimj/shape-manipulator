"""The unattended hand-off's temporary MCP grant and packet-linked inbox."""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Barrier

import httpx
import pytest

from shape_manipulator import implementer_tools as tools, mcp_server
from shape_manipulator.core import HANDLES, Core, HandleError, RoleError
from shape_manipulator.store import Store

from test_core import EXAMPLE_ARGS
from test_dispatch_harvest import CHIEF, SHAPER, FakeGh, approve
from test_mcp_server import call, payload, serving
from test_research_mcp import fake_servers
from test_research_threads import instance
from test_research_turn import CODEX, provider, tool_calls


@contextmanager
def grant(cfg, pid, run="run_1"):
    with tools.connection(cfg, cfg.instance_dir, pid, run) as connection:
        spec = connection.spec
        path = Path(spec["args"][-1])
        assert path.stat().st_mode & 0o777 == 0o600
        key = json.loads(path.read_text())["token"]
        assert key not in str(spec)
        connection.activate()
        yield key
    assert not path.exists()


def start(core, pid, run="run_1"):
    core.store.append("run_started", subject=pid, actor="dispatch",
                      payload={"thread_id": "thread", "harness": "codex", "run_id": run})


def test_only_implementer_tools(instance, tmp_path, caplog):
    cfg, core = instance
    pid, other = approve(core), approve(core)
    start(core, pid)
    item = core.intake_add(CHIEF, "Check for me")["id"]
    question = core.tension_open(SHAPER, "What?", "Details")["id"]
    closed = core.tension_open(SHAPER, "Old?", "Finished")["id"]
    core.tension_resolve(CHIEF, closed, "Old answer")
    verifier = mcp_server.RoleTokenVerifier(cfg, core)
    before = core.store.max_seq()
    with serving(cfg, core), grant(cfg, pid) as key:
        caller = verifier.caller(key, run_id="chief")
        assert caller.role == "implementer" and caller.actor == "implementer:run_1"
        assert caller.tool_grant == tools.TOOLS
        assert mcp_server.RoleTokenVerifier(cfg, Core(core.store, instance_dir=tmp_path)).caller(key) is None
        assert httpx.get(cfg.mcp_url, headers={"Authorization": f"Bearer {key}", "X-SM-Channel": "chief",
                                              "X-SM-Role": "chief"}).status_code == 403
        assert {t.name for t in call(cfg, key, "__list__").tools} == tools.TOOLS
        assert "handin_submit" not in {t.name for t in call(cfg, "chief", "__list__").tools}
        for name in HANDLES.keys() - caller.tool_grant:
            with pytest.raises(RoleError):
                core.call(caller, name, **EXAMPLE_ARGS[name])
            assert call(cfg, key, name, EXAMPLE_ARGS[name], run_id="chief").is_error, name

        assert payload(call(cfg, key, "item_list"))["items"][0]["id"] == item
        assert payload(call(cfg, key, "item_get", {"id": item}))["text"] == "Check for me"
        assert {p["id"] for p in payload(call(cfg, key, "packet_list"))["packets"]} == {pid, other}
        view = payload(call(cfg, key, "packet_get", {"id": other, "full": True}))
        assert "body_md" in view and "worktree" not in view and "thread_id" not in view
        assert [q["id"] for q in payload(call(cfg, key, "tension_list"))] == [question]
        assert payload(call(cfg, key, "tension_get", {"id": question}))["body"] == "Details"
        for state in (None, "resolved"):
            assert call(cfg, key, "tension_list", {"state": state}).is_error
        assert call(cfg, key, "tension_get", {"id": closed}).is_error
        args = {"summary": "Risk", "body": "Details"}
        for change in ({"packet_id": other}, {"run_id": "other"}, {"source": "Chief"}, {"role": "chief"},
                       {"attachments": []}, {"summary": "x\ny"}, {"body": ""}, {"body": "x" * 32769}):
            assert call(cfg, key, "handin_submit", {**args, **change}).is_error
        assert core.store.max_seq() == before
        receipt = payload(call(cfg, key, "handin_submit", args, run_id="other"))["id"]
        event, = core.store.events(kinds=["handin_received"])
        assert event.subject == receipt and event.actor == "implementer:run_1"
        assert event.payload == {**args, "packet_id": pid, "run_id": "run_1",
                                 "source": "Codex hand-off", "refs": [], "labels": []}
        core.store.append("run_joined", actor="human", subject=pid)
        assert verifier.caller(key) is None
        with pytest.raises(RoleError):
            core.handin_submit(caller, "Stale", "key")
        with pytest.raises(RoleError):
            core.pending_handin_list(caller)
        with pytest.raises(RoleError):
            core.pending_handin_get(caller, receipt)
        assert httpx.post(cfg.mcp_url, headers={"Authorization": f"Bearer {key}"},
                          json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 401
    assert key not in caplog.text and key not in str(core.store.events())


def test_pending_agent_briefs_across_packets(instance):
    cfg, core = instance
    pid, other = approve(core), approve(core)
    start(core, pid)
    store = core.store
    source = {"id": other, "handle": core._packet(other)["handle"]}

    def receive(id, actor, label, **extra):
        # Include packet and attachment metadata even on synthetic receipts so
        # neither a matching source label nor a packet link can authorize reads.
        store.append("handin_received", subject=id, actor=actor, payload={
            "summary": id, "body": f"Details of {id}", "source": label, "packet_id": other,
            "attachments": [{"name": "private.txt", "size": 4, "type": "text/plain"}], **extra})

    receive("hin_agent", "implementer:other", "Codex hand-off", run_id="other")
    receive("hin_review", "harvester:run", "Merge review")
    receive("hin_outside", "outside:handoff", "Merge review")
    receive("hin_research", "outside:handoff", "Codex hand-off", research_submission="fingerprint")
    receive("hin_ref", "implementer:other", "Codex hand-off")
    core.handin_reference(CHIEF, "hin_ref", "Private note")
    verifier = mcp_server.RoleTokenVerifier(cfg, core)
    with serving(cfg, core), grant(cfg, pid) as key:
        caller = verifier.caller(key)
        before = store.max_seq()
        expected = [dict(id=id, summary=id, source_packet=source) for id in ("hin_agent", "hin_review")]
        assert payload(call(cfg, key, "pending_handin_list")) == expected
        for brief in expected:
            detail = payload(call(cfg, key, "pending_handin_get", {"id": brief["id"]}))
            assert detail == {**brief, "body": f"Details of {brief['id']}"}
        assert store.max_seq() == before
        core.handin_accept(CHIEF, "hin_agent")
        core.handin_dismiss(CHIEF, "hin_review", "Already fixed")
        before = store.max_seq()
        assert payload(call(cfg, key, "pending_handin_list")) == []
        for id in ("hin_outside", "hin_research", "hin_ref", "hin_agent", "hin_review", "hin_unknown"):
            assert call(cfg, key, "pending_handin_get", {"id": id}).is_error
        assert store.max_seq() == before
    with pytest.raises(RoleError):
        core.pending_handin_list(caller)
    with pytest.raises(RoleError):
        core.pending_handin_get(caller, "hin_agent")


def test_only_the_active_unattended_turn_can_use_a_key(instance):
    import fcntl

    cfg, core = instance
    pid, attached = approve(core), approve(core, execution="attached")
    start(core, pid)
    start(core, attached, "planning")
    verifier = mcp_server.RoleTokenVerifier(cfg, core)
    for packet, run in ((pid, "wrong_run"), (attached, "planning")):
        with grant(cfg, packet, run) as key:
            assert verifier.caller(key) is None

    with tools.connection(cfg, cfg.instance_dir, pid, "run_1") as connection:
        path = Path(connection.spec["args"][-1])
        key = json.loads(path.read_text())["token"]
        connection.activate()
        caller = verifier.caller(key)
        assert caller is not None
        # Simulate owner loss with an orphaned file and a still-running DB row.
        fcntl.flock(connection.fd, fcntl.LOCK_UN)
        assert path.exists() and verifier.caller(key) is None
        with pytest.raises(RoleError):
            core.handin_submit(caller, "No", "Inactive")

    core.store.append("run_recorded", actor="dispatcher", subject=pid, payload={"run_id": "run_1"})
    with grant(cfg, pid) as key:
        assert verifier.caller(key) is None
    core.store.append("pr_opened", actor="dispatcher", subject=pid, payload={"pr_url": "https://example.test/1"})
    for kind, merged in (("rebase", False), ("feedback", True)):
        job = {"kind": kind, "merged": merged, "stage": "agent", "run_id": "pr_turn"}
        core.store.append("pr_restack_pending", actor="dispatcher", subject=pid, payload={"job": job})
        with grant(cfg, pid, "pr_turn") as key:
            assert verifier.caller(key) is None


def test_limit_retries_and_simultaneous_writes(instance):
    cfg, core = instance
    pid = approve(core)
    start(core, pid)
    verifier = mcp_server.RoleTokenVerifier(cfg, core)
    core.store.append("handin_received", subject="hin_review", actor="harvester:run", payload={
        "packet_id": pid, "summary": "One", "body": "a", "source": "Merge review"})
    with grant(cfg, pid) as key:
        first = verifier.caller(key)
        original = core.handin_submit(first, "One", "a")
        assert original["id"] != "hin_review"
        core.handin_dismiss(CHIEF, original["id"], "Duplicate")
        core.handin_submit(first, "One", "a ")
    assert verifier.caller(key) is None
    with pytest.raises(RoleError):
        core.item_list(first)
    core.store.append("run_resumed", actor="dispatch", subject=pid, payload={"run_id": "run_2"})
    with grant(cfg, pid, "run_2") as fresh:
        barrier = Barrier(2)

        def submit(summary):
            with closing(Store(cfg.db_path)) as store:
                other = Core(store, instance_dir=cfg.instance_dir)
                caller = mcp_server.RoleTokenVerifier(cfg, other).caller(fresh)
                barrier.wait(timeout=5)
                try:
                    return other.handin_submit(caller, summary, "a")
                except HandleError as exc:
                    assert "limit of three" in str(exc)
                    return None

        with ThreadPoolExecutor(2) as pool:
            assert sum(bool(r) for r in pool.map(submit, ["Two", "Three"])) == 1
        core.store.rebuild_index()
        resumed = verifier.caller(fresh)
        assert core.handin_submit(resumed, "One", "a") == original
        with pytest.raises(HandleError, match="limit of three"):
            core.handin_submit(resumed, "Another", "a")
        events = core.store.events(kinds=["handin_received"])
        assert len(events) == 4 and events[-1].payload["run_id"] == "run_2"
        assert core.store.verify() == []


def test_pending_merged_accepted_and_replayed(instance):
    from shape_manipulator import chief_digest, chief_events, cli

    cfg, core = instance
    pid = approve(core)
    start(core, pid)
    store = core.store
    before = store.max_seq()
    with grant(cfg, pid) as key:
        caller = mcp_server.RoleTokenVerifier(cfg, core).caller(key)
        summary = "<b>Title</b> [x](https://example.test)"
        receipt = core.handin_submit(caller, summary, "private details")["id"]
        source = {"id": pid, "handle": core._packet(pid)["handle"], "title": "T", "pr_url": None, "run_id": "run_1"}
        assert core.handin_get(CHIEF, receipt)["state"] == "pending"
        assert core.status(CHIEF)["handin_inbox"][0]["source_packet"] == source
        assert core.item_list(CHIEF)["items"] == []
        assert core.shaper_context(SHAPER)["open_items"] == []
        assert chief_events.notice_page(cfg, before, 10)["needs_you"][0]["source_packet"] == source

        pr = "https://github.com/demo/example/pull/2"
        store.append("pr_opened", subject=pid, actor="dispatch", payload={"pr_url": pr})
        source.update(pr_url=pr)
        assert core.handin_get(CHIEF, receipt)["source_packet"] == source
        assert core.status(CHIEF)["handin_inbox"][0]["source_packet"] == source
        notice, = chief_events.notice_page(cfg, store.max_seq(), 10)["needs_you"]
        assert notice["source_packet"] == source and notice["title"] == summary and not notice["packet_id"]
        assert "private details" not in str(notice)
        digest = chief_digest.digest(store.conn, before, store.max_seq(), "session")
        assert "<b>" not in digest and "private details" not in digest
        for view in (digest, cli.board(cfg, store, cfg.instance_dir)):
            assert source["handle"] in view and pr in view
        store.append("packet_merged", subject=pid, actor="harvest", payload={"pr_url": pr})
        ref = core.handin_submit(caller, "More", "findings")["id"]
        core.handin_reference(CHIEF, ref, "Keep")
        assert core.reference_list(CHIEF)[0]["source_packet"] == source
        assert core.status(CHIEF)["reference_sources"][0]["source_packet"] == source
        item = core.handin_accept(CHIEF, receipt, "Reworded")["id"]
        assert core.handin_submit(caller, summary, "private details")["id"] == receipt
    assert mcp_server.RoleTokenVerifier(cfg, core).caller(key) is None
    assert store.verify() == []
    store.rebuild_index()
    assert core.handin_get(CHIEF, receipt)["item_id"] == item
    assert core.status(CHIEF)["handin_inbox"] == []
    for view in [core.item_get(CHIEF, item), *core.shaper_context(SHAPER)["open_items"]]:
        assert view["body"] == "private details" and view["source_packet"] == source
        assert view["state"] == "open" and view["packet_id"] is None


@CODEX
def test_installed_codex_handoff_and_resume(instance, provider, tool_calls, fake_servers, codex_config, monkeypatch):
    """Real app-server, stdio adapter and sm serve. Only the Responses provider is scripted."""
    import tomlkit
    from shape_manipulator import codex_app, config, dispatch, launchd

    _, core = instance
    cfg = config.load()
    requests, _, release = provider
    settings = tomlkit.loads(codex_config.read_text())
    del settings["notify"], settings["mcp_servers"]["other"]
    codex_config.write_text(tomlkit.dumps(settings))
    monkeypatch.setattr(launchd, "kick_dispatcher", lambda _: None)
    monkeypatch.setattr(core, "on_reply_queued", None)
    pid = approve(core)
    item = core.intake_add(CHIEF, "Existing issue 123")["id"]
    args = {"summary": "Nearby bug", "body": "Details about this bug"}
    tool_calls.update({
        1: ("mcp__sm_implementer.item_get", {"id": item}),
        2: ("mcp__sm_implementer.handin_submit", args),
        3: ("mcp__notes.ping", {}),
        5: ("mcp__sm_implementer.handin_submit", args),
        6: ("mcp__sm_implementer.handin_submit", {**args, "body": "More details"}),
        7: ("mcp__notes.ping", {}),
    })
    sent, keys = [], []
    send = codex_app.AppServer.send

    def capture(server, message):
        sent.append(message)
        if message.get("method") == "turn/start":
            for path in cfg.instance_dir.glob("mcp-implementer-*.json"):
                keys.append(json.loads(path.read_text())["token"])
        return send(server, message)

    monkeypatch.setattr(codex_app.AppServer, "send", capture)
    release.set()
    with serving(cfg, core):
        for i in range(2):
            if i:
                question = core.tension_open(SHAPER, "Continue?", packet_id=pid)["id"]
                core.tension_resolve(CHIEF, question, "Yes")
                core.run_reply(SHAPER, question)
            result = dispatch.dispatch_once(cfg, core.store, cfg.instance_dir, cmd=FakeGh())
            packet = core._packet(pid)
            log = (cfg.instance_dir / "runs" / f"{packet['run_id']}.log").read_text()
            assert packet["state"] == "blocked" and packet["question"] == "Findings789", (result, log)
            assert "sm Hand-ins unavailable" not in log
            assert len(keys) == i + 1 and mcp_server.RoleTokenVerifier(cfg, core).caller(keys[i]) is None
            assert not list(cfg.instance_dir.glob("mcp-implementer-*.json"))
            receipts = core.store.events(kinds=["handin_received"])
            assert len(receipts) == i + 1, str(requests[-1]["input"])[-2000:]
            assert receipts[-1].payload["run_id"] == packet["run_id"]
            assert receipts[0].subject in str(requests[-1]["input"])
            assert "Pong123" in str(requests[-1]["input"])
    assert "Existing issue 123" in str(requests[1]["input"])
    assert len(set(keys)) == 2 and fake_servers.read_text().splitlines().count("ping") == 2
    assert not [m for m in sent if "error" in m]
    for key in keys:
        assert key not in str((sent, requests, core.store.events()))
        for directory in (cfg.instance_dir / "runs", Path(packet["worktree"]), codex_config.parent / "sessions"):
            assert all(key.encode() not in p.read_bytes() for p in directory.rglob("*") if p.is_file())


def test_stdio_survives_server_restart_and_returns_limit(instance):
    import asyncio
    from mcp import Client
    from mcp.client.stdio import StdioServerParameters

    cfg, core = instance
    pid = approve(core)
    start(core, pid)

    async def exercise():
        with tools.connection(cfg, cfg.instance_dir, pid, "run_1") as connection:
            spec = connection.spec
            key = json.loads(Path(spec["args"][-1]).read_text())["token"]
            verifier = mcp_server.RoleTokenVerifier(cfg, core)
            assert verifier.caller(key) is None  # thread setup, before turn/start
            params = StdioServerParameters(command=spec["command"], args=spec["args"])
            async with Client(params, read_timeout_seconds=10) as client:
                assert {t.name for t in (await client.list_tools()).tools} == tools.TOOLS
                connection.activate()
                submission = {"summary": "Bug", "body": "Problem"}
                for _ in range(2):
                    down = await client.call_tool("item_list", {})
                    assert down.is_error and "sm unavailable" in down.content[0].text
                    assert key not in str(down) and len(down.content[0].text) < 240
                    with serving(cfg, core):
                        forged = await client.call_tool("handin_submit", {**submission, "packet_id": "another"})
                        assert forged.is_error and "only summary and body" in forged.content[0].text
                        result = payload(await client.call_tool("handin_submit", submission))
                receipt, = core.store.events(kinds=["handin_received"])
                assert receipt.subject == result["id"]
                with serving(cfg, core):
                    brief, = payload(await client.call_tool("pending_handin_list", {}))
                    assert brief["id"] == result["id"]
                    assert payload(await client.call_tool("pending_handin_get", result))["body"] == submission["body"]
                    for i in (2, 3):
                        payload(await client.call_tool("handin_submit", {**submission, "body": str(i)}))
                    last = await client.call_tool("handin_submit", {**submission, "body": "4"})
                    assert last.is_error and "limit of three" in last.content[0].text
                    assert payload(await client.call_tool("handin_submit", submission)) == result

    asyncio.run(exercise())
