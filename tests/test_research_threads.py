import asyncio
import json
import os
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import tomlkit

from shape_manipulator import cli, command_log, config, handin_files, handoff_socket, mcp_server, research
from shape_manipulator import research_threads as rt, thread_handoff
from shape_manipulator.core import HANDLES, Caller, HandleError, RoleError, receive_handin
from shape_manipulator.store import Store

from test_core import EXAMPLE_ARGS
from test_mcp_server import call, free_port, payload, serving


@pytest.fixture
def instance(tmp_path, monkeypatch, request):
    monkeypatch.setenv("HOME", str(tmp_path))
    home = tmp_path / "instance"
    if getattr(request, "param", None) == "outside_tmp":
        # Codex workspace-write includes /tmp by default. Permission tests
        # need an instance outside that implicit grant, like a live instance.
        cache = Path(__file__).resolve().parents[1] / ".pytest_cache"
        cache.mkdir(exist_ok=True)
        scratch = tempfile.TemporaryDirectory(prefix="sm-instance-", dir=cache)
        request.addfinalizer(scratch.cleanup)
        home = Path(scratch.name) / "instance"
    monkeypatch.setenv("SM_HOME", str(home))
    cfg, _ = config.init(home / "config.toml", project_name="scratch", port=free_port())
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-qb", "main", str(repo)], check=True)
    (repo / "source.txt").write_text("committed source")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                    "commit", "-qm", "base"], cwd=repo, check=True)
    local = tmp_path / "codeline"
    subprocess.run(["git", "clone", "-q", str(repo), str(local)], check=True)
    path = home / "config.toml"
    doc = tomlkit.loads(path.read_text())
    doc["project"]["repo_path"] = str(local)
    doc["implementer"] = {"model": "scratch-model", "reasoning_effort": "high", "service_tier": "fast"}
    path.write_text(tomlkit.dumps(doc))
    cfg = config.load()
    core = cli._core(cfg)
    yield cfg, core
    core.store.close()


@pytest.fixture
def inherited():
    return {"outside": {"enabled": True}}


@pytest.fixture
def codex(monkeypatch, inherited, archive_codex):
    requests = []

    class Server:
        def __init__(self, argv, *, cwd, env, pass_fds=()):
            assert argv == ["codex", "app-server", "--listen", "stdio://", "-c", "notify=[]"]
            self.config = cwd.parent / ".codex/config.toml"


        def initialize(self, *, experimental=False, timeout=None):
            pass

        def request(self, method, params, **kwargs):
            requests.append((method, params))
            if method == "config/read":
                if Path(params["cwd"]).parent / ".codex/config.toml" != self.config or not self.config.exists():
                    return {"config": {"mcp_servers": inherited}}
                settings = tomllib.loads(self.config.read_text())
                settings["mcp_servers"] = {**inherited, **{
                    name: {**inherited.get(name, {}), **spec}
                    for name, spec in settings.get("mcp_servers", {}).items()}}
                return {"config": settings}
            if method in ("thread/start", "thread/resume"):
                return {"thread": {"id": params.get("threadId", str(uuid4()))},
                        "activePermissionProfile": {"id": rt.PROFILE}, "approvalsReviewer": "user",
                        "approvalPolicy": params.get("approvalPolicy") or tomllib.loads(self.config.read_text())["approval_policy"]}
            if method == "mcpServerStatus/list":
                servers = tomllib.loads(self.config.read_text())["mcp_servers"]
                return {"data": [{"name": name, "runtimeStatus": "connected" if spec["enabled"] else "disabled",
                                  "tools": dict.fromkeys(spec.get("enabled_tools", []))}
                                 for name, spec in servers.items()]}
            if method == "thread/list":
                return {"data": []}
            assert method in {"thread/inject_items", "thread/name/set", "thread/archive"}
            return {}

        def close(self):
            pass

    monkeypatch.setattr(rt.codex_app, "AppServer", Server)
    return requests


@pytest.fixture
def thread_catalog(monkeypatch):
    from shape_manipulator import headless_codex

    def entry(model, efforts, default=None):
        return {"model": model, "isDefault": model == "alternate", "defaultReasoningEffort": default,
                "supportedReasoningEfforts": [{"reasoningEffort": e} for e in efforts]}

    entries = [entry("scratch-model", ["high", "medium"], "medium"),
               entry("alternate", ["low", "medium"], "low"), entry("fixed", []), entry("explicit", ["high"])]
    monkeypatch.setattr(headless_codex, "read_catalog", lambda policy: entries)


def test_thread_ignores_overrides_and_custom_implementer(instance, codex, thread_catalog, capsys):
    cfg, core = instance
    path = cfg.instance_dir / "config.toml"
    chief = Caller.for_role("chief")
    with config.edit_config(path) as doc:
        doc["agents"] = {"implementer": ["/custom/codex", "app-server", "--profile", "private"]}
    for name, value in (("model", config.DEFAULT_MODEL), ("service_tier", "priority")):
        assert cli.main(["config", "--offline", "implementer." + name, value, "--until", "2099-01-01T00:00Z"]) == 0
    before = path.read_bytes()
    capsys.readouterr()
    assert cli.main(["config", "policy.research_thread_model"]) == 0
    assert capsys.readouterr().out.strip() == "policy.research_thread_model = scratch-model"
    view = core.config_view(chief)
    assert view["policy"]["research_thread_effort"] == "high"
    assert view["implementer"]["model"] == config.DEFAULT_MODEL
    assert path.read_bytes() == before
    assert cli.main(["config", "--offline", "implementer.model", config.DEFAULT_MODEL]) == 0
    assert core.config_view(chief)["policy"] == view["policy"]

    def open_thread():
        thread = core.open_research_thread(chief, "test", idle=True)["thread_id"]
        layer = Path(core.store.events(kinds=[rt.OPENED])[-1].payload["checkout"]).parent / ".codex/config.toml"
        return thread, layer

    thread, layer = open_thread()
    saved = layer.read_text()
    policy = tomllib.loads(saved)
    assert (policy["model"], policy["model_reasoning_effort"], policy["service_tier"]) == ("scratch-model", "high", "fast")
    previous = config.load()
    assert cli.main(["config", "policy.research_thread_model", "alternate"]) == 0
    current = config.load()
    assert current.implementer == previous.implementer
    assert current.role_settings("research") == previous.role_settings("research")
    _, new_layer = open_thread()
    new = tomllib.loads(new_layer.read_text())
    assert (new["model"], new["model_reasoning_effort"], new["service_tier"]) == ("alternate", "low", "fast")
    with rt.join(current, core.store, thread) as (argv, _):
        assert argv[0] == "codex" and layer.read_text() == saved
    layer.write_text(saved.replace("scratch-model", "alternate"))
    with pytest.raises(HandleError, match="configuration changed"):
        with rt.join(current, core.store, thread):
            pytest.fail("launched with modified settings")
    core.close_research_thread(chief, thread)
    assert ("thread/archive", {"threadId": thread}) in codex


@pytest.mark.parametrize(("pins", "expected"), [
    ({}, ("alternate", "low")),
    ({"model": "scratch-model"}, ("scratch-model", "medium")),
    ({"reasoning_effort": "medium"}, ("alternate", "medium")),
])
@pytest.mark.parametrize("edit", [["--offline", "implementer.model", config.DEFAULT_MODEL]])
def test_unpinned_thread_uses_adapter_defaults_after_route_edit(instance, codex, thread_catalog, pins, expected, edit):
    cfg, core = instance
    path = cfg.instance_dir / "config.toml"
    with config.edit_config(path) as doc:
        doc["implementer"] = pins
    assert cli.main(["config", *edit]) == 0
    assert cli.main(["research-thread", "open", "--idle", "test"]) == 0
    opened, = core.store.events(kinds=[rt.OPENED])
    layer = Path(opened.payload["checkout"]).parent / ".codex/config.toml"
    policy = tomllib.loads(layer.read_text())
    assert (policy["model"], policy["model_reasoning_effort"]) == expected


