"""Use a disposable repository, instance, Codex home and Responses provider."""

import asyncio
import base64
import subprocess
import tomllib
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import tomlkit

from shape_manipulator import browser_session, browser_sites, cli, config, research_mcp, research_permissions
from shape_manipulator import research_threads as rt, thread_browser
from shape_manipulator.core import HandleError

from test_research_threads import codex, inherited, instance
from test_research_turn import CHIEF, CODEX, provider, terminal, tool_calls, wait_for

APP = "https://app.example.org"
IDP = "https://login.example.org"
OTHER = "https://other.example.org"


def declare(cfg, app=APP, idp=IDP, extra=()):
    repo = cfg.instance_dir.parent / "repo"
    (repo / "browser.toml").write_text(tomlkit.dumps({
        "start": app + "/", "origins": [app, *extra], "sign_in_origins": [idp]}))
    subprocess.run(["git", "add", "browser.toml"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                    "commit", "-qm", "browser"], cwd=repo, check=True)
    subprocess.run(["git", "fetch", "-q", "origin"], cwd=cfg.project["repo_path"], check=True)


def approve(cfg, app=APP, idp=IDP):
    with config.edit_config(cfg.instance_dir / "config.toml") as doc:
        doc["browser"] = {"declaration": "browser.toml", "origins": [app], "sign_in_origins": [idp]}
    return config.load()


@pytest.fixture
def enabled(instance):
    cfg, core = instance
    declare(cfg)
    return approve(cfg), core


def test_only_reviewed_exact_origins(enabled):
    cfg, core = enabled
    assert browser_sites.sites(cfg) == browser_sites.Sites(APP + "/", {APP}, {IDP})
    declare(cfg, extra=(OTHER, IDP))
    assert browser_sites.sites(cfg).origins == {APP}
    with config.edit_config(cfg.instance_dir / "config.toml") as doc:
        doc["browser"]["origins"].append(OTHER)
    assert browser_sites.sites(config.load()).origins == {APP, OTHER}
    assert "browser" not in core.config_view(CHIEF)
    assert config.from_document(cfg.instance_dir / "config.toml", tomllib.loads(config.render(cfg))).browser == cfg.browser
    for bad in (APP + "/", APP + "?", APP + "#", APP + ":443", "https://*.example.org", "http://example.org",
                "https://a:b@example.org", "file:///tmp", "https://EXAMPLE.ORG", IDP, APP + ":0", APP + "\n"):
        with pytest.raises(browser_sites.BrowserError):
            browser_sites.validate_settings({**cfg.browser, "origins": [bad]})
    with pytest.raises(browser_sites.BrowserError):
        browser_sites.validate_settings({**cfg.browser, "declaration": "../browser.toml"})


def test_no_approval_and_reserved_names(instance, codex, inherited):
    cfg, core = instance
    plain = core.open_research_thread(CHIEF, "no browser", idle=True)
    assert "browser" not in plain
    with pytest.raises(HandleError, match="No approved"):
        core.open_research_thread(CHIEF, "no sites", idle=True, browser=True)
    with pytest.raises(HandleError, match="No approved"):
        core.research_thread_browser(CHIEF, plain["thread_id"])
    with pytest.raises(HandleError, match="reserved"):
        core.research_thread_allow(CHIEF, plain["thread_id"], browser_sites.SERVER)
    inherited[browser_sites.SERVER] = {"enabled": False, "command": "secret"}
    with pytest.raises(HandleError, match="reserved"):
        with rt.join(cfg, core.store, plain["thread_id"]):
            pytest.fail("shadowed browser")
    assert not core.store.events(kinds=[research_mcp.CHANGED])


def test_only_requested_threads_and_unchanged_inventory(enabled, codex, capsys):
    cfg, core = enabled
    assert cli.main(["research-thread", "open", "browser", "--browser", "--idle"]) == 0
    first, = core.store.events(kinds=[rt.OPENED])
    other = core.open_research_thread(CHIEF, "no browser", idle=True)["thread_id"]
    second = core.store.events(kinds=[rt.OPENED])[-1]
    roots = [Path(e.payload["checkout"]).parent for e in (first, second)]

    def check(root, enabled):
        cfg = tomllib.loads((root / ".codex/config.toml").read_text())
        assert (browser_sites.SERVER in cfg["mcp_servers"]) == enabled
        if enabled:
            entry = cfg["mcp_servers"][browser_sites.SERVER]
            assert entry["enabled_tools"] == browser_sites.TOOLS
            assert entry["default_tools_approval_mode"] == "approve"
            assert "shape_manipulator.thread_browser" in entry["args"]

    check(roots[0], True)
    check(roots[1], False)
    assert thread_browser._authorized(cfg, roots[0]) and not thread_browser._authorized(cfg, roots[1])
    assert cli.main(["research-thread", "browser", other]) == 0
    assert "next terminal join" in capsys.readouterr().out
    check(roots[1], False)
    core.research_thread_allow(CHIEF, other, "outside")
    with rt.join(cfg, core.store, other) as (command, _):
        assert command[-1] == other
        check(roots[1], True)
    core.research_thread_remove(CHIEF, other, "outside")
    assert thread_browser._authorized(cfg, roots[1])
    assert all(row["browser"] for row in rt.list_threads(core.store, cfg.name))
    core.close_research_thread(CHIEF, other)
    assert not thread_browser._authorized(cfg, roots[1])
    with pytest.raises(HandleError, match="closed"):
        core.research_thread_browser(CHIEF, other)
    core.store.rebuild_index()
    assert cli.main(["verify"]) == 0


