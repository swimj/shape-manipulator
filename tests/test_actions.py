"""Actions reads through the role-checked handle and gh's HTTP boundary."""

import json
import subprocess

import pytest

from shape_manipulator import actions, config, merge_checks, pr_checks, research
from shape_manipulator.chief_pages import ChiefPages, size
from shape_manipulator.core import Caller, HandleError, RoleError
from shape_manipulator.read_limits import ARTIFACT_BYTES, PAGE_BYTES
from test_chief_pages import collect, pages
from test_mcp_server import call, free_port, payload, serving
from test_pr_read import CHIEF, HEAD, URL, packet

REPO = "https://github.com/org/project"
RUN = REPO + "/actions/runs/42"
LINK = RUN + "/job/899"
JOB = "actions/jobs/899"
STEP = JOB + "/steps/7/logs"
ALL = "actions/runs/42/jobs?filter=all&per_page=100"
BASE = "actions/runs?branch=main&per_page=10&head_sha=" + HEAD
HISTORY = "actions/workflows/88/runs?branch=main&per_page=10"
RESEARCH = Caller("research", "research:local", tool_grant=frozenset({"pr_checks"}))


def run(number=42, sha=HEAD, attempt=2):
    return {"id": number, "html_url": REPO + f"/actions/runs/{number}", "name": "CI", "workflow_id": 88,
            "repository": {"full_name": "Org/Project"}, "head_repository": {"full_name": "Org/Project"},
            "head_branch": "main", "event": "push", "head_sha": sha, "run_attempt": attempt,
            "status": "completed", "conclusion": "success", "created_at": f"2026-12-01T12:{number}:00Z"}


def job(number=899, attempt=1, result="failure", *, run_id=42, sha=HEAD, name="browser"):
    steps = [{"number": 1, "name": "checkout", "conclusion": "success"},
             {"number": 7, "name": "test browser", "conclusion": result}]
    return {"id": number, "name": name, "run_id": run_id, "head_sha": sha, "run_attempt": attempt,
            "html_url": f"{REPO}/actions/runs/{run_id}/job/{number}",
            "status": "completed" if result else "queued", "conclusion": result,
            "created_at": f"2026-12-01T12:{run_id}:05Z", "steps": steps}


def notice(core, packet_id, **kwargs):
    failure = {"name": "browser", "link": LINK, "key": "check-key", "side": "base", "sha": HEAD,
               "branch": "main", "pr_url": URL, "prior_failure": None, "conclusion": "failure", **kwargs}
    return core.store.append("merge_check_failed", subject=packet_id, actor="system:merge-checks", payload=failure).seq


@pytest.fixture
def api(packet, monkeypatch):
    core, p = packet
    first, second = job(), job(900, 2, "success")
    responses = {
        "git/ref/heads/main": {"ref": "refs/heads/main", "object": {"type": "commit", "sha": HEAD}},
        BASE: {"total_count": 1, "workflow_runs": [run()]},
        "actions/runs/42": run(),
        ALL: {"total_count": 2, "jobs": [second, first]},
        "actions/runs/42/attempts/1/jobs?per_page=100": {"total_count": 1, "jobs": [first]},
        JOB: first, "actions/jobs/900": second,
        STEP: b"FAILED tests/ui.py::test_save\nAssertionError: save button missing",
        JOB + "/logs": b"checkout\n##[error]save button missing",
        HISTORY: {"total_count": 1, "workflow_runs": [run()]},
        "calls": [],
    }

    def gh(argv, *, cwd, env, stdin, stdout, stderr, timeout):
        assert not core.store.conn.in_transaction
        assert argv[:4] == ["gh", "api", "--hostname", "github.com"]
        assert argv[4].startswith("repos/org/project/") and argv[5:] == ["--include", "--allow-escape-sequences"]
        assert "GH_REPO" not in env and stdin == stderr == subprocess.DEVNULL
        path = argv[4].removeprefix("repos/org/project/")
        responses["calls"].append(path)
        data = responses[path]
        code = data if isinstance(data, int) else 200
        stdout.write(f"HTTP/2.0 {code} Status\nPrivate: header-secret\r\n\r\n".encode())
        if code != 200:
            stdout.write(b"private response body")
        else:
            stdout.write(data if isinstance(data, bytes) else json.dumps(data).encode())
        return subprocess.CompletedProcess(argv, int(code != 200))

    monkeypatch.setattr(subprocess, "run", gh)
    # Let the production watcher produce the notice from attempt one. By the
    # time the agent asks, the latest outcome has already changed to success.
    target = {"branch": "main", "target": "main", "pr_url": URL.lower(), "base": HEAD,
              "head": "e" * 40, "before": "d" * 40}
    core.packet_decide(CHIEF, p["id"], "go")
    core.store.append("packet_merged", subject=p["id"], actor="harvester",
                      payload={"pr_url": target["pr_url"], "check_targets": [target]})
    for sha in (HEAD, target["head"], target["before"]):
        check = {"id": 899, "name": "browser", "head_sha": sha, "app": {"id": 42, "slug": "github-actions"},
                 "status": "completed", "conclusion": "failure" if sha == HEAD else "success", "details_url": LINK}
        responses[f"commits/{sha}/check-runs?filter=latest&per_page=100&page=1"] = {"total_count": 1, "check_runs": [check]}
        responses[f"commits/{sha}/status?per_page=100&page=1"] = {"total_count": 0, "sha": sha, "statuses": []}
    merge_checks.run_once(config.load(), core.store, core.instance_dir)
    failure, = merge_checks.active(core.store.conn)
    responses["calls"].clear()
    return core, responses, failure["seq"]


