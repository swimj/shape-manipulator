"""Manage interactive Codex research threads and their private checkouts."""

from __future__ import annotations

import json
import os
import secrets
import shlex
import shutil
import sys
import tempfile
import tomllib
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from typing import Any

import tomlkit

from . import codex_app, codex_permissions, handoff_socket, inspection, research
from .adapters import codex
from .agents import locked, prompt
from .codex_permissions import PROFILE
from .codex_trust import trust_worktree
from .config import Config, LockBusy, lock_config_directory
from .core import Caller, Core, HandleError
from .dispatch import Project, run_cmd
from .store import Store

APP_SERVER = ["codex", "app-server", "--listen", "stdio://"]
OPENED = "research_thread_opened"
CLOSED = "research_thread_closed"
READ_SERVER = "sm_research"
CONNECTION = "reads.json"


def references(core: Core, caller: Caller, refs: list[str]) -> list[dict]:
    result = []
    for ref in refs:
        if ref.endswith(".md"):
            view = core.wiki_read(caller, ref)
            if not view["exists"]:
                raise HandleError(f"no wiki page {ref!r}")
        elif ref.startswith("itm_"):
            view = core.item_get(caller, ref)
        elif ref.startswith("ten_"):
            view = core.tension_get(caller, ref)
        elif ref.startswith("q-"):
            view = core.research_get(caller, ref)
            if view["state"] != "answered" or view["report"] is None:
                raise HandleError(f"research question {ref} is {view['state']} and has no final answer to include")
        elif ref.startswith("hin_"):
            view = core.handin_get(caller, ref)
            if view["state"] not in ("accepted", "reference"):
                raise HandleError(f"hand-in {ref} is {view['state']}. Use an accepted hand-in or a filed reference.")
        else:
            view = core.packet_get(caller, ref)
        result.append({"ref": ref, "record": view})
    return result


def source_label(thread_id: str, topic: str) -> str:
    return f"Research thread {thread_id}: {' '.join(topic.split())}"[:160]


def seed(project: str, thread_id: str, topic: str, context: list[dict], commit: str, tools: list[str]) -> str:
    command = shlex.join(["sm", "-i", project, "handoff", "--source", source_label(thread_id, topic)])
    return (
        f"Justin leads this research on {topic}\n"
        f"The read-only checkout stays pinned to the opening commit {commit}. "
        "The supplied sm records below are snapshots from opening. Use live web search for public facts.\n"
        f"Use {READ_SERVER} for current sm state, including records outside those snapshots. "
        f"Your read-only tools are {', '.join(tools)}. Use status(peek=true) for the digest. "
        "Cite the PR and head SHA for pr_read. When it matters, say which findings rely on the pinned "
        "checkout, opening snapshots or live lookups. If a lookup fails, disclose the limit.\n"
        "Hand-ins provide text and attachment metadata only. Say when an unopened attachment limits the answer. "
        "You cannot open attachments, other worktrees or chief memory.\n\n"
        f"{prompt('research-standards.md')}\n"
        "Only when Justin asks for a hand-in, send a self-contained brief to the chief’s inbox with findings, "
        "sources, open points and wiki-worthy facts (suggest a page for each).\n"
        f"{command} --summary <one-line-summary> --body-file - (UTF-8 stdin)\n"
        'Use $TMPDIR. Repeat --attach "$TMPDIR/notes.md" (10 regular files maximum, 10 MiB each, 32 MiB total). '
        "Closing deletes $TMPDIR but preserves submissions. Return the hand-in ID.\n\n"
        f"sm snapshots (JSON)\n{json.dumps(context, ensure_ascii=False, indent=2)}"
    )


def join_command(project: str, thread_id: str) -> str:
    return shlex.join(["sm", "-i", project, "research-thread", "join", thread_id])


