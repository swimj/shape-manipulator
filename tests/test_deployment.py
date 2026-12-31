"""Live HTTP requests, a disposable remote and a separate sm project clone."""

import json
import subprocess
from pathlib import Path

import pytest

import test_diagnostics
from shape_manipulator import config, deployment, diagnostics, merge_completion
from shape_manipulator.core import Caller
from shape_manipulator.read_limits import DEFAULT_ROWS, PAGE_BYTES
from test_diagnostics import CHIEF, TOKEN, app, approve, declaration, instance, publish
from test_mcp_server import call, payload, serving

URL = "https://github.com/example/app/pull/"
WHEN = "2026-12-29T10:00:00Z"


def declare(cfg, path="/version"):
    publish(cfg, declaration("/visits") + f"""
[deployment]
purpose = "Inspect a release"
when = "Before suggesting an update"
url = "{path}"
credential = "stats"
""")


def git(repo, *args):
    return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                                    *args], cwd=repo, text=True).strip()


def merge(core, title, *commits):
    item = core.intake_add(CHIEF, title)
    packet = core.packet_propose(Caller.for_role("shaper"), title, "S", "Brief", [item["id"]], "Why")
    first = core.store.max_seq()
    urls = [URL + str(first + i) for i in range(max(1, len(commits)))]
    prs = [{"state": "MERGED", "url": url, "mergeCommit": {"oid": sha}} for url, sha in zip(urls, commits)]
    event = merge_completion.capture(config.load(), core.store, packet["id"], prs) if prs else {"pr_url": urls[0]}
    core.store.append("packet_merged", actor="harvester", subject=packet["id"], payload=event)
    return packet["handle"], urls


def report(monkeypatch, **parts):
    data = {"version": 1, "healthy": False, "schema": "006_dev_reports", "extra": "never store",
            "components": [{"name": name, "commit": sha, "healthy": True, "deployed_at": WHEN,
                            "started_at": None, "extra": "never store"} for name, sha in parts.items()]}
    monkeypatch.setattr(test_diagnostics, "DATA", json.dumps(data))


def test_fresh_fetch_multiple_parts_and_prs(app, monkeypatch, caplog):
    cfg, core, origin, _ = app
    declare(cfg)
    local = Path(cfg.project["repo_path"])
    remote = local.parent / "repo"
    old = git(remote, "rev-parse", "HEAD")
    git(remote, "commit", "-qm", "new", "--allow-empty")
    new = git(remote, "rev-parse", "HEAD")
    assert git(local, "rev-parse", "origin/main") == old
    first, _ = merge(core, "First", old)
    second, urls = merge(core, "Second", new)
    both, links = merge(core, "Two PRs", new, old)
    before = core.store.max_seq()
    run = subprocess.run

    def outside_writer(*args, **kwargs):
        assert not core.store.conn.in_transaction
        return run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", outside_writer)
    with serving(cfg, core):
        assert "deployment_status" in {t.name for t in call(cfg, "chief", "__list__").tools}
        assert call(cfg, "shaper", "deployment_status").is_error
        assert not origin.received
        report(monkeypatch, web=old)
        check = payload(call(cfg, "chief", "deployment_status"))
        assert check["base_commit"] == new and check["checked_at"]
        assert check["components"] == [{"name": "web", "commit": old, "healthy": True,
                                        "deployed_at": WHEN, "started_at": None, "ancestry": "on base"}]
        assert check["healthy"] is False and check["schema"] == "006_dev_reports"
        assert check["state"] == "waiting" and check["total"] == check["waiting_total"] == 2
        assert check["packets"] == [
            {"handle": both, "title": "Two PRs", "prs": links, "state": "waiting"},
            {"handle": second, "title": "Second", "prs": urls, "state": "waiting"}]
        report(monkeypatch, web=new, worker=old)
        split = payload(call(cfg, "chief", "deployment_status", {"id": both}))
        assert [c["commit"] for c in split["components"]] == [new, old]
        assert split["packet"]["components"] == {"web": "live", "worker": "waiting"}
        assert split["state"] == split["packet"]["state"] == "waiting"
        assert core.deployment_status(CHIEF, first)["state"] == "live"
        report(monkeypatch, web=new)
        latest = payload(call(cfg, "chief", "deployment_status"))
        assert latest["state"] == "live" and latest["packets"] == [] and latest["total"] == 0
        assert core.deployment_status(CHIEF, both)["packet"]["state"] == "live"
    assert core.store.max_seq() == before
    cache = cfg.instance_dir / deployment.CACHE
    assert cache.stat().st_mode & 0o077 == 0
    for private in ("never store", TOKEN, origin.url):
        assert private not in str((check, split, latest, cache.read_text(), caplog.text))