@pytest.mark.parametrize("clear", ["passed", "dismissed", None])
def test_notice_survives_resolution_and_matches_links_and_sha(api, clear):
    core, gh, seq = api
    if clear == "dismissed":
        core.merge_check_dismiss(CHIEF, seq)
    elif clear:
        check, = gh[f"commits/{HEAD}/check-runs?filter=latest&per_page=100&page=1"]["check_runs"]
        check.update(id=900, conclusion="success", details_url=RUN + "/job/900")
        merge_checks.run_once(config.load(), core.store, core.instance_dir)
    assert bool(merge_checks.active(core.store.conn)) == (clear is None)
    before = core.store.max_seq()
    result = core.pr_checks(CHIEF, notice_seq=seq)
    failure, = result["jobs"]
    assert failure["job_id"] == 899 and failure["head_sha"] == HEAD and failure["attempt"] == 1
    assert failure["link"] == LINK and failure["conclusion"] == "failure"
    step, = failure["failed_steps"]
    assert step["name"] == "test browser" and "test_save" in step["log"] and "button missing" in step["log"]
    assert result["runs"][0]["latest_attempt"] == 2 and result["runs"][0]["latest_conclusion"] == "success"
    for kwargs in ({"url": LINK + "?pr=2#step:7:2"}, {"url": RUN, "attempt": 1}, {"url": RUN + "/attempts/1"}):
        assert core.pr_checks(RESEARCH, **kwargs) == result
    for kwargs in ({"url": RUN}, {"sha": HEAD}):
        passed, failed = core.pr_checks(CHIEF, **kwargs)["jobs"]
        assert passed["attempt"] == 2 and passed["conclusion"] == "success" and failed == failure
    history = core.pr_checks(CHIEF, notice_seq=seq, history=True)["history"]
    assert [(j["attempt"], j["conclusion"]) for j in history] == [(2, "success"), (1, "failure")]
    assert history[1]["failed_steps"] == [{"name": "test browser", "number": 7}]
    assert "log" not in str(history) and core.store.max_seq() == before


def test_commit_link_uses_saved_check_identity_and_attempt(api):
    core, gh, _ = api
    app = {"id": 42, "slug": "github-actions"}
    checks = f"commits/{HEAD}/check-runs?filter=all&per_page=100"
    url = "https://api.github.com/repos/org/project/check-runs/9"
    gh[checks] = {"total_count": 1, "check_runs": [
        {"url": url, "head_sha": HEAD, "app": app, "name": "browser", "conclusion": "failure"}]}
    gh[JOB]["check_run_url"] = url
    gh["actions/jobs/900"]["check_run_url"] = url + "0"
    link = REPO + "/commit/" + HEAD
    seq = notice(core, "pkt_commit", link=link, key=pr_checks.check_key("check", app, "browser"))
    assert core.pr_checks(CHIEF, notice_seq=seq)["jobs"][0]["attempt"] == 1
    seq = notice(core, "pkt_status", link=link, key=pr_checks.check_key("status", {}, "browser"))
    assert "outside GitHub Actions" in core.pr_checks(CHIEF, notice_seq=seq)["message"]


