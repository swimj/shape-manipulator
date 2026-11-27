"""The `sm` command, against a scratch instance."""

from __future__ import annotations

import json
import tomllib

import pytest

from shape_manipulator import cli


@pytest.fixture(autouse=True)
def sm_home(tmp_path, monkeypatch):
    monkeypatch.setenv("SM_HOME", str(tmp_path / "home"))
    assert cli.main(["init", "demo"]) == 0
    return tmp_path / "home"


def run(capsys, *argv) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def test_init_writes_private_config(sm_home):
    cfg = sm_home / "config.toml"
    assert cfg.stat().st_mode & 0o777 == 0o600
    text = cfg.read_text()
    for role in ("chief", "shaper", "compactor"):
        assert f"{role} = " in text
    assert "implementer = " not in text  # the implementer gets no control-plane access


def test_init_is_idempotent(sm_home, capsys):
    before = (sm_home / "config.toml").read_text()
    assert run(capsys, "init", "demo")[0] == 0
    assert (sm_home / "config.toml").read_text() == before


def test_add_status_call_events_verify(capsys):
    code, out, _ = run(capsys, "add", "dark", "mode")
    assert code == 0
    item = json.loads(out)["id"]

    code, out, _ = run(capsys, "call", "--role", "shaper", "packet_propose",
                       "--json", json.dumps({"title": "T", "size": "S", "body_md": "b",
                                             "item_ids": [item], "rationale": "r"}))
    assert code == 0
    pkt = json.loads(out)["id"]

    code, out, _ = run(capsys, "status", "--json")
    assert [p["id"] for p in json.loads(out)["awaiting_decision"]] == [pkt]

    code, out, _ = run(capsys, "call", "packet_decide", f"id={pkt}", "decision=go")
    assert code == 0 and json.loads(out)["state"] == "approved"

    code, out, _ = run(capsys, "events", "--payload")
    assert "packet_go" in out and "dark mode" in out

    assert run(capsys, "verify")[0] == 0
    assert run(capsys, "rebuild-index")[0] == 0
    assert run(capsys, "verify")[0] == 0


def test_heartbeat_reports_committed_seq_and_open_tensions(capsys):
    from shape_manipulator import config
    from shape_manipulator.store import Store

    def heartbeat():
        code, out, _ = run(capsys, "-i", "demo", "heartbeat")
        assert code == 0 and len(out) < 100
        return json.loads(out)

    store = Store(config.load().db_path)
    empty = heartbeat()
    assert empty == {"seq": 0, "open_tensions": 0, "needs_you": empty["needs_you"]}
    assert len(bytes.fromhex(empty["needs_you"])) == 12
    with store.transaction():
        store.append("item_added", subject="itm_a", actor="chief", payload={"text": "Idea"})
        assert heartbeat() == empty  # independent read even while a writer holds the lock
    assert heartbeat() == {**empty, "seq": 1}
    store.append("tension_opened", subject="ten_a", actor="shaper")
    assert heartbeat() == {**empty, "seq": 2, "open_tensions": 1}
    store.append("tension_resolved", subject="ten_a", actor="chief")
    assert heartbeat() == {**empty, "seq": 3}
    store.close()


def test_heartbeat_fingerprints_packet_ids_and_states(capsys):
    from shape_manipulator import config
    from shape_manipulator.store import Store

    store = Store(config.load().db_path)

    def fingerprint():
        return json.loads(run(capsys, "heartbeat")[1])["needs_you"]

    empty = fingerprint()
    store.append("packet_proposed", subject="pkt_aa", actor="chief", payload={"go_on_clear": True})
    assert fingerprint() == empty
    store.append("packet_flagged", subject="pkt_aa", actor="shaper")
    discuss = fingerprint()
    assert discuss != empty
    store.append("packet_revised", subject="pkt_aa", actor="shaper")
    proposed = fingerprint()
    assert proposed not in (empty, discuss)
    store.append("packet_go", subject="pkt_aa", actor="chief")
    store.append("packet_queued", subject="pkt_aa", actor="dispatcher")
    assert fingerprint() == empty  # queued hand-off
    store.append("packet_proposed", subject="pkt_bb", actor="shaper", payload={"execution": "attached"})
    assert fingerprint() not in (empty, proposed)  # same state, different packet
    store.append("packet_go", subject="pkt_bb", actor="chief")
    store.append("packet_queued", subject="pkt_bb", actor="dispatcher")
    ready = fingerprint()
    assert ready != empty
    store.append("run_started", subject="pkt_bb", actor="dispatcher")
    assert fingerprint() == empty
    store.append("run_blocked", subject="pkt_aa", actor="dispatcher")
    blocked = fingerprint()
    assert blocked not in (empty, ready)
    store.append("run_failed", subject="pkt_aa", actor="dispatcher")
    assert fingerprint() not in (empty, blocked)
    store.close()


