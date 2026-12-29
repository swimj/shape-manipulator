"""Disposable hand-off threads with a real bare Git origin and fake GitHub and Codex."""

import json
from contextlib import closing
from datetime import date
from functools import partial
from pathlib import Path

import pytest

from shape_manipulator import (
    agents, check_fix, chief_digest, chief_events, cli, codex_app, conflicts, landing, launchd, pr_checks, pr_feedback, routes,
)
from shape_manipulator.core import HandleError, holds_handoff_lane
from shape_manipulator.dispatch import dispatch_once
from shape_manipulator.inspection import GitHubHTTPError
from shape_manipulator.overview import heartbeat, snapshot
from shape_manipulator.store import Store

from test_dispatch_harvest import CHIEF, Writer, approve, git, harvest_and_complete, world
from test_pr_feedback import FeedbackServer, report
from test_restack import advance, approve_landing, commit_file, handoffs, merge_number, open_handoff, open_layer, stack, tick


FAIL = {"name": "mac", "status": "COMPLETED", "conclusion": "FAILURE"}
PASS = {"name": "mac", "status": "COMPLETED", "conclusion": "SUCCESS"}
EXTERNAL = {"context": "external", "state": "ERROR", "targetUrl": "https://ci.test/1"}


class CheckServer(FeedbackServer):
    outcomes = {"fixed", "unrelated", "undetermined", "needs_decision"}


@pytest.fixture
def live(handoffs, monkeypatch):
    """Exercise the real paged check reader, including matched Actions job and step."""
    cfg, core, home, gh = handoffs
    cfg.project["github"] = "gh/o/demo"
    monkeypatch.setattr(pr_feedback, "request", partial(pr_feedback.request, cmd=gh))
    gh.logs = []
    gh.wakes = []
    monkeypatch.setattr(launchd, "kick_dispatcher", gh.wakes.append)

    def get(api, path):
        pr = gh.prs[int(api.number) - 1]
        sha = pr["headRefOid"]
        if path == "actions/jobs/9":
            return {"id": 9, "head_sha": sha, "check_run_url": "https://gh/api/42", "status": "completed",
                    "run_attempt": 1, "steps": [{"name": "unit tests", "number": 2, "conclusion": "failure"}]}
        assert path.startswith(f"commits/{sha}/")
        if "check-runs" in path:
            runs = [{"name": row["name"], "id": 42, "head_sha": sha, "status": row["status"].lower(),
                     "conclusion": row["conclusion"].lower(), "app": {"slug": "github-actions"},
                     "url": "https://gh/api/42", "details_url": "https://gh/o/demo/actions/runs/22/job/9"}
                    for row in pr["statusCheckRollup"] if "name" in row]
            return {"total_count": len(runs), "check_runs": runs}
        statuses = [{"context": row["context"], "state": row["state"].lower(), "id": 13 + index,
                     "target_url": row["targetUrl"]} for index, row in enumerate(pr["statusCheckRollup"]) if "context" in row]
        return {"sha": sha, "statuses": statuses, "total_count": len(statuses)}

    def log(api, path, budget):
        assert path == "actions/jobs/9/steps/2/logs"
        gh.logs.append(path)
        return {"log": "Expected 2, got 3", "log_truncated": False}

    monkeypatch.setattr(pr_checks._GitHub, "get", get)
    monkeypatch.setattr(pr_checks._GitHub, "log", log)
    return handoffs


def harvest(env):
    cfg, core, home, gh = env
    return harvest_and_complete(cfg, core.store, home, cmd=gh, write_completion=Writer())


def push(gh, packet, text):
    wt = Path(packet["worktree"])
    commit_file(wt, "patch", text)
    git("push", "origin", packet["branch"], cwd=wt)
    gh.prs[0]["headRefOid"] = gh.head(packet["branch"])


