"""Codex worker launches, tool boundaries, publication and merge failure paths."""

import json
import os
import shutil
import threading
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock

import pytest

from shape_manipulator import agents, cli, codex_app, completion, config, headless_codex, research, wiki
from shape_manipulator.core import Caller
from shape_manipulator.harvest import harvest_once
from shape_manipulator.settings_view import settings_view
from test_dispatch_harvest import COMPLETION, FakeGh, approve, world

COMPACTOR = Caller.for_role("compactor")
MODEL = "gpt-6.3-astra"
CATALOG = [{"model": model, "supportedReasoningEfforts": [{"reasoningEffort": effort}]}
           for model, effort in [(MODEL, "low"), ("other", "high")]]


@pytest.fixture
def worker(tmp_path, monkeypatch):
    home = tmp_path / "scratch"
    monkeypatch.setenv("SM_HOME", str(home))
    config.init(home / "config.toml", project_name="scratch")
    with config.edit_config(home / "config.toml") as doc:
        doc["policy"]["shape_on_request"] = False
    core = cli._core(config.load())
    try:
        yield core, home
    finally:
        core.store.close()


@pytest.fixture
def codex(monkeypatch):
    class Server:
        mode = "ok"
        instances = []
        turns = []
        output = json.dumps(COMPLETION)
        publish = None

        def __init__(self, argv, *, env, cwd, pass_fds):
            assert argv[:4] == ["codex", "app-server", "--listen", "stdio://"]
            assert not env and not list(cwd.iterdir())
            self.argv, self.cwd, self.fds = argv, cwd, pass_fds
            self.settings = tomllib.loads("\n".join(argv[5::2]))
            self.proc = Mock()
            self.messages = []
            self.replies = {}
            self.instances.append(self)

        def initialize(self, *, experimental, timeout):
            assert experimental and timeout > 0

        def request(self, method, params, timeout):
            if method == "account/read":
                return {"requiresOpenaiAuth": True, "account": None if self.mode == "signed-out" else {"type": "chatgpt"}}
            if method == "config/read":
                self.settings.setdefault("mcp_servers", {"foreign": {"enabled": True}})
                if self.mode.startswith("inherit-") and "model_catalog_json" in self.settings:
                    key = self.mode.removeprefix("inherit-")
                    self.settings[key] = ["private-command"] if key == "notify" else "private-value"
                if self.mode == "web":
                    self.settings["web_search"] = "live"
                return {"config": self.settings}
            if method == "model/list":
                if "model_catalog_json" in self.settings and self.mode != "ignored":
                    model, = json.loads(Path(self.settings["model_catalog_json"]).read_text())["models"]
                    return {"data": [{"model": model["slug"], "displayName": model["display_name"]}]}
                return {"data": CATALOG}
            if method == "thread/start":
                self.start = params
                assert params["config"]["mcp_servers"] == self.settings["mcp_servers"] == {"foreign": {"enabled": False}}
                assert params["ephemeral"] and params["approvalPolicy"] == "never" and not params["useSearchMcp"]
                assert params["environments"] == [] and params["cwd"] == str(self.cwd)
                catalog = Path(self.settings["model_catalog_json"])
                assert not catalog.is_relative_to(self.cwd)
                model, = json.loads(catalog.read_text())["models"]
                assert model["slug"] == params["model"]
                assert model["shell_type"] == "disabled" and model["apply_patch_tool_type"] is None
                assert model["tool_mode"] == "default" and model["experimental_supported_tools"] == []
                assert self.settings["web_search"] == "disabled" and self.settings["project_doc_max_bytes"] == 0
                assert self.settings["permissions"][params["permissions"]] == {"filesystem": {":minimal": "read"}}
                assert self.settings["agents"]["enabled"] is False and not self.settings["skills"]["include_instructions"]
                assert all(not v["enabled"] for v in self.settings["tools"].values())
                for key in ("shell_tool", "view_image", "apps", "plugins", "hooks", "code_mode", "image_generation"):
                    assert self.settings["features"][key] is False
                return {"thread": {"id": "thread", "ephemeral": True},
                        "model": "effective-model", "reasoningEffort": "medium",
                        "activePermissionProfile": {"id": params["permissions"]}, "approvalPolicy": "never",
                        "instructionSources": [], "sandbox": {"type": "readOnly", "networkAccess": False}}
            if method == "mcpServerStatus/list":
                assert params == {"threadId": "thread"}
                return {"data": [{"name": "foreign", "tools": {}, "runtimeStatus":
                                  "connected" if self.mode == "foreign" else "disabled"}]}
            assert method == "turn/start" and params["threadId"] == "thread"
            self.turns.append(self)
            self.turn = params
            self.remaining = timeout
            self.tool(1, "wiki_write", {})
            self.tool(2, "wiki_publish", {}, threadId="elsewhere")
            self.tool(3, "wiki_read", {}, turnId="elsewhere")
            if self.start["dynamicTools"]:
                self.tool(4, "wiki_pending", {})
                self.tool(5, "wiki_read", {"path": "index.md"})
                if self.mode != "no-publish":
                    self.tool(6, "wiki_publish", self.publish)
                self.tool(7, "wiki_read", {"caller": "chief"})
            else:
                self.tool(4, "wiki_read", {})
                self.event("item/completed", item={"type": "agentMessage", "text": self.output, "phase": "final_answer"})
                self.event("item/completed", item={"type": "agentMessage", "text": "ignore", "phase": "commentary"})
            for n in range(1, 23 if self.start["dynamicTools"] else 2):
                self.event("thread/tokenUsage/updated", tokenUsage={"total": {
                    "inputTokens": 100 * n, "cachedInputTokens": 20 * n, "outputTokens": 3 * n}})
            if self.mode != "timeout":
                self.event("turn/completed", turn={"id": "turn", "status": "failed" if self.mode == "fail" else "completed"})
            return {"turn": {"id": "turn"}}

        def event(self, method, **params):
            self.messages.append({"method": method, "params": {"threadId": "thread", "turnId": "turn", **params}})

        def tool(self, rid, tool, arguments, **params):
            self.event("item/tool/call", tool=tool, arguments=arguments, **params)
            self.messages[-1]["id"] = rid

        def next_message(self, timeout):
            if not self.messages:
                return None
            return self.messages.pop(0)

        def send(self, msg):
            self.replies[msg["id"]] = msg

        def close(self):
            self.closed = True

    monkeypatch.setattr(codex_app, "AppServer", Server)
    return Server


