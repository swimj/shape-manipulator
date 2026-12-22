"""GitHub responses for the packet-scoped check reader. No network or gh login."""

import io
import json
import subprocess

import pytest

from shape_manipulator import cli, config, pr_checks
from shape_manipulator.chief_pages import ChiefPages
from shape_manipulator.core import Caller, HandleError, RoleError
from shape_manipulator.read_limits import ARTIFACT_BYTES
from test_chief_pages import collect
from test_pr_read import CHIEF, HEAD, URL, link, packet

CHECKS = f"commits/{HEAD}/check-runs?filter=latest&per_page=100&page=1"
STATUS = f"commits/{HEAD}/status?per_page=100&page=1"
JOB = "actions/jobs/899"
STEP = JOB + "/steps/3/logs"
RESEARCH = Caller.for_role("research")


@pytest.fixture
def github(monkeypatch):
    run = {"head_sha": HEAD, "id": 201, "app": {"slug": "github-actions"},
           "name": "tests (mac)", "status": "completed", "conclusion": "failure",
           "details_url": "https://github.com/Org/Project/actions/runs/42/job/899",
           "url": "https://api.github.com/repos/Org/Project/check-runs/201"}
    responses = {
        "pulls/42": {"html_url": URL, "head": {"sha": HEAD}},
        CHECKS: {"total_count": 1, "check_runs": [run]},
        STATUS: {"total_count": 1, "sha": HEAD, "statuses": [
            {"id": 201, "context": "build", "state": "pending", "target_url": "https://example.org/ci"}]},
        JOB: {"id": 899, "status": "completed", "run_attempt": 2, "head_sha": HEAD,
              "check_run_url": run["url"], "steps": [
                  {"number": 1, "name": "setup", "conclusion": "success"},
                  {"number": 3, "name": "unit tests", "conclusion": "failure"}]},
        STEP: b"Expected green, got red\n##[error]exit 1",
        "calls": [],
    }

    def gh(argv, *, cwd, env, stdin, stdout, stderr, timeout):
        assert argv[:4] == ["gh", "api", "--hostname", "github.com"]
        assert argv[5:] == ["--include", "--allow-escape-sequences"]
        assert "GH_REPO" not in env and stdin == stderr == subprocess.DEVNULL
        assert argv[4].startswith("repos/Org/Project/")
        path = argv[4].removeprefix("repos/Org/Project/")
        responses["calls"].append(path)
        data = responses[path]
        if isinstance(data, list):
            data = data.pop(0)
        code = data if isinstance(data, int) else 200
        stdout.write(f"HTTP/2.0 {code} Status\nPrivate: header-secret\r\n\r\n".encode())
        if code != 200:
            stdout.write(b"private response body")
        else:
            stdout.write(data if isinstance(data, bytes) else json.dumps(data).encode())
        return subprocess.CompletedProcess(argv, int(code != 200))

    monkeypatch.setattr(subprocess, "run", gh)
    return responses


@pytest.fixture
def linked(packet, github):
    core, p = packet
    link(core, p)
    return core, p


@pytest.mark.parametrize("hosted", [False, True])
def test_chief_and_investigator_grants(tmp_path, hosted):
    cfg, _ = config.init(tmp_path / "config.toml")
    launch = cli.chief_launch_config(cfg, tmp_path, hosted=hosted)
    agents = json.loads(launch.flags["agents"])
    for role in ("chief", "investigator"):
        assert "mcp__sm__pr_checks" in agents[role]["tools"]
        assert ("mcp__sm__pr_read" in agents[role]["tools"]) == (role == "investigator")