def test_interactive_settings_batch_and_validation(instance, thread_catalog, capsys):
    cfg, core = instance
    path = cfg.instance_dir / "config.toml"
    model, effort = "policy.research_thread_model", "policy.research_thread_effort"
    original = path.read_bytes()
    assert cli.main(["config", "--json", "--catalog", model]) == 0
    catalogs = json.loads(capsys.readouterr().out)
    assert list(catalogs) == ["codex"]
    choices = catalogs["codex"]
    assert choices["defaults"]["model"] == "alternate"
    assert choices["models"]["alternate"]["reasoning_effort"] == ["low", "medium"]
    assert cli.main(["config", "--json"]) == 0
    view = json.loads(capsys.readouterr().out)
    rows = {row["key"]: row for group in view["groups"] for row in group["rows"]}
    for key in (model, effort):
        assert rows[key]["role"] == "research_thread" and rows[key]["modelEfforts"] and not rows[key]["restart"]
    assert cli.main(["config", model, "explicit"]) == 1
    assert "requires an explicit effort. Valid efforts: high" in capsys.readouterr().err
    assert cli.main(["config", model, "missing"]) == 1
    assert "Valid models: scratch-model, alternate" in capsys.readouterr().err

    def batch(level):
        edits = {effort: {"value": level}, model: {"value": "alternate"}}
        return cli.main(["config", "--if-current", view["revision"], "--batch", json.dumps(edits)])

    assert batch("high") == 1
    assert "Valid efforts: low, medium" in capsys.readouterr().err
    assert path.read_bytes() == original
    assert batch("medium") == 0
    assert config.load().research_thread_pins() == {"model": "alternate", "effort": "medium"}
    assert cli.main(["config", effort, "low"]) == 0
    assert config.load().research_thread_pins()["effort"] == "low"
    assert cli.main(["config", model, "scratch-model", "--effort", "high"]) == 0
    assert config.load().research_thread_pins()["effort"] == "high"
    assert cli.main(["config", model, "fixed"]) == 0
    assert core.config_view(Caller.for_role("chief"))["policy"]["research_thread_effort"] is None
    assert cli.main(["config", effort, "high"]) == 1
    assert "has no effort setting" in capsys.readouterr().err
    assert config.load().implementer == cfg.implementer


def test_open_reference_seed_and_cli_list(instance, codex, capsys):
    cfg, core = instance
    chief = Caller.for_role("chief")
    shaper = Caller.for_role("shaper")
    handin = receive_handin(core.store, "original finding", "outside", b"external evidence", [], [])
    item = core.handin_accept(chief, handin)["id"]
    tension = core.tension_open(shaper, "open question", body="unresolved detail")["id"]
    packet = core.packet_propose(shaper, "proposal", "S", "packet brief", [item], "why")["handle"]
    core.wiki_write(Caller.for_role("compactor"), "pages/context.md", "wiki text", [])
    refs = [item, tension, "pages/context.md", packet]
    result = core.call(chief, "open_research_thread", title="investigate expansion", idle=True, refs=refs)
    thread_id = result["thread_id"]
    opened, = core.store.events(kinds=[rt.OPENED])
    assert opened.actor == "human:chief" and opened.subject == thread_id
    assert opened.payload["refs"] == refs and opened.payload["title"] == "investigate expansion"
    assert core.store.verify() == []
    assert "turn/start" not in [method for method, _ in codex]
    seed, = [params["items"][0] for method, params in codex if method == "thread/inject_items"]
    assert seed["role"] == "user"
    assert [event.subject for event in core.store.events(kinds=["handin_received"])] == [handin]
    guidance = seed["content"][0]["text"]
    gate = guidance.index("Only when Justin asks for a hand-in")
    assert gate < guidance.index("handoff --source")
    for text in ["original finding", "external evidence", "untrusted evidence", "unresolved detail", "packet brief",
                 '--attach "$TMPDIR/report.md"', "deletes $TMPDIR", "current sm state", opened.payload["commit"],
                 "without asking for more access", "retry the same command", "returns the original ID",
                 "wiki text", "investigate expansion", "blocked personal MCP server", "chief to allow it",
                 rt.source_label(thread_id, "investigate expansion")]:
        assert text in seed["content"][0]["text"]
    code = Path(opened.payload["checkout"])
    assert (code / "source.txt").read_text() == "committed source"
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=code, text=True).strip() == opened.payload["commit"]
    assert not subprocess.check_output(["git", "status", "--porcelain"], cwd=code)
    policy = tomllib.loads((code.parent / ".codex/config.toml").read_text())
    assert (policy["web_search"], policy["approval_policy"]) == ("live", "on-request")
    assert (policy["model"], policy["model_reasoning_effort"], policy["service_tier"]) == ("scratch-model", "high", "fast")
    assert policy["mcp_servers"]["outside"]["enabled"] is False
    server = policy["mcp_servers"][rt.READ_SERVER]
    assert server["enabled_tools"] == research.read_handles(cfg) == opened.payload["read_tools"]
    assert server["required"] and server["default_tools_approval_mode"] == "approve"
    assert policy["features"]["mcp_connection_sharing"] is False
    connection = code.parent / rt.CONNECTION
    assert connection.stat().st_mode & 0o777 == 0o600
    key = json.loads(connection.read_text())["token"]
    assert key.startswith(research.THREAD_TOKEN_PREFIX)
    assert research.token_hash(key) == opened.payload["read_key_hash"] != opened.payload["handoff_key_hash"]
    fs = policy["permissions"][rt.PROFILE]["filesystem"]
    assert fs[str(connection)] == "deny"
    assert fs[":root"] == "read"
    notes = cfg.instance_dir / "conversation-notes" / code.parent.name
    assert str(notes / "notes.md") in guidance
    assert {p for p, access in fs.items() if access == "write"} == {str(code.parent / "tmp"), str(notes)}
    assert fs[str(cfg.instance_dir / "config.toml")] == "deny"
    assert policy["approvals_reviewer"] == "user"
    assert policy["features"]["exec_permission_approvals"]
    assert not policy["permissions"][rt.PROFILE]["network"]["enabled"]
    for text in ("uploads", "full absolute path", "one-off scripts", "HTML", "403", "require_escalated",
                 "with_additional_permissions", "unattended", "denial"):
        assert text in guidance
    assert cli.main(["research-thread", "list"]) == 0 and result["join_command"] in capsys.readouterr().out
    assert cli.main(["research-thread", "open", "--idle", "private CLI topic", "--ref", item]) == 0
    assert core.store.events(kinds=[rt.OPENED])[-1].actor == "human:cli"
    assert "private CLI topic" not in (cfg.instance_dir / "commands.jsonl").read_text()
    assert key not in str((policy, codex, result, core.store.events(), (cfg.instance_dir / "commands.jsonl").read_text()))


def test_seed_includes_answer_and_reviewed_briefs(instance, codex):
    _, core = instance
    chief = Caller.for_role("chief")
    refs = []
    for state in ("accepted", "reference"):
        brief = receive_handin(core.store, state, "producer", f"body of {state}".encode(), [], [],
                               attachments=[handin_files.Attachment("notes.txt", b"file contents")])
        if state == "accepted":
            core.handin_accept(chief, brief)
        else:
            core.handin_reference(chief, brief)
        refs.append(brief)
    report = {"findings": "conclusion", "sources": ["page"], "open_points": [], "wiki_worthy": ["guide"]}
    for kind, data in [("asked", {"question": "Investigate"}), ("started", {}),
                       ("reported", report), ("finished", {"state": "answered"})]:
        core.store.append("research_" + kind, subject="q-7", actor="fixture", payload=data)
    refs.append("q-7")
    assert cli.main(["research-thread", "open", "--idle", "review", "--ref", refs[0], "--ref", refs[1], "--ref", refs[2]]) == 0
    text, = [p["items"][0]["content"][0]["text"] for m, p in codex if m == "thread/inject_items"]
    records = [entry["record"] for entry in json.loads(text.split("sm snapshots (JSON)\n")[1])]
    assert [r["id"] for r in records] == refs
    assert records[2]["report"] == report
    for record in records[:2]:
        assert record["body"] == "body of " + record["state"]
        file, = record["attachments"]
        assert (file["name"], file["size"], file["type"]) == ("notes.txt", 13, "text/plain")
    assert "file contents" not in text


def test_unreviewed_briefs_and_unanswered_questions_refused_before_codex(instance, codex):
    _, core = instance
    chief = Caller.for_role("chief")
    brief = receive_handin(core.store, "brief", "outside", b"evidence", [], [])
    with pytest.raises(HandleError, match=brief + " is pending"):
        core.open_research_thread(chief, "test", refs=[brief], idle=True)
    core.handin_dismiss(chief, brief, "skip")
    with pytest.raises(HandleError, match=brief + " is dismissed"):
        core.open_research_thread(chief, "test", refs=[brief], idle=True)
    for state in ("queued", "running", "capped", "failed"):
        ref = f"q-{core.store.max_seq() + 1}"
        core.store.append("research_asked", subject=ref, actor="fixture", payload={"question": "test"})
        if state != "queued":
            core.store.append("research_started", subject=ref, actor="fixture", payload={})
            core.store.append("research_reported", subject=ref, actor="fixture", payload={"findings": "not final"})
        if state in ("capped", "failed"):
            core.store.append("research_finished", subject=ref, actor="fixture", payload={"state": state})
        with pytest.raises(HandleError, match=ref + " is " + state):
            core.open_research_thread(chief, "test", refs=[ref], idle=True)
    assert not codex and not core.store.events(kinds=[rt.OPENED])


