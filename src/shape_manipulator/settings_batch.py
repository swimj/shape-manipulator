"""Stage a public Settings draft in the caller's locked TOML document."""

import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import tomlkit

from . import adapters, agents, codex_app, config, implementer, inspection, research
from .settings_view import SHAPER_RULES, runbook_warning, settings_view
from .store import Store


class StaleRevision(ValueError):
    pass


def confirmed_view(cfg: config.Config, home: Path, revision: str | None) -> dict:
    view = settings_view(cfg, home)
    if revision is not None and view["revision"] != revision:
        raise StaleRevision("Settings changed. Reload and review the new values.")
    return view


def stage_public(doc: tomlkit.TOMLDocument, cfg: config.Config, home: Path, edits: dict) -> tuple[bool, str]:
    """Compare exactly the user edits, before any automatic route migration."""
    before = doc.as_string()
    stage_batch(doc, cfg, home, edits)
    warning = runbook_warning(cfg, edits.get("service.runbook", {}).get("value"))
    return doc.as_string() != before, warning


def finalize(doc: tomlkit.TOMLDocument, home: Path, edits: dict) -> tuple[list[str], config.Config | None]:
    resets = [key for key, edit in edits.items() if key.startswith("policy.") and edit.get("clear")]
    if resets:
        return resets, config.from_document(home / "config.toml", doc.unwrap())
    config.migrate_routes(doc)
    return [], None


def notify_change(home: Path, *, context: bool) -> bool:
    """Notify the Chief and refresh a moved context publication after releasing the settings lock."""
    from . import chief_attach, project_context

    chief_attach.notify(home)
    if context:
        try:
            cfg = config.load(home / "config.toml")
            with closing(Store(cfg.db_path)) as store:
                project_context.sync(store, home, cfg.project, "settings")
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, sqlite3.Error):
            return False
    return True


def parse_batch(raw: str, cfg: config.Config, view: dict) -> dict[str, dict]:
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError
        return obj

    try:
        edits = json.loads(raw, object_pairs_hook=unique)
        if not isinstance(edits, dict) or not edits:
            raise ValueError
    except (ValueError, RecursionError):
        raise ValueError("--batch requires a nonempty JSON object with unique keys") from None

    rows = {row["key"]: row for group in view["groups"] for row in group["rows"]}
    for key, edit in edits.items():
        section, _, name = key.partition(".")
        row = rows.get(key)
        if key in config.DEFAULT_ROUTE_ALIASES:
            # Older clients submit individual edits, including override operations.
            default = rows["routes.default"]
            override = default.get("overrides", {}).get(name, {})
            current = default["value" if name == "model" else "effort"]
            row = {"editable": "[redacted]" not in (current, override.get("pinned")), **override}
        elif section == "routes" and name not in config.BUILTIN_ROUTES:
            raise ValueError(config.ROUTE_ERROR)
        if not row or not row.get("editable"):
            raise ValueError("The batch contains a setting that is not publicly editable")
        if not isinstance(edit, dict):
            raise ValueError(f"{key} requires an edit object")
        if edit.get("clear") is True and len(edit) == 1:
            if ("defaultValue" in row or key in ("service.runbook", "project.context_path") or row.get("until")
                    or section == "routes"):
                continue
            raise ValueError(f"{key} has no route or override to clear")
        allowed = {"value"}
        if section == "routes":
            allowed.add("effort")
        elif section == "implementer":
            allowed.add("until")
        if "value" not in edit or edit.keys() - allowed or not all(isinstance(v, str) for v in edit.values()):
            raise ValueError(f"Invalid edit for {key}. Supply a string value and only supported options.")
        if section in ("routes", "implementer"):
            for field in ("value", "effort"):
                if field in edit and inspection.public_identifier(cfg, edit[field]) == "[redacted]":
                    raise ValueError(f"{key} requires a public identifier")
    return edits


def _remove(policy, name: str) -> None:
    if name in policy:
        comment = policy.item(name).trivia.comment
        del policy[name]
        if comment:
            note = tomlkit.comment("")
            note.trivia.comment = comment
            policy.add(note)


