"""Exercise the chief's launch settings, actual shell hook and launcher interfaces."""

import asyncio
import json
import os
import re
import shlex
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from shape_manipulator import chief_config, chief_copy, chief_reads, chief_shell, cli, command_log, config
from shape_manipulator.store import Store


@pytest.fixture
def instance(tmp_path, isolated_root, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    home = isolated_root / "demo"
    cfg, _ = config.init(home / "config.toml", project_name="demo")
    chief_copy.prepare_memory(home)
    chief_copy.prepare_shell(home)
    return home, cfg


@pytest.fixture
def shell(instance):
    home, _ = instance
    cwd = home / "chief-code"
    checkout = cwd / ".checkout-a"
    checkout.mkdir()
    (cwd / "current").symlink_to(checkout)
    (checkout / "private").symlink_to(home / "config.toml")
    scope = chief_reads.ReadScope(cwd / "memory", cwd, cwd / "current", None, None, False)

    def check(command, **options):
        event = {"cwd": str(cwd), "tool_input": {"command": command, **options}}
        return chief_shell.permission_decision(event, scope)

    return check


@pytest.mark.parametrize("command", [
    "sm --version; ls /site-packages | grep -i shape", "sm -i demo status | head",
    'cd "$SM_CHIEF_SCRATCH" && uv run pytest -q tests || (echo failed >&2)',
    "sm config policy.chief_shell", "sm -idemo config implementer.model", "sm --instance=demo runs",
    'printf "%s" "$(pwd)" > "$TMPDIR/result"', "make build\n./bin/check --unknown",
    'python -c "print(123)"', "FOO=1 ./some-project-cli | sort | uniq -c",
    "git -C current log --graph --pretty=format:%s --all -30",
    'git -C "$SM_CHIEF_SCRATCH" diff -U12 --color=never HEAD~2..HEAD -- src | head',
    "git -c color.ui=false show HEAD:README.md", "git log --grep commit --oneline",
    "git status --porcelain=v2 -z", "git rev-parse --verify HEAD", "rg --type py --stats target",
])
def test_contained_commands_run_without_approval(shell, command):
    assert shell(command).action == "allow"


@pytest.mark.parametrize("command", [
    "", "git push origin HEAD", "git -C current commit --allow-empty -m change",
    "ls | git -c user.name=foo --git-dir=/other push --force", "git add . && git commit -m bad",
    "pwd; (git -C ../repo reset --hard)", "env X=1 /usr/bin/git push",
    "sm -i demo handoff --attach file", "sm decide q1 go", "sm add idea", "sm dispatch --once",
    "echo start && sm call packet_decide id=x decision=go", "sm -i demo link y1 101",
    "sm config routes.light --clear", "sm config policy.handoff_lanes 2", "sm config routes --restart",
    "sm --instance=demo mcp-config chief", "ls; sm mcp-config chief | cat",
    "cat current/private", "sm status && cat ../config.toml", "cat ../mcp-chief.json",
    "cat ../diagnostic-tokens.toml",
    "git -C current log -- private", "git -C current show HEAD -- ../../config.toml",
])
def test_obvious_writes_and_credentials_are_refused(shell, command):
    assert shell(command).action == "deny"
    assert shell(command, allowed_domains=["example.org"]).action == "deny"


def test_no_unsandboxed_retry_or_hard_link_to_role_credentials(shell, instance):
    home, _ = instance
    assert shell("ls", dangerouslyDisableSandbox=True).action == "deny"
    # A new link in a readable directory after startup must also stop arbitrary programs.
    (home / "chief-code/memory/link").hardlink_to(home / "config.toml")
    assert shell("python -m pytest").action == "deny"


@pytest.mark.parametrize("link", ["hardlink", "symlink"])
def test_launch_refuses_to_write_a_bearer_through_a_link(instance, monkeypatch, link):
    home, _ = instance
    target = home / "chief-code/memory/untrusted"
    target.write_text("untouched")
    destination = home / "mcp-chief.json"
    if link == "hardlink":
        destination.hardlink_to(target)
    else:
        destination.symlink_to(target)
    monkeypatch.setattr(cli, "_interactive", lambda argv: pytest.fail("Unexpected chief launch"))
    assert cli.main(["-i", "demo", "chief"]) == 1
    assert target.read_text() == "untouched"
    assert not list(home.glob(".chief-*"))


def hook(launch, tool, tool_input, **overrides):
    entry, = [item for item in launch.settings["hooks"]["PreToolUse"] if re.fullmatch(item["matcher"], tool)]
    event = {"agent_type": "chief", "session_id": launch.session.id, "cwd": str(launch.cwd),
             "tool_name": tool, "tool_input": tool_input, **overrides}
    return subprocess.run(shlex.split(entry["hooks"][0]["command"]), text=True,
                          capture_output=True, input=json.dumps(event))


@pytest.mark.parametrize("hosted", [False, True])
@pytest.mark.parametrize("tool", ["Bash", "Monitor"])
def test_auto_mode_requires_approval_for_extra_hosts(instance, hosted, tool):
    home, cfg = instance
    launch = cli.chief_launch_config(cfg, home, hosted=hosted)
    assert launch.permission_mode == "auto"

    def check(domains, **options):
        # A subprocess or redirect can contact hosts absent from the command text.
        args = {"command": "make test", "allowed_domains": domains, **options}
        result = hook(launch, tool, args, permission_mode="auto")
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)["hookSpecificOutput"]

    for domains in ([], ["pypi.org", "files.pythonhosted.org"]):
        assert check(domains)["permissionDecision"] == "allow"
    extra = ["pypi.org", "pypi.org.example.com", "*.example.org:443"]
    question = check(extra)
    assert question["permissionDecision"] == "ask"
    assert all(host in question["permissionDecisionReason"] for host in extra[1:])
    assert check(extra, dangerouslyDisableSandbox=True)["permissionDecision"] == "deny"
    assert check(extra, command="git push")["permissionDecision"] == "deny"
    assert check(extra, command="sm mcp-config chief")["permissionDecision"] == "deny"
    assert check("example.org")["permissionDecision"] == "deny"
    assert check(["host\nother"])["permissionDecision"] == "deny"


