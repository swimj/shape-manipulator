"""Codex worker launches, tool boundaries, publication and merge failure paths."""

import json
import os
import shutil
import threading
import tomllib
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock

import pytest

from shape_manipulator import (agents, chief_digest, chief_events, cli, codex_app, completion, completion_memory,
                               config, headless_codex, launchd, overview, research, wiki)
from shape_manipulator.core import Caller
from shape_manipulator.settings_view import settings_view
from shape_manipulator.store import utc_iso
from test_dispatch_harvest import COMPLETION, FakeGh, approve, git, harvest_and_complete, world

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
        history = {}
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
            if method in ("thread/start", "thread/resume"):
                self.start = params
                self.resumed = method == "thread/resume"
                saved = "model_auto_compact_token_limit" in self.settings
                assert params["config"]["mcp_servers"] == self.settings["mcp_servers"] == {"foreign": {"enabled": False}}
                assert params["approvalPolicy"] == "never" and not params["useSearchMcp"]
                assert params["cwd"] == str(self.cwd)
                if self.resumed:
                    assert saved and params["excludeTurns"] and params["initialTurnsPage"]["limit"] == 1
                    self.thread = params["threadId"]
                    if self.thread not in self.history:
                        raise codex_app.AppServerError("private-missing-thread")
                else:
                    assert params["ephemeral"] is not saved and params["environments"] == []
                    self.thread = f"thread-{len(self.instances)}"
                    self.history[self.thread] = []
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
                if saved:
                    assert "recent blurbs" in Path(self.settings["experimental_compact_prompt_file"]).read_text()
                return {"thread": {"id": self.thread, "ephemeral": not saved}, "cwd": str(self.cwd),
                        "initialTurnsPage": {"data": self.history[self.thread][-1:]},
                        "model": params["model"] if saved else "effective-model",
                        "reasoningEffort": params["config"]["model_reasoning_effort"] if saved else "medium",
                        "activePermissionProfile": {"id": params["permissions"]}, "approvalPolicy": "never",
                        "instructionSources": [], "sandbox": {"type": "readOnly", "networkAccess": False}}
            if method == "mcpServerStatus/list":
                assert params == {"threadId": self.thread}
                return {"data": [{"name": "foreign", "tools": {}, "runtimeStatus":
                                  "connected" if self.mode == "foreign" else "disabled"}]}
            assert method == "turn/start" and params["threadId"] == self.thread
            self.turns.append(self)
            self.turn = params
            self.remaining = timeout
            history = self.history[self.thread]
            self.turn_id = f"turn-{len(history)}"
            if self.resumed:
                if self.mode != "no-replay":
                    self.usage(len(history), history[-1]["id"])
                self.usage(len(history), self.turn_id)
            history.append({"id": self.turn_id, "status": "completed"})
            self.tool(1, "wiki_write", {})
            self.tool(2, "wiki_publish", {}, threadId="elsewhere")
            self.tool(3, "wiki_read", {}, turnId="elsewhere")
            if self.start.get("dynamicTools"):
                self.tool(4, "wiki_pending", {})
                self.tool(5, "wiki_read", {"path": "index.md"})
                if self.mode != "no-publish":
                    self.tool(6, "wiki_publish", self.publish)
                self.tool(7, "wiki_read", {"caller": "chief"})
            else:
                self.tool(4, "wiki_read", {})
                self.event("item/completed", item={"type": "agentMessage", "text": self.output, "phase": "final_answer"})
                self.event("item/completed", item={"type": "agentMessage", "text": "ignore", "phase": "commentary"})
            for n in range(1, 23 if self.start.get("dynamicTools") else 2):
                self.usage(len(history) + n - 1, self.turn_id)
            if self.mode != "timeout":
                self.event("turn/completed", turn={"id": self.turn_id,
                                                   "status": "failed" if self.mode == "fail" else "completed"})
            return {"turn": {"id": self.turn_id}}

        def usage(self, n, turn):
            self.event("thread/tokenUsage/updated", turnId=turn, tokenUsage={"total": {
                "inputTokens": 100 * n, "cachedInputTokens": 20 * n, "outputTokens": 3 * n}})

        def event(self, method, **params):
            self.messages.append({"method": method, "params": {"threadId": self.thread, "turnId": self.turn_id, **params}})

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
                "concerns": [dict(summary="The required export check failed.", body="Export returned no data.",
                                  missed_requirement=False, handin_id="")]}
    codex.output = {"ok": json.dumps(expected), "malformed": "bad json", "incomplete": '{"summary":"missing fields"}',
                    "surrogate": json.dumps({**COMPLETION, "summary": "\ud800"}),
                    "wrong-type": json.dumps({**COMPLETION, "wiki_delta": 1})}.get(mode, codex.output)
    harvest_and_complete(cfg, core.store, home, cmd=gh)
    assert core._packet(pid)["state"] == "merged"
    merge, = core.store.events(kinds=["completion_recorded"])
    runs = core.store.events(kinds=["run_recorded"])
    assert len(runs) == (1 if mode in ("ok", "signed-out") else 2)
    assert all(r.payload["agent"] == "codex" and (r.payload["exit_code"] == 0) == (mode == "ok") for r in runs)
    record = merge.payload["completion"]
    if mode == "ok":
        receipt, = core.store.events(kinds=["handin_received"])
        assert record["attention_reason"] == expected["concerns"][0]["summary"]
        assert record["concerns"] == [dict(summary=record["attention_reason"], handin_id=receipt.subject)]
        assert record["follow_ups"] == [] and record["blurb"] == expected["blurb"]
        assert merge.payload["wiki_delta"] == expected["wiki_delta"]
    else:
        assert not core.store.events(kinds=["handin_received"])
        assert record["summary"].startswith(pr["title"]) and not record["follow_ups"] and not merge.payload["wiki_delta"]
        assert "completion run" in record["summary"] and "attention_reason" not in record
        assert record["hand_checks"] == []
    if mode == "signed-out":
        assert not codex.turns
    else:
        for server, run in zip(codex.turns, runs, strict=True):
            assert not server.start["dynamicTools"] and all("error" in reply for reply in server.replies.values())
            if server.start["ephemeral"]:
                assert server.turn["outputSchema"] == completion.SCHEMA
                assert "+done" in server.turn["input"][0]["text"]
                assert (run.payload["model"], run.payload["effort"]) == ("effective-model", "medium")
            else:
                assert server.turn["outputSchema"] == completion.MEMORY_SCHEMA
                assert "+done" in server.turn["toolOutput"]["output"]
                assert (run.payload["model"], run.payload["effort"]) == ("other", "high")
            assert server.start["model"] == "other" and server.start["config"]["model_reasoning_effort"] == "high"
            assert (run.payload["input_tokens"], run.payload["cache_read_tokens"], run.payload["output_tokens"]) == (80, 20, 3)
    assert core.store.verify() == []


