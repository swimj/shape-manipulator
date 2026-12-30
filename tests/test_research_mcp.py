"""Personal servers in isolated interactive research, with no real login or MCP connections."""

import sys
import time
import tomllib
from contextlib import closing
from pathlib import Path

import pytest
import tomlkit

from shape_manipulator import cli, codex_app, codex_permissions, research_mcp, research_threads as rt, research_turn
from shape_manipulator.core import HandleError

from test_mcp_server import call, payload, serving
from test_research_threads import DESKTOP, codex, inherited, instance
from test_research_turn import CHIEF, CODEX, provider, terminal, tool_calls, wait_for

pytestmark = pytest.mark.xdist_group("research")


@pytest.fixture
def fake_servers(tmp_path, provider, codex_config):
    # Log startup separately from calls. Discovery can start a server even
    # when the model never tries one of its tools.
    script = tmp_path / "private-launcher.py"
    script.write_text('''import json, sys
from pathlib import Path

def record(event):
    with Path(sys.argv[1]).open("a") as stream:
        print(event, file=stream)

record("start")
for line in sys.stdin:
    req = json.loads(line)
    if "id" not in req:
        continue
    method = req["method"]
    result = {}
    if method == "initialize":
        result = {"protocolVersion": req["params"]["protocolVersion"], "capabilities": {"tools": {}, "resources": {}},
                  "serverInfo": {"name": "fixture", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [{"name": "ping", "description": "Ping", "inputSchema": {"type": "object", "properties": {}},
                             "annotations": {"readOnlyHint": True}}]}
    elif method == "resources/list":
        result = {"resources": [{"name": "sample", "uri": "file:///example"}]}
    elif method == "resources/templates/list":
        result = {"resourceTemplates": []}
    elif method == "tools/call":
        record("ping")
        result = {"content": [{"type": "text", "text": "Pong123"}]}
    print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}), flush=True)
''')
    config = tomlkit.loads(codex_config.read_text())
    config["mcp_servers"] = {
        name: {"command": sys.executable, "args": [str(script), str(tmp_path / name)],
               "env": {"TEST_KEY": "private-env"}, "default_tools_approval_mode": "approve",
               "tools": {"ping": {"approval_mode": "approve"}}}
        for name in ("notes", "other")}
    codex_config.write_text(tomlkit.dumps(config))
    yield tmp_path / "notes"
    assert not (tmp_path / "other").exists()


@CODEX
def test_terminal_approval_and_app_resume(instance, provider, tool_calls, fake_servers, codex_config):
    cfg, core = instance
    requests, progress, release = provider
    progress.set()
    release.set()
    result = core.open_research_thread(CHIEF, "Check my notes", "HistoryMarker123", idle=True)
    thread = result["thread_id"]
    opened, = core.store.events(kinds=[rt.OPENED])
    layer = Path(opened.payload["checkout"]).parent / ".codex/config.toml"
    original = tomllib.loads(codex_config.read_text())["mcp_servers"]

    def app_sees(enabled):
        runtime = str(DESKTOP) if DESKTOP.exists() else "codex"
        with closing(codex_app.AppServer([runtime, *rt.APP_SERVER[1:]], cwd=codex_config.parent, env={})) as app:
            app.initialize(experimental=True)
            assert app.request("thread/resume", {"threadId": thread})["thread"]["id"] == thread
            status = app.request("mcpServerStatus/list", {"threadId": thread})
            servers = {s["name"]: s for s in status["data"]}
            assert servers["other"]["runtimeStatus"] == "disabled"
            assert servers["notes"]["runtimeStatus"] == ("connected" if enabled else "disabled")
            if enabled:
                assert servers["notes"]["resources"] and "ping" in servers["notes"]["tools"]

    core.research_thread_allow(CHIEF, thread, "notes")
    app_sees(False)
    assert not fake_servers.exists()
    tool_calls[1] = "mcp__notes.ping", {}
    with terminal(result["join_command"]) as (expect, send):
        expect(b"GPT-6.3")
        send(b"PleaseCheck")
        time.sleep(0.3)
        send(b"\r")
        expect(b"ping")
        time.sleep(1)  # The TUI ignores keystrokes while the prompt is appearing.
        assert "ping" not in fake_servers.read_text()
        send(b"\r")
        expect(b"Findings789")
    assert "HistoryMarker123" in str(requests[0]) and "Pong123" in str(requests[-1])
    assert fake_servers.read_text().count("ping") == 1
    assert "private-launcher" not in layer.read_text() and "private-env" not in layer.read_text()
    assert tomllib.loads(codex_config.read_text())["mcp_servers"] == original
    core.research_thread_remove(CHIEF, thread, "notes")
    app_sees(True)  # Direct app resumes see the last applied layer until sm join.
    before = fake_servers.read_bytes()
    with rt.join(cfg, core.store, thread):
        pass
    app_sees(False)
    assert fake_servers.read_bytes() == before


