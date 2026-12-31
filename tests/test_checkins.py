"""Review in the original Codex thread, then resume once with the hand-off's permissions."""

import subprocess
import sys
from contextlib import ExitStack, closing
from pathlib import Path
from threading import Event
from urllib.request import urlopen

import pytest
import tomlkit

from shape_manipulator import agents, checkins, chief_digest, chief_events, cli, codex_app, config, dispatch, harvest
from shape_manipulator import implementer, landing, overview
from shape_manipulator.core import HandleError, blocked_without_tension, holds_handoff_lane
from test_check_fix import FAIL, PASS, CheckServer, live, push
from test_dispatch_harvest import CHIEF, SHAPER, FakeGh, git, work_on, world
from test_pr_feedback import FeedbackServer, report
from test_restack import approve_landing, commit_file, handoffs
from test_research_threads import DESKTOP, instance
from test_research_turn import CODEX, local_provider, tool_calls, wait_for

OPTIONS = "Choose a layout. See [the options](/preview.html)."
STOP = f"{checkins.STOP}\n{OPTIONS}"


def approve_review(core):
    item = core.intake_add(CHIEF, "Try different layouts")["id"]
    pid = core.packet_propose(SHAPER, "Layouts", "S", "## Goal\nImprove the page.\n## Check-in\nShow two options.",
                              [item], "r", execution="handoff")["id"]
    core.packet_decide(CHIEF, pid, "go")
    return pid


class Github(FakeGh):
    def __call__(self, argv, **kwargs):
        if argv[:3] == ["gh", "repo", "view"]:
            return "https://github.com/owner/demo"
        return super().__call__(argv, **kwargs)

    def deliver(self, wt, *, merged=False):
        work_on(wt, "layouts")
        pr = self.prs[0] if self.prs else self.open("layouts")
        pr.update(isCrossRepository=False, baseRefName="main", url="https://github.com/owner/demo/pull/1",
                  state="MERGED" if merged else "OPEN", headRefOid=git("rev-parse", "HEAD", cwd=wt).strip())
        return pr