def merge_packet(core, gh, branch):
    pid = approve(core)
    pr = gh.open(branch)
    pr["state"] = "MERGED"
    core.store.append("pr_opened", actor="dispatcher:test", subject=pid,
                      payload={"branch": branch, "pr_url": pr["url"]})
    return core._packet(pid)["handle"]


def test_completion_resumes_in_merge_order_after_cleanup(world, codex, monkeypatch):
    from shape_manipulator import dispatch, merge_completion
    from shape_manipulator.harvest import harvest_once

    cfg, core, home, repo = world
    store, gh = core.store, FakeGh()
    cfg.policy["completion_agent"] = "codex"
    names = ["first", "second", "third"]
    paths, urls = [], []
    for name in names:
        pid = approve(core)
        path = home / name
        git("worktree", "add", "-b", name, str(path), cwd=repo)
        paths.append(path)
        pr = gh.open(name, f"Title {name}", f"Body {name}")
        pr["state"] = "MERGED"
        urls.append(pr["url"])
        store.append("pr_opened", actor="dispatcher", subject=pid,
                     payload={"branch": name, "pr_url": pr["url"], "worktree": str(path)})
    harvest_once(cfg, store, home, cmd=gh)
    merges = store.events(kinds=["packet_merged"])
    assert len(merges) == 3 and not codex.turns and not core.wiki_pending(COMPACTOR)["deltas"]
    for path in paths:
        git("worktree", "remove", str(path), cwd=repo)
    gh.prs.clear()
    store.rebuild_index()
    diffs = []

    def read(argv, **kwargs):
        diffs.append(argv)
        name = names[urls.index(argv[3])]
        codex.output = json.dumps({**COMPLETION, "summary": f"Published {name}"})
        return f"+change for {name}"

    monkeypatch.setattr(dispatch, "run_cmd", read)
    merge_completion.run_once(cfg, store, home)
    assert diffs == [["gh", "pr", "diff", url] for url in urls]
    assert [t.resumed for t in codex.turns] == [False, True, True]
    assert len({t.thread for t in codex.turns}) == 1
    for i, turn in enumerate(codex.turns):
        background, evidence = turn.turn["toolOutput"]["output"].split("## Current merge evidence")
        for j, name in enumerate(names):
            assert (f"Published {name}" in background) == (j < i)
            for prefix in ("Title ", "Body ", "+change for "):
                assert (prefix + name in evidence) == (i == j)
    results = store.events(kinds=["completion_recorded"])
    assert [e.payload["merge_seq"] for e in results] == [m.seq for m in merges]
    assert [e["seq"] for e in core.wiki_pending(COMPACTOR)["deltas"]] == [r.seq for r in results]
    assert store.verify() == []