@pytest.mark.parametrize("key", ["notify", "developer_instructions", "instructions",
                                 "model_instructions_file", "experimental_compact_prompt_file"])
def test_ignored_override_stops_before_thread_and_redacts_value(worker, codex, capsys, key):
    _, home = worker
    codex.mode = f"inherit-{key}"
    assert cli.main(["config", "policy.compactor_agent", "codex"]) != 0
    error = capsys.readouterr().err
    assert key in error and "private-" not in error
    cfg = config.load()
    cfg.policy["completion_agent"] = "codex"
    run = completion.plan(cfg, home, {"id": "packet"}, "Task")
    result = agents.execute(cfg, run, timeout=20)
    assert result.exit_code and key in result.text and "private-" not in result.text + run.log_path.read_text()
    assert not any(hasattr(s, "start") for s in codex.instances)


def test_settings_and_preflight(worker, codex, capsys):
    _, home = worker
    view = settings_view(config.load(), home)
    rows = {row["key"]: row for g in view["groups"] for row in g["rows"]}
    assert "Weekly rebuilds use Claude" in next(g["description"] for g in view["groups"] if g["title"] == "Wiki")
    for role in ("completion", "compactor"):
        assert rows[f"policy.{role}_agent"]["choices"] == ["claude", "codex"]
    for role in ("chief", "shaper", "reviewer"):
        assert rows[f"policy.{role}_agent"]["choices"] == ["claude"]
    path = home / "config.toml"
    original = path.read_bytes()
    for mode, reason in (("signed-out", "not signed in"), ("foreign", "unexpected"),
                         ("web", "web_search"), ("ignored", "restricted headless model catalog")):
        codex.mode = mode
        assert cli.main(["config", "policy.completion_agent", "codex"]) != 0
        assert reason in capsys.readouterr().err and path.read_bytes() == original
    codex.mode = "ok"
    batch = ["config", "--if-current", view["revision"], "--batch"]
    for model, effort in (("missing", "low"), ("other", "low"), ("other", "high")):
        edits = {"policy.compactor_" + k: {"value": v} for k, v in
                 [("model", model), ("agent", "codex"), ("effort", effort)]}
        if effort == "low":
            assert cli.main([*batch, json.dumps(edits)]) != 0 and path.read_bytes() == original
        else:
            assert cli.main([*batch, json.dumps(edits)]) == 0
    assert config.load().role_settings("compactor") == config.RoleSettings("codex", "other", "high")
    assert config.load().role_settings("completion").agent == "claude"
    assert not codex.turns and all(not s.start["dynamicTools"] for s in codex.instances if hasattr(s, "start"))
    assert cli.main(["config", "policy.compactor_agent", "claude"]) == 0
    assert config.load().role_settings("compactor") == config.ROLE_DEFAULTS["compactor"]["claude"]


