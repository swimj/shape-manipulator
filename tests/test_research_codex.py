"""Exercise both sides of a background Codex assignment with a fixture app server."""

import json
import os
import tomllib
from unittest.mock import Mock

import pytest

from shape_manipulator import adapters, agents, cli, codex_app, config, headless_codex, overview, research
from shape_manipulator.core import Caller, HandleError, available_handles
from test_mcp_server import call, free_port, payload, serving
from test_project_messages import SEND, pair

CHIEF = Caller.for_role("chief")
REPORT = {"findings": "The option is supported.", "sources": ["guide.md:12"],
          "open_points": [], "wiki_worthy": ["Document the option."]}


@pytest.fixture
def instance(tmp_path, monkeypatch):
    home = tmp_path / "scratch"
    monkeypatch.setenv("SM_HOME", str(home))
    cfg, _ = config.init(home / "config.toml", project_name="scratch", port=free_port())
    core = cli._core(cfg)
    try:
        yield cfg, core, home
    finally:
        core.store.close()


@pytest.fixture
def codex(instance, monkeypatch, research_binaries):
    cfg, _, home = instance

    class Server:
        mode = "success"
        turns = []
        efforts = ["medium"]

        def __init__(self, argv, *, env, cwd, pass_fds):
            assert not env and research.TOKEN_PREFIX not in str(argv)
            if any(arg.startswith("model_catalog_json=") for arg in argv):
                guard = headless_codex._instruction_guard(cwd)
                assert argv[:len(guard)] == guard
                argv = argv[len(guard):]
            assert argv[:4] == ["codex", "app-server", "--listen", "stdio://"]
            assert not list(cwd.iterdir()) and not cwd.is_relative_to(home)
            self.settings = tomllib.loads("\n".join(argv[5::2]))
            self.cwd, self.pass_fds = cwd, pass_fds
            self.proc = Mock()
            self.messages = [{"method": "item/commandExecution/requestApproval", "id": 42}]

        def initialize(self, *, experimental, timeout):
            assert experimental and 0 < timeout <= research.MAX_SECONDS

        def request(self, method, params, timeout):
            assert 0 < timeout <= research.MAX_SECONDS
            if method == "config/read":
                self.settings.setdefault("mcp_servers", {"other": {"enabled": True}})
                if self.mode == "unsafe":
                    self.settings["features"]["shell_tool"] = True
                return {"config": self.settings}
            if method == "model/list":
                if "model_catalog_json" in self.settings:
                    return {"data": [{"model": "gpt-6.3-astra", "displayName": "sm headless"}]}
                model = "other" if self.mode == "missing-model" else "gpt-6.3-astra"
                return {"data": [{"model": model,
                                  "supportedReasoningEfforts": [{"reasoningEffort": e} for e in self.efforts]}]}
            if method == "account/read":
                return {"requiresOpenaiAuth": True, "account": None if self.mode == "logged-out" else {"type": "chatgpt"}}
            if method == "thread/start":
                assert self.settings["mcp_servers"]["other"] == {"enabled": False}
                assert params["cwd"] == str(self.cwd) and params["ephemeral"] and not params["useSearchMcp"]
                assert params["approvalPolicy"] == "never" and params["permissions"] == "sm-headless"
                self.options = params
                self.servers = params["config"]["mcp_servers"]
                assert self.servers["other"] == {"enabled": False}
                if not self.pass_fds:
                    assert set(self.servers) == {"other"}  # Preflight gets no tools or assignment.
                effort = params["config"].get("model_reasoning_effort")
                return {"thread": {"id": "thread", "ephemeral": True}, "model": "resolved-model", "reasoningEffort": effort,
                        "activePermissionProfile": {"id": "sm-headless"},
                        "approvalPolicy": "never", "instructionSources": [],
                        "sandbox": {"type": "readOnly", "networkAccess": self.mode == "network"}}
            if method == "mcpServerStatus/list":
                entries = [{"name": name, "tools": spec.get("enabled_tools", []),
                            "runtimeStatus": "connected" if spec.get("enabled", True) else "disabled"}
                           for name, spec in self.servers.items()]
                if self.mode == "extra":
                    entries.append({"name": "extra", "tools": ["write"], "runtimeStatus": "connected"})
                return {"data": entries}
            assert method == "turn/start" and params["threadId"] == "thread"
            fd, = self.pass_fds
            assert os.path.samestat(os.fstat(fd), (home / "locks/research.lock").stat())
            with pytest.raises(agents.LockBusy), agents.locked(home, "research"):
                pytest.fail("research lock was released")
            self.turns.append(self)
            self.task = json.loads(params["input"][0]["text"])
            self.token = self.servers["sm_research"]["http_headers"]["Authorization"].removeprefix("Bearer ")
            if self.mode == "echo-error":
                raise codex_app.AppServerError(str(self.servers))
            if self.mode == "success":
                assert call(cfg, self.token, "intake_add", {"text": "x"}).is_error
                receipt = payload(call(cfg, self.token, "research_report", {"id": self.task["id"], **REPORT}))
                assert receipt["recorded"]
            for n in range(1, research.MAX_TURNS + 2 if self.mode == "limit" else 3):
                counts = {"inputTokens": n * 100, "cachedInputTokens": n * 40, "outputTokens": n * 5}
                if self.mode != "unmetered":
                    self.messages += [{"method": "thread/tokenUsage/updated", "params": {
                        "threadId": "thread", "turnId": "turn", "tokenUsage": {"total": counts}}}] * 2
            if self.mode != "timeout":
                self.messages.append({"method": "turn/completed", "params": {
                    "threadId": "thread", "turn": {"id": "turn", "status": "completed"}}})
            return {"turn": {"id": "turn"}}

        def next_message(self, timeout):
            assert 0 < timeout <= research.MAX_SECONDS
            return self.messages.pop(0) if self.messages else None

        def send(self, message):
            assert message["id"] == 42 and "error" in message
            self.declined = True

        def close(self):
            self.closed = True

    monkeypatch.setattr(codex_app, "AppServer", Server)
    return Server


