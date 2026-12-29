"""A project repo, two local HTTP origins and the real sm MCP transports."""

import http.client
import json
import shutil
import subprocess
import threading
import time
import tomllib
from contextlib import closing, contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from shape_manipulator import adapters, agents, cli, config, diagnostic_http, diagnostics, research, research_threads as rt
from shape_manipulator.core import Caller, HandleError

from test_mcp_server import call, payload, serving
from test_research_threads import codex, inherited, instance

CHIEF = Caller.for_role("chief")
TOOLS = {"diagnostic_list", "diagnostic_call"}
TOKEN = "private.test-token-999"
DATA = '{"visits": 1842, "note": "private evidence"}'
PARAMS = {"days": "7&admin=true#? +雪"}
ARGS = {"endpoint": "activity", "params": PARAMS}


@contextmanager
def site():
    received = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            received.append((self.command, self.path, self.headers))
            path = urlsplit(self.path).path
            body = DATA.encode()
            if path == "/redirect":
                self.send_response(302)
                self.send_header("Location", self.server.destination + "/" + TOKEN)
            elif path == "/failure":
                self.send_response(403, TOKEN)
                body = TOKEN.encode()
            else:
                self.send_response(200)
            self.send_header("X-Private", TOKEN)
            if path == "/echo":
                body = self.headers["Authorization"].encode()
            if path == "/large":
                body = b"x" * 65536 + TOKEN.encode()
            if path == "/compressed":
                self.send_header("Content-Encoding", "gzip")
            if path == "/malformed":
                body = b"\xff" + TOKEN.encode()
            if path == "/headers":
                self.send_header("Content-Length", "99999999")
            self.end_headers()
            with suppress(OSError):
                if path == "/slow":
                    for _ in range(100):
                        self.wfile.write(b"x")
                        time.sleep(.05)
                self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.url = f"http://127.0.0.1:{server.server_port}"
        server.received = received
        thread = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def publish(cfg, contents):
    local = Path(cfg.project["repo_path"])
    repo = local.parent / "repo"
    path = repo / "endpoints.toml"
    path.unlink(missing_ok=True)
    if contents is None:
        path.symlink_to("source.txt")
    else:
        path.write_text(contents)
    subprocess.run(["git", "add", "endpoints.toml"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                    "commit", "-qm", "declare"], cwd=repo, check=True)
    subprocess.run(["git", "fetch", "-q", "origin"], cwd=local, check=True)


def declaration(url):
    return f"""
[activity]
purpose = "Count visits"
when = "Check adoption"
url = "{url}"
credential = "stats"
params = {{days = "Window in days"}}
"""


def approve(cfg, origins):
    with config.edit_config(cfg.instance_dir / "config.toml") as doc:
        if origins is None:
            del doc["diagnostics"]
        else:
            doc["diagnostics"] = {"declaration": "endpoints.toml", "origins": origins}
    return config.load()


@pytest.fixture
def app(instance):
    cfg, core = instance
    with site() as origin, site() as other:
        origin.destination = other.url.replace("127.0.0.1", "localhost")
        publish(cfg, declaration(origin.url + "/visits") + f"""
[health]
purpose = "Check health"
when = "Before a release"
url = "{origin.url}/health"
""")
        cfg = approve(cfg, {origin.url: ["stats"]})
        token_file = cfg.instance_dir / diagnostics.TOKEN_FILE
        token_file.touch(mode=0o600)
        token_file.write_text(f'stats = "{TOKEN}"')
        yield cfg, core, origin, other


def check_mcp(cfg, bearer, origin):
    listing = payload(call(cfg, bearer, "diagnostic_list"))
    if bearer == "chief":
        assert listing["total"] == 2
        listing = listing["diagnostics"]
    assert listing[0] == {"endpoint": "activity", "purpose": "Count visits", "when": "Check adoption",
                          "url": origin.url + "/visits", "credential": "stats", "params": {"days": "Window in days"}}
    result = payload(call(cfg, bearer, "diagnostic_call", ARGS))
    assert result == {"endpoint": "activity", "status": 200, "body": DATA}
    assert TOKEN not in str((listing, result))