def test_attempt_endpoint_is_authoritative_when_job_lacks_attempt(api):
    core, gh, _ = api
    del gh[JOB]["run_attempt"]
    with pytest.raises(HandleError, match="explicit attempt"):
        core.pr_checks(CHIEF, url=LINK)
    result = core.pr_checks(CHIEF, url=RUN, attempt=1)
    assert result["jobs"][0]["attempt"] == 1 and "test_save" in str(result)
    gh[JOB]["run_attempt"] = 2
    gh["calls"].clear()
    with pytest.raises(HandleError):
        core.pr_checks(CHIEF, url=RUN, attempt=1)
    assert STEP not in gh["calls"]


def test_run_notice_never_guesses_among_ambiguous_failures(api):
    core, gh, _ = api
    seq = notice(core, "pkt_run", link=RUN, key="run")
    assert "test_save" in core.pr_checks(CHIEF, notice_seq=seq)["jobs"][0]["failed_steps"][0]["log"]
    gh[ALL]["jobs"].append(job(777))
    gh[ALL]["total_count"] += 1
    gh["calls"].clear()
    with pytest.raises(HandleError, match="No unique job"):
        core.pr_checks(CHIEF, notice_seq=seq)
    assert not any(c.endswith("/logs") for c in gh["calls"])


def test_workflow_history_bounds_namesakes_and_outcomes(api):
    core, gh, seq = api
    older = "b" * 40
    gh[HISTORY] = {"total_count": 50, "workflow_runs": [run(), run(41, older, 1)]}
    jobs = [job(i, result=result, run_id=41, sha=older) for i, result in enumerate(
        ["failure", "success", "cancelled", None], 10)]
    jobs.append(job(14, run_id=41, sha=older, name="other job"))
    gh["actions/runs/41/jobs?filter=all&per_page=100"] = {"total_count": len(jobs), "jobs": jobs}
    view = core.pr_checks(RESEARCH, url=LINK, history=True)
    assert view["partial"] and view["limits"] and view["runs_inspected"] == 2
    assert view["oldest_run"] == run(41)["created_at"] and view["newest_run"] == run()["created_at"]
    assert view["workflow_id"] == 88 and view["branch"] == "main" and view["name"] == "browser"
    rows = view["history"][2:]
    assert [row["job_id"] for row in rows] == [10, 11, 12, 13]
    assert [row["conclusion"] for row in rows] == ["failure", "success", "cancelled", None]
    assert all(row["same_name_in_attempt"] for row in rows)
    assert rows[-1]["status"] == "queued" and len(set(row["link"] for row in rows)) == 4
    assert all(row["head_sha"] == older and row["time"] for row in rows)
    assert len(gh["calls"]) == 5 and not any(c.endswith("logs") for c in gh["calls"])


def test_history_caps_requests_and_excludes_other_sources(api):
    core, gh, _ = api
    runs = [run(i) for i in range(1, 21)]
    runs[0]["head_repository"] = {"full_name": "someone/fork"}
    runs[1]["event"] = "pull_request"
    runs[2]["head_branch"] = "feature"
    gh[HISTORY] = {"total_count": 20, "workflow_runs": runs}
    for i in range(4, 11):
        gh[f"actions/runs/{i}/jobs?filter=all&per_page=100"] = {
            "total_count": 110, "jobs": [job(i*100+j, run_id=i) for j in range(100)]}
    view = core.pr_checks(RESEARCH, url=LINK, history=True)
    assert len(gh["calls"]) <= actions.MAX_RUNS + 3
    assert view["partial"] and view["runs_inspected"] == 7 and len(view["history"]) == actions.MAX_JOBS
    assert {j["run_id"] for j in view["history"]} == {4}
    pager = ChiefPages()
    for caller in (CHIEF, RESEARCH):
        assert collect(lambda after: pager.read(core, caller, "pr_checks", dict(url=LINK, history=True, after=after))) == view


def test_limits_on_failures_and_no_log_requests_during_history(api):
    core, gh, _ = api
    jobs = [job(i) for i in range(1, 9)]
    gh[ALL] = {"total_count": len(jobs), "jobs": jobs}
    for item in jobs:
        path = f"actions/jobs/{item['id']}"
        gh[path + "/steps/7/logs"] = 404
        gh[path + "/logs"] = b"##[error]problem" * 5000
    result = core.pr_checks(CHIEF, url=RUN)
    assert result["partial"] and len(result["jobs"]) == 8
    assert sum(len(row.get("log", "")) for row in result["jobs"]) <= ARTIFACT_BYTES
    assert len(gh["calls"]) == 2 + 2 * actions.MAX_FAILURES
    gh[ALL] = 403
    history = core.pr_checks(CHIEF, url=LINK, history=True)
    assert history["partial"] and "permission" in str(history["limits"]) and "private response" not in str(history)


