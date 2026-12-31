"""Public, read-only settings for the Mac client and timing notes for sm config."""

import hashlib
import json
import re
import subprocess
from pathlib import Path

from . import adapters, config, inspection, research

# The parser and the editor share these canonical keys.
CHIEF = "Hosted Chief reloads automatically after the turn and pending approvals finish."
CHIEF_LAUNCH = CHIEF + " Terminal chiefs pick up changes at launch or resume."
LAUNCHD = "Refresh LaunchAgents with sm install-launchd."
SHAPER_RULES = {
    "policy.max_hands_on": ("With an arc, pace new hands-on work immediately. "
                            "Enter a positive whole number or none for no limit."),
    "policy.max_pending_proposals": ("Enter a positive whole number or none for no limit. "
                                     "Applies to the next proposal. Waiting packets stay in place."),
    "policy.build_bias_hours": "Whole hours, 0 or more. Applies on the next shaping pass.",
    "policy.shape_on_request": "Use true or false. Applies on the next server write.",
    "policy.shaper_quiet_minutes": "Whole minutes, 0 or more. Applies on the next shaping check.",
    "policy.shaper_min_spacing_minutes": "Whole minutes, 0 or more. Applies on the next shaping check.",
    "policy.hold_revisit_days": "Positive whole days. Applies on the next hold or re-hold.",
    "policy.hold_safety_net_days": "Positive whole days. Applies on the next hold or re-hold with prerequisites.",
}
EDITABLE = {
    **SHAPER_RULES,
    "project.merge_policy": "At the next hand-off kickoff.",
    "project.context_path": ("Absolute path outside the instance and checkout. Defaults to <repo_path>-context. "
                             "Saving publishes there and updates an existing binding immediately."),
    "service.runbook": ("Path from the repository root. The server reads it on next use. "
                        "Hosted Chief reloads the tools when idle. Relaunch terminal chiefs. "
                        "Run sm install-launchd to add or retire the job."),
    "policy.worktree_limit": "Keep this many recent unarchived, unjoined hand-offs. Enter off to disable all worktree removal.",
    "policy.worktree_idle_days": "Positive whole days without thread or worktree activity. Enter off to keep joined and attached worktrees.",
    "policy.handoff_lanes": "When dispatch next claims work. Active turns finish.",
    "policy.chief_permission_mode": CHIEF_LAUNCH + " If auto is unavailable, Claude Code starts in manual.",
    "policy.chief_shell": CHIEF_LAUNCH,
    **{key: (CHIEF_LAUNCH if role == "chief" else "At the next run.") for key, (role, _) in config.ROLE_KEYS.items()},
    "policy.research_model": "At the next run. A model change uses its default unless you also set effort.",
    "policy.research_agent": "On the next research question. Queued questions keep their agent.",
    "policy.auto_answer_questions": "Default on. Turn off to leave new and queued project questions for review. Active runs finish.",
    "policy.research_thread_timeout_seconds": "For new threads. The first terminal join lifts the time limit.",
    "policy.research_thread_model": "For new Codex threads. Changing the model selects its default effort.",
    "policy.research_thread_effort": "For new Codex threads. Open threads keep their settings.",
    "implementer.model": "At the next shaping pass or packet kickoff.",
    "implementer.service_tier": "At the next packet kickoff.",
}


# Whether sm serve keeps the value at startup, independent of launchd.
# Index directly so a new public row cannot silently inherit a restart rule.
RESTART = {
    **dict.fromkeys((
        "project.name", "project.repo_path", "project.github", "project.base_branch", "project.worktree_root",
        "server.host", "server.port", "server.db_path", *(f"roles.{role}" for role in config.ROLES),
    ), True),
    **dict.fromkeys((
        "project.merge_policy", "project.context_path", "service.runbook",
        "implementer.model", "implementer.service_tier", "agents.implementer",
        "policy.handoff_lanes", "policy.worktree_limit", "policy.worktree_idle_days",
        "policy.chief_permission_mode", "policy.chief_shell", "policy.sync_interval_days",
        "policy.hold_revisit_days", "policy.hold_safety_net_days", "policy.max_pending_proposals",
        "policy.max_hands_on", "policy.build_bias_hours", "policy.shape_on_request",
        "policy.shaper_quiet_minutes", "policy.shaper_min_spacing_minutes", "policy.shaper_custodial_interval_hours",
        "policy.compactor_pending_threshold", "policy.compactor_interval_hours", "policy.harvest_interval_seconds",
        "policy.auto_answer_questions", "policy.research_thread_timeout_seconds",
        "policy.research_thread_model", "policy.research_thread_effort",
        "policy.chief_agent", "policy.chief_model", "policy.chief_effort", "agents.chief",
        "policy.shaper_agent", "policy.shaper_model", "policy.shaper_effort", "agents.shaper",
        "policy.research_agent", "policy.research_model", "policy.research_effort", "agents.research",
        "policy.compactor_agent", "policy.compactor_model", "policy.compactor_effort", "agents.compactor",
        "policy.completion_agent", "policy.completion_model", "policy.completion_effort", "agents.completion",
        "timer_seconds.dispatcher", "timer_seconds.chief-usage", "timer_seconds.shaper-check",
        "timer_seconds.compactor", "timer_seconds.wiki-rebuild", "timer_seconds.research",
        "timer_seconds.complete-merges", "timer_seconds.check-merges", "timer_seconds.collect",
    ), False),
}


