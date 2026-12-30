"""Every test uses throwaway sm instances and Codex settings."""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

DESELECTED = pytest.StashKey[int]()


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    # Local xdist workers inherit these paths. Only the controller owns cleanup,
    # after the last worker exits. The release runner supplies its own caches.
    if hasattr(config, "workerinput"):
        return
    scratch = tempfile.TemporaryDirectory(prefix="sm-", dir="/tmp")
    config.add_cleanup(scratch.cleanup)
    root = Path(scratch.name).resolve()
    if not config.option.basetemp:
        # Leave room for popen-gwN and the test name in Darwin's sockaddr_un.
        config.option.basetemp = str(root / "t")
    env = pytest.MonkeyPatch()
    config.add_cleanup(env.undo)
    env.setenv("SM_TEST_PORTS", str(root / "ports"))
    if not os.getenv("SM_TEST_SWIFT_BUILD"):
        env.setenv("SM_TEST_SWIFT_BUILD", str(root / "clients"))
        env.setenv("SM_TEST_MODULE_CACHE", str(root / "modules"))


def pytest_deselected(items):
    # xdist sends only selected IDs to the controller. Report the release
    # exclusions once, even if pytest applied several filters.
    if items and hasattr(items[0].config, "workeroutput"):
        output = items[0].config.workeroutput
        output["sm_deselected"] = output.get("sm_deselected", 0) + len(items)


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    if not error:
        node.config.stash[DESELECTED] = node.workeroutput.get("sm_deselected", 0)


def pytest_terminal_summary(terminalreporter, config):
    if count := config.stash.get(DESELECTED, 0):
        terminalreporter.write_line(f"{count} deselected")


@pytest.fixture(autouse=True)
def isolated_root(tmp_path, monkeypatch):
    monkeypatch.setenv("SM_ROOT", str(tmp_path / "sm-root"))
    monkeypatch.delenv("SM_HOME", raising=False)
    monkeypatch.delenv("SM_INSTANCE", raising=False)
    monkeypatch.delenv("_SM_CHIEF_READ_SOCKET", raising=False)
    return tmp_path / "sm-root"


@pytest.fixture(autouse=True)
def codex_config(tmp_path, monkeypatch):
    home = tmp_path / "codex-home"
    monkeypatch.setenv("CODEX_HOME", str(home))
    return home / "config.toml"


@pytest.fixture
def research_binaries(monkeypatch):
    """Research tests supply their own harnesses and need no installed agent CLIs."""
    from shape_manipulator import adapters

    monkeypatch.setattr(adapters, "which", lambda name: f"/bin/{name}")
    options = adapters.Model(("low", "medium", "high", "xhigh", "max"), "medium")
    monkeypatch.setattr(adapters.claude, "_models", lambda *a, **kw: {
        "opus": options, "sonnet": options,
        "claude-opus-4-6": adapters.Model(("low", "medium", "high", "max"), "high"),
        "claude-haiku-4-5-20251001": adapters.Model((), None),
    })


@pytest.fixture
def archive_codex(tmp_path, monkeypatch):
    """A stdio app-server and resume CLI sharing one fake archive."""
    directory = tmp_path / "fake-codex"
    (directory / "archived").mkdir(parents=True)
    codex = directory / "codex"
    codex.write_text(f"#!{sys.executable}\n" + r'''
import json, os, sys
from pathlib import Path

root = Path(__file__).parent
archived = root / "archived"
if sys.argv[1] == "resume":
    if (root / "reject").exists():
        key = (root / "reject").read_text()
        if any(arg.startswith(key + "=") for arg in sys.argv[2:]):
            sys.exit(f"Error: unknown configuration field `{key}` for -c/--config. private diagnostic")
    args = iter(sys.argv[2:])
    for arg in args:
        if arg == "-c":
            next(args)
        elif not arg.startswith("-"):
            break
    else:
        sys.exit("Error: stdin is not a terminal")  # Option check before joining.
    assert not (archived / arg).exists(), "resume requires an active thread"
    print(os.getcwd(), *sys.argv[1:], sep="\n")
    sys.exit(0)

assert sys.argv[1] == "app-server"
for line in sys.stdin:
    req = json.loads(line)
    if "id" not in req:
        continue
    reply = {"id": req["id"], "result": {}}
    if req["method"] == "model/list":
        reply["result"] = {"data": [{"model": model, "supportedReasoningEfforts": [{"reasoningEffort": effort}, {"reasoningEffort": "medium"}]}
                                    for model, effort in (("test", "low"), ("packet-model", "high"), ("gpt-6.3-astra", "high"))]}
    elif req["method"] == "thread/start" and req["params"].get("ephemeral"):
        reply["result"] = {"model": "test", "reasoningEffort": "low"}
    elif req["method"] == "thread/list":
        params = req["params"]
        if "includedThreadIds" in params:
            ids = [tid for tid in params["includedThreadIds"] if (archived / tid).exists() == params["archived"]]
        else:
            assert params["archived"] and params["cwd"] == os.getcwd()
            ids = [p.name for p in archived.iterdir()]
        reply["result"] = {"data": [{"id": t, "status": {"type": "notLoaded"}} for t in ids], "nextCursor": None}
    elif req["method"] == "thread/turns/list":
        reply["result"] = {"data": [{"status": "completed"}]}
    elif req["method"] != "initialize":
        method, thread = req["method"], req["params"]["threadId"]
        with (root / "calls").open("a") as calls:
            print(method, thread, file=calls)
        path = archived / thread
        if (root / "error").exists():
            reply = {"id": req["id"], "error": {"code": -32600, "message": "archive unavailable"}}
        elif method == "thread/archive":
            path.touch(exist_ok=False)
        else:
            assert method == "thread/unarchive"
            path.unlink()
            reply["result"] = {"thread": {"id": thread}}
    print(json.dumps(reply), flush=True)
''')
    codex.chmod(0o755)
    (directory / "calls").touch()
    monkeypatch.setenv("PATH", str(directory) + os.pathsep + os.environ["PATH"])
    return directory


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