def test_search_paging_redaction_and_changed_log(api, monkeypatch):
    core, gh, seq = api
    secret = config.load().tokens["chief"]
    monkeypatch.setenv("GH_TOKEN", "private-env-value")
    data = ("a" * (ARTIFACT_BYTES-5) + " " + secret + " ").ljust(65532, " ") + "ghp_abcdefghijklmno"
    data += "\nfirst context\nrare test case 文\nsecond context\n" + "🌃" * 11000
    data += "Bearer sensitive.value+/== private-env-value sm-thread.scope\n" + "z" * 40000
    data += "\nrare test case again\n" + "q" * 20000 + "\n##[error]failure at the end"
    gh[STEP] = 404
    gh[JOB + "/logs"] = data.encode()
    excerpt, = core.pr_checks(CHIEF, notice_seq=seq)["jobs"]
    assert excerpt["log_truncated"] and "rare test case" not in excerpt["log"]
    expected = data
    secrets = [secret, "ghp_abcdefghijklmno", "sensitive.value+/==", "private-env-value", "sm-thread.scope"]
    for value in secrets:
        expected = expected.replace(value, "[redacted]")
    pager = ChiefPages()
    for caller in (CHIEF, RESEARCH):
        def read(after, **kw):
            return pager.read(core, caller, "pr_checks", dict(url=LINK, after=after, **kw))
        chunks = list(pages(lambda after: read(after, log=True)))
        assert len(chunks) > 6 and all(c["total_bytes"] == len(expected.encode()) for c in chunks)
        assembled = b""
        for chunk in chunks:
            assert chunk["offset"] == len(assembled)
            assembled += chunk["log"].encode()
        assert assembled.decode() == expected
        first, second = pages(lambda after: read(after, search="rare test case"))
        assert "first context\nrare test case 文\nsecond context" in first["log"]
        assert "rare test case again" in second["log"]
        assert not any(v in str((excerpt, first, second, chunks)) for v in [*secrets, "header-secret"])
        missing = read(0, search="not-in-the-log")
        assert "No matches" in missing["message"]
        for value in secrets:
            assert read(0, search=value) == missing
    gh[JOB + "/logs"] += b"change"
    with pytest.raises(HandleError, match="changed log"):
        read(chunks[0]["next_after"], log=True)


def test_successful_job_and_search_context_across_chunks(api):
    core, gh, _ = api
    data = b"x" * 65530 + b"needle one" + b"a" * 764 + b"needle two"
    gh["actions/jobs/900/logs"] = data
    link = RUN + "/job/900"
    one = core.pr_checks(CHIEF, url=link, search="needle")
    two = core.pr_checks(CHIEF, url=link, search="needle", after=one["next_after"])
    assert "needle one" in one["log"] and "needle two" in two["log"] and two["next_after"] is None
    assert core.pr_checks(CHIEF, url=link, log=True)["log"] == "x" * ARTIFACT_BYTES


@pytest.mark.parametrize("code, message", [(403, "permission"), (401, "permission"), (404, "expired"), (410, "expired")])
def test_unavailable_log_keeps_failed_steps_and_distinguishes_http_errors(api, code, message):
    core, gh, seq = api
    gh[STEP] = gh[JOB + "/logs"] = code
    result = core.pr_checks(CHIEF, notice_seq=seq)
    assert result["partial"] and message in result["jobs"][0]["message"]
    assert result["jobs"][0]["failed_steps"][0]["number"] == 7
    assert "private response" not in str(result) and "header-secret" not in str(result)
    if code in (401, 403):
        with pytest.raises(HandleError, match="permission") as e:
            core.pr_checks(CHIEF, url=LINK, search="something")
        assert "private response" not in str(e.value)
    else:
        assert message in core.pr_checks(CHIEF, url=LINK, log=True)["message"]


def test_unfinished_and_external(api):
    core, gh, _ = api
    seq = notice(core, "pkt_external", link="https://ci.test/jobs/123", key="external")
    assert "outside GitHub Actions" in core.pr_checks(CHIEF, notice_seq=seq)["message"]
    assert not gh["calls"]
    gh[JOB] = job(result=None)
    assert "still running" in core.pr_checks(CHIEF, url=LINK, log=True)["message"]
    assert "still running" in core.pr_checks(CHIEF, url=LINK)["jobs"][0]["message"]
    assert STEP not in gh["calls"] and JOB + "/logs" not in gh["calls"]