def test_current_matrix_jobs_statuses_and_latest_attempt(linked, github):
    core, p = linked
    before = core.store.max_seq()
    gh = github
    gh[CHECKS]["total_count"] = 2
    run = gh[CHECKS]["check_runs"][0]
    gh[CHECKS[:-1] + "2"] = {"total_count": 2, "check_runs": [dict(run, id=202, conclusion="success")]}
    gh[STATUS]["total_count"] = 2
    gh[STATUS[:-1] + "2"] = {"sha": HEAD, "total_count": 2, "statuses": [
        {"context": "CLA", "state": "failure", "id": 203, "target_url": None}]}
    result = core.pr_checks(CHIEF, p["handle"].upper())
    assert result["head_sha"] == HEAD and result["url"] == URL
    first, second, pending, failed = result["checks"]
    assert first == {"id": "check:201", "name": run["name"], "actions": True, "status": "completed",
                     "conclusion": "failure", "link": run["details_url"]}
    assert second["name"] == first["name"] and second["id"] == "check:202"
    assert pending == {"id": "status:201", "status": "pending", "conclusion": None, "name": "build",
                       "actions": False, "link": "https://example.org/ci"}
    assert failed["conclusion"] == "failure" and failed["link"] == URL + "/checks"
    assert JOB not in gh["calls"]
    detail = core.pr_checks(RESEARCH, p["id"], first["id"])
    assert detail["head_sha"] == HEAD and detail["attempt"] == 2 and detail["job_id"] == 899
    assert detail["failed_steps"] == [{"name": "unit tests", "number": 3, "log": gh[STEP].decode(),
                                       "log_truncated": False}]
    assert core.store.max_seq() == before
    with pytest.raises(HandleError, match="latest attempt"):
        core.pr_checks(CHIEF, p["id"], "check:200")


def test_packet_and_grant_boundaries(packet, github):
    core, p = packet
    with pytest.raises(HandleError, match="no recorded PR"):
        core.pr_checks(CHIEF, p["handle"])
    with pytest.raises(HandleError, match="no packet"):
        core.pr_checks(CHIEF, URL)
    with pytest.raises(RoleError):
        core.pr_checks(Caller("research", "research:t", tool_grant=frozenset({"pr_read"})), p["id"])
    link(core, p, url=URL.replace("Project", "Other"))
    with pytest.raises(HandleError, match="outside the project"):
        core.pr_checks(CHIEF, p["id"])
    assert not github["calls"]


@pytest.mark.parametrize("field", ["head_sha", "check_run_url", "id"])
def test_job_must_match_check_before_log(linked, github, field):
    core, p = linked
    github[JOB][field] = "b" * 40
    with pytest.raises(HandleError, match="current PR head"):
        core.pr_checks(CHIEF, p["id"], "check:201")
    assert STEP not in github["calls"]


@pytest.mark.parametrize("check_id", [None, "check:201"])
def test_moved_head(linked, github, check_id):
    core, p = linked
    pr = github["pulls/42"]
    github["pulls/42"] = [pr, dict(pr, head={"sha": "c" * 40})]
    with pytest.raises(HandleError, match="head changed"):
        core.pr_checks(CHIEF, p["id"], check_id)
    github["pulls/42"] = pr
    github[CHECKS]["check_runs"][0]["head_sha"] = "b" * 40
    with pytest.raises(HandleError, match="current PR head"):
        core.pr_checks(CHIEF, p["id"], check_id)


def test_no_checks_running_and_external(linked, github):
    core, p = linked
    run = github[CHECKS]["check_runs"][0]
    run.update(status="in_progress", conclusion=None)
    assert "still running" in core.pr_checks(CHIEF, p["id"], "check:201")["message"]
    run.update(app={"slug": "other"}, status="completed", conclusion="failure")
    for check in ("check:201", "status:201"):
        assert "outside GitHub Actions" in core.pr_checks(CHIEF, p["id"], check)["message"]
    github[CHECKS].update(total_count=0, check_runs=[])
    github[STATUS].update(total_count=0, statuses=[])
    assert "no checks" in core.pr_checks(CHIEF, p["id"])["message"]
    assert JOB not in github["calls"]


@pytest.mark.parametrize("status", [401, 403, 404, 410])
def test_safe_http_errors(linked, github, status):
    core, p = linked
    github[STEP] = github[JOB + "/logs"] = status
    if status in (404, 410):
        detail = core.pr_checks(CHIEF, p["id"], "check:201")
        assert "expired or was deleted" in detail["message"]
        assert detail["failed_steps"][0]["name"] == "unit tests"
        message = str(detail)
    else:
        with pytest.raises(HandleError, match="Missing GitHub permission") as exc:
            core.pr_checks(CHIEF, p["id"], "check:201")
        message = str(exc.value)
    assert "header-secret" not in message and "private response" not in message