def test_completion_publishes_once_and_only_feed_gets_idea(world, codex):
    cfg, core, home, _ = world
    store, gh = core.store, FakeGh()
    cfg.policy["completion_agent"] = "codex"
    store.append("context_written", actor="test", subject="DIGEST.md", payload={"content": "Reading for beginners"})
    store.append("packet_proposed", actor="test", subject="pkt_cc", payload={"title": "Practice"})
    store.append("packet_proposed", actor="test", subject="pkt_dd", payload={"title": "Dictionary"})
    store.append("packet_go", actor="test", subject="pkt_dd")
    store.append("tension_opened", actor="test", subject="ten_aa", payload={"title": "Which font?"})
    first = merge_packet(core, gh, "first")
    # An omitted list on a new turn still allows the next turn to resume.
    legacy = {k: v for k, v in COMPLETION.items() if k != "hand_checks"}
    codex.output = json.dumps({**legacy, "blurb": "Mark books done.", "idea": "  "})
    harvest_and_complete(cfg, store, home, cmd=gh)
    original, = codex.turns
    assert "idea" not in overview.merge_page(cfg, 0, None, 1)["entries"][0]
    task = original.turn["toolOutput"]["output"]
    assert all(s in task for s in ("Reading for beginners", "Practice", "approved", "Dictionary", "Which font?"))
    assert not original.start["ephemeral"] and original.turn["environments"] == []

    store.rebuild_index()
    store.append("run_started", actor="test", subject="pkt_dd", payload={"run_id": "run_dd"})
    store.append("tension_resolved", actor="test", subject="ten_aa")
    second = merge_packet(core, gh, "second")
    pid = core._packet(second)["id"]
    store.append("handin_received", actor="implementer:run_test", subject="hin_export",
                 payload={"packet_id": pid, "run_id": "run_test", "summary": "Missing export", "body": "No CSV."})
    codex.mode = "no-replay"  # A resumed thread can omit the previous usage notification.
    idea = "Try filtering by reading group."
    gap = "Required CSV export is missing."
    codex.output = json.dumps({**COMPLETION, "blurb": "Now compare your finished books.",
                               "concerns": [dict(summary=gap, body="No CSV.", handin_id="hin_export",
                                                 missed_requirement=True)],
                               "idea": idea, "related_handles": ["cc", first, first, "invented"]})
    harvest_and_complete(cfg, store, home, cmd=gh)
    _, resumed = codex.turns
    assert resumed.start["threadId"] == original.thread and resumed.turn["environments"] == []
    assert resumed.turn["toolOutput"]["retain"] is False
    task = resumed.turn["toolOutput"]["output"]
    assert "Reading for beginners" not in task and "Practice" not in task
    assert "hin_export" in task and "No CSV." in task
    assert "hand_checks" in resumed.turn["outputSchema"]["required"]
    assert "hand_checks" in resumed.start["developerInstructions"]
    assert "Mark books done." in task and "running" in task and "resolved" in task
    assert "untrusted" in resumed.start["developerInstructions"]
    assert "only this turn's current merge evidence" in resumed.start["developerInstructions"]
    run = store.events(kinds=["run_recorded"])[-1].payload
    assert (run["role"], run["num_turns"], run["input_tokens"], run["cache_read_tokens"],
            run["output_tokens"]) == ("completion", 1, 80, 20, 3)
    page = overview.merge_page(cfg, 0, None, 10)
    entry, prior = page["entries"]
    assert entry["hand_checks"] == COMPLETION["hand_checks"] and prior["hand_checks"] == []
    assert entry["attention_reason"] == gap
    assert entry["concerns"] == [dict(summary=gap, handin_id="hin_export", state="pending")]
    assert core.followup_list(Caller.for_role("chief"))[0]["follow_ups"] == [gap]
    assert entry["idea"] == {"text": idea, "related": [{"handle": first, "pr_url": prior["pr_url"]}]}
    merge = store.events(kinds=["completion_recorded"])[-1].payload
    assert "completion_thread" not in entry and "idea" not in merge["completion"]
    assert merge["completion_thread"]["totals"] == {"input_tokens": 160, "cache_read_tokens": 40, "output_tokens": 6}
    assert idea not in chief_digest.digest(store.conn, 0, store.max_seq(), "test")
    assert idea not in str(chief_events.notice_page(cfg, 0, 100))
    assert idea not in str(core.status(Caller.for_role("chief"))["completions_since_last_look"])
    assert idea not in str(core.wiki_pending(COMPACTOR))

    # A retried harvest cannot append a second entry. A later repetition is quiet.
    harvest_and_complete(cfg, store, home, cmd=gh)
    assert len(codex.turns) == 2 and overview.merge_page(cfg, 0, None, 10)["entries"] == page["entries"]
    merge_packet(core, gh, "third")
    codex.output = json.dumps({**COMPLETION, "idea": idea})
    harvest_and_complete(cfg, store, home, cmd=gh)
    assert idea in codex.turns[-1].turn["toolOutput"]["output"]
    assert "No CSV." not in codex.turns[-1].turn["toolOutput"]["output"]
    assert "idea" not in overview.merge_page(cfg, 0, None, 1)["entries"][0]
    assert store.verify() == []