def test_fresh_research_defaults(instance, capsys):
    _, core, _ = instance
    expected = {"agent": "codex", "model": "gpt-6.3-astra", "effort": "medium"}
    assert core.config_view(CHIEF)["agents"]["research"] == expected
    assert cli.main(["config", "--json"]) == 0
    rows = {r["key"]: r for g in json.loads(capsys.readouterr().out)["groups"] for r in g["rows"]}
    for key, value in expected.items():
        key = "policy.research_" + key
        assert rows[key]["value"] == rows[key]["defaultValue"] == value
        assert rows[key]["source"] == "default"
        assert cli.main(["config", key]) == 0
        assert f"{key} = {value} (default)" in capsys.readouterr().out


def test_codex_ask_launch_report_and_usage(instance, codex, capsys):
    cfg, core, home = instance
    with serving(cfg, core):
        asked = payload(call(cfg, "chief", "research_ask", {
            "question": "Which option?", "refs": ["guide.md"]}))
        assert asked["agent"] == "codex" and not codex.turns
        assert payload(call(cfg, "chief", "status"))["research"]["open"][0]["agent"] == "codex"
        assert cli.main(["tick", "research", "--dry-run"]) == 0 and not codex.turns
        assert cli.main(["tick", "research", "--timeout", "7200"]) == 0
        entry = payload(call(cfg, "chief", "research_get", {"id": asked["id"]}))
        assert entry["state"] == "answered" and entry["agent"] == "codex" and entry["report"] == REPORT
    server, = codex.turns
    assert server.declined and server.closed and not server.cwd.exists()
    assert server.task == {"id": asked["id"], "question": "Which option?", "refs": ["guide.md"]}
    assert server.options["model"] == "gpt-6.3-astra"
    assert server.options["config"]["model_reasoning_effort"] == "medium"
    settings = server.settings
    assert settings["permissions"]["sm-headless"] == {"filesystem": {":minimal": "read"}}
    assert settings["web_search"] == "live" and settings["project_doc_max_bytes"] == 0
    assert not settings["allow_login_shell"] and settings["shell_environment_policy"] == {"inherit": "none"}
    for feature in ("shell_tool", "apps", "hooks", "plugins", "multi_agent", "multi_agent_v2", "view_image"):
        assert settings["features"][feature] is False
    guidance = server.options["developerInstructions"]
    assert agents.prompt("research-standards.md") in guidance and agents.prompt("research.md") in guidance
    assert "no code copy" in guidance and "published base" not in guidance
    assert set(server.servers) == {"sm_research", "packet_files", "other"}
    assert server.servers["packet_files"]["enabled_tools"] == ["read", "search"]
    sm = server.servers["sm_research"]
    assert sm["url"] == cfg.mcp_url and sm["default_tools_approval_mode"] == "approve"
    reads = {name for name, spec in available_handles(None).items() if "research" in spec.roles and not spec.writes}
    assert set(sm["enabled_tools"]) == reads | {"research_report"}
    assert not any(token in str(server.options) for token in cfg.tokens.values())
    assert server.token.startswith(research.TOKEN_PREFIX)
    assert server.token not in capsys.readouterr().out + str(core.store.events())
    assert server.token not in (home / "runs" / (entry["run_id"] + ".log")).read_text()
    status = core.status(CHIEF)
    assert status["research"]["answered"][0]["agent"] == "codex"
    run, = status["runs"]["recent"]
    assert (run["model"], run["effort"]) == ("resolved-model", "medium")
    assert (run["agent"], run["input_tokens"], run["cache_read_tokens"], run["output_tokens"],
            run["num_turns"], run["cost_usd"]) == ("codex", 120, 80, 10, 2, None)
    snapshot = overview.snapshot(cfg)
    assert snapshot["runs"][0]["agent"] == "codex" and "Codex" in snapshot["events"][0]["detail"]
    assert cli.main(["runs"]) == 0 and "research/codex" in capsys.readouterr().out
    assert cli.main(["status"]) == 0 and "codex" in capsys.readouterr().out
    assert core.store.verify() == []


