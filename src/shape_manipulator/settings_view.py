"""Public, read-only settings for the Mac client and timing notes for sm config."""

import hashlib
import json
import re
import subprocess
from pathlib import Path

from . import config, inspection

# The parser and the editor share these canonical keys. The built-in route is read-only.
CHIEF = "The Mac app's chief reloads automatically when idle."
LAUNCHD = "Refresh LaunchAgents with sm install-launchd."
EDITABLE = {
    "project.merge_policy": "At the next hand-off kickoff.",
    "service.runbook": ("Path from the repository root. The server reads it on next use. "
                        "The Mac chief reloads tools when idle. Relaunch terminal chiefs. "
                        "Run sm install-launchd to add or retire the job."),
    "policy.handoff_lanes": "When dispatch next claims work. Active turns finish.",
    "policy.chief_shell": CHIEF + " Terminal chiefs pick up changes at launch or resume.",
    "policy.chief_idle_seconds": CHIEF,
    **{f"implementer.{key}": "At the next turn using instance defaults." for key in config.IMPLEMENTER_KEYS},
    "routes.NAME": "At the next shaping pass or hand-off kickoff.",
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
    revision = hashlib.sha256(json.dumps([home.name, public], sort_keys=True).encode()).hexdigest()
    managed = job_installed(home, "serve")
    groups = {}

    def add(group, key, title, value, note=None, **fields):
        canonical = "routes.NAME" if key.startswith("routes.") and key != "routes.default" else key
        editable = canonical in EDITABLE
        if editable:
            note = EDITABLE[canonical]
            if key == "service.runbook" and (warning := runbook_warning(cfg, cfg.service_runbook)):
                note = f"{warning} {note}"
        if isinstance(value, bool):
            value = str(value).lower()
        row = dict(key=key, title=title, value=str(value) if value is not None else None, note=note, **fields)
        if editable and "[redacted]" not in (title, value, fields.get("effort"), fields.get("pinned")):
            row["editable"] = True
            row["restart"] = managed and key != "service.runbook" and not key.startswith("policy.chief_")
        groups.setdefault(group, []).append(row)

    policy = public["policy"]
    add("Hand-offs", "project.merge_policy", "Merge policy", public["project"]["merge_policy"],
        choices=["review", "auto"])
    add("Hand-offs", "policy.handoff_lanes", "Hand-off lanes", policy["handoff_lanes"])
    for key, value in public["implementer"].items():
        override = public["implementer_overrides"].get(key, {})
        add("Implementer defaults", f"implementer.{key}", key.replace("_", " ").capitalize(), value, **override)
    for name, pair in public["routes"].items():
        add("Routes", f"routes.{name}", name, pair.get("model"),
            "Uses the implementer defaults at kickoff." if name == "default" else None,
            effort=pair.get("reasoning_effort"))
    add("Routes", "routes.NAME", "Add route", None)
    add("Chief", "policy.chief_shell", "Shell access", policy["chief_shell"], choices=["true", "false"])
    add("Chief", "policy.chief_idle_seconds", "Idle timeout (seconds)", policy["chief_idle_seconds"])

    add("Managed service", "service.runbook", "Runbook path", public["service"]["runbook"])

    for key, title, note in (
        ("sync_interval_days", "Sync interval (days)", "When a sync is next held or skipped."),
        ("hold_revisit_days", "Hold revisit (days)", "On the next hold or re-hold."),
        ("max_pending_proposals", "Proposal limit", "On the next shaping pass or proposal."),
        ("build_bias_hours", "Build bias (hours)", "On the next shaping pass."),
        ("shape_on_request", "Check after writes", "On the next server write."),
        ("shaper_quiet_minutes", "Intake age (minutes)", "On the next shaping check."),
        ("shaper_min_spacing_minutes", "Run spacing (minutes)", "On the next shaping check."),
        ("compactor_interval_hours", "Compaction interval (hours)", "On the next compactor check."),
        ("compactor_pending_threshold", "Pending delta threshold", "On the next compactor check."),
        ("lesson_issue_repo", "Lesson issue repository", "On the next preview or approval."),
        ("notify_command_configured", "Notifications configured", "When a worker next starts."),
    ):
        add("Policy", f"policy.{key}", title, policy[key], note)
    add("Timers", "policy.shaper_custodial_interval_hours", "Custodial shaping (hours)",
        policy["shaper_custodial_interval_hours"], LAUNCHD)
    add("Timers", "policy.harvest_interval_seconds", "Harvest (seconds)", policy["harvest_interval_seconds"], LAUNCHD)
    for role, seconds in public["timer_seconds"].items():
        if role in ("shaper", "harvester"):
            continue
        add("Timers", f"timer_seconds.{role}", role.replace("-", " ").capitalize() + " (seconds)", seconds, LAUNCHD)
    for role, agent in public["agents"].items():
        details = " · ".join(str(v) for v in agent.values())
        add("Agents", f"agents.{role}", role.capitalize(), details, "At the next agent launch.")
    for section in ("project", "server"):
        for key, value in public[section].items():
            if key == "merge_policy":
                continue
            add("Project and server", f"{section}.{key}", key.replace("_", " ").capitalize(), value,
                "Restart sm serve after changing this setting.")
    return {"revision": revision, "groups": [{"title": title, "rows": rows} for title, rows in groups.items()]}