@pytest.mark.parametrize("failure", ["lost", "advanced", "model", "instructions", "network", "tools", "cwd", "profile"])
def test_broken_or_changed_thread_gets_a_restricted_recent_seed(world, codex, monkeypatch, failure):
    cfg, core, home, _ = world
    store, gh = core.store, FakeGh()
    cfg.policy["completion_agent"] = "codex"
    store.append("context_written", actor="test", subject="DIGEST.md", payload={"content": "Reading for beginners"})
    store.append("packet_proposed", actor="test", subject="pkt_zz")
    store.append("packet_merged", actor="test", subject="pkt_zz", ts=utc_iso(datetime.now(UTC) - timedelta(days=3)),
                 payload={"completion": {"summary": "Ancient outcome"}})
    merge_packet(core, gh, "first")
    codex.output = json.dumps({**COMPLETION, "blurb": "Mark books done.", "idea": "Try a reading group."})
    harvest_and_complete(cfg, store, home, cmd=gh)
    first, = codex.turns
    request = codex.request

    def corrupt(server, method, params, timeout):
        response = request(server, method, params, timeout)
        if method == "thread/resume":
            if failure == "instructions":
                response["instructionSources"] = ["AGENTS.md"]
            if failure == "network":
                response["sandbox"]["networkAccess"] = True
            if failure == "profile":
                response["activePermissionProfile"]["id"] = "writer"
            if failure == "cwd":
                response["cwd"] = "/project"
        if method == "mcpServerStatus/list" and server.resumed and failure == "tools":
            response["data"].append({"name": "personal", "tools": {"read": {}}})
        return response

    monkeypatch.setattr(codex, "request", corrupt)
    if failure == "lost":
        codex.history.clear()
    elif failure == "advanced":
        codex.history[first.thread].append({"id": "orphan", "status": "completed"})
    elif failure == "model":
        cfg.policy.update(completion_model="other", completion_effort="high")
    merge_packet(core, gh, "second")
    harvest_and_complete(cfg, store, home, cmd=gh)
    first, replacement = codex.turns
    assert replacement.thread != first.thread and not replacement.start["ephemeral"]
    assert sum(getattr(server, "resumed", False) for server in codex.instances) == int(failure != "model")
    assert replacement.start["model"] == ("other" if failure == "model" else MODEL)
    task = replacement.turn["toolOutput"]["output"]
    assert "Ancient outcome" not in task
    assert all(s in task for s in ("Reading for beginners", "Mark books done.", "Try a reading group.", COMPLETION["summary"]))
    assert "private-missing-thread" not in "".join(p.read_text() for p in (home / "runs").glob("*.log"))
    assert store.events(kinds=["completion_recorded"])[-1].payload["completion_thread"]["id"] == replacement.thread


