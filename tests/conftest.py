"""Every test uses throwaway sm instances and Codex settings."""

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