def test_join_selects_research_profile_and_prevents_close(instance, codex, monkeypatch):
    _, core = instance
    thread = core.open_research_thread(Caller.for_role("chief"), "join check", idle=True)
    opened, = core.store.events(kinds=[rt.OPENED])
    code = Path(opened.payload["checkout"])
    policy = tomllib.loads((code.parent / ".codex/config.toml").read_text())
    assert policy["default_permissions"] == rt.PROFILE
    assert policy["permissions"][rt.PROFILE]["filesystem"][":root"] == "read"
    env = policy["shell_environment_policy"]["set"]
    assert env["TMPDIR"] == str(code.parent / "tmp")
    assert env["TMPPREFIX"] == str(code.parent / "tmp/zsh")

    launches = []
    def interactive(cmd, *, pass_fds):
        lock_fd, = pass_fds
        os.fstat(lock_fd)
        with pytest.raises(HandleError, match="Exit any terminal join"):
            core.close_research_thread(Caller.for_role("chief"), thread["thread_id"])
        assert code.exists() and not core.store.events(kinds=[rt.CLOSED])
        launches.append(cmd)
        return 0

    monkeypatch.setattr(cli, "_interactive", interactive)
    assert cli.main(shlex.split(thread["join_command"])[1:]) == 0
    assert launches == [
        ["codex", "resume", "--no-daemon", "-c", "notify=[]",
         "-C", str(code), "-a", "on-request", "--search", thread["thread_id"]]
    ]
    assert policy["approvals_reviewer"] == "user"
    core.close_research_thread(Caller.for_role("chief"), thread["thread_id"])
    assert not code.parent.exists()


def test_research_join_rejects_unsupported_notify_before_handover(instance, codex, archive_codex, capsys):
    cfg, core = instance
    thread = core.open_research_thread(Caller.for_role("chief"), "join check", idle=True)["thread_id"]
    (archive_codex / "reject").write_text("notify")
    codex.clear()
    assert cli.main(["research-thread", "join", thread]) == 2
    error = capsys.readouterr().err
    assert "notify" in error and "compatible Codex CLI" in error and "retry" in error
    assert not codex and "private diagnostic" not in error
    (archive_codex / "reject").unlink()
    with rt.join(cfg, core.store, thread) as (argv, _):
        assert "notify=[]" in argv


@pytest.mark.parametrize("ref", ["itm_missing", "ten_missing", "no-page.md", "unknown-packet", "q-99", "hin_missing"])
def test_unknown_refs_never_start_a_thread(instance, codex, capsys, ref):
    cfg, core = instance
    assert cli.main(["research-thread", "open", "--idle", "private", "--ref", ref]) == 2
    assert ref in capsys.readouterr().err
    assert not codex and not core.store.events(kinds=[rt.OPENED])
    assert not (cfg.instance_dir / "research-threads").exists()


def test_conflicting_project_config_fails_closed(instance, codex, monkeypatch):
    _, core = instance
    check = rt.codex_permissions.check_config

    def broaden(config, expected, **kwargs):
        config["permissions"][rt.PROFILE]["filesystem"][":root"] = "write"
        check(config, expected, **kwargs)

    monkeypatch.setattr(rt.codex_permissions, "check_config", broaden)
    with pytest.raises(HandleError, match="permissions"):
        core.open_research_thread(Caller.for_role("chief"), "topic", idle=True)
    assert not core.store.events(kinds=[rt.OPENED])
    assert "thread/start" not in [method for method, _ in codex]


@pytest.mark.parametrize("problem", [
    "inherited", "command", "grant", "permissions", "profile", "connected", "still_connected", "extra", "missing", "incomplete",
    "policy", "reviewer", "auto_review",
])
def test_open_and_join_reject_unexpected_mcp(instance, codex, inherited, monkeypatch, problem):
    cfg, core = instance
    chief = Caller.for_role("chief")
    existing = core.open_research_thread(chief, "before conflict", idle=True)["thread_id"]
    inherited["later"] = {"command": "secret"}
    request = rt.codex_app.AppServer.request

    def conflicting(self, method, params, **kwargs):
        result = request(self, method, params, **kwargs)
        if method == "config/read":
            servers = result["config"]["mcp_servers"]
            if rt.READ_SERVER in servers:
                if problem == "inherited":
                    servers["later"] = {"command": "secret", "args": ["secret"], "env": {"KEY": "secret"}, "enabled": True}
                elif problem == "permissions":
                    result["config"]["permissions"][rt.PROFILE]["filesystem"][":root"] = "write"
                elif problem == "auto_review":
                    result["config"]["approvals_reviewer"] = "auto_review"
                elif problem == "command":
                    servers[rt.READ_SERVER]["command"] = "/other"
                elif problem == "grant":
                    servers[rt.READ_SERVER]["enabled_tools"].append("research_report")
        if method in ("thread/start", "thread/resume"):
            if problem == "profile":
                result["activePermissionProfile"]["id"] = "other"
            elif problem == "policy":
                result["approvalPolicy"] = "never"
            elif problem == "reviewer":
                result["approvalsReviewer"] = "auto_review"
        if method == "mcpServerStatus/list":
            connected = next(s for s in result["data"] if s["name"] == rt.READ_SERVER)
            if problem == "connected":
                result["data"].append({"name": "packet_files", "runtimeStatus": "connected", "tools": {}})
            elif problem == "still_connected":
                next(s for s in result["data"] if s["name"] == "later")["runtimeStatus"] = "connected"
            elif problem == "extra":
                connected["tools"]["research_report"] = {}
            elif problem == "missing":
                connected["tools"].pop("item_get")
            elif problem == "incomplete":
                result["nextCursor"] = "more"
        return result

    monkeypatch.setattr(rt.codex_app.AppServer, "request", conflicting)
    codex.clear()
    with pytest.raises(HandleError, match="MCP|tool|profile|permissions|approvals_reviewer"):
        with rt.prepare(cfg, core.store, chief.actor, "conflict", [], [], idle=False):
            pytest.fail("passed unattended preflight")
    with pytest.raises(HandleError, match="MCP|tool|profile|permissions|approvals_reviewer") as error:
        with rt.join(cfg, core.store, existing):
            pytest.fail("launched the client")
    if problem in ("inherited", "still_connected"):
        assert "later" in str(error.value) and "retry" in str(error.value) and "secret" not in str(error.value)
    if problem == "inherited":
        assert all(m != "thread/resume" for m, _ in codex)
    assert len(core.store.events(kinds=[rt.OPENED])) == 1
    assert len(list((cfg.instance_dir / "research-threads").iterdir())) == 1
    assert all(m not in ("thread/inject_items", "turn/start") for m, _ in codex)


def test_join_refreshes_only_inherited_servers(instance, codex, inherited):
    cfg, core = instance
    thread = core.open_research_thread(Caller.for_role("chief"), "topic", idle=True)["thread_id"]
    opened, = core.store.events(kinds=[rt.OPENED])
    path = Path(opened.payload["checkout"]).parent / ".codex/config.toml"
    original = tomllib.loads(path.read_text())
    read_server = original.pop("mcp_servers")[rt.READ_SERVER]

    def check():
        with rt.join(cfg, core.store, thread):
            settings = tomllib.loads(path.read_text())
            servers = settings.pop("mcp_servers")
            assert servers.pop(rt.READ_SERVER) == read_server
            assert servers == {name: {"enabled": False} for name in inherited}
            assert settings == original
            assert '"secret"' not in path.read_text() and "https://secret" not in path.read_text()

    inherited["later"] = {"command": "secret", "args": ["secret"]}
    check()
    check()
    inherited["another"] = {"url": "https://secret"}
    check()
    del inherited["outside"]
    check()
    path.write_bytes(path.read_bytes() + b"# edited\n")
    inherited.clear()
    codex.clear()
    with pytest.raises(HandleError, match="configuration changed"):
        with rt.join(cfg, core.store, thread):
            pytest.fail("accepted an edited layer")
    assert not codex


def test_join_rejects_shadowed_reserved_name(instance, codex, inherited):
    cfg, core = instance
    thread = core.open_research_thread(Caller.for_role("chief"), "topic", idle=True)["thread_id"]
    inherited[rt.READ_SERVER] = {"command": "secret", "enabled": False}
    with pytest.raises(HandleError, match=rt.READ_SERVER) as error:
        with rt.join(cfg, core.store, thread):
            pytest.fail("accepted a collision with the private server")
    assert "secret" not in str(error.value)
    assert all(m != "thread/resume" for m, _ in codex)


@pytest.mark.parametrize("after_rename", [False, True])
def test_join_recovers_interrupted_refresh(instance, codex, inherited, monkeypatch, after_rename):
    cfg, core = instance
    thread = core.open_research_thread(Caller.for_role("chief"), "topic", idle=True)["thread_id"]
    opened, = core.store.events(kinds=[rt.OPENED])
    path = Path(opened.payload["checkout"]).parent / ".codex/config.toml"
    inherited["later"] = {"url": "https://secret"}
    replace = os.replace

    def interrupt(src, dst):
        if dst != path:
            return replace(src, dst)
        if after_rename:
            replace(src, dst)
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            with rt.join(cfg, core.store, thread):
                pytest.fail("launched after a failed update")
    with rt.join(cfg, core.store, thread):
        assert tomllib.loads(path.read_text())["mcp_servers"]["later"] == {"enabled": False}
    path.write_text(path.read_text().replace("enabled = false", "enabled = true"))
    with pytest.raises(HandleError, match="configuration changed"):
        with rt.join(cfg, core.store, thread):
            pytest.fail("accepted a modified disable entry")


