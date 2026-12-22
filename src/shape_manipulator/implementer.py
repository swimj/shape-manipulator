"""Codex hand-off settings and thread lifecycle."""

import json
import logging
import sys
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import tomlkit

from . import codex_app, inspection
from .agents import RunPlan, is_app_server, locked
from .config import (DEFAULT_AGENTS, IMPLEMENTER_KEYS, Config, ImplementerSettings, configured_routes, edit_config,
                     packet_route_name, route_defaults, set_implementer_pins, validate_identifiers, validate_packet_implementer)
from .store import Store


def app_server_argv(cfg: Config) -> list[str]:
    # A recorded thread can outlive a change to the configured implementer.
    return cfg.agents["implementer"] if is_app_server(cfg) else DEFAULT_AGENTS["implementer"]


def thread_lock(instance_dir: Path, packet_id: str, *, wait: bool = True) -> locked:
    """Protect the worktree through a dispatcher-owned conflict turn."""
    return locked(instance_dir, f"thread-{packet_id}", wait=wait)


@contextmanager
def join_lock(instance_dir: Path, packet_id: str, *, worktree: bool = True, wait: bool = True) -> Iterator[None]:
    """Serialize join bookkeeping with archive and worktree operations."""
    with ExitStack() as locks:
        if worktree:
            locks.enter_context(thread_lock(instance_dir, packet_id, wait=wait))
        locks.enter_context(locked(instance_dir, f"join-{packet_id}", wait=wait))
        yield


@contextmanager
def exclusive_thread(home: Path, pid: str):
    # Take the terminal session lock first, in the same order as attach and link.
    with (locked(home, f"attach-{pid}") as terminal,
          thread_lock(home, pid, wait=False) as thread,
          join_lock(home, pid, worktree=False, wait=False),
          locked(home, f"implementer-{pid}") as worker):
        yield (terminal.f.fileno(), thread.f.fileno(), worker.f.fileno())


def archive_finished_thread(cfg: Config, store: Store, instance_dir: Path, packet_id: str) -> None:
    try:
        with join_lock(instance_dir, packet_id):
            packet = store.query_one(
                "SELECT thread_id FROM packets WHERE id=? AND execution='handoff' AND harness='codex'"
                " AND joined=0 AND thread_id IS NOT NULL AND state IN ('pr_open','merge_blocked','merged','failed','dismissed')",
                (packet_id,),
            )
            if packet:
                codex_app.set_thread_archived(app_server_argv(cfg), instance_dir, packet["thread_id"], archived=True)
    except (OSError, codex_app.AppServerError) as exc:
        logging.getLogger(__name__).warning("Could not archive Codex thread for %s: %s", packet_id, exc)


def model_choices(entry: dict[str, Any]) -> dict[str, list[str]]:
    choices = {"reasoning_effort": [e["reasoningEffort"] for e in entry["supportedReasoningEfforts"]]}
    if "serviceTiers" in entry or "additionalSpeedTiers" in entry or entry.get("defaultServiceTier"):
        tiers = ["default", *(t["id"] for t in entry.get("serviceTiers", []))]
        if entry.get("defaultServiceTier"):
            tiers.append(entry["defaultServiceTier"])
        tiers.extend(entry.get("additionalSpeedTiers", []))
        choices["service_tier"] = list(dict.fromkeys(tiers))
    return choices


def _choices(catalog: list[dict[str, Any]], model: str | None) -> dict[str, list[str]]:
    entries = {m["model"]: m for m in catalog}
    choices = {"model": list(entries)}
    if model in entries:
        choices.update(model_choices(entries[model]))
    return choices