@pytest.mark.parametrize("hosted", [False, True])
def test_launch_and_read_recovery_match_surface(instance, hosted):
    from shape_manipulator.chief_launch import SessionCheck

    home, cfg = instance
    (home / "handins").symlink_to(home.parent)
    launch = cli.chief_launch_config(cfg, home, hosted=hosted)
    hints = [SessionCheck("running").recovery(launch.session.id, home.name, hosted=hosted)]
    start = launch.settings["hooks"]["SessionStart"][0]["hooks"][-1]["command"]
    hints.append(subprocess.check_output(shlex.split(start), input='{"hook_event_name":"SessionStart"}', text=True))
    hints.append(hook(launch, "Read", {}, agent_type="unknown").stderr)

    def refused(folder):
        result = hook(launch, "Read", {"file_path": str(folder / "note")})
        assert result.returncode == 2
        hints.append(result.stderr)

    refused(home / "handins")
    rex = chief_reads.REX_UPLOADS.expanduser()
    refused(rex)
    rex.mkdir(parents=True)
    refused(rex)
    for hint in hints:
        if hosted:
            assert "next idle point" in hint and "--continue" not in hint and "claude stop" not in hint
        else:
            assert "chief --continue" in hint


@pytest.mark.parametrize("repo", [True, False])
def test_shell_settings_and_read_scope(instance, repo, monkeypatch):
    home, cfg = instance
    if repo:
        cfg.project.update(repo_path=str(home.parent / "main checkout"), worktree_root=str(home.parent / "packets"))
    monkeypatch.setenv("GITHUB_TOKEN", "secret-argument")
    cfg.agents["shaper"] = ["example", "secret-argument"]
    rex = Path.home() / "Library/Application Support/rex/uploads"
    rex.mkdir(parents=True)
    with chief_copy.scratch(cfg, home, None) as scratch, chief_config.listen(home) as endpoint:
        launch = cli.chief_launch_config(cfg, home, prepare_uploads=True, scratch=scratch, read_socket=endpoint)
        settings = launch.settings
        assert "secret-argument" not in str(settings)
        assert not any(token in str(settings) for token in cfg.tokens.values())
        sandbox = settings["sandbox"]
        assert sandbox["enabled"] and sandbox["failIfUnavailable"] and sandbox["autoAllowBashIfSandboxed"]
        assert not sandbox["allowUnsandboxedCommands"] and not sandbox["excludedCommands"]
        assert {"name": "GITHUB_TOKEN", "mode": "deny"} in sandbox["credentials"]["envVars"]
        assert sandbox["network"] == {"allowUnixSockets": [endpoint],
                                      "allowedDomains": ["pypi.org", "files.pythonhosted.org"],
                                      "deniedDomains": ["github.com", "*.github.com"]}
        fs = sandbox["filesystem"]
        perms = settings["permissions"]
        assert "Bash(sm mcp-config *)" in perms["deny"]
        assert perms["blockReadsOutsideWorkingDirectories"] and perms["blockWritesOutsideWorkingDirectories"]
        memory = chief_copy.memory_dir(home)
        workspace = memory.parent
        assert set(fs["allowWrite"]) == {str(memory), *(str(scratch / name) for name in ("work", "cache", "tmp"))}
        assert str(scratch) in fs["allowRead"]
        assert str(launch.cwd) in fs["denyWrite"] and str(scratch / "work/.git") in fs["denyWrite"]
        assert {str(workspace / path) for path in (*chief_copy.CHECKOUT_SLOTS, "current")} <= set(fs["denyWrite"])
        assert (str(workspace / ".checkout-a") in fs["denyRead"]) == (not repo)
        if repo:
            assert {cfg.project["repo_path"], cfg.project["worktree_root"]} <= set(fs["denyWrite"])
            assert cfg.project["repo_path"] not in fs["allowRead"]
            assert {str(workspace / path) for path in chief_copy.CHECKOUT_SLOTS} <= set(fs["allowRead"])
        else:
            assert str(home / "worktrees") in fs["denyWrite"]
        for action in ("Read", "Write"):
            denied = set(fs["deny" + action])
            assert {str(home / "config.toml"), str(launch.mcp_path), str(home.parent / "*/mcp-*.json"),
                    str(home / "runs/*.mcp.json"), str(cfg.db_path), str(cfg.db_path) + "-wal",
                    str(cfg.db_path) + "-shm", str(home / "commands.jsonl")} <= denied
            assert denied.isdisjoint(fs["allow" + action])
        uploads = Path.home() / ".claude/uploads" / launch.session.id
        handins = home / "handins"
        grants = {uploads, rex, handins, memory, home / "conversation-notes" / ("chief-" + launch.session.id)}
        if repo:
            grants.update(workspace / name for name in (*chief_copy.CHECKOUT_SLOTS, "current"))
        assert set(perms["additionalDirectories"]) == set(map(str, grants))
        assert {str(home / name) for name in ("runs", "locks", "shaper-code", "commands.jsonl.1")} <= set(fs["denyWrite"])
        assert {"~/.claude/uploads", str(chief_reads.REX_UPLOADS), str(handins)} <= set(fs["denyWrite"])
        assert f"Edit(/{handins}/**)" in perms["deny"]