def list_threads(store: Store, project: str) -> list[dict]:
    rows = store.query("""
        SELECT o.subject AS thread_id, json_extract(o.payload, '$.topic') AS topic,
               o.ts AS opened_at, c.seq AS closed_seq
        FROM events o LEFT JOIN events c ON c.subject=o.subject AND c.kind=?
        WHERE o.kind=? ORDER BY o.seq
    """, (CLOSED, OPENED))
    return [{"thread_id": r["thread_id"], "topic": r["topic"], "opened_at": r["opened_at"],
             "state": "closed" if r["closed_seq"] else "open",
             "join_command": None if r["closed_seq"] else join_command(project, r["thread_id"])} for r in rows]


def require_open(store: Store, thread_id: str) -> None:
    if store.query_one("SELECT 1 FROM events WHERE kind=? AND subject=?", (CLOSED, thread_id)):
        raise HandleError(f"research thread {thread_id} is closed")


def _checkout(root: Path, project: Project, revision: str) -> Path:
    # Keep sm's Codex project layer above the pristine source tree. Git discovers
    # root/.git from code/ and core.worktree points back to the checked-out files.
    run_cmd(["git", "clone", "--local", "--no-checkout", "--no-tags", "--", str(project.repo.resolve()), str(root)])
    code = root / "code"
    code.mkdir()
    run_cmd(["git", "config", "core.worktree", str(code)], cwd=root)
    run_cmd(["git", "-c", "core.hooksPath=/dev/null", "checkout", "--detach", revision], cwd=code)
    return code


def _read_server(root: Path, tools: list[str]) -> dict:
    return {READ_SERVER: {
        "command": sys.executable, "args": ["-I", "-m", "shape_manipulator.thread_reads", str(root / CONNECTION)],
        "environment_id": "local", "enabled": True, "required": True,
        "default_tools_approval_mode": "approve", "enabled_tools": tools,
    }}