@pytest.mark.parametrize("mode", ["ok", "fail", "timeout", "invalid", "no-publish", "foreign", "signed-out"])
def test_compaction_through_cli(worker, codex, mode, capsys):
    core, home = worker
    store = core.store
    core.wiki_write(COMPACTOR, "index.md", "Old", [])
    merge = store.append("packet_merged", actor="harvester:test", subject="p", payload={"wiki_delta": COMPLETION["wiki_delta"]})
    gap = core.wiki_gap(Caller.for_role("chief"), "missing", "source")["seq"]
    before = core.wiki_pending(COMPACTOR)
    assert cli.main(["config", "policy.compactor_agent", "codex"]) == 0
    codex.mode = mode
    start = store.max_seq() + 1
    codex.publish = {"through_seq": start, "seqs": [merge.seq, gap] if mode != "invalid" else [],
                     "pages": [{"path": "index.md", "content": "New", "source_seqs": [gap]}], "summary": "Changes"}
    assert cli.main(["tick", "compactor", "--dry-run"]) == 0 and not codex.turns
    assert (cli.main(["tick", "compactor"]) == 0) == (mode == "ok")
    run, = store.events(kinds=["run_recorded"])
    assert run.payload["agent"] == "codex" and (run.payload["exit_code"] == 0) == (mode == "ok")
    publications = store.events(kinds=["wiki_compacted"])
    if mode == "ok":
        assert publications[0].actor == run.actor == "compactor:" + run.payload["run_id"]
        assert store.get_cursor("compactor") == start and core.wiki_read(COMPACTOR)["content"] == "New"
        assert core.wiki_pending(COMPACTOR) == {"deltas": [], "gaps": []}
    else:
        assert not publications and store.get_cursor("compactor") == 0
        assert core.wiki_read(COMPACTOR)["content"] == "Old" and core.wiki_pending(COMPACTOR) == before
    if mode in ("foreign", "signed-out"):
        assert not codex.turns
    else:
        server, = codex.turns
        assert server.remaining > 1800 and server.fds and server.closed
        assert {t["name"] for t in server.start["dynamicTools"]} == {"wiki_read", "wiki_pending", "wiki_publish"}
        assert "outputSchema" not in server.turn and str(start) in server.turn["input"][0]["text"]
        assert all("error" in server.replies[i] for i in (1, 2, 3))
        assert not server.replies[7]["result"]["success"]
        assert json.loads(server.replies[4]["result"]["contentItems"][0]["text"]) == before
        assert json.loads(server.replies[5]["result"]["contentItems"][0]["text"])["content"] == "Old"
        assert run.payload["num_turns"] == 22 and run.payload["output_tokens"] == 66
    log = (home / "runs" / (run.payload["run_id"] + ".log")).read_text()
    output = capsys.readouterr()
    for token in config.load().tokens.values():
        assert token not in log + output.out + output.err + str(store.events())
        assert all(token not in value for value in os.environ.values())
        assert all(token not in str(s.argv) + str(getattr(s, "start", {})) for s in codex.instances)
    assert not list(home.glob("runs/*.mcp.json")) and store.verify() == []
    assert all(not s.cwd.exists() for s in codex.instances)


