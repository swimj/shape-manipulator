"""Every test runs against a throwaway instance root, never ~/.shape-manipulator."""

import pytest


@pytest.fixture(autouse=True)
def isolated_root(tmp_path, monkeypatch):
    monkeypatch.setenv("SM_ROOT", str(tmp_path / "sm-root"))
    monkeypatch.delenv("SM_HOME", raising=False)
    monkeypatch.delenv("SM_INSTANCE", raising=False)
    return tmp_path / "sm-root"
