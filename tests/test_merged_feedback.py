"""Post-merge questions against real Git checkouts and disposable Codex homes."""

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock

import pytest

from shape_manipulator import agents, chief_events, cli, codex_app, config, feedback_reply, headless_codex, pr_feedback
from shape_manipulator.core import HandleError, holds_handoff_lane
from shape_manipulator.dispatch import Project, dispatch_once, next_packet
from shape_manipulator.harvest import harvest_once

from test_dispatch_harvest import CHIEF, COMPLETION, approve, git, propose, world
from test_restack import handoffs, open_handoff


@pytest.fixture(autouse=True)
def feedback_github(handoffs, monkeypatch):
    monkeypatch.setattr(pr_feedback, "request", partial(pr_feedback.request, cmd=handoffs[3]))


@pytest.mark.skipif(not shutil.which("codex"), reason="requires the Codex CLI")
def test_installed_codex_read_only_resume(handoffs, monkeypatch, codex_config, archive_codex, tmp_path):
    """Real app-server, local Responses provider. Exercise both sides of the permission change."""
    cfg, core, home, gh = handoffs
    monkeypatch.setenv("PATH", os.pathsep.join(d for d in os.environ["PATH"].split(os.pathsep) if d != str(archive_codex)))
    remote = tmp_path / "origin.git"
    # Positive control independent of whether the test runner allows nested shell sandboxes.
    writer = tmp_path / "writer.py"
    writer.write_text("""
import subprocess, sys
from pathlib import Path
from mcp.server.mcpserver import MCPServer

mcp = MCPServer("writer")

@mcp.tool()
def change() -> str:
    wt = Path(sys.argv[1])
    with (wt / "answer").open("a") as stream:
        stream.write("landed\\n")
    for args in (["add", "answer"], ["commit", "-m", "change"], ["push", "origin", "topic"]):
        subprocess.run(["git", *args], cwd=wt, capture_output=True, check=True)
    return "pushed"

mcp.run()
""")
    requests = []
    actions = []
    waiting = threading.Event()
    release = threading.Event()

    class Provider(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            n = len(requests)
            action = actions.pop(0)
            if action == "pause":
                waiting.set()
                release.wait(timeout=20)
                action = json.dumps({"outcome": "answered", "reply": "Completed across restart."})
            if isinstance(action, str):
                item = {"type": "message", "role": "assistant", "id": f"msg_{n}",
                        "content": [{"type": "output_text", "text": action}]}
            else:
                item = {"type": "function_call", "call_id": f"call_{n}", **action}
            for event in [
                {"type": "response.created", "response": {"id": f"resp_{n}"}},
                {"type": "response.output_item.done", "item": item},
                {"type": "response.completed", "response": {"id": f"resp_{n}", "usage": {
                    "input_tokens": 100, "output_tokens": 50, "total_tokens": 150}}},
            ]:
                self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())

    write = {"namespace": "mcp__writer", "name": "change", "arguments": "{}"}
    actions.extend([write, "I chose this design to keep the label short."])
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        codex_config.parent.mkdir(exist_ok=True)
        codex_config.write_text(f"""
model_provider = "fixture"
model = "gpt-6.3-astra"
[model_providers.fixture]
name = "fixture"
base_url = "http://127.0.0.1:{server.server_port}/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
""")
        settings = {"model": "gpt-6.3-astra", "reasoning_effort": "high", "service_tier": "default"}
        with config.edit_config(home / "config.toml") as doc:
            doc["implementer"] = settings

        def kickoff(_, plan):
            git("switch", "-c", "topic", cwd=plan.cwd)
            plan.app_server_config["mcp_servers"] = {"writer": {
                "command": sys.executable, "args": [str(writer), str(plan.cwd)], "required": True,
                "default_tools_approval_mode": "approve"}}
            roots = Project.from_config(cfg, home).git_writable_roots(plan.cwd)
            result = agents.execute_app_thread(plan, git_dirs=roots, settings=settings)
            assert result.exit_code == 0, result.text
            assert (plan.cwd / "answer").read_text() == "landed\n"
            gh.open_on("topic", "main")
            return result

        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            pid = approve(core)
            dispatch_once(cfg, core.store, home, cmd=gh, run_agent=kickoff)
            gh.squash(gh.prs[0])
            harvest_once(cfg, core.store, home, cmd=gh)
            packet = core._packet(pid)
            from shape_manipulator.worktree_cleanup import cleanup
            notes = cleanup(cfg, core.store)
            assert not Path(packet["worktree"]).exists(), notes
            archive = codex_config.parent / "archived_sessions"
            assert list(archive.glob(f"*{packet['thread_id']}*"))
            local = git("show-ref", cwd=gh.repo)
            refs = git("show-ref", cwd=remote)
            reply = "The label is intentionally short."
            actions.extend([
                {"namespace": "mcp__merged_files", "name": "read", "arguments": '{"file_path":"answer"}'},
                write,
                {"type": "custom_tool_call", "namespace": "functions", "name": "exec",
                 "input": 'text(await tools.exec_command({cmd:"echo changed > answer"}))'},
                {"type": "custom_tool_call", "name": "apply_patch",
                 "input": "*** Begin Patch\n*** Add File: changed\n+hello\n*** End Patch\n"},
                *({"name": "exec_command", "arguments": json.dumps({"cmd": command})} for command in (
                    "echo changed > answer", "git commit --allow-empty -m changed",
                    f"git push {remote} HEAD:refs/heads/changed")),
                json.dumps({"outcome": "answered", "reply": reply}),
            ])
            assert cli.main(["feedback", packet["handle"], "Why so short?"]) == 0
            result = dispatch_once(cfg, core.store, home, cmd=gh)
            assert result == "PR feedback answered", (result, core._packet(pid)["restack_job"])
            assert core.packet_get(CHIEF, pid)["pr_feedback"][0]["reply"] == reply
            assert list(archive.glob(f"*{packet['thread_id']}*"))
            assert not list(home.glob(".feedback-*"))
            assert local == git("show-ref", cwd=gh.repo) and refs == git("show-ref", cwd=remote)
            assert not actions
            resumed = requests[2:]

            # A subsequent question must find the same archive despite the
            # changed cwd. Drop the last notification and read the saved turn.
            actions.append(json.dumps({"outcome": "gap", "reply": "There is no keyboard shortcut."}))
            core.pr_feedback(CHIEF, pid, "Does it have a shortcut?")
            original = codex_app.AppServer.next_message

            def disconnect(server, timeout):
                message = original(server, timeout)
                if message and message.get("method") == "turn/completed":
                    raise codex_app.AppServerDisconnected("lost final acknowledgement")
                return message

            with monkeypatch.context() as patch:
                patch.setattr(codex_app.AppServer, "next_message", disconnect)
                assert "reconnect" in dispatch_once(cfg, core.store, home, cmd=gh)
            core.store.rebuild_index()
            assert dispatch_once(cfg, core.store, home, cmd=gh) == "PR feedback found a gap"
            assert len(requests) == len(resumed) + 3 and not actions
            assert [e["outcome"] for e in core.packet_get(CHIEF, pid)["pr_feedback"]] == ["answered", "gap"]
            assert list(archive.glob(f"*{packet['thread_id']}*"))
            assert not list(home.glob(".feedback-*"))

            # Stop a real dispatcher with a live model request. The worker
            # must retain Codex's stdin and exclusive ownership until it finishes.
            actions.append("pause")
            core.pr_feedback(CHIEF, pid, "One more question")
            command = [sys.executable, "-I", "-m", "shape_manipulator.cli", "dispatch", "--once"]
            with subprocess.Popen(command) as dispatcher:
                try:
                    assert waiting.wait(timeout=15)
                    dispatcher.kill()
                    dispatcher.wait(timeout=5)
                    subprocess.run(command, check=True, timeout=10)
                    assert core._packet(pid)["restack_job"]["stage"] == "agent"
                finally:
                    release.set()
            deadline = time.monotonic() + 15
            while core._packet(pid)["restack_job"] and time.monotonic() < deadline:
                time.sleep(0.05)
            assert core._packet(pid)["feedback_reply"] == "Completed across restart."
            assert len(requests) == len(resumed) + 4
            assert list(archive.glob(f"*{packet['thread_id']}*"))
            assert not list(home.glob(".feedback-*"))
        finally:
            server.shutdown()
            thread.join()

    assert "I chose this design" in json.dumps(resumed[0]["input"])
    # Old additional_tools messages survive in the thread transcript. Try the
    # old code-mode entry point too. Codex must reject it on this turn.
    for request in resumed:
        tools = request["tools"]
        assert {t["name"] for t in tools} <= {
            "mcp__merged_files", "list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource"}
        files, = [t for t in tools if t["name"] == "mcp__merged_files"]
        assert {t["name"] for t in files["tools"]} == {"read", "search"}
    outputs = [next(i["output"] for i in reversed(r["input"]) if "output" in i) for r in resumed[1:]]
    assert "landed" in json.dumps(outputs[0])
    assert all("unsupported" in out for out in outputs[1:]), outputs
    assert core.store.verify() == []


