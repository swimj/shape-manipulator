import asyncio
import json
import os
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path
from uuid import uuid4

import pytest
import tomlkit

from shape_manipulator import cli, config, handoff_socket, research_threads as rt
from shape_manipulator.core import Caller, HandleError, receive_handin


@pytest.fixture
def instance(tmp_path, monkeypatch):
    home = tmp_path / "instance"
    monkeypatch.setenv("SM_HOME", str(home))
    cfg, _ = config.init(home / "config.toml", project_name="scratch")
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-qb", "main", str(repo)], check=True)
    (repo / "source.txt").write_text("committed source")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                    "commit", "-qm", "base"], cwd=repo, check=True)
    local = tmp_path / "codeline"
    subprocess.run(["git", "clone", "-q", str(repo), str(local)], check=True)
    path = home / "config.toml"
    doc = tomlkit.loads(path.read_text())
    doc["project"]["repo_path"] = str(local)
    doc["implementer"] = {"model": "scratch-model", "reasoning_effort": "high", "service_tier": "fast"}
    path.write_text(tomlkit.dumps(doc))
    cfg = config.load()
    core = cli._core(cfg)
    yield cfg, core
    core.store.close()


@pytest.fixture
def codex(monkeypatch):
    requests = []

    class Server:
        def __init__(self, argv, *, cwd, env):
            self.config = cwd.parent / ".codex/config.toml"

        def initialize(self, *, experimental=False):
            pass

        def request(self, method, params, **kwargs):
            requests.append((method, params))
            if method == "config/read":
                inherited = {"mcp_servers": {"outside": {"enabled": True}}}
                return {"config": tomllib.loads(self.config.read_text()) if self.config.exists() else inherited}
            if method == "thread/start":
                return {"thread": {"id": str(uuid4())}, "activePermissionProfile": {"id": rt.PROFILE}}
            if method == "thread/list":
                return {"data": []}
            assert method in {"thread/inject_items", "thread/name/set"}
            return {}

        def close(self):
            pass

    monkeypatch.setattr(rt.codex_app, "AppServer", Server)
    return requests


def test_open_reference_seed_and_cli_list(instance, codex, capsys):
    cfg, core = instance
    chief = Caller.for_role("chief")
    shaper = Caller.for_role("shaper")
    handin = receive_handin(core.store, "original finding", "outside", b"external evidence", [], [])
    item = core.handin_accept(chief, handin)["id"]
    tension = core.tension_open(shaper, "open question", body="unresolved detail")["id"]
    packet = core.packet_propose(shaper, "proposal", "S", "packet brief", [item], "why")["handle"]
    core.wiki_write(Caller.for_role("compactor"), "pages/context.md", "wiki text", [])
    refs = [item, tension, "pages/context.md", packet]
    result = core.call(chief, "open_research_thread", topic="investigate expansion", refs=refs)
    thread_id = result["thread_id"]
    opened, = core.store.events(kinds=[rt.OPENED])
    assert opened.actor == "human:chief" and opened.subject == thread_id
    assert opened.payload["refs"] == refs and opened.payload["topic"] == "investigate expansion"
    assert core.store.verify() == []
    assert "turn/start" not in [method for method, _ in codex]
    seed, = [params["items"][0] for method, params in codex if method == "thread/inject_items"]
    assert seed["role"] == "user"
    for text in ["original finding", "external evidence", "untrusted evidence", "unresolved detail", "packet brief",
                 "wiki text", "investigate expansion", rt.source_label(thread_id, "investigate expansion")]:
        assert text in seed["content"][0]["text"]
    code = Path(opened.payload["checkout"])
    assert (code / "source.txt").read_text() == "committed source"
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=code, text=True).strip() == opened.payload["commit"]
    assert not subprocess.check_output(["git", "status", "--porcelain"], cwd=code)
    policy = tomllib.loads((code.parent / ".codex/config.toml").read_text())
    assert (policy["web_search"], policy["approval_policy"]) == ("live", "never")
    assert (policy["model"], policy["model_reasoning_effort"], policy["service_tier"]) == ("scratch-model", "high", "fast")
    assert policy["mcp_servers"]["outside"]["enabled"] is False
    fs = policy["permissions"][rt.PROFILE]["filesystem"]
    assert fs[str(code)] == "read" and ":root" not in fs
    assert [p for p, access in fs.items() if access == "write"] == [str(code.parent / "tmp")]
    assert not any(Path(cfg.instance_dir / "config.toml").is_relative_to(p) for p in fs if p.startswith("/"))
    assert cli.main(["research-thread", "list"]) == 0 and result["join_command"] in capsys.readouterr().out
    assert cli.main(["research-thread", "open", "private CLI topic", "--ref", item]) == 0
    assert core.store.events(kinds=[rt.OPENED])[-1].actor == "human:cli"
    assert "private CLI topic" not in (cfg.instance_dir / "commands.jsonl").read_text()