def test_chief_and_investigator(app, monkeypatch, caplog):
    cfg, core, origin, other = app
    launch = cli.chief_launch_config(cfg, cfg.instance_dir)
    defs = json.loads(launch.flags["agents"])
    path = cfg.instance_dir / diagnostics.TOKEN_FILE
    fs = launch.settings["sandbox"]["filesystem"]
    assert all(str(path) in fs[k] for k in ("denyRead", "denyWrite"))
    assert str(path.parent.parent / "*" / path.name) in fs["denyRead"]
    assert TOKEN not in str((launch, core.config_view(CHIEF), config.render(cfg)))
    assert agents.prompt("diagnostics.md") in launch.prompt
    assert agents.prompt("diagnostics.md") in defs["investigator"]["prompt"]
    before = core.store.max_seq()
    with serving(cfg, core):
        assert TOOLS <= {t.name for t in call(cfg, "chief", "__list__").tools}
        assert TOOLS.isdisjoint(t.name for t in call(cfg, "shaper", "__list__").tools)
        assert call(cfg, "shaper", "diagnostic_call", ARGS).is_error
        # The native investigator shares the chief's HTTP token.
        for role in ("chief", "investigator"):
            assert {"mcp__sm__" + name for name in TOOLS} <= set(defs[role]["tools"])
            check_mcp(cfg, "chief", origin)
        assert len(origin.received) == 2
        for method, target, headers in origin.received:
            assert method == "GET" and urlsplit(target).path == "/visits"
            assert parse_qs(urlsplit(target).query) == {k: [v] for k, v in PARAMS.items()}
            assert headers["Authorization"] == "Bearer " + TOKEN and TOKEN not in target
        monkeypatch.setenv("HTTP_PROXY", other.url)
        monkeypatch.setenv("NO_PROXY", "")
        assert core.diagnostic_call(CHIEF, "health")["body"] == DATA
        assert not origin.received[-1][2].get("Authorization") and not other.received
    assert TOKEN not in caplog.text and DATA not in caplog.text
    assert before == core.store.max_seq()


@pytest.mark.parametrize("agent", ["codex", "claude"])
def test_background_assignment(app, research_binaries, agent, monkeypatch, capsys):
    cfg, core, origin, _ = app
    worker = adapters.ADAPTERS[agent]
    monkeypatch.setattr(worker, "preflight", lambda *args: None)

    def execute(cfg, plan, **kwargs):
        if agent == "codex":
            server = plan.mcp_servers["sm_research"]
            token = server["http_headers"]["Authorization"].removeprefix("Bearer ")
            names = set(server["enabled_tools"])
            guidance = plan.app_server_config["developerInstructions"]
        else:
            token = plan.mcp_servers["sm"]["headers"]["Authorization"].removeprefix("Bearer ")
            definition = json.loads(plan.argv[plan.argv.index("--agents") + 1])["investigator"]
            names = {t.removeprefix("mcp__sm__") for t in definition["tools"] if t.startswith("mcp__sm__")}
            guidance = definition["prompt"]
        assert agents.prompt("diagnostics.md") in guidance
        assert TOKEN not in str((plan, plan.mcp_servers))
        assert TOOLS <= names == {t.name for t in call(cfg, token, "__list__").tools}
        check_mcp(cfg, token, origin)
        report = dict(id=plan.subject, findings="Activity observed", sources=["activity"], open_points=[], wiki_worthy=[])
        assert payload(call(cfg, token, "research_report", report))["recorded"]
        assert names == {t.name for t in call(cfg, token, "__list__").tools}
        return agents.RunResult(plan.run_id, 0, "", 1)

    monkeypatch.setattr(worker, "execute", execute)
    with serving(cfg, core):
        core.research_ask(CHIEF, "How many visits?", agent=agent)
        assert cli.main(["tick", "research"]) == 0
    assert len(origin.received) == 1 and core.store.verify() == []
    evidence = str((capsys.readouterr(), core.store.events()))
    assert TOKEN not in evidence and "private evidence" not in evidence