@CODEX
@pytest.mark.skipif(not DESKTOP.exists(), reason="Codex app runtime not installed")
@pytest.mark.parametrize("archive", [False, True])
def test_bundled_runtime_review(instance, codex_config, tool_calls, tmp_path, monkeypatch, archive):
    _, core = instance
    pid = approve_review(core)
    store = core.store
    gh = Github()
    finished = Event()
    finished.set()
    answers = {4: checkins.SIGNAL}
    with ExitStack() as resources:
        controls = resources.enter_context(local_provider(
            instance, codex_config, tool_calls, lambda n: answers.get(n, "Done"), complete=finished))
        requests, progress, release = controls
        personal = tomlkit.loads(codex_config.read_text())
        del personal["notify"]
        codex_config.write_text(tomlkit.dumps(personal))
        cfg = config.load()
        home = cfg.instance_dir
        preview = home / "worktrees" / pid / Path(cfg.project["repo_path"]).name / "preview"
        image = preview / "layout.png"
        page = []

        def prepare():
            # The fixture runs this in the outer hand-off shell during kickoff. macOS
            # cannot apply a second sandbox inside an already sandboxed test runner.
            preview.mkdir()
            image.write_bytes((Path(__file__).parents[1] / "src/shape_manipulator/phone/icon.png").read_bytes())
            (preview / "index.html").write_text('<img src="layout.png">')
            server = resources.enter_context(subprocess.Popen([
                sys.executable, "-I", "-c", """
import http.server, signal
signal.alarm(60)
server = http.server.HTTPServer(("127.0.0.1", 0), http.server.SimpleHTTPRequestHandler)
print(server.server_port, flush=True)
server.serve_forever()
"""], cwd=preview, start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True))
            resources.callback(server.terminate)
            page.append(f"http://127.0.0.1:{int(server.stdout.readline())}/")
            assert b"layout.png" in urlopen(page[0], timeout=3).read()
            answers[2] = f"{STOP}\n![Layout]({image}) {page[0]}"
            return {}

        tool_calls[1] = "list_mcp_resources", prepare
        tool_calls[3] = "view_image", {"path": str(image)}
        progress.set()
        release.set()

        def run():
            return dispatch.dispatch_once(cfg, store, home, cmd=gh)

        assert "check-in" in run()
        p = core._packet(pid)
        assert p["joined"] and p["question"].startswith(OPTIONS) and page[0] in p["question"]
        assert not holds_handoff_lane(store, pid) and not blocked_without_tension(store)
        wt = Path(p["worktree"])
        tid = p["thread_id"]
        assert f"codex://threads/{tid}" in cli.board(cfg, store, home)
        assert urlopen(page[0] + "layout.png", timeout=3).read() == image.read_bytes()
        with closing(codex_app.AppServer([str(DESKTOP), "app-server", "--listen", "stdio://"],
                                         cwd=tmp_path, env={})) as app:
            app.initialize(experimental=True)
            result = app.request("thread/resume", {"threadId": tid})
            assert not result["sandbox"]["networkAccess"]
            assert result["thread"]["turns"][-1]["items"][-1]["text"] == answers[2]
            (wt / "changes").write_text("Keep this choice")
            finished.clear()
            # A desktop review can persist roots unrelated to the packet.
            app.request("turn/start", {"threadId": tid, "runtimeWorkspaceRoots": [str(wt), str(tmp_path)],
                                       "input": [{"type": "text", "text": "I'm happy"},
                                                 {"type": "localImage", "path": str(image)}]})
            wait_for(lambda: len(requests) == 4)
            assert "input_image" in str(requests[2]["input"])
            assert any(i.get("call_id") == "call_3" and "input_image" in str(i.get("output"))
                       for i in requests[3]["input"])
            assert urlopen(page[0] + "layout.png", timeout=3).read() == image.read_bytes()
            assert not checkins.request(cfg, store, p)
            finished.set()
            for _ in range(80):
                event = app.next_message(timeout=0.5)
                if event and event.get("method") == "turn/completed":
                    break
            else:
                pytest.fail("app review did not complete")
            assert harvest._harvest_locked(cfg, store, home, gh)[1]
            assert "waiting for Codex" in run()
            assert not holds_handoff_lane(store, pid)
            assert core._packet(pid)["stop_reason"] == "handback"
            assert len(requests) == 4
        store.rebuild_index()
        assert harvest._harvest_locked(cfg, store, home, gh)[1]

        if archive:
            for archived in (True, False):
                codex_app.set_thread_archived(implementer.app_server_argv(cfg), wt, tid, archived=archived)

        def deliver():
            assert (wt / "changes").read_text() == "Keep this choice"
            gh.deliver(wt)
            return {}

        tool_calls[5] = "list_mcp_resources", deliver
        # Lose the dispatcher immediately before send, then after completion and before recording.
        original = codex_app.AppServer.request
        def disconnect(self, method, *args, **kwargs):
            if method == "turn/start":
                raise codex_app.AppServerDisconnected("lost before send")
            return original(self, method, *args, **kwargs)

        with monkeypatch.context() as m:
            m.setattr(codex_app.AppServer, "request", disconnect)
            assert "lost before send" in run()
        assert len(requests) == 4 and holds_handoff_lane(store, pid)
        store.rebuild_index()
        execute = agents.execute_app_thread
        def after(*args, **kwargs):
            assert execute(*args, **kwargs).exit_code == 0
            raise codex_app.AppServerDisconnected("lost after completion")

        with monkeypatch.context() as m:
            m.setattr(agents, "execute_app_thread", after)
            assert "lost after completion" in run()
        assert len(requests) == 6
        store.rebuild_index()
        outcome = run()
        assert len(requests) == 6
        assert "PR opened" in outcome, outcome
        final = core._packet(pid)
        assert not final["joined"] and final["thread_id"] == tid and not final["handback"]
        assert len(store.events(kinds=["run_resumed"])) == 1
        assert "sm has resumed" in str(requests[4]["input"])
        assert run() == "nothing to dispatch" and store.verify() == []


@pytest.fixture
def review(instance, archive_codex, monkeypatch):
    cfg, core = instance
    pid = approve_review(core)
    gh = Github()

    def kickoff(_, plan):
        assert checkins.INSTRUCTION in plan.task
        return agents.RunResult(plan.run_id, 0, STOP, 1, thread_id="thread-1", turn_id="options")

    message = dispatch.dispatch_once(cfg, core.store, cfg.instance_dir, cmd=gh, run_agent=kickoff)
    assert "check-in" in message and "sm: Layouts" in message
    assert OPTIONS in message and "codex://threads/thread-1" in message
    turn = {"id": "review", "status": "completed", "completedAt": 4, "itemsView": "full",
            "items": [{"type": "agentMessage", "phase": "final_answer", "text": checkins.SIGNAL}]}
    monkeypatch.setattr(codex_app, "latest_turn", lambda *a, **kw: turn)
    return cfg, core, pid, gh, turn


