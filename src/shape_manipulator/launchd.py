"""Per-instance LaunchAgents. The job definitions contain paths and schedules only."""

from __future__ import annotations

import hashlib
import math
import os
import plistlib
import re
import shlex
import subprocess
import sys
from contextlib import ExitStack
from importlib.resources import files
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import agents
from .config import Config, ensure_reviewer_token, root as instance_root


_LAUNCHER = "launchd-sm"
SERVER_LOCKS = ("shaper", "compactor", "reviewer", "research", "dispatcher", "harvester")


def _replace_file(path: Path, content: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as out:
        try:
            out.write(content)
            out.flush()
            os.replace(out.name, path)
        finally:
            Path(out.name).unlink(missing_ok=True)


def _tool_path() -> str:
    return os.pathsep.join(p for p in os.get_exec_path() if os.path.isabs(p))


def _install_launcher(launcher: Path, command: str) -> None:
    # Resolving the Python symlink would lose the venv. launchd also needs
    # the installing shell's absolute tool directories to find Claude, Codex and gh.
    content = os.fsencode(
        f"export PATH={shlex.quote(_tool_path())}\n"
        f"exec {shlex.quote(sys.executable)} {command}\n"
    )
    if not launcher.exists() or launcher.read_bytes() != content:
        _replace_file(launcher, content)


def _legacy_plist(content: bytes) -> bytes:
    """Recognize an already-correct pre-launcher job without re-registering it."""
    job = plistlib.loads(content)
    job["ProgramArguments"][:2] = [sys.executable, "-m", "shape_manipulator.cli"]
    job["EnvironmentVariables"]["PATH"] = _tool_path()
    return plistlib.dumps(job)


def job_label(home: Path, role: str) -> str:
    home = home.resolve()
    tag = re.sub(r"[^A-Za-z0-9_-]", "-", home.name)[:48]
    digest = hashlib.sha256(os.fsencode(home)).hexdigest()[:12]
    return f"local.shape-manipulator.{tag}.{digest}.{role}"


def job_installed(home: Path, role: str) -> bool:
    directory = Path.home() / "Library" / "LaunchAgents"
    return any(path.is_file() for path in directory.glob(f"{job_label(home, role)}.plist"))


def kick_dispatcher(home: Path) -> None:
    """Wake the installed dispatcher if available. A running job keeps its lock."""
    kick_worker(home, "dispatcher")


def kick_worker(home: Path, role: str) -> None:
    target = f"gui/{os.getuid()}/{job_label(home, role)}"
    try:
        subprocess.run(["launchctl", "kickstart", target], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        pass  # The scheduled job also checks for work.


def kick_chief(home: Path) -> None:
    """Both client and unattended starts must use the desktop login. Never replace a running job."""
    target = f"gui/{os.getuid()}/{job_label(home, 'chief-host')}"
    subprocess.run(["launchctl", "kickstart", target], check=True, timeout=5,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def job_templates(cfg: Config) -> dict:
    """The jobs and intervals this instance is configured to install."""
    jobs = plistlib.loads((files("shape_manipulator") / "launchd-jobs.plist").read_bytes())
    hours = cfg.policy["shaper_custodial_interval_hours"]
    if type(hours) not in (int, float) or not math.isfinite(hours) or hours * 3600 < 1:
        raise ValueError("shaper_custodial_interval_hours must give an interval of at least one second")
    jobs["shaper"]["StartInterval"] = int(hours * 3600)
    seconds = cfg.policy["harvest_interval_seconds"]
    if type(seconds) is not int or seconds < 30:
        raise ValueError("policy.harvest_interval_seconds must be an integer of at least 30 seconds")
    jobs["harvester"]["StartInterval"] = seconds
    return jobs


def definitions(cfg: Config, home: Path) -> dict[str, bytes]:
    home = home.resolve()
    result = {}
    for role, template in job_templates(cfg).items():
        label = job_label(home, role)
        log = str(home / "runs" / f"launchd-{role}.log")
        job = {
            **template, "Label": label,
            "ProgramArguments": ["/bin/sh", str(home / _LAUNCHER), *template["ProgramArguments"]],
            "WorkingDirectory": str(home), "EnvironmentVariables": {"SM_HOME": str(home)},
            "StandardOutPath": log, "StandardErrorPath": log,
        }
        if role == "serve" and os.environ.get("SM_ROOT") and home.parent == instance_root().resolve():
            # The server must discover peers under the same custom root after login.
            job["EnvironmentVariables"]["SM_ROOT"] = str(home.parent)
        if role in ("chief-usage", "chief-host") and (claude_dir := os.environ.get("CLAUDE_CONFIG_DIR")):
            job["EnvironmentVariables"]["CLAUDE_CONFIG_DIR"] = str(Path(claude_dir).expanduser().resolve())
        result[label] = plistlib.dumps(job)
    if cfg.service_runbook:
        root = home / "service"
        label = job_label(home, "service")
        log = str(root / "logs" / "service.log")
        result[label] = plistlib.dumps({
            "Label": label,
            "ProgramArguments": ["/bin/sh", str(root / "launch")],
            "WorkingDirectory": str(root),
            "KeepAlive": {"PathState": {str(root / "current"): True}},
            "StandardOutPath": log, "StandardErrorPath": log,
        })
    return result


def _retire_service(home: Path, directory: Path, domain: str) -> None:
    """Remove a formerly declared job on reinstall, keeping the entire install root."""
    label = job_label(home, "service")
    path = directory / f"{label}.plist"
    if not path.is_file():
        return
    with agents.locked(home, "service"):
        target = f"{domain}/{label}"
        if subprocess.run(["launchctl", "print", target], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0:
            subprocess.run(["launchctl", "bootout", target], check=True)
        path.unlink()
        print(f"Retired {label}")


def install(cfg: Config, home: Path, render_only: Path | None = None, *, upgrading: bool = False) -> None:
    jobs = definitions(cfg, home)
    directory = render_only if render_only is not None else Path.home() / "Library" / "LaunchAgents"
    directory.mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    with agents.locked(home, "install-launchd"):
        if render_only is None:
            ensure_reviewer_token(cfg, home, wait=False)
            _install_launcher(home / _LAUNCHER, '-m shape_manipulator.cli "$@"')
            if not cfg.service_runbook:
                _retire_service(home, directory, domain)
        for label, content in jobs.items():
            role = label.rsplit(".", 1)[1]
            path = directory / f"{label}.plist"
            installed = path.read_bytes() if path.exists() else None
            changed = installed != content
            loaded = False
            with ExitStack() as locks:
                if render_only is None:
                    if role == "service":
                        from .service_runbook import prepare

                        locks.enter_context(agents.locked(home, role))
                        root = home / "service"
                        prepare(root)
                        _install_launcher(root / "launch", "-I -m shape_manipulator.service_runbook")
                    loaded = subprocess.run(["launchctl", "print", f"{domain}/{label}"],
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
                    if role != "service" and loaded and changed and installed == _legacy_plist(content):
                        changed = False
                    if changed and loaded:
                        # A shaper tick may still be delivering work under the dispatcher lock.
                        roles = {"serve": SERVER_LOCKS, "service": [],
                                 "shaper": ["shaper", "dispatcher"], "wiki-rebuild": ["compactor"]}.get(role, [role])
                        try:
                            for lock in roles:
                                locks.enter_context(agents.locked(home, lock))
                        except agents.LockBusy:
                            if not upgrading or role != "chief-host":
                                raise
                            # The shared launcher is current. Leave the chief host
                            # running without waiting for its lifetime lock.
                            print(f"{home.name}: chief host job definition deferred. Run install-launchd once the host stops.")
                            continue
                        subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], check=True)
                        loaded = False
                if changed:
                    _replace_file(path, content)
                if render_only is None and not loaded:
                    subprocess.run(["launchctl", "bootstrap", domain, str(path)], check=True)
            print(path)


def restart_client() -> None:
    from .config import root

    label = job_label(root(), "client")
    subprocess.run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{label}"], check=True)


def install_client(render_only: Path | None = None, *, upgrading: bool = False) -> None:
    """One opt-in LaunchAgent per SM_ROOT, independent of the instance jobs."""
    from . import client_store, config

    root = config.root().resolve()
    home = client_store.directory()
    label = job_label(root, "client")
    log = str(home / "launchd.log")
    content = plistlib.dumps({
        "Label": label, "ProgramArguments": ["/bin/sh", str(home / _LAUNCHER), "client", "serve"],
        "WorkingDirectory": str(home), "EnvironmentVariables": {"SM_ROOT": str(root)},
        "RunAtLoad": True, "KeepAlive": True, "StandardOutPath": log, "StandardErrorPath": log,
    })
    directory = render_only if render_only is not None else Path.home() / "Library" / "LaunchAgents"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{label}.plist"
    if render_only is not None:
        _replace_file(path, content)
    else:
        client_store.prepare()
        with agents.locked(home, "install-launchd"):
            _install_launcher(home / _LAUNCHER, '-I -m shape_manipulator.cli "$@"')
            domain = f"gui/{os.getuid()}"
            target = f"{domain}/{label}"
            loaded = subprocess.run(["launchctl", "print", target], stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL).returncode == 0
            if not path.exists() or path.read_bytes() != content:
                if loaded:
                    subprocess.run(["launchctl", "bootout", target], check=True)
                    loaded = False
                _replace_file(path, content)
            if not loaded:
                subprocess.run(["launchctl", "bootstrap", domain, str(path)], check=True)
            elif upgrading:
                restart_client()
    print(path)