@pytest.mark.parametrize("url", [
    LINK.replace("org", "other"), LINK.replace("project", "other"), LINK.replace("github.com", "github.com.evil"),
    LINK.replace("github.com", "github.com@evil"), LINK.replace("https:", "http:"), RUN + "/job/../899",
    RUN + "/job/899%2flogs", RUN + "/job/899/logs", RUN + "/attempts/-1", RUN + "/job/0", LINK + "\n",
])
def test_reject_untrusted_links_before_api(api, url):
    core, gh, _ = api
    with pytest.raises(HandleError):
        core.pr_checks(CHIEF, url=url)
    assert not gh["calls"]


@pytest.mark.parametrize("source,key,value", [
    ("actions/runs/42", "id", 3), ("actions/runs/42", "repository", {"full_name": "elsewhere/repo"}),
    ("actions/runs/42", "html_url", "https://elsewhere/"), ("actions/runs/42", "head_sha", "c"*40),
    (JOB, "id", 908), (JOB, "head_sha", "b"*40), (JOB, "run_id", 2), (JOB, "name", "build"),
    (JOB, "html_url", LINK.replace("org", "foreign")), (JOB, "run_attempt", 3), (JOB, "steps", [{"number": "../logs"}]),
])
def test_inconsistent_responses_do_not_select_a_log(api, source, key, value):
    core, gh, seq = api
    gh[source][key] = value
    with pytest.raises(HandleError):
        core.pr_checks(CHIEF, notice_seq=seq)
    assert STEP not in gh["calls"] and JOB + "/logs" not in gh["calls"]


def test_sha_requires_base_ancestry(api):
    core, gh, _ = api
    tip = "b" * 40
    gh["git/ref/heads/main"]["object"]["sha"] = tip
    compare = f"compare/{HEAD}...{tip}?per_page=1"
    gh[compare] = {"status": "diverged"}
    with pytest.raises(HandleError, match="base branch"):
        core.pr_checks(CHIEF, sha=HEAD)
    assert BASE not in gh["calls"]
    gh[compare] = {"status": "ahead", "base_commit": {"sha": HEAD}, "merge_base_commit": {"sha": HEAD}}
    assert core.pr_checks(CHIEF, sha=HEAD)["jobs"]


def test_validate_request_and_role_before_any_reads(api):
    core, gh, seq = api
    for args in ({}, {"notice_seq": seq-1}, {"sha": "main"}, {"id": "x", "sha": HEAD}, {"notice_seq": seq, "url": LINK},
                 {"url": LINK, "check_id": "check:9"}, {"url": RUN, "attempt": 0}, {"url": RUN, "history": True},
                 {"url": LINK, "search": ""}, {"url": LINK, "search": "🌿"*100}, {"url": LINK, "log": True, "history": True}):
        with pytest.raises(HandleError):
            core.pr_checks(CHIEF, **args)
    for caller in (Caller.for_role("shaper"), Caller.for_role("compactor"), Caller("implementer", "hand-off"),
                   Caller("research", "research:outside", project_question=True, tool_grant=research.PROJECT_READS)):
        with pytest.raises(RoleError):
            core.pr_checks(caller, notice_seq=seq)
    assert not gh["calls"]


def test_live_mcp_roles_and_log_pages(api):
    core, gh, seq = api
    cfg = config.load()
    cfg.port = free_port()
    gh[JOB + "/logs"] = b"x" * ARTIFACT_BYTES + b"end"
    worker = research.TOKEN_PREFIX + "local"
    core.store.append("research_asked", actor=CHIEF.actor, subject="q-1", payload={"question": "Why?"})
    core.store.append("research_started", actor="system:research", subject="q-1",
                      payload={"run_id": "r1", "token_hash": research.token_hash(worker),
                               "read_tools": research.read_handles(cfg), "expires_at": core.clock().timestamp() + 600})
    for purpose in ("research", "sync"):
        token = research.THREAD_TOKEN_PREFIX + purpose
        core.store.append("research_thread_opened", actor=CHIEF.actor, subject=purpose,
                          payload={"purpose": purpose, "read_key_hash": research.token_hash(token),
                                   "read_tools": research.read_handles(cfg)})
    with serving(cfg, core):
        args = {"notice_seq": seq, "log": True}
        for role in ("chief", worker, research.THREAD_TOKEN_PREFIX + "research", research.THREAD_TOKEN_PREFIX + "sync"):
            first = payload(call(cfg, role, "pr_checks", args))
            assert size(first) < PAGE_BYTES
            assert payload(call(cfg, role, "pr_checks", {**args, "after": first["next_after"]}))["log"] == "end"
        assert "refused" in call(cfg, "shaper", "pr_checks", args).content[0].text