@pytest.mark.parametrize(("policy", "disconnect"), [
    ("review", None), ("auto", None), ("review", "lost ack"), ("review", "mid-turn"),
])
def test_automatic_repair(live, policy, disconnect, monkeypatch, archive_codex):
    cfg, core, home, gh = live
    cfg.project["merge_policy"] = policy
    pid = open_handoff(live, "topic")
    packet = core._packet(pid)
    pr, = gh.prs
    assert agents.CHECK_INSTRUCTION in agents.kickoff_task(cfg, packet)
    assert agents.INBOX_INSTRUCTION in agents.kickoff_task(cfg, packet)
    pr["statusCheckRollup"] = [FAIL, {"status": "IN_PROGRESS"}, EXTERNAL]
    harvest(live)
    assert core._packet(pid)["restack_job"] is None
    assert "Checks failed" in cli.board(cfg, core.store, home)
    pr["statusCheckRollup"] = [FAIL, EXTERNAL]
    harvest(live)
    assert home in gh.wakes and not gh.logs
    seq = core.store.max_seq()
    harvest(live)
    assert core.store.max_seq() == seq
    assert core.status(CHIEF, peek=True)["merge_blocked" if policy == "auto" else "in_flight"][0]["check_fix"]["stage"] == "queued"
    assert core.packet_get(CHIEF, pid, view="current")["check_fix"]["failed"] == ["external", "mac"]
    assert "Check fix queued" in cli.board(cfg, core.store, home)
    assert snapshot(cfg)["packets"][0]["check_fix"]["stage"] == "queued"
    core.store.rebuild_index()

    def start(prompt):
        from shape_manipulator.mcp_server import RoleTokenVerifier

        assert "Automatic notification" in prompt and "from Justin" not in prompt
        assert "untrusted evidence" in prompt and "Never weaken" in prompt and "handin_submit" in prompt
        assert prompt.count(agents.UNATTENDED_GITHUB_INSTRUCTION) == 1
        assert "You may rerun a failed job once with `gh`." in prompt
        assert agents.INBOX_INSTRUCTION in prompt
        assert "pending_handin_list" in prompt and "pending_handin_get" in prompt
        assert "fail repeatedly or hold up work" in prompt
        assert packet["pr_head"] in prompt and pr["url"] in prompt and pr["headRefName"] in prompt
        assert "Expected 2, got 3" in prompt and "actions/runs/22/job/9" in prompt and "unit tests" in prompt
        assert "external" in prompt and EXTERNAL["targetUrl"] in prompt and "outside GitHub Actions" in prompt
        assert ("once checks pass" in prompt) == (policy == "auto")
        assert ("Leave the PR open" in prompt) == (policy == "review")
        assert holds_handoff_lane(core.store, pid) == (policy == "auto")
        assert snapshot(cfg)["packets"][0]["check_fix"]["stage"] == "agent"
        assert "Check fix running" in cli.board(cfg, core.store, home)
        path = Path(server.inbox["args"][-1])
        caller = RoleTokenVerifier(cfg, core).caller(json.loads(path.read_text())["token"])
        assert core.handin_submit(caller, "external broken", "CI issue")["id"]
        with pytest.raises(HandleError, match="check fix is in progress"):
            core.pr_feedback(CHIEF, pid, "Another revision")
        with pytest.raises(HandleError, match="check fix is in progress"):
            core.pr_rebase(CHIEF, pid)
        push(gh, packet, "fixed")
        pr["statusCheckRollup"] = [PASS]
        if policy == "auto":
            gh.squash(pr)
        harvest(live)
        assert not core.store.events(kinds=["packet_merged"])

    server = CheckServer(packet, archive_codex, start, report("fixed", "Corrected the sum."), disconnect)
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server.server)
    dispatch = partial(dispatch_once, cfg, core.store, home, cmd=gh)
    if disconnect:
        assert "reconnect" in dispatch()
        harvest(live)
        core.store.rebuild_index()
    assert "verifying" in dispatch()
    assert len(gh.logs) == server.methods.count("turn/start") == 1
    assert core._packet(pid)["check_fix"]["stage"] == "verify"
    assert "Expected 2, got 3" not in str(core.store.events())
    core.store.rebuild_index()
    harvest(live)
    harvest(live)
    p = core.packet_get(CHIEF, pid)
    assert p["pr_head"] == pr["headRefOid"] != packet["pr_head"]
    assert p["state"] == ("pr_open" if policy == "review" else "merged")
    assert p["check_fix"]["outcome"] == "fixed" and p["check_fix"]["diagnosis"] == "Corrected the sum."
    assert not p["check_fix"]["pending"] and not p["check_fix"]["failed"]
    assert not p["pr_feedback"] and not p["restack_job"] and not p["feedback_reply"]
    assert not core.status(CHIEF)["pr_feedback_since_last_look"]
    counts, = routes.report(cfg.db_path, date.min)["handoffs"]
    assert counts["check_fix_turns"] == 1 and counts["pr_feedback_turns"] == 0
    assert core.store.verify() == []


@pytest.mark.parametrize("outcome", ["unrelated", "undetermined", "needs_decision", "fixed"])
def test_no_push_and_unavailable_log(live, outcome, monkeypatch, archive_codex):
    cfg, core, home, gh = live
    pid = open_handoff(live, "topic")
    packet = core._packet(pid)
    gh.prs[0]["statusCheckRollup"] = [FAIL]
    before = heartbeat(cfg)["needs_you"]
    harvest(live)

    def denied(*a):
        raise GitHubHTTPError(403)

    def start(prompt):
        assert "Missing GitHub permission" in prompt and "actions/runs/22/job/9" in prompt

    monkeypatch.setattr(pr_checks._GitHub, "log", denied)
    server = CheckServer(packet, archive_codex, start, report(outcome, "Diagnosis or question"), None)
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server.server)
    dispatch_once(cfg, core.store, home, cmd=gh)
    harvest(live)
    core.store.rebuild_index()
    harvest(live)
    p = core._packet(pid)
    assert not p["restack_job"] and p["pr_head"] == packet["pr_head"]
    state = snapshot(cfg)["packets"][0]["check_fix"]
    assert state["diagnosis"] == "Diagnosis or question"
    assert state["outcome"] == (None if outcome == "fixed" else outcome)
    attention = outcome in ("needs_decision", "fixed")
    assert bool(state.get("attention")) == attention
    assert (heartbeat(cfg)["needs_you"] != before) == attention
    assert ("Needs you · PR checks" in cli.board(cfg, core.store, home)) == attention
    assert ("PR checks need you" in chief_digest.digest(core.store.conn, 0, core.store.max_seq(), "s")) == attention
    assert len(core.store.events(kinds=["pr_check_fix_requested"])) == 1
    if attention:
        gh.squash(gh.prs[0])
        harvest(live)
        checks = core._packet(pid)["check_fix"]
        assert checks["diagnosis"] == "Diagnosis or question"
        assert not checks.get("attention") and not checks["failed"]
    assert core.store.verify() == []