def test_refused_role_exits_nonzero(capsys):
    code, _, err = run(capsys, "call", "--role", "shaper", "packet_decide", "id=pkt_x", "decision=go")
    assert code == 2 and "may not call packet_decide" in err


def test_link_reports_an_unknown_packet(capsys):
    code, _, err = run(capsys, "link", "unknown", "13")
    assert code == 2 and "no packet with id or handle" in err


def test_named_instances(isolated_root, monkeypatch, capsys):
    monkeypatch.delenv("SM_HOME")
    assert run(capsys, "init", "app-one")[0] == 0
    assert run(capsys, "init", "app-two")[0] == 0
    assert (isolated_root / "app-one" / "config.toml").is_file()

    code, out, _ = run(capsys, "instances")
    assert "app-one" in out and "app-two" in out
    ports = {line.split()[0]: line.split()[1] for line in out.strip().splitlines()}
    assert ports["app-one"] != ports["app-two"]  # each instance gets its own port

    code, _, err = run(capsys, "status")  # two instances: must pick one
    assert code == 2 and "sm -i" in err

    code, out, _ = run(capsys, "-i", "app-one", "add", "only in app-one")
    assert code == 0
    _, out, _ = run(capsys, "-i", "app-two", "status", "--json")
    assert json.loads(out)["items"]["open"] == 0
    _, out, _ = run(capsys, "-i", "app-one", "status", "--json")
    assert json.loads(out)["items"]["open"] == 1


def test_single_instance_is_picked_automatically(isolated_root, monkeypatch, capsys):
    monkeypatch.delenv("SM_HOME")
    assert run(capsys, "init", "solo")[0] == 0
    assert run(capsys, "add", "hello")[0] == 0
    assert (isolated_root / "solo" / "state.db").is_file()


def test_mcp_config_name(capsys):
    _, out, _ = run(capsys, "mcp-config", "chief", "--name", "sm-demo")
    assert list(json.loads(out)["mcpServers"]) == ["sm-demo"]


def test_chief_dry_run_wiki_only(sm_home, capsys):
    code, out, _ = run(capsys, "chief", "--dry-run")
    assert code == 0
    assert out.splitlines()[0] == f"cd {sm_home}"  # outside any codebase
    assert "--strict-mcp-config" in out and "Edit Write NotebookEdit Bash" in out


def test_chief_transition_starts_in_repo(sm_home, tmp_path, capsys):
    from shape_manipulator import config

    cfg = config.load(sm_home / "config.toml")
    cfg.project = {"name": "demo", "transition": True, "repo_path": str(tmp_path)}
    (sm_home / "config.toml").write_text(config.render(cfg))
    code, out, _ = run(capsys, "chief", "--dry-run", "--allow-bash")
    assert out.splitlines()[0] == f"cd {tmp_path}"
    assert "Bash" not in out.split("--disallowedTools")[1].split("--append")[0]


def test_chief_prompt_renders(sm_home):
    from shape_manipulator import cli, config

    cfg = config.load(sm_home / "config.toml")
    cfg.project = {"name": "demo", "transition": True, "repo_path": "/tmp"}
    _, argv, _ = cli.chief_command(cfg, sm_home)
    prompt = argv[-1]
    assert "**demo**" in prompt and "wiki_gap" in prompt and "{" not in prompt