def restart_guidance() -> str:
    required = sorted(key for key in EDITABLE if RESTART[key])
    if required:
        return "Only these editable settings require restarting sm serve: " + ", ".join(required) + "."
    return "No editable setting requires restarting sm serve."


def catalog_view(cfg: config.Config, home: Path) -> dict:
    from .implementer import model_choices, read_catalog

    def visible(value: str) -> bool:
        return bool(value) and inspection.public_identifier(cfg, value) == value

    catalog, defaults = read_catalog(cfg, home)
    models = {}
    for entry in catalog:
        if not visible(entry["model"]):
            continue
        choices = {key: list(dict.fromkeys(filter(visible, options)))
                   for key, options in model_choices(entry).items()}
        if entry.get("defaultReasoningEffort") in choices["reasoning_effort"]:
            choices["default_effort"] = entry["defaultReasoningEffort"]
        models[entry["model"]] = choices
    return {"models": models, "defaults": {k: v for k, v in defaults.items() if visible(v)}}


def research_catalog(cfg: config.Config, *, interactive: bool = False) -> dict:
    """Report each adapter independently so one missing CLI cannot hide the other."""
    result = {}
    for agent in ("codex",) if interactive else research.FLOW.defaults:
        try:
            choices = adapters.codex.models(cfg) if interactive else research.FLOW.models(cfg, agent)
        except adapters.Unavailable as exc:
            result[agent] = {"error": str(exc)}
        else:
            result[agent] = {"models": {name: {"reasoning_effort": choice.efforts, "default_effort": choice.default}
                                        for name, choice in choices.items()}}
            if default := adapters.default_model(choices):
                result[agent]["defaults"] = {"model": default}
    return result


def research_choices(cfg: config.Config) -> str:
    selection = cfg.role_settings("research")
    try:
        models = research.FLOW.models(cfg, selection.agent)
    except adapters.Unavailable as exc:
        return str(exc)
    lines = [f"research model choices: {', '.join(models)}"]
    if options := models.get(selection.model):
        if options.efforts:
            lines.append(f"effort choices for {selection.model}: {', '.join(options.efforts)} "
                         f"(default: {options.default or 'choose explicitly'})")
        else:
            lines.append(f"{selection.model} has no effort setting.")
    else:
        lines.append(f"{selection.model} is missing from the {selection.agent} catalog.")
    return "\n  ".join(lines)


def validation_message(cfg: config.Config, error: ValueError) -> str:
    """Catalog errors can quote a configured model, effort or tier."""
    detail = str(error)
    # Both the choice validator and the catalog default lookup can list private IDs.
    message, separator, options = detail.partition(". Valid options: ")
    if separator and options != "(none).":
        names = options.removesuffix(".").split(", ")
        detail = message + separator + ", ".join(inspection.public_identifier(cfg, name) for name in names) + "."
    for token in cfg.tokens.values():
        if token:
            detail = detail.replace(token, "[redacted]")
    identifiers = []
    for key in config.IMPLEMENTER_KEYS:
        identifiers.extend((cfg.implementer.get(key), cfg.implementer.get("overrides", {}).get(key, {}).get("value")))
    for value in identifiers:
        if value and inspection.public_identifier(cfg, value) == "[redacted]":
            detail = detail.replace(repr(value), "'[redacted]'").replace(value, "[redacted]")
    return re.sub(inspection.TOKEN_PATTERN, "[redacted]", detail)