@pytest.mark.parametrize("reset", ["passing", "feedback"])
def test_limit_on_successive_failing_heads(live, reset, monkeypatch, archive_codex):
    cfg, core, home, gh = live
    pid = open_handoff(live, "topic")
    pr, = gh.prs
    pr["statusCheckRollup"] = [EXTERNAL]
    harvest(live)
    for n in (1, 2):
        p = core._packet(pid)
        assert p["check_fix"]["stage"] == "queued"
        text = f"Pushed fix {n}"

        def fix(prompt):
            assert EXTERNAL["targetUrl"] in prompt and not gh.logs
            push(gh, p, text)

        server = CheckServer(p, archive_codex, fix, report("fixed", text), None)
        monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server.server)
        assert "verifying" in dispatch_once(cfg, core.store, home, cmd=gh)
        core.store.rebuild_index()
        if n == 2:
            pr["statusCheckRollup"] = [{"status": "QUEUED"}]
            harvest(live)
            assert not core._packet(pid)["check_fix"].get("attention")
            pr["statusCheckRollup"] = [EXTERNAL]
        harvest(live)
        assert core._packet(pid)["check_fix"]["attempts"] == n

    harvest(live)
    assert dispatch_once(cfg, core.store, home, cmd=gh) == "nothing to dispatch"
    assert len(core.store.events(kinds=["pr_check_fix_sending"])) == 2
    board = cli.board(cfg, core.store, home)
    assert "Needs you · PR checks" in board and "Pushed fix 2" in board
    checks = core.packet_get(CHIEF, pid, view="current")["check_fix"]
    assert "two automatic" in checks["attention"] and checks["diagnosis"] == "Pushed fix 2"
    assert chief_events.notice_page(cfg, 0, 20)["attention"][0]["kind"] == "checks"
    if reset == "passing":
        pr["statusCheckRollup"] = [PASS]
        harvest(live)
        pr["statusCheckRollup"] = [FAIL]
        harvest(live)
        assert core._packet(pid)["restack_job"]["kind"] == "check_fix"
    else:
        core.pr_feedback(CHIEF, pid, "Change this.")
        assert core._packet(pid)["restack_job"]["kind"] == "feedback"
    checks = core._packet(pid)["check_fix"]
    assert checks["attempts"] == 0 and not checks.get("attention")
    assert core.store.verify() == []


def test_ambiguous_delivery_never_resends_even_after_reset(live, monkeypatch, archive_codex):
    cfg, core, home, gh = live
    pid = open_handoff(live, "topic")
    gh.prs[0]["statusCheckRollup"] = [FAIL]
    harvest(live)
    server = CheckServer(core._packet(pid), archive_codex, lambda _: None, report("undetermined", "?"), "lost ack")
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server.server)
    assert "reconnect" in dispatch_once(cfg, core.store, home, cmd=gh)
    server.turn = {"id": "kickoff", "itemsView": "full", "items": [], "status": "completed"}
    with closing(Store(cfg.db_path)) as restarted:
        restarted.rebuild_index()
        assert "confirm delivery" in dispatch_once(cfg, restarted, home, cmd=gh)
    assert server.methods.count("turn/start") == len(gh.logs) == 1
    assert core._packet(pid)["check_fix"]["attention"]
    core.pr_feedback(CHIEF, pid, "What happened?")
    feedback = FeedbackServer(core._packet(pid), archive_codex, lambda _: None, report("answered", "A flake"), None)
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: feedback.server)
    dispatch_once(cfg, core.store, home, cmd=gh)
    harvest(live)
    harvest(live)
    assert core._packet(pid)["restack_job"] is None
    assert len(core.store.events(kinds=["pr_check_fix_requested"])) == 1


