"""Per-instance LaunchAgents. The job definitions contain paths and schedules only."""

from __future__ import annotations

import hashlib
import math
import os
import plistlib
import re
import subprocess
import sys
from contextlib import ExitStack
from importlib.resources import files
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import agents
from .config import Config


def definitions(cfg: Config, home: Path) -> dict[str, bytes]:
    home = home.resolve()
    tag = re.sub(r"[^A-Za-z0-9_-]", "-", home.name)[:48]
    digest = hashlib.sha256(os.fsencode(home)).hexdigest()[:12]
    prefix = f"local.shape-manipulator.{tag}.{digest}"
    # launchd does not start a login shell. Keep the absolute tool directories from
    # installation (Claude, Codex, git, gh and their dependencies), never shell secrets.
    path = os.pathsep.join(p for p in os.get_exec_path() if os.path.isabs(p))
    jobs = plistlib.loads((files("shape_manipulator") / "launchd-jobs.plist").read_bytes())
    hours = cfg.policy["shaper_interval_hours"]
    if type(hours) not in (int, float) or not math.isfinite(hours) or hours * 3600 < 1:
        raise ValueError("shaper_interval_hours must give an interval of at least one second")
    jobs["shaper"]["StartInterval"] = int(hours * 3600)
    result = {}
    for role, template in jobs.items():
        label = f"{prefix}.{role}"
        log = str(home / "runs" / f"launchd-{role}.log")
        job = {
            **template, "Label": label,
            "ProgramArguments": [sys.executable, "-m", "shape_manipulator.cli", *template["ProgramArguments"]],
            "WorkingDirectory": str(home), "EnvironmentVariables": {"SM_HOME": str(home), "PATH": path},
            "StandardOutPath": log, "StandardErrorPath": log,
        }
        result[label] = plistlib.dumps(job)
    return result


def install(cfg: Config, home: Path, render_only: Path | None = None) -> None:
    jobs = definitions(cfg, home)
    directory = render_only if render_only is not None else Path.home() / "Library" / "LaunchAgents"
    directory.mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    with agents.locked(home, "install-launchd"):
        for label, content in jobs.items():
            path = directory / f"{label}.plist"
            changed = not path.exists() or path.read_bytes() != content
            loaded = False
            with ExitStack() as locks:
                if render_only is None:
                    loaded = subprocess.run(["launchctl", "print", f"{domain}/{label}"],
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
                    if changed and loaded:
                        role = label.rsplit(".", 1)[1]
                        roles = ["shaper", "compactor", "dispatcher", "harvester"] if role == "serve" else [role]
                        for lock in roles:
                            locks.enter_context(agents.locked(home, "compactor" if lock == "wiki-rebuild" else lock))
                        subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], check=True)
                        loaded = False
                if changed:
                    with NamedTemporaryFile(dir=directory, delete=False) as out:
                        out.write(content)
                    os.replace(out.name, path)
                if render_only is None and not loaded:
                    subprocess.run(["launchctl", "bootstrap", domain, str(path)], check=True)
            print(path)