def test_two_sides_of_a_merge_and_verified_fill(app, monkeypatch):
    cfg, core, _, _ = app
    declare(cfg)
    remote = Path(cfg.project["repo_path"]).parent / "repo"

    def commit(title, *parents):
        return git(remote, "commit-tree", "HEAD^{tree}", "-m", title,
                   *(arg for parent in parents for arg in ("-p", parent)))

    left, right = commit("left", "HEAD"), commit("right", "HEAD")
    base = commit("both", left, right)
    git(remote, "update-ref", "refs/heads/main", base)
    merge(core, "Left", left)
    handle, urls = merge(core, "Right", None)
    report(monkeypatch, web=left, worker=right)
    assert core.deployment_status(CHIEF, handle)["state"] == "unknown"
    packet = core.packet_get(CHIEF, handle)
    core.store.append("merge_checks_updated", actor="system:merge-checks", subject=packet["id"],
                      payload={"targets": {"pr_url": urls[0], "base": right}, "pending": {}})
    check = core.deployment_status(CHIEF)
    assert check["base_commit"] == base and check["waiting_total"] == 2 and not check["unknown_total"]
    assert [p["components"] for p in check["packets"]] == [
        {"web": "waiting", "worker": "live"}, {"web": "live", "worker": "waiting"}]


def test_unknown_ancestry_and_old_events(app, monkeypatch):
    cfg, core, origin, _ = app
    declare(cfg)
    repo = Path(cfg.project["repo_path"])
    base = git(repo, "rev-parse", "origin/main")
    other = git(repo, "commit-tree", "HEAD^{tree}", "-m", "not on base")
    one, _ = merge(core, "Known", base)
    legacy, urls = merge(core, "Legacy")
    partial, _ = merge(core, "Incomplete", None, base)
    missing, _ = merge(core, "Unknown SHA", "f" * 40)
    report(monkeypatch, web=base)
    result = core.deployment_status(CHIEF)
    assert result["state"] == "unknown" and result["waiting_total"] == 0
    assert result["unknown_total"] == 3
    assert [r["handle"] for r in result["packets"]] == [missing, partial, legacy]
    assert result["packets"][-1]["prs"] == urls
    for sha, reason in [(None, "not reported"), ("a" * 40, "unknown commit"), (other, "not on base")]:
        report(monkeypatch, web=base, worker=sha)
        check = core.deployment_status(CHIEF, one)
        assert check["state"] == check["packet"]["state"] == "unknown"
        assert check["components"][1]["ancestry"] == reason
        assert check["packet"]["components"] == {"web": "live", "worker": "unknown"}


def test_failures_preserve_last_observation(app, monkeypatch, caplog):
    cfg, core, origin, _ = app
    declare(cfg)
    repo = Path(cfg.project["repo_path"])
    base = git(repo, "rev-parse", "origin/main")
    report(monkeypatch, web=base)
    before = core.store.max_seq()
    success = core.deployment_status(CHIEF)
    assert success["state"] == "live"

    def failed(reason):
        result = core.deployment_status(CHIEF)
        assert result["state"] == "unknown" and reason in result["reason"]
        assert "waiting_total" not in result and "packets" not in result
        saved = result["last_success"]
        assert saved["checked_at"] == success["checked_at"] and saved["components"][0]["commit"] == base
        assert TOKEN not in str(result) and origin.url not in str(result)

    monkeypatch.setattr(test_diagnostics, "DATA", '{"old": true}')
    failed("Invalid deployment")
    assert core.diagnostic_call(CHIEF, "deployment")["body"] == '{"old": true}'
    for secret in (TOKEN, origin.url):
        body = json.dumps({"version": 1, "schema": secret, "components": [{"name": "web", "commit": base}]})
        monkeypatch.setattr(test_diagnostics, "DATA", body.replace(".", r"\u002e"))
        failed("withheld")
    declare(cfg, "/failure")
    failed("HTTP 403")
    declare(cfg, "/slow")
    with monkeypatch.context() as patch:
        patch.setattr(diagnostics, "TIMEOUT", .15)
        failed("timed out")
    count = len(origin.received)
    approve(cfg, {origin.url: []})
    failed("Approve the credential")
    git(repo, "remote", "set-url", "origin", str(repo.parent / "missing"))
    failed("fetch")
    assert len(origin.received) == count and core.store.max_seq() == before
    assert TOKEN not in caplog.text and origin.url not in caplog.text


