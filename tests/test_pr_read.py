"""Read the PR recorded on a packet, using the investigator's chief-role handle."""

import base64
import json
import subprocess

import pytest

from shape_manipulator import cli, config, inspection
from shape_manipulator.core import Caller, HandleError

CHIEF = Caller.for_role("chief")
URL = "https://github.com/Org/Project/pull/42"
HEAD = "a" * 40
BLOB = "b" * 40
BASE = "c" * 40


@pytest.fixture
def packet(tmp_path, monkeypatch):
    cfg, _ = config.init(tmp_path / "config.toml", project_name="demo")
    cfg.project["github"] = "org/project"
    (tmp_path / "config.toml").write_text(config.render(cfg))
    monkeypatch.setenv("SM_HOME", str(tmp_path))
    core = cli._core(cfg)
    item = core.intake_add(CHIEF, "Investigate")
    record = core.packet_propose(Caller.for_role("shaper"), "Build", "S", "Brief", [item["id"]], "Why")
    return core, record


def link(core, packet, url=URL, execution="handoff"):
    core.packet_decide(CHIEF, packet["id"], "go", execution=execution)
    core.store.append("pr_opened", actor="harvester", subject=packet["id"],
                      payload={"pr_url": url, "pr_head": "1" * 40, "pr_state": "OPEN"})


@pytest.fixture
def gh(monkeypatch):
    meta = {"url": URL, "title": "Landing page", "body": "Adds a note.", "state": "OPEN",
            "headRefOid": HEAD, "baseRefOid": BASE, "baseRefName": "parent-branch",
            "files": [{"path": "docs/new note.md"}], "changedFiles": 1}
    fixture = {"meta": meta, "diff": b"diff --git a/notes b/notes\n+Words\n",
               "tips": {"headRefOid": HEAD, "baseRefOid": BASE}, "content": b"Note at head.\n",
               "object": {"__typename": "Blob", "oid": BLOB}, "calls": []}

    def run(argv, *, cwd, env, stdin, stdout, stderr, timeout):
        assert argv[0] == "gh" and "GH_REPO" not in env
        assert stderr == subprocess.DEVNULL and stdin == subprocess.DEVNULL and timeout > 0
        args = argv[1:]
        fixture["calls"].append(args)
        if args[:2] == ["repo", "view"]:
            assert cwd == fixture["checkout"]
            data = b"https://github.com/org/project\n"
        elif args[:2] == ["pr", "view"]:
            assert args[2:6] == ["42", "--repo", "github.com/Org/Project", "--json"]
            data = fixture["tips"] if args[-1] == "headRefOid,baseRefOid" else meta
        elif args[:2] == ["pr", "diff"]:
            assert args == ["pr", "diff", URL, "--color", "never"]
            data = fixture["diff"]
        elif args[:4] == ["api", "--hostname", "github.com", "graphql"]:
            assert "owner=Org" in args and "repo=Project" in args
            assert "expr=" + HEAD + ":" + fixture["path"] in args
            data = {"data": {"repository": {"object": fixture["object"]}}}
        else:
            assert args == ["api", "--hostname", "github.com", "repos/Org/Project/git/blobs/" + BLOB,
                            "-H", "Accept: application/vnd.github.raw+json", "--allow-escape-sequences"]
            data = fixture["content"]
        stdout.write(data if isinstance(data, bytes) else json.dumps(data).encode())
        return subprocess.CompletedProcess(argv, fixture.get("exit_code", 0))

    monkeypatch.setenv("GH_REPO", "another/repo")
    monkeypatch.setattr(subprocess, "run", run)
    return fixture


def test_description_and_diff(packet, gh):
    core, p = packet
    link(core, p)
    before = core.store.max_seq()
    view = core.pr_read(CHIEF, p["handle"].upper())
    assert view == {"url": URL, "title": "Landing page", "body": "Adds a note.", "body_truncated": False,
                    "state": "OPEN", "base": "parent-branch", "head_sha": HEAD, "files": ["docs/new note.md"],
                    "files_truncated": False, "changed_files": 1, "diff": gh["diff"].decode(), "diff_truncated": False}
    assert core.store.max_seq() == before
    gh["calls"].clear()
    assert "diff" not in core.pr_read(CHIEF, p["id"], diff=False)
    assert len(gh["calls"]) == 1


@pytest.mark.parametrize("execution", ["attached", "handoff"])
def test_file_at_live_head_including_unchanged_paths(packet, gh, execution):
    core, p = packet
    link(core, p, execution=execution)
    gh["path"] = "unchanged/@note #3?.md"
    view = core.pr_read(CHIEF, p["id"], path=gh["path"])
    assert view["path"] == gh["path"] and view["head_sha"] == HEAD
    assert view["content"] == "Note at head.\n" and view["encoding"] == "utf-8"
    assert not view["content_truncated"] and "diff" not in view


