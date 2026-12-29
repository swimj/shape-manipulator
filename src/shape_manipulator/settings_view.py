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
    "policy.chief_live_notices": ("Default off. At the next terminal launch or resume, true lets project events "
                                  "start turns. Mac Chief always catches up with your messages."),
    "policy.chief_idle_seconds": "Enter off to stay running or positive seconds to stop while detached. " + CHIEF,
    **{key: (CHIEF_LAUNCH if role == "chief" else "At the next run.") for key, (role, _) in config.ROLE_KEYS.items()},
    "policy.research_model": "At the next run. A model change uses its default unless you also set effort.",
    "policy.research_agent": "On the next research question. Queued questions keep their agent.",
    "policy.auto_answer_questions": "Default on. Turn off to leave new and queued project questions for review. Active runs finish.",
    "policy.research_thread_timeout_seconds": "For new threads. The first terminal join lifts the time limit.",
    "policy.research_thread_model": "For new Codex threads. Changing the model selects its default effort.",
    "policy.research_thread_effort": "For new Codex threads. Open threads keep their settings.",
    "implementer.service_tier": "Applies to all routes at the next kickoff.",
    **{f"routes.{name}": "At the next shaping pass or packet kickoff." for name in config.BUILTIN_ROUTES},
}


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
    for name, route in cfg.routes.items():
        identifiers.extend((name, *route.values()))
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
    from .launchd import job_installed

    # Only format the public projection. In particular, don't use raw pin or route labels.
    public = inspection.public_settings(cfg, home)
    # A release can change the reset preview even when the saved route stays the same.
    inputs = [home.name, public, config.BUILTIN_ROUTES]
    revision = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    managed = job_installed(home, "serve")
    thread_pins = cfg.research_thread_pins()

    def row(key, title, note=None, **fields):
        section, name = key.split(".", 1)
        value = public[section][name]
        if section == "agents":
            value = " · ".join(str(v) for v in value.values())
            note = "At the next agent launch."
        elif section == "implementer":
            fields.update(public["implementer_overrides"].get(name, {}))
        elif section == "routes":
            if name in config.BUILTIN_ROUTES:
                fields.update(routeSource=value["source"], builtIn=config.BUILTIN_ROUTES[name])
            else:
                note = f"No longer offered. Remove with sm config routes.{name} --clear after waiting packets start."
            if "overrides" in value:
                fields["overrides"] = value["overrides"]
            fields["effort"] = value.get("reasoning_effort")
            value = value.get("model")
        if key in EDITABLE:
            note = EDITABLE[key]
            if key == "service.runbook" and (warning := runbook_warning(cfg, cfg.service_runbook)):
                note = f"{warning} {note}"
        if isinstance(value, bool):
            value = str(value).lower()
        result = dict(key=key, title=title, value=str(value) if value is not None else None, note=note, **fields)
        pins = [entry["pinned"] for entry in fields.get("overrides", {}).values()]
        if key in EDITABLE and "[redacted]" not in (name, value, fields.get("effort"), fields.get("pinned"), *pins):
            result["editable"] = True
            result["restart"] = (managed and key not in config.THREAD_KEYS and key not in SHAPER_RULES
                                 and key not in ("service.runbook", "project.context_path", "policy.worktree_limit",
                                                 "policy.worktree_idle_days", "policy.auto_answer_questions")
                                 and not key.startswith("policy.chief_"))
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
                          note=EDITABLE[key], editable=True, restart=False)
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

    restart = "Restart sm serve after changing this setting."
    groups = [
        group(
            "Hand-offs and implementers",
            "Dispatch starts approved work with the settings in effect at kickoff.",
            *(row(f"routes.{name}", f"Route · {name}") for name in public["routes"]),
            row("implementer.service_tier", "Service tier (all routes)"),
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
            row("policy.chief_live_notices", "Live notices in the terminal", choices=["true", "false"]),
            row("policy.chief_idle_seconds", "Idle timeout (seconds)"),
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
            "Lessons and research",
            "Choose the default agent for new questions and the repository for lesson proposals.",
            *role_rows("reviewer", "Lesson reviewer"),
            *role_rows("research", "Background research"),
            row("policy.auto_answer_questions", "Answer questions from other projects", choices=["true", "false"]),
            row("policy.research_thread_model", "Interactive research model", role="research_thread",
                modelEfforts=True, catalogDefault=not thread_pins.get("model")),
            row("policy.research_thread_effort", "Interactive research effort", role="research_thread",
                modelEfforts=True, catalogDefault="effort" not in thread_pins),
            row("policy.lesson_issue_repo", "Lesson issue repository", "On the next preview or approval."),
            row("policy.research_thread_timeout_seconds", "Unattended first turn (seconds)"),
            row("timer_seconds.reviewer", "Lesson review interval (seconds)", LAUNCHD),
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
            row("project.name", "Project name", restart),
            row("project.repo_path", "Local repository path", restart),
            row("project.github", "GitHub repository", restart),
            row("project.base_branch", "Base branch", restart),
            row("project.worktree_root", "Worktree folder", restart),
            row("project.context_path", "Project context folder"),
        ),
        group(
            "Server and notifications",
            "Restart sm serve to change its address or database. Workers read alert settings on launch.",
            row("server.host", "Server host", restart),
            row("server.port", "Server port", restart),
            row("server.db_path", "Database path", restart),
            row("policy.notify_command_configured", "Notifications configured", "When a worker next starts."),
        ),
    ]
    defaults = cfg.policy_defaults()
    for section in groups:
        for entry in section["rows"]:
            key = entry["key"]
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
    raw = "notify_command" if name == "notify_command_configured" else name
    return f"{display(value)} ({cfg.policy_source(raw)})"
