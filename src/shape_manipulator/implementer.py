"""Pin each instance's Codex hand-off settings on upgrade or first use."""

import fcntl
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

import tomlkit

from . import codex_app
from .agents import LockBusy, is_app_server
from .config import DEFAULT_AGENTS, IMPLEMENTER_KEYS, Config


def _validate(values: dict[str, str]) -> None:
    # Codex models, reasoning efforts and service tiers are extensible string IDs.
    for key, value in values.items():
        if not isinstance(value, str) or not value or not value.isprintable() or any(c.isspace() for c in value):
            raise ValueError(f"implementer.{key} requires a nonempty identifier without whitespace")


def settings(cfg: Config, instance_dir: Path, *, cwd: Path | None = None,
             updates: dict[str, str] | None = None, wait: bool = True) -> dict[str, str]:
    """Read the latest pins, preserving concurrent CLI edits and unrelated TOML."""
    path = (instance_dir / "config.toml").resolve()
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(directory, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LockBusy("implementer settings are being updated") from exc
        source = path.read_bytes()
        doc = tomlkit.parse(source.decode())
        table = doc.get("implementer", {})
        values = {k: table[k] for k in IMPLEMENTER_KEYS if k in table}
        updates = updates or {}
        _validate({**values, **updates})
        bootstrap = any(k not in values for k in IMPLEMENTER_KEYS)
        if bootstrap:
            argv = cfg.agents["implementer"] if is_app_server(cfg) else DEFAULT_AGENTS["implementer"]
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
            # The config includes bearer tokens. The temporary file and replacement are 0600.
            with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
                try:
                    tmp.write(doc.as_string().encode())
                    tmp.flush()
                    os.fsync(tmp.fileno())
                    if path.read_bytes() != source:
                        raise ValueError(f"{path} changed while updating implementer settings. Retry the command.")
                    os.replace(tmp.name, path)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
        if bootstrap:
            print(f"{cfg.name}: pinned implementer " + ", ".join(f"{k}={values[k]}" for k in IMPLEMENTER_KEYS), flush=True)
        return values
    finally:
        os.close(directory)