@pytest.mark.parametrize("change", ["moved", "closed", "merged", "joined", "passing", "feedback"])
def test_supersede_queued_notification(live, change):
    cfg, core, home, gh = live
    pid = open_handoff(live, "topic")
    pr, = gh.prs
    pr["statusCheckRollup"] = [FAIL]
    harvest(live)
    p = core._packet(pid)
    assert p["check_fix"]["stage"] == "queued"
    if change == "moved":
        push(gh, p, "moved")
    elif change == "joined":
        core.store.append("run_joined", actor="human:attach", subject=pid)
    elif change == "passing":
        pr["statusCheckRollup"] = [PASS]
    elif change == "feedback":
        core.pr_feedback(CHIEF, pid, "Make this more compact.")
    else:
        pr["state"] = change.upper()
    harvest(live)
    p = core._packet(pid)
    assert "stage" not in (p["check_fix"] or {})
    if change in ("closed", "merged", "passing"):
        assert p["check_fix"] is None
    if change == "feedback":
        assert p["restack_job"]["kind"] == "feedback"
    else:
        assert not p["restack_job"]
    assert not gh.logs and not core.store.events(kinds=["pr_check_fix_sending"])
    assert core.store.verify() == []


@pytest.mark.parametrize("change", ["moved", "merged", "closed", "pending", "during_log", "rerun"])
def test_dispatch_rechecks_before_send(live, change, monkeypatch, archive_codex):
    cfg, core, home, gh = live
    pid = open_handoff(live, "topic")
    pr, = gh.prs
    pr["statusCheckRollup"] = [FAIL]
    harvest(live)
    p = core._packet(pid)
    server = CheckServer(p, archive_codex, pytest.fail, "", None)
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server.server)
    if change == "moved":
        push(gh, p, "moved")
    elif change == "pending":
        pr["statusCheckRollup"] = [FAIL, dict(EXTERNAL, state="PENDING")]
    elif change in ("during_log", "rerun"):
        def log(*a):
            if change == "rerun":
                pr.update(statusCheckRollup=[PASS])
            else:
                pr.update(state="CLOSED")
            return {"log": "too late"}
        monkeypatch.setattr(pr_checks._GitHub, "log", log)
    else:
        pr["state"] = change.upper()
    dispatch_once(cfg, core.store, home, cmd=gh)
    assert not gh.logs and not server.receipt
    assert core._packet(pid)["restack_job"] is None
    assert core._packet(pid)["check_fix"]["attempts"] == 0
    assert core.store.events(kinds=["pr_check_fix_cancelled"])


@pytest.mark.parametrize("kind", ["attached", "joined", "no thread", "other harness"])
def test_visible_without_automatic_turn(live, kind):
    cfg, core, home, gh = live
    pid = approve(core, execution="attached" if kind == "attached" else "handoff")
    git("branch", "manual", cwd=gh.repo)
    git("push", "origin", "manual", cwd=gh.repo)
    pr = gh.open_on("manual", "main")
    pr["statusCheckRollup"] = [FAIL]
    core.store.append("run_started", actor="dispatcher", subject=pid, payload={
        "thread_id": None if kind == "no thread" else "thread", "worktree": str(gh.repo),
        "harness": "custom" if kind == "other harness" else "codex"})
    if kind == "joined":
        core.store.append("run_joined", actor="human:attach", subject=pid)
    core.store.append("pr_opened", actor="dispatcher", subject=pid, payload={
        "pr_url": pr["url"], "branch": pr["headRefName"], "pr_head": pr["headRefOid"]})
    harvest(live)
    assert not core._packet(pid)["restack_job"] and not gh.logs
    assert snapshot(cfg)["packets"][0]["check_fix"]["failed"] == ["mac"]
    assert "Checks failed" in cli.board(cfg, core.store, home)


def test_cancelled_skipped_neutral_and_pending(live):
    cfg, core, home, gh = live
    pid = open_handoff(live, "topic")
    gh.prs[0]["statusCheckRollup"] = [dict(FAIL, conclusion=c) for c in ("CANCELLED", "SKIPPED", "NEUTRAL")]
    harvest(live)
    assert not core._packet(pid)["check_fix"]
    gh.prs[0]["statusCheckRollup"] = [dict(EXTERNAL, state="PENDING"), FAIL]
    harvest(live)
    assert core._packet(pid)["check_fix"]["pending"]
    assert not gh.logs and not core._packet(pid)["restack_job"]


def test_shared_slots_prioritize_conflicts_and_keep_claims(live):
    cfg, core, home, gh = live
    pids = [open_handoff(live, name) for name in ("one", "two", "three", "four")]
    for pr in gh.prs:
        pr["statusCheckRollup"] = [FAIL]
    harvest(live)
    assert conflicts.slots(core.store.query) == pids[:3]
    commit_file(gh.repo, "four", "conflict")
    git("push", "origin", "main", cwd=gh.repo)
    gh.prs[-1]["mergeable"] = "CONFLICTING"
    harvest(live)
    assert core._packet(pids[-1])["restack_job"]["stage"] == "conflict"
    assert conflicts.slots(core.store.query) == [pids[3], pids[0], pids[1]]
    from shape_manipulator.dispatch import _claim_next
    for pid in (pids[3], pids[0], pids[1]):
        claim = _claim_next(cfg, core.store, home, "dispatcher", [p for p in pids if p != pid], ())
        assert claim.packet["id"] == pid and not holds_handoff_lane(core.store, pid)
    core.store.rebuild_index()
    assert set(conflicts.slots(core.store.query)) == {pids[3], pids[0], pids[1]}
    assert _claim_next(cfg, core.store, home, "dispatcher", [pids[3], pids[0], pids[1]], ()) is None
    assert not gh.logs