@pytest.mark.skipif(not shutil.which("codex"), reason="requires installed Codex")
def test_live_thread_after_resume(app, codex_config):
    cfg, core, origin, _ = app
    codex_config.parent.mkdir()
    codex_config.write_text("""
model_provider = "fixture"
[model_providers.fixture]
name = "fixture"
base_url = "http://127.0.0.1:1/v1"
wire_api = "responses"
""")
    thread = core.open_research_thread(CHIEF, "Data", idle=True)["thread_id"]
    opened, = core.store.events(kinds=[rt.OPENED])
    root = Path(opened.payload["checkout"]).parent
    policy = tomllib.loads((root / ".codex/config.toml").read_text())
    profile = policy["permissions"][rt.PROFILE]
    assert not profile["network"]["enabled"]
    assert profile["filesystem"][str(cfg.instance_dir / diagnostics.TOKEN_FILE)] == "deny"
    assert TOOLS <= set(opened.payload["read_tools"])
    assert TOKEN not in str((policy, rt.read_connection(root / rt.CONNECTION)))
    with rt.join(cfg, core.store, thread):
        pass
    with closing(rt.codex_app.AppServer(rt.APP_SERVER, cwd=codex_config.parent, env={})) as server:
        server.initialize(experimental=True)
        server.request("thread/resume", {"threadId": thread})
        with serving(cfg, core):
            for tool, args, expected in [("diagnostic_list", {}, "Check adoption"), ("diagnostic_call", ARGS, "1842")]:
                result = server.request("mcpServer/tool/call", {
                    "threadId": thread, "server": rt.READ_SERVER, "tool": tool, "arguments": args})
                assert expected in str(result) and TOKEN not in str(result)
    assert len(origin.received) == 1
    core.close_research_thread(CHIEF, thread)
    assert "private evidence" not in str(core.store.events()) and TOKEN not in str(core.store.events())


def test_opt_in_does_not_expand_an_existing_grant(instance, codex):
    cfg, core = instance
    thread = core.open_research_thread(CHIEF, "Before", idle=True)["thread_id"]
    opened, = core.store.events(kinds=[rt.OPENED])
    root = Path(opened.payload["checkout"]).parent
    token = rt.read_connection(root / rt.CONNECTION)["token"]
    assert TOOLS.isdisjoint(opened.payload["read_tools"])
    initial = cli.chief_launch_config(cfg, cfg.instance_dir)
    assert agents.prompt("diagnostics.md") not in initial.prompt
    bearer = research.TOKEN_PREFIX + "older"
    core.store.append("research_asked", actor="human:chief", subject="q-1", payload={"question": "Earlier"})
    core.store.append("research_started", actor="sm:research", subject="q-1", payload={
        "token_hash": research.token_hash(bearer), "run_id": "old", "expires_at": time.time() + 60})
    with serving(cfg, core):
        assert TOOLS.isdisjoint(t.name for t in call(cfg, "chief", "__list__").tools)
        assert "No diagnostics" in call(cfg, "chief", "diagnostic_list").content[0].text
        cfg = approve(cfg, {"https://example.org": []})
        assert cli.chief_launch_config(cfg, cfg.instance_dir).fingerprint != initial.fingerprint
        assert TOOLS <= {t.name for t in call(cfg, "chief", "__list__").tools}
        with rt.join(cfg, core.store, thread):
            for key in (token, bearer):
                assert TOOLS.isdisjoint(t.name for t in call(cfg, key, "__list__").tools)
                result = call(cfg, key, "diagnostic_call", ARGS)
                assert result.is_error and "grant" in result.content[0].text
        core.close_research_thread(CHIEF, thread)
    assert not root.exists()


