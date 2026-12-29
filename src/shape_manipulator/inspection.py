"""Bounded, read-only views of an instance for the chief."""

from __future__ import annotations

import base64
import codecs
import json
import os
import re
import stat
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from functools import partial
from pathlib import Path
from tempfile import TemporaryFile
from typing import Any, BinaryIO, Iterator

from . import config
from .read_limits import ARTIFACT_BYTES, MAX_LINES, PAYLOAD_BYTES
from .store import Store

LOCAL_PATH = r"[\w ./+~()-]+"
TOKEN_PATTERN = r"(?<!\w)(?:gh[pousr]_|github_pat_|sk[-_]|xox[baprs]-|AKIA)[A-Za-z0-9_-]{12,}"


def public_config(home: Path) -> dict:
    return public_settings(config.load(home / "config.toml"), home)


def public_identifier(cfg: config.Config, value: Any, pattern: str = r"[\w./+~-]+") -> str | None:
    if value is None:
        return None
    if (not isinstance(value, str) or len(value) > 1024 or not re.fullmatch(pattern, value)
            or any(token and token in value for token in cfg.tokens.values())
            or "sm-research." in value or re.search(TOKEN_PATTERN, value)):
        return "[redacted]"
    return value


def public_routes(cfg: config.Config, settings: config.ImplementerSettings, routes: dict) -> dict:
    """Keep the effective pair and both fallbacks at the same point in time."""
    public = partial(public_identifier, cfg)
    result = {}
    for name, pair in config.effective_routes(settings, routes).items():
        saved = any(k in settings.pins for k in config.PACKET_IMPLEMENTER_KEYS) if name == "default" else name in routes
        result[public(name)] = {**{k: public(v) for k, v in pair.items()}, "source": "saved" if saved else "built-in"}
    overrides = {k: {"until": settings.expiries[k].isoformat(), "pinned": public(settings.fallback[k])}
                 for k in config.PACKET_IMPLEMENTER_KEYS if k in settings.expiries}
    if overrides:
        result["default"]["overrides"] = overrides
    return result


def public_policy_value(cfg: config.Config, key: str) -> int | float | bool | str | None:
    if key == "notify_command_configured":
        return bool(cfg.policy.get("notify_command"))
    if pair := config.ROLE_KEYS.get("policy." + key):
        role, field = pair
        return getattr(cfg.role_settings(role), field)
    value = cfg.policy[key]
    if key == "lesson_issue_repo":
        return public_identifier(cfg, value, r"[\w.-]+/[\w.-]+")
    if key == "chief_permission_mode":
        return public_identifier(cfg, value)
    if key in ("max_pending_proposals", "max_hands_on") and value == "none":
        return value
    if key == "chief_idle_seconds" and value == "off":
        return value
    return value if type(value) in (int, float, bool) else "[redacted]"