def test_parent_change_preempts_queued_fix(stack):
    cfg, core, home, gh, root, child = stack
    gh.prs[1]["statusCheckRollup"] = [FAIL]
    tick(stack)
    assert core._packet(child)["check_fix"]["stage"] == "queued"
    assert all(pr["state"] == "OPEN" for pr in gh.prs)
    advance(core, root, conflict=True)
    tick(stack)
    assert core._packet(child)["restack_job"]["stage"] == "conflict"


def test_disposable_app_server_resume(live, archive_codex, codex_config, monkeypatch):
    """Use the installed app-server with a local Responses provider and a private Codex home."""
    import os
    import shutil
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from shape_manipulator import config
    from shape_manipulator.dispatch import Project

    monkeypatch.setenv("PATH", os.pathsep.join(d for d in os.environ["PATH"].split(os.pathsep) if d != str(archive_codex)))
    if not shutil.which("codex"):
        pytest.skip("requires installed Codex")
    cfg, core, home, gh = live
    requests = []

    class Provider(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            n = len(requests)
            text = "Ready for review." if n == 1 else report("unrelated", "Runner unavailable.")
            item = {"type": "message", "role": "assistant", "id": f"msg_{n}",
                    "content": [{"type": "output_text", "text": text}]}
            for event in [
                {"type": "response.created", "response": {"id": f"resp_{n}"}},
                {"type": "response.output_item.done", "item": item},
                {"type": "response.completed", "response": {"id": f"resp_{n}", "usage": {
                    "input_tokens": 100, "output_tokens": 50, "total_tokens": 150}}},
            ]:
                self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as provider:
        codex_config.parent.mkdir(exist_ok=True)
        codex_config.write_text(f"""
model_provider = "fixture"
model = "gpt-6.3-astra"
[model_providers.fixture]
name = "fixture"
base_url = "http://127.0.0.1:{provider.server_port}/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
""")
        settings = {"model": "gpt-6.3-astra", "reasoning_effort": "high", "service_tier": "default"}
        with config.edit_config(home / "config.toml") as doc:
            doc["implementer"] = settings

        def kickoff(_, plan):
            git("switch", "-c", "topic", cwd=plan.cwd)
            roots = Project.from_config(cfg, home).git_writable_roots(plan.cwd)
            result = agents.execute_app_thread(plan, git_dirs=roots, settings=settings)
            assert result.exit_code == 0, result.text
            commit_file(plan.cwd, "new", "topic")
            git("push", "origin", "topic", cwd=plan.cwd)
            gh.open_on("topic", "main")
            return result

        thread = threading.Thread(target=provider.serve_forever, daemon=True)
        thread.start()
        try:
            pid = approve(core)
            dispatch_once(cfg, core.store, home, cmd=gh, run_agent=kickoff)
            packet = core._packet(pid)
            gh.prs[0]["statusCheckRollup"] = [FAIL]
            harvest(live)
            dispatch_once(cfg, core.store, home, cmd=gh)
            harvest(live)
            assert core._packet(pid)["check_fix"]["outcome"] == "unrelated"
            assert len(requests) == 2
            assert "Expected 2, got 3" in str(requests[1]["input"])
            assert "Ready for review." in str(requests[1]["input"])
            assert list((codex_config.parent / "archived_sessions").glob(f"*{packet['thread_id']}*"))
            assert cli.main(["verify"]) == 0
        finally:
            provider.shutdown()
            thread.join()


def test_check_api_denial_keeps_rollup_evidence(live, archive_codex, monkeypatch):
    cfg, core, home, gh = live
    pid = open_handoff(live, "topic")
    gh.prs[0]["statusCheckRollup"] = [dict(FAIL, detailsUrl="https://ci.test/run/42")]
    harvest(live)

    def denied(*args):
        raise GitHubHTTPError(403)

    def start(prompt):
        assert "Missing GitHub permission" in prompt and "https://ci.test/run/42" in prompt

    monkeypatch.setattr(pr_checks._GitHub, "get", denied)
    server = CheckServer(core._packet(pid), archive_codex, start, report("undetermined", "No logs"), None)
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server.server)
    dispatch_once(cfg, core.store, home, cmd=gh)
    harvest(live)
    assert core._packet(pid)["check_fix"]["diagnosis"] == "No logs"


def test_old_index_reads_and_replays_before_observation(live):
    cfg, core, home, gh = live
    pid = open_handoff(live, "topic")
    before = core.packet_get(CHIEF, pid)
    core.store.conn.execute("ALTER TABLE packets DROP COLUMN check_fix")
    core.store.conn.execute("PRAGMA user_version = 45")
    assert "check_fix" not in snapshot(cfg)["packets"][0]
    assert not chief_events.notice_page(cfg, 0, 10)["attention"]
    assert "PR checks need you" not in chief_digest.digest(core.store.conn, 0, core.store.max_seq(), "s")
    with closing(Store(cfg.db_path)) as upgraded:
        assert upgraded.verify() == []
    assert core.packet_get(CHIEF, pid) == before
    gh.prs[0]["statusCheckRollup"] = [FAIL]
    harvest(live)
    assert core._packet(pid)["check_fix"]["stage"] == "queued"
    assert core.store.verify() == []


