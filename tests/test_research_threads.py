import asyncio
import json
import os
import shlex
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from uuid import uuid4

import pytest
import tomlkit

from shape_manipulator import cli, command_log, config, handin_files, handoff_socket, research_threads as rt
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

        def initialize(self, *, experimental=False, timeout=None):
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
            assert method in {"thread/inject_items", "thread/name/set", "thread/archive"}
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
    assert [event.subject for event in core.store.events(kinds=["handin_received"])] == [handin]
    guidance = seed["content"][0]["text"]
    gate = guidance.index("Only when Justin asks for a hand-in")
    assert gate < guidance.index("wiki-worthy facts") < guidance.index("handoff --source")
    for text in ["original finding", "external evidence", "untrusted evidence", "unresolved detail", "packet brief",
                 '--attach "$TMPDIR/notes.md"', "deletes $TMPDIR", "No live sm reads",
                 "findings, sources, open points", "suggest a page",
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


def test_join_selects_research_profile_and_prevents_close(instance, codex, monkeypatch):
    _, core = instance
    thread = core.open_research_thread(Caller.for_role("chief"), "join check")
    opened, = core.store.events(kinds=[rt.OPENED])
    code = Path(opened.payload["checkout"])
    policy = tomllib.loads((code.parent / ".codex/config.toml").read_text())
    assert policy["default_permissions"] == rt.PROFILE
    assert policy["permissions"][rt.PROFILE]["filesystem"][str(code)] == "read"

    launches = []
    def interactive(cmd, *, pass_fds):
        lock_fd, = pass_fds
        os.fstat(lock_fd)
        with pytest.raises(HandleError, match="Exit any terminal join"):
            core.close_research_thread(Caller.for_role("chief"), thread["thread_id"])
        assert code.exists() and not core.store.events(kinds=[rt.CLOSED])
        launches.append(cmd)
        return 0

    monkeypatch.setattr(cli, "_interactive", interactive)
    assert cli.main(shlex.split(thread["join_command"])[1:]) == 0
    assert launches == [
        ["codex", "resume", "--no-daemon", "-C", str(code), "-a", "never", "--search", thread["thread_id"]]
    ]
    core.close_research_thread(Caller.for_role("chief"), thread["thread_id"])
    assert not code.parent.exists()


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


def test_actual_cli_socket_accepts_only_its_open_thread_and_instance(instance, codex, capsys):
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
            assert cli.main(["research-thread", "close", thread["thread_id"]]) == 0
            denied = await asyncio.to_thread(run, cmd, env)
            assert denied.returncode and "is closed" in denied.stderr
            return accepted.stdout.strip()

    handin_id = asyncio.run(exercise())
    record = core.handin_get(Caller.for_role("chief"), handin_id)
    assert (record["body"], record["source"], record["refs"]) == ("self-contained report", label, ["evidence"])
    event, = core.store.events(kinds=["handin_received"])
    assert event.actor == "outside:handoff" and not core.store.events(kinds=["item_added"])
    closed, = core.store.events(kinds=[rt.CLOSED])
    assert (closed.actor, closed.subject) == ("human:cli", thread["thread_id"])
    assert not settings.parent.parent.exists()
    assert cli.main(["research-thread", "close", thread["thread_id"]]) == 0
    assert core.store.events(kinds=[rt.CLOSED]) == [closed]
    assert [params for method, params in codex if method == "thread/archive"] == [{"threadId": thread["thread_id"]}]
    assert core.store.verify() == []
    core.store.rebuild_index()
    capsys.readouterr()
    assert cli.main(["research-thread", "list"]) == 0
    assert capsys.readouterr().out.splitlines() == [f"closed  source provenance  {thread['thread_id']}"]
    assert cli.main(["research-thread", "join", thread["thread_id"]]) == 2
    assert "is closed" in capsys.readouterr().err


@pytest.fixture
def research_handoff(instance, codex, monkeypatch):
    cfg, core = instance
    core.open_research_thread(Caller.for_role("chief"), "measurements")
    opened, = core.store.events(kinds=[rt.OPENED])
    settings = Path(opened.payload["checkout"]).parent / ".codex/config.toml"
    env = tomllib.loads(settings.read_text())["shell_environment_policy"]["set"]
    for key in ("SM_HANDOFF_KEY", "SM_HANDOFF_SOCKET", "SM_INSTANCE"):
        monkeypatch.setenv(key, env[key])
    header = {"project": cfg.name, "key": env["SM_HANDOFF_KEY"], "summary": "Results", "body": "See files",
              "source": rt.source_label(opened.subject, "measurements"), "refs": [], "labels": []}
    return opened.subject, Path(env["TMPDIR"]), header


def test_research_documents_survive_close(instance, research_handoff):
    cfg, core = instance
    thread, scratch, header = research_handoff
    home = cfg.instance_dir
    chief = Caller.for_role("chief")
    notes, data = b"private findings\n", b'{"samples":[1,2]}'
    (scratch / "brief").write_text(header["body"])
    (scratch / "notes.md").write_bytes(notes)
    (scratch / "data.json").write_bytes(data)
    cmd = [sys.executable, "-m", "shape_manipulator.cli", "handoff", "--summary", header["summary"],
           "--source", header["source"], "--body-file", "brief", "--attach", "notes.md", "--attach", "data.json"]

    async def exercise():
        async with handoff_socket.listen(core.store, home, cfg.name):
            result = await asyncio.to_thread(subprocess.run, cmd, cwd=scratch, capture_output=True, text=True,
                                             env={**os.environ, "SM_HOME": "/must-not-read-instance"})
            assert result.returncode == 0, result.stderr
            return result.stdout.strip()

    receipt = asyncio.run(exercise())
    core.close_research_thread(chief, thread)
    assert not scratch.parent.exists()
    metadata = [{"name": "notes.md", "size": len(notes), "type": "text/markdown"},
                {"name": "data.json", "size": len(data), "type": "application/json"}]
    event, = core.store.events(kinds=["handin_received"])
    assert event.subject == receipt and event.actor == "outside:handoff"
    assert event.payload == {k: header[k] for k in ("summary", "body", "source", "refs", "labels")} | {
        "attachments": metadata}
    assert command_log.recent(home, "handoff", 1)[0]["args"]["attach"] == command_log.REDACTED
    history = (home / "commands.jsonl").read_text()
    assert all(text not in history for text in ("notes.md", "private findings", "samples", header["key"]))
    assert core.store.verify() == []
    core.store.rebuild_index()
    paths = [home / "handins" / receipt / name for name in ("1.md", "2.json")]
    files = core.handin_get(chief, receipt)["attachments"]
    assert files == [dict(m, path=str(p), removed=False) for m, p in zip(metadata, paths)]
    assert [p.read_bytes() for p in paths] == [notes, data]


def test_research_upload_at_limits(instance, research_handoff):
    cfg, core = instance
    _, scratch, header = research_handoff
    large, tail, empty = [scratch / name for name in ("large", "tail", "empty")]
    large.write_bytes(b"\x00\xff" * (handin_files.MAX_FILE_BYTES // 2))
    tail.write_bytes(b"\n" * (handin_files.MAX_TOTAL_BYTES - 3 * handin_files.MAX_FILE_BYTES))
    empty.touch()
    paths = [large] * 3 + [tail] + [empty] * (handin_files.MAX_FILES - 4)

    async def exercise():
        async with handoff_socket.listen(core.store, cfg.instance_dir, cfg.name):
            return await asyncio.to_thread(handoff_socket.submit, os.environ["SM_HANDOFF_SOCKET"], cfg.name,
                                           header["summary"], header["source"], b"brief", [], [], paths)

    receipt = asyncio.run(exercise())
    files = core.handin_get(Caller.for_role("chief"), receipt)["attachments"]
    assert len(files) == handin_files.MAX_FILES
    for entry, path in zip(files, paths):
        assert Path(entry["path"]).read_bytes() == path.read_bytes()


def test_research_socket_refuses_invalid_uploads(instance, research_handoff):
    cfg, core = instance
    thread, _, header = research_handoff
    home = cfg.instance_dir
    file = {"name": "notes.md", "size": 3}
    large = dict(file, size=handin_files.MAX_FILE_BYTES)

    async def reject(error, manifest, data=None, *, close=False, **changes):
        reader, writer = await asyncio.open_unix_connection(handoff_socket.path(home))
        message = {"handin": {**header, **changes}, "attachments": manifest}
        writer.write(json.dumps(message).encode() + b"\n")
        if data is not None:
            assert json.loads(await reader.readline()) == {"ready": True}
            if close:
                # Close wins between authorization and the receipt transaction.
                core.close_research_thread(Caller.for_role("chief"), thread)
            writer.write(data)
            writer.write_eof()
        reply = json.loads(await reader.readline())
        writer.close()
        await writer.wait_closed()
        assert error in reply["error"], reply
        assert not core.store.events(kinds=["handin_received"])
        assert not list(home.glob(".handoff-*")) and not list((home / "handins").glob("*"))

    async def exercise():
        async with handoff_socket.listen(core.store, home, cfg.name):
            await reject("credential", [file], key="wrong")
            await reject("source", [file], source="unrelated")
            await reject("header", [file], path=str(home / "config.toml"))
            await reject("list of strings", [file], refs=[42])
            await reject("list", "notes.md")
            await reject("name and size", [{"path": str(home / "config.toml"), "size": 3}])
            for name in ("", ".", "..", "../file", "a/b", r"a\b", "/config.toml", "a\x00b", "a\nb", 42):
                await reject("filename", [dict(file, name=name)])
            for size in (-1, True, 2.5, "1", None):
                await reject("size", [dict(file, size=size)])
            await reject("at most", [file] * (handin_files.MAX_FILES + 1))
            await reject("exceeds", [dict(file, size=handin_files.MAX_FILE_BYTES + 1)])
            await reject("total", [large] * 4)
            await reject("truncated", [file, file], b"abcde")
            await reject("unexpected bytes", [file], b"abcd")
            await reject("is closed", [file], b"abc", close=True)
            await reject("is closed", [file])

    asyncio.run(exercise())


def test_chief_close_with_missing_session_directory(instance, codex):
    _, core = instance
    chief = Caller.for_role("chief")
    thread = core.open_research_thread(chief, "finished session")
    other = core.open_research_thread(chief, "still in use")
    opened, sibling = core.store.events(kinds=[rt.OPENED])
    shutil.rmtree(Path(opened.payload["checkout"]).parent)
    result = core.call(chief, "close_research_thread", id=thread["thread_id"])
    assert result == core.call(chief, "close_research_thread", id=thread["thread_id"])
    closed, = core.store.events(kinds=[rt.CLOSED])
    assert result == {"thread_id": thread["thread_id"], "state": "closed", "seq": closed.seq}
    assert closed.actor == chief.actor
    assert codex[-1] == ("thread/archive", {"threadId": thread["thread_id"]})
    assert Path(sibling.payload["checkout"]).is_dir()
    first, second = rt.list_threads(core.store, "scratch")
    assert first["state"] == "closed" and first["join_command"] is None
    assert second["state"] == "open" and second["join_command"] == other["join_command"]


def test_close_retries_directory_cleanup_after_committing(instance, codex, monkeypatch):
    _, core = instance
    chief = Caller.for_role("chief")
    thread = core.open_research_thread(chief, "retry cleanup")
    opened, = core.store.events(kinds=[rt.OPENED])
    root = Path(opened.payload["checkout"]).parent

    def fail(path):
        assert path == root and core.store.events(kinds=[rt.CLOSED])
        raise PermissionError("busy")

    with monkeypatch.context() as patch:
        patch.setattr(rt.shutil, "rmtree", fail)
        with pytest.raises(HandleError, match="Retry close"):
            core.close_research_thread(chief, thread["thread_id"])
    assert root.exists()
    core.close_research_thread(chief, thread["thread_id"])
    assert not root.exists() and len(core.store.events(kinds=[rt.CLOSED])) == 1


def test_archive_failure_warns_and_still_closes(instance, codex, monkeypatch, capsys):
    _, core = instance
    thread = core.open_research_thread(Caller.for_role("chief"), "archive offline")
    opened, = core.store.events(kinds=[rt.OPENED])

    def unavailable(*args, **kwargs):
        raise rt.codex_app.AppServerError("archive unavailable")

    monkeypatch.setattr(rt.codex_app, "set_thread_archived", unavailable)
    assert cli.main(["research-thread", "close", thread["thread_id"]]) == 0
    assert "archive unavailable" in capsys.readouterr().err
    assert not Path(opened.payload["checkout"]).parent.exists()
    with pytest.raises(HandleError, match="is closed"):
        rt.require_open(core.store, thread["thread_id"])