def test_recover_check_in_before_discovering_an_existing_pr(instance, monkeypatch, capsys):
    cfg, core = instance
    home, store = cfg.instance_dir, core.store
    pid = approve_review(core)
    gh = Github()
    project = dispatch.Project.from_config(cfg, home)
    wt = dispatch.prepare_worktree(project, pid, gh, revision=project.fetch_base(gh))
    store.append("run_started", actor="dispatcher:lost", subject=pid,
                 payload={"run_id": "lost", "thread_id": "thread-1", "worktree": str(wt), "merge_policy": "auto"})
    gh.deliver(wt)
    store.rebuild_index()
    assert harvest._harvest_locked(cfg, store, home, gh)[1]
    assert core._packet(pid)["state"] == "running"
    monkeypatch.setattr(dispatch, "_recover_outcome", lambda *a: (
        "run_blocked", {"turn_id": "options", "question": STOP}))
    dispatch.dispatch_once(cfg, store, home, cmd=gh, run_agent=pytest.fail)
    p = core._packet(pid)
    assert p["stop_reason"] == "check_in" and p["joined"] and not p["pr_url"]
    assert capsys.readouterr().out.count(OPTIONS) == 1 and p["branch"] == "layouts"
    assert not holds_handoff_lane(store, pid) and store.verify() == []


def test_stop_surfaces_and_fallback(review, monkeypatch):
    cfg, core, pid, gh, turn = review
    store, home = core.store, cfg.instance_dir
    p = core._packet(pid)
    link = "codex://threads/thread-1"
    page = chief_events.notice_page(cfg, 0, 50)
    notice, = page["needs_you"]
    assert (notice["reference"], notice["line"], notice["title"], notice["detail"]) == (
        link, "Check-in in Codex", "Layouts", OPTIONS)
    assert page["notices"][-1]["reference"] == link
    assert link in next(chief_digest._requests(store.conn, 0)).line()
    assert "Needs you · check-in" in cli.board(cfg, store, home)
    assert "answer the shaper" not in cli.board(cfg, store, home)
    packet, = overview.snapshot(cfg)["packets"]
    assert packet["thread_id"] == "thread-1" and packet["stop_reason"] == "check_in"
    assert packet["attach_command"].endswith(p["handle"])
    status = core.status(CHIEF, peek=True)
    assert not status["blocked"] and not status["ready_for_you"]
    check, = status["check_ins"]
    assert check["link"] == link and check["thread_title"] == "sm: Layouts"
    assert check["question"] == OPTIONS and check["hand_back"].endswith(p["handle"])
    assert core.packet_get(CHIEF, pid, view="current")["review"] == "user"
    with pytest.raises(HandleError):
        core.tension_open(SHAPER, "Which?", packet_id=pid)
    with agents.locked(home, f"implementer-{pid}"), pytest.raises(ValueError, match="in use"):
        harvest.link_pr(cfg, store, home, pid, "1", cmd=gh)
    with pytest.raises(HandleError):
        core.pr_feedback(CHIEF, pid, "Continue")
    for item in ({"type": "userMessage"}, {"type": "agentMessage", "phase": "commentary"},
                 {"type": "agentMessage", "text": checkins.SIGNAL + " another-packet"}):
        turn["items"] = [{"text": checkins.SIGNAL, **item}]
        assert not checkins.request(cfg, store, p)
    assert not harvest._harvest_locked(cfg, store, home, gh)[1]
    assert not dispatch.pending_reply(store)
    monkeypatch.setattr(dispatch.launchd, "kick_dispatcher", lambda _: None)
    assert cli.main(["hand-back", p["handle"]]) == 0
    assert not chief_events.notice_page(cfg, 0, 50)["needs_you"]
    assert core.status(CHIEF, peek=True)["awaiting_resume"][0]["review"] == "queued"
    assert not holds_handoff_lane(store, pid)
    with agents.locked(home, f"attach-{pid}", shared=True):
        outcome = dispatch.dispatch_once(cfg, store, home, cmd=gh, run_agent=pytest.fail)
        assert "waiting" in outcome
    assert not store.events(kinds=["run_resumed"])
    assert store.verify() == []


@pytest.mark.parametrize("merged", [False, True])
def test_link_finished_check_in(review, merged, monkeypatch):
    cfg, core, pid, gh, turn = review
    store, home = core.store, cfg.instance_dir
    monkeypatch.setattr(dispatch.launchd, "kick_worker", lambda *args: None)
    p = core._packet(pid)
    if merged:
        assert checkins.request(cfg, store, p)
        with pytest.raises(ValueError, match="verify"):
            harvest.link_pr(cfg, store, home, pid, "1", cmd=gh)
        store.append("run_blocked", actor="dispatcher:test", subject=pid,
                     payload={"stop_reason": "check_in", "turn_id": turn["id"], "question": "Hand-back held"})
        store.rebuild_index()
    pr = gh.deliver(Path(p["worktree"]), merged=merged)
    turn["items"] = []
    assert not harvest._harvest_locked(cfg, store, home, gh)[1]
    assert core.status(CHIEF, peek=True)["check_ins"]
    state, pr["state"] = pr["state"], "CLOSED"
    with pytest.raises(ValueError, match="open or merged"):
        harvest.link_pr(cfg, store, home, pid, "1", cmd=gh)
    pr["state"] = state
    assert pr["url"] in harvest.link_pr(cfg, store, home, p["handle"], pr["url"], cmd=gh)
    store.rebuild_index()
    linked = core._packet(pid)
    assert linked["state"] == ("merged" if merged else "pr_open")
    assert linked["joined"] and not linked["handback"] and not linked["stop_reason"]
    assert not chief_events.notice_page(cfg, 0, 50)["needs_you"]
    assert not core.status(CHIEF, peek=True)["check_ins"]
    if not merged:
        pr["state"] = "MERGED"
        harvest._harvest_locked(cfg, store, home, gh)
    event, = store.events(kinds=["packet_merged"])
    assert event.payload["completion_input"]["prs"][0]["url"] == pr["url"]
    assert store.verify() == []


