import stat
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from shape_manipulator.codex_trust import forget_test_worktree, trust_worktree


def test_remove_only_test_project_trust(codex_config, tmp_path):
    project = tmp_path / "throwaway"
    original = b"# private\n[projects.other]\ntrust_level = 'trusted'\n"
    codex_config.parent.mkdir()
    codex_config.write_bytes(original)
    trust_worktree(project)
    forget_test_worktree(project)
    assert codex_config.read_bytes() == original
    trust_worktree(project)
    changed = codex_config.read_bytes() + b"another_setting = true\n"
    codex_config.write_bytes(changed)
    forget_test_worktree(project)
    assert codex_config.read_bytes() == changed


def test_trust_appends_once_and_preserves_the_config(codex_config, tmp_path):
    path = tmp_path / 'packet' / 'repo "é".v2'
    before = b"# my settings\r\n[projects.'/other']\r\ntrust_level  = 'untrusted' # keep\r\n# end"
    dotfile = tmp_path / "dotfile"
    dotfile.write_bytes(before)
    dotfile.chmod(0o640)
    codex_config.parent.mkdir()
    codex_config.symlink_to(dotfile)
    with dotfile.open("rb") as old:
        trust_worktree(path)
        assert old.read() == before  # readers of the old inode see the complete original
    assert codex_config.is_symlink()
    after = dotfile.read_bytes()
    assert after.startswith(before + b"\r\n[projects.")
    assert tomllib.loads(after.decode())["projects"] == {
        "/other": {"trust_level": "untrusted"}, str(path): {"trust_level": "trusted"},
    }
    assert stat.S_IMODE(dotfile.stat().st_mode) == 0o640
    inode = dotfile.stat().st_ino
    trust_worktree(path)
    assert dotfile.read_bytes() == after and dotfile.stat().st_ino == inode


@pytest.mark.parametrize("template", [
    "[projects.'PATH'] # mine\r\ntrust_level  =  'untrusted' # value\r\n[other]\r\nx=1",
    "projects.'PATH'.trust_level = 'untrusted' # dotted\n",
    "projects={ 'PATH' = { trust_level='untrusted' }, other={trust_level='trusted'} }",
])
def test_existing_entry_preserves_other_bytes(codex_config, tmp_path, template):
    path = tmp_path / "packet" / "repo"
    source = template.replace("PATH", str(path)).encode()
    codex_config.parent.mkdir()
    codex_config.write_bytes(source)
    trust_worktree(path)
    assert codex_config.read_bytes() == source.replace(b"'untrusted'", b"'trusted'")


@pytest.mark.parametrize("source", [
    b"[projects.'/new']\n# existing setting\napproval_mode = 'prompt'\n",
    b"projects = { '/old' = { trust_level='untrusted' } } # inline\n",
])
def test_adds_missing_level_or_inline_project(codex_config, source):
    codex_config.parent.mkdir()
    codex_config.write_bytes(source)
    expected = tomllib.loads(source.decode())
    expected["projects"].setdefault("/new", {})["trust_level"] = "trusted"
    trust_worktree(Path("/new"))
    assert tomllib.loads(codex_config.read_text()) == expected


def test_concurrent_packets_share_a_new_config(codex_config, tmp_path):
    paths = [tmp_path / f"packet{i}" / "repo" for i in range(8)]
    with ThreadPoolExecutor(max_workers=len(paths)) as threads:
        list(threads.map(trust_worktree, paths))
    assert tomllib.loads(codex_config.read_text())["projects"] == {
        str(path): {"trust_level": "trusted"} for path in paths
    }
    assert stat.S_IMODE(codex_config.stat().st_mode) == 0o600
