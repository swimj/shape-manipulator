"""Codex hand-off settings and thread lifecycle."""

import logging
import sys
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import tomlkit

from . import codex_app
from .agents import is_app_server, locked
from .config import DEFAULT_AGENTS, IMPLEMENTER_KEYS, Config, ImplementerSettings, edit_config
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


def _validate(values: dict[str, str]) -> None:
    for key, value in values.items():
        if not isinstance(value, str) or not value or not value.isprintable() or any(c.isspace() for c in value):
            raise ValueError(f"implementer.{key} requires a nonempty identifier without whitespace")


def _choices(catalog: list[dict[str, Any]], model: str | None) -> dict[str, list[str]]:
    entries = {m["model"]: m for m in catalog}
    choices = {"model": list(entries)}
    if model in entries:
        entry = entries[model]
        choices["reasoning_effort"] = [e["reasoningEffort"] for e in entry["supportedReasoningEfforts"]]
        if "serviceTiers" in entry or "additionalSpeedTiers" in entry or entry.get("defaultServiceTier"):
            tiers = ["default", *(t["id"] for t in entry.get("serviceTiers", []))]
            if entry.get("defaultServiceTier"):
                tiers.append(entry["defaultServiceTier"])
            tiers.extend(entry.get("additionalSpeedTiers", []))
            choices["service_tier"] = list(dict.fromkeys(tiers))
    return choices


def _validate_choices(values: dict[str, str], edited_key: str, choices: dict[str, list[str]]) -> None:
    keys = IMPLEMENTER_KEYS if edited_key == "model" else ("model", edited_key)
    for key in keys:
        options = choices.get(key)
        if options is not None and values[key] not in options:
            model = "" if key == "model" else f" for model {values['model']!r}"
            raise ValueError(f"Unsupported implementer.{key} {values[key]!r}{model}. "
                             f"Valid options: {', '.join(options) or '(none)'}.")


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
                    _validate(probe)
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
    _validate(pins)
    if any(table.get(k) != v for k, v in pins.items()):
        table = doc.setdefault("implementer", tomlkit.table())
        table.update(pins)
    if until is not None:
        table = doc.setdefault("implementer", tomlkit.table())
        table.setdefault("overrides", {})[key] = {"value": value, "until": until}
    elif key is not None and key in table.get("overrides", {}):
        del table["overrides"][key]
        if not table["overrides"]:
            del table["overrides"]
    settings = ImplementerSettings(table)
    if until is not None and until <= settings.now:
        raise ValueError("--until must be in the future")
    _validate(settings.values)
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
              cwd: Path | None = None, wait: bool = True) -> tuple[ImplementerSettings, dict[str, list[str]]]:
    """Resolve, validate and commit against the same locked snapshot of the pins."""
    with edit_config(instance_dir / "config.toml", wait=wait) as doc:
        settings, choices, bootstrap = configure_document(
            doc, cfg, instance_dir, key=key, value=value, until=until,
            show_choices=show_choices, offline=offline, cwd=cwd)
    if bootstrap and not offline and all(k in settings.pins for k in IMPLEMENTER_KEYS):
        print(f"{cfg.name}: pinned implementer " + ", ".join(f"{k}={v}" for k, v in settings.pins.items()), flush=True)
    return settings, choices


def settings(cfg: Config, instance_dir: Path, *, cwd: Path | None = None, wait: bool = True) -> dict[str, str]:
    """Resolve defaults and read effective settings for this hand-off."""
    resolved, _ = configure(cfg, instance_dir, cwd=cwd, wait=wait)
    return resolved.values