def test_live_default_overrides_and_no_fallback(instance, codex, capsys):
    _, core, home = instance
    assert core.config_view(CHIEF)["policy"]["research_agent"] == "codex"
    assert cli.main(["config", "policy.research_agent", "codex"]) == 0
    assert core.research_ask(CHIEF, "Default")["agent"] == "codex"
    assert core.research_ask(CHIEF, "Named", agent="claude")["agent"] == "claude"
    capsys.readouterr()
    assert cli.main(["config", "--json"]) == 0
    revision = json.loads(capsys.readouterr().out)["revision"]
    batch = ["config", "--if-current", revision, "--batch"]
    assert cli.main([*batch, '{"policy.research_agent":{"value":"other"}}']) != 0
    assert cli.main([*batch, '{"policy.research_agent":{"value":"claude"}}']) == 0
    assert cli.main(["config", "policy.research_agent", "invalid"]) != 0
    assert core.config_view(CHIEF)["policy"]["research_agent"] == "claude"
    codex.mode = "no-report"
    assert cli.main(["tick", "research"]) != 0
    assert codex.turns[0].task["question"] == "Default"
    assert core.status(CHIEF)["research"]["stopped"][0]["agent"] == "codex"
    with config.edit_config(home / "config.toml") as doc:
        doc["policy"]["research_agent"] = "invalid"
    with pytest.raises(ValueError, match="claude.*codex"):
        config.load(home / "config.toml")
    with pytest.raises(HandleError, match="research_agent"):
        core.research_ask(CHIEF, "Invalid default")


@pytest.mark.parametrize("mode", ["unsafe", "network", "extra", "logged-out"])
def test_unavailable_refused_before_append(instance, codex, mode, monkeypatch):
    _, core, _ = instance
    with pytest.raises(HandleError, match="unknown agent.*Available agents: claude, codex"):
        core.research_ask(CHIEF, "What?", agent="other")
    codex.mode = mode
    assert cli.main(["config", "policy.research_agent", "codex"]) == 0
    for agent in ("codex", None):
        with pytest.raises(HandleError, match="codex.*Available agents: claude"):
            core.research_ask(CHIEF, "What?", agent=agent)
    monkeypatch.setattr(adapters, "which", lambda name: None)
    with pytest.raises(HandleError, match="claude.*Available agents: none"):
        core.research_ask(CHIEF, "What?", agent="claude")
    assert not core.store.events() and not codex.turns


@pytest.mark.parametrize(("mode", "state"), [("limit", "capped"), ("timeout", "capped"), ("echo-error", "failed"),
                                            ("unmetered", "failed"), ("extra", "failed"), ("network", "failed")])