def runbook_warning(cfg: config.Config, value: str | None) -> str:
    """Inspect committed files without fetching or relying on the working tree."""
    if not value:
        return ""
    repo = cfg.project.get("repo_path")
    if not isinstance(repo, str) or not repo:
        return "Warning: Set project.repo_path to verify the runbook on the base branch."
    try:
        for prefix in ("refs/remotes/origin/", "refs/heads/"):
            result = subprocess.run(
                ["git", "--literal-pathspecs", "ls-tree", "--full-tree", "-z",
                 prefix + cfg.base_branch, "--", str(Path(value))],
                cwd=Path(repo).expanduser(), capture_output=True, timeout=3,
            )
            if result.returncode == 0:
                if result.stdout.startswith((b"100644 blob ", b"100755 blob ")):
                    return ""
                return "Warning: No regular file at this path on the last known base branch. Check the merge and path."
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        pass
    return "Warning: Could not verify the runbook. Check project.repo_path and fetch the base branch."


def settings_view(cfg: config.Config, home: Path) -> dict:
    public = inspection.public_settings(cfg, home)
    inputs = [home.name, public]
    revision = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    thread_pins = cfg.research_thread_pins()

    def row(key, title, note=None, **fields):
        section, name = key.split(".", 1)
        value = public[section][name]
        if section == "agents":
            value = " · ".join(str(v) for v in value.values())
            note = "At the next agent launch."
        elif section == "implementer":
            fields.update(public["implementer_overrides"].get(name, {}))
        if key in EDITABLE:
            note = EDITABLE[key]
            if key == "implementer.model" and public["guide_warning"]:
                note = public["guide_warning"]
            if key == "service.runbook" and (warning := runbook_warning(cfg, cfg.service_runbook)):
                note = f"{warning} {note}"
        if isinstance(value, bool):
            value = str(value).lower()
        result = dict(key=key, title=title, value=str(value) if value is not None else None, note=note, **fields)
        if key in EDITABLE and "[redacted]" not in (name, value, fields.get("pinned")):
            result["editable"] = True
        return result

    def role_rows(role, title):
        values = public["agents"][role]
        if values.get("harness") == "custom":
            yield dict(key=f"agents.{role}", title=title, value="custom",
                       note="A custom command controls this role.")
            return
        for field in ("agent", "model", "effort"):
            key = f"policy.{role}_{field}"
            result = dict(key=key, role=role, title=f"{title} {field}", value=values[field],
                          note=EDITABLE[key], editable=True)
            if role == research.FLOW.role:
                result["modelEfforts"] = True
            if field == "agent":
                defaults = research.FLOW.defaults if role == research.FLOW.role else config.ROLE_DEFAULTS[role]
                result["choices"] = list(defaults)
                result["defaults"] = {name: {"model": entry.model, "effort": entry.effort}
                                      for name, entry in defaults.items()}
            elif field == "effort" and role != research.FLOW.role:
                result["claudeEfforts"] = list(config.CLAUDE_EFFORTS)
            yield result

    def group(title, description, *rows):
        return {"title": title, "description": description, "rows": list(rows)}

    groups = [
        group(
            "Hand-offs and implementers",
            "Dispatch starts approved work with the settings in effect at kickoff.",
            row("implementer.model", "Implementer model"),
            row("implementer.service_tier", "Service tier"),
            row("agents.implementer", "Implementer tool"),
            row("project.merge_policy", "Merge policy", choices=["review", "auto"]),
            row("policy.handoff_lanes", "Hand-off lanes"),
            row("policy.worktree_limit", "Recent hand-off worktrees to keep"),
            row("policy.worktree_idle_days", "Idle days before removing joined and attached worktrees"),
            row("timer_seconds.dispatcher", "Dispatch interval (seconds)", LAUNCHD),
        ),
        group(
            "Chief",
            "The chief helps you plan work. Hosted chats reload when idle. Terminal chats update at launch.",
            *role_rows("chief", "Chief"),
            row("policy.chief_permission_mode", "Starting permission mode", choices=list(config.CHIEF_PERMISSION_MODES)),
            row("policy.chief_shell", "Shell access", choices=["true", "false"]),
            row("policy.sync_interval_days", "Time between syncs (days)", "When a sync is next held or skipped."),
            row("policy.hold_revisit_days", "Time until hold review (days)"),
            row("policy.hold_safety_net_days", "Safety net for holds waiting on work (days)"),
            row("timer_seconds.chief-usage", "Usage recording interval (seconds)", LAUNCHD),
        ),
        group(
            "Shaper",
            "The shaper turns intake into proposals. It reads the rules at each check or run.",
            *role_rows("shaper", "Shaper"),
            row("policy.max_pending_proposals", "Proposal limit"),
            row("policy.max_hands_on", "Hands-on limit"),
            row("policy.build_bias_hours", "Build bias (hours)"),
            row("policy.shape_on_request", "Check after writes", choices=["true", "false"]),
            row("policy.shaper_quiet_minutes", "Intake age before shaping (minutes)"),
            row("policy.shaper_min_spacing_minutes", "Minimum time between runs (minutes)"),
            row("policy.shaper_custodial_interval_hours", "Custodial run interval (hours)", LAUNCHD),
            row("timer_seconds.shaper-check", "Shaping check interval (seconds)", LAUNCHD),
        ),
        group(
            "Managed service",
            "The runbook tells sm how to deploy and run the project. The server reads it on next use.",
            row("service.runbook", "Runbook path"),
        ),
        group(
            "Wiki",
            "The compactor updates the wiki after merges. Weekly rebuilds use Claude. "
            "When Codex handles compaction, rebuilds use the compactor’s default Claude model and effort.",
            *role_rows("compactor", "Compactor"),
            row("policy.compactor_pending_threshold", "Pending changes before compaction", "On the next compactor check."),
            row("policy.compactor_interval_hours", "Compaction interval (hours)", "On the next compactor check."),
            row("timer_seconds.compactor", "Compaction check interval (seconds)", LAUNCHD),
            row("timer_seconds.wiki-rebuild", "Wiki rebuild comparison interval (seconds)", LAUNCHD),
        ),
        group(
            "Research",
            "Choose the default agent for new questions.",
            *role_rows("research", "Background research"),
            row("policy.auto_answer_questions", "Answer questions from other projects", choices=["true", "false"]),
            row("policy.research_thread_model", "Interactive research model", role="research_thread",
                modelEfforts=True, catalogDefault=not thread_pins.get("model")),
            row("policy.research_thread_effort", "Interactive research effort", role="research_thread",
                modelEfforts=True, catalogDefault="effort" not in thread_pins),
            row("policy.research_thread_timeout_seconds", "Unattended first turn (seconds)"),
            row("timer_seconds.research", "Research queue check interval (seconds)", LAUNCHD),
        ),
        group(
            "Harvest and dispatch",
            "Codex remembers recent merges for blurbs and ideas. Claude writes each merge independently. "
            "Refresh LaunchAgents to change the schedule.",
            *role_rows("completion", "Completion record"),
            row("policy.harvest_interval_seconds", "Harvest interval (seconds)", LAUNCHD),
            row("timer_seconds.complete-merges", "Pending merge summaries (seconds)", LAUNCHD),
            row("timer_seconds.check-merges", "Checks after merge (seconds)", LAUNCHD),
            row("timer_seconds.collect", "App collection interval (seconds)", LAUNCHD),
        ),
        group(
            "Project",
            "The context folder updates on save. Restart sm serve for changes to the checkout or project identity.",
            row("project.name", "Project name"),
            row("project.repo_path", "Local repository path"),
            row("project.github", "GitHub repository"),
            row("project.base_branch", "Base branch"),
            row("project.worktree_root", "Worktree folder"),
            row("project.context_path", "Project context folder"),
        ),
        group(
            "Server",
            "Restart sm serve to change its address or database.",
            row("server.host", "Server host"),
            row("server.port", "Server port"),
            row("server.db_path", "Database path"),
        ),
    ]
    defaults = cfg.policy_defaults()
    for section in groups:
        for entry in section["rows"]:
            key = entry["key"]
            entry["restart"] = RESTART[key]
            if RESTART[key]:
                entry["note"] = "Restart sm serve after changing this setting."
            name = key.removeprefix("policy.")
            if key.startswith("policy.") and name in public["policy_sources"]:
                entry["source"] = public["policy_sources"][name]
                if entry.get("editable"):
                    entry["defaultValue"] = display(defaults[name])
    return {"revision": revision, "groups": groups}


def display(value) -> str:
    if value is None:
        return "(no effort)"
    return str(value).lower() if isinstance(value, bool) else str(value)


def policy_label(cfg: config.Config, key: str) -> str:
    name = key.removeprefix("policy.")
    value = inspection.public_policy_value(cfg, name)
    if value == "custom":
        return value
    return f"{display(value)} ({cfg.policy_source(name)})"