@pytest.mark.parametrize("name", [".shell", ".shell/current", ".shell/memory", ".checkout-b"])
def test_shell_refuses_redirected_launch_paths(instance, name):
    home, _ = instance
    path = home / "chief-code" / name
    if path.exists() or path.is_symlink():
        path.rename(path.with_suffix(".saved"))
    path.symlink_to(home)
    with pytest.raises(ValueError):
        chief_copy.prepare_shell(home, with_code=True)


@pytest.mark.parametrize("hosted", [False, True])
@pytest.mark.parametrize("repo", [False, True])
def test_shell_writes_only_memory_in_workspace(instance, hosted, repo):
    home, cfg = instance
    workspace = home / "chief-code"
    if repo:
        cfg.project["repo_path"] = str(home.parent / "project")
        chief_copy.prepare_shell(home, with_code=True)
    current = workspace / "current"
    current.symlink_to(".checkout-a")
    launch = cli.chief_launch_config(cfg, home, hosted=hosted)
    fs = launch.settings["sandbox"]["filesystem"]
    # Include Claude's implicit grants as well as the explicit ones. A write
    # deny covers the whole subtree, even below a more specific write grant.
    roots = [launch.cwd, *map(Path, launch.settings["permissions"]["additionalDirectories"]),
             *map(Path, fs["allowWrite"])]
    denied = [Path(p).expanduser() for p in fs["denyWrite"]]

    def writable(path):
        return (any(path.is_relative_to(p) for p in roots)
                and not any(path.is_relative_to(p) for p in denied))

    memory = chief_copy.memory_dir(home)
    assert (launch.cwd / "memory").resolve() == memory
    assert str(memory / ".claude") in fs["denyWrite"]
    assert writable(memory / "x.md") and writable(memory / "topic/note.md")
    assert not writable(workspace) and not writable(launch.cwd / "new")
    for name in ("future", ".hidden", "memory-old", "current", *chief_copy.CHECKOUT_SLOTS):
        assert not writable(workspace / name)
        assert not writable(workspace / name / "new")
    for slot in chief_copy.CHECKOUT_SLOTS:
        current.unlink()
        current.symlink_to(slot)
        target = (launch.cwd / "current/new").resolve()
        assert target == workspace / slot / "new" and not writable(target)
        for tool in ("Edit", "Write"):
            assert hook(launch, tool, {"file_path": str(current / "new")}).returncode == 2
        if repo:
            for tool, args in (("Read", {"file_path": str(current / "new")}),
                               ("Grep", {"path": str(current), "pattern": "new"})):
                result = hook(launch, tool, args, agent_type="investigator", agent_id="child")
                assert result.returncode == 0, result.stderr