def test_work_and_status_show_the_board(capsys):
    from shape_manipulator import config
    from shape_manipulator.core import Caller, Core
    from shape_manipulator.store import Store

    cfg = config.load()
    core = Core(Store(cfg.db_path))
    chief, shaper = Caller.for_role("chief"), Caller.for_role("shaper", "t")
    a = core.intake_add(chief, "a")["id"]
    b = core.intake_add(chief, "b")["id"]
    proposed = core.packet_propose(shaper, "Waiting one", "S", "body", [a], "r")
    waiting, waiting_handle = proposed["id"], proposed["handle"]
    revision = core.packet_revise(shaper, waiting_handle, "updated body", "clarified scope")
    approved = core.packet_propose(shaper, "Approved one", "M", "body", [b], "r", execution="attached")["id"]
    core.packet_decide(chief, approved, "go")
    core.tension_open(shaper, "Which shelf?", "body", [])

    for argv in (("work",), ("status",)):
        code, out, _ = run(capsys, *argv)
        assert code == 0
        assert "0 ideas in intake, 1 open question, 0 wiki gaps" in out
        assert "Waiting for your decision" in out and f"  {waiting_handle}  " in out and waiting not in out
        assert "Waiting one (revised)" in out
        assert "Approved, not dispatched yet" in out and "dispatch --once" in out and "attached" in out
        assert "Which shelf?" in out
    code, out, _ = run(capsys, "status", "--json")
    proposal, = json.loads(out)["awaiting_decision"]
    assert proposal["id"] == waiting and proposal["revised_seq"] == revision["seq"]
    code, out, _ = run(capsys, "snapshot")
    assert code == 0
    packets = {p["id"]: p for p in json.loads(out)["packets"]}
    assert packets[waiting]["revised_seq"] == revision["seq"] and packets[approved]["revised_seq"] is None
    code, _, err = run(capsys, "work", waiting_handle.upper())
    assert code == 2 and "is not attached work that is ready" in err


def test_config_with_legacy_front_role_explains_the_rename(tmp_path):
    from shape_manipulator import config

    path = tmp_path / "config.toml"
    path.write_text('[roles]\nfront = "tok"\n')
    with pytest.raises(SystemExit, match="rename `front =` to `chief =`"):
        config.load(path)


def test_work_makes_the_worktree_and_a_plain_brief(capsys, sm_home, tmp_path, codex_config):
    import subprocess

    from shape_manipulator import config
    from shape_manipulator.core import Caller, Core
    from shape_manipulator.store import Store

    origin, repo = tmp_path / "origin.git", tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-c", "user.email=t@x", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init"],
                   cwd=repo, check=True)
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=repo, check=True, capture_output=True)
    cfg = config.load()
    cfg.project = {"name": "demo", "repo_path": str(repo)}
    (sm_home / "config.toml").write_text(config.render(cfg))

    core = Core(Store(cfg.db_path))
    chief, shaper = Caller.for_role("chief"), Caller.for_role("shaper", "t")
    item = core.intake_add(chief, "a")["id"]
    pid = core.packet_propose(shaper, "Slip trials", "M", "## Goal\nTry two slips.", [item], "r", execution="attached")["id"]
    core.packet_decide(chief, pid, "go", note="keep it keyboard-first")
    core.store.append("packet_queued", actor="dispatcher:t", subject=pid, payload={"execution": "attached"})

    code, out, _ = run(capsys, "work", pid)
    assert code == 0
    worktree = sm_home / "worktrees" / pid / "repo"
    assert f"Worktree: {worktree}" in out and (worktree / ".git").exists()
    assert tomllib.loads(codex_config.read_text())["projects"] == {str(worktree): {"trust_level": "trusted"}}
    brief = (sm_home / "runs" / f"work-{pid}.md").read_text()
    assert "Try two slips." in brief and "keep it keyboard-first" in brief
    assert "pkt_" not in brief and "sm-meta" not in brief
    packet = Core(Store(cfg.db_path))._packet(pid)
    assert packet["state"] == "running" and packet["worktree"] == str(worktree)
    assert run(capsys, "work", pid)[0] == 0  # again: same worktree, no new event