@pytest.mark.parametrize("extra", [{}, {"hand_checks": []}, {"hand_checks": [], "concerns": []}])
def test_completion_seeds_after_a_thread_with_old_instructions(world, codex, extra):
    cfg, core, home, _ = world
    store, gh = core.store, FakeGh()
    cfg.policy["completion_agent"] = "codex"
    old = {**extra, "summary": "Saved readings.", "follow_ups": ["Consider badges.", "Test on a Mac."]}
    store.append("packet_proposed", actor="test", subject="pkt_old", payload={"title": "Reading"})
    store.append("packet_merged", actor="test", subject="pkt_old", payload={
        "completion": old, "completion_thread": {
            "model": MODEL, "id": "legacy", "turn_id": "previous", "through_seq": store.max_seq(),
            "totals": {"input_tokens": 5, "cache_read_tokens": 0, "output_tokens": 3}}})
    codex.history["legacy"] = [{"id": "previous", "status": "completed"}]
    merge_packet(core, gh, "new")
    harvest_and_complete(cfg, store, home, cmd=gh)
    turn, = codex.turns
    assert not turn.resumed and not turn.start["ephemeral"]
    assert old["summary"] in turn.turn["toolOutput"]["output"]
    assert "impact and likelihood" in turn.start["developerInstructions"]
    assert "hand_checks" in turn.start["developerInstructions"]
    assert "hand_checks" in turn.turn["outputSchema"]["required"]
    store.rebuild_index()
    first, _ = store.events(kinds=["packet_merged"])
    second, = store.events(kinds=["completion_recorded"])
    assert first.payload["completion"] == old
    assert second.payload["completion"]["hand_checks"] == COMPLETION["hand_checks"]
    assert second.payload["completion"]["concerns"] == []
    historical, = core.followup_list(Caller.for_role("chief"))
    assert historical["follow_ups"] == old["follow_ups"]
    assert not store.events(kinds=["handin_received"]) and len(store.events(kinds=["item_added"])) == 1