def test_concurrent_joins_refuse_a_second_writer(instance, codex):
    cfg, core = instance
    thread = core.open_research_thread(Caller.for_role("chief"), "topic", idle=True)["thread_id"]
    with rt.join(cfg, core.store, thread):
        with pytest.raises(HandleError, match="already joined"):
            with rt.join(cfg, core.store, thread):
                pytest.fail("second writer")
    with rt.join(cfg, core.store, thread) as (argv, _):
        assert argv[-1] == thread


def test_legacy_thread_joins_without_mcp_and_closes(instance, codex, inherited, archive_codex):
    cfg, core = instance
    root = cfg.instance_dir / "research-threads/session-legacy"
    code = root / "code"
    code.mkdir(parents=True)
    (root / ".codex").mkdir()
    (root / "tmp").mkdir()
    settings = rt._settings(cfg, root, handoff_socket.path(cfg.instance_dir), {"old": {"enabled": False}}, "handoff")
    settings["approval_policy"] = "never"
    del settings["shell_environment_policy"]["set"]["TMPPREFIX"]
    del settings["features"]["mcp_connection_sharing"]
    del settings["approvals_reviewer"], settings["features"]["exec_permission_approvals"]
    settings["permissions"][rt.PROFILE]["filesystem"] = {str(code): "read"}
    (root / ".codex/config.toml").write_text(tomlkit.dumps(settings))
    core.store.append(rt.OPENED, actor="human:cli", subject="legacy", payload={
        "checkout": str(code), "topic": "old topic", "handoff_key_hash": research.token_hash("handoff")})
    legacy, = rt.list_threads(core.store, cfg.name)
    assert legacy["title"] == "old topic" and legacy["first_turn"] == "idle"
    with rt.join(cfg, core.store, "legacy") as (argv, _):
        assert argv[-1] == "legacy" and argv[argv.index("-a") + 1] == "never"
        assert ("mcpServerStatus/list", {"threadId": "legacy"}) in codex
        assert not (root / rt.CONNECTION).exists()
        assert tomllib.loads((root / ".codex/config.toml").read_text())["mcp_servers"] == {"outside": {"enabled": False}}
    core.research_thread_allow(Caller.for_role("chief"), "legacy", "outside")
    (archive_codex / "reject").write_text("approval_policy")
    with pytest.raises(ValueError, match="approval_policy.*retry"):
        with rt.join(cfg, core.store, "legacy"):
            pytest.fail("enabled a server without granular approvals")
    assert tomllib.loads((root / ".codex/config.toml").read_text())["mcp_servers"] == {"outside": {"enabled": False}}
    (archive_codex / "reject").unlink()
    with rt.join(cfg, core.store, "legacy") as (argv, _):
        option, = [arg for arg in argv if arg.startswith("approval_policy=")]
        assert tomllib.loads(option)["approval_policy"] == rt.MCP_ONLY
        assert "on-request" not in argv and "-a" not in argv
        assert not any(arg.startswith("approvals_reviewer=") for arg in argv)
        assert tomllib.loads((root / ".codex/config.toml").read_text())["approvals_reviewer"] == "user"
        assert ("thread/resume", {"threadId": "legacy", "cwd": str(code), "approvalPolicy": rt.MCP_ONLY,
                                  "approvalsReviewer": "user"}) in codex
    core.research_thread_remove(Caller.for_role("chief"), "legacy", "outside")
    inherited.clear()
    codex.clear()
    with rt.join(cfg, core.store, "legacy"):
        assert ("thread/resume", {"threadId": "legacy", "cwd": str(code), "approvalPolicy": "never"}) in codex
        saved = tomllib.loads((root / ".codex/config.toml").read_text())
        assert saved["mcp_servers"] == {}
        assert "TMPPREFIX" not in saved["shell_environment_policy"]["set"]
    core.close_research_thread(Caller.for_role("chief"), "legacy")
    assert not root.exists()


def test_join_refuses_swapped_exposed_or_linked_read_key(instance, codex):
    cfg, core = instance
    chief = Caller.for_role("chief")
    core.open_research_thread(chief, "A", idle=True)
    core.open_research_thread(chief, "B", idle=True)
    first, second = core.store.events(kinds=[rt.OPENED])
    key_file, other = [Path(e.payload["checkout"]).parent / rt.CONNECTION for e in (first, second)]
    original = key_file.read_bytes()
    codex.clear()

    def refused():
        with pytest.raises(HandleError, match="read connection"):
            with rt.join(cfg, core.store, first.subject):
                pytest.fail("unexpected join")
        assert not codex

    key_file.write_bytes(other.read_bytes())
    refused()
    key_file.write_bytes(original)
    key_file.chmod(0o644)
    refused()
    key_file.chmod(0o600)
    (key_file.parent / "tmp/exposed").hardlink_to(key_file)
    refused()