def test_truncation_and_secrets(packet, gh, monkeypatch):
    core, p = packet
    link(core, p)
    limit = inspection.ARTIFACT_BYTES
    role_token = config.load().tokens["chief"]
    gh_token = "ghp_" + "s" * 36
    monkeypatch.setenv("GH_TOKEN", "secret-from-environment")
    gh["meta"]["files"] = [{"path": str(i) + "x" * 900} for i in range(30)]
    gh["meta"].update(changedFiles=30, body=f"{role_token} secret-from-environment " + "字" * limit)
    gh["diff"] = ("+" * (limit - 6) + gh_token + "!" * limit).encode()
    view = core.pr_read(CHIEF, p["id"])
    assert view["body"].startswith("[redacted] [redacted]") and view["body_truncated"]
    assert 0 < len(view["files"]) < 30 and view["files_truncated"]
    assert view["diff_truncated"] and len(view["diff"].encode()) <= limit and "ghp_" not in view["diff"]
    gh["content"] = b"\xff" * (limit * 2)
    gh["path"] = "image.bin"
    view = core.pr_read(CHIEF, p["id"], path=gh["path"])
    assert view["encoding"] == "base64" and view["content_truncated"] and len(view["content"]) <= limit
    assert base64.b64decode(view["content"]) == gh["content"][:limit // 4 * 3]


def test_no_pr_unrecorded_pr_or_foreign_repository(packet, gh):
    core, p = packet
    with pytest.raises(HandleError, match="no recorded PR"):
        core.pr_read(CHIEF, p["handle"])
    with pytest.raises(HandleError, match="no packet"):
        core.pr_read(CHIEF, URL)
    link(core, p, url=URL.replace("/Org/", "/Other/"))
    with pytest.raises(HandleError, match="outside the project"):
        core.pr_read(CHIEF, p["id"])
    assert gh["calls"] == []


@pytest.mark.parametrize("path", ["../file", "docs/../file", "/etc/hosts", r"dir\..\file", "", "a\0b"])
def test_refuse_traversal_before_calling_gh(packet, gh, path):
    core, p = packet
    link(core, p)
    with pytest.raises(HandleError, match="repository-relative"):
        core.pr_read(CHIEF, p["handle"], path=path)
    assert gh["calls"] == []


def test_missing_file_failed_gh_and_changed_diff(packet, gh):
    core, p = packet
    link(core, p)
    gh.update(path="missing.md", object=None)
    with pytest.raises(HandleError, match="File not found at the PR head"):
        core.pr_read(CHIEF, p["id"], path=gh["path"])
    gh["tips"]["baseRefOid"] = "0" * 40
    with pytest.raises(HandleError, match="changed while reading"):
        core.pr_read(CHIEF, p["id"], diff=True)
    gh["exit_code"] = 1
    with pytest.raises(HandleError, match="gh pr view failed"):
        core.pr_read(CHIEF, p["id"])


def test_implicit_repo_and_private_cli_history(packet, gh, tmp_path, capsys):
    core, p = packet
    link(core, p)
    gh["checkout"] = tmp_path / "project checkout"
    gh["path"] = "private.txt"
    with config.edit_config(tmp_path / "config.toml") as doc:
        del doc["project"]["github"]
        doc["project"]["repo_path"] = str(gh["checkout"])
    assert cli.main(["call", "pr_read", "id=" + p["handle"], "path=" + gh["path"]]) == 0
    assert json.loads(capsys.readouterr().out)["content"] == gh["content"].decode()
    history = (tmp_path / "commands.jsonl").read_text()
    assert gh["path"] not in history and gh["content"].decode().strip() not in history


def test_chief_pages_preserve_redaction_and_check_head(packet, gh):
    from shape_manipulator.chief_pages import ChiefPages
    from test_chief_pages import collect

    core, p = packet
    link(core, p)
    pager = ChiefPages()

    def read(after):
        return pager.read(core, CHIEF, "pr_read", {"id": p["id"], "after": after})

    gh["meta"].update(files=[{"path": str(i) * 100} for i in range(200)], changedFiles=200, body="ü" * 16000)
    gh["diff"] = b"+" * 30000 + b"Bearer private-value"
    result = collect(read)
    assert result["diff"] == "+" * 30000 + "Bearer [redacted]"
    assert result["body"] == gh["meta"]["body"] and len(result["files"]) == 200
    gh["path"] = "blob"
    gh["content"] = b"\xff" * 30000
    file = collect(lambda after: pager.read(core, CHIEF, "pr_read", {"id": p["id"], "path": "blob", "after": after}))
    assert base64.b64decode(file["content"]) == gh["content"]
    first = read(0)
    gh["meta"]["headRefOid"] = gh["tips"]["headRefOid"] = "d" * 40
    with pytest.raises(HandleError, match="changed"):
        read(first["next_after"])
