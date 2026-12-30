"""Release runner checks. Run explicitly, like mac_release.py."""

import importlib.util
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from test_mac_client import swift_command

COMMAND = Path(__file__).resolve().parents[1] / "ops/check-mac-recovery.py"


@pytest.fixture
def check(tmp_path):
    spec = importlib.util.spec_from_file_location("recovery", COMMAND)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.ROOT = tmp_path
    return module


def test_parallel_results(check, tmp_path, capsys):
    (tmp_path / "test_cases.py").write_text("""
import os, pytest, socket, time

@pytest.mark.parametrize("kind", ["pass", "skip", "fail", "crash", "missing", "timeout"])
def test_it(kind):
    with socket.socket(fileno=int(os.environ["SM_TEST_LISTENER"])) as sock:
        assert sock.getsockname()[0] == "127.0.0.1"
    if kind == "skip":
        pytest.skip("not available")
    if kind == "crash":
        os.kill(os.getpid(), 9)
    if kind == "missing":
        os._exit(0)
    if kind == "timeout":
        time.sleep(60)
    assert kind != "fail"
""")
    kinds = ["pass", "skip", "fail", "crash", "missing", "timeout"]
    nodes = {f"test_cases.py::test_it[{kind}]": kind for kind in kinds}
    check.TIMEOUT = 3
    passed = check.run(tmp_path, nodes, 3, lambda: False)
    assert passed == {"test_cases.py::test_it[pass]"}
    output = capsys.readouterr().out
    for node, kind in list(nodes.items())[1:]:
        assert node in output
        assert any(line.startswith(kind.upper()) and line.endswith("  " + kind) for line in output.splitlines())


def test_wrong_or_incomplete_result(check, tmp_path):
    node = "tests/test_a.py::test_case"
    report = tmp_path / "results.xml"
    case = '<testcase classname="tests.test_a" name="test_case"/>'
    for text in (case[:-2], case.replace("test_a", "test_b"), f"<testsuite>{case}{case}</testsuite>"):
        report.write_text(text)
        assert check.outcome(node, report, 0) == "MISSING"


def test_build_identity_and_failure(tmp_path, monkeypatch):
    script = tmp_path / "client.swift"
    script.write_text("first")
    options = ["-D", "SM_CLIENT_TESTS"]
    monkeypatch.delenv("SM_TEST_SWIFT_BUILD", raising=False)
    assert swift_command(script, tmp_path, options) == ["xcrun", "swift", *options, script]

    builds = []
    monkeypatch.setenv("SM_TEST_SWIFT_BUILD", str(tmp_path / "builds"))

    class Compiler:
        def __init__(self, args, **kwargs):
            builds.append(args)
            self.returncode = int(script.read_text() == "invalid")
            if self.returncode:
                print("client.swift:2: error: syntax", file=kwargs["stdout"])
            Path(args[-1]).touch()  # Even a failed compiler can leave output.

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def wait(self, timeout):
            time.sleep(.01)

    monkeypatch.setattr(subprocess, "Popen", Compiler)
    with ThreadPoolExecutor(3) as pool:
        commands = list(pool.map(lambda _: swift_command(script, tmp_path, options), range(3)))
    first = commands[0]
    assert commands == [first] * 3 and len(builds) == 1
    assert swift_command(script, tmp_path / "released", options) != first
    assert swift_command(script, tmp_path, [*options, "-g"]) != first
    script.write_text("second")
    assert swift_command(script, tmp_path, options) != first
    script.write_text("invalid")
    for _ in range(2):
        with pytest.raises(pytest.fail.Exception, match="client.swift:2: error: syntax"):
            swift_command(script, tmp_path, options)
    assert len(builds) == 5


def test_ordinary_pytest_shares_builds_and_failures(tmp_path, monkeypatch):
    tests = Path(__file__).parent
    (tmp_path / "conftest.py").write_bytes((tests / "conftest.py").read_bytes())
    (tmp_path / "test_clients.py").write_text("""
import pytest
from test_mac_client import ROOT, swift_client, swift_command

@pytest.mark.parametrize("case", range(4))
def test_client(case, tmp_path):
    with swift_client(tmp_path, "client_delivery.swift") as (app, _, wait):
        wait(f"{app.pid} {tmp_path} {tmp_path}")
        assert app.wait(timeout=5) == 0
    script = tmp_path / "client.swift"
    script.write_text("invalid")
    with pytest.raises(pytest.fail.Exception, match="compiler diagnostic"):
        swift_command(script, ROOT, [])
""")
    compiler = tmp_path / "xcrun"
    compiler.write_text(f"#!{sys.executable}\n" + r'''
import os, sys
from pathlib import Path
source, flag, binary = sys.argv[-3:]
assert sys.argv[1] == "swiftc" and flag == "-o"
with (Path(__file__).parent / "builds").open("a") as log:
    print(os.environ["SM_TEST_SWIFT_BUILD"], file=log)
if Path(source).read_text() == "invalid":
    sys.exit("compiler diagnostic")
Path(binary).write_text('#!/bin/sh\necho "$$ $HOME $CFFIXED_USER_HOME"\n')
Path(binary).chmod(0o700)
''')
    compiler.chmod(0o700)
    for name in ("SM_TEST_SWIFT_BUILD", "SM_TEST_MODULE_CACHE", "PYTEST_ADDOPTS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("PYTHONPATH", str(tests))
    result = subprocess.run([sys.executable, "-m", "pytest", "-q", "-n", "2"], cwd=tmp_path,
                            text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    first, second = (tmp_path / "builds").read_text().splitlines()
    assert first == second and not Path(first).exists()