@CODEX
@pytest.mark.parametrize("unattended", [False, True])
def test_first_turn_scope(instance, provider, tool_calls, fake_servers, unattended):
    cfg, core = instance
    requests, _, release = provider
    tool_calls[1] = "mcp__notes.ping", {}
    result = core.open_research_thread(CHIEF, "Check notes", "Question", allow_server="notes", unattended=unattended)
    assert "file block list" in result["warning"]
    wait_for(lambda: requests)
    assert ("mcp__notes" in str(requests[0])) == unattended
    assert fake_servers.exists() == unattended
    release.set()
    wait_for(lambda: core.store.events(kinds=[rt.FINISHED]))
    assert ("Pong123" in str(requests[-1])) == unattended
    assert fake_servers.exists() == unattended
    with rt.join(cfg, core.store, result["thread_id"]) as (argv, _):
        assert "--no-daemon" in argv and fake_servers.exists()
    assert "private-env" not in str((requests, core.store.events()))


@CODEX
def test_missing_and_failed_servers_can_be_removed(instance, fake_servers, codex_config):
    cfg, core = instance
    thread = core.open_research_thread(CHIEF, "Read notes", idle=True, allow_server="notes")["thread_id"]
    doc = tomlkit.loads(codex_config.read_text())
    doc["mcp_servers"]["notes"]["command"] = "/missing-private-command"
    for removed in (False, True):
        if removed:
            del doc["mcp_servers"]["notes"]
        codex_config.write_text(tomlkit.dumps(doc))
        with pytest.raises(HandleError, match="notes.*remove.*rejoin") as exc:
            with rt.join(cfg, core.store, thread):
                pytest.fail("handed over without the allowed server")
        assert "private-" not in str(exc.value)
    core.research_thread_remove(CHIEF, thread, "notes")
    with rt.join(cfg, core.store, thread):
        assert not fake_servers.exists()