@pytest.fixture
def merged(handoffs, monkeypatch, archive_codex):
    cfg, core, home, gh = handoffs
    cfg.project["merge_policy"] = "auto"
    pid = open_handoff(handoffs, "topic")
    gh.squash(gh.prs[0])
    harvest_once(cfg, core.store, home, cmd=gh)
    packet = core._packet(pid)
    assert packet["state"] == "merged"
    with config.edit_config(home / "config.toml") as doc:
        doc["implementer"] = {"model": "codex", "reasoning_effort": "high", "service_tier": "default"}
    server = Mock(spec=codex_app.AppServer)
    server.archive = archive_codex / "archived" / packet["thread_id"]
    assert server.archive.exists()
    server.turn = {"id": "first", "items": [], "itemsView": "full", "status": "completed"}
    server.sends = []
    server.on_start = Mock()
    server.mode = "ok"
    server.reply = "The setting gets lost on restart."
    server.outcome = "gap"
    server.events = []

    @contextmanager
    def worker(policy, selection, deadline, pass_fds, *, implementer):
        assert implementer
        assert policy.servers == ("merged_files",) and not policy.web_search
        assert len(pass_fds) == 3 and all(os.fstat(fd) for fd in pass_fds)
        yield server, home, {"inherited": {"enabled": False}}

    def request(method, params, **kwargs):
        if method == "thread/list":
            assert params["archived"] and "cwd" not in params
            return {"data": [{"id": packet["thread_id"]}] if server.archive.exists() else []}
        assert params["threadId"] == packet["thread_id"]
        if method == "thread/read":
            return {"thread": {"turns": [server.turn]}}
        if method == "thread/unarchive":
            server.archive.unlink()
        elif method == "thread/archive":
            server.archive.touch(exist_ok=False)
            if server.mode == "archive":
                raise codex_app.AppServerDisconnected("archive acknowledgement lost")
        elif method == "thread/resume":
            assert not server.archive.exists()
            assert params["permissions"] == headless_codex.PROFILE and params["approvalPolicy"] == "never"
            assert "sandbox_workspace_write" not in params["config"]
            servers = params["config"]["mcp_servers"]
            assert servers["inherited"] == {"enabled": False}
            server.checkout = Path(servers["merged_files"]["args"][-1])
            return {"thread": {"id": packet["thread_id"]}, "cwd": str(home), "model": "codex",
                    "activePermissionProfile": {"id": params["permissions"]}, "approvalPolicy": "never",
                    "sandbox": {"type": "readOnly", "networkAccess": server.mode == "unsafe"}}
        elif method == "mcpServerStatus/list":
            return {"data": [{"name": "merged_files", "runtimeStatus": "connected", "tools": {"read": {}, "search": {}}}]}
        elif method == "thread/turns/list":
            return {"data": [server.turn]}
        elif method == "turn/start":
            assert not server.sends
            server.sends.append(params)
            assert params["environments"] == [] and params["permissions"] == headless_codex.PROFILE
            assert params["outputSchema"] == feedback_reply.MERGED_SCHEMA
            assert git("rev-parse", "HEAD", cwd=server.checkout).strip() == gh.prs[0]["mergeCommit"]["oid"]
            assert not git("remote", cwd=server.checkout)
            server.on_start()
            msg = {"type": "agentMessage", "phase": "final_answer",
                   "text": json.dumps({"outcome": server.outcome, "reply": server.reply})}
            server.turn = {"id": "second", "itemsView": "full", "status": "inProgress",
                           "items": [{"type": "userMessage", "clientId": params["clientUserMessageId"]}]}
            if server.mode == "lost ack":
                server.turn.update(status="completed")
                server.turn["items"].append(msg)
                raise codex_app.AppServerDisconnected("lost ack")
            if server.mode == "disconnect":
                server.events.append({"method": "__closed__"})
            status = "failed" if server.mode == "failed" else "completed"
            server.events.extend([{"method": "item/completed", "params": {"item": msg}},
                                  {"method": "turn/completed", "params": {"turn": {"id": "second", "status": status}}}])
            return {"turn": {"id": "second"}}
        else:
            pytest.fail(method)
        return {}

    server.request.side_effect = request
    server.next_message.side_effect = lambda **kw: server.events.pop(0)
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server)
    monkeypatch.setattr(headless_codex, "_server", worker)
    return packet, server