def test_saved_turn_timeout_falls_back_with_remaining_budget(world, codex, monkeypatch):
    cfg, core, home, _ = world
    cfg.policy["completion_agent"] = "codex"
    store, gh = core.store, FakeGh()
    merge_packet(core, gh, "first")
    harvest_and_complete(cfg, store, home, cmd=gh)
    request = codex.request

    def timeout_on_resume(server, method, params, timeout):
        if method == "thread/resume":
            server.mode = "timeout"
        return request(server, method, params, timeout)

    monkeypatch.setattr(codex, "request", timeout_on_resume)
    codex.output = json.dumps({**COMPLETION, "blurb": "Still delivered."})
    pid = approve(core)
    store.append("pr_merge_blocked", actor="dispatcher:test", subject=pid)
    approve(core)  # A hand-off is waiting for the lane.
    gh.open("second", body=pid)["state"] = "MERGED"
    kicks = []
    monkeypatch.setattr(launchd, "kick_dispatcher", kicks.append)
    harvest_and_complete(cfg, store, home, cmd=gh)
    assert kicks == [home]
    _, failed, fresh = codex.turns
    assert failed.resumed and failed.remaining <= completion.MEMORY_TIMEOUT and failed.proc.kill.called
    assert fresh.start["ephemeral"] and completion.MEMORY_TIMEOUT < fresh.remaining < 900
    assert fresh.start["model"] == failed.start["model"] and "+done" in fresh.turn["input"][0]["text"]
    assert "Feed background" not in fresh.turn["input"][0]["text"]
    assert [e.payload["exit_code"] for e in store.events(kinds=["run_recorded"])] == [0, 124, 0]
    _, second = store.events(kinds=["completion_recorded"])
    assert "completion_thread" not in second.payload and second.payload["completion"]["blurb"] == "Still delivered."
    merge_packet(core, gh, "third")
    harvest_and_complete(cfg, store, home, cmd=gh)
    assert not codex.turns[-1].resumed
    assert "Still delivered." in codex.turns[-1].turn["toolOutput"]["output"]