def test_chief_and_cli_share_grants_without_restarting(instance, codex, inherited, capsys, monkeypatch, caplog):
    cfg, core = instance
    inherited["notes"] = {"command": "private-command", "args": ["private-arg"],
                          "env": {"TOKEN": "private-token"}, "url": "https://private-url"}
    first, other = [core.open_research_thread(CHIEF, title, idle=True)["thread_id"] for title in ("A", "B")]
    root = Path(core.store.events(kinds=[rt.OPENED])[0].payload["checkout"]).parent
    layer = root / ".codex/config.toml"
    previous = layer.read_bytes()
    with serving(cfg, core):
        def names():
            return payload(call(cfg, "chief", "research_thread_servers", {"id": first}))

        params = {"id": first, "server": "notes"}
        assert names() == {"available_servers": ["notes", "outside"], "allowed_servers": [], "unattended_servers": []}
        assert call(cfg, "shaper", "research_thread_allow", params).is_error
        token = rt.read_connection(root / rt.CONNECTION)["token"]
        assert call(cfg, token, "research_thread_allow", params).is_error
        with monkeypatch.context() as env:
            env.setenv("SM_HANDOFF_SOCKET", "thread")
            assert cli.main(["research-thread", "allow", first, "notes"]) == 2
            assert cli.main(["call", "research_thread_allow", f"id={first}", "server=notes"]) == 2
        assert not core.store.events(kinds=[research_mcp.CHANGED])

        receipt = payload(call(cfg, "chief", "research_thread_allow", params))
        assert all(word in receipt["warning"] for word in ("file block list", "read-only", "write", "private accounts", "prompt"))
        assert "next terminal join" in receipt["effect"]
        assert names()["allowed_servers"] == ["notes"] and not names()["unattended_servers"]
        assert layer.read_bytes() == previous
        assert cli.main(["research-thread", "servers", first]) == 0
        assert cli.main(["research-thread", "list"]) == 0
        listing = capsys.readouterr()
        assert "Allowed: notes" in listing.out and listing.out.count("MCP: notes") == 1
        assert core.research_thread_servers(CHIEF, other)["allowed_servers"] == []
        with rt.join(cfg, core.store, first):
            assert tomllib.loads(layer.read_text())["mcp_servers"]["notes"] == {
                "enabled": True, "default_tools_approval_mode": "prompt"}
            # The change can be requested while the terminal is still joined.
            assert cli.main(["research-thread", "remove", first, "notes"]) == 0
            assert tomllib.loads(layer.read_text())["mcp_servers"]["notes"]["enabled"]
        with rt.join(cfg, core.store, first):
            assert tomllib.loads(layer.read_text())["mcp_servers"]["notes"] == {"enabled": False}
        assert not names()["allowed_servers"]
        inherited["late"] = {"command": "private-late"}
        assert cli.main(["research-thread", "allow", first, "late", "--unattended"]) == 0
        assert "file block list" in capsys.readouterr().out
        assert names()["unattended_servers"] == ["late"]
        assert payload(call(cfg, "chief", "status"))["research_threads"][0]["allowed_servers"] == ["late"]
        removed = payload(call(cfg, "chief", "research_thread_remove", {"id": first, "server": "late"}))
        assert "next terminal join" in removed["effect"] and not names()["allowed_servers"]
        first_event, second, *_ = core.store.events(kinds=[research_mcp.CHANGED])
        assert first_event.actor == "human:chief" and first_event.payload == {"mcp_servers": {"notes": False}}
        assert second.actor == "human:cli"
        core.store.rebuild_index()
        assert cli.main(["verify"]) == 0
        assert "private-" not in str((listing, receipt, removed, caplog.text, core.store.events(), layer.read_text(),
                                      (cfg.instance_dir / "commands.jsonl").read_text()))


def test_invalid_and_reserved_names(instance, codex, inherited, capsys):
    _, core = instance
    thread = core.open_research_thread(CHIEF, "test", idle=True)["thread_id"]
    for name, message in (("*", "Available names: outside"), ("missing", "Available names: outside"),
                          ("sm_research", "reserved")):
        for change in (core.research_thread_allow, core.research_thread_remove):
            with pytest.raises(HandleError, match=message):
                change(CHIEF, thread, name)
        with pytest.raises(HandleError, match=message):
            core.open_research_thread(CHIEF, "new", idle=True, allow_server=name)
    assert cli.main(["research-thread", "open", "--idle", "test", "--unattended"]) == 2
    assert len(core.store.events(kinds=[rt.OPENED])) == 1
    assert cli.main(["research-thread", "open", "--idle", "test", "--allow-server", "outside"]) == 0
    output = capsys.readouterr()
    assert "file block list" in output.err and "next terminal join" in output.err
    core.close_research_thread(CHIEF, thread)
    with pytest.raises(HandleError, match="closed"):
        core.research_thread_allow(CHIEF, thread, "outside")
    with pytest.raises(HandleError, match="no research thread"):
        core.research_thread_allow(CHIEF, "missing", "outside")
    assert not core.store.events(kinds=[research_mcp.CHANGED])


@pytest.mark.parametrize("problem", ["shadow", "failed", "duplicate", "disabled", "unallowed", "sm", "error"])
def test_preflight_refuses_conflicts_without_details(instance, codex, inherited, monkeypatch, problem):
    cfg, core = instance
    inherited.update(notes={"command": "private-login"}, blocked={"enabled": False})
    thread = core.open_research_thread(CHIEF, "test", idle=True, allow_server="notes")["thread_id"]
    request = codex_app.AppServer.request

    def conflict(self, method, params, **kwargs):
        result = request(self, method, params, **kwargs)
        if method == "config/read" and problem == "shadow":
            servers = result["config"]["mcp_servers"]
            if rt.READ_SERVER in servers:
                servers["notes"]["command"] = "private-replacement"
        if method == "mcpServerStatus/list":
            entries = {s["name"]: s for s in result["data"]}
            if problem == "failed":
                entries["notes"]["toolsError"] = "private-login"
            if problem == "duplicate":
                result["data"].append(entries["notes"])
            if problem in ("disabled", "sm"):
                entries["blocked" if problem == "disabled" else rt.READ_SERVER]["resources"] = ["private-path"]
            if problem == "unallowed":
                result["data"].append({"name": "extra", "runtimeStatus": "connected", "tools": {}})
            if problem == "error":
                raise codex_app.AppServerError("private-login")
        return result

    monkeypatch.setattr(codex_app.AppServer, "request", conflict)
    codex.clear()
    with pytest.raises(HandleError) as exc:
        with rt.join(cfg, core.store, thread):
            pytest.fail("joined with a conflicting or unavailable server")
    assert "private-" not in str(exc.value)
    opened, = core.store.events(kinds=[rt.OPENED])
    layer = Path(opened.payload["checkout"]).parent / ".codex/config.toml"
    assert tomllib.loads(layer.read_text())["mcp_servers"]["notes"] == {"enabled": False}
    if problem == "shadow":
        assert all(m != "thread/resume" for m, _ in codex)
    if problem in ("failed", "error"):
        assert "notes" in str(exc.value) and "remove" in str(exc.value)


