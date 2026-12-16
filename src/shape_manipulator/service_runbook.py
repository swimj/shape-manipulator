"""Version 1 project service runbooks and the login job's exec entry point."""

from __future__ import annotations

import math
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import SplitResult, urlsplit

# Each attempt has a permanent path, even for a rebuild of the same commit.
RELEASE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})-[1-9][0-9]*")
SNAPSHOT = ".sm-runbook.toml"
SERVICE_LOG = Path("service/logs/service.log")


def prepare(root: Path) -> None:
    for path in (root, root / "releases", root / "data", root / "logs"):
        if path.is_symlink():
            raise ValueError(f"Expected an instance-owned service directory at {path}")
        path.mkdir(mode=0o700, exist_ok=True)


def release_dir(root: Path, name: str) -> Path:
    if not RELEASE.fullmatch(name):
        raise ValueError("Invalid service release name")
    path = root / "releases" / name
    if path.resolve() != path or not path.is_dir():
        raise ValueError(f"Missing or invalid service release {name}")
    return path


def current(root: Path) -> Path | None:
    link = root / "current"
    try:
        target = link.readlink()
    except FileNotFoundError:
        return None
    if target.parent != Path("releases"):
        raise ValueError("Invalid service current link")
    return release_dir(root, target.name)


def _command(value: object, field: str) -> list[str]:
    if (not isinstance(value, list) or not value
            or not all(isinstance(arg, str) and "\0" not in arg for arg in value)
            or not value[0].strip()):
        raise ValueError(f"{field} must be an argument array with an executable")
    return value


def _health_url(value: object) -> SplitResult:
    if isinstance(value, str):
        try:
            url = urlsplit(value)
            if (url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1")
                    and url.username is None and not url.fragment and url.port != 0
                    and value.isascii() and not re.search(r"[\x00-\x20\x7f]", value)):
                return url
        except ValueError:
            pass
    raise ValueError("health.url must be an HTTP URL on localhost, 127.0.0.1 or [::1]")


@dataclass(frozen=True)
class Runbook:
    build: list[str]
    pre_deploy: list[tuple[list[str], bool]]
    start: list[str]
    env: dict[str, str]
    health: list[str] | SplitResult
    timeout: float

    @classmethod
    def read(cls, release: Path, filename: str = SNAPSHOT) -> Runbook:
        path = release / filename
        if (not path.is_relative_to(release) or path.resolve() != path or not path.is_file()):
            raise ValueError("Expected a regular runbook inside the release, without symlinks")
        with path.open("rb") as source:
            doc = tomllib.load(source)
        if type(doc.get("version")) is not int or doc["version"] != 1:
            raise ValueError("Expected runbook version = 1")
        if doc.keys() - {"version", "build", "start", "env", "health", "pre_deploy"}:
            raise ValueError("Unknown runbook field")
        env = doc.get("env", {})
        if not isinstance(env, dict) or not all(
            re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", key) and not key.startswith("SM_SERVICE_")
            and isinstance(value, str) and "\0" not in value for key, value in env.items()
        ):
            raise ValueError("env requires string values and valid names outside SM_SERVICE_*")
        steps = doc.get("pre_deploy", [])
        if not isinstance(steps, list):
            raise ValueError("Expected an array of pre_deploy tables")
        pre_deploy = []
        for step in steps:
            if (not isinstance(step, dict) or step.keys() - {"command", "blocking"}
                    or not isinstance(step.get("blocking", True), bool)):
                raise ValueError("Expected pre_deploy command and optional boolean blocking")
            pre_deploy.append((_command(step.get("command"), "pre_deploy.command"), step.get("blocking", True)))
        health = doc.get("health")
        if (not isinstance(health, dict) or health.keys() - {"timeout_seconds", "command", "url"}
                or ("command" in health) == ("url" in health)):
            raise ValueError("Set exactly one of health.command or health.url")
        timeout = health.get("timeout_seconds", 15)
        if type(timeout) not in (int, float) or timeout <= 0 or not math.isfinite(timeout):
            raise ValueError("health.timeout_seconds must be a positive number")
        check = (_health_url(health["url"]) if "url" in health
                 else _command(health["command"], "health.command"))
        return cls(_command(doc.get("build"), "build"), pre_deploy,
                   _command(doc.get("start"), "start"), env, check, timeout)

    def environment(self, release: Path) -> dict[str, str]:
        root = release.parent.parent
        # Do not pass through the CLI's credentials, sockets, SM_HOME or Python environment.
        return {
            **{key: os.environ[key] for key in ("HOME", "USER", "LOGNAME", "TMPDIR", "LANG") if key in os.environ},
            "PATH": os.pathsep.join(p for p in os.get_exec_path() if os.path.isabs(p)),
            **self.env,
            "SM_SERVICE_DATA_DIR": str(root / "data"),
            "SM_SERVICE_LOG_DIR": str(root / "logs"),
            "SM_SERVICE_COMMIT": release.name.split("-")[0],
        }


def launch() -> None:
    # The job can be loaded before the first deploy. Pin the directory once so
    # a concurrent switch cannot mix the old release's command with the new code.
    release = current(Path.cwd())
    if release is not None:
        book = Runbook.read(release)
        os.chdir(release)
        os.execvpe(book.start[0], book.start, book.environment(release))


if __name__ == "__main__":
    launch()