@pytest.mark.parametrize("policy,merged,expected", [("review", False, "pr_open"), ("auto", False, "merge_blocked"),
                                                     ("review", True, "merged"), ("auto", True, "merged")])
def test_existing_pr_and_reentry(instance, archive_codex, monkeypatch, policy, merged, expected):
    cfg, core = instance
    cfg.project["merge_policy"] = policy
    home, store = cfg.instance_dir, core.store
    pid = approve_review(core)
    gh = Github()
    def stop(_, plan):
        return agents.RunResult(plan.run_id, 0, STOP, 1, thread_id="thread-1", turn_id="options")

    dispatch.dispatch_once(cfg, store, home, cmd=gh, run_agent=stop)
    wt = Path(core._packet(pid)["worktree"])
    pr = gh.deliver(wt)
    turn = {"id": "choosing", "status": "completed", "completedAt": 1, "items": []}
    monkeypatch.setattr(codex_app, "latest_turn", lambda *a, **kw: turn)
    assert not harvest._harvest_locked(cfg, store, home, gh)[1]
    assert core._packet(pid)["stop_reason"] == "check_in" and not core._packet(pid)["pr_url"]
    assert not (archive_codex / "archived" / "thread-1").exists()
    turn.update(id="happy", items=[{"type": "agentMessage", "text": checkins.SIGNAL}])
    assert harvest._harvest_locked(cfg, store, home, gh)[1]
    assert len(store.events(kinds=["run_handback_requested"])) == 1
    assert core.handoff_control(CHIEF, pid, "step_in")["review"] == "user"
    assert dispatch.pending_reply(store) is None
    assert not harvest._harvest_locked(cfg, store, home, gh)[1]  # old signal cannot undo re-entry
    turn.update(id="happy-again")
    assert harvest._harvest_locked(cfg, store, home, gh)[1]
    def finish(_, plan):
        assert plan.reply.handback and plan.reply.blocked_turn_id == "happy-again"
        assert holds_handoff_lane(store, pid)
        assert pr["url"] in plan.task and "Do not open another" in plan.task
        assert not core._packet(pid)["joined"]
        pr["state"] = "MERGED" if merged else "OPEN"
        return agents.RunResult(plan.run_id, 0, "Done", 1, thread_id="thread-1", turn_id="finish")
    dispatch.dispatch_once(cfg, store, home, cmd=gh, run_agent=finish)
    p = core._packet(pid)
    assert p["state"] == expected and not p["handback"] and not p["joined"] and p["pr_url"] == pr["url"]
    assert (archive_codex / "archived" / "thread-1").exists()
    if expected == "pr_open":
        assert not landing.approval_refusal(p)
        store.append("pr_landing_approved", actor="human:chief", subject=pid,
                     payload={"base": "main", "prs": [{"id": pid, "pr_url": pr["url"], "branch": "layouts",
                                                      "head": pr["headRefOid"]}]})
        assert core._packet(pid)["landing"]
        turn.update(id="finish")
        assert core.handoff_control(CHIEF, pid, "step_in")["review"] == "user"
        p = core._packet(pid)
        assert not p["landing"] and landing.approval_refusal(p)
        assert not (archive_codex / "archived" / "thread-1").exists()
    assert store.verify() == []