def test_only_personal_servers_can_change_tools_or_expose_resources():
    entry = {"name": "notes", "runtimeStatus": "connected", "tools": {"new": {}},
             "resources": ["r"], "resourceTemplates": ["t"]}
    status = {"data": [entry]}
    for name in ("new", "changed"):
        entry["tools"] = {name: {}}
        codex_permissions.check_tools(status, {}, {}, personal={"notes"})
        with pytest.raises(HandleError):
            codex_permissions.check_tools(status, {"notes": {"enabled_tools": [name]}}, {})
        with pytest.raises(HandleError):
            codex_permissions.check_tools(status, {}, {})


@CODEX
def test_wait_for_release_before_enabling_a_new_grant(instance, provider, tool_calls, fake_servers):
    cfg, core = instance
    requests, _, release = provider
    tool_calls[1] = "mcp__notes.ping", {}
    result = core.open_research_thread(CHIEF, "Waiting", "Try to read my notes")
    wait_for(lambda: requests)
    core.research_thread_allow(CHIEF, result["thread_id"], "notes")
    with terminal(result["join_command"]) as (expect, _):
        expect(b"Waiting for the first turn")
        assert not fake_servers.exists()
        release.set()
        expect(b"Findings789")
        assert fake_servers.exists()
    assert "Pong123" not in str(requests)
    assert "ping" not in fake_servers.read_text()
    assert len(core.store.events(kinds=[rt.FINISHED])) == 1


@CODEX
def test_live_join_takes_over_mcp_approvals(instance, provider, tool_calls, fake_servers):
    _, core = instance
    requests, _, release = provider
    tool_calls[1] = "mcp__notes.ping", {}
    result = core.open_research_thread(CHIEF, "Watch", "Read notes", allow_server="notes", unattended=True)
    with terminal(result["join_command"]) as (expect, send):
        expect(b"esc to interrupt")
        release.set()
        expect(b"ping")
        time.sleep(1)
        assert "ping" not in fake_servers.read_text()
        send(b"\r")
        expect(b"Findings789")
    assert "Pong123" in str(requests[-1])


def test_unattended_approval_is_bound_to_opening_grant_and_turn(instance, codex):
    cfg, core = instance
    with rt.prepare(cfg, core.store, CHIEF.actor, "Check", [], [], idle=False, servers={"outside": True}) as session:
        event, app, initialized = session
        owner = research_turn.Owner(cfg, core.store, event, app, initialized)
        params = {"threadId": event.subject, "turnId": "first", "serverName": "outside", "mode": "form",
                  "_meta": {"codex_approval_kind": "mcp_tool_call", "tool_name": "ping"},
                  "requestedSchema": {"type": "object", "properties": {}}}

        def approved(method="mcpServer/elicitation/request", **changes):
            return owner.unattended_call({"method": method, "params": params | changes}, "first")

        assert approved()
        assert not approved(threadId="other") and not approved(turnId="later")
        assert not approved(serverName=rt.READ_SERVER) and not approved(serverName="other")
        assert not approved("item/commandExecution/requestApproval")
        assert not approved(_meta=None) and not approved(mode="url")
        assert not approved(requestedSchema={"type": "object", "properties": {"secret": {"type": "string"}}})
        owner.joined = True
        assert not approved()