@pytest.mark.parametrize("problem", ["tool", "command", "resource"])
def test_preflight_checks_browser_at_open_and_join(enabled, codex, monkeypatch, problem):
    cfg, core = enabled
    thread = core.open_research_thread(CHIEF, "before", idle=True)["thread_id"]
    core.research_thread_browser(CHIEF, thread)
    request = rt.codex_app.AppServer.request

    def extra(self, method, params, **kwargs):
        result = request(self, method, params, **kwargs)
        if method == "config/read" and problem == "command":
            servers = result["config"].get("mcp_servers", {})
            if browser_sites.SERVER in servers:
                servers[browser_sites.SERVER]["command"] = "unexpected-private-path"
        if method == "mcpServerStatus/list" and problem != "command":
            entry = next(item for item in result["data"] if item["name"] == browser_sites.SERVER)
            if problem == "tool":
                entry["tools"]["cookies"] = {}
            else:
                entry["resources"] = ["unexpected-private-path"]
        return result

    monkeypatch.setattr(rt.codex_app.AppServer, "request", extra)
    with pytest.raises(HandleError, match="MCP|tools"):
        core.open_research_thread(CHIEF, "conflict", idle=True, browser=True)
    with pytest.raises(HandleError, match="MCP|tools"):
        with rt.join(cfg, core.store, thread):
            pytest.fail("accepted conflict")
    original, = core.store.events(kinds=[rt.OPENED])
    assert browser_sites.SERVER not in (Path(original.payload["checkout"]).parent / ".codex/config.toml").read_text()


def test_profile_permissions_and_legacy_join(enabled, codex, monkeypatch, tmp_path):
    cfg, core = enabled
    original = research_permissions.filesystem

    def old(home, root):
        return {p: v for p, v in original(home, root).items() if not research_permissions.browser_path(p)}

    with monkeypatch.context() as patch:
        patch.setattr(research_permissions, "filesystem", old)
        thread = core.open_research_thread(CHIEF, "older", idle=True)["thread_id"]
    opened, = core.store.events(kinds=[rt.OPENED])
    root = Path(opened.payload["checkout"]).parent
    profile = cfg.instance_dir / browser_sites.PROFILE
    state = {"cookies": [{"domain": "app.example.org", "value": "test-only"},
                         {"domain": "login.example.org", "value": "idp-only"}],
             "origins": [{"origin": APP}, {"origin": IDP}]}
    access = browser_sites.sites(cfg)
    browser_session.save_profile(cfg.instance_dir, state, access)
    assert "idp-only" not in profile.read_text() and "test-only" in profile.read_text()
    assert profile.stat().st_mode & 0o777 == 0o600
    with rt.join(cfg, core.store, thread):
        saved = tomllib.loads((root / ".codex/config.toml").read_text())
        rules = saved["permissions"][rt.PROFILE]["filesystem"]
        assert rules[str(profile)] == rules[str(cfg.instance_dir / browser_sites.RUNTIME)] == "deny"
    alias = tmp_path / "bypass"
    alias.hardlink_to(profile)
    with pytest.raises(HandleError, match="Linked"):
        with rt.join(cfg, core.store, thread):
            pytest.fail("linked cookie readable")
    with pytest.raises(browser_sites.BrowserError):
        browser_session.profile(cfg.instance_dir, access)
    alias.unlink()
    profile.chmod(0o644)
    with pytest.raises(browser_sites.BrowserError):
        browser_session.profile(cfg.instance_dir, access)
    core.close_research_thread(CHIEF, thread)
    assert profile.exists() and "test-only" not in str(core.store.events())


def test_screenshots_never_follow_links(tmp_path, monkeypatch):
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    link = tmp_path / "linked"
    link.symlink_to(scratch)
    fake = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode()
    with pytest.raises(OSError):
        browser_session.screenshot(link, fake)
    monkeypatch.setattr(browser_session.secrets, "token_hex", lambda n: "attack")
    (scratch / "app-attack.png").symlink_to(tmp_path / "outside")
    with pytest.raises(FileExistsError):
        browser_session.screenshot(scratch, fake)
    assert not (tmp_path / "outside").exists()


