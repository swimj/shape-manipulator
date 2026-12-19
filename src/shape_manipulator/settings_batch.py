"""Stage a public Settings draft in the caller's locked TOML document."""

import json
from pathlib import Path

import tomlkit

from . import agents, codex_app, config, implementer, inspection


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
        elif key == "routes.default":
            if edit == {"clear": True}:
                raise ValueError(config.DEFAULT_ROUTE_REQUIRED)
        elif section == "routes":
            if not config.valid_route_name(name) or inspection.public_identifier(cfg, name) != name:
                raise ValueError("Invalid or reserved route name")
            if name not in cfg.routes:
                row = rows["routes.NAME"]
        if not row or not row.get("editable"):
            raise ValueError("The batch contains a setting that is not publicly editable")
        if not isinstance(edit, dict):
            raise ValueError(f"{key} requires an edit object")
        if edit.get("clear") is True and len(edit) == 1:
            if (key in ("service.runbook", "project.context_path") or row.get("until")
                    or (section == "routes" and name in cfg.routes)):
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


def _stage_roles(doc: tomlkit.TOMLDocument, cfg: config.Config, edits: dict[str, dict]) -> list[str]:
    """Resolve switches before applying explicit values, regardless of JSON key order."""
    changes = {}
    for key, edit in edits.items():
        if key in config.ROLE_KEYS:
            role, field = config.ROLE_KEYS[key]
            if cfg.custom(role):
                raise ValueError(f"{role} uses a custom command. Its role settings cannot be edited.")
            changes.setdefault(role, {})[field] = edit["value"]
    for role, fields in changes.items():
        policy = doc.setdefault("policy", {})
        if "agent" in fields and fields["agent"] != cfg.role_settings(role).agent:
            for field in ("model", "effort"):
                policy.pop(f"{role}_{field}", None)
        for field, value in fields.items():
            policy[f"{role}_{field}"] = value
    return list(changes)


def stage_batch(doc: tomlkit.TOMLDocument, cfg: config.Config, home: Path, edits: dict[str, dict],
                *, check_all_routes: bool = True) -> None:
    roles = _stage_roles(doc, cfg, edits)
    deadlines = []
    routes = {}
    pin_defaults = False
    for key, edit in edits.items():
        if key in config.ROLE_KEYS or ("routes.default" in edits and key in config.DEFAULT_ROUTE_ALIASES):
            continue
        section, name = key.split(".", 1)
        value = edit.get("value")
        if key in ("service.runbook", "project.context_path"):
            if key == "service.runbook":
                config.set_service_runbook(doc, value)
            else:
                config.set_context_path(doc, value)
            if inspection.public_identifier(cfg, value, inspection.LOCAL_PATH) == "[redacted]":
                raise ValueError(f"{key} requires a path that can be shown in public settings")
        elif section == "routes":
            if name == "default" and value is None:
                raise ValueError(config.DEFAULT_ROUTE_REQUIRED)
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
                doc.setdefault("implementer", {})[name] = value
            implementer.set_override(doc, name, value, until)
            pin_defaults |= value is not None
        else:
            if name == "chief_shell":
                if value not in ("true", "false"):
                    raise ValueError("policy.chief_shell must be true or false")
                value = value == "true"
            elif name in ("chief_idle_seconds", "handoff_lanes"):
                if not value.isdecimal():
                    raise ValueError(f"{key} must be a positive integer")
                value = int(value)
            doc.setdefault(section, {})[name] = value

    # Validate interdependent policy fields only after both edits are present.
    staged = config.from_document(home / "config.toml", doc.unwrap())
    table = staged.implementer
    settings = config.ImplementerSettings(table)
    codex_roles = {name: s for name in roles if (s := staged.role_settings(name)).agent == "codex"}
    # Check the role's own catalog and sandbox without starting an implementer
    # thread in the project. Research probes at question intake.
    for role in ("compactor", "completion"):
        if selection := codex_roles.pop(role, None):
            from . import completion, headless_codex, wiki

            try:
                headless_codex.probe(wiki.CODEX if role == "compactor" else completion.CODEX, selection)
            except ValueError as exc:
                raise ValueError(f"Cannot use Codex for {role}. {exc}") from None
    check_implementer = bool(settings.values or routes or staged.routes) and bool(edits.keys() - config.ROLE_KEYS.keys())
    if not check_implementer and not codex_roles:
        return
    if routes and not agents.is_app_server(cfg):
        raise ValueError("packet implementer settings require a Codex app-server hand-off")
    if check_implementer and "default" not in routes:
        config.validate_identifiers(settings.pins)
    try:
        catalog, defaults = implementer.read_catalog(staged, home, require_pins=check_implementer,
                                                     replacing_pair="default" in routes)
    except (OSError, codex_app.AppServerError, ValueError):
        # Provider diagnostics may include private command lines.
        raise ValueError("Could not validate settings against the Codex catalog on the mini.") from None
    for role, selection in codex_roles.items():
        entry = next((m for m in catalog if m["model"] == selection.model), None)
        if not entry:
            raise ValueError(f"Unsupported policy.{role}_model. Choose a model from the Codex catalog.")
        if selection.effort not in implementer.model_choices(entry)["reasoning_effort"]:
            raise ValueError(f"Unsupported policy.{role}_effort for the selected Codex model.")
    if not check_implementer:
        return
    if any(inspection.public_identifier(cfg, v) == "[redacted]" for v in defaults.values()):
        raise ValueError("Codex returned a private default. Set public implementer pins before saving.")
    if pin_defaults and defaults:
        doc.setdefault("implementer", {}).update(defaults)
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
            doc.setdefault("implementer", {}).update(pair)
            table.update(pair)
        else:
            doc.setdefault("routes", {})[name] = pair

    # Include discovered defaults in validation even for route-only edits, without pinning them.
    table.update(defaults)
    implementer.validate_batch_choices(catalog, table, config.configured_routes(doc) if check_all_routes else {})
    if deadlines and min(deadlines) <= config.implementer_now():
        raise ValueError("--until must be in the future")