def _write_connection(cfg: Config, root: Path, tools: list[str], token: str) -> None:
    # The adapter reads this sibling of code/, .git/ and tmp/. Keep the key out
    # of Codex configuration, arguments, environment and protocol.
    if cfg.host not in ("127.0.0.1", "localhost", "::1"):
        raise HandleError("The research MCP server must be local")
    fd = os.open(root / CONNECTION, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump({"url": cfg.mcp_url, "token": token, "tools": tools}, stream)


def read_connection(path: Path) -> dict:
    """Reject linked or exposed credentials on sm join and independent app resumes."""
    try:
        with inspection.open_readonly(path) as fd, open(fd, closefd=False) as stream:
            if os.fstat(fd).st_mode & 0o077:
                raise ValueError
            data = json.load(stream)
        if (isinstance(data, dict) and set(data) == {"url", "token", "tools"}
                and isinstance(data["token"], str) and data["token"].startswith(research.THREAD_TOKEN_PREFIX)):
            return data
    except (ValueError, OSError):
        pass
    raise HandleError("Missing or invalid private research read connection")


def _settings(cfg: Config, root: Path, socket_path: Path, servers: dict, handoff_key: str) -> dict[str, Any]:
    # Allow the CLI's interpreter, libraries and package (also for editable dev installs).
    cli_bin = Path(sys.executable).parent
    filesystem = {":minimal": "read", "/bin": "read", "/usr/bin": "read", str(root / "code"): "read", str(root / ".git"): "read",
                  str(Path(sys.base_prefix).resolve()): "read", str(Path(sys.prefix).resolve()): "read",
                  str(Path(__file__).resolve().parent): "read", str(socket_path): "read",
                  str(root / "tmp"): "write"}
    # Apple ships git as a launcher for the active command-line tools.
    if sys.platform == "darwin":
        developer_dir = run_cmd(["xcode-select", "-p"]).strip()
        filesystem[str(Path(developer_dir).resolve())] = "read"
    search_path = [str(cli_bin), "/usr/bin", "/bin"]
    rg = shutil.which("rg")
    if rg:
        filesystem[str(Path(rg).resolve())] = "read"
        search_path.append(str(Path(rg).resolve().parent))
    if any((root / CONNECTION).is_relative_to(path) for path in filesystem if path.startswith("/")):
        raise HandleError("The research read credential would be accessible to the shell")
    network = {"enabled": True, "allow_local_binding": False, "domains": {}, "unix_sockets": {str(socket_path): "allow"}}
    profile = {"filesystem": filesystem, "network": network}
    env = {"PATH": os.pathsep.join(search_path),
           "TMPDIR": str(root / "tmp"), "SM_HANDOFF_SOCKET": str(socket_path),
           "SM_HANDOFF_KEY": handoff_key, "SM_INSTANCE": cfg.name}
    selection = codex.thread_settings(cfg)
    settings = {"model": selection.model}
    if selection.effort is not None:
        settings["model_reasoning_effort"] = selection.effort
    if "service_tier" in cfg.implementer:
        settings["service_tier"] = cfg.implementer["service_tier"]
    policy = codex_permissions.settings(profile)
    policy["features"]["mcp_connection_sharing"] = False
    return {**policy, "mcp_servers": servers,
            "shell_environment_policy": {"inherit": "none", "set": env},
            **settings}


def _disabled_servers(server: codex_app.AppServer, cwd: Path) -> dict:
    inherited = server.request("config/read", {"cwd": str(cwd)})["config"].get("mcp_servers") or {}
    if READ_SERVER in inherited:
        raise HandleError(f"Rename the inherited MCP server {READ_SERVER!r} in Codex. That name is reserved by sm.")
    return {key: {"enabled": False} for key in inherited}


def _check_thread(server: codex_app.AppServer, response: dict, allowed: dict, disabled: dict) -> None:
    if ((response.get("activePermissionProfile") or {}).get("id") != PROFILE
            or response.get("approvalPolicy") != "never"):
        raise HandleError("Codex did not select the research permission profile")
    status = server.request("mcpServerStatus/list", {"threadId": response["thread"]["id"]})
    codex_permissions.check_tools(status, allowed, disabled)


def prepare(cfg: Config, store: Store, caller: Caller, topic: str, refs: list[str], context: list[dict]) -> dict:
    home = cfg.instance_dir or cfg.db_path.parent
    project = Project.from_config(cfg, home)
    revision = project.fetch_base()
    folder = home.resolve() / "research-threads"
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink():
        raise HandleError("Expected a private research directory")
    root = Path(tempfile.mkdtemp(prefix="session-", dir=folder))
    handoff_key = secrets.token_urlsafe(32)
    read_key = research.THREAD_TOKEN_PREFIX + secrets.token_urlsafe(32)
    tools = research.read_handles(cfg)
    thread_id = None
    try:
        code = _checkout(root, project, revision)
        (root / "tmp").mkdir(mode=0o700)
        layer = root / ".codex"
        layer.mkdir()
        trust_worktree(root)
        with closing(codex_app.AppServer(APP_SERVER, cwd=code, env={})) as server:
            server.initialize(experimental=True)
            disabled = _disabled_servers(server, code)
            allowed = _read_server(root, tools)
            settings = _settings(cfg, root, handoff_socket.path(home), {**disabled, **allowed}, handoff_key)
            _write_connection(cfg, root, tools, read_key)
            layer_text = tomlkit.dumps(settings)
            (layer / "config.toml").write_text(layer_text)
            effective = server.request("config/read", {"cwd": str(code)})["config"]
            codex_permissions.check_config(effective, settings, allowed=allowed)
            response = server.request("thread/start", {"cwd": str(code), "permissions": PROFILE, "approvalPolicy": "never"})
            thread_id = response["thread"]["id"]
            _check_thread(server, response, allowed, disabled)
            server.request("thread/inject_items", {"threadId": thread_id, "items": [
                {"type": "message", "role": "user", "content": [
                    {"type": "input_text", "text": seed(cfg.name, thread_id, topic, context, revision, tools)}]}]})
            server.request("thread/name/set", {"threadId": thread_id, "name": f"Research: {topic}"})
        event = store.append(OPENED, actor=caller.actor, subject=thread_id,
                             payload={"thread_id": thread_id, "topic": topic, "refs": refs,
                                      "checkout": str(code), "commit": revision,
                                      "handoff_key_hash": research.token_hash(handoff_key),
                                      "read_key_hash": research.token_hash(read_key), "read_tools": tools,
                                      "config_hash": research.token_hash(layer_text)})
        return {"thread_id": thread_id, "seq": event.seq, "join_command": join_command(cfg.name, thread_id)}
    except BaseException:
        if thread_id is not None:
            with suppress(OSError, codex_app.AppServerError):
                codex_app.set_thread_archived(APP_SERVER, code, thread_id, archived=True)
        shutil.rmtree(root)
        raise


@contextmanager
def _session_lock(cfg: Config, store: Store, thread_id: str, *, joining: bool) -> Iterator[tuple[dict, locked]]:
    """Key the lock by the opening event so it outlives the private checkout."""
    row = store.query_one("SELECT seq, payload FROM events "
                          "WHERE kind=? AND subject=?", (OPENED, thread_id))
    if not row:
        raise HandleError(f"no research thread {thread_id!r} in {cfg.name}")
    home = cfg.instance_dir or cfg.db_path.parent
    try:
        with locked(home, f"research-join-{row['seq']}", shared=joining, wait=joining) as lock:
            yield json.loads(row["payload"]), lock
    except LockBusy as exc:
        raise HandleError(f"research thread {thread_id} is in use. Exit any terminal join and retry close.") from exc


def close(cfg: Config, store: Store, caller: Caller, thread_id: str) -> dict:
    home = cfg.instance_dir or cfg.db_path.parent
    with _session_lock(cfg, store, thread_id, joining=False) as (opened, _):
        cwd = Path(opened["checkout"])
        closed = store.query_one("SELECT seq, payload FROM events WHERE kind=? AND subject=?", (CLOSED, thread_id))
        if closed:
            seq, details = closed["seq"], json.loads(closed["payload"])
        else:
            details = {}
            try:
                codex_app.set_thread_archived(APP_SERVER, home, thread_id, archived=True)
            except (OSError, codex_app.AppServerError) as exc:
                details["archive_warning"] = f"Could not archive Codex thread: {exc}"
            seq = store.append(CLOSED, actor=caller.actor, subject=thread_id, payload=details).seq

        root = cwd.parent
        folder = home.resolve() / "research-threads"
        if cwd.name != "code" or root.parent != folder or not root.name.startswith("session-") or folder.is_symlink():
            raise HandleError(f"research thread is closed. Refusing to remove unexpected session path {root}")
        try:
            shutil.rmtree(root)
        except OSError as exc:
            if not isinstance(exc, FileNotFoundError) or root.exists():
                raise HandleError(f"research thread is closed. Retry close to remove {root}: {exc}") from exc
        return {"thread_id": thread_id, "state": "closed", "seq": seq, **details}


@contextmanager
def join(cfg: Config, store: Store, thread_id: str) -> Iterator[tuple[list[str], int]]:
    with _session_lock(cfg, store, thread_id, joining=True) as (opened, lock):
        require_open(store, thread_id)
        # Serialize preflight only. Terminal sessions can still overlap.
        cwd = Path(opened["checkout"])
        if not cwd.is_dir():
            raise HandleError(f"research checkout is missing: {cwd}")
        with lock_config_directory(cwd.parent):
            try:
                command = _resume(cfg, opened, thread_id, cwd)
            except codex_app.AppServerError:
                # Protocol errors may include the contents of inherited settings.
                raise HandleError("Codex could not verify the research thread. "
                                  "Check the MCP configuration and retry.") from None
        yield command, lock.f.fileno()


def _replace(path: Path, text: str) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(text.encode())
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def _verified_layer(path: Path, journal: Path, opening_hash: str | None) -> str:
    with inspection.open_readonly(path) as fd, open(fd, "rb", closefd=False) as stream:
        text = stream.read().decode()
    digest = research.token_hash(text)
    try:
        with inspection.open_readonly(journal) as fd, open(fd, closefd=False) as stream:
            expected = stream.read().splitlines()
    except FileNotFoundError:
        if opening_hash is None:  # Legacy thread without a digest.
            return text
        expected = [opening_hash]
    if len(expected) not in (1, 2) or digest not in expected:
        raise HandleError("Research thread configuration changed outside sm")
    if len(expected) == 2:
        # An interrupted replacement left either the original or the new file.
        _replace(journal, digest)
    return text


def _refresh_layer(path: Path, journal: Path, text: str, disabled: dict) -> dict:
    settings = tomllib.loads(text)
    servers = settings.get("mcp_servers", {})
    current = {key: spec for key, spec in servers.items() if key != READ_SERVER}
    if any(spec != {"enabled": False} for spec in current.values()):
        raise HandleError("Unexpected MCP definition in the research thread configuration")
    if current == disabled:
        return settings

    # Preserve the saved sm server verbatim, including its tool grant.
    doc = tomlkit.loads(text)
    table = doc.setdefault("mcp_servers", tomlkit.table())
    for name in current.keys() - disabled.keys():
        del table[name]
    for name in sorted(disabled.keys() - current.keys()):
        table[name] = disabled[name]
    if not table:  # Keep an empty table when a legacy thread loses its last server.
        doc["mcp_servers"] = tomlkit.table()
    updated = doc.as_string()
    settings["mcp_servers"] = disabled.copy()
    if READ_SERVER in servers:
        settings["mcp_servers"][READ_SERVER] = servers[READ_SERVER]
    if tomllib.loads(updated) != settings:
        raise HandleError("Could not safely update the research thread configuration")
    digest = research.token_hash(updated)
    # Keep both possible digests beside the checkout, outside the shell's grants,
    # until the atomic rename commits. Never bless a reread of the replaced file.
    _replace(journal, f"{research.token_hash(text)}\n{digest}")
    if path.read_bytes() != text.encode():
        raise HandleError("Research thread configuration changed outside sm")
    _replace(path, updated)
    _replace(journal, digest)
    return settings


def _resume(cfg: Config, opened: dict, thread_id: str, cwd: Path) -> list[str]:
    layer = cwd.parent / ".codex/config.toml"
    journal = cwd.parent / "config.sha256"
    layer_text = _verified_layer(layer, journal, opened.get("config_hash"))
    allowed = {}
    if "read_key_hash" in opened:
        connection = read_connection(cwd.parent / CONNECTION)
        if (research.token_hash(connection["token"]) != opened["read_key_hash"]
                or connection["tools"] != opened["read_tools"] or connection["url"] != cfg.mcp_url):
            raise HandleError("Research thread read connection changed since opening")
        allowed = _read_server(cwd.parent, opened["read_tools"])
    with closing(codex_app.AppServer(APP_SERVER, env={}, cwd=cwd)) as server:
        server.initialize(experimental=True)
        # Read outside the project. Its layer can mask a reserved name, or fail
        # to load if a removed server's disable entry now lacks a transport.
        disabled = _disabled_servers(server, cwd.parent.parent)
        settings = _refresh_layer(layer, journal, layer_text, disabled)
        effective = server.request("config/read", {"cwd": str(cwd)})["config"]
        codex_permissions.check_config(effective, settings, allowed=allowed)
        codex_app.restore_thread(server.request, cwd, thread_id)
        response = server.request("thread/resume", {"threadId": thread_id, "cwd": str(cwd)})
        if response["thread"]["id"] != thread_id:
            raise HandleError("Codex resumed a different research thread")
        _check_thread(server, response, allowed, disabled)
    # account/read loads config without the project layer that defines PROFILE.
    # Keep default_permissions in that layer so it resolves with the definition.
    return ["codex", "resume", "--no-daemon", "-C", str(cwd), "-a", "never", "--search", thread_id]