def read_catalog(cfg: Config, home: Path, *, require_pins: bool = False,
                 replacing_pair: bool = False) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Read all models once and resolve missing defaults without writing any pins."""
    cwd = Path(cfg.project.get("repo_path") or home).expanduser()
    settings = ImplementerSettings(cfg.implementer)
    # Validation needs the permanent fallback even when an override is active.
    known = settings.pins if require_pins else settings.values
    # A replacement pair needs only the shared tier. Never probe an obsolete pair.
    needed = ("service_tier",) if replacing_pair else IMPLEMENTER_KEYS
    defaults = {}
    with closing(codex_app.AppServer(app_server_argv(cfg), env={}, cwd=cwd)) as server:
        server.initialize()
        catalog = list(codex_app.model_entries(server))
        if any(key not in known for key in needed):
            try:
                discovered = codex_app.discover_settings(server, cwd, {} if replacing_pair else settings.pins, catalog)
                defaults = {k: v for k, v in discovered.items() if k in needed and k not in known}
            except (OSError, codex_app.AppServerError):
                if require_pins:
                    raise
                # A retired pin can prevent discovery. Keep the model picker available.
                pass
    return catalog, defaults


def _validate_choices(values: dict[str, str], edited_key: str, choices: dict[str, list[str]]) -> None:
    keys = IMPLEMENTER_KEYS if edited_key == "model" else ("model", edited_key)
    for key in keys:
        options = choices.get(key)
        if options is not None and values[key] not in options:
            model = "" if key == "model" else f" for model {values['model']!r}"
            raise ValueError(f"Unsupported implementer.{key} {values[key]!r}{model}. "
                             f"Valid options: {', '.join(options) or '(none)'}.")


def packet_settings(cfg: Config, cwd: Path, defaults: dict[str, str], choice: dict[str, str],
                    *, model_default_effort: bool = False) -> dict[str, str]:
    """Check the requested route with the same model-specific choices as sm config."""
    validate_packet_implementer(choice)
    if not is_app_server(cfg):
        raise ValueError("packet implementer settings require a Codex app-server hand-off")
    try:
        with closing(codex_app.AppServer(app_server_argv(cfg), env={}, cwd=cwd)) as server:
            server.initialize()
            catalog = list(codex_app.model_entries(server))
            if model_default_effort:
                choice = {**choice, "reasoning_effort": codex_app.catalog_default_effort(catalog, choice["model"])}
            if any(k not in defaults for k in IMPLEMENTER_KEYS):
                defaults = {**codex_app.discover_settings(server, cwd, defaults, catalog), **defaults}
        values = {**defaults, **choice}
        edited_key = "model" if "model" in choice else "reasoning_effort"
        _validate_choices(values, edited_key, _choices(catalog, values["model"]))
    except (OSError, codex_app.AppServerError, KeyError, TypeError) as exc:
        raise ValueError(f"Could not validate packet settings against the Codex catalog: {exc}") from exc
    return values


def recorded_settings(store: Store, packet_id: str) -> dict[str, str]:
    # A pending reply clears the projected run settings before its next run_started.
    latest = store.query_one("SELECT payload FROM events WHERE subject=? AND kind='run_started'"
                             " ORDER BY seq DESC LIMIT 1", (packet_id,))
    payload = json.loads(latest["payload"]) if latest else {}
    return {key: payload[key] for key in IMPLEMENTER_KEYS if payload.get(key)}


def set_override(doc: tomlkit.TOMLDocument, key: str, value: str | None, until: datetime | None) -> None:
    """A permanent pin or explicit clear removes the temporary override."""
    if until is not None:
        table = doc.setdefault("implementer", tomlkit.table())
        table.setdefault("overrides", {})[key] = {"value": value, "until": until}
    elif key in doc.get("implementer", {}).get("overrides", {}):
        table = doc["implementer"]
        del table["overrides"][key]
        if not table["overrides"]:
            del table["overrides"]


def validate_batch_choices(catalog: list[dict], table: dict, routes: dict[str, dict]) -> None:
    """Check the complete default and each route with every tier it will inherit."""
    current = ImplementerSettings(table)
    for when in [current.now, *sorted(set(current.expiries.values()))]:
        values = ImplementerSettings(table, when).values
        validate_identifiers(values)
        _validate_choices(values, "model", _choices(catalog, values["model"]))
        for name, route in routes.items():
            choice = {**values, **route}
            try:
                _validate_choices(choice, "model", _choices(catalog, choice["model"]))
            except ValueError as exc:
                raise ValueError(f"routes.{name}: {exc}") from None


def configure_document(
    doc: tomlkit.TOMLDocument, cfg: Config, instance_dir: Path, *,
    key: str | None = None, value: str | None = None, until: datetime | None = None,
    show_choices: bool = False, offline: bool = False, cwd: Path | None = None,
) -> tuple[ImplementerSettings, dict[str, list[str]], bool]:
    """Stage one edit under the config lock. A key without a value clears its override."""
    table = doc.get("implementer", {})
    before = ImplementerSettings(table)
    pins = before.pins.copy()
    clear = key is not None and value is None
    # Cancelling one of several overrides can expose a new model/effort or model/tier pair.
    check_clear = clear and key in before.expiries and "model" in before.expiries and len(before.expiries) > 1
    include_catalog = show_choices or value is not None or check_clear
    catalog = None
    choices = {}
    bootstrap = (not clear or check_clear) and any(k not in pins for k in IMPLEMENTER_KEYS)
    if not offline and (bootstrap or include_catalog):
        project = cwd or Path(cfg.project.get("repo_path") or instance_dir).expanduser()
        try:
            with closing(codex_app.AppServer(app_server_argv(cfg), env={}, cwd=project)) as server:
                server.initialize()
                if include_catalog:
                    catalog = list(codex_app.model_entries(server))
                if bootstrap:
                    # The pin being replaced may be invalid in a partial config.
                    probe = pins.copy()
                    if value is not None and until is None:
                        probe.pop(key, None)
                    validate_identifiers(probe)
                    pins = {**codex_app.discover_settings(server, project, probe, catalog), **pins}
        except (OSError, codex_app.AppServerError) as exc:
            message = f"Could not read settings from the Codex app-server: {exc}"
            if key is not None:
                if check_clear:
                    raise ValueError(message) from exc
                raise ValueError(f"{message}. Use --offline on a single instance to save without catalog validation.") from exc
            if bootstrap and catalog is None:
                raise
            print(message, file=sys.stderr)
    if value is not None and until is None:
        pins[key] = value
    validate_identifiers(pins)
    if any(table.get(k) != v for k, v in pins.items()):
        set_implementer_pins(doc, pins)
    if key is not None:
        set_override(doc, key, value, until)
    table = doc.get("implementer", {})
    settings = ImplementerSettings(table)
    if until is not None and until <= settings.now:
        raise ValueError("--until must be in the future")
    validate_identifiers(settings.values)
    if catalog is not None:
        choices = _choices(catalog, settings.values.get("model"))
        if key is not None:
            _validate_choices(settings.values, key, choices)
            # Check each distinct combination that will take effect as overrides expire.
            for expiry in sorted(set(settings.expiries.values())):
                future = ImplementerSettings(table, expiry).values
                _validate_choices(future, key, _choices(catalog, future.get("model")))
    return settings, choices, bootstrap


def configure(cfg: Config, instance_dir: Path, *, key: str | None = None, value: str | None = None,
              until: datetime | None = None, show_choices: bool = False, offline: bool = False,
              cwd: Path | None = None, wait: bool = True) -> tuple[ImplementerSettings, dict[str, list[str]], dict[str, dict[str, str]]]:
    """Resolve, validate and commit against the same locked snapshot of the pins."""
    with edit_config(instance_dir / "config.toml", wait=wait) as doc:
        settings, choices, bootstrap = configure_document(
            doc, cfg, instance_dir, key=key, value=value, until=until,
            show_choices=show_choices, offline=offline, cwd=cwd)
        routes = {"default": route_defaults(settings.values), **configured_routes(doc)}
    if bootstrap and not offline and all(k in settings.pins for k in IMPLEMENTER_KEYS):
        pins = ", ".join(f"{k}={inspection.public_identifier(cfg, v)}" for k, v in settings.pins.items())
        print(f"{cfg.name}: pinned implementer {pins}", flush=True)
    return settings, choices, routes


def settings(cfg: Config, instance_dir: Path, *, cwd: Path | None = None, wait: bool = True) -> dict[str, str]:
    """Resolve defaults and read effective settings for this hand-off."""
    resolved, _, _ = configure(cfg, instance_dir, cwd=cwd, wait=wait)
    return resolved.values


def resume_settings(cfg: Config, store: Store, instance_dir: Path, packet: dict, plan: RunPlan) -> dict[str, str]:
    retry = packet["run_id"] == plan.run_id and packet["model"]
    if packet["route"] != "default" or retry:
        if recorded := recorded_settings(store, packet["id"]):
            return recorded
    return settings(cfg, instance_dir, cwd=plan.cwd)


@dataclass
class KickoffSettings:
    values: dict[str, str]
    requested: dict[str, str]
    applied_route: str


def kickoff_settings(cfg: Config, instance_dir: Path, packet: dict, plan: RunPlan) -> KickoffSettings:
    defaults, _, routes = configure(cfg, instance_dir, cwd=plan.cwd)
    route = packet_route_name(packet, routes)
    choice = packet["implementer"] if route == "pinned" else routes.get(route)
    if route == "default":
        return KickoffSettings(defaults.values, {}, route)
    try:
        if not choice:
            raise ValueError(f"the {route} route has no configured entry")
        values = packet_settings(cfg, plan.cwd, defaults.values, choice)
        return KickoffSettings(values, choice, route)
    except ValueError as exc:
        plan.log_path.parent.mkdir(parents=True, exist_ok=True)
        with plan.log_path.open("a") as log:
            log.write(f"# Using instance implementer settings {defaults.values} for this run. Packet {route} settings {choice}: {exc}\n")
        return KickoffSettings(defaults.values, choice or {}, "default")