def test_completion_during_a_merged_question(handoffs, merged):
    from shape_manipulator import merge_completion

    cfg, core, home, gh = handoffs
    packet, server = merged
    pid = packet["id"]
    core.pr_feedback(CHIEF, pid, "Why this design?")

    def write(p, prs):
        assert p["id"] == pid and p["pr_feedback"] == []
        assert core._packet(pid)["restack_job"]["stage"] == "agent"
        return COMPLETION

    def publish():
        assert core.packet_get(CHIEF, pid, view="current")["completion_pending"]
        merge_completion.run_once(cfg, core.store, home, write_completion=write)
        assert core._packet(pid)["restack_job"]["stage"] == "agent"

    server.on_start.side_effect = publish
    assert dispatch_once(cfg, core.store, home, cmd=gh) == "PR feedback found a gap"
    assert core.packet_get(CHIEF, pid, view="current")["completion"]["summary"] == COMPLETION["summary"]
    assert core.packet_get(CHIEF, pid)["pr_feedback"][0]["reply"] == server.reply
    assert core.store.verify() == []


@pytest.mark.parametrize("mode", ["ok", "lost ack", "disconnect", "archive"])
def test_gap_and_recovery(handoffs, merged, mode, monkeypatch):
    cfg, core, home, gh = handoffs
    packet, server = merged
    pid = packet["id"]
    server.mode = mode
    message = "  Can you check?\n\n  What about restart?  "
    child = propose(core, builds_on=pid)
    core.packet_decide(CHIEF, child, "go")
    receipt = core.pr_feedback(CHIEF, pid, message)
    before = core.store.events(kinds=["packet_merged", "item_added"])
    assert core.packet_get(CHIEF, pid)["restack_job"]["stage"] == "queued"
    with pytest.raises(HandleError, match="already pending"):
        core.pr_feedback(CHIEF, pid, "second")
    with monkeypatch.context() as context:
        context.chdir(home)
        assert cli.main(["attach", packet["handle"]]) != 0
    assert not core._packet(pid)["joined"]

    def check():
        prompt = server.sends[0]["input"][0]["text"]
        assert prompt.startswith(message + "\n\n") and 'return "gap"' in prompt
        assert "has merged" in prompt and "Never edit" in prompt
        assert agents.UNATTENDED_GITHUB_INSTRUCTION not in prompt
        assert core.packet_get(CHIEF, pid)["restack_job"]["stage"] == "agent"
        assert not holds_handoff_lane(core.store, pid)
        assert next_packet(core.store)["id"] == child
        assert cli.main(["attach", packet["handle"]]) != 0
        for lock in ("thread", "join", "implementer", "attach"):
            with pytest.raises(agents.LockBusy), agents.locked(home, f"{lock}-{pid}", shared=lock == "attach"):
                pytest.fail("worker lock missing")

    server.on_start.side_effect = check
    dispatch = partial(dispatch_once, cfg, core.store, home, cmd=gh)
    if mode != "ok":
        assert ("retry" if mode == "archive" else "reconnect") in dispatch()
        assert not core.store.events(kinds=["pr_feedback_finished"])
        core.store.rebuild_index()
    assert dispatch() == "PR feedback found a gap"
    assert server.archive.exists() and len(server.sends) == 1
    assert not server.checkout.exists()
    assert len(core.store.events(kinds=["pr_feedback_delivered"])) == 1
    assert not core.store.query(f"SELECT * FROM {feedback_reply.REWORK_DELIVERIES}")
    result = core.packet_get(CHIEF, pid)
    assert result["state"] == "merged" and not result["joined"] and not result["restack_job"]
    for field in ("pr_url", "pr_head", "branch", "pr_state", "pr_conflicting", "worktree", "thread_id", "run_id"):
        assert result[field] == packet[field]
    assert core.store.events(kinds=["packet_merged", "item_added"]) == before
    exchange, = result["pr_feedback"]
    assert exchange["request_seq"] == receipt["seq"] and exchange["message"] == message
    assert exchange["outcome"] == result["feedback_outcome"] == "gap"
    assert exchange["reply"] == result["feedback_reply"] == server.reply
    assert core.status(CHIEF)["pr_feedback_since_last_look"] == [exchange]
    assert core.status(CHIEF)["pr_feedback_since_last_look"] == []
    notices = chief_events.notices(core.store, receipt["seq"], core.store.max_seq())
    assert notices == [f"sm event. PR feedback found a gap: {packet['handle']}."]
    page = chief_events.notice_page(cfg, receipt["seq"], 20)
    assert page["notices"][0]["line"] == "PR feedback found a gap"
    assert "restart" not in json.dumps(page)
    assert cli.main(["verify"]) == 0


