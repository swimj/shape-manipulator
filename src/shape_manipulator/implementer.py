"""Codex hand-off settings and thread lifecycle."""

import logging
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

import tomlkit

from . import codex_app
from .agents import is_app_server, locked
from .config import DEFAULT_AGENTS, IMPLEMENTER_KEYS, Config, edit_config
from .store import Store


def app_server_argv(cfg: Config) -> list[str]:
    # A recorded thread can outlive a change to the configured implementer.
    return cfg.agents["implementer"] if is_app_server(cfg) else DEFAULT_AGENTS["implementer"]


def thread_lock(instance_dir: Path, packet_id: str) -> locked:
    """Serialize archive and interactive join for this packet, outside SQLite."""
    return locked(instance_dir, f"thread-{packet_id}", wait=True)


def archive_finished_thread(cfg: Config, store: Store, instance_dir: Path, packet_id: str) -> None:
    try:
        with thread_lock(instance_dir, packet_id):
            packet = store.query_one(
                "SELECT thread_id FROM packets WHERE id=? AND execution='handoff' AND harness='codex'"
                " AND joined=0 AND thread_id IS NOT NULL AND state IN ('pr_open','merge_blocked','merged','failed')",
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


def _validate_choices(values: dict[str, str], updates: dict[str, str], choices: dict[str, list[str]]) -> None:
    keys = IMPLEMENTER_KEYS if "model" in updates else ("model", *updates)
    for key in keys:
        options = choices.get(key)
        if options is not None and values[key] not in options:
            model = "" if key == "model" else f" for model {values['model']!r}"
            raise ValueError(f"Unsupported implementer.{key} {values[key]!r}{model}. "
                             f"Valid options: {', '.join(options) or '(none)'}.")


def configure_document(
    doc: tomlkit.TOMLDocument, cfg: Config, instance_dir: Path, *, updates: dict[str, str] | None = None,
    show_choices: bool = False, offline: bool = False, cwd: Path | None = None,
) -> tuple[dict[str, str], dict[str, list[str]], bool]:
    """Validate and stage pins in an open config edit."""
    updates = updates or {}
    include_catalog = show_choices or bool(updates)
    catalog = None
    choices = {}
    table = doc.get("implementer", {})
    values = {k: table[k] for k in IMPLEMENTER_KEYS if k in table}
    bootstrap = any(k not in values for k in IMPLEMENTER_KEYS)
    if not offline and (bootstrap or include_catalog):
        project = cwd or Path(cfg.project.get("repo_path") or instance_dir).expanduser()
        try:
            with closing(codex_app.AppServer(app_server_argv(cfg), env={}, cwd=project)) as server:
                server.initialize()
                if include_catalog:
                    catalog = list(codex_app.model_entries(server))
                if bootstrap:
                    # The pin being replaced may be invalid in a partial config.
                    probe = {k: v for k, v in values.items() if k not in updates}
                    _validate(probe)
                    values = {**codex_app.discover_settings(server, project, probe, catalog), **values}
        except (OSError, codex_app.AppServerError) as exc:
            message = f"Could not read settings from the Codex app-server: {exc}"
            if updates:
                raise ValueError(f"{message}. Use --offline on a single instance to save without catalog validation.") from exc
            if bootstrap and catalog is None:
                raise
            print(message, file=sys.stderr)
    values.update(updates)
    if catalog is not None:
        choices = _choices(catalog, values.get("model"))
        if updates:
            _validate_choices(values, updates, choices)
    _validate(values)
    if any(table.get(k) != v for k, v in values.items()):
        doc.setdefault("implementer", tomlkit.table()).update(values)
    return values, choices, bootstrap


def configure(cfg: Config, instance_dir: Path, *, updates: dict[str, str] | None = None,
              show_choices: bool = False, offline: bool = False, cwd: Path | None = None,
              wait: bool = True) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Resolve, validate and commit against the same locked snapshot of the pins."""
    with edit_config(instance_dir / "config.toml", wait=wait) as doc:
        values, choices, bootstrap = configure_document(
            doc, cfg, instance_dir, updates=updates, show_choices=show_choices, offline=offline, cwd=cwd)
    if bootstrap and not offline and all(k in values for k in IMPLEMENTER_KEYS):
        print(f"{cfg.name}: pinned implementer " + ", ".join(f"{k}={values[k]}" for k in IMPLEMENTER_KEYS), flush=True)
    return values, choices


def settings(cfg: Config, instance_dir: Path, *, cwd: Path | None = None, wait: bool = True) -> dict[str, str]:
    """Read the hand-off pins, resolving any missing defaults."""
    values, _ = configure(cfg, instance_dir, cwd=cwd, wait=wait)
    return values