def test_memory_grant_is_literal_for_glob_characters(instance):
    home, cfg = instance
    unusual = home.parent / "project[ab]"
    launch = cli.chief_launch_config(cfg, unusual)
    memory = str(chief_copy.memory_dir(unusual))
    assert memory in launch.settings["permissions"]["additionalDirectories"]
    assert memory not in launch.settings["sandbox"]["filesystem"]["allowWrite"]


def test_main_agent_shell_and_file_hooks(instance):
    home, cfg = instance
    launch = cli.chief_launch_config(cfg, home, prepare_uploads=True)
    (launch.cwd / "memory/link").symlink_to(home / "config.toml")
    launch.mcp_path.write_text("private")
    attachment = home / "handins/data.json"
    attachment.write_text("{}")
    for tool in ("Edit", "Write"):
        assert hook(launch, tool, {"file_path": str(attachment)}).returncode == 2

    for tool in ("Bash", "Monitor"):
        for command, decision in (
            ("rm memory/x.md", "allow"),
            ("sm --version; ls /site-packages | grep -i shape", "allow"),
            ('cd "$SM_CHIEF_SCRATCH" && uv run pytest -q', "allow"),
            ("sm -i demo status", "allow"), ("git -C current log --graph -10", "allow"),
            ("cat memory/link", "deny"), ("sm config policy.chief_shell false", "deny"),
            ("sm mcp-config chief", "deny"), ("sm decide xx go", "deny"), ("git push", "deny"),
        ):
            result = hook(launch, tool, {"command": command})
            assert result.returncode == 0, result.stderr
            output = json.loads(result.stdout)["hookSpecificOutput"]
            assert output["hookEventName"] == "PreToolUse" and output["permissionDecision"] == decision
        for agent in ("investigator", "chief"):
            assert hook(launch, tool, {"command": "ls"}, agent_type=agent, agent_id="child").returncode == 2

    (launch.cwd / "memory/hard").hardlink_to(home / "config.toml")
    for path in (home / "config.toml", launch.cwd / "memory/link", launch.cwd / "memory/hard"):
        for tool in ("Read", "Edit", "Write"):
            assert hook(launch, tool, {"file_path": str(path)}).returncode == 2
        assert hook(launch, "Grep", {"path": str(path), "pattern": "chief"}).returncode == 2
    assert hook(launch, "Grep", {"path": "memory", "pattern": "chief"}).returncode == 2


