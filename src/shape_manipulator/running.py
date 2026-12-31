"""Launch-time Git identity and the project server's local deployment snapshot."""

import asyncio
import json
import re
from http.client import HTTPException
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path


def _commit(value) -> str | None:
    return value.lower() if isinstance(value, str) and re.fullmatch("[0-9a-fA-F]{40}", value) else None


def installed_commit() -> str | None:
    """Read once at startup. An editable checkout has no installed Git revision."""
    try:
        source = distribution("shape-manipulator").read_text("direct_url.json")
        info = json.loads(source or "{}")["vcs_info"]
        if info["vcs"] == "git":
            return _commit(info["commit_id"])
    except (PackageNotFoundError, OSError, ValueError, KeyError, TypeError, RecursionError):
        pass
    return None


def _client():
    from . import client_service, client_store

    if not client_store.directory().exists():
        return None
    return client_service.health(client_service.settings(), timeout=1)


def _chief(home):
    from . import chief_attach

    status = chief_attach.query(home, "status", timeout=1)
    if status is None or status.get("running") is False:
        return None
    return status


async def _component(name, probe, *args):
    try:
        status = await asyncio.wait_for(asyncio.to_thread(probe, *args), timeout=2)
    except (OSError, HTTPException, ValueError, RecursionError):
        status = {}
    if status is None:
        return None
    return {"name": name, "commit": _commit(status.get("sm_commit"))}


async def snapshot(home: Path, commit: str | None) -> dict:
    parts = await asyncio.gather(
        _component("client-service", _client),
        _component("hosted-chief", _chief, home),
    )
    server = {"name": "project-server", "commit": commit}
    return {"version": 1, "components": [server] + [part for part in parts if part]}