@pytest.mark.parametrize("problem", ["missing", "fork", "wrong_head", "wrong_base", "other_packet", "question"])
def test_bad_delivery_never_becomes_an_ordinary_pr(review, problem):
    cfg, core, pid, gh, _ = review
    store = core.store
    assert checkins.request(cfg, store, core._packet(pid))
    def bad(_, plan):
        if problem != "missing":
            pr = gh.deliver(plan.cwd)
            if problem == "fork":
                pr["isCrossRepository"] = True
            if problem == "wrong_head":
                pr["headRefOid"] = "1" * 40
            if problem == "wrong_base":
                pr["baseRefName"] = "other"
            if problem == "other_packet":
                other = approve_review(core)
                store.append("pr_opened", actor="test", subject=other, payload=dispatch.pr_fields(pr))
        return agents.RunResult(plan.run_id, 0, "Which variant?", 1, thread_id="thread-1", turn_id="finish",
                                asked=["Which variant?"] if problem == "question" else [])
    dispatch.dispatch_once(cfg, store, cfg.instance_dir, cmd=gh, run_agent=bad)
    p = core._packet(pid)
    assert p["state"] == "blocked" and not p["joined"] and not p["stop_reason"]
    assert "Which variant?" in p["question"]
    assert blocked_without_tension(store)[0]["id"] == pid
    harvest._harvest_locked(cfg, store, cfg.instance_dir, gh)
    assert core._packet(pid)["state"] == "blocked"
    assert store.verify() == []


def test_stale_checkout_and_manual_retry(review):
    cfg, core, pid, gh, turn = review
    home, store = cfg.instance_dir, core.store
    wt = Path(core._packet(pid)["worktree"])
    assert checkins.request(cfg, store, core._packet(pid))
    wt.rename(wt.with_suffix(".missing"))
    dispatch.dispatch_once(cfg, store, home, cmd=gh, run_agent=pytest.fail)
    p = core._packet(pid)
    assert p["joined"] and "checkout" in p["question"] and p["stop_reason"] == "check_in"
    assert not checkins.request(cfg, store, p)
    wt.with_suffix(".missing").rename(wt)
    assert core.handoff_control(CHIEF, pid, "hand_back")["review"] == "queued"
    def step_in(_, plan):
        turn.update(id="now")
        core.handoff_control(CHIEF, pid, "step_in")
        from shape_manipulator.steering import Steering
        calls = []
        class Server:
            def start_request(self, *args):
                calls.append(args)
        Steering(store, pid, plan.run_id, "test", home, continuation=True).poll("now", Server())
        assert calls == [("turn/interrupt", {"threadId": "thread-1", "turnId": "now"})]
        return agents.RunResult(plan.run_id, 1, "interrupted", 1, thread_id="thread-1", turn_id="now")
    dispatch.dispatch_once(cfg, store, home, cmd=gh, run_agent=step_in)
    assert core._packet(pid)["stop_reason"] == "check_in"
    assert not harvest._harvest_locked(cfg, store, home, gh)[1]
    assert not holds_handoff_lane(store, pid) and store.verify() == []


@pytest.mark.parametrize("during", ["queued", "running"])
def test_terminal_can_step_in_and_return_again(review, monkeypatch, during):
    cfg, core, pid, gh, turn = review
    home, store = cfg.instance_dir, core.store
    assert checkins.request(cfg, store, core._packet(pid))
    monkeypatch.chdir(home)
    monkeypatch.setattr(dispatch.launchd, "kick_dispatcher", lambda _: None)
    sessions = []
    def terminal(argv, pass_fds):
        sessions.append(argv[-1])
        p = core._packet(pid)
        assert p["stop_reason"] == "check_in" and p["joined"]
        assert not dispatch.pending_reply(store)
        assert not harvest._harvest_locked(cfg, store, home, gh)[1]
        turn.update(id="second-review")
        assert harvest._harvest_locked(cfg, store, home, gh)[1]
        if during == "queued":
            assert "waiting" in dispatch.dispatch_once(cfg, store, home, cmd=gh, run_agent=pytest.fail)
        return 0
    monkeypatch.setattr(cli, "_interactive", terminal)
    if during == "queued":
        assert cli.main(["attach", pid]) == 0
    else:
        def continuing(_, plan):
            turn.update(id="started")
            assert cli.main(["attach", pid]) == 0
            return agents.RunResult(plan.run_id, 1, "Interrupted", 1, thread_id="thread-1", turn_id="started")
        dispatch.dispatch_once(cfg, store, home, cmd=gh, run_agent=continuing)
    assert sessions == ["thread-1"]
    def deliver(_, plan):
        assert plan.reply.blocked_turn_id == "second-review"
        gh.deliver(plan.cwd)
        return agents.RunResult(plan.run_id, 0, "Done", 1, thread_id="thread-1", turn_id="finish")
    dispatch.dispatch_once(cfg, store, home, cmd=gh, run_agent=deliver)
    assert core._packet(pid)["state"] == "pr_open" and store.verify() == []