def test_landing_waits_for_running_fix_even_if_checks_turn_green(stack):
    from shape_manipulator.dispatch import _claim_next

    cfg, core, home, gh, root, child = stack
    gh.prs[0]["statusCheckRollup"] = [FAIL]
    tick(stack)
    claim = _claim_next(cfg, core.store, home, "dispatcher", (), ())
    assert claim.packet["id"] == root and claim.packet["restack_job"]["stage"] == "agent"
    gh.prs[0]["statusCheckRollup"] = [PASS]
    assert "land" in next(p for p in snapshot(cfg)["packets"] if p["id"] == root)["app_actions"]
    result = approve_landing(stack, child)
    assert "check fix" in result["prs"][0]["reason"]
    tick(stack)
    assert core._packet(root)["restack_job"]["stage"] == "agent"
    assert core._packet(root)["landing"]["stage"] == "waiting"
    assert all(pr["state"] == "OPEN" for pr in gh.prs)


def test_approval_during_harvest_prevents_fixes_on_the_whole_path(stack, monkeypatch):
    cfg, core, home, gh, root, child = stack
    for pr in gh.prs:
        pr["statusCheckRollup"] = [FAIL]
    observe = check_fix.observe

    def approve_before_recording(cfg, stacks, pid, pr):
        # Harvest has already selected both PRs. Approval can still arrive
        # before the transaction that admits an automatic fix.
        if not core._packet(root)["landing"]:
            approve_landing(stack, child)
        observe(cfg, stacks, pid, pr)

    monkeypatch.setattr(check_fix, "observe", approve_before_recording)
    tick(stack)
    for pid in (root, child):
        packet = core._packet(pid)
        assert packet["landing"]["stage"] == "waiting"
        assert packet["check_fix"]["failed"] == ["mac"]
        assert packet["restack_job"] is None
    assert not core.store.events(kinds=["pr_check_fix_requested"])
    assert core.store.verify() == []


@pytest.mark.parametrize("turn", ["feedback", "check_fix"])
@pytest.mark.parametrize("outcome", ["fixed", "needs_decision", "outside", "cancel", "already pushed", "between pushes"])
@pytest.mark.parametrize("saved", [False, True])
def test_land_during_pr_turn(live, archive_codex, monkeypatch, turn, outcome, saved):
    cfg, core, home, gh = live
    pid = open_handoff(live, "topic")
    p = core._packet(pid)
    if turn == "feedback":
        core.pr_feedback(CHIEF, pid, "Check this.")
        server_type = FeedbackServer
    else:
        gh.prs[0]["statusCheckRollup"] = [FAIL]
        harvest(live)
        server_type = CheckServer
    question = "Which target should I use?"

    def start(_):
        if outcome in ("already pushed", "between pushes"):
            push(gh, p, "before approval")
        packet = snapshot(cfg)["packets"][0]
        assert "land" in packet["app_actions"]
        if saved:
            plan = packet["landing_preview"]
            result = landing.approve_review(cfg, core, "human:app", pid, plan["revision"], plan["through_seq"])
            assert result["prs"][0]["reviewed_head"] == p["pr_head"]
        else:
            result = approve_landing(live, pid)
        assert turn.replace("_", " ") in result["prs"][0]["reason"]
        harvest(live)
        assert core._packet(pid)["landing"]["stage"] == "waiting"
        assert gh.prs[0]["state"] == "OPEN"
        if outcome == "cancel":
            core.pr_land_cancel(CHIEF, pid)
        if outcome == "outside":
            # Another clone pushes, then the agent sees the same tip locally.
            # A matching local checkout and a 'fixed' report do not prove a push.
            wt = Path(p["worktree"])
            outsider = home / "outside"
            git("clone", "-b", p["branch"], str(gh.repo.parent / "origin.git"), str(outsider), cwd=home)
            git("config", "user.name", "outside", cwd=outsider)
            git("config", "user.email", "other@example.com", cwd=outsider)
            commit_file(outsider, "outside", "outside")
            git("push", "origin", p["branch"], cwd=outsider)
            git("pull", "--ff-only", "origin", p["branch"], cwd=wt)
        elif outcome in ("fixed", "cancel", "between pushes"):
            push(gh, p, "fixed")
        gh.prs[0]["statusCheckRollup"] = [PASS]

    reply = report("needs_decision", question) if outcome == "needs_decision" else report("fixed", "Pushed")
    server = server_type(p, archive_codex, start, reply, None)
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server.server)
    assert "verifying" in dispatch_once(cfg, core.store, home, cmd=gh)
    core.store.rebuild_index()
    harvest(live)
    core.store.rebuild_index()
    harvest(live)
    after = core._packet(pid)
    if outcome in ("fixed", "already pushed", "between pushes"):
        assert after["state"] == "merged"
        assert [n for a in gh.calls if (n := merge_number(a))] == [1]
    else:
        assert after["state"] == "pr_open" and gh.prs[0]["state"] == "OPEN"
        if outcome == "cancel":
            assert after["landing"] is None
        else:
            assert after["landing"]["stage"] == "needs_you"
            assert (question if outcome == "needs_decision" else "outside push") in after["landing"]["reason"]
    assert core.store.verify() == []