def public_settings(cfg: config.Config, home: Path) -> dict:
    from .launchd import job_templates

    public_text = partial(public_identifier, cfg)

    def agent(argv: list[str]) -> dict:
        # Commands can carry credentials in environment assignments, headers, URLs or scripts.
        executable = Path(argv[0]).name if argv and isinstance(argv[0], str) else ""
        if executable not in ("claude", "codex"):
            return {"harness": "custom"}
        result = {"harness": executable}
        if executable == "codex":
            if "app-server" in argv:
                result["harness"] = "codex app-server"
            elif "exec" in argv:
                result["harness"] = "codex exec"
        for i, arg in enumerate(argv):
            flag, sep, value = arg.partition("=")
            field = {"--model": "model", "-m": "model", "--effort": "reasoning_effort",
                     "--service-tier": "service_tier"}.get(flag)
            if field and (sep or i + 1 < len(argv)):
                result[field] = public_text(value if sep else argv[i + 1])
        return result

    repo_slug = r"[\w.-]+/[\w.-]+"
    agents = {"implementer": agent(cfg.agents["implementer"])}
    for role in config.ROLE_DEFAULTS:
        agents[role] = {"harness": "custom"} if cfg.custom(role) else vars(cfg.role_settings(role))
    sources = {"notify_command_configured" if key == "notify_command" else key: cfg.policy_source(key)
               for key in cfg.policy_defaults()}
    policy = {key: public_policy_value(cfg, key) for key in sources
              if "policy." + key not in config.ROLE_KEYS or key == "research_agent"}
    pins = cfg.research_thread_pins()
    for field in config.THREAD_KEYS.values():
        policy[f"research_thread_{field}"] = public_text(pins.get(field) or None)
    settings = config.ImplementerSettings(cfg.implementer)
    context_folder = config.context_folder(cfg.project)
    return {
        "server": {"host": public_text(cfg.host, r"[\w.:\[\]-]+"), "port": cfg.port,
                   "db_path": public_text(str(cfg.db_path), LOCAL_PATH)},
        "project": {"name": public_text(cfg.name, LOCAL_PATH), "merge_policy": cfg.merge_policy,
                    "base_branch": public_text(cfg.base_branch),
                    "github": public_text(cfg.project.get("github"), repo_slug),
                    "repo_path": public_text(cfg.project.get("repo_path"), LOCAL_PATH),
                    "context_path": public_text(str(context_folder) if context_folder else None, LOCAL_PATH),
                    "worktree_root": public_text(cfg.project.get("worktree_root") or str(home / "worktrees"), LOCAL_PATH)},
        "service": {"runbook": public_text(cfg.service_runbook, LOCAL_PATH)},
        "agents": agents,
        "implementer": {"service_tier": public_text(settings.values.get("service_tier"))},
        "implementer_overrides": {
            key: {"until": until.isoformat(), "pinned": public_text(settings.pins.get(key))}
            for key, until in settings.expiries.items() if key == "service_tier"
        },
        "policy": policy,
        "policy_sources": sources,
        "routes": public_routes(cfg, settings, cfg.routes),
        "timer_seconds": {role: job["StartInterval"] for role, job in job_templates(cfg).items()
                          if "StartInterval" in job},
    }


def event_page(store: Store, kinds: list[str], subject: str | None, after: int, limit: int,
               since: str | None = None, *, include_candidates: bool = False, paged: bool = False) -> dict:
    # Limit what leaves SQLite even when a single wiki event contains an entire rebuild.
    identity = "actor, subject" if paged else """
                    CASE WHEN length(actor)>512 THEN substr(actor,1,512)||'…' ELSE actor END AS actor,
                    CASE WHEN length(subject)>1024 THEN substr(subject,1,1024)||'…' ELSE subject END AS subject"""
    sql = f"SELECT seq, ts, kind, {identity}, substr(CAST(payload AS BLOB),1,?) AS payload FROM events"
    filters = ""
    params: list[Any] = []
    if not include_candidates:
        filters += " AND ledger != 'candidate'"
    if since is not None:
        filters += " AND ts >= ?"
        params.append(since)
    if kinds:
        filters += " AND kind IN (SELECT value FROM json_each(?))"
        params.append(json.dumps(kinds))
    if subject is not None:
        filters += " AND subject = coalesce((SELECT id FROM packets WHERE handle = ?), ?)"
        params.extend([subject.lower(), subject])
    rows = store.query(sql + " WHERE seq > ?" + filters + " ORDER BY seq LIMIT ?",
                       [PAYLOAD_BYTES + 1, after, *params, limit + 1])
    events = []
    for row in rows[:limit]:
        event = dict(row)
        raw = event["payload"]
        if len(raw) > PAYLOAD_BYTES:
            event["payload"] = {"preview_json": raw[:PAYLOAD_BYTES].decode("utf-8", errors="ignore")}
            event["payload_truncated"] = True
        else:
            event["payload"] = json.loads(raw)
        events.append(event)
    result = {"events": events, "next_after": events[-1]["seq"] if len(rows) > limit else None}
    if paged:
        result["total"] = store.query_one("SELECT count(*) FROM events WHERE 1" + filters, params)[0]
    return result


def interpreter_links() -> list[Path]:
    """Collect the link names Seatbelt checks on the way to sm's Python."""
    executable = Path(sys.executable)
    if not executable.is_absolute() or not executable.is_file():
        return []
    # A link target can itself contain a directory link (uv's minor-version
    # alias). Expand components in order, including .. relative to each link.
    pending = list(reversed(executable.parts))
    path = Path()
    links = []
    while pending:
        part = pending.pop()
        path = path.parent if part == ".." else path / part
        if path.is_symlink():
            # Bound the walk even if an upgrade changes the links mid-launch.
            if len(links) >= 40:
                return []
            links.append(path)
            pending.extend(reversed(path.readlink().parts))
            path = path.parent
    return links