def test_only_new_codex_handoff_joins_poll_for_return(instance, archive_codex, monkeypatch):
    from test_dispatch_harvest import approve

    cfg, core = instance
    gh, store, home = Github(), core.store, cfg.instance_dir
    def ask(_, plan):
        assert checkins.INSTRUCTION not in plan.task
        return agents.RunResult(plan.run_id, 0, "What next?", 1, thread_id=plan.subject, turn_id="first")

    for mode in ("legacy", "attached", "terminal"):
        pid = approve(core, execution="attached" if mode == "attached" else "handoff")
        dispatch.dispatch_once(cfg, store, home, cmd=gh, run_agent=ask)
        if mode != "terminal":
            store.append("run_joined", actor="human:attach", subject=pid, payload={"thread_id": pid})
    legacy, attached, terminal = [e.subject for e in store.events(kinds=["run_started"])]
    assert not core._packet(legacy)["handback"]
    with pytest.raises(HandleError):
        core.handoff_control(CHIEF, attached, "hand_back")
    reads = []
    def latest(argv, cwd, tid, **kw):
        reads.append(tid)
        return {"id": "first" if len(reads) == 1 else "happy", "status": "completed", "completedAt": 42,
                "items": [{"type": "agentMessage", "text": checkins.SIGNAL}]}
    monkeypatch.setattr(codex_app, "latest_turn", latest)
    monkeypatch.chdir(home)
    monkeypatch.setattr(cli, "_interactive", lambda *a, **kw: 0)
    assert cli.main(["attach", terminal]) == 0
    store.rebuild_index()
    assert harvest._harvest_locked(cfg, store, home, gh)[1]
    assert reads == [terminal, terminal] and dispatch.pending_reply(store)["packet_id"] == terminal
    assert core._packet(legacy)["joined"] and core._packet(attached)["joined"]
    assert store.verify() == []


@pytest.mark.parametrize("fault", ["changed", "unfinished", "wrong_cwd", "offline", "permissions"])
def test_recheck_under_writer(review, monkeypatch, fault):
    from test_codex_app import FakeServer

    cfg, core, pid, gh, turn = review
    home, store = cfg.instance_dir, core.store
    p = core._packet(pid)
    assert checkins.request(cfg, store, p)
    if fault == "changed":
        turn.update(id="newer-turn")
    if fault == "unfinished":
        turn.update(status="interrupted", completedAt=None)
    seen = []
    class Server(FakeServer):
        def request(self, method, params, **kwargs):
            seen.append(method)
            thread = {"id": p["thread_id"], "cwd": "/other" if fault == "wrong_cwd" else p["worktree"]}
            if method == "thread/read":
                return {"thread": thread}
            if method == "thread/resume":
                assert params["threadId"] == p["thread_id"]
                roots = params["config"]["sandbox_workspace_write"]["writable_roots"]
                if fault == "permissions":
                    return {"thread": thread, "approvalPolicy": "on-request", "cwd": "/other",
                            "runtimeWorkspaceRoots": params["runtimeWorkspaceRoots"],
                            "sandbox": {"type": "readOnly", "networkAccess": False, "writableRoots": ["/extra"]}}
                return {"thread": thread, "approvalPolicy": "never", "cwd": p["worktree"],
                        "runtimeWorkspaceRoots": params["runtimeWorkspaceRoots"],
                        "sandbox": {"type": "workspaceWrite", "networkAccess": fault != "offline", "writableRoots": roots}}
            assert method != "turn/start"
            return super().request(method, params, **kwargs)
    monkeypatch.setattr(codex_app, "AppServer", lambda argv, env, cwd, **kw:
                        Server(argv, env=env, cwd=cwd, script=[], turns=[turn]))
    outcome = dispatch.dispatch_once(cfg, store, home, cmd=gh)
    assert "Hand-back held" in outcome
    assert not store.events(kinds=["run_resumed"]) and "turn/start" not in seen
    assert core._packet(pid)["joined"] and not holds_handoff_lane(store, pid)
    assert core.status(CHIEF, peek=True)["check_ins"][0]["question"].startswith("Hand-back held")
    question = core._packet(pid)["question"]
    assert question in outcome
    if fault == "permissions":
        for detail in (f'cwd expected "{p["worktree"]}", returned "/other"',
                       'approvalPolicy expected "never", returned "on-request"',
                       'sandbox.type expected "workspaceWrite", returned "readOnly"',
                       'networkAccess expected true, returned false', 'writableRoots expected [',
                       f'{home}/artifacts"], returned ["/extra"]', "Nothing sent", "sm hand-back", "sm link"):
            assert detail in question
        assert any(question.removeprefix("Hand-back held · ") in log.read_text()
                   for log in (home / "runs").glob("*.log"))
    assert store.verify() == []


def test_saturating_lanes_does_not_take_review_or_start_early(review):
    from test_dispatch_harvest import approve

    cfg, core, pid, gh, _ = review
    store = core.store
    other = approve(core)
    store.append("run_started", actor="dispatch", subject=other, payload={"run_id": "other", "harness": "codex"})
    assert checkins.request(cfg, store, core._packet(pid))
    assert dispatch.pending_reply(store, lanes=1) is None
    assert dispatch.pending_reply(store, lanes=2)["packet_id"] == pid
    assert not holds_handoff_lane(store, pid)
    assert store.verify() == []