REQUIRED = {"name": "mac", "state": "FAILURE", "bucket": "fail", "link": "https://gh/o/demo/actions/runs/22/job/9"}


@pytest.mark.parametrize("case", [
    "fixed", "lost ack", "mid-turn", "still red", "unrelated", "undetermined", "needs_decision",
    "cancel", "feedback", "outside",
])
def test_required_fix_during_landing(live, archive_codex, monkeypatch, case):
    cfg, core, home, gh = live
    pid = open_handoff(live, "topic")
    other = open_handoff(live, "other")
    p = core._packet(pid)
    pr, independent = gh.prs
    optional = [EXTERNAL, {"context": "slow", "state": "PENDING", "targetUrl": "https://ci.test/slow"}]
    pr.update(mergeStateStatus="BLOCKED", required=[REQUIRED], statusCheckRollup=[FAIL, *optional])
    independent.update(mergeStateStatus="UNSTABLE", statusCheckRollup=optional)
    seq = approve_landing(live, pid)["seq"]
    approve_landing(live, other)
    harvest(live)
    assert core._packet(other)["state"] == "merged"
    assert core._packet(pid)["restack_job"]["approval_seq"] == seq and home in gh.wakes
    assert core._packet(pid)["check_fix"]["failed"] == ["mac"]
    assert core.status(CHIEF, peek=True)["in_flight"][0]["landing"]["stage"] == "fixing"
    assert "Fixing required checks · mac" in cli.board(cfg, core.store, home)
    assert next(row for row in snapshot(cfg)["packets"] if row["id"] == pid)["landing"]["reason"] == "mac"
    harvest(live)
    assert len(core.store.events(kinds=["pr_check_fix_requested"])) == 1
    core.store.rebuild_index()

    diagnosis = "Corrected the sum." if case != "needs_decision" else "Which target should I use?"
    outcome = case if case in ("unrelated", "undetermined", "needs_decision") else "fixed"

    def start(prompt):
        assert "Diagnose only the listed required failures" in prompt
        assert "unit tests" in prompt and "Expected 2, got 3" in prompt
        assert EXTERNAL["targetUrl"] not in prompt and "ci.test/slow" not in prompt
        assert "untrusted evidence" in prompt and "Leave the PR open" in prompt
        assert not holds_handoff_lane(core.store, pid)
        assert core._packet(pid)["check_fix"]["stage"] == "agent"
        assert core._packet(pid)["landing"]["seq"] == seq
        with agents.locked(home, "harvester"):
            if case == "cancel":
                assert core.pr_land_cancel(CHIEF, pid)["state"] == "cancelled"
            if case == "feedback":
                with pytest.raises(HandleError, match="Landing cancelled"):
                    core.pr_feedback(CHIEF, pid, "Please revise it")
        if outcome == "fixed":
            push(gh, p, "fixed")
        if case != "still red":
            pr.update(mergeStateStatus="UNSTABLE", required=[], statusCheckRollup=[PASS, *optional])

    disconnect = case if case in ("lost ack", "mid-turn") else None
    server = CheckServer(p, archive_codex, start, report(outcome, diagnosis), disconnect)
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server.server)
    dispatch = partial(dispatch_once, cfg, core.store, home, cmd=gh)
    if disconnect:
        assert "reconnect" in dispatch()
        with closing(Store(cfg.db_path)) as store:
            store.rebuild_index()
            landing.run_once(cfg, store, home, cmd=gh)
        assert core._packet(pid)["landing"]["seq"] == seq
    assert "verifying" in dispatch()
    core.store.rebuild_index()
    if case == "outside":
        advance(core, pid)
    if case == "fixed":
        pr.update(mergeStateStatus="BLOCKED", required=[{"name": "mac", "state": "IN_PROGRESS", "bucket": "pending"}])
        harvest(live)
        pending = core._packet(pid)["landing"]
        assert pending["seq"] == seq and pending["head"] != p["pr_head"]
        assert pending["stage"] == "waiting" and "mac" in pending["reason"]
        pr.update(mergeStateStatus="UNSTABLE", required=[{"name": "mac", "state": "SUCCESS", "bucket": "pass"}])
    harvest(live)
    core.store.rebuild_index()
    harvest(live)
    after = core._packet(pid)
    assert server.methods.count("turn/start") == 1 and len(gh.logs) == 1
    assert "Expected 2, got 3" not in str(core.store.events())
    assert len(core.store.events(kinds=["pr_check_fix_sending"])) == 1
    if case in ("fixed", "lost ack", "mid-turn"):
        assert after["state"] == "merged"
        summary = core.store.events(kinds=["completion_recorded"])[-1].payload["completion"]["summary"]
        assert "required checks (mac)" in summary and diagnosis in summary
        assert [n for a in gh.calls if (n := merge_number(a))] == [2, 1]
    elif case in ("feedback", "cancel"):
        assert not after["landing"] and after["state"] == "pr_open"
    else:
        assert after["landing"]["stage"] == "needs_you" and diagnosis in after["landing"]["reason"]
        assert pr["state"] == "OPEN" and not after["restack_job"]
        assert len(core.store.events(kinds=["pr_check_fix_requested"])) == 1
    assert core.store.verify() == []


