"""On-demand comparisons of one hosted app with recorded packet merges."""

from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import diagnostics, inspection
from .config import Config, load_for_server, lock_config_directory
from .diagnostics import DiagnosticError
from .store import Store, now_iso

SHA = re.compile("[0-9a-fA-F]{40}")
TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?(?:Z|[+-]\d\d:\d\d)", re.ASCII)
CACHE = "deployment.json"


def _time(value):
    if value is not None:
        if not isinstance(value, str) or not TIME.fullmatch(value):
            raise ValueError
        datetime.fromisoformat(value)
    return value


def _health(value):
    if value is not None and type(value) is not bool:
        raise ValueError
    return value


def _sha(value):
    if isinstance(value, str) and SHA.fullmatch(value):
        return value.lower()
    return None


def _observation(data: dict) -> dict:
    """Build a new object with only the bounded v1 fields, including on cache reads."""
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
        raise ValueError
    schema = data.get("schema")
    if schema is not None and (not isinstance(schema, str) or not schema.strip()
                               or not schema.isprintable() or len(schema) > 128):
        raise ValueError
    parts = data.get("components")
    if not isinstance(parts, list) or not 1 <= len(parts) <= 16:
        raise ValueError
    components = []
    names = set()
    for part in parts:
        if not isinstance(part, dict) or "commit" not in part:
            raise ValueError
        name = part.get("name")
        if (not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", name)
                or name in names):
            raise ValueError
        names.add(name)
        commit = _sha(part["commit"])
        if commit is None and part["commit"] is not None:
            raise ValueError
        components.append({"name": name, "commit": commit, "healthy": _health(part.get("healthy")),
                           "deployed_at": _time(part.get("deployed_at")), "started_at": _time(part.get("started_at"))})
    return {"version": 1, "healthy": _health(data.get("healthy")), "schema": schema, "components": components}


def _previous(path: Path) -> dict | None:
    try:
        with inspection.open_readonly(path) as fd:
            data = json.loads(os.read(fd, diagnostics.MAX_FILE))
        result = _observation(data)
        if (checked := _time(data.get("checked_at"))) and (base := _sha(data.get("base_commit"))):
            return {**result, "checked_at": checked, "base_commit": base}
    except (OSError, ValueError, RecursionError):
        pass
    return None


def _save(path: Path, observation: dict) -> None:
    # Serialize only the replacement. A slow comparison mustn't roll back a newer observation.
    with lock_config_directory(path.parent):
        previous = _previous(path)
        if previous and previous["checked_at"] > observation["checked_at"]:
            return
        with NamedTemporaryFile(dir=path.parent, delete=False) as out:
            try:
                out.write(json.dumps(observation).encode())
                out.flush()
                os.replace(out.name, path)
            finally:
                Path(out.name).unlink(missing_ok=True)


def _merges(store: Store, packet_id: str | None) -> list[dict]:
    # merge_watches projects check_targets and fills missing SHAs from confirmed PRs.
    # Also count links from the merge itself, including those predating watches.
    rows = store.query("""
        SELECT p.id, p.handle, p.title, json_extract(e.payload,'$.pr_url') AS url,
               (SELECT json_group_array(CASE pr.type WHEN 'object' THEN json_extract(pr.value,'$.url') ELSE pr.value END)
                  FROM json_each(e.payload,'$.completion_input.prs') pr) AS urls,
               json_extract(e.payload,'$.completion.prs') AS legacy
        FROM merge_records m JOIN packets p ON p.id=m.packet_id JOIN events e ON e.seq=m.seq
        WHERE (? IS NULL OR p.id=?) ORDER BY m.seq DESC
    """, (packet_id, packet_id))
    packets = {}
    for row in rows:
        packet = packets.setdefault(row["id"], {"handle": row["handle"], "title": row["title"], "prs": {}})
        prs = packet["prs"]
        for url in json.loads(row["urls"]) or json.loads(row["legacy"] or "[]"):
            if isinstance(url, str):
                prs[url] = None
        if row["url"]:
            prs.setdefault(row["url"], None)
    for row in store.query("""
        SELECT packet_id, pr_url, json_extract(targets,'$.base') AS sha FROM merge_watches
        WHERE (? IS NULL OR packet_id=?) ORDER BY id
    """, (packet_id, packet_id)):
        if packet := packets.get(row["packet_id"]):
            packet["prs"][row["pr_url"]] = _sha(row["sha"])
    return list(packets.values())