def test_installed_sm_read_paths(instance, tmp_path, monkeypatch):
    home, cfg = instance
    uv = tmp_path / "uv"
    tool = uv / "tools/shape-manipulator"
    base = uv / "python/cpython-3.12.16"
    alias = base.with_name("cpython-3.12")
    intermediate = base.with_name("current")
    for folder in (tool, base, uv / "tools/other", uv / "python/cpython-3.13"):
        (folder / "bin").mkdir(parents=True)
    (base / "bin/python3.12").touch()
    intermediate.symlink_to(base.name)
    alias.symlink_to(intermediate.name)
    python = tool / "bin/python"
    python.symlink_to("../../../python/cpython-3.12/bin/python3.12")
    sm = tool / "bin/sm"
    sm.touch(mode=0o755)
    monkeypatch.setenv("PATH", str(sm.parent))
    monkeypatch.setattr(sys, "prefix", str(tool))
    monkeypatch.setattr(sys, "base_prefix", str(base))
    monkeypatch.setattr(sys, "executable", str(python))

    def reads(hosted):
        launch = cli.chief_launch_config(cfg, home, hosted=hosted)
        paths = list(map(Path, launch.settings["sandbox"]["filesystem"]["allowRead"]))
        assert not any(path in uv.parents for path in paths)
        return paths

    paths = reads(False)
    assert paths == reads(True)
    assert {path for path in paths if path.is_relative_to(uv)} == {tool, base, alias, intermediate, sm}
    assert len(paths) == len(set(paths))
    # A subsequent launch can have a direct interpreter and no aliases.
    python.unlink()
    python.symlink_to(base / "bin/python3.12")
    alias.unlink()
    intermediate.unlink()
    assert reads(False) == [path for path in paths if path not in (alias, intermediate)]


@pytest.fixture
def installed_sm(tmp_path, monkeypatch):
    """A uv-style console script and venv using the test runner's packages."""
    tool = tmp_path / "tools/shape-manipulator"
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    alias = tmp_path / "python" / f"cpython-{version}"
    alias.parent.mkdir()
    alias.symlink_to(Path(sys.base_prefix).resolve())
    python = tool / "bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(alias / Path(sys.executable).resolve().relative_to(alias.resolve()))
    (tool / "pyvenv.cfg").write_text(f"home = {alias}/bin\ninclude-system-site-packages = false\n")
    packages = Path(f"lib/python{version}/site-packages")
    (tool / packages).parent.mkdir(parents=True)
    (tool / packages).symlink_to(Path(sys.prefix) / packages)
    sm = tool / "bin/sm"
    sm.write_text(f"#!{python}\nfrom shape_manipulator.cli import main\nraise SystemExit(main())\n")
    sm.chmod(0o755)
    entry = tmp_path / "bin/sm"
    entry.parent.mkdir()
    entry.symlink_to(sm)
    monkeypatch.setenv("PATH", str(entry.parent) + os.pathsep + os.environ["PATH"])
    return python, alias


