"""Post-merge polling against a disposable store and the real paged project reader."""

import json
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from shape_manipulator import agents, chief_digest, chief_events, cli, merge_checks, pr_checks
from shape_manipulator.core import HandleError, RoleError
from shape_manipulator.harvest import harvest_once
from shape_manipulator.inspection import GitHubHTTPError
from shape_manipulator.store import Store
from test_dispatch_harvest import CHIEF, SHAPER, FakeGh, Writer, approve, world
from test_mcp_server import TOKENS, call, free_port, payload, serving

URL = "https://github.com/o/demo/pull/"
LINK = "https://ci.test/jobs/79"
HEAD, BASE, BEFORE, TIP = (c * 40 for c in "abcd")


def run(result="failure", name="mac tests", link=LINK, app="github-actions"):
    return {"name": name, "app": {"slug": app}, "status": "completed" if result else "in_progress",
            "conclusion": result, "details_url": link}


def target(n=1, head=HEAD, base=BASE, before=BEFORE):
    return {"pr_url": URL + str(n), "head": head, "base": base, "before": before, "target": "main", "branch": "main"}


class GitHub:
    def __init__(self, world):
        self.cfg, self.core, self.home, _ = world
        self.db = self.core.store
        self.runs, self.statuses, self.calls, self.notifications = {}, {}, [], []
        self.tip, self.later, self.denied = BASE, True, ""
        self.pull = None

    def merge(self, *targets):
        pid = approve(self.core)
        self.db.append("packet_merged", actor="harvester", subject=pid,
                       payload={"pr_url": targets[-1]["pr_url"], "check_targets": targets})
        return pid

    def get(self, path):
        # Even after a worker restart, no GitHub wait can own harvest or the writer.
        assert not self.db.conn.in_transaction
        with agents.locked(self.home, "harvester"):
            self.calls.append(path)
        if self.denied and self.denied in path:
            raise GitHubHTTPError(403)
        if path == "pulls/1":
            return self.pull
        if path == f"git/commits/{BASE}":
            return {"sha": BASE, "parents": [{"sha": BEFORE}]}
        if path == "git/ref/heads/main":
            return {"ref": "refs/heads/main", "object": {"type": "commit", "sha": self.tip}}
        if path.startswith("compare/"):
            sha = path.split("/")[1].split("...")[0]
            return {"status": "ahead" if self.later else "diverged",
                    "base_commit": {"sha": sha}, "merge_base_commit": {"sha": sha}}
        root, sha, endpoint = path.split("/")
        assert root == "commits"
        if endpoint.startswith("check-runs?filter=latest"):
            checks = self.runs.get(sha, [])
            return {"check_runs": [dict(row, id=i, head_sha=sha) for i, row in enumerate(checks, 1)],
                    "total_count": len(checks)}
        assert endpoint.startswith("status?")
        statuses = self.statuses.get(sha, [])
        return {"sha": sha, "statuses": statuses, "total_count": len(statuses)}

    def poll(self, **kwargs):
        merge_checks.run_once(self.cfg, self.db, self.home, **kwargs)
        assert self.db.verify() == []

    def failures(self):
        return self.core.status(CHIEF, since_seq=self.db.max_seq())["merge_check_failures"]

    def page(self, after=0):
        return chief_events.notice_page(self.cfg, after, 100)


@pytest.fixture
def gh(world, monkeypatch):
    gh = GitHub(world)
    monkeypatch.setattr(pr_checks._GitHub, "get", lambda reader, path: gh.get(path))
    monkeypatch.setattr(agents, "notify", lambda cfg, title, body: gh.notifications.append(body))
    return gh


