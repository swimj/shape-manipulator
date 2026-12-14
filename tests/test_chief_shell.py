"""Exercise the actual shell hook and the sm environment from a chief launch."""

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from shape_manipulator import chief_config, chief_copy, chief_reads, chief_shell, cli, command_log, config


@pytest.fixture
def instance(tmp_path, isolated_root, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    home = isolated_root / "demo"
    cfg, _ = config.init(home / "config.toml", project_name="demo")
    chief_copy.prepare_memory(home)
    return home, cfg


@pytest.fixture
def shell(tmp_path):
    cwd = tmp_path / "chief-code"
    checkout = cwd / ".checkout-a"
    checkout.mkdir(parents=True)
    (cwd / "current").symlink_to(checkout)
    (cwd / "memory").mkdir()
    (checkout / "README").touch()
    (checkout / "link").symlink_to(tmp_path / "outside")
    (tmp_path / "linked").touch()
    (checkout / "hard").hardlink_to(tmp_path / "linked")
    (tmp_path / "config.toml").touch()
    (checkout / "private").symlink_to(tmp_path / "config.toml")
    scope = chief_reads.ReadScope(cwd / "memory", cwd, cwd / "current", None, None, False)

    def check(command):
        event = {"cwd": str(cwd), "tool_input": {"command": command}}
        return chief_shell.permission_decision(event, scope)

    return check


@pytest.mark.parametrize(("command", "reason"), [
    ("ls | wc", "|"), ("ls || pwd", "||"), ("pwd; ls", ";"), ("pwd & ls", "&"),
    ("ls >> file", ">>"), ("cat < file", "<"), ("pwd\nls", r"\n"),
    ("cat $(pwd)", "$("), ("(pwd)", "("), ("ls $HOME", "$"), ("ls *", "*"),
    ("ls &&", "&&"), ("&& ls", "&&"), ("ls && && pwd", "&&"),
    ("ls 'x && y'", "&&"), ("ls 'x", "quote"), ("", "empty"),
    ("touch marker", "touch"), ("git alias", "git alias"), ("grep -R abc current", "-R"),
    ("ls ~", "~"), ("cat =ls", "="), ("grep =ls current/README", "expand"),
    ("sm add ~user", "expand"), ("sm -i demo handoff --attach file", "sm handoff"),
    ("cat current/hard", "hard link"), ("rg word current", "hard link"),
    ("ls && git -C current diff -- hard", "hard link"),
    ("git -C current diff README", "Use --"), ("git show HEAD:file", "HEAD:file"),
    ("git diff -- memory current", "recursively"),
    ("touch marker && pwd", "touch"), ("ls && touch marker && pwd", "touch"),
    ("ls && git log --oneline -3 | head", "|"),
])
def test_shell_approval_reason(shell, command, reason):
    decision = shell(command)
    assert decision.action == "ask"
    assert reason in decision.reason
    assert "The chief can read" not in decision.reason


@pytest.mark.parametrize(("command", "path"), [
    ("cat ../outside", "../outside"),
    ("ls && cat current/link", "current/link"),
    ("git -C current diff -- link", "link"),
    ("git -C current show HEAD -- ../../outside", "../../outside"),
    ("git log --oneline -- /etc/passwd", "/etc/passwd"),
])
def test_shell_path_reason(shell, command, path, tmp_path):
    decision = shell(command)
    assert decision.action == "ask"
    assert path in decision.reason
    assert f"The chief can read files under {tmp_path / 'chief-code'}" in decision.reason


def test_shell_checks_all_paths_and_commands_for_credentials(shell):
    for command in ("cat current/hard current/private", "ls ../outside && cat current/private",
                    "git -C current log -- private", "git -C current show HEAD -- ../../config.toml"):
        assert shell(command) == chief_shell.Decision("deny", "The chief cannot read role credentials.")


@pytest.mark.parametrize("git", ["git", "git -C current"])
@pytest.mark.parametrize(("args", "rule"), [
    ("log --oneline -3", "log --oneline *"), ("log -n 10 --stat", "log -n *"),
    ("log -23 --name-status", "log -2*"), ("log --stat", "log --stat *"),
    ("show --oneline HEAD", "show --oneline *"), ("show --stat HEAD", "show --stat *"),
    ("show HEAD~1", "show HEAD*"), ("show --name-only abc1234", "show --name-only *"),
    ("diff --name-only", "diff --name-only *"), ("diff --name-status", "diff --name-status *"),
    ("diff --stat", "diff --stat *"), ("diff -- src/file.py", "diff -- *"),
    ("status --short", "status --short *"), ("status --short -- 'two words'", "status --short *"),
])
def test_git_reads_defer_to_matching_claude_rule(shell, git, args, rule):
    assert f"Bash({git} {rule})" in chief_shell.ALLOW
    assert shell(f"{git} {args}") is None
    assert shell(f"ls current/ && {git} {args} && pwd") is None


def test_published_git_revisions_and_paths(shell):
    for revision in ("abc1234", "01234567"):
        assert f"Bash(git -C current show {revision[0]}*)" in chief_shell.ALLOW
        assert shell(f"git -C current show {revision}") is None
        assert shell(f"git -C current show {revision} --output=x").action == "ask"
    assert shell("git -C current diff HEAD~1 HEAD -- README") is None
    assert shell("git -C current status -- README") is None
    for git in ("git", "git -C current"):
        for command in ("status", "log", "show", "diff"):
            assert f"Bash({git} {command} *)" not in chief_shell.ALLOW


@pytest.mark.parametrize(("args", "flag"), [
    ("log --output=x", "--output"), ("diff --ext-diff", "--ext-diff"), ("show --textconv", "--textconv"),
    ("-c core.pager=cat log", "-c"), ("--exec-path=/tmp show", "--exec-path"),
    ("--git-dir=other log", "--git-dir"), ("--work-tree other status", "--work-tree"),
    ("-C elsewhere log", "-C"), ("-C current -C . log", "-C"), ("--paginate log", "--paginate"),
    ("-p log", "-p"), ("--config-env=alias.x=CMD log", "--config-env"),
    ("log -n --output=x", "--output"), ("log -n", "-n"), ("log -n 1x", "-n"),
    ("log -3x", "-3x"), ("diff -3", "-3"), ("status --stat", "--stat"),
    ("log --oneline -3 '--output=x'", "--output"), ("show HEAD --textconv", "--textconv"),
    ("diff --stat --ext-diff", "--ext-diff"), ("diff --name-only --output x", "--output"),
    ("diff --no-index a b", "--no-index"), ("show --stat -- --output=x", "--output"),
    ("log --name-status --format=%G", "--format"), ("log --stat --pretty=custom", "--pretty"),
    ("log -1 --show-signature", "--show-signature"), ("show --stat -Ofile", "-Ofile"),
])
def test_git_needs_approval_for_unlisted_options(shell, args, flag):
    for prefix in ("git", "ls && git -C current"):
        decision = shell(f"{prefix} {args}")
        assert decision.action == "ask"
        assert flag in decision.reason
        assert "The chief can read" not in decision.reason


@pytest.mark.parametrize("repo", [True, False])
def test_shell_approval_and_read_scope(instance, repo):
    home, cfg = instance
    if repo:
        cfg.project["repo_path"] = str(home.parent / "main checkout")
    rex = Path.home() / "Library/Application Support/rex/uploads"
    rex.mkdir(parents=True)
    cwd, argv, _ = cli.chief_command(cfg, home, prepare_uploads=True)
    settings = json.loads(argv[argv.index("--settings") + 1])
    permissions = settings["permissions"]
    sid = argv[argv.index("--session-id") + 1]
    uploads = Path.home() / ".claude/uploads" / sid
    other = uploads.parent / str(uuid4())
    other.mkdir()
    # An unconfigured instance can have a checkout left over from a previous launch.
    checkout = cwd / ".checkout-a"
    checkout.mkdir()
    (cwd / "current").symlink_to(checkout)
    (checkout / "README").write_text("published")
    (cwd / "memory/note").write_text("private")
    (cwd / "memory/link").symlink_to(home / "config.toml")
    (cwd / "memory/hard").hardlink_to(home / "config.toml")
    (home / "mcp-chief.json").write_text("private")
    handins = home / "handins"
    assert str(handins) in permissions["additionalDirectories"]
    assert f"Edit(/{handins}/**)" in permissions["deny"]
    assert str(handins) in settings["sandbox"]["filesystem"]["denyWrite"]
    (handins / "hin_example").mkdir()
    attachment = handins / "hin_example/data.json"
    attachment.write_text("{}")
    (uploads / "attachment").write_text("attached")
    (uploads / "link").symlink_to(other)
    (rex / "photo").touch()
    fs = settings["sandbox"]["filesystem"]
    assert {str(cwd / path) for path in (*chief_copy.CHECKOUT_SLOTS, "current")} <= set(fs["denyWrite"])
    if repo:
        assert cfg.project["repo_path"] in fs["denyWrite"]
    assert (str(checkout) in fs["denyRead"]) == (not repo)
    assert "Bash(sm mcp-config *)" in permissions["deny"]
    for action in ("Read", "Write"):
        assert str(home / "config.toml") in fs["deny" + action]
        assert str(home / "config.toml") not in fs["allow" + action]

    def check(tool, command, *, reason=None, folders=False, **overrides):
        hook, = [entry for entry in settings["hooks"]["PreToolUse"] if re.fullmatch(entry["matcher"], tool)]
        event = {"agent_type": "chief", "session_id": sid, "cwd": str(cwd),
                 "tool_name": tool, "tool_input": {"command": command}, **overrides}
        result = subprocess.run(shlex.split(hook["hooks"][0]["command"]), text=True,
                                capture_output=True, input=json.dumps(event))
        if result.returncode == 2:
            assert reason is None, result.stderr
            return "deny"
        assert result.returncode == 0, result.stderr
        if not result.stdout:
            assert reason is None, command
            return "normal checks"
        output = json.loads(result.stdout)["hookSpecificOutput"]
        assert output["hookEventName"] == "PreToolUse"
        if reason is not None:
            message = output["permissionDecisionReason"]
            assert reason in message, (command, message)
            assert ("The chief can read files under" in message) == folders, (command, message)
            if folders:
                # Claude's own outside-read warning can hide permissionDecisionReason.
                args = event["tool_input"]
                assert output["updatedInput"] == {**args, "description": f"{args['description']}\n{message}"}
            else:
                assert "updatedInput" not in output
        return output["permissionDecision"]

    for tool in ("Edit", "Write"):
        assert check(tool, "", tool_input={"file_path": str(attachment)}) == "deny"
    for path in (home / "config.toml", cwd / "memory/link", cwd / "memory/hard"):
        for tool in ("Read", "Edit", "Write"):
            assert check(tool, "", tool_input={"file_path": str(path)}) == "deny"
        assert check("Grep", "", tool_input={"path": str(path), "pattern": "chief"}) == "deny"
    assert check("Grep", "", tool_input={"path": "memory", "pattern": "chief"}) == "deny"

    for tool in ("Bash", "Monitor"):
        # No hook ever grants permission. A simple command must also match a
        # Claude allow rule, or pass Claude's built-in read-only analysis.
        for command in ("sm status", "sm -i demo work", "sm config policy.handoff_lanes 2", "ls -la memory", "cat memory/note",
                        "grep -n private memory/note", "tail -n 10 memory/note",
                        f"cat {attachment}", f"head {uploads}/attachment", f"wc -c {shlex.quote(str(rex / 'photo'))}"):
            assert check(tool, command) == "normal checks", command
            assert f"Bash({command.split()[0]} *)" in permissions["allow"]
        for command in ("ls", "cat current/README", "git status", "git -C current log", "git diff", "git show",
                        "git -C current log --oneline -3", "git -C current show --stat HEAD", "git diff --name-only",
                        "ls current/ && git -C current log --oneline -3"):
            assert check(tool, command) == ("normal checks" if repo else "ask"), command
        for command in (
            "touch marker", "sm status | tee marker", "sm status && touch marker", "sm status; touch marker",
            "sm status\ntouch marker", "sm status $(touch marker)", "sm status && (touch marker)",
            "sm status > marker", "cat memory/note >> marker", "git diff --output=marker", "rg --pre echo test",
            "ls ..", "rg token memory", "grep -R token memory", "grep -f../config.toml memory/note", "rg --follow secret",
            "ls ~/.ssh", f"grep token {other}/secret", f"cat {uploads}/link/secret", "cat $HOME/file",
            "cat /etc/hosts", "sm handoff --body-file ../config.toml",
        ):
            assert check(tool, command) == "ask", command
        for command in ("cat ../config.toml", f"cat memory/note {home}/config.toml", "cat memory/link",
                        "grep token memory/hard", "head ../mcp-chief.json", "sm status && cat memory/link",
                        "touch marker && cat ../mcp-chief.json"):
            assert check(tool, command, reason="The chief cannot read role credentials.") == "deny", command
        assert check(tool, "ls memory/ && git -C current log --oneline --output=x", reason="--output") == "ask"
        assert check(tool, "ls memory/ && touch marker", reason="touch") == "ask"
        args = {"command": "cat /etc/hosts", "description": "Check hosts", "timeout": 1000}
        assert check(tool, args["command"], reason="/etc/hosts", folders=True, tool_input=args) == "ask"
        assert check(tool, f"cat {uploads}/attachment", session_id=str(uuid4())) == "ask"
        assert check(tool, "sm status", agent_type="investigator", agent_id="child") == "deny"


def test_shell_sm_uses_live_state_without_role_credentials(instance):
    home, cfg = instance
    config.init(home.parent / "delta" / "config.toml", project_name="delta")
    cfg.policy["notify_command"] = ["example", "secret-argument"]
    cfg.agents["shaper"] = ["example", "secret-argument"]
    cwd, argv, _ = cli.chief_command(cfg, home)
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert "secret-argument" not in str(settings)
    assert not any(token in str(settings) for token in cfg.tokens.values())

    # The shell's sandbox denies the TOML. Make any attempt to load it fail
    # even on test hosts without Claude Code or a macOS sandbox.
    (home / "config.toml").unlink()
    env = {**os.environ, **settings["env"]}

    def sm(*args):
        return subprocess.run([sys.executable, "-I", "-m", "shape_manipulator.cli", *args],
                              cwd=cwd, env=env, text=True, capture_output=True)

    assert "demo: 0 ideas" in sm("status").stdout
    assert sm("add", "an idea").returncode == 0
    assert "demo: 1 idea" in sm("-i", "demo", "status").stdout
    assert "demo: 1 idea" in sm("-i", "dem", "status").stdout
    statuses = command_log.recent(home, "status", 10)
    assert [row["caller"] for row in statuses] == ["chief"] * 3
    assert "policy.chief_shell = true" in sm("config").stdout
    for args in (("mcp-config", "chief"), ("call", "status", "--role", "shaper"), ("-i", "other", "status"),
                 ("-i", "del", "status"), ("-i", "d", "status"),
                 ("config", "policy.chief_shell", "false"), ("init", "demo", "--force"), ("call", "pr_read")):
        result = sm(*args)
        assert result.returncode and not result.stdout and "chief shell" in result.stderr


def test_chief_config_live_edits_without_mcp(instance, tmp_path, monkeypatch):
    home, cfg = instance
    other = home.parent / "other"
    config.init(other / "config.toml", project_name="other")
    monkeypatch.chdir(tmp_path)
    endpoint = None

    def interactive(argv):
        nonlocal endpoint
        settings = json.loads(argv[argv.index("--settings") + 1])
        endpoint = settings["env"][chief_config.SOCKET_ENV]
        assert Path(endpoint).is_socket()
        assert settings["sandbox"]["network"] == {"allowUnixSockets": [endpoint]}

        def sm(*args, chief=True, code=0):
            env = {**os.environ, **settings["env"]} if chief else os.environ
            result = subprocess.run([sys.executable, "-I", "-m", "shape_manipulator.cli", *args],
                                    text=True, env=env, capture_output=True, timeout=15)
            assert result.returncode == code, result.stderr
            assert not any(token in result.stdout + result.stderr for token in cfg.tokens.values())
            return result.stderr if code else result.stdout

        # An edit from Justin's terminal after launch must be visible to the chief.
        key = "policy.handoff_lanes"
        sm("-i", "demo", "config", key, "2", chief=False)
        assert sm("config", key) == f"{key} = 2\n"
        assert sm("-i", "d", "config", key, "3") == f"{key} = 3\n"
        assert sm("config", key) == f"{key} = 3\n"
        assert "review" in sm("config", "merge_policy", "auto", code=1)
        rows = command_log.recent(home, "config", 20)
        assert [row.get("caller") for row in rows] == ["chief"] * 4 + [None]
        assert rows[0]["exit_code"] == 1 and rows[2]["exit_code"] == 0
        assert "own instance" in sm("config", "--all-instances", key, "1", code=2)
        assert "own instance" in sm("-i", "other", "config", key, "1", code=2)
        assert not command_log.recent(other, None, 20)
        assert config.load(home / "config.toml").handoff_lanes == 3
        # The normal --restart path saves even if no LaunchAgent is installed.
        assert "not managed" in sm("config", key, "1", "--restart", code=1)
        assert sm("config", key) == f"{key} = 1\n"
        assert sm("config", "merge_policy", "auto") == "project.merge_policy = auto\n"
        return 0

    monkeypatch.setattr(cli, "_interactive", interactive)
    assert cli.main(["-i", "demo", "chief"]) == 0
    assert not Path(endpoint).exists()
    saved = config.load(home / "config.toml")
    assert saved.merge_policy == "auto" and saved.tokens == cfg.tokens
    assert "caller" not in command_log.recent(home, "chief", 1)[0]


def test_chief_config_uses_catalog_and_rejects_private_requests(instance, tmp_path, monkeypatch, capsys):
    home, cfg = instance
    codex = tmp_path / "codex"
    codex.write_text(f"#!{sys.executable}\n" + """
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    if "id" in msg:
        result = {"data": [{"model": "demo", "defaultReasoningEffort": "high",
                            "supportedReasoningEfforts": [{"reasoningEffort": "high"}]}]}
        print(json.dumps({"id": msg["id"], "result": result}), flush=True)
""")
    codex.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    path = home / "config.toml"
    with config.edit_config(path) as doc:
        doc["implementer"] = {"model": "first", "reasoning_effort": "high", "service_tier": "default"}
    with chief_config.listen(home) as endpoint:
        def run(*args, code=0):
            assert chief_config.request(endpoint, list(args)) == code
            result = capsys.readouterr()
            return result.out + result.err

        # Even a direct socket client only has the CLI's public config keys.
        for args in (("roles.chief",), ("mcp-config", "chief"), ("--all-instances", "merge_policy", "auto")):
            run(*args, code=2)
        before = path.read_bytes()
        assert "Unsupported" in run("routes.light", "unknown", code=1)
        assert before == path.read_bytes()
        run("implementer.model", "demo")
        run("routes.light", "demo")
        assert '"reasoning_effort": "high"' in run("routes.light")
        assert config.load(path).implementer["model"] == "demo"
        run("routes.light", "--clear")
        assert "light" not in config.load(path).routes
        with config.edit_config(path) as doc:
            doc["implementer"]["model"] = cfg.tokens["chief"]
        assert run("implementer.model") == "implementer.model = [redacted]\n"