def test_codex_run_stops_once(instance, codex, mode, state, capsys):
    _, core, home = instance
    question = core.research_ask(CHIEF, "What?", agent="codex")
    codex.mode = mode
    assert cli.main(["tick", "research"]) != 0
    assert core.research_get(CHIEF, question["id"])["state"] == state
    run, = core.status(CHIEF)["runs"]["recent"]
    if mode in ("extra", "network"):
        assert not codex.turns  # Never send the question to a misconfigured thread.
    elif mode == "echo-error":
        log = (home / "runs" / (run["run_id"] + ".log")).read_text()
        output = capsys.readouterr()
        assert "AppServerError" in log
        assert codex.turns[0].token not in log + output.out + output.err + str(core.store.events())
    elif state == "capped":
        assert run["num_turns"] == (research.MAX_TURNS if mode == "limit" else 2)
        codex.turns[0].proc.kill.assert_called_once()
    before = core.store.max_seq()
    assert cli.main(["tick", "research"]) == 0 and core.store.max_seq() == before
    assert core.store.verify() == []


def test_question_override_keeps_defaults_after_switch(instance, codex):
    _, core, home = instance
    assert cli.main(["config", "policy.research_agent", "claude"]) == 0
    core.research_ask(CHIEF, "Override", agent="codex")
    with config.edit_config(home / "config.toml") as doc:
        doc["policy"].update(research_agent="codex", research_model="another", research_effort="low")
    core.store.rebuild_index()
    codex.mode = "no-report"
    assert cli.main(["tick", "research"]) != 0
    server, = codex.turns
    assert server.options["model"] == "gpt-6.3-astra"
    assert server.options["config"]["model_reasoning_effort"] == "medium"
    assert server.task["question"] == "Override" and "agent_override" not in server.task


def test_provider_efforts_rechecked_at_intake_and_launch(instance, codex):
    _, core, _ = instance
    question = core.research_ask(CHIEF, "What?", agent="codex")
    codex.efforts = ["low", "high"]
    with pytest.raises(adapters.ModelError, match="gpt-6.3-astra.*'medium'. Valid efforts: low, high"):
        core.research_ask(CHIEF, "Refuse before appending", agent="codex")
    assert cli.main(["tick", "research"]) != 0
    assert not codex.turns and len(core.store.events(kinds=["research_asked"])) == 1
    entry = core.research_get(CHIEF, question["id"])
    assert entry["agent"] == "codex" and "Valid efforts: low, high" in entry["reason"]


def test_no_effort_codex_worker_omits_effort_at_launch(instance, codex):
    cfg, core, home = instance
    codex.efforts = []
    with config.edit_config(home / "config.toml") as doc:
        doc["policy"].update(research_agent="codex", research_effort="")
    with serving(cfg, core):
        core.research_ask(CHIEF, "What?")
        assert cli.main(["tick", "research"]) == 0
    server, = codex.turns
    assert "model_reasoning_effort" not in server.options["config"]
    run, = core.status(CHIEF)["runs"]["recent"]
    assert run["effort"] is None and core.store.verify() == []


@pytest.mark.parametrize(("mode", "diagnostic", "reply"), [
    ("missing", "missing from PATH", "Codex is missing from PATH"),
    ("logged-out", "Codex is not signed in", "Codex is not signed in"),
    ("missing-model", "Unknown codex model 'gpt-6.3-astra'", "Codex does not offer the configured research model"),
])
def test_unavailable_default_for_local_and_incoming_questions(pair, codex, monkeypatch, mode, diagnostic, reply):
    (_, sender), (_, receiver) = pair
    monkeypatch.delenv("SM_HOME", raising=False)
    monkeypatch.setattr(adapters.claude, "execute", lambda *a, **k: pytest.fail("switched to Claude"))
    codex.mode = mode
    if mode == "missing":
        monkeypatch.setattr(adapters, "which", lambda name: None if name == "codex" else name)
    with pytest.raises(HandleError) as error:
        receiver.research_ask(CHIEF, "Local question")
    assert diagnostic in str(error.value) and not receiver.store.events(kinds=["research_asked"])
    sent = sender.project_send(CHIEF, **SEND, question=True)
    assert cli.main(["-i", "beta", "tick", "research"]) != 0
    asked, = receiver.store.events(kinds=["research_asked"])
    entry = receiver.research_get(CHIEF, asked.subject)
    assert entry["agent"] == "codex" and entry["state"] == "failed" and diagnostic in entry["reason"]
    _, answer = sender.project_history(CHIEF, sent["id"])
    assert answer["answer"] == "failed" and reply in answer["body"] and "other" not in answer["body"]
    assert not codex.turns