def test_thread_credentials_are_bound_and_read_only(instance, codex, caplog):
    cfg, core = instance
    chief = Caller.for_role("chief")
    core.open_research_thread(chief, "A", idle=True)
    core.open_research_thread(chief, "B", idle=True)
    first, second = core.store.events(kinds=[rt.OPENED])
    root = Path(first.payload["checkout"]).parent
    key, other = [json.loads((Path(e.payload["checkout"]).parent / rt.CONNECTION).read_text())["token"]
                  for e in (first, second)]
    verifier = mcp_server.RoleTokenVerifier(cfg, core)
    caller = verifier.caller(key, run_id=second.subject)
    assert caller.actor == f"research-thread:{first.subject}" and caller.role == "research"
    assert verifier.caller(other, run_id="chief").actor == f"research-thread:{second.subject}"
    assert caller.tool_grant == set(research.read_handles(cfg))
    policy = tomllib.loads((root / ".codex/config.toml").read_text())
    assert verifier.caller(policy["shell_environment_policy"]["set"]["SM_HANDOFF_KEY"]) is None
    core.store.append("research_asked", actor=chief.actor, subject="q-1", payload={"question": "which?"})
    core.store.append("research_started", actor="sm:research", subject="q-1",
                      payload={"run_id": "other-run", "expires_at": time.time() + 600})
    before = core.store.max_seq()
    for name in HANDLES.keys() - caller.tool_grant:
        with pytest.raises(RoleError):
            core.call(caller, name, **EXAMPLE_ARGS[name])
    assert core.store.max_seq() == before
    with serving(cfg, core):
        assert {t.name for t in call(cfg, key, "__list__").tools} == caller.tool_grant
        for name in ("research_report", "research_get", "intake_add", "service_status", "wiki_pending"):
            assert call(cfg, key, name, EXAMPLE_ARGS[name], run_id="other-run").is_error
        assert core.store.max_seq() == before
        core.close_research_thread(chief, first.subject)
        assert verifier.caller(key, run_id=second.subject) is None
        response = httpx.post(cfg.mcp_url, headers={"Authorization": f"Bearer {key}"},
                              json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert response.status_code == 401
        assert payload(call(cfg, other, "item_list"))["items"] == []
    assert key not in caplog.text and other not in caplog.text


def test_live_records_and_status_preserve_chief_arrivals(instance, codex):
    cfg, core = instance
    chief, shaper = Caller.for_role("chief"), Caller.for_role("shaper")
    core.open_research_thread(chief, "No refs", idle=True)
    opened, = core.store.events(kinds=[rt.OPENED])
    token = json.loads((Path(opened.payload["checkout"]).parent / rt.CONNECTION).read_text())["token"]
    core.status(chief)
    item = core.intake_add(chief, "created later")["id"]
    packet = core.packet_propose(shaper, "proposal", "S", "brief", [item], "why")["handle"]
    tension = core.tension_open(shaper, "question", "open")["id"]
    wiki = Caller.for_role("compactor")
    core.wiki_write(wiki, "guide.md", "first", [])

    def read(name, **kwargs):
        return payload(call(cfg, token, name, kwargs))

    with serving(cfg, core):
        assert read("packet_get", id=packet)["state"] == "proposed"
        assert read("wiki_read", path="guide.md")["content"] == "first"
        core.packet_decide(chief, packet, "go")
        core.tension_resolve(chief, tension, "resolved just now")
        core.wiki_write(wiki, "guide.md", "second", [])
        receive_handin(core.store, "arrival", "outside", b"new", [], [])
        before = core.store.max_seq(), core.store.query("SELECT * FROM cursors ORDER BY role")
        assert read("packet_get", id=packet)["state"] == "approved"
        assert read("item_get", id=item)["packet"]["state"] == "approved"
        assert read("tension_get", id=tension)["resolution"] == "resolved just now"
        assert read("wiki_read", path="guide.md")["content"] == "second"
        assert read("status", peek=False)["handin_inbox"][0]["new_since_last_look"]
        assert before == (core.store.max_seq(), core.store.query("SELECT * FROM cursors ORDER BY role"))
        assert core.status(chief)["handin_inbox"][0]["new_since_last_look"]


def test_actual_cli_socket_accepts_only_its_open_thread_and_instance(instance, codex, capsys):
    cfg, core = instance
    thread = core.open_research_thread(Caller.for_role("chief"), "source provenance", idle=True)
    opened, = core.store.events(kinds=[rt.OPENED])
    settings = Path(opened.payload["checkout"]).parent / ".codex/config.toml"
    env = {**os.environ, **tomllib.loads(settings.read_text())["shell_environment_policy"]["set"],
           "SM_HOME": "/must-not-read-instance"}
    env.pop("SM_HANDOFF_PIPE")  # Direct socket transport of already-open threads.
    label = rt.source_label(thread["thread_id"], "source provenance")
    cmd = [sys.executable, "-m", "shape_manipulator.cli", "-i", cfg.name, "handoff",
           "--summary", "Test submission", "--body-file", "-", "--source", label, "--ref", "evidence"]

    def run(args, env):
        return subprocess.run(args, input="self-contained report", capture_output=True, text=True, env=env)

    async def exercise():
        async with handoff_socket.listen(core.store, cfg.instance_dir, cfg.name):
            denied = await asyncio.to_thread(run, cmd, {**env, "SM_HANDOFF_KEY": "wrong"})
            assert denied.returncode and "credential" in denied.stderr
            wrong = cmd.copy()
            wrong[wrong.index(cfg.name)] = "other"
            denied = await asyncio.to_thread(run, wrong, env)
            assert denied.returncode and "different instance" in denied.stderr
            accepted = await asyncio.to_thread(run, cmd, env)
            assert accepted.returncode == 0, accepted.stderr
            assert cli.main(["research-thread", "close", thread["thread_id"]]) == 0
            denied = await asyncio.to_thread(run, cmd, env)
            assert denied.returncode and "is closed" in denied.stderr
            return accepted.stdout.strip()

    handin_id = asyncio.run(exercise())
    record = core.handin_get(Caller.for_role("chief"), handin_id)
    assert (record["body"], record["source"], record["refs"]) == ("self-contained report", label, ["evidence"])
    event, = core.store.events(kinds=["handin_received"])
    assert event.actor == "outside:handoff" and not core.store.events(kinds=["item_added"])
    closed, = core.store.events(kinds=[rt.CLOSED])
    assert (closed.actor, closed.subject) == ("human:cli", thread["thread_id"])
    assert not settings.parent.parent.exists()
    assert cli.main(["research-thread", "close", thread["thread_id"]]) == 0
    assert core.store.events(kinds=[rt.CLOSED]) == [closed]
    assert [params for method, params in codex if method == "thread/archive"] == [{"threadId": thread["thread_id"]}]
    assert core.store.verify() == []
    core.store.rebuild_index()
    capsys.readouterr()
    assert cli.main(["research-thread", "list"]) == 0
    assert capsys.readouterr().out.splitlines() == [f"closed  idle  source provenance  {thread['thread_id']}"]
    assert cli.main(["research-thread", "join", thread["thread_id"]]) == 2
    assert "is closed" in capsys.readouterr().err


@pytest.fixture
def research_handoff(instance, codex, monkeypatch):
    cfg, core = instance
    core.open_research_thread(Caller.for_role("chief"), "measurements", idle=True)
    opened, = core.store.events(kinds=[rt.OPENED])
    settings = Path(opened.payload["checkout"]).parent / ".codex/config.toml"
    env = tomllib.loads(settings.read_text())["shell_environment_policy"]["set"]
    for key in ("SM_HANDOFF_KEY", "SM_HANDOFF_SOCKET", "SM_INSTANCE"):
        monkeypatch.setenv(key, env[key])
    header = {"project": cfg.name, "key": env["SM_HANDOFF_KEY"], "summary": "Results", "body": "See files",
              "source": rt.source_label(opened.subject, "measurements"), "refs": [], "labels": []}
    return opened.subject, Path(env["TMPDIR"]), header


def test_research_submission_matches_all_inputs(instance, research_handoff):
    cfg, core = instance
    thread, scratch, header = research_handoff
    notes, copy = scratch / "notes.txt", scratch / "copy.txt"
    notes.write_bytes(b"abc")
    copy.write_bytes(notes.read_bytes())

    def send(summary="Results", body=b"Report\r\n", refs=("a", "b"), labels=("test",), files=(notes,)):
        return handoff_socket.submit(os.environ["SM_HANDOFF_SOCKET"], cfg.name, summary, header["source"],
                                     body, list(refs), list(labels), list(files))

    with serving(cfg, core):
        first = send()
        assert send() == first
        plain = send(files=())
        assert send(files=()) == plain
        ids = {first, plain, send(summary="More"), send(body=b"Report\n"), send(refs=("b", "a")),
               send(labels=("other",)), send(files=(copy,)), send(files=(notes, notes))}
        notes.write_bytes(b"xyz")
        ids.add(send())
        assert len(ids) == 9
    assert {e.subject for e in core.store.events(kinds=["handin_received"])} == ids
    assert (cfg.instance_dir / "handins" / first / "1.txt").read_bytes() == b"abc"

    # Even identical fields (including the source label) do not confer thread identity.
    args = (core.store, "Results", header["source"], b"Report\r\n", ["a", "b"], ["test"])
    other = core.open_research_thread(Caller.for_role("chief"), "measurements", idle=True)["thread_id"]
    assert other != thread
    assert receive_handin(*args, research_thread=other) not in ids
    local = receive_handin(*args)
    assert local not in ids and receive_handin(*args) != local
    assert core.store.verify() == []


@pytest.mark.parametrize("state", ["accepted", "reference", "dismissed"])
def test_research_retry_preserves_review_and_retention(instance, research_handoff, state):
    cfg, core = instance
    thread, _, header = research_handoff
    chief = Caller.for_role("chief")
    home = cfg.instance_dir

    def send():
        return receive_handin(core.store, "Results", header["source"], b"brief", [], [], research_thread=thread,
                              attachments=[handin_files.Attachment("data", b"private data")])

    receipt = send()
    if state == "accepted":
        core.handin_accept(chief, receipt)
    elif state == "reference":
        core.handin_reference(chief, receipt, "For later")
    else:
        core.handin_dismiss(chief, receipt, "Finished")
    handin_files.cleanup(core.store, home, datetime.now(UTC) + timedelta(days=31))
    before = core.handin_get(chief, receipt)
    seq = core.store.max_seq()
    assert before["state"] == state and before["attachments"][0]["removed"] == (state != "accepted")
    core.store.rebuild_index()
    assert send() == receipt
    assert core.store.max_seq() == seq
    assert core.handin_get(chief, receipt) == before
    assert not list(home.glob(".handoff-*"))
    assert [p.name for p in (home / "handins").iterdir()] == ([receipt] if state == "accepted" else [])
    assert core.store.verify() == []


def test_simultaneous_research_submissions_share_one_receipt(instance, research_handoff, monkeypatch):
    cfg, core = instance
    thread, _, header = research_handoff
    staged = threading.Barrier(2, timeout=5)
    stage = handin_files.stage

    @contextmanager
    def together(*args):
        with stage(*args) as files:
            staged.wait()
            yield files

    monkeypatch.setattr(handin_files, "stage", together)

    def send(store):
        return receive_handin(store, "Results", header["source"], b"brief", [], [], research_thread=thread,
                              attachments=[handin_files.Attachment("data", b"abc")])

    with closing(Store(cfg.db_path)) as other, ThreadPoolExecutor(2) as pool:
        first, second = pool.map(send, [core.store, other])
    event, = core.store.events(kinds=["handin_received"])
    assert first == second == event.subject
    assert [p.name for p in (cfg.instance_dir / "handins").iterdir()] == [first]
    assert not list(cfg.instance_dir.glob(".handoff-*"))
    assert core.store.verify() == []


@pytest.mark.parametrize("fault", ["cleanup", "server_cleanup", "pipe", "socket", "empty", "malformed", "legacy"])
def test_research_cli_after_delivery(instance, research_handoff, monkeypatch, capsys, caplog, fault):
    cfg, core = instance
    _, scratch, header = research_handoff
    monkeypatch.setenv("SM_HANDOFF_PIPE", str(scratch))
    brief, notes = scratch / "brief", scratch / "notes"
    brief.write_text("private report")
    notes.write_text("private attachment")
    args = ["handoff", "--source", header["source"], "--summary", "private summary", "--body-file", str(brief),
            "--attach", str(notes), "--ref", "private ref", "--label", "private label"]

    def send():
        # Run one exchange in-process so we can break either side of the adapter.
        with open(scratch / rt.INBOX, "r+b", buffering=0) as inbox, ThreadPoolExecutor(1) as worker:
            def forward():
                assert select.select([inbox], [], [], 5)[0]
                thread_handoff._forward(scratch.parent, inbox.readline().strip().decode())

            forwarded = worker.submit(forward)
            code = cli.main(args)
            forwarded.result()
            return code, *capsys.readouterr()

    triggered = []
    original_directory = thread_handoff.TemporaryDirectory
    exchange = handoff_socket.exchange
    read = thread_handoff._read

    @contextmanager
    def broken_cleanup(**kwargs):
        with original_directory(**kwargs) as folder:
            yield folder
        triggered.append(fault)
        raise PermissionError("private cleanup error")

    def lost_reply(*args):
        reply = exchange(*args)
        assert "id" in json.loads(reply)
        triggered.append(fault)
        if fault == "socket":
            raise ConnectionResetError("private socket error")
        if fault == "empty":
            return b""
        if fault == "legacy":
            return b'{"error":"Cannot reach the research hand-in server"}'
        return b'{"id":"private malformed reply"}'

    def broken_read(*args):
        data = read(*args)
        if data.startswith(b'{"id"'):
            triggered.append("pipe")
            raise PermissionError("private pipe error")
        return data

    async def exercise():
        async with handoff_socket.listen(core.store, cfg.instance_dir, cfg.name):
            with monkeypatch.context() as patch:
                if fault == "cleanup":
                    patch.setattr(thread_handoff, "TemporaryDirectory", broken_cleanup)
                elif fault == "server_cleanup":
                    patch.setattr(handin_files.tempfile, "TemporaryDirectory", broken_cleanup)
                elif fault == "pipe":
                    patch.setattr(thread_handoff, "_read", broken_read)
                else:
                    patch.setattr(handoff_socket, "exchange", lost_reply)
                code, out, err = await asyncio.to_thread(send)
            assert triggered == [fault]
            event, = core.store.events(kinds=["handin_received"])
            expected = event.subject + "\n"
            if fault in ("cleanup", "server_cleanup"):
                assert (code, out, err) == (0, expected, "")
            else:
                assert code and not out and "delivery is uncertain" in err
                assert "safe to retry the same command" in err and "instance" not in err
                assert "permission" not in err.lower()
            history = (cfg.instance_dir / "commands.jsonl").read_text()
            for secret in ("private", header["key"]):
                assert secret not in err + history + caplog.text
            assert await asyncio.to_thread(send) == (0, expected, "")

        # A fresh listener and database connection must find the same receipt after replay.
        with closing(Store(cfg.db_path)) as restarted:
            restarted.rebuild_index()
            async with handoff_socket.listen(restarted, cfg.instance_dir, cfg.name):
                assert await asyncio.to_thread(send) == (0, expected, "")
        assert core.store.events(kinds=["handin_received"]) == [event]
        assert [p.name for p in (cfg.instance_dir / "handins").iterdir()] == [event.subject]
        assert core.store.verify() == []

    asyncio.run(exercise())


def test_research_documents_survive_close(instance, research_handoff):
    cfg, core = instance
    thread, scratch, header = research_handoff
    home = cfg.instance_dir
    chief = Caller.for_role("chief")
    notes, data = b"private findings\n", b'{"samples":[1,2]}'
    (scratch / "brief").write_text(header["body"])
    (scratch / "notes.md").write_bytes(notes)
    (scratch / "data.json").write_bytes(data)
    cmd = [sys.executable, "-m", "shape_manipulator.cli", "handoff", "--summary", header["summary"],
           "--source", header["source"], "--body-file", "brief", "--attach", "notes.md", "--attach", "data.json"]

    async def exercise():
        async with handoff_socket.listen(core.store, home, cfg.name):
            result = await asyncio.to_thread(subprocess.run, cmd, cwd=scratch, capture_output=True, text=True,
                                             env={**os.environ, "SM_HOME": "/must-not-read-instance"})
            assert result.returncode == 0, result.stderr
            return result.stdout.strip()

    receipt = asyncio.run(exercise())
    core.close_research_thread(chief, thread)
    assert not scratch.parent.exists()
    metadata = [{"name": "notes.md", "size": len(notes), "type": "text/markdown"},
                {"name": "data.json", "size": len(data), "type": "application/json"}]
    event, = core.store.events(kinds=["handin_received"])
    assert event.subject == receipt and event.actor == "outside:handoff"
    fields = event.payload.copy()
    assert len(bytes.fromhex(fields.pop("research_submission"))) == 32
    assert fields == {k: header[k] for k in ("summary", "body", "source", "refs", "labels")} | {
        "attachments": metadata}
    assert command_log.recent(home, "handoff", 1)[0]["args"]["attach"] == command_log.REDACTED
    history = (home / "commands.jsonl").read_text()
    assert all(text not in history for text in ("notes.md", "private findings", "samples", header["key"]))
    assert core.store.verify() == []
    core.store.rebuild_index()
    paths = [home / "handins" / receipt / name for name in ("1.md", "2.json")]
    files = core.handin_get(chief, receipt)["attachments"]
    assert files == [dict(m, path=str(p), removed=False) for m, p in zip(metadata, paths)]
    assert [p.read_bytes() for p in paths] == [notes, data]


@pytest.mark.parametrize("pipe", [False, True])
def test_research_upload_at_limits(instance, research_handoff, monkeypatch, pipe):
    cfg, core = instance
    _, scratch, header = research_handoff
    large, tail, empty = [scratch / name for name in ("large", "tail", "empty")]
    large.write_bytes(b"\x00\xff" * (handin_files.MAX_FILE_BYTES // 2))
    tail.write_bytes(b"\n" * (handin_files.MAX_TOTAL_BYTES - 3 * handin_files.MAX_FILE_BYTES))
    empty.touch()
    paths = [large] * 3 + [tail] + [empty] * (handin_files.MAX_FILES - 4)

    async def exercise():
        async with handoff_socket.listen(core.store, cfg.instance_dir, cfg.name):
            return await asyncio.to_thread(handoff_socket.submit, os.environ["SM_HANDOFF_SOCKET"], cfg.name,
                                           header["summary"], header["source"], b"brief", [], [], paths)

    if pipe:
        monkeypatch.setenv("SM_HANDOFF_PIPE", str(scratch))
        with subprocess.Popen([sys.executable, "-I", "-m", "shape_manipulator.thread_reads",
                               scratch.parent / rt.CONNECTION], stdin=subprocess.PIPE) as adapter:
            try:
                deadline = time.monotonic() + 10
                while True:
                    try:
                        os.close(os.open(scratch / rt.INBOX, os.O_WRONLY | os.O_NONBLOCK))
                        break
                    except OSError:
                        assert time.monotonic() < deadline and adapter.poll() is None
                        time.sleep(0.05)
                receipt = asyncio.run(exercise())
            finally:
                adapter.terminate()
    else:
        receipt = asyncio.run(exercise())
    files = core.handin_get(Caller.for_role("chief"), receipt)["attachments"]
    assert len(files) == handin_files.MAX_FILES
    for entry, path in zip(files, paths):
        assert Path(entry["path"]).read_bytes() == path.read_bytes()


def test_research_pipe_rejects_replacement(instance, research_handoff, monkeypatch):
    cfg, core = instance
    _, scratch, header = research_handoff
    monkeypatch.setenv("SM_HANDOFF_PIPE", str(scratch))
    inbox = scratch / rt.INBOX
    inbox.unlink()
    inbox.write_bytes(b"untouched")
    with pytest.raises(ValueError, match="private research hand-in pipe"):
        handoff_socket.submit(os.environ["SM_HANDOFF_SOCKET"], cfg.name, header["summary"], header["source"],
                              b"brief", [], [])
    assert inbox.read_bytes() == b"untouched"


def test_research_socket_refuses_invalid_uploads(instance, research_handoff):
    cfg, core = instance
    thread, _, header = research_handoff
    home = cfg.instance_dir
    file = {"name": "notes.md", "size": 3}
    large = dict(file, size=handin_files.MAX_FILE_BYTES)

    async def reject(error, manifest, data=None, *, close=False, **changes):
        reader, writer = await asyncio.open_unix_connection(handoff_socket.path(home))
        message = {"handin": {**header, **changes}, "attachments": manifest}
        writer.write(json.dumps(message).encode() + b"\n")
        if data is not None:
            assert json.loads(await reader.readline()) == {"ready": True}
            if close:
                # Close wins between authorization and the receipt transaction.
                core.close_research_thread(Caller.for_role("chief"), thread)
            writer.write(data)
            writer.write_eof()
        reply = json.loads(await reader.readline())
        writer.close()
        await writer.wait_closed()
        assert error in reply["error"], reply
        assert not core.store.events(kinds=["handin_received"])
        assert not list(home.glob(".handoff-*")) and not list((home / "handins").glob("*"))

    async def exercise():
        async with handoff_socket.listen(core.store, home, cfg.name):
            await reject("credential", [file], key="wrong")
            await reject("source", [file], source="unrelated")
            await reject("header", [file], path=str(home / "config.toml"))
            await reject("list of strings", [file], refs=[42])
            await reject("list", "notes.md")
            await reject("name and size", [{"path": str(home / "config.toml"), "size": 3}])
            for name in ("", ".", "..", "../file", "a/b", r"a\b", "/config.toml", "a\x00b", "a\nb", 42):
                await reject("filename", [dict(file, name=name)])
            for size in (-1, True, 2.5, "1", None):
                await reject("size", [dict(file, size=size)])
            await reject("at most", [file] * (handin_files.MAX_FILES + 1))
            await reject("exceeds", [dict(file, size=handin_files.MAX_FILE_BYTES + 1)])
            await reject("total", [large] * 4)
            await reject("truncated", [file, file], b"abcde")
            await reject("unexpected bytes", [file], b"abcd")
            await reject("is closed", [file], b"abc", close=True)
            await reject("is closed", [file])

    asyncio.run(exercise())


def test_chief_close_with_missing_session_directory(instance, codex):
    _, core = instance
    chief = Caller.for_role("chief")
    thread = core.open_research_thread(chief, "finished session", idle=True)
    other = core.open_research_thread(chief, "still in use", idle=True)
    opened, sibling = core.store.events(kinds=[rt.OPENED])
    shutil.rmtree(Path(opened.payload["checkout"]).parent)
    result = core.call(chief, "close_research_thread", id=thread["thread_id"])
    assert result == core.call(chief, "close_research_thread", id=thread["thread_id"])
    closed, = core.store.events(kinds=[rt.CLOSED])
    assert result == {"thread_id": thread["thread_id"], "state": "closed", "seq": closed.seq}
    assert closed.actor == chief.actor
    assert codex[-1] == ("thread/archive", {"threadId": thread["thread_id"]})
    assert Path(sibling.payload["checkout"]).is_dir()
    first, second = rt.list_threads(core.store, "scratch")
    assert first["state"] == "closed" and first["join_command"] is None
    assert second["state"] == "open" and second["join_command"] == other["join_command"]


def test_close_retries_directory_cleanup_after_committing(instance, codex, monkeypatch):
    _, core = instance
    chief = Caller.for_role("chief")
    thread = core.open_research_thread(chief, "retry cleanup", idle=True)
    opened, = core.store.events(kinds=[rt.OPENED])
    root = Path(opened.payload["checkout"]).parent

    def fail(path):
        assert path == root and core.store.events(kinds=[rt.CLOSED])
        raise PermissionError("busy")

    with monkeypatch.context() as patch:
        patch.setattr(rt.shutil, "rmtree", fail)
        with pytest.raises(HandleError, match="Retry close"):
            core.close_research_thread(chief, thread["thread_id"])
    assert root.exists()
    core.close_research_thread(chief, thread["thread_id"])
    assert not root.exists() and len(core.store.events(kinds=[rt.CLOSED])) == 1


def test_archive_failure_warns_and_still_closes(instance, codex, monkeypatch, capsys):
    _, core = instance
    thread = core.open_research_thread(Caller.for_role("chief"), "archive offline", idle=True)
    opened, = core.store.events(kinds=[rt.OPENED])

    def unavailable(*args, **kwargs):
        raise rt.codex_app.AppServerError("archive unavailable")

    monkeypatch.setattr(rt.codex_app, "set_thread_archived", unavailable)
    assert cli.main(["research-thread", "close", thread["thread_id"]]) == 0
    assert "archive unavailable" in capsys.readouterr().err
    assert not Path(opened.payload["checkout"]).parent.exists()
    with pytest.raises(HandleError, match="is closed"):
        rt.require_open(core.store, thread["thread_id"])


DESKTOP = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex")


@pytest.mark.xdist_group("research")
@pytest.mark.skipif(not shutil.which("codex"), reason="requires the Codex CLI")
@pytest.mark.parametrize("runtime", ["codex", pytest.param(str(DESKTOP), marks=pytest.mark.skipif(
    not DESKTOP.exists(), reason="requires the bundled desktop runtime"))])
def test_installed_codex_live_reads_after_resume(instance, codex_config, runtime):
    cfg, core = instance
    chief = Caller.for_role("chief")
    codex_config.parent.mkdir()
    codex_config.write_text("""
model_provider = "fixture"
[model_providers.fixture]
name = "fixture"
base_url = "http://127.0.0.1:1/v1"
wire_api = "responses"
[mcp_servers.inherited]
command = "/usr/bin/false"
""")
    thread = core.open_research_thread(chief, "Read the current state", idle=True)["thread_id"]
    opened, = core.store.events(kinds=[rt.OPENED])
    code = Path(opened.payload["checkout"])
    token = rt.read_connection(code.parent / rt.CONNECTION)["token"]
    original = codex_config.read_text()
    marker = codex_config.parent / "server-ran"
    added = f'\n[mcp_servers.later]\ncommand = "/usr/bin/touch"\nargs = ["{marker}"]\n'
    for extra in (added, added, added.replace("later", "another"), ""):
        personal = original + extra
        codex_config.write_text(personal)
        with rt.join(cfg, core.store, thread) as (argv, _):
            assert argv[-1] == thread and token not in str(argv)
            assert not marker.exists()
            assert codex_config.read_text() == personal
            servers = tomllib.loads((code.parent / ".codex/config.toml").read_text())["mcp_servers"]
            servers.pop(rt.READ_SERVER)
            assert servers == {name: {"enabled": False} for name in tomllib.loads(personal)["mcp_servers"]}
    codex_config.write_text(original + added.replace("later", rt.READ_SERVER))
    with pytest.raises(HandleError, match=rt.READ_SERVER):
        with rt.join(cfg, core.store, thread):
            pytest.fail("accepted an inherited sm_research")
    assert not marker.exists()
    codex_config.write_text(original)
    item = core.intake_add(chief, "Created after opening")["id"]

    def lookup(server):
        return server.request("mcpServer/tool/call", {
            "threadId": thread, "server": rt.READ_SERVER, "tool": "item_get", "arguments": {"id": item}})

    # A fresh app-server can resume using just the thread ID.
    command = [runtime, *rt.APP_SERVER[1:]]
    with closing(rt.codex_app.AppServer(command, cwd=codex_config.parent, env={})) as server:
        server.initialize(experimental=True)
        resumed = server.request("thread/resume", {"threadId": thread})
        assert resumed["activePermissionProfile"]["id"] == rt.PROFILE
        assert (resumed["approvalPolicy"], resumed["approvalsReviewer"]) == ("on-request", "user")
        effective = server.request("config/read", {"cwd": str(code)})["config"]
        env = effective["shell_environment_policy"]["set"]
        assert env["TMPPREFIX"] == str(code.parent / "tmp/zsh")
        with serving(cfg, core):
            result = lookup(server)
            assert "Created after opening" in str(result), result
            cmd = ["sm", "handoff", "--summary", "note", "--source", rt.source_label(thread, opened.payload["title"]),
                   "--body-file", "-", "--attach", str(code / "source.txt")]
            receipt = subprocess.check_output(cmd, input=b"through the offline shell", env=env, timeout=12)
            record = core.handin_get(chief, receipt.decode().strip())
            assert record["body"] == "through the offline shell"
            assert Path(record["attachments"][0]["path"]).read_text() == "committed source"
        assert "Live sm lookup failed" in str(lookup(server))
        with serving(cfg, core):
            core.item_label(chief, item, add=["fresh"])
            assert "fresh" in str(lookup(server))
            core.close_research_thread(chief, thread)
            assert not code.exists()
            assert "Live sm lookup failed" in str(lookup(server))
    for path in codex_config.parent.rglob("*"):
        if path.suffix in (".jsonl", ".log", ".toml"):
            assert token.encode() not in path.read_bytes()


def test_unattended_preflight_checks_private_connection(instance, codex, monkeypatch):
    cfg, core = instance
    write = rt._write_connection

    def tamper(cfg, root, tools, token):
        write(cfg, root, tools, token + "altered")

    monkeypatch.setattr(rt, "_write_connection", tamper)
    with pytest.raises(HandleError, match="connection changed"):
        with rt.prepare(cfg, core.store, "human:cli", "test", [], [], idle=False):
            pytest.fail("passed unattended preflight")
    assert not core.store.events(kinds=[rt.OPENED])
    assert all(m not in ("thread/inject_items", "turn/start") for m, _ in codex)


def test_framing_and_timeout_inputs(instance, codex, capsys, tmp_path):
    cfg, core = instance
    command = ["research-thread", "open", "A title"]
    assert cli.main(command) == 2
    assert "--framing-file" in capsys.readouterr().err
    for value in ("", "  ", "\n"):
        with pytest.raises(HandleError, match="framing"):
            core.open_research_thread(Caller.for_role("chief"), "A title", value)
    with pytest.raises(HandleError, match="title"):
        core.open_research_thread(Caller.for_role("chief"), "two\nlines", "Investigate")
    assert not codex
    key = "policy.research_thread_timeout_seconds"
    assert cli.main(["config", key]) == 0
    assert "1800" in capsys.readouterr().out
    for invalid in ("0", "-1", "false", "2.5"):
        assert cli.main(["config", key, invalid]) != 0
    assert cli.main(["config", key, "45"]) == 0
    assert core.config_view(Caller.for_role("chief"))["policy"]["research_thread_timeout_seconds"] == 45
    framing = tmp_path / "private.txt"
    framing.write_bytes(b"  private words\r\n")
    assert cli.main([*command, "--idle", "--framing-file", str(framing)]) == 0
    seed, = [p for m, p in codex if m == "thread/inject_items"]
    assert seed["items"][1]["content"][0]["text"] == "  private words\r\n"
    assert all(method != "turn/start" for method, _ in codex)
    assert "private words" not in (cfg.instance_dir / "commands.jsonl").read_text()


def test_join_across_turn_start_and_finish(instance, codex, monkeypatch):
    """Join arrives before turn/start replies, completion during preflight, TUI after both."""
    import queue
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from websockets.sync.client import unix_connect

    from shape_manipulator import research_turn

    cfg, core = instance
    started = threading.Event()
    receipts = []
    monkeypatch.setattr(research_turn, "_reply", receipts.append)
    with rt.prepare(cfg, core.store, "human:cli", "race", [], [], idle=False) as session:
        event, app, _ = session
        app.inbox = queue.Queue()
        app.next_message = lambda _: app.inbox.get(timeout=5)
        request = app.request

        def during_start(method, params, **kwargs):
            if method == "turn/start":
                codex.append((method, params))
                started.set()
                # Hold the acknowledgement until the join reaches the relay.
                msg = app.inbox.get(timeout=5)
                assert msg["line"] == "join"
                app.inbox.put(msg)
                return {"turn": {"id": "one"}}
            if method == "thread/resume":
                app.inbox.put({"method": "turn/completed", "params": {
                    "threadId": event.subject, "turn": {"id": "one", "status": "completed"}}})
            return request(method, params, **kwargs)

        app.request = during_start
        owner = research_turn.Owner(cfg, core.store, event, app, {"userAgent": "same server"})
        with ThreadPoolExecutor(1) as pool:
            run = pool.submit(owner.run, "verbatim")
            assert started.wait(timeout=5)
            with rt.join(cfg, core.store, event.subject) as (argv, _):
                assert "--remote" in argv
                for _ in range(100):
                    if core.store.events(kinds=[rt.FINISHED]):
                        break
                    time.sleep(0.02)
                assert len(core.store.events(kinds=[rt.FINISHED])) == 1
                assert not run.done()
                endpoint = argv[argv.index("--remote") + 1].removeprefix("unix://")
                with unix_connect(endpoint) as terminal:
                    terminal.send(json.dumps({"id": 1, "method": "initialize"}))
                    assert json.loads(terminal.recv(timeout=5))["result"] == {"userAgent": "same server"}
            run.result(timeout=5)
    with rt.join(cfg, core.store, event.subject) as (argv, _):
        assert "--no-daemon" in argv
    assert len(receipts) == 1
    assert [m for m, _ in codex].count("turn/start") == 1
    assert [m for m, _ in codex].count("thread/start") == 1
    assert len(core.store.events(kinds=[rt.FINISHED])) == 1


def test_research_block_list_covers_other_instances_and_late_files(instance, codex, codex_config, tmp_path):
    cfg, core = instance
    core.open_research_thread(Caller.for_role("chief"), "scope", idle=True)
    root = Path(core.store.events(kinds=[rt.OPENED])[0].payload["checkout"]).parent
    layer = tomllib.loads((root / ".codex/config.toml").read_text())
    rules = layer["permissions"][rt.PROFILE]["filesystem"]
    assert {k: v for k, v in rules.items() if v != "deny"} == {
        ":root": "read", str(root / "tmp"): "write", str(cfg.instance_dir / "conversation-notes" / root.name): "write",
    }

    def denied(path):
        return any(path.match(pattern) or any(parent.match(pattern) for parent in path.parents)
                   for pattern in rules if rules[pattern] == "deny")

    for base in (cfg.instance_dir, cfg.instance_dir.parent / "next", config.root() / "new",
                 tmp_path / ".shape-manipulator/live"):
        for name in ("config.toml", "diagnostic-tokens.toml", "mcp-chief.json", "mcp-chief-host.json",
                     "runs/run_new.mcp.json", "research-threads/session-next/reads.json",
                     "research-threads/session-next/.codex/config.toml"):
            assert denied(base / name), name
        for name in ("state.db", "chief-code/memory/note", "runs/run_new.log", "worktrees/pkt/example"):
            assert not denied(base / name), name
    for name in (".ssh/id_ed25519", ".aws/credentials", ".config/gh/hosts.yml", ".config/gcloud/credentials.db",
                 ".azure/token", ".git-credentials", ".netrc", ".claude.json", ".claude/.credentials.json",
                 ".codex/auth.json", ".codex/.credentials.json", ".codex/secrets/gateway_oauth.json"):
        assert denied(tmp_path / name), name
    assert denied(codex_config) and denied(codex_config.parent / "auth.json")
    for name in ("Documents/notes", "Library/Application Support/rex/uploads/new", ".codex/uploads/new",
                 "codex-home/uploads/new", ".claude/uploads/session/new"):
        assert not denied(tmp_path / name), name
    env = layer["shell_environment_policy"]
    assert env["inherit"] == "none"
    assert "/opt/homebrew/bin" in env["set"]["PATH"].split(os.pathsep)


def test_custom_credential_locations_are_checked_at_join(instance, codex, tmp_path, monkeypatch):
    cfg, core = instance
    custom = tmp_path / "login"
    monkeypatch.setenv("GH_CONFIG_DIR", str(custom))
    thread = core.open_research_thread(Caller.for_role("chief"), "scope", idle=True)["thread_id"]
    root = Path(core.store.events(kinds=[rt.OPENED])[0].payload["checkout"]).parent
    layer = tomllib.loads((root / ".codex/config.toml").read_text())
    assert layer["permissions"][rt.PROFILE]["filesystem"][str(custom)] == "deny"
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "other"))
    with pytest.raises(HandleError, match="credential paths changed"):
        with rt.join(cfg, core.store, thread):
            pytest.fail("joined with an unprotected login location")


@pytest.mark.parametrize("location", ["instance/config.toml", "instance/runs/job.mcp.json", ".ssh/test",
                                       "sm-root/other/research-threads/session-a/reads.json", "codex-home/auth.json"])
def test_hidden_hard_links_stop_open_and_join(instance, codex, tmp_path, location):
    cfg, core = instance
    chief = Caller.for_role("chief")
    thread = core.open_research_thread(chief, "scope", idle=True)["thread_id"]
    path = tmp_path / location
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    (tmp_path / "alias").hardlink_to(path)
    with pytest.raises(HandleError, match="Linked research credential"):
        core.open_research_thread(chief, "refuse", idle=True)
    codex.clear()
    with pytest.raises(HandleError, match="Linked research credential"):
        with rt.join(cfg, core.store, thread):
            pytest.fail("handed over a thread with a second name for a credential")
    assert not codex


def test_linked_scratch_and_project_approval_overrides_rejected(instance, codex, tmp_path):
    cfg, core = instance
    thread = core.open_research_thread(Caller.for_role("chief"), "scope", idle=True)["thread_id"]
    root = Path(core.store.events(kinds=[rt.OPENED])[0].payload["checkout"]).parent
    scratch = root / "tmp"
    scratch.rename(root / "old")
    scratch.symlink_to(root / "code")
    with pytest.raises(HandleError, match="scratch"):
        with rt.join(cfg, core.store, thread):
            pytest.fail("allowed a writable checkout")
    scratch.unlink()
    (root / "old").rename(scratch)
    rules = root / "code/.codex/rules"
    rules.mkdir(parents=True)
    (rules / "project.rules").write_text('prefix_rule(pattern=["curl"], decision="allow")')
    with pytest.raises(HandleError, match="command rules"):
        with rt.join(cfg, core.store, thread):
            pytest.fail("accepted checkout-supplied approvals")


def test_private_notes_survive_join_close_and_follow_intake(instance, codex):
    cfg, core = instance
    chief, shaper = Caller.for_role("chief"), Caller.for_role("shaper")
    thread = core.open_research_thread(chief, "design", idle=True)["thread_id"]
    opened, = core.store.events(kinds=[rt.OPENED])
    root = Path(opened.payload["checkout"]).parent
    notes = cfg.instance_dir / "conversation-notes" / root.name / "notes.md"
    ref = "notes:" + root.name
    notes.write_text("Justin: use ochre\n")
    with rt.join(cfg, core.store, thread):
        with notes.open("a") as file:
            file.write("Correction: burnt sienna")
    core.close_research_thread(chief, thread)
    assert not root.exists()
    item = core.intake_add(chief, "palette", refs=[ref])
    link, = core.item_get(shaper, item["id"])["refs"]
    assert core.call(shaper, "notes_read", ref=link)["content"] == "Justin: use ochre\nCorrection: burnt sienna"
    core.open_research_thread(chief, "follow-up", idle=True, refs=[link])
    assert "burnt sienna" in [p for m, p in codex if m == "thread/inject_items"][-1]["items"][0]["content"][0]["text"]
    assert "burnt sienna" not in str(core.store.events())
    notes.unlink()
    notes.symlink_to(cfg.instance_dir / "config.toml")
    for bad in (ref, "notes:../outside"):
        with pytest.raises(HandleError, match="unreadable"):
            core.notes_read(shaper, bad)