def test_change_of_origin_requires_new_approval_and_binding(app, codex):
    cfg, core, origin, other = app
    # A local edit never controls the destination.
    (Path(cfg.project["repo_path"]) / "endpoints.toml").write_text(declaration(other.url))
    thread = core.open_research_thread(CHIEF, "After", idle=True)["thread_id"]
    opened, = core.store.events(kinds=[rt.OPENED])
    root = Path(opened.payload["checkout"]).parent
    key = rt.read_connection(root / rt.CONNECTION)["token"]
    assert agents.prompt("diagnostics.md") in next(p["items"][0]["content"][0]["text"]
                                                  for m, p in codex if m == "thread/inject_items")
    with serving(cfg, core):
        check_mcp(cfg, key, origin)
        assert len(origin.received) == 1 and not other.received
        publish(cfg, declaration(other.url + "/visits"))
        assert "not approved" in payload(call(cfg, key, "diagnostic_list"))[0]["refusal"]
        assert "host" in call(cfg, key, "diagnostic_call", ARGS).content[0].text
        approve(cfg, {origin.url: ["stats"], other.url: []})
        assert "credential" in call(cfg, key, "diagnostic_call", ARGS).content[0].text
        assert not other.received
        approve(cfg, {origin.url: [], other.url: ["stats"]})
        check_mcp(cfg, key, other)
        assert len(other.received) == 1 and other.received[0][2]["Authorization"] == "Bearer " + TOKEN
        disabled = approve(cfg, None)
        assert "No diagnostics" in call(cfg, key, "diagnostic_call", ARGS).content[0].text
        assert len(other.received) == 1
        with rt.join(disabled, core.store, thread):
            pass  # Keep the stdio inventory fixed even after revocation.
        core.close_research_thread(CHIEF, thread)


@pytest.mark.parametrize("path, message", [
    ("redirect", "redirect refused"), ("failure", "HTTP 403"), ("echo", "withheld"),
    ("large", "64 KiB"), ("headers", "64 KiB"), ("slow", "timed out"),
    ("compressed", "compressed"), ("malformed", "UTF-8"),
])
def test_http_refusals(app, path, message, monkeypatch, caplog):
    cfg, core, origin, other = app
    publish(cfg, declaration(f"{origin.url}/{path}"))
    approve(cfg, {origin.url: ["stats"], other.url: []})
    if path == "slow":
        monkeypatch.setattr(diagnostics, "TIMEOUT", .5)
    with serving(cfg, core):
        start = time.monotonic()
        response = call(cfg, "chief", "diagnostic_call", ARGS)
        assert time.monotonic() - start < 4
    assert response.is_error and message in response.content[0].text
    assert len(origin.received) == 1 and not other.received
    assert TOKEN not in str((response, caplog.text)) and not core.store.events()


def test_only_declared_get_parameters_and_no_transport_options(app, monkeypatch, capsys):
    cfg, core, origin, _ = app
    with serving(cfg, core):
        assert call(cfg, "chief", "diagnostic_list", {"url": "https://example.org"}).is_error
        for args, reason in [({"endpoint": "unknown"}, "Undeclared diagnostic name"),
                             ({"endpoint": "activity", "params": {"url": "secret"}}, "Undeclared diagnostic parameter")]:
            result = call(cfg, "chief", "diagnostic_call", args)
            assert result.is_error and reason in result.content[0].text
        for extra in ({"method": "POST"}, {"headers": {"Authorization": "other"}}, {"url": "https://example.org"}):
            assert call(cfg, "chief", "diagnostic_call", {**ARGS, **extra}).is_error
    assert not origin.received
    run = subprocess.run

    def check_command(argv, **kwargs):
        assert TOKEN not in str((argv, kwargs.get("env")))
        return run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", check_command)
    assert cli.main(["call", "diagnostic_call", "endpoint=activity", 'params={"days":"5"}']) == 0
    output = capsys.readouterr()
    assert "1842" in output.out and TOKEN not in str(output)
    history = (cfg.instance_dir / "commands.jsonl").read_text()
    assert TOKEN not in history and "1842" not in history and not core.store.events()


@pytest.mark.parametrize("bad", ["missing", "symlink", "hardlink", "mode", "invalid", "header"])
def test_private_token_file(app, bad):
    cfg, core, origin, _ = app
    path = cfg.instance_dir / diagnostics.TOKEN_FILE
    if bad == "missing":
        path.unlink()
    if bad == "symlink":
        path.symlink_to(path.rename(path.with_suffix(".other")))
    if bad == "hardlink":
        path.with_suffix(".link").hardlink_to(path)
    if bad == "mode":
        path.chmod(0o644)
    if bad == "invalid":
        path.write_text(f'stats = "{TOKEN}')
    if bad == "header":
        path.write_text(f'stats = "{TOKEN}\\r\\nOther: value"')
    with pytest.raises(HandleError, match="private") as failure:
        core.diagnostic_call(CHIEF, "activity")
    assert TOKEN not in str(failure.value) and not origin.received