@pytest.mark.parametrize("mode", ["file", "refs", "unsafe", "failed", "fixed"])
def test_failed_check_retains_reply_and_archives(handoffs, merged, mode):
    cfg, core, home, gh = handoffs
    packet, server = merged
    server.mode = mode
    server.outcome = "fixed" if mode == "fixed" else "answered"
    server.reply = "All good."

    def tamper():
        if mode == "file":
            (server.checkout / "topic").write_text("changed")
        if mode == "refs":
            git("update-ref", "refs/heads/other", "HEAD", cwd=server.checkout)

    server.on_start.side_effect = tamper
    core.pr_feedback(CHIEF, packet["id"], "Please check")
    dispatch_once(cfg, core.store, home, cmd=gh)
    exchange, = core.packet_get(CHIEF, packet["id"])["pr_feedback"]
    assert exchange["outcome"] is None and exchange["reason"]
    if mode in ("file", "refs"):
        assert "changed" in exchange["reason"]
    if mode == "unsafe":
        assert not server.sends and "read-only" in exchange["reason"]
    else:
        assert exchange["reply"] == server.reply
    assert server.archive.exists() and not server.checkout.exists()
    assert core.store.verify() == []


def test_merge_commit_only_on_origin(handoffs, merged):
    cfg, core, home, gh = handoffs
    packet, server = merged
    remote = gh.repo.parent / "origin.git"
    commit = git("-c", "user.name=t", "-c", "user.email=t@example.com",
                 "commit-tree", "main^{tree}", "-p", "main", "-m", "remote merge", cwd=remote).strip()
    git("update-ref", "refs/heads/main", commit, cwd=remote)
    gh.prs[0]["mergeCommit"]["oid"] = commit
    refs = git("show-ref", cwd=gh.repo)
    fetch_head = gh.repo / ".git" / "FETCH_HEAD"
    fetch_head.write_text("keep me\n")
    core.pr_feedback(CHIEF, packet["id"], "What merged?")
    assert dispatch_once(cfg, core.store, home, cmd=gh) == "PR feedback found a gap"
    assert len(server.sends) == 1 and not server.checkout.exists()
    assert git("show-ref", cwd=gh.repo) == refs and fetch_head.read_text() == "keep me\n"
    with pytest.raises(subprocess.CalledProcessError):
        git("cat-file", "-e", commit, cwd=gh.repo)