def _compare(repo: Path, observation: dict, packets: list[dict], single: bool) -> dict:
    def git(*args: str) -> str:
        return subprocess.run(["git", "--no-lazy-fetch", "--no-replace-objects", *args], cwd=repo,
                              check=True, capture_output=True, timeout=15).stdout.decode("ascii").strip()

    # Walk once per distinct tip, not once per PR. Missing history can't prove absence.
    if git("rev-parse", "--is-shallow-repository") != "false":
        raise DiagnosticError("Cannot establish deployment ancestry in a shallow repository")
    base = observation["base_commit"]
    relevant = {sha for p in packets for sha in p["prs"].values()}
    relevant.update(part["commit"] for part in observation["components"])
    history = relevant.intersection(git("rev-list", base).splitlines())
    tips = {base: history}
    components = []
    for part in observation["components"]:
        commit = part["commit"]
        if commit is None:
            state = "not reported"
        elif commit not in history:
            try:
                known = git("cat-file", "-t", commit) == "commit"
            except subprocess.CalledProcessError:
                known = False
            state = "not on base" if known else "unknown commit"
        else:
            state = "on base"
            if commit not in tips:
                tips[commit] = relevant.intersection(git("rev-list", commit).splitlines())
        components.append({**part, "ancestry": state})

    comparable = all(c["commit"] in tips for c in components)
    results = []
    waiting = unknown = 0
    for packet in packets:
        commits = set(packet["prs"].values())
        row = {"handle": packet["handle"], "title": packet["title"], "prs": list(packet["prs"])}
        if not commits or not commits <= history:
            row.update(state="unknown", reason="Missing merge commit or not found on the fetched base")
        else:
            states = {}
            for component in components:
                ancestors = tips.get(component["commit"])
                state = "unknown" if ancestors is None else ("live" if commits <= ancestors else "waiting")
                states[component["name"]] = state
            if not comparable:
                row.update(state="unknown", reason="Cannot verify every component")
            else:
                row["state"] = "waiting" if "waiting" in states.values() else "live"
            if single or len(states) > 1:
                row["components"] = states
        if row["state"] == "waiting":
            waiting += 1
        elif row["state"] == "unknown":
            unknown += 1
        if single or row["state"] != "live":
            results.append(row)
    result = {**observation, "components": components,
              "state": "waiting" if waiting else "unknown" if unknown or not comparable else "live"}
    if not comparable:
        result["reason"] = "Cannot verify every component against the fetched base"
    if single:
        result["packet"] = results[0]
    else:
        result.update(waiting_total=waiting, unknown_total=unknown, packets=results)
    return result


def _fetch(cfg: Config) -> tuple[Path, str]:
    from .dispatch import CommandError, Project, run_cmd

    try:
        project = Project.from_config(cfg, cfg.instance_dir)
        base = project.fetch_base(lambda argv, cwd: run_cmd(argv, cwd=cwd, timeout=20))
        if not _sha(base):
            raise ValueError
        return project.repo, base
    except (OSError, ValueError, CommandError, subprocess.SubprocessError):
        raise DiagnosticError("Could not fetch the project base branch") from None


def check(home: Path, store: Store, packet_id: str | None) -> dict:
    cache = home / CACHE
    try:
        cfg = load_for_server(home)
        if not cfg:
            raise DiagnosticError("Could not read instance settings")
        if not cfg.diagnostics:
            raise DiagnosticError("Deployment diagnostic not declared")
        repo, base = _fetch(cfg)
        # Recheck approvals after the fetch, which can take several seconds.
        current = load_for_server(home)
        if not current or current.project != cfg.project:
            raise DiagnosticError("Cannot verify project settings after fetch")
        if not current.diagnostics:
            raise DiagnosticError("Deployment diagnostic not declared")
        response = diagnostics.call(current, "deployment", None)
        try:
            observation = _observation(json.loads(response["body"]))
        except (ValueError, RecursionError):
            raise DiagnosticError("Invalid deployment response. Expected version 1 and valid components") from None
        observation.update(checked_at=now_iso(), base_commit=base)
        packets = _merges(store, packet_id)
        if packet_id and not packets:
            raise DiagnosticError("No recorded merge for this packet")
        try:
            result = _compare(repo, observation, packets, packet_id is not None)
        except (OSError, UnicodeError, subprocess.SubprocessError):
            raise DiagnosticError("Could not verify Git ancestry on the fetched base") from None
        try:
            _save(cache, observation)
        except OSError:
            result["warning"] = "Could not save this deployment observation"
        return result
    except DiagnosticError as exc:
        return {"state": "unknown", "reason": str(exc), "checked_at": now_iso(), "last_success": _previous(cache)}