def test_returned_pr_uses_ordinary_automation(live, archive_codex, monkeypatch):
    """Drive the same returned hand-off through repair, feedback, rebase, approval and squash."""
    cfg, core, home, gh = live
    pid = approve_review(core)
    store = core.store
    monkeypatch.setattr(dispatch.launchd, "kick_worker", lambda *a: None)
    def stop(_, plan):
        return agents.RunResult(plan.run_id, 0, STOP, 1, thread_id="thread-1", turn_id="options")

    def deliver(_, plan):
        work_on(plan.cwd, "feature/layouts")
        git("push", "origin", "feature/layouts", cwd=plan.cwd)
        gh.open_on("feature/layouts", "main")
        return agents.RunResult(plan.run_id, 0, "Done", 1, thread_id="thread-1", turn_id="finish")

    def tick():
        harvest.harvest_once(cfg, store, home, cmd=gh)

    dispatch.dispatch_once(cfg, store, home, cmd=gh, run_agent=stop)
    monkeypatch.setattr(codex_app, "latest_turn", lambda *a, **kw: {
        "id": "review", "status": "completed", "completedAt": 1,
        "items": [{"type": "agentMessage", "text": checkins.SIGNAL}]})
    tick()
    dispatch.dispatch_once(cfg, store, home, cmd=gh, run_agent=deliver)
    p = core._packet(pid)
    assert p["state"] == "pr_open" and not p["joined"]
    pr, = gh.prs
    pr["statusCheckRollup"] = [FAIL]
    tick()
    assert core._packet(pid)["check_fix"]["stage"] == "queued"

    def fix(prompt):
        assert "Automatic notification" in prompt
        push(gh, p, "repaired")
        pr["statusCheckRollup"] = [PASS]

    def send(server):
        with monkeypatch.context() as m:
            m.setattr(codex_app, "AppServer", lambda *a, **kw: server.server)
            dispatch.dispatch_once(cfg, store, home, cmd=gh)
            tick()
        assert server.methods.count("turn/start") == 1 and server.archive.exists()

    send(CheckServer(p, archive_codex, fix, report("fixed", "Fixed"), None))
    assert core._packet(pid)["pr_head"] == gh.head(p["branch"])
    core.pr_feedback(CHIEF, pid, "Explain the change")
    send(FeedbackServer(core._packet(pid), archive_codex, lambda _: None, report("answered", "Explanation"), None))
    assert core._packet(pid)["feedback_reply"] == "Explanation"
    commit_file(gh.repo, "base", "new base")
    git("push", "origin", "main", cwd=gh.repo)
    assert "(mechanical)" in core.pr_rebase(CHIEF, pid)["note"]
    assert git("rev-parse", "HEAD~2", cwd=p["worktree"]).strip() == gh.head("main")
    approve_landing(live, pid)
    tick()
    assert core._packet(pid)["state"] == "merged" and store.verify() == []


def test_preserve_named_branch_across_review(instance, archive_codex, monkeypatch):
    cfg, core = instance
    pid = approve_review(core)
    gh = Github()

    def stop(_, plan):
        git("switch", "-c", "layouts", cwd=plan.cwd)
        return agents.RunResult(plan.run_id, 0, STOP, 1, thread_id="thread-1", turn_id="options")

    dispatch.dispatch_once(cfg, core.store, cfg.instance_dir, cmd=gh, run_agent=stop)
    p = core._packet(pid)
    assert p["branch"] == "layouts"
    git("switch", "-c", "different", cwd=p["worktree"])
    monkeypatch.setattr(codex_app, "latest_turn", lambda *a, **kw: {"id": "review", "status": "completed", "completedAt": 1})
    core.handoff_control(CHIEF, pid, "hand_back")
    core.store.rebuild_index()
    result = dispatch.dispatch_once(cfg, core.store, cfg.instance_dir, cmd=gh, run_agent=pytest.fail)
    assert "different branch" in result and core._packet(pid)["joined"]
    assert core.store.verify() == []