def test_failed_confinement_probe_withholds_profile(enabled, monkeypatch):
    cfg, _ = enabled
    access = browser_sites.sites(cfg)
    state = {"cookies": [{"domain": "app.example.org", "value": "private-cookie"}], "origins": []}
    browser_session.save_profile(cfg.instance_dir, state, access)
    sent = []

    async def process(*argv, **kwargs):
        assert "private-cookie" not in str((argv, kwargs))

    async def exchange(self, request):
        sent.append(request)
        raise BrokenPipeError("private diagnostic")

    async def stop(self):
        pass

    async def launch():
        async with browser_session.launch(cfg.instance_dir, access):
            pytest.fail("launched without verifying network restrictions")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", process)
    monkeypatch.setattr(browser_session.Session, "exchange", exchange)
    monkeypatch.setattr(browser_session.Session, "stop", stop)
    with pytest.raises(browser_sites.BrowserError) as failure:
        asyncio.run(launch())
    assert str(failure.value) == browser_session.PROBE_FAILED
    assert len(sent) == 1 and set(sent[0]) == {"probe"}
    assert not list((cfg.instance_dir / browser_sites.RUNTIME).iterdir())


def test_expired_login_and_failure_redaction(enabled, codex, monkeypatch):
    cfg, core = enabled
    core.open_research_thread(CHIEF, "check", idle=True, browser=True)
    opened, = core.store.events(kinds=[rt.OPENED])
    browser = thread_browser.Browser(Path(opened.payload["checkout"]).parent)

    class Session:
        async def exchange(self, req):
            if req["action"] == "navigate":
                return {"blocked": [IDP], "error": "Could not load"}
            raise ValueError("private login cookie")

    @asynccontextmanager
    async def mock_session(home, sites):
        yield Session()

    monkeypatch.setattr(browser_session, "launch", mock_session)
    result = asyncio.run(browser.call("navigate"))
    assert "sm -i scratch research-thread sign-in" in result["error"]
    assert browser.session is None
    result = asyncio.run(browser.call("read_page"))
    assert "private" not in str(result) and "error" in result


@CODEX
def test_actual_codex_unattended_tool_inventory(enabled, provider, tool_calls):
    cfg, core = enabled
    requests, _, release = provider
    # A malformed profile fails before the browser starts. Getting this result
    # at the provider proves a tool invocation without a joined terminal.
    profile = cfg.instance_dir / browser_sites.PROFILE
    profile.write_text("private-invalid-credential")
    profile.chmod(0o600)
    tool_calls[1] = "mcp__sm_browser.navigate", {}
    release.set()
    result = core.open_research_thread(CHIEF, "browser", "Open the app", browser=True)
    wait_for(lambda: core.store.events(kinds=[rt.FINISHED]), seconds=20)
    assert "Invalid private browser profile" in str(requests[-1])
    assert "private-invalid-credential" not in str((requests, core.store.events()))
    with rt.join(cfg, core.store, result["thread_id"]):
        pass


@CODEX
def test_codex_gets_browser_only_after_rejoin(enabled, provider, tool_calls):
    import time

    cfg, core = enabled
    requests, progress, release = provider
    progress.set()
    release.set()
    result = core.open_research_thread(CHIEF, "Inspect later", "Remember test conversation 842")
    wait_for(lambda: core.store.events(kinds=[rt.FINISHED]))
    assert "mcp__sm_browser" not in str(requests)
    profile = cfg.instance_dir / browser_sites.PROFILE
    profile.write_text("invalid-sign-in")
    core.research_thread_browser(CHIEF, result["thread_id"])
    tool_calls[len(requests) + 1] = "mcp__sm_browser.navigate", {}
    with terminal(result["join_command"]) as (expect, send):
        expect(b"Findings789")
        send(b"InspectNow")
        time.sleep(.3)
        send(b"\r")
        wait_for(lambda: "Invalid private browser profile" in str(requests[-1]))
    assert "test conversation 842" in str(requests[-1])
    assert "invalid-sign-in" not in str(requests)


def test_concurrent_browsers_close_independently(enabled, codex, monkeypatch):
    cfg, core = enabled
    for name in ("one", "two"):
        core.open_research_thread(CHIEF, name, idle=True, browser=True)
    opened = core.store.events(kinds=[rt.OPENED])
    browsers = [thread_browser.Browser(Path(event.payload["checkout"]).parent) for event in opened]
    live = set()

    class Session:
        async def exchange(self, request):
            return {"page": "signed in"}

    @asynccontextmanager
    async def session(home, access):
        window = Session()
        live.add(window)
        try:
            yield window
        finally:
            live.remove(window)

    monkeypatch.setattr(browser_session, "launch", session)

    async def exercise():
        watchers = [asyncio.create_task(browser.watch()) for browser in browsers]
        try:
            for browser in browsers:
                assert await browser.call("navigate") == {"page": "signed in"}
            assert len(live) == 2
            await asyncio.to_thread(core.close_research_thread, CHIEF, opened[0].subject)
            assert live == {browsers[1].session}
            assert "error" in await browsers[0].call("navigate")
            assert await browsers[1].call("read_page") == {"page": "signed in"}
            await asyncio.to_thread(core.close_research_thread, CHIEF, opened[1].subject)
            assert not live
        finally:
            for task in watchers:
                task.cancel()
            await asyncio.gather(*watchers, return_exceptions=True)

    asyncio.run(exercise())