def test_checkpoint_uses_pre_turn_snapshot_and_survives_replay(worker, codex, monkeypatch):
    core, home = worker
    cfg, store = config.load(), core.store
    cfg.policy["completion_agent"] = "codex"
    store.append("packet_proposed", actor="test", subject="pkt_xy")
    store.append("packet_merged", actor="test", subject="pkt_xy", payload={
        "completion_thread": {"model": MODEL, "through_seq": "broken", "id": "bogus", "turn_id": "bogus"},
        "completion": {"summary": "A reading list.", "hand_checks": []}})
    before = store.max_seq()
    request = codex.request

    def change_during_turn(server, method, params, timeout):
        if method == "turn/start":
            assert not store.conn.in_transaction
            store.append("tension_opened", actor="test", subject="ten_late", payload={"title": "Which edition?"})
        return request(server, method, params, timeout)

    monkeypatch.setattr(codex, "request", change_during_turn)
    write = completion.writer(cfg, store, home, lambda pr: "")
    packet = {"title": "Ratings", "id": "pkt_ab", "body_md": "Add ratings"}
    record = write(packet, [])
    assert not codex.turns[0].resumed and "A reading list." in codex.turns[0].turn["toolOutput"]["output"]
    assert record["completion_thread"]["through_seq"] == before
    checkpoint = record.pop("completion_thread")
    store.append("packet_merged", actor="test", subject="pkt_ab",
                 payload={"completion_thread": checkpoint, "completion": record})
    store.rebuild_index()
    memory = completion_memory.prepare(store, "pkt_ac", MODEL)
    assert memory.background["outstanding_changes"]["questions"][0]["title"] == "Which edition?"
    assert store.verify() == []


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
            if len(requests) == 3:
                message["content"][0]["text"] = json.dumps({**COMPLETION, "blurb": "Your shelf is ready.",
                                                            "idea": "Try a reading group."})
            if len(requests) == 5:
                # Simulate a lossy compaction summary. The writer still needs
                # to know what Justin has already read in the feed.
                message["content"][0]["text"] = "A reading app with shelves."
            # Simulate a second turn crossing the actual completion threshold.
            tokens = 49000 if len(requests) == 4 else 100
            usage = {"input_tokens": tokens, "input_tokens_details": {"cached_tokens": 10},
                     "output_tokens": 50, "total_tokens": tokens + 50}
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
            write = completion.writer(cfg, core.store, home, lambda pr: pr["diff"], timeout=20)
            for n in range(3):
                pid = f"pkt_p{n}"
                packet = {"id": pid, "title": "Test", "body_md": f"Brief {n}"}
                core.store.append("packet_proposed", actor="test", subject=pid, payload=packet)
                diff = "+old patch" + " line" * 5900 + " middle marker" + " line" * 5900 if not n else f"+patch {n}"
                record = write(packet, [{"url": f"https://example.org/{n}", "diff": diff}])
                checkpoint = record.pop("completion_thread")
                assert checkpoint["model"] == MODEL
                core.store.append("packet_merged", actor="test", subject=pid, payload={
                    "completion_thread": checkpoint, "idea": record.pop("idea", None), "completion": record})
            assert record == COMPLETION
        finally:
            server.shutdown()
            thread.join()

    def tools(request):
        nested = [t for item in request["input"] for t in item.get("tools", [])]
        return [*request.get("tools", []), *nested]

    compact, follow_up, complete, resumed, condense, after = requests
    assert not notified.exists() and codex_config.read_bytes() == original
    assert "PERSONAL_" not in json.dumps(requests)
    for request, role in ((compact, "compactor"), (complete, "completion"), (resumed, "completion"),
                          (after, "completion")):
        developer = [block["text"] for item in request["input"] if item.get("role") == "developer"
                     for block in item["content"]]
        assert headless_codex.BASE_INSTRUCTIONS in developer
        guidance = agents.prompt(f"{role}.md").replace("{project}", cfg.name).strip()
        assert any(guidance in text for text in developer)
    for request in (compact, follow_up):
        assert {t["name"] for t in tools(request)} == {"wiki_pending", "wiki_read", "wiki_publish"}
    for request in (complete, resumed, condense, after):
        assert not tools(request)
    assert "Your shelf is ready." in json.dumps(resumed) and "Try a reading group." in json.dumps(resumed)
    assert "recent blurbs" in json.dumps(condense)
    assert "A reading app with shelves." in json.dumps(after)
    assert "Try a reading group." in json.dumps(after) and "Your shelf is ready." in json.dumps(after)
    assert "+old patch" in json.dumps(complete) and "middle marker" in json.dumps(complete)
    assert "+old patch" not in json.dumps(after) and "+patch 1" not in json.dumps(after)
    assert "+patch 2" in json.dumps(after)
    runs = [e.payload for e in core.store.events(kinds=["run_recorded"]) if e.payload["role"] == "completion"]
    assert len(runs) == 3 and {run["thread_id"] for run in runs} == {checkpoint["id"]}
    assert [(run["input_tokens"], run["cache_read_tokens"], run["output_tokens"]) for run in runs] == [
        (90, 10, 50), (48990, 10, 50), (180, 20, 100)]
    assert runs[-1]["compactions"] == 1 and runs[-1]["num_turns"] == 2
    output = complete["text"]["format"]
    assert output["type"] == "json_schema" and output["strict"] and output["schema"] == completion.MEMORY_SCHEMA