@contextmanager
def open_readonly(path: Path, *, directory: bool = False):
    """Pin a permitted absolute path even if a worker replaces components during open."""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Expected an absolute path without ..")
    with ExitStack() as stack:
        fd = None
        for index, part in enumerate(path.parts):
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            if directory or index < len(path.parts) - 1:
                flags |= os.O_DIRECTORY
            fd = os.open(part, flags, dir_fd=fd)
            stack.callback(os.close, fd)
        if not directory:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Expected a regular file with a single link.")
        yield fd


def _read_artifact(directory: int, run_id: str, suffix: str, *,
                   tail_lines: int | None = None) -> tuple[str | list[str] | None, bool]:
    if not isinstance(run_id, str) or not re.fullmatch(r"run_[0-9A-HJKMNP-TV-Z]{26}", run_id):
        return None, False
    try:
        fd = os.open(run_id + suffix, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                return None, False
            size = info.st_size
            if tail_lines is None:
                if size <= ARTIFACT_BYTES:
                    return os.pread(fd, size, 0).decode("utf-8", errors="replace"), False
                # The PR target and merge instruction are at the end of the kickoff.
                half = ARTIFACT_BYTES // 2
                excerpt = os.pread(fd, half, 0) + b"\n[... omitted ...]\n" + os.pread(fd, half, size - half)
                return excerpt.decode("utf-8", errors="replace"), True
            tail = os.pread(fd, ARTIFACT_BYTES, max(0, size - ARTIFACT_BYTES))
            lines = tail.decode("utf-8", errors="replace").splitlines()
            return lines[-tail_lines:], size > ARTIFACT_BYTES or len(lines) > tail_lines
        finally:
            os.close(fd)
    except OSError:
        return None, False


def handoff_run(store: Store, home: Path, packet: dict, lines: int) -> dict:
    view = {"packet_id": packet["id"], "execution": packet["execution"], "run_id": packet["run_id"],
            "instructions_run_id": None, "instructions": None, "log_tail": None,
            "instructions_truncated": False, "log_truncated": False}
    if packet["execution"] != "handoff":
        return view
    # A failed thread/start can leave a run log and run_recorded without a run_started.
    latest = store.query_one(
        "SELECT json_extract(payload,'$.run_id') FROM events WHERE subject=? AND (kind IN ('run_started','run_resumed')"
        " OR (kind='run_recorded' AND json_extract(payload,'$.role')='implementer')) ORDER BY seq DESC LIMIT 1",
        (packet["id"],))
    job = packet.get("restack_job") or {}
    if job.get("stage") == "agent":
        view["run_id"] = job["run_id"]
    elif latest:
        view["run_id"] = latest[0]
    if not view["run_id"]:
        return view
    kickoff = store.query_one(
        "SELECT json_extract(payload,'$.run_id') FROM events WHERE subject=? AND kind='run_started'"
        " AND json_extract(payload,'$.resumed') IS NOT 1 ORDER BY seq DESC LIMIT 1", (packet["id"],))
    view["instructions_run_id"] = kickoff[0] if kickoff else None
    try:
        directory = os.open(home / "runs", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return view
    try:
        if kickoff:
            view["instructions"], view["instructions_truncated"] = _read_artifact(directory, kickoff[0], ".kickoff.txt")
        view["log_tail"], view["log_truncated"] = _read_artifact(directory, view["run_id"], ".log", tail_lines=lines)
    finally:
        os.close(directory)
    return view


class PRReadError(ValueError):
    """Safe to return to an investigator or print at the CLI."""


class GitHubHTTPError(PRReadError):
    def __init__(self, status: int):
        self.status = status
        if status in (401, 403):
            super().__init__("Missing GitHub permission for this read. Check the server's gh login and repository access.")
        else:
            super().__init__(f"GitHub read failed (HTTP {status}).")


@contextmanager
def gh_output(args: list[str], *, cwd: Path | None = None, include_status: bool = False) -> Iterator[BinaryIO]:
    # gh authenticates itself. Its diagnostics can contain headers or remote response bodies.
    operation = " ".join(args[:2]) if args[0] != "api" else "api"
    env = {k: v for k, v in os.environ.items() if k != "GH_REPO"}
    if include_status:
        args = [*args, "--include", "--allow-escape-sequences"]
    with TemporaryFile() as output:
        try:
            result = subprocess.run(["gh", *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                    stdout=output, stderr=subprocess.DEVNULL, timeout=45)
        except subprocess.TimeoutExpired:
            raise PRReadError(f"gh {operation} timed out") from None
        except OSError:
            raise PRReadError("Could not start gh for the project") from None
        output.seek(0)
        if include_status:
            # gh api --include writes the final HTTP response, including after a log redirect.
            match = re.match(rb"HTTP/[0-9.]+ ([0-9]{3})\b", output.readline(1024))
            if not match:
                raise PRReadError("Could not read GitHub HTTP status. Check the server's gh login.")
            status = int(match[1])
            if status != 200:
                raise GitHubHTTPError(status)
            while True:
                line = output.readline(65536)
                if line in (b"\n", b"\r\n"):
                    break
                if not line.endswith(b"\n"):
                    raise PRReadError("Invalid GitHub response headers")
        if result.returncode:
            raise PRReadError(f"gh {operation} failed (exit {result.returncode})")
        yield output


def _gh_read(args: list[str], *, cwd: Path | None = None, limit: int = -1) -> bytes:
    with gh_output(args, cwd=cwd) as output:
        return output.read(limit)


def parse_pr_url(url: str) -> tuple[str, str, str, str]:
    pr = re.fullmatch(r"https://([\w.-]+)/([\w.-]+)/([\w.-]+)/pull/([1-9][0-9]*)", url, re.ASCII)
    if not pr or any(part in (".", "..") for part in pr.groups()):
        raise PRReadError("Invalid recorded PR URL")
    return pr.groups()


def project_repository(cfg: config.Config) -> tuple[str, str, str]:
    github = cfg.project.get("github")
    if github:
        if not isinstance(github, str):
            raise PRReadError("Invalid project GitHub repository")
        project_url = "https://" + (github if github.count("/") == 2 else f"github.com/{github}")
    elif cfg.project.get("repo_path"):
        checkout = Path(cfg.project["repo_path"]).expanduser()
        project_url = _gh_read(["repo", "view", "--json", "url", "--jq", ".url"], cwd=checkout).decode().strip()
    else:
        raise PRReadError("No GitHub repository configured for this project")
    match = re.fullmatch(r"https://([\w.-]+)/([\w.-]+)/([\w.-]+)", project_url, re.ASCII)
    if not match or any(part in (".", "..") for part in match.groups()):
        raise PRReadError("Invalid project GitHub repository")
    return match.groups()


def project_pr(cfg: config.Config, url: str) -> tuple[str, str, str, str]:
    host, owner, repo, number = parse_pr_url(url)
    if tuple(s.casefold() for s in project_repository(cfg)) != (host.casefold(), owner.casefold(), repo.casefold()):
        raise PRReadError("The recorded PR is outside the project repository")

    return host, owner, repo, number


def _file_at_head(host: str, owner: str, repo: str, head: str, path: str, limit: int) -> bytes:
    api = ["api", "--hostname", host]
    # An immutable git blob distinguishes a file from a tree and reads symlinks as stored.
    query = ("query($owner:String!,$repo:String!,$expr:String!){repository(owner:$owner,name:$repo)"
             "{object(expression:$expr){__typename oid}}}")
    lookup = json.loads(_gh_read([*api, "graphql", "-f", "query=" + query, "-f", "owner=" + owner,
                                  "-f", "repo=" + repo, "-f", f"expr={head}:{path}"]))
    blob = lookup["data"]["repository"]["object"]
    if not blob or blob["__typename"] != "Blob":
        raise PRReadError("File not found at the PR head")
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", blob["oid"]):
        raise PRReadError("GitHub returned an invalid file object")
    return _gh_read([*api, f"repos/{owner}/{repo}/git/blobs/{blob['oid']}",
                     "-H", "Accept: application/vnd.github.raw+json", "--allow-escape-sequences"], limit=limit)


def _file_excerpt(content: bytes, truncated: bool) -> dict:
    truncated = truncated or len(content) > ARTIFACT_BYTES
    try:
        text = codecs.getincrementaldecoder("utf-8")().decode(content[:ARTIFACT_BYTES], final=not truncated)
        return {"content": text, "encoding": "utf-8", "content_truncated": truncated}
    except UnicodeDecodeError:
        raw_limit = ARTIFACT_BYTES // 4 * 3
        return {"content": base64.b64encode(content[:raw_limit]).decode("ascii"), "encoding": "base64",
                "content_truncated": truncated or len(content) > raw_limit}


def pr_secrets(cfg: config.Config) -> list[bytes]:
    gh_tokens = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
    return sorted((s.encode() for s in (*cfg.tokens.values(), *(os.getenv(k) for k in gh_tokens)) if s),
                  key=len, reverse=True)


_BEARER_SCHEME = rb"(?i:Bearer[ \t]+)"
_BEARER_VALUE = re.compile(rb"[A-Za-z0-9._~+/=-]+")
_HORIZONTAL_SPACE = re.compile(rb"[ \t]*")
_TOKEN_TAIL = re.compile(rb"[A-Za-z0-9_-]*")
_SM_TOKEN = rb"sm-(?:thread|research|implementer|device)\.[A-Za-z0-9_-]+"
_GITHUB_TOKEN = rb"(?:gh[pousr]_|github_pat_)[A-Za-z0-9_-]+"


def redact_pr(secrets: list[bytes], data: bytes) -> bytes:
    data = re.sub(rb"(" + _BEARER_SCHEME + rb")" + _BEARER_VALUE.pattern, rb"\1[redacted]", data)
    for secret in secrets:
        data = data.replace(secret, b"[redacted]")
    data = re.sub(_SM_TOKEN + b"|" + _GITHUB_TOKEN, b"[redacted]", data)
    return re.sub(TOKEN_PATTERN.encode(), b"[redacted]", data)


def client_public(data: dict, cfg: config.Config) -> dict:
    # Also protect credentials pasted into public text such as a wiki page or
    # activity entry. JSON escaping would hide word boundaries and whitespace.
    secrets = pr_secrets(cfg)
    for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
                "CODEX_API_KEY", "OPENAI_API_KEY"):
        if value := os.environ.get(key):
            secrets.append(value.encode())
    secrets.sort(key=len, reverse=True)

    def clean(value):
        if isinstance(value, str):
            return redact_pr(secrets, value.encode()).decode()
        if isinstance(value, dict):
            return {clean(k): clean(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [clean(v) for v in value]
        return value

    return clean(data)


# Group 1 is the credential. An sm prefix can start inside another token
# and extend beyond its terminating dot. Look ahead only for sm, where
# dots bound each run even on a line full of repeated prefixes.
_LOG_TOKENS = (
    re.compile(rb"(?=(" + _SM_TOKEN + rb"))"),
    re.compile(rb"(" + _GITHUB_TOKEN + rb")"),
    re.compile(rb"(" + TOKEN_PATTERN.encode() + rb")"),
)


def redacted_pr_chunks(stream: BinaryIO, secrets: list[bytes]) -> Iterator[bytes]:
    """Match on the original bytes, including overlaps between credential types."""
    # Delay emission until every literal and the minimum match of every
    # token prefix is visible. Only whitespace and token bodies are unbounded.
    overlap = max(32, max(map(len, secrets), default=0))
    carry = b""
    mask = bytearray()
    in_spaces = in_bearer = in_token = False
    masked = False
    emitted = 0
    while True:
        chunk = stream.read(64 * 1024)
        data = carry + chunk
        mask.extend(bytes(len(chunk)))

        def hide(start: int, end: int) -> None:
            mask[start:end] = b"\x01" * (end - start)

        # Continue runs from the end of the previous read, even if their
        # scheme or prefix has already fallen out of the overlap.
        pos = len(carry)
        if in_spaces:
            pos = _HORIZONTAL_SPACE.match(data, pos).end()
        if in_bearer or in_spaces:
            value = _BEARER_VALUE.match(data, pos)
            if value:
                hide(pos, value.end())
            in_spaces = pos == len(data)
            in_bearer = bool(value and value.end() == len(data))
        if in_token:
            end = _TOKEN_TAIL.match(data, len(carry)).end()
            hide(len(carry), end)
            in_token = end == len(data)

        for secret in secrets:
            start = data.find(secret)
            while start >= 0:
                hide(start, start + len(secret))
                start = data.find(secret, start + 1)
        for pattern in _LOG_TOKENS:
            # Reserve a byte of overlap for TOKEN_PATTERN's word boundary.
            for match in pattern.finditer(data, 1 if emitted else 0):
                start, end = match.span(1)
                hide(start, end)
                if end == len(data):
                    in_token = True
        for scheme in re.finditer(_BEARER_SCHEME, data):
            value = _BEARER_VALUE.match(data, scheme.end())
            if value:
                hide(*value.span())
                if value.end() == len(data):
                    in_bearer = True
            elif scheme.end() == len(data):
                in_spaces = True

        cut = max(0, len(data) - overlap) if chunk else len(data)
        # Emit a single placeholder even when a masked run spans many reads.
        clean = bytearray()
        pos = 0
        for match in re.finditer(rb"\x01+", mask[:cut]):
            clean.extend(data[pos:match.start()])
            if match.start() or not masked:
                clean.extend(b"[redacted]")
            pos = match.end()
        clean.extend(data[pos:cut])
        if cut:
            masked = bool(mask[cut - 1])
        if clean:
            yield bytes(clean)
        if not chunk:
            return
        emitted += cut
        carry, mask = data[cut:], mask[cut:]


def pr_read(home: Path, url: str, path: str | None, diff: bool, *, paged: bool = False) -> dict:
    if path is not None and (not isinstance(path, str) or any(p in ("", ".", "..") for p in path.split("/"))
                             or len(path.encode()) > 4096 or "\\" in path or any(ord(c) < 32 for c in path)):
        raise PRReadError("path must be a repository-relative file path without traversal")
    cfg = config.load(home / "config.toml")
    host, owner, repo, number = project_pr(cfg, url)
    view = ["pr", "view", number, "--repo", f"{host}/{owner}/{repo}", "--json"]
    meta = json.loads(_gh_read([*view, "url,title,body,state,headRefOid,baseRefName,baseRefOid,changedFiles,files"]))
    if not isinstance(meta["url"], str) or meta["url"].casefold() != url.casefold():
        raise PRReadError("GitHub returned a different PR from the one recorded")
    head = meta["headRefOid"]
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head):
        raise PRReadError("GitHub returned no valid PR head SHA")

    secrets = pr_secrets(cfg)
    redact = partial(redact_pr, secrets)

    def clean(value: str) -> str:
        return redact(value.encode()).decode()

    body = redact(meta["body"].encode())
    paths = []
    remaining = ARTIFACT_BYTES // 2
    for file in meta["files"]:
        name = clean(file["path"])
        cost = len(json.dumps(name, ensure_ascii=False).encode()) + 1
        if not paged and cost > remaining:
            break
        paths.append(name)
        remaining -= cost
    result = {"url": clean(url), "title": clean(meta["title"]), "state": meta["state"], "head_sha": head,
              "base": clean(meta["baseRefName"]),
              "body": (body if paged else body[:ARTIFACT_BYTES // 2]).decode("utf-8", "ignore"),
              "body_truncated": not paged and len(body) > ARTIFACT_BYTES // 2,
              "files": paths, "files_truncated": len(paths) < meta["changedFiles"], "changed_files": meta["changedFiles"]}

    # Read beyond the excerpt so a credential straddling its edge is still recognized.
    limit = -1 if paged else ARTIFACT_BYTES + max([256, *map(len, secrets)])
    if path is not None:
        data = _file_at_head(host, owner, repo, head, path, limit)
        result["path"] = clean(path)
        content = redact(data)
        if paged:
            try:
                result.update(content=content.decode(), encoding="utf-8", content_truncated=False)
            except UnicodeDecodeError:
                result.update(content=base64.b64encode(content).decode("ascii"), encoding="base64", content_truncated=False)
        else:
            result.update(_file_excerpt(content, len(data) == limit))
    elif diff:
        data = _gh_read(["pr", "diff", url, "--color", "never"], limit=limit)
        # The PR diff endpoint follows the live PR, so verify both tips before citing it.
        tips = json.loads(_gh_read([*view, "headRefOid,baseRefOid"]))
        if any(tips[key] != meta[key] for key in ("headRefOid", "baseRefOid")):
            raise PRReadError("The PR changed while reading its diff. Retry pr_read.")
        content = redact(data).decode("utf-8", "replace").encode()
        result["diff"] = (content if paged else content[:ARTIFACT_BYTES]).decode("utf-8", "ignore")
        result["diff_truncated"] = not paged and (len(content) > ARTIFACT_BYTES or len(data) == limit)
    return result