def _stage_roles(doc: tomlkit.TOMLDocument, cfg: config.Config, edits: dict[str, dict]) -> dict[str, dict]:
    """An explicit switch starts a new pair. A reset removes only the requested key."""
    changes = {}
    for key, edit in edits.items():
        if key in config.ROLE_KEYS:
            role, field = config.ROLE_KEYS[key]
            if cfg.custom(role):
                raise ValueError(f"{role} uses a custom command. Its role settings cannot be edited.")
            changes.setdefault(role, {})[field] = edit.get("value")
    for role, fields in changes.items():
        previous = cfg.role_settings(role)
        agent = fields.get("agent")
        if role == research.FLOW.role:
            if agent is not None:
                research.FLOW.adapter(agent)
            if ("agent" not in fields and previous.agent == "codex"
                    and any(value is not None for value in fields.values())):
                # Without an explicit agent these would reload as legacy Claude pins.
                doc.setdefault("policy", {}).setdefault("research_agent", previous.agent)
            if fields.get("effort") == "":
                raise ValueError("Supply a research effort or omit it to use the model default.")
        if agent is not None and agent != previous.agent:
            for field in ("model", "effort"):
                _remove(doc.get("policy", {}), f"{role}_{field}")
        for field, value in fields.items():
            if value is None:
                _remove(doc.get("policy", {}), f"{role}_{field}")
            else:
                doc.setdefault("policy", {})[f"{role}_{field}"] = value
    return changes


