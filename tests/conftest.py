"""Every test uses throwaway sm instances and Codex settings."""

import subprocess
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolated_root(tmp_path, monkeypatch):
    monkeypatch.setenv("SM_ROOT", str(tmp_path / "sm-root"))
    monkeypatch.delenv("SM_HOME", raising=False)
    monkeypatch.delenv("SM_INSTANCE", raising=False)
    return tmp_path / "sm-root"


@pytest.fixture(autouse=True)
def codex_config(tmp_path, monkeypatch):
    home = tmp_path / "codex-home"
    monkeypatch.setenv("CODEX_HOME", str(home))
    return home / "config.toml"


@pytest.fixture
def launchctl(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    actions = []
    loaded = set()
    run = subprocess.run

    def record(argv, **kwargs):
        if argv[0] != "launchctl":
            return run(argv, **kwargs)
        if argv[1] == "print":
            return subprocess.CompletedProcess(argv, int(argv[2].split("/")[-1] not in loaded))
        actions.append(argv[1:])
        if argv[1] == "bootstrap":
            loaded.add(Path(argv[3]).stem)
        elif argv[1] == "bootout":
            loaded.remove(argv[2].split("/")[-1])
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", record)
    return loaded, actions