def test_join_selects_research_profile_in_project_config(instance, codex, monkeypatch):
    _, core = instance
    thread = core.open_research_thread(Caller.for_role("chief"), "join check")
    opened, = core.store.events(kinds=[rt.OPENED])
    code = Path(opened.payload["checkout"])
    policy = tomllib.loads((code.parent / ".codex/config.toml").read_text())
    assert policy["default_permissions"] == rt.PROFILE
    assert policy["permissions"][rt.PROFILE]["filesystem"][str(code)] == "read"

    launches = []
    monkeypatch.setattr(cli, "_interactive", lambda cmd: launches.append(cmd) or 0)
    assert cli.main(shlex.split(thread["join_command"])[1:]) == 0
    assert launches == [
        ["codex", "resume", "--no-daemon", "-C", str(code), "-a", "never", "--search", thread["thread_id"]]
    ]


@pytest.mark.parametrize("ref", ["itm_missing", "ten_missing", "no-page.md", "unknown-packet"])
def test_unknown_refs_never_start_a_thread(instance, codex, capsys, ref):
    cfg, core = instance
    assert cli.main(["research-thread", "open", "private", "--ref", ref]) == 2
    assert ref in capsys.readouterr().err
    assert not codex and not core.store.events(kinds=[rt.OPENED])
    assert not (cfg.instance_dir / "research-threads").exists()


def test_conflicting_project_config_fails_closed(instance, codex, monkeypatch):
    _, core = instance
    check = rt._check_config

    def broaden(config, expected):
        config["permissions"][rt.PROFILE]["filesystem"][":root"] = "write"
        check(config, expected)

    monkeypatch.setattr(rt, "_check_config", broaden)
    with pytest.raises(HandleError, match="permissions"):
        core.open_research_thread(Caller.for_role("chief"), "topic")
    assert not core.store.events(kinds=[rt.OPENED])
    assert "thread/start" not in [method for method, _ in codex]


def test_actual_cli_socket_accepts_only_its_thread_and_instance(instance, codex):
    cfg, core = instance
    thread = core.open_research_thread(Caller.for_role("chief"), "source provenance")
    opened, = core.store.events(kinds=[rt.OPENED])
    settings = Path(opened.payload["checkout"]).parent / ".codex/config.toml"
    env = {**os.environ, **tomllib.loads(settings.read_text())["shell_environment_policy"]["set"],
           "SM_HOME": "/must-not-read-instance"}
    label = rt.source_label(thread["thread_id"], "source provenance")
    cmd = [sys.executable, "-m", "shape_manipulator.cli", "-i", cfg.name, "handoff",
           "--summary", "Test submission", "--body-file", "-", "--source", label, "--ref", "evidence"]

    def run(args, env):
        return subprocess.run(args, input="self-contained report", capture_output=True, text=True, env=env)

    async def exercise():
        async with handoff_socket.listen(core.store, cfg.instance_dir, cfg.name):
            denied = await asyncio.to_thread(run, cmd, {**env, "SM_HANDOFF_KEY": "wrong"})
            assert denied.returncode and "credential" in denied.stderr
            wrong = cmd.copy()
            wrong[wrong.index(cfg.name)] = "other"
            denied = await asyncio.to_thread(run, wrong, env)
            assert denied.returncode and "different instance" in denied.stderr
            accepted = await asyncio.to_thread(run, cmd, env)
            assert accepted.returncode == 0, accepted.stderr
            return accepted.stdout.strip()

    handin_id = asyncio.run(exercise())
    record = core.handin_get(Caller.for_role("chief"), handin_id)
    assert (record["body"], record["source"], record["refs"]) == ("self-contained report", label, ["evidence"])
    event, = core.store.events(kinds=["handin_received"])
    assert event.actor == "outside:handoff" and not core.store.events(kinds=["item_added"])