@pytest.mark.parametrize("mode", ["ok", "fail", "signed-out", "malformed", "incomplete", "wrong-type", "surrogate"])
def test_harvest_on_codex(world, codex, mode):
    cfg, core, home, _ = world
    cfg.policy.update(completion_agent="codex", completion_model="other", completion_effort="high")
    pid = approve(core)
    gh = FakeGh()
    pr = gh.open("feature", "Show done marks")
    pr["state"] = "MERGED"
    core.store.append("pr_opened", actor="dispatcher:test", subject=pid, payload={"branch": "feature", "pr_url": pr["url"]})
    codex.mode = mode
    expected = {**COMPLETION, "blurb": "You can now see which readings you finished.",
                "attention_reason": "The required export check failed."}
    codex.output = {"ok": json.dumps(expected), "malformed": "bad json", "incomplete": '{"summary":"missing fields"}',
                    "surrogate": json.dumps({**COMPLETION, "summary": "\ud800"}),
                    "wrong-type": json.dumps({**COMPLETION, "wiki_delta": 1})}.get(mode, codex.output)
    harvest_once(cfg, core.store, home, cmd=gh)
    assert core._packet(pid)["state"] == "merged"
    merge, = core.store.events(kinds=["packet_merged"])
    run, = core.store.events(kinds=["run_recorded"])
    assert run.payload["agent"] == "codex" and (run.payload["exit_code"] == 0) == (mode == "ok")
    record = merge.payload["completion"]
    if mode == "ok":
        assert {**{key: record[key] for key in expected if key != "wiki_delta"},
                "wiki_delta": merge.payload["wiki_delta"]} == expected
    else:
        assert record["summary"].startswith(pr["title"]) and not record["follow_ups"] and not merge.payload["wiki_delta"]
        assert "completion run" in record["summary"] and "attention_reason" not in record
    if mode == "signed-out":
        assert not codex.turns
    else:
        server, = codex.turns
        assert not server.start["dynamicTools"] and all("error" in reply for reply in server.replies.values())
        assert server.turn["outputSchema"] == completion.SCHEMA
        assert "+done" in server.turn["input"][0]["text"]
        assert server.start["model"] == "other" and server.start["config"]["model_reasoning_effort"] == "high"
        assert (run.payload["model"], run.payload["effort"]) == ("effective-model", "medium")
        assert (run.payload["input_tokens"], run.payload["cache_read_tokens"], run.payload["output_tokens"]) == (80, 20, 3)
    assert core.store.verify() == []


def test_rebuild_with_codex_compactor_uses_claude_defaults(worker, monkeypatch):
    core, home = worker
    cfg = config.load()
    cfg.policy.update(compactor_agent="codex", compactor_model="other", compactor_effort="high")

    def execute(cfg, run, timeout):
        assert run.argv[0] == "claude" and run.settings == config.ROLE_DEFAULTS["compactor"]["claude"]
        assert not run.codex_policy and not run.use_mcp and "Read,Grep,Glob" in run.argv
        return agents.RunResult(run.run_id, 0, '{"index.md":"From source"}', 1)

    monkeypatch.setattr(wiki, "export_merged_source", lambda *args: "commit")
    monkeypatch.setattr(agents, "execute", execute)
    assert wiki.rebuild(cfg, core.store, home, 1) == 0
    run, = core.store.events(kinds=["run_recorded"])
    assert run.payload["agent"] == "claude" and run.payload["effort"] == "medium"
    assert core.store.events(kinds=["rebuild_diffed"])