def test_installed_sm_in_macos_sandbox(instance, tmp_path, monkeypatch, installed_sm):
    if sys.platform != "darwin":
        pytest.skip("requires macOS sandbox-exec")

    home, cfg = instance
    python, alias = installed_sm
    with chief_config.listen(home) as endpoint:
        with monkeypatch.context() as installed:
            installed.setattr(sys, "executable", str(python))
            installed.setattr(sys, "prefix", str(python.parent.parent))
            launch = cli.chief_launch_config(cfg, home, read_socket=endpoint)
        # Match Claude's Seatbelt read rules for a denied home with literal exceptions.
        # Keep the test runner's packages and the system runtime outside that home.
        sandbox = launch.settings["sandbox"]
        reads = sandbox["filesystem"]["allowRead"]
        socket, = sandbox["network"]["allowUnixSockets"]
        profile = [
            "(version 1)", "(allow default)", "(deny file-write*)", "(deny network*)",
            "(allow system-socket (socket-domain AF_UNIX))",
            f"(allow network-outbound (remote unix-socket (subpath {json.dumps(socket)})))",
            f"(deny file-read* (subpath {json.dumps(str(tmp_path))}))",
            "(allow file-read-metadata (vnode-type DIRECTORY))",
        ]
        # Never fall through to a different sm on PATH if this one cannot start.
        env = {**os.environ, **launch.settings["env"], "PATH": str(tmp_path / "bin")}

        def run(paths, *command):
            grants = [f"(allow file-read* (subpath {json.dumps(path)}))" for path in paths if "*" not in path]
            return subprocess.run(["/usr/bin/sandbox-exec", "-p", "\n".join(profile + grants), *command],
                                  env=env, cwd=launch.cwd, capture_output=True, text=True, timeout=15)

        probe = run(reads, "/usr/bin/true")
        if "sandbox_apply: Operation not permitted" in probe.stderr:
            pytest.skip("macOS refused a nested sandbox-exec. Run this test outside the agent sandbox.")
        assert probe.returncode == 0, probe.stderr

        # The same entry point must fail when only the alias grant is removed.
        assert run([p for p in reads if p != str(alias)], "/bin/sh", "-c", "sm --version").returncode != 0
        for command, expected in [
            ("sm --version", "sm "), ("sm status", "demo: 0 ideas"),
        ]:
            result = run(reads, "/bin/sh", "-c", command)
            assert result.returncode == 0, result.stderr
            assert expected in result.stdout


def test_shell_reads_live_state_without_granting_writes(instance, tmp_path, monkeypatch, capsys, installed_sm):
    home, cfg = instance
    config.init(home.parent / "delta/config.toml", project_name="delta")
    monkeypatch.chdir(tmp_path)
    launches = []

    def interactive(argv):
        settings = json.loads(argv[argv.index("--settings") + 1])
        env = {**os.environ, **settings["env"]}
        endpoint = env[chief_config.SOCKET_ENV]
        work = Path(env["SM_CHIEF_SCRATCH"])
        launches.append((Path(endpoint), work.parent))
        assert Path(endpoint).is_socket() and work.is_dir()
        assert not any(work.iterdir())
        (work / "output").touch()

        def sm(*args, code=0):
            result = subprocess.run(["sm", *args], text=True, env=env, capture_output=True, timeout=15)
            assert result.returncode == code, result.stderr
            assert not any(token in result.stdout + result.stderr for token in cfg.tokens.values())
            return result.stderr if code else result.stdout

        assert sm("--version").startswith("sm ")
        assert "demo: 0 ideas" in sm("status")
        assert "chief shell" in sm("record-chief", code=2)
        assert cli.main(["-i", "demo", "add", "from outside the shell"]) == 0
        assert "demo: 1 idea" in sm("-i", "demo", "status")
        assert "demo: 1 idea" in sm("-i", "dem", "status")
        assert json.loads(sm("status", "--json"))["through_seq"] == 1
        with closing(Store(cfg.db_path)) as store:
            assert store.get_cursor("chief:status") == 0
        assert [row["caller"] for row in command_log.recent(home, "status", 10)] == ["chief"] * 4
        settings = sm("config")
        assert "policy.chief_shell = true" in settings and "policy.chief_permission_mode = auto" in settings
        assert cli.main(["-i", "demo", "config", "policy.handoff_lanes", "2"]) == 0
        assert sm("--instance=dem", "config", "policy.handoff_lanes") == "policy.handoff_lanes = 2 (saved)\n"
        for args in (("mcp-config", "chief"), ("call", "status", "--role", "shaper"), ("-i", "other", "status"),
                     ("-i", "del", "status"), ("-i", "d", "status"), ("add", "idea"), ("init", "demo", "--force"),
                     ("call", "pr_read"), ("config", "policy.chief_shell", "false"), ("decide", "hx", "go")):
            assert "chief shell" in sm(*args, code=2)
        # Even a direct client of the only socket available to arbitrary programs can only read.
        before = (home / "config.toml").read_bytes()
        for args in (["config", "service.runbook", "--clear"], ["config", "service.runbook", "ops/app.toml"],
                     ["config", "routes.light", "--clear"], ["config", "policy.chief_shell", "--restart"],
                     ["config", "--all-instances"], ["config", "implementer.model", "--clear-override"],
                     ["-idemo", "config", "merge_policy", "auto"], ["config", "roles.chief"],
                     ["mcp-config", "chief"], ["call", "intake_add", "text=hidden"], ["dispatch"], ["upgrade"]):
            assert chief_config.request(endpoint, args) == 2
        assert before == (home / "config.toml").read_bytes()
        with closing(Store(cfg.db_path)) as store:
            assert store.max_seq() == 1
        captured = capsys.readouterr()
        assert not any(token in captured.out + captured.err for token in cfg.tokens.values())
        return 0

    monkeypatch.setattr(cli, "_interactive", interactive)
    assert cli.main(["-i", "demo", "chief"]) == 0
    assert len(launches) == 1 and all(not path.exists() for path in launches[0])
    assert "caller" not in command_log.recent(home, "chief", 1)[0]


