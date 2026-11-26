"""The `sm` command, against a scratch SM_HOME."""

from __future__ import annotations

import json

import pytest

from shape_manipulator import cli


@pytest.fixture(autouse=True)
def sm_home(tmp_path, monkeypatch):
    monkeypatch.setenv("SM_HOME", str(tmp_path / "home"))
    assert cli.main(["init"]) == 0
    return tmp_path / "home"


def run(capsys, *argv) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def test_init_writes_private_config(sm_home):
    cfg = sm_home / "config.toml"
    assert cfg.stat().st_mode & 0o777 == 0o600
    text = cfg.read_text()
    for role in ("front", "shaper", "compactor", "implementer"):
        assert f"{role} = " in text


def test_init_is_idempotent(sm_home, capsys):
    before = (sm_home / "config.toml").read_text()
    assert run(capsys, "init")[0] == 0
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

    code, out, _ = run(capsys, "status")
    assert [p["id"] for p in json.loads(out)["awaiting_decision"]] == [pkt]

    code, out, _ = run(capsys, "call", "packet_decide", f"id={pkt}", "decision=go")
    assert code == 0 and json.loads(out)["state"] == "approved"

    code, out, _ = run(capsys, "events", "--payload")
    assert "packet_go" in out and "dark mode" in out

    assert run(capsys, "verify")[0] == 0
    assert run(capsys, "rebuild-index")[0] == 0
    assert run(capsys, "verify")[0] == 0


def test_refused_role_exits_nonzero(capsys):
    code, _, err = run(capsys, "call", "--role", "shaper", "packet_decide", "id=pkt_x", "decision=go")
    assert code == 2 and "may not call packet_decide" in err