@pytest.mark.parametrize("execution,policy", [("attached", "review"), ("handoff", "review"), ("handoff", "auto")])
def test_harvest_pins_heads_and_job_survives_restart(gh, execution, policy, capsys):
    pid = approve(gh.core, execution)
    gh.db.append("run_started", actor="dispatcher", subject=pid, payload={"merge_policy": policy, "run_id": "r"})
    gh.db.append("pr_opened", actor="dispatcher", subject=pid, payload={"pr_url": URL + "1", "branch": "done",
                                                                     "pr_head": BEFORE})
    repo = FakeGh()
    pr = repo.open("done")
    pr.update(state="MERGED", url=URL+"1", baseRefName="main", baseRefOid=BEFORE,
              headRefOid=HEAD, mergeCommit={"oid": BASE}, statusCheckRollup=[run(None)])
    with agents.locked(gh.home, "check-merges"):
        harvest_once(gh.cfg, gh.db, gh.home, cmd=repo, write_completion=Writer())
    packet = gh.core._packet(pid)
    assert packet["state"] == "merged" and not gh.calls
    assert gh.db.events(kinds=["packet_merged"])[0].payload["check_targets"] == [target()]
    pr["headRefOid"] = TIP
    gh.runs[HEAD] = [run(None)]
    gh.poll()
    after = gh.db.max_seq()
    assert not gh.failures()
    gh.runs[HEAD] = [run()]
    # The scheduled command opens its own store with no packet in flight.
    assert cli.main(["check-merges"]) == 0
    failure, = gh.failures()
    assert failure["sha"] == HEAD and failure["side"] == "head"
    seq = failure["seq"]
    with closing(Store(gh.cfg.db_path)) as restarted:
        restarted.rebuild_index()
        merge_checks.run_once(gh.cfg, restarted, gh.home)
        assert not restarted.verify()
    alert, = gh.notifications
    for value in (packet["handle"], "mac tests", "PR #1", LINK, URL+"1"):
        assert value in alert
    page = gh.page(after)
    notice, = page["notices"]
    assert page["needs_you"] == [notice] and page["waiting_seqs"] == [seq]
    assert notice["handle"] == packet["handle"] and notice["reference"] == LINK
    assert "mac tests" in notice["line"] and "PR #1" in notice["line"]
    assert gh.page(seq)["needs_you"] == [notice] and not gh.page(seq)["notices"]
    assert "Check failed after merge" in chief_digest.digest(gh.db.conn, after, gh.db.max_seq(), "chat")
    assert chief_events.notices(gh.db, after, gh.db.max_seq()) == [f"sm event. Check failed after merge: {packet['handle']}."]
    assert cli.main(["status"]) == 0
    board = capsys.readouterr().out
    assert "mac tests" in board and LINK in board and f"dismiss-check {seq}" in board
    assert cli.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["merge_check_failures"] == [failure]
    gh.runs[HEAD] = [run("success")]
    gh.poll()
    assert not gh.failures() and not gh.page(after)["needs_you"] and not gh.page(after)["notices"]
    assert "mac tests" not in cli.board(gh.cfg, gh.db, gh.home)
    assert "Check failed after merge" not in chief_digest.digest(gh.db.conn, after, gh.db.max_seq(), "chat")
    assert not gh.core._packet(pid)["restack_job"]


def test_stack_one_notice_prior_evidence_and_external_recovery(gh):
    for i, (before, base) in enumerate(((BEFORE, BASE), (BASE, HEAD), (HEAD, TIP)), 1):
        gh.merge(target(i, str(i)*40, base, before))
        gh.runs[base] = [run()]
    gh.tip = TIP
    gh.poll()
    gh.poll()
    assert len(gh.db.events(kinds=["merge_check_failed"])) == 3
    alert, = gh.notifications
    assert "PR #1" in alert and "earlier change" in alert
    failure, = gh.failures()
    assert failure["occurrences"] == 3 and failure["prior_failure"] == HEAD
    assert "Already failing on main" in failure["detail"]
    page = gh.page()
    assert len(page["needs_you"]) == 1 and len(page["waiting_seqs"]) == 1
    assert len([n for n in page["notices"] if n["kind"] == "merge_check_failed"]) == 1
    gh.tip = "e"*40
    gh.runs[gh.tip] = [run("success", app="other"), run("failure", name="unrelated")]
    gh.poll()
    assert gh.failures() and len(gh.notifications) == 1
    gh.runs[gh.tip] = [run("success"), run("failure", name="unrelated")]
    gh.later = False
    gh.poll()
    assert gh.failures()
    gh.later = True
    gh.poll()
    assert not gh.failures() and not gh.page()["needs_you"]
    assert len(gh.notifications) == 1


def test_already_failing_before_first_packet_is_quiet(gh):
    gh.merge(target())
    gh.runs[BEFORE] = gh.runs[BASE] = [run()]
    gh.poll()
    assert not gh.notifications and not gh.page()["waiting_seqs"]
    failure, = gh.failures()
    assert failure["prior_failure"] == BEFORE and "Already failing" in gh.page()["needs_you"][0]["detail"]


