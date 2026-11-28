"""Codex hand-off settings and thread lifecycle."""

import logging
from pathlib import Path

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
    # Codex models, reasoning efforts and service tiers are extensible string IDs.
    for key, value in values.items():
        if not isinstance(value, str) or not value or not value.isprintable() or any(c.isspace() for c in value):
            raise ValueError(f"implementer.{key} requires a nonempty identifier without whitespace")


def settings(cfg: Config, instance_dir: Path, *, cwd: Path | None = None,
             updates: dict[str, str] | None = None, wait: bool = True) -> dict[str, str]:
    """Read the latest pins, preserving concurrent CLI edits and unrelated TOML."""
    with edit_config(instance_dir / "config.toml", wait=wait) as doc:
        table = doc.get("implementer", {})
        values = {k: table[k] for k in IMPLEMENTER_KEYS if k in table}
        updates = updates or {}
        _validate({**values, **updates})
        bootstrap = any(k not in values for k in IMPLEMENTER_KEYS)
        if bootstrap:
            argv = app_server_argv(cfg)
            project = cwd or Path(cfg.project.get("repo_path") or instance_dir).expanduser()
            # Resolve the previous model's defaults before applying a model change.
            # An explicit effort also works for custom models absent from the catalog.
            probe = dict(values)
            if "reasoning_effort" in updates:
                probe["reasoning_effort"] = updates["reasoning_effort"]
            discovered = codex_app.discover_settings(argv, project, probe)
            values = {**discovered, **values}
        values.update(updates)
        _validate(values)
        if any(table.get(k) != v for k, v in values.items()):
            doc.setdefault("implementer", tomlkit.table()).update(values)
    if bootstrap:
        print(f"{cfg.name}: pinned implementer " + ", ".join(f"{k}={values[k]}" for k in IMPLEMENTER_KEYS), flush=True)
    return values