def test_chief_settings_tool_is_separate_from_shell_and_supports_restart(instance, tmp_path, monkeypatch):
    home, cfg = instance
    other = home.parent / "other"
    config.init(other / "config.toml", project_name="other")
    codex = tmp_path / "codex"
    codex.write_text(f"#!{sys.executable}\n" + """
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    if "id" in msg:
        result = {"data": [{"model": "demo", "defaultReasoningEffort": "high",
                            "supportedReasoningEfforts": [{"reasoningEffort": "high"}]}]}
        if msg["method"] == "config/read":
            result = {"config": {arg.split("=", 1)[0]: json.loads(arg.split("=", 1)[1])
                                 for arg in sys.argv if arg.startswith(("notify=", "developer_instructions=",
                                     "instructions=", "model_instructions_file=", "experimental_compact_prompt_file="))}}
        print(json.dumps({"id": msg["id"], "result": result}), flush=True)
""")
    codex.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    path = home / "config.toml"
    with config.edit_config(path) as doc:
        doc["implementer"] = {"model": "first", "reasoning_effort": "high", "service_tier": "default"}

    async def exercise(endpoint):
        launch = cli.chief_launch_config(cfg, home, read_socket=endpoint)
        definition = json.loads(launch.flags["agents"])["chief"]
        server, = definition["mcpServers"]
        params = StdioServerParameters(**server["chief_settings"], env={**os.environ, **launch.settings["env"]})
        async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
            await client.initialize()
            change, = (await client.list_tools()).tools
            assert change.name == "change" and change.meta["anthropic/requiresUserInteraction"] is True

            async def run(*args, code=0):
                result = await client.call_tool("change", {"args": args})
                assert not result.is_error, result.content
                data = json.loads(result.content[0].text)
                assert data["exit_code"] == code, data
                assert not any(token in str(data) for token in cfg.tokens.values())
                return data["stdout"] + data["stderr"]

            for args in (("roles.chief",), ("mcp-config", "chief"), ("--all-instances", "merge_policy", "auto")):
                await run(*args, code=2)
            before = path.read_bytes()
            assert "effort guide" in await run("implementer.model", "unknown", code=1)
            assert "auto or manual" in await run("policy.chief_permission_mode", "default", code=1)
            assert before == path.read_bytes()
            assert "manual" in await run("policy.chief_permission_mode", "manual")
            assert config.load(path).policy["chief_permission_mode"] == "manual"
            assert "sonnet" in await run("policy.shaper_model", "sonnet")
            assert config.load(path).role_settings("shaper").model == "sonnet"
            assert "Available agents: claude" in await run("policy.chief_agent", "codex", code=1)
            assert "first" in await run("policy.research_thread_model")
            await run("implementer.model", "gpt-6.3-astra", "--offline")
            assert "implementer.model = gpt-6.3-astra" in await run("implementer.model")
            assert "first" in await run("policy.research_thread_model")
            assert "Valid efforts: high" in await run("policy.research_thread_model", "demo", "--effort", "low", code=1)
            assert "demo (effort: high)" in await run("policy.research_thread_model", "demo")
            assert "high" in await run("policy.research_thread_effort")
            assert config.load(path).implementer["model"] == "gpt-6.3-astra"
            assert "service.runbook = ops/app.toml" in await run("service.runbook", "ops/app.toml")
            assert config.load(path).service_runbook == "ops/app.toml"
            assert "(unset)" in await run("service.runbook", "--clear")
            assert config.load(path).service_runbook is None
            for name, value in (("max_pending_proposals", "none"), ("build_bias_hours", "0"),
                                ("shaper_quiet_minutes", "45"), ("shaper_min_spacing_minutes", "10"),
                                ("shape_on_request", "false"), ("hold_revisit_days", "7"),
                                ("hold_safety_net_days", "20")):
                key = f"policy.{name}"
                assert await run(key, value) == f"{key} = {value} (saved)\n"
                assert await run(key) == f"{key} = {value} (saved)\n"
            key = "policy.handoff_lanes"
            assert await run(key, "3") == f"{key} = 3 (saved)\n"
            assert "review" in await run("merge_policy", "auto", code=1)
            assert "not managed" in await run(key, "1", "--restart", code=1)
            assert "1 (default)" in await run(key, "--clear")
            assert "handoff_lanes" not in config.load(path).saved_policy
            assert await run("merge_policy", "auto") == "project.merge_policy = auto\n"
            assert not command_log.recent(other, None, 20)
            assert command_log.recent(home, "config", 1)[0]["caller"] == "chief"
            with config.edit_config(path) as doc:
                doc["implementer"]["model"] = cfg.tokens["chief"]
            assert (await run("implementer.model")).splitlines()[0] == "implementer.model = [redacted]"

    with chief_config.listen(home) as endpoint:
        asyncio.run(exercise(endpoint))
    saved = config.load(path)
    assert saved.merge_policy == "auto" and saved.tokens == cfg.tokens


@pytest.mark.parametrize("hosted", [False, True])
def test_notes_grant_on_launch_and_resume(instance, hosted):
    from shape_manipulator.chief_launch import Session

    home, cfg = instance
    first = cli.chief_launch_config(cfg, home, hosted=hosted, prepare_uploads=True)
    notes = home / "conversation-notes" / ("chief-" + first.session.id) / "notes.md"
    assert "Append in order" in first.prompt and str(notes) in str(first.settings)
    write = hook(first, "Write", {"file_path": str(notes)})
    assert json.loads(write.stdout)["hookSpecificOutput"]["permissionDecision"] == "allow"
    notes.write_text("first entry")
    resumed = cli.chief_launch_config(cfg, home, hosted=hosted, prepare_uploads=True,
                                      session=Session.select(home, resume=first.session.id))
    assert hook(resumed, "Read", {"file_path": str(notes)}).returncode == 0
    edit = hook(resumed, "Edit", {"file_path": str(notes)})
    assert json.loads(edit.stdout)["hookSpecificOutput"]["permissionDecision"] == "allow"
    other = cli.chief_launch_config(cfg, home, prepare_uploads=True)
    assert hook(other, "Edit", {"file_path": str(notes)}).returncode == 2
