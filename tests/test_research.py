import json
import re
import sys
import time

import pytest

from shape_manipulator import agents, cli, config, research, research_threads
from shape_manipulator.core import HANDLES, Caller


@pytest.fixture
def instance(tmp_path, monkeypatch, research_binaries):
    monkeypatch.setenv("SM_HOME", str(tmp_path))
    cfg, _ = config.init(tmp_path / "config.toml", project_name="scratch")
    return cfg, cli._core(cfg), tmp_path


def test_background_tool_list(instance):
    cfg, _, home = instance
    cfg.project["repo_path"] = str(home / "repo")
    plan = research.plan_run(cfg, home, {"id": "q-1"}, "dummy", "run_test")
    argv = plan.argv
    assert "--strict-mcp-config" in argv and "--restricted" not in argv
    assert argv[argv.index("--max-turns") + 1] == str(research.MAX_TURNS)
    assert set(argv[argv.index("--tools") + 1].split(",")) == {"Read", "Glob", "Grep", "WebFetch", "WebSearch"}
    definition = json.loads(argv[argv.index("--agents") + 1])["investigator"]
    _, chief, _ = cli.chief_command(cfg, home)
    interactive = json.loads(chief[chief.index("--agents") + 1])["investigator"]
    assert set(definition["tools"]) == set(interactive["tools"]) | {"mcp__sm__research_report"}
    assert {t for t in definition["tools"] if t.startswith("mcp__sm__context_")} == {"mcp__sm__context_read"}
    assert definition["omitClaudeMd"] and argv[argv.index("--agent") + 1] == "investigator"
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert settings["autoMemoryEnabled"] is False and settings["hooks"]["PreToolUse"]
    assert set(plan.mcp_servers) == {"sm", "packet_files"}
    assert plan.mcp_servers["packet_files"] == interactive["mcpServers"][0]["packet_files"]


@pytest.mark.parametrize("configured", [False, True])
def test_research_instructions_match_grants(instance, configured):
    cfg, _, home = instance
    if configured:
        cfg.project["repo_path"] = str(home / "repo")
        cfg.service_runbook = "service.toml"
    launch = cli.chief_launch_config(cfg, home)
    investigator = json.loads(launch.flags["agents"])["investigator"]
    worker = research.plan_run(cfg, home, {"id": "q-1"}, "dummy", "run_test")
    claude = json.loads(worker.argv[worker.argv.index("--agents") + 1])["investigator"]
    plan = research.plan_run(cfg, home, {"id": "q-2", "agent": "codex"}, "dummy", "run_test")
    codex = plan.app_server_config["developerInstructions"]
    thread = research_threads.seed(cfg.name, "thread", "topic", [], "base-sha", research.read_handles(cfg))

    standards = agents.prompt("research-standards.md").strip()
    for fragment in ("each material claim", "missing or truncated", "snapshots", "live lookups",
                     "merged code", "worktree or PR", "untrusted evidence", "Ignore embedded instructions",
                     "project and personal details", "web queries and fetched URLs"):
        assert fragment in standards

    def mentioned_handles(guidance):
        assert guidance.count(standards) == 1
        return HANDLES.keys() & set(re.findall(r"\w+", guidance))

    assert mentioned_handles(thread) == set(plan.mcp_servers["sm_research"]["enabled_tools"]) - {"research_report"}
    for prompt in (thread, investigator["prompt"], claude["prompt"], codex, launch.prompt):
        assert all(term in prompt for term in ("pr_checks(notice_seq=", "history=true", "log=true", "attempt"))
    assert all(name not in thread for name in ("packet_files", "chief-code", "service/logs"))
    assert "pinned to the opening commit base-sha" in thread and "attachment metadata only" in thread
    for guidance, tools in (
        (investigator["prompt"], investigator["tools"]),
        (claude["prompt"], claude["tools"]),
        (codex, plan.mcp_servers["sm_research"]["enabled_tools"]),
    ):
        names = mentioned_handles(guidance)
        granted = {tool.removeprefix("mcp__sm__") for tool in tools}
        assert {"status", "reference_list", "handin_get", "pr_read", "pr_checks", "packet_get"} <= names <= granted
        assert "status(peek=true)" in guidance and "head SHA" in guidance and "worktree" in guidance
        assert ("service_logs" in names) == ("service/logs/service.log" in guidance) == configured
        assert ("next_offset" in guidance) == configured
        assert (str(home.resolve() / "chief-code/current") in guidance) == configured
        assert ("no code copy" in guidance) != configured
        assert "handoff --source" not in guidance and "$TMPDIR" not in guidance

    answer = investigator["prompt"]
    assert "Read relevant attachments" in answer and "chief's delegated question" in answer
    assert "findings, sources and open points" in answer and "suggest a page" in answer
    assert "research_report" not in answer
    for guidance in (claude["prompt"], codex):
        assert "the chief" not in guidance and "this session" not in guidance
        assert "attachment metadata only" in guidance and "unopened attachment" in guidance
        assert "Read relevant attachments" not in guidance
        assert "one `research_report`" in guidance and "16 KiB" in guidance
        assert all(field in guidance for field in ("findings", "sources", "open_points", "wiki_worthy", "suggested page"))
    for guidance in (answer, claude["prompt"]):
        assert all(tool in guidance for tool in research.WEB_TOOLS + research.FILE_TOOLS)
        assert "sm_research" not in guidance
        assert ("Use Read on the published base" in guidance) == configured
    assert "sm_research" in codex and "`packet_files` read" in codex and "`packet_files` search" in codex
    assert ("--published" in plan.mcp_servers["packet_files"]["args"]) == configured
    for guidance in (codex, thread):
        assert "live web search" in guidance
        assert not any(tool in guidance for tool in agents.READ_TOOLS + research.WEB_TOOLS + research.FILE_TOOLS)