@CODEX
def test_chief_review_turn(instance, codex_config, tool_calls):
    _, core = instance
    pid = approve_review(core)
    gh = Github()
    message = "looks good, but move the button\n  to the left"
    answers = {2: STOP, 4: "Moved left", 5: checkins.SIGNAL}
    with local_provider(instance, codex_config, tool_calls, lambda n: answers.get(n, "Done")) as controls:
        requests, progress, release = controls
        personal = tomlkit.loads(codex_config.read_text())
        del personal["notify"]
        codex_config.write_text(tomlkit.dumps(personal))
        progress.set()
        release.set()
        cfg = config.load()
        home, store = cfg.instance_dir, core.store
        assert "check-in" in dispatch.dispatch_once(cfg, store, home, cmd=gh)
        p = core._packet(pid)
        wt = Path(p["worktree"])

        def adjust():
            (wt / "layout").write_text("left")
            return {}

        tool_calls[3] = "list_mcp_resources", adjust
        with closing(codex_app.AppServer(implementer.app_server_argv(cfg), cwd=wt, env={})) as app:
            app.initialize(experimental=True)
            # Simulate a saved workspace from before sm added its artifacts folder.
            app.request("thread/resume", {"threadId": p["thread_id"], "runtimeWorkspaceRoots": [str(wt)]})
            with pytest.raises(HandleError, match="open in Codex"):
                core.check_in_reply(CHIEF, pid, message, p["updated_seq"])
            assert len(requests) == 2 and not store.events(kinds=["check_in_reply"])

        def send(words, answer):
            check, = core.status(CHIEF, peek=True)["check_ins"]
            receipt = core.check_in_reply(CHIEF, p["handle"], words, check["review_seq"])
            assert receipt["status"] == "delivered"
            wait_for(lambda: core.packet_get(CHIEF, pid, view="current")["check_in_reply"]["status"] == "answered")
            response = core.packet_get(CHIEF, pid)["check_in_reply"]
            assert response["client_id"] == receipt["client_id"] and response["turn_id"] == receipt["turn_id"]
            assert response["message"] == words and response["answer"] == answer
            assert core._packet(pid)["joined"] and not holds_handoff_lane(store, pid)
            assert not harvest._harvest_locked(cfg, store, home, gh)[1]
            with pytest.raises(HandleError, match="changed"):
                core.check_in_reply(CHIEF, pid, words, check["review_seq"])

        send(message, answers[4])
        assert any(i.get("role") == "user" and i["content"][0]["text"].startswith(message)
                   for i in requests[2]["input"])
        send("Show me again", checkins.SIGNAL)
        assert git("rev-parse", "HEAD", cwd=wt).strip() == p["start_commit"] and not gh.prs
        store.rebuild_index()
        assert not harvest._harvest_locked(cfg, store, home, gh)[1]
        assert core.handoff_control(CHIEF, pid, "hand_back")["review"] == "queued"

        def deliver():
            assert (wt / "layout").read_text() == "left"
            gh.deliver(wt)
            return {}

        tool_calls[6] = "list_mcp_resources", deliver
        assert "PR opened" in dispatch.dispatch_once(cfg, store, home, cmd=gh)
        assert [r["answer"] for r in core.packet_get(CHIEF, pid)["check_in_answers"]] == [answers[4], answers[5]]
        assert store.verify() == []


def test_lost_review_receipt_never_resends_or_approves(review, monkeypatch):
    cfg, core, pid, gh, turn = review
    store = core.store
    turn.update(id="options", items=[])
    sends = []

    def disconnect(plan, **kwargs):
        assert kwargs["network_access"] is False and not kwargs.get("inbox")
        assert plan.reply.before_send() == checkins.REVIEW_ONLY
        sends.append(plan.task)
        turn.update(id="accepted", items=[{"type": "userMessage", "clientId": plan.reply.client_id},
                                         {"type": "agentMessage", "text": checkins.SIGNAL}])
        raise codex_app.AppServerDisconnected("lost acknowledgement")

    monkeypatch.setattr(agents, "execute_app_thread", disconnect)
    seq = core._packet(pid)["updated_seq"]
    with agents.locked(cfg.instance_dir, f"attach-{pid}"), pytest.raises(HandleError, match="busy"):
        core.check_in_reply(CHIEF, pid, "Try blue", seq)
    receipt = core.check_in_reply(CHIEF, pid, "Try blue", seq)
    assert receipt["status"] == "unconfirmed"
    store.rebuild_index()
    for _ in range(2):
        assert not harvest._harvest_locked(cfg, store, cfg.instance_dir, gh)[1]
    response = core.packet_get(CHIEF, pid)["check_in_reply"]
    assert response["client_id"] == receipt["client_id"] and response["answer"] == checkins.SIGNAL
    notice, = chief_digest._outcomes(store.conn, seq, core._packet(pid)["updated_seq"])
    assert notice.label == "Check-in answered"
    with pytest.raises(HandleError, match="changed"):
        core.check_in_reply(CHIEF, pid, "Try blue", seq)
    assert sends == ["Try blue"]
    turn.update(id="direct", items=[{"type": "agentMessage", "text": checkins.SIGNAL}])
    assert harvest._harvest_locked(cfg, store, cfg.instance_dir, gh)[1]
    with pytest.raises(HandleError, match="paused"):
        core.check_in_reply(CHIEF, pid, "Too late", core._packet(pid)["updated_seq"])
    assert store.verify() == []