@pytest.mark.parametrize("cli_dismiss", [False, True])
def test_delayed_base_only_status_dismiss_and_never_rediscover(gh, cli_dismiss):
    gh.merge(target())
    gh.poll()
    assert not gh.failures()
    gh.statuses[BASE] = [{"id": 1, "context": "build", "state": "error", "target_url": LINK},
                         {"id": 2, "context": "waiting", "state": "pending"}]
    gh.poll()
    failure, = gh.failures()
    assert failure["side"] == "base" and failure["link"] == LINK
    seq = failure["seq"]
    with pytest.raises(RoleError):
        gh.core.merge_check_dismiss(SHAPER, seq)
    if cli_dismiss:
        assert cli.main(["dismiss-check", str(seq)]) == 0
    else:
        gh.cfg.tokens.update(TOKENS)
        gh.cfg.port = free_port()
        with serving(gh.cfg, gh.core):
            status = payload(call(gh.cfg, "chief", "status", {"peek": True}))
            assert status["merge_check_failures"] == [failure]
            assert payload(call(gh.cfg, "chief", "merge_check_dismiss", {"seq": seq}))["state"] == "dismissed"
    with pytest.raises(HandleError):
        gh.core.merge_check_dismiss(CHIEF, seq)
    gh.db.rebuild_index()
    gh.poll()
    assert not gh.failures() and not gh.page()["needs_you"] and len(gh.notifications) == 1
    assert len(gh.db.events(kinds=["merge_check_failed"])) == 1


def test_terminal_results_and_empty_grace_stop(gh):
    gh.merge(target())
    gh.runs[HEAD] = [run(value, value) for value in ("success", "skipped", "neutral", "cancelled")]
    gh.poll()
    gh.calls.clear()
    gh.poll(now=datetime.now(UTC)+merge_checks.DISCOVERY)
    assert gh.calls and not any(HEAD in c for c in gh.calls)
    gh.calls.clear()
    gh.poll()
    assert not gh.calls and not gh.failures() and not gh.notifications


def test_no_ci_stops_both_sides_without_a_notice(gh):
    gh.merge(target())
    gh.poll()
    assert len(gh.calls) == 4
    gh.poll(now=datetime.now(UTC) + merge_checks.DISCOVERY)
    gh.calls.clear()
    gh.poll()
    assert not gh.calls and not gh.failures() and not gh.notifications


def test_other_target_needs_parent_and_base_ancestry(gh):
    gh.merge({**target(before="e" * 40), "target": "stack-parent"})
    gh.runs[BASE] = [run()]
    gh.tip = TIP
    gh.denied = "git/commits/"
    gh.poll()
    assert not gh.failures()
    gh.denied = ""
    gh.later = False
    gh.poll()
    assert not gh.failures() and not gh.notifications
    gh.later = True
    gh.runs[BEFORE] = [run()]
    gh.poll()
    failure, = gh.failures()
    assert failure["prior_failure"] == BEFORE and not gh.notifications


def test_missing_permissions_partial_pages_and_pending_limit(gh):
    gh.merge(target())
    gh.runs[BASE] = [run()]
    gh.denied = "/status?"
    gh.poll()
    assert not gh.failures()
    gh.denied = ""
    gh.runs[HEAD] = [run(None)]
    gh.poll()
    assert len(gh.failures()) == 1
    gh.runs[BASE] = [run("success"), run("failure")]
    gh.poll()
    assert gh.failures()
    gh.runs[BASE] = [run("success")]
    gh.denied = BASE + "/status?"
    gh.poll()
    assert gh.failures()
    gh.denied = ""
    gh.poll()
    assert not gh.failures()
    gh.calls.clear()
    gh.poll(now=datetime.now(UTC)+merge_checks.LIMIT)
    gh.poll()
    assert not gh.calls and gh.db.events(kinds=["merge_checks_updated"])[-1].payload["expired"]


def test_multiple_prs_redaction_and_missing_merge_evidence(gh, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "top-secret")
    gh.merge(target(base=None), target(2, TIP, "e"*40, BASE))
    gh.pull = {"merged": True, "html_url": URL+"1", "head": {"sha": HEAD}, "merge_commit_sha": BASE,
               "base": {"ref": "main", "sha": BEFORE}}
    gh.runs[BASE] = [run(name="bad\n\x1b top-secret", link="javascript:bad")]
    gh.runs[TIP] = [run(name="other", link="https://ci.test/top-secret")]
    gh.poll()
    assert len(gh.failures()) == len(gh.notifications) == 2
    for failure in gh.failures():
        assert failure["link"] == "https://github.com/o/demo/commit/" + failure["sha"]
        assert failure["name"].isprintable()
    for text in [str(gh.db.events()), str(gh.notifications), str(gh.page())]:
        assert "top-secret" not in text and "javascript:" not in text and "[redacted]" in text