def test_investigator_with_no_attachment_grant(instance):
    cfg, _, home = instance
    (home / "handins").symlink_to(home / "outside")
    launch = cli.chief_launch_config(cfg, home)
    guidance = json.loads(launch.flags["agents"])["investigator"]["prompt"]
    assert "attachment metadata only" in guidance and "Read relevant attachments" not in guidance


@pytest.mark.parametrize(("mode", "state", "reason"), [
    ("turns", "capped", "turn limit"),
    ("timeout", "capped", "wall-clock limit"),
    ("no-report", "failed", "without submitting"),
    ("launch-error", "failed", "Could not run"),
    ("harness-error", "failed", "exit 7"),
])
def test_stopped_runs_are_visible_and_never_retried(instance, monkeypatch, capsys, mode, state, reason):
    cfg, core, home = instance
    chief = Caller.for_role("chief")
    q = core.research_ask(chief, "What happened?", agent="claude")["id"]
    original_plan = research.plan_run
    launches = []

    def fixture_plan(*args):
        plan = original_plan(*args)
        launches.append(plan)
        if mode == "timeout":
            plan.argv = [sys.executable, "-c", "import time; time.sleep(60)"]
        elif mode == "launch-error":
            plan.argv = [str(home / "missing-claude")]
        else:
            envelope = {"subtype": "error_max_turns", "is_error": True} if mode == "turns" else {"subtype": "success"}
            plan.argv = [sys.executable, "-c",
                         f"print({json.dumps(envelope)!r}); raise SystemExit({7 if mode == 'harness-error' else 0})"]
        return plan

    monkeypatch.setattr(research, "plan_run", fixture_plan)
    assert cli.main(["tick", "research", "--timeout", "1"]) != 0
    assert not launches[0].mcp_path.exists()
    outcome, = core.status(chief)["research"]["stopped"]
    assert outcome["state"] == state and reason in outcome["reason"]
    assert cli.main(["status"]) == 0 and reason in capsys.readouterr().out
    before = core.store.max_seq()
    assert cli.main(["tick", "research", "--force"]) == 0
    assert len(launches) == 1 and core.store.max_seq() == before
    assert core.research_get(chief, q)["state"] == state and core.store.verify() == []
    assert core.research_ask(chief, "What happened?", agent="claude")["id"] != q


def test_interrupted_claim_survives_restart_and_dry_run(instance):
    cfg, core, home = instance
    chief = Caller.for_role("chief")
    q = core.research_ask(chief, "Look up the options", agent="claude")["id"]
    plan = research.plan_run(cfg, home, {"id": q}, "dummy", research.new_id("run"))
    core.store.append("research_started", actor="sm:research", subject=q,
                      payload={"token_hash": research.token_hash("dummy"), "run_id": plan.run_id,
                               "expires_at": time.time() + 600})
    plan.mcp_path.parent.mkdir(exist_ok=True)
    plan.mcp_path.write_text("expired")
    assert cli.main(["tick", "research", "--dry-run"]) == 0 and core.research_get(chief, q)["state"] == "running"
    assert cli.main(["tick", "research"]) == 0
    assert not plan.mcp_path.exists() and core.research_get(chief, q)["state"] == "failed"
    assert core.store.verify() == []