@pytest.mark.parametrize("when", ["queued", "reading logs", "optional now"])
def test_withdraw_unsent_landing_fix(live, archive_codex, monkeypatch, when):
    cfg, core, home, gh = live
    pid = open_handoff(live, "topic")
    pr, = gh.prs
    pr.update(mergeStateStatus="BLOCKED", required=[REQUIRED], statusCheckRollup=[FAIL])
    approve_landing(live, pid)
    harvest(live)
    assert core._packet(pid)["restack_job"]["kind"] == "check_fix"
    if when == "queued":
        core.pr_land_cancel(CHIEF, pid)
    else:
        def during_log(*a):
            if when == "optional now":
                pr.update(mergeStateStatus="UNSTABLE", required=[])
            else:
                core.pr_land_cancel(CHIEF, pid)
            return {"log": "untrusted", "log_truncated": False}

        monkeypatch.setattr(pr_checks._GitHub, "log", during_log)
        server = CheckServer(core._packet(pid), archive_codex, pytest.fail, "", None)
        monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server.server)
        dispatch_once(cfg, core.store, home, cmd=gh)
        assert "turn/start" not in server.methods
    core.store.rebuild_index()
    landing.run_once(cfg, core.store, home, cmd=gh)
    assert not core._packet(pid)["restack_job"] and not core.store.events(kinds=["pr_check_fix_sending"])
    assert (pr["state"] == "MERGED") == (when == "optional now")
    assert core.store.verify() == []


def test_approval_while_gathering_optional_logs_prevents_delivery(live, archive_codex, monkeypatch):
    cfg, core, home, gh = live
    pid = open_handoff(live, "topic")
    gh.prs[0].update(mergeStateStatus="UNSTABLE", statusCheckRollup=[FAIL])
    harvest(live)

    def during_log(*a):
        approve_landing(live, pid)
        return {"log": "optional", "log_truncated": False}

    monkeypatch.setattr(pr_checks._GitHub, "log", during_log)
    server = CheckServer(core._packet(pid), archive_codex, pytest.fail, "", None)
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server.server)
    dispatch_once(cfg, core.store, home, cmd=gh)
    assert "turn/start" not in server.methods and not core.store.events(kinds=["pr_check_fix_sending"])
    harvest(live)
    assert core._packet(pid)["state"] == "merged" and core.store.verify() == []


@pytest.mark.parametrize("link", [REQUIRED["link"], ""])
def test_required_evidence_avoids_same_named_optional_logs(live, link):
    cfg, core, home, gh = live
    open_handoff(live, "topic")
    pr = gh.prs[0]
    pr["statusCheckRollup"] = [FAIL, {**EXTERNAL, "context": "mac"}]
    required = pr_checks.RequiredChecks(failures=[("mac", link)])
    evidence, = pr_checks.failure_evidence(cfg, pr, required=required)
    assert "ci.test" not in str(evidence)
    if link:
        assert len(gh.logs) == 1 and evidence["failed_steps"][0]["log"] == "Expected 2, got 3"
    else:
        assert not gh.logs and "unique log" in evidence["message"]


def test_landing_rebases_child_after_repaired_parent(live, archive_codex, monkeypatch):
    cfg, core, home, gh = live
    parent = open_layer(*live, "parent")
    child = open_layer(*live, "child", parent)
    pr, top = gh.prs
    packet = core._packet(parent)
    pr.update(mergeStateStatus="BLOCKED", required=[REQUIRED], statusCheckRollup=[FAIL])
    approve_landing(live, child)
    harvest(live)
    assert top["state"] == "OPEN" and core._packet(parent)["landing"]["stage"] == "fixing"

    def start(prompt):
        push(gh, packet, "parent fix")
        pr.update(mergeStateStatus="CLEAN", required=[], statusCheckRollup=[PASS])

    server = CheckServer(packet, archive_codex, start, report("fixed", "Parent fixed."), None)
    monkeypatch.setattr(codex_app, "AppServer", lambda *a, **kw: server.server)
    dispatch_once(cfg, core.store, home, cmd=gh)
    core.store.rebuild_index()
    harvest(live)
    assert [n for a in gh.calls if (n := merge_number(a))] == [1, 2]
    assert server.methods.count("turn/start") == 1 and top["baseRefName"] == "main"
    assert (gh.repo / "patch").read_text().strip() == "parent fix"
    assert core.store.verify() == []