def test_not_declared_and_continuation(app, monkeypatch):
    cfg, core, origin, _ = app
    check = core.deployment_status(CHIEF)
    assert check["state"] == "unknown" and "not declared" in check["reason"]
    assert not origin.received
    assert core.diagnostic_call(CHIEF, "activity")["body"] == test_diagnostics.DATA
    declare(cfg)
    repo = Path(cfg.project["repo_path"])
    base = git(repo, "rev-parse", "origin/main")
    old = git(repo, "rev-parse", "origin/main~1")
    report(monkeypatch, web=old)
    handles = [merge(core, str(i), base)[0] for i in range(DEFAULT_ROWS + 1)]
    with serving(cfg, core):
        page = payload(call(cfg, "chief", "deployment_status"))
        assert page["total"] == page["waiting_total"] == len(handles)
        assert len(page["packets"]) == DEFAULT_ROWS and len(json.dumps(page, indent=2)) <= PAGE_BYTES
        report(monkeypatch, web=base)
        rest = payload(call(cfg, "chief", "deployment_status", {"after": page["next_after"]}))
        assert rest["next_after"] is None and rest["checked_at"] == page["checked_at"]
        assert [p["handle"] for p in page["packets"] + rest["packets"]] == handles[::-1]
    assert len(origin.received) == 2
    approve(cfg, None)
    assert "not declared" in core.deployment_status(CHIEF)["reason"]


@pytest.mark.parametrize("fields", [
    {"version": True}, {"version": 1.0}, {"healthy": 1}, {"schema": "x" * 129}, {"schema": "a\nb"},
    {"components": []}, {"components": [{"name": "web"}]}, {"components": [None]},
    {"components": [{"name": f"a{i}", "commit": None} for i in range(17)]},
    {"components": [{"name": "web", "commit": None}] * 2},
    *({"components": [{"name": "web", "commit": None, key: value}]} for key, value in [
        ("commit", "123abc"), ("commit", "HEAD"), ("name", "n" * 65), ("name", "bad\n"),
        ("deployed_at", "yesterday"), ("started_at", "2026-02-31T00:00:00Z"), ("healthy", "yes")]),
])
def test_invalid_contract(fields):
    with pytest.raises(ValueError):
        deployment._observation({"version": 1, "components": [{"name": "web", "commit": None}], **fields})


def test_sm_running_commits(instance, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    import httpx
    from starlette.testclient import TestClient

    from shape_manipulator import chief_attach, chief_session, client_service, running

    cfg, core = instance
    origin = f"http://127.0.0.1:{cfg.port}"
    declaration = (Path(__file__).parents[1] / "ops/diagnostics.toml").read_text()
    publish(cfg, declaration.replace("http://127.0.0.1:8738", origin))
    cfg = approve(cfg, {origin: []})
    repo = Path(cfg.project["repo_path"]).parent / "repo"
    old = git(repo, "rev-parse", "HEAD")
    git(repo, "commit", "-qm", "new", "--allow-empty")
    new = git(repo, "rev-parse", "HEAD")
    handle, _ = merge(core, "New work", new)
    url = origin + "/diagnostics/deployment"
    with serving(cfg, core):
        assert httpx.get(url).json() == {"version": 1, "components": [{"name": "project-server", "commit": None}]}
        assert core.deployment_status(CHIEF, handle)["state"] == "unknown"

    installed = old
    metadata = SimpleNamespace(read_text=lambda name: json.dumps({"vcs_info": {"vcs": "git", "commit_id": installed}}))
    monkeypatch.setattr(running, "distribution", lambda name: metadata)

    async def host():
        session = chief_session.Session(cfg.instance_dir, None)
        session.started.set()
        return session

    chief = asyncio.run(host())
    monkeypatch.setattr(chief_attach, "query", lambda home, kind, timeout: chief.status())
    with TestClient(client_service.application(client_service.Settings()), base_url="http://127.0.0.1:8736") as client:
        monkeypatch.setattr(client_service, "health", lambda bind, timeout: client.get("/v1/health").json())
        with serving(cfg, core):
            installed = new
            assert httpx.get(url).json() == {"version": 1, "components": [
                {"name": "project-server", "commit": old}, {"name": "client-service", "commit": old},
                {"name": "hosted-chief", "commit": old}]}
            assert core.deployment_status(CHIEF)["waiting_total"] == 1
        with serving(cfg, core):
            chief = asyncio.run(host())
            assert core.deployment_status(CHIEF, handle)["packet"]["components"] == {
                "project-server": "live", "client-service": "waiting", "hosted-chief": "live"}
            monkeypatch.setattr(client_service, "health", lambda bind, timeout: {"sm_commit": "/private/path"})
            assert core.deployment_status(CHIEF, handle)["state"] == "unknown"