@pytest.mark.skipif(not shutil.which("codex"), reason="requires the Codex CLI")
def test_model_facing_tools_with_installed_app_server(worker, codex_config, tmp_path):
    """Check both tool surfaces and instructions on the wire with a populated user config."""
    core, home = worker
    requests = []
    notified = tmp_path / "notified"
    model = tmp_path / "model.md"
    model.write_text("PERSONAL_MODEL")
    compact_prompt = tmp_path / "compact.md"
    compact_prompt.write_text("PERSONAL_COMPACT")

    class Provider(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            message = {"type": "message", "role": "assistant", "id": "msg_1",
                       "content": [{"type": "output_text", "text": json.dumps(COMPLETION)}]}
            if len(requests) == 1:
                batch = {"through_seq": start, "seqs": [], "pages": [], "summary": "No changes"}
                message = {"type": "function_call", "name": "wiki_publish", "call_id": "call_1",
                           "arguments": json.dumps(batch)}
            usage = {"input_tokens": 100, "output_tokens": 50, "total_tokens": 150}
            for event in [
                {"type": "response.created", "response": {"id": "resp_1"}},
                {"type": "response.output_item.done", "item": message},
                {"type": "response.completed", "response": {"id": "resp_1", "usage": usage}},
            ]:
                self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        codex_config.parent.mkdir()
        codex_config.write_text(f"""
notify = ["/usr/bin/touch", "{notified}"]
developer_instructions = "PERSONAL_DEVELOPER"
instructions = "PERSONAL_INSTRUCTIONS"
model_instructions_file = "{model}"
experimental_compact_prompt_file = "{compact_prompt}"
model_provider = "fixture"
[model_providers.fixture]
name = "fixture"
base_url = "http://127.0.0.1:{server.server_port}/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
[mcp_servers.inherited]
command = "false"
""")
        original = codex_config.read_bytes()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            cfg = config.load()
            for role, policy in (("compactor", wiki.CODEX), ("completion", completion.CODEX)):
                headless_codex.probe(policy, config.ROLE_DEFAULTS[role]["codex"])
            research.FLOW.preflight(cfg, "codex")
            assert not requests and codex_config.read_bytes() == original
            # Persistent effort can enable a native clock independently of model metadata.
            cfg.policy.update(compactor_agent="codex", compactor_effort="persistent", completion_agent="codex")
            start = core.store.max_seq() + 1
            assert wiki.compact(cfg, core.store, home, force=True, scheduled=False, dry_run=False, timeout=20) == 0
            write = completion.writer(cfg, core.store, home, lambda pr: "", timeout=20)
            assert write({"id": "packet", "title": "Test", "body_md": "Brief"}, []) == COMPLETION
        finally:
            server.shutdown()
            thread.join()

    def tools(request):
        nested = [t for item in request["input"] for t in item.get("tools", [])]
        return [*request.get("tools", []), *nested]

    compact, follow_up, complete = requests
    assert not notified.exists() and codex_config.read_bytes() == original
    assert "PERSONAL_" not in json.dumps(requests)
    for request, role in ((compact, "compactor"), (complete, "completion")):
        developer = [block["text"] for item in request["input"] if item.get("role") == "developer"
                     for block in item["content"]]
        assert headless_codex.BASE_INSTRUCTIONS in developer
        guidance = agents.prompt(f"{role}.md").replace("{project}", cfg.name).strip()
        assert any(guidance in text for text in developer)
    for request in (compact, follow_up):
        assert {t["name"] for t in tools(request)} == {"wiki_pending", "wiki_read", "wiki_publish"}
    assert not tools(complete)
    output = complete["text"]["format"]
    assert output["type"] == "json_schema" and output["strict"] and output["schema"] == completion.SCHEMA