def test_failed_step_budget_job_fallback_and_marker_across_chunks(linked, github):
    core, p = linked
    github[JOB]["steps"].append({"number": 4, "name": "publish", "conclusion": "failure"})
    github[STEP] = b"a\n" * 32766 + b"##[error]assertion failed\n" + b"cleanup\n" * 10000
    github[JOB + "/steps/4/logs"] = b"b\n" * 30000 + b"publish failed"
    result = core.pr_checks(CHIEF, p["id"], "check:201")
    a, b = result["failed_steps"]
    assert result["log_truncated"] and "assertion failed" in a["log"] and "publish failed" in b["log"]
    assert len(a["log"]) + len(b["log"]) <= ARTIFACT_BYTES
    github[JOB + "/logs"] = github[STEP]
    github[STEP] = 404
    result = core.pr_checks(CHIEF, p["id"], "check:201")
    assert result["log_truncated"] and "assertion failed" in result["log"]


def test_secrets_redacted_before_paging_or_trimming(linked, github, monkeypatch):
    core, p = linked
    monkeypatch.setenv("GH_TOKEN", "private-gh-env")
    tokens = [config.load().tokens["chief"], "private-gh-env", "ghp_" + "w" * 36,
              "sm-thread.fake-key", "sm-implementer.handoff", "sm-research.question", "github_pat_example"]
    secrets = " ".join(tokens) + " Bearer sensitive.value+/=="
    run = github[CHECKS]["check_runs"][0]
    run["name"] = "文" * 4500 + secrets
    github[STATUS]["statuses"][0].update(target_url="https://example.org/" + secrets)
    pager = ChiefPages()
    listing = collect(lambda after: pager.read(core, CHIEF, "pr_checks", {"id": p["id"], "after": after}))
    github[JOB]["steps"][0].update(name=secrets)
    github[JOB]["steps"][1].update(name=secrets)
    github[STEP] = ("Bearer " + "s" * 90000 + "\n" + secrets + "\n##[error]bad").encode()
    detail = core.pr_checks(CHIEF, p["id"], "check:201")
    for result in (listing, detail):
        text = json.dumps(result)
        assert "[redacted]" in text and "header-secret" not in text
        assert not any(secret in text for secret in [*tokens, "sensitive", "s" * 100])
    assert "##[error]bad" in detail["failed_steps"][0]["log"]


def test_log_memory_and_secret_at_left_cut():
    class Limited(io.BytesIO):
        def read(self, size=-1):
            assert 0 < size <= 65536
            return super().read(size)

    token = b"opaque-sm-credential"
    stream = Limited(b"prefix\n" * 50000 + token + b"!" * (ARTIFACT_BYTES - 10))
    log, truncated = pr_checks._excerpt(stream, [token], ARTIFACT_BYTES)
    assert truncated and "credential" not in log and len(log) <= ARTIFACT_BYTES


def test_redact_before_right_cut_and_keep_error():
    token = b"opaque-sm-credential"
    data = b"##[error]bad\n".ljust(ARTIFACT_BYTES - 10, b".") + token + b"\n" * ARTIFACT_BYTES
    log, truncated = pr_checks._excerpt(io.BytesIO(data), [token], ARTIFACT_BYTES)
    assert truncated and "##[error]bad" in log and "opaque" not in log


def test_paged_log_keeps_head_and_redaction(linked, github):
    core, p = linked
    pager = ChiefPages()
    github[STEP] = ("文" * 5100 + " Bearer private-suffix\n##[error]bad").encode()

    def read(after):
        return pager.read(core, CHIEF, "pr_checks", {"id": p["id"], "check_id": "check:201", "after": after})

    result = collect(read)
    assert result["failed_steps"][0]["log"].endswith(" Bearer [redacted]\n##[error]bad")
    after = read(0)["next_after"]
    github[STEP] += b"changed"
    with pytest.raises(HandleError, match="changed"):
        read(after)