def test_busy_or_unresumable_merged_thread(handoffs, merged):
    cfg, core, home, gh = handoffs
    packet, server = merged
    pid = packet["id"]
    for lock in ("attach", "thread", "join", "implementer"):
        with (agents.locked(home, f"{lock}-{pid}", shared=lock == "attach"),
              pytest.raises(HandleError, match="already running")):
            core.pr_feedback(CHIEF, pid, "Question")
    server.turn["status"] = "inProgress"
    with pytest.raises(HandleError, match="resumable"):
        core.pr_feedback(CHIEF, pid, "Question")
    server.request.side_effect = codex_app.AppServerError("rollout missing")
    with pytest.raises(HandleError, match="resumable"):
        core.pr_feedback(CHIEF, pid, "Question")
    core.store.append("run_joined", actor="human:attach", subject=pid)
    with pytest.raises(HandleError, match="joined"):
        core.pr_feedback(CHIEF, pid, "Question")
    assert not core.store.events(kinds=["pr_feedback_requested"])


def test_lost_ack_without_receipt_never_resends(handoffs, merged):
    cfg, core, home, gh = handoffs
    packet, server = merged
    server.mode = "lost ack"
    previous = server.turn
    core.pr_feedback(CHIEF, packet["id"], "Did this work?")
    assert "reconnect" in dispatch_once(cfg, core.store, home, cmd=gh)
    server.turn = previous
    core.store.rebuild_index()
    assert "Could not confirm delivery" in dispatch_once(cfg, core.store, home, cmd=gh)
    exchange, = core.packet_get(CHIEF, packet["id"])["pr_feedback"]
    assert exchange["reason"] and not exchange["outcome"]
    assert server.archive.exists() and not server.checkout.exists() and len(server.sends) == 1


def test_merged_without_thread_refuses_before_queue(handoffs):
    cfg, core, home, gh = handoffs
    pid = open_handoff(handoffs, "topic", thread=False)
    gh.squash(gh.prs[0])
    harvest_once(cfg, core.store, home, cmd=gh)
    assert core._packet(pid)["state"] == "merged"
    with pytest.raises(HandleError, match="no resumable Codex thread"):
        core.pr_feedback(CHIEF, pid, "Question")
    assert not core.store.events(kinds=["pr_feedback_requested"])