def test_upgrade_project_boundary_and_budget(gh, monkeypatch):
    pid = approve(gh.core)
    gh.db.append("packet_merged", actor="harvester", subject=pid, payload={"pr_url": URL+"1"})
    gh.db.conn.execute("PRAGMA user_version=55")
    with closing(Store(gh.cfg.db_path)) as upgraded:
        assert not upgraded.query("SELECT * FROM merge_watches")
        assert not upgraded.verify()
    gh.merge({**target(), "pr_url": "https://github.com/other/demo/pull/1"})
    gh.poll()
    assert not gh.calls
    for n in range(2, 12):
        gh.merge(target(n, f"{n:040x}", f"{n+20:040x}", BEFORE))
    monkeypatch.setattr(merge_checks, "MAX_CALLS", 6)
    seen = set()
    for _ in range(12):
        gh.calls.clear()
        gh.poll()
        assert len(gh.calls) <= 6
        seen.update(path.split("/")[1] for path in gh.calls)
    assert len(seen) == 20


def test_failure_on_head_during_base_outage_and_rerun_during_outage(gh):
    gh.merge(target())
    gh.runs[HEAD] = [run()]
    gh.denied = BASE + "/check-runs"
    gh.poll()
    assert len(gh.notifications) == 1 and gh.failures()[0]["side"] == "head"
    gh.runs[HEAD] = [run("success")]
    gh.poll()
    assert not gh.failures()
    gh.denied = ""
    gh.runs[BASE] = [run("success")]
    gh.poll()
    gh.calls.clear()
    gh.poll()
    assert not gh.calls


def test_reversed_harvest_order_still_announces_first_new_failure(gh):
    gh.merge(target(2, "1"*40, TIP, BASE))
    gh.merge(target())
    gh.tip = TIP
    gh.runs[TIP] = gh.runs[BASE] = [run()]
    gh.poll()
    gh.poll()
    alert, = gh.notifications
    assert "PR #1" in alert
    failure, = gh.failures()
    assert failure["occurrences"] == 2 and gh.page()["waiting_seqs"] == [failure["seq"]]
    assert len(gh.page()["needs_you"]) == 1


def test_head_and_base_share_notice_but_need_success_on_each(gh):
    gh.merge(target())
    gh.runs[BASE] = gh.runs[HEAD] = [run()]
    gh.poll()
    failure, = gh.failures()
    assert failure["side"] == "base" and failure["occurrences"] == 2
    assert len(gh.notifications) == 1 and len(gh.page()["needs_you"]) == 1
    gh.runs[HEAD] = [run("success")]
    gh.poll()
    assert gh.failures()[0]["sha"] == BASE
    gh.runs[BASE] = [run("neutral")]
    gh.poll()
    assert gh.failures()
    gh.runs[BASE] = [run("success")]
    gh.poll()
    assert not gh.failures()


def test_later_packet_pass_resolves_without_branch_tip_lookup(gh):
    gh.merge(target())
    gh.runs[HEAD] = [run()]
    gh.poll()
    assert gh.failures()
    gh.merge(target(2, "1"*40, TIP, BASE))
    gh.runs[TIP] = [run("success")]
    gh.denied = "git/ref"
    gh.poll()
    assert not gh.failures()


def test_passing_rerun_on_later_landing_clears_the_stack_after_tip_moves(gh):
    gh.merge(target())
    gh.merge(target(2, "1"*40, TIP, BASE))
    gh.runs[BASE] = gh.runs[TIP] = [run()]
    gh.tip = TIP
    gh.poll()
    assert gh.failures()[0]["occurrences"] == 2
    gh.tip = "e"*40  # This push has no matching check.
    gh.runs[TIP] = [run("success")]
    gh.poll()
    assert not gh.failures() and not gh.page()["needs_you"]
    assert len(gh.notifications) == 1


def test_intervening_green_push_allows_a_new_alert(gh):
    gh.merge(target())
    gh.runs[BASE] = [run()]
    gh.poll()
    original, = gh.failures()
    between = "e"*40
    gh.runs[between] = [run("success")]
    gh.runs[TIP] = [run()]
    gh.tip = TIP
    gh.merge(target(2, "1"*40, TIP, between))
    gh.poll()
    reopened, = gh.failures()
    assert reopened["seq"] > original["seq"] and reopened["sha"] == TIP
    assert len(gh.notifications) == 2