@pytest.mark.parametrize("authority, host, port", [
    ("[::1]", "::1", 80), ("[::1]:8080", "::1", 8080), ("127.0.0.1:9090", "127.0.0.1", 9090),
])
def test_loopback_target(monkeypatch, authority, host, port):
    def check(client):
        assert (client.host, client.port) == (host, port)
        raise ConnectionRefusedError

    monkeypatch.setattr(http.client.HTTPConnection, "connect", check)
    with pytest.raises(ConnectionRefusedError):
        diagnostic_http.fetch(f"http://{authority}/report", "", None)


def test_validation_and_git_boundary(app):
    cfg, core, origin, _ = app
    for url in ["http://example.org", "https://name@example.org", "https://example.org:99999",
                "https://example.org/#fragment", "https://example.org/?extra=yes", "file:///etc/passwd",
                "https://example.org\\@evil.org", "https://example.org\r\nX: value", "https://*.example.org"]:
        with pytest.raises(ValueError):
            diagnostics.validate_settings({"declaration": "file", "origins": {url: []}})
    for path in ["/x", "..", "x/../file", ""]:
        with pytest.raises(ValueError):
            diagnostics.validate_settings({"declaration": path, "origins": {origin.url: []}})
    with pytest.raises(ValueError, match="distinct"):
        diagnostics.validate_settings({"declaration": "file", "origins": {origin.url: ["a"], "https://x": ["a"]}})
    assert config.from_document(cfg.instance_dir / "config.toml", tomllib.loads(config.render(cfg))).diagnostics == cfg.diagnostics
    for bad in [None, "x" * 65537, "[oops", "", declaration(origin.url) + 'method = "POST"',
                declaration(origin.url) + 'headers = {Extra = "1"}', declaration(origin.url + "?bypass=1"),
                declaration(origin.url + "@example.org"), declaration("http://127.0.0.1.evil.example")]:
        publish(cfg, bad)
        with pytest.raises(HandleError):
            core.diagnostic_call(CHIEF, "activity")
    assert not origin.received


def test_private_origin_and_per_endpoint_path_refusals(app):
    cfg, core, origin, other = app
    cfg = approve(cfg, {other.url: ["separate"], origin.url: ["stats"]})
    missing = declaration("/first").replace("[activity]", "[missing]").replace('credential = "stats"', "")
    unknown = declaration("/second").replace("[activity]", "[unknown]").replace('"stats"', '"other"')
    publish(cfg, missing + unknown + declaration("/visits"))
    with serving(cfg, core):
        listing = payload(call(cfg, "chief", "diagnostic_list"))["diagnostics"]
        assert [item["url"] for item in listing] == ["/first", "/second", "/visits"]
        assert origin.url not in str(listing) and other.url not in str(listing)
        for item, setting in zip(listing[:2], ["credential", "diagnostics.origins"], strict=True):
            assert setting in item["refusal"]
            error = call(cfg, "chief", "diagnostic_call", {"endpoint": item["endpoint"]})
            assert error.is_error and item["refusal"] in error.content[0].text
            assert origin.url not in str(error) and other.url not in str(error)
        assert not origin.received and not other.received
        result = payload(call(cfg, "chief", "diagnostic_call", ARGS))
        assert result == {"endpoint": "activity", "status": 200, "body": DATA}
        assert origin.url not in str(result) and not other.received
    (method, target, headers), = origin.received
    assert method == "GET" and urlsplit(target).path == "/visits"
    assert parse_qs(urlsplit(target).query) == {k: [v] for k, v in PARAMS.items()}
    assert headers["Authorization"] == "Bearer " + TOKEN


def test_ambiguous_paths_never_reach_transport(app, monkeypatch):
    cfg, core, origin, _ = app
    monkeypatch.setattr(diagnostics, "request", lambda *a, **kw: pytest.fail("unexpected request"))
    for path in ["//example.org/visits", "/\\host", "/a b", "/a\tb", "/a?", "/a#", "/" + "a" * 2047]:
        publish(cfg, declaration("/visits").replace('"/visits"', json.dumps(path)))
        with pytest.raises(HandleError) as error:
            core.diagnostic_call(CHIEF, "activity")
        assert origin.url not in str(error.value)