def stage_batch(doc: tomlkit.TOMLDocument, cfg: config.Config, home: Path, edits: dict[str, dict]) -> None:
    roles = _stage_roles(doc, cfg, edits)
    other_edits = edits.keys() - config.ROLE_KEYS.keys() - config.THREAD_KEYS.keys()
    thread = {config.THREAD_KEYS[key]: edit["value"] for key, edit in edits.items() if key in config.THREAD_KEYS}
    if thread:
        selection = adapters.codex.thread_settings(cfg, thread)
        doc.setdefault("policy", {}).update(research_thread_model=selection.model,
                                            research_thread_effort=selection.effort or "")
    deadlines = []
    routes = {}
    pin_defaults = False
    for key, edit in edits.items():
        if key not in other_edits or ("routes.default" in edits and key in config.DEFAULT_ROUTE_ALIASES):
            continue
        section, name = key.split(".", 1)
        value = edit.get("value")
        if section == "policy" and edit.get("clear"):
            _remove(doc.get("policy", {}), name)
        elif key in ("service.runbook", "project.context_path"):
            if key == "service.runbook":
                config.set_service_runbook(doc, value)
            else:
                config.set_context_path(doc, value)
            if inspection.public_identifier(cfg, value, inspection.LOCAL_PATH) == "[redacted]":
                raise ValueError(f"{key} requires a path that can be shown in public settings")
        elif section == "routes":
            if name not in config.BUILTIN_ROUTES:
                raise ValueError(config.ROUTE_ERROR)
            if name == "default" and value is None:
                if edits.keys() & config.DEFAULT_ROUTE_ALIASES:
                    raise ValueError("Conflicting edits for routes.default and implementer aliases.")
                config.set_implementer_pins(doc, None)
                continue
            if name == "light":
                doc.get("policy", {}).pop("light_implementers", None)
            if value is None:
                doc.get("routes", {}).pop(name, None)
            else:
                routes[name] = edit
        elif section == "implementer":
            until = config.parse_until(edit["until"]) if "until" in edit else None
            if until:
                deadlines.append(until)
            elif value is not None:
                config.set_implementer_pins(doc, {name: value})
            implementer.set_override(doc, name, value, until)
            pin_defaults |= value is not None
        else:
            if key in SHAPER_RULES:
                value = config.parse_shaper_rule(key, value)
            elif name in ("worktree_limit", "worktree_idle_days", "chief_idle_seconds") and value.isdecimal():
                value = int(value)
            elif name in ("chief_shell", "chief_live_notices", "auto_answer_questions"):
                if value not in ("true", "false"):
                    raise ValueError(f"{key} must be true or false")
                value = value == "true"
            elif name in ("handoff_lanes", "research_thread_timeout_seconds"):
                if not value.isdecimal():
                    raise ValueError(f"{key} must be a positive integer")
                value = int(value)
            doc.setdefault(section, {})[name] = value

    # Validate interdependent policy fields only after both edits are present.
    staged = config.from_document(home / "config.toml", doc.unwrap())
    table = staged.implementer
    settings = config.ImplementerSettings(table)
    flow = research.FLOW
    # Releasing an equal pin needs no live provider. Validate every changed combination.
    for role, fields in list(roles.items()):
        if all(value is None for value in fields.values()) and staged.role_settings(role) == cfg.role_settings(role):
            del roles[role]
    if fields := roles.get(flow.role):
        selection = staged.role_settings(flow.role)
        previous = cfg.role_settings(flow.role)
        changed = fields.get("model") is not None and (selection.agent, selection.model) != (
            previous.agent, previous.model)
        selected = adapters.resolve(flow.models(staged, selection.agent), selection,
                                    use_default=changed and "effort" not in fields)
        if changed and "effort" not in fields:
            # Persist the resolved value so offline reads and queued runs agree.
            doc["policy"]["research_effort"] = selected.effort or ""

    for role in ("compactor", "completion"):
        if role in roles and (selection := staged.role_settings(role)).agent == "codex":
            from . import completion, headless_codex, wiki

            try:
                headless_codex.probe(wiki.CODEX if role == "compactor" else completion.CODEX, selection)
            except ValueError as exc:
                raise ValueError(f"Cannot use Codex for {role}. {exc}") from None
    tier_edit = "implementer.service_tier" in edits
    check_default = "default" in routes or bool(edits.keys() & config.DEFAULT_ROUTE_ALIASES)
    if not (routes or tier_edit or check_default):
        return
    if routes and not agents.is_app_server(cfg):
        raise ValueError("packet settings require the Codex app-server implementer")
    if check_default and "default" not in routes:
        config.validate_identifiers(settings.pins)
    try:
        catalog, defaults = implementer.read_catalog(staged, home, require_pins=True)
    except (OSError, codex_app.AppServerError, ValueError):
        # Provider diagnostics may include private command lines.
        raise ValueError("Could not validate settings against the Codex catalog on the mini.") from None
    if any(inspection.public_identifier(cfg, v) == "[redacted]" for v in defaults.values()):
        raise ValueError("Codex returned a private default. Set public implementer pins before saving.")
    if pin_defaults and defaults:
        config.set_implementer_pins(doc, defaults)
    for name, edit in routes.items():
        model = edit["value"]
        try:
            effort = edit["effort"] if "effort" in edit else codex_app.catalog_default_effort(catalog, model)
        except codex_app.AppServerError as exc:
            raise ValueError(str(exc)) from None
        if inspection.public_identifier(cfg, effort) == "[redacted]":
            raise ValueError("The catalog default effort is not public. Choose an explicit effort.")
        pair = {"model": model, "reasoning_effort": effort}
        config.validate_packet_implementer(pair)
        if name == "default":
            for field, value in pair.items():
                alias = f"implementer.{field}"
                if alias in edits and edits[alias] != {"value": value}:
                    raise ValueError(f"Conflicting edits for routes.default and {alias}.")
            # Replace only the saved pair. Active overrides keep their own deadlines.
            config.set_implementer_pins(doc, pair)
            table.update(pair)
        else:
            doc.setdefault("routes", {})[name] = pair

    # Include discovered defaults in validation even for route-only edits, without pinning them.
    table.update(defaults)
    affected = {name: pair for name, pair in config.configured_routes(doc).items() if tier_edit or name in routes}
    implementer.validate_batch_choices(catalog, table, affected, check_default=check_default, tier_edit=tier_edit)
    if deadlines and min(deadlines) <= config.implementer_now():
        raise ValueError("--until must be in the future")
