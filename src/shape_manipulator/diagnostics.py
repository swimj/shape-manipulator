"""Project diagnostics and collections, private approvals and bounded app requests."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlencode, urlsplit

if TYPE_CHECKING:
    from .config import Config

TOKEN_FILE = "diagnostic-tokens.toml"
MAX_FILE = 64 * 1024
TIMEOUT = 10
NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{0,63}")
LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"


class DiagnosticError(ValueError):
    """Only fixed, public messages may cross the tool boundary."""


class RequestError(DiagnosticError):
    def __init__(self, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


def origin_of(url: str) -> str:
    """Only accept unambiguous ASCII authorities. Compare the entire origin literally."""
    if (not isinstance(url, str) or not url.isascii() or not url.isprintable()
            or len(url) > 2048 or any(c in url for c in " \\?#")):
        raise DiagnosticError("Expected a diagnostic URL without query, fragment or whitespace")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise DiagnosticError("Invalid diagnostic host or port") from None
    host = parts.hostname or ""
    if host == "::1":
        host = "[::1]"
    elif not re.fullmatch(rf"{LABEL}(?:\.{LABEL})*", host):
        raise DiagnosticError("Invalid diagnostic hostname")
    authority = host + (f":{port}" if port is not None else "")
    if parts.netloc != authority or port == 0 or parts.path.startswith("//"):
        raise DiagnosticError("Use a lowercase diagnostic host without userinfo and a valid port and path")
    if parts.scheme != "https" and not (parts.scheme == "http" and host in ("127.0.0.1", "[::1]")):
        raise DiagnosticError("Diagnostics require HTTPS or HTTP on 127.0.0.1 or [::1]")
    return f"{parts.scheme}://{authority}"


def validate_settings(settings: dict) -> dict:
    if not isinstance(settings, dict) or set(settings) - {"collections"} != {"declaration", "origins"}:
        raise DiagnosticError("[diagnostics] requires declaration and origins")
    names = settings.get("collections", [])
    if (not isinstance(names, list) or not all(isinstance(n, str) and NAME.fullmatch(n) for n in names)
            or len(set(names)) != len(names)):
        raise DiagnosticError("diagnostics.collections requires a list of distinct collection names")
    path = settings["declaration"]
    if (not isinstance(path, str) or not path.strip() or not path.isprintable()
            or Path(path).is_absolute() or not Path(path).parts or ".." in Path(path).parts):
        raise DiagnosticError("diagnostics.declaration must be a relative file path inside the repository")
    origins = settings["origins"]
    if not isinstance(origins, dict) or not origins:
        raise DiagnosticError("Approve at least one origin in diagnostics.origins")
    seen = set()
    for origin, names in origins.items():
        if origin_of(origin) != origin or not isinstance(names, list):
            raise DiagnosticError("Each diagnostic origin needs a scheme and host, optional port and list of credential names")
        for name in names:
            if not isinstance(name, str) or not NAME.fullmatch(name) or name in seen:
                raise DiagnosticError("Supply distinct credential names, each bound to one diagnostic origin")
            seen.add(name)
    return settings


def read_declaration(cfg: Config, declaration: str, kind: str) -> dict:
    """Read a bounded regular blob by object ID, never the checkout or a symlink."""
    repo = cfg.project.get("repo_path")
    if not repo:
        raise DiagnosticError(f"Set project.repo_path to read the {kind} declaration")
    path = str(Path(declaration))

    def git(*args):
        return subprocess.run(
            ["git", "--no-lazy-fetch", "--no-replace-objects", "--literal-pathspecs", *args],
            cwd=Path(repo).expanduser(), capture_output=True, check=True, timeout=3,
        ).stdout

    try:
        entry = git("ls-tree", "-lz", "--full-tree", f"refs/remotes/origin/{cfg.base_branch}", "--", path)
        mode, object_type, oid, size = entry.split(b"\t", 1)[0].split()
        if mode not in (b"100644", b"100755") or object_type != b"blob" or int(size) > MAX_FILE:
            raise ValueError
        data = git("cat-file", "blob", oid.decode("ascii"))
    except (OSError, ValueError, subprocess.SubprocessError):
        raise DiagnosticError(f"Expected a regular {kind} declaration up to 64 KiB on the fetched origin base") from None
    try:
        return tomllib.loads(data.decode())
    except (ValueError, RecursionError):
        raise DiagnosticError(f"Invalid TOML in the {kind} declaration") from None


def _text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _declaration(cfg: Config) -> dict:
    if not cfg.diagnostics:
        raise DiagnosticError("No diagnostics declared for this instance")
    endpoints = read_declaration(cfg, cfg.diagnostics["declaration"], "diagnostic")
    if not endpoints:
        raise DiagnosticError("The diagnostic declaration is empty")
    return endpoints


def _is_collection(spec) -> bool:
    return isinstance(spec, dict) and spec.get("kind") == "collection"


def _resolve_url(cfg: Config, spec: dict, key: str) -> str:
    """Expand paths literally before URL validation. Never let a path replace the authority."""
    url = spec.get(key)
    if not isinstance(url, str):
        raise DiagnosticError("Expected a diagnostic URL or path")
    if not url.startswith("/"):
        return url
    credential = spec.get("credential")
    if not _text(credential) or not NAME.fullmatch(credential):
        raise DiagnosticError("Set credential in the declaration to use a root-relative path")
    # validate_settings ensures a credential belongs to at most one origin.
    for origin, names in cfg.diagnostics["origins"].items():
        if credential in names:
            return origin + url
    raise DiagnosticError("Approve the credential in [diagnostics.origins] in private config.toml")


def _refusal(cfg: Config, spec: dict, origin: str) -> str | None:
    approvals = cfg.diagnostics["origins"]
    if "credential" in spec and (not _text(spec["credential"]) or not NAME.fullmatch(spec["credential"])):
        raise DiagnosticError("Invalid diagnostic credential name")
    if origin not in approvals:
        return "Diagnostic host, scheme or port is not approved for this instance"
    if "credential" in spec and spec["credential"] not in approvals[origin]:
        return "Diagnostic credential is not approved for this origin"
    return None


def collection(cfg: Config, name: str) -> dict:
    """Only the collector can use these addresses. Require a separate private opt-in."""
    if name not in (cfg.diagnostics or {}).get("collections", []):
        raise DiagnosticError("Collection disabled")
    spec = _declaration(cfg).get(name)
    if (not _is_collection(spec) or set(spec) - {"kind", "read", "confirm", "credential"}
            or not all(_text(spec.get(key)) for key in ("read", "confirm"))):
        raise DiagnosticError("Expected a declared collection with read and confirm URLs")
    read = _resolve_url(cfg, spec, "read")
    confirm = _resolve_url(cfg, spec, "confirm")
    origin = origin_of(read)
    if (not origin.startswith("https://") or origin_of(confirm) != origin
            or _address(read) == _address(confirm)):
        raise DiagnosticError("Use distinct read and confirm URLs on the same HTTPS origin")
    if refusal := _refusal(cfg, spec, origin):
        raise DiagnosticError(refusal)
    return {**spec, "read": read, "confirm": confirm, "origin": origin}


def _address(url: str) -> str:
    """Match the actual HTTP target, including the implicit root path."""
    return origin_of(url) + (urlsplit(url).path or "/")


def _endpoints(cfg: Config) -> dict[str, tuple[dict, str | None]]:
    """Keep the public listing separate from the private request URL."""
    declaration = _declaration(cfg)
    # Don't offer a collection through a diagnostic alias, even before opt-in.
    reserved = set()
    for spec in declaration.values():
        if _is_collection(spec):
            for key in ("read", "confirm"):
                try:
                    reserved.add(_address(_resolve_url(cfg, spec, key)))
                except DiagnosticError:
                    pass  # An invalid URL can't be called, even as a diagnostic.
    endpoints = {}
    for name, spec in declaration.items():
        if _is_collection(spec) or name in cfg.diagnostics.get("collections", []):
            continue
        if (not NAME.fullmatch(name) or not isinstance(spec, dict)
                or set(spec) - {"purpose", "when", "url", "params", "credential"}
                or not all(_text(spec.get(key)) for key in ("purpose", "when", "url"))):
            raise DiagnosticError("Each named diagnostic needs purpose, when and url, with optional params and credential")
        try:
            url = _resolve_url(cfg, spec, "url")
        except DiagnosticError as exc:
            url = None
            spec["refusal"] = str(exc)
        else:
            if _address(url) in reserved:
                continue
            if refusal := _refusal(cfg, spec, origin_of(url)):
                spec["refusal"] = refusal
        params = spec.setdefault("params", {})
        if not isinstance(params, dict) or not all(NAME.fullmatch(k) and _text(v) for k, v in params.items()):
            raise DiagnosticError("Diagnostic params must map parameter names to descriptions")
        endpoints[name] = spec, url
    return endpoints


def list_endpoints(cfg: Config) -> list[dict]:
    return [{"endpoint": name, **spec} for name, (spec, _) in _endpoints(cfg).items()]


def token_for(cfg: Config, name: str) -> str:
    from .inspection import open_readonly

    path = cfg.instance_dir / TOKEN_FILE
    try:
        if path.is_relative_to(Path(cfg.project["repo_path"]).expanduser().resolve()):
            raise ValueError
        with open_readonly(path) as fd:
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > MAX_FILE:
                raise ValueError
            tokens = tomllib.loads(os.read(fd, MAX_FILE + 1).decode())
        token = tokens[name]
        if isinstance(token, str) and len(token) <= 4096 and re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
            return token
    except (OSError, KeyError, ValueError, RecursionError):
        pass
    raise DiagnosticError("Missing or invalid diagnostic credential. Check the private mode-0600 token file")


def call(cfg: Config, endpoint: str, params: dict[str, str] | None) -> dict:
    if not isinstance(endpoint, str) or not (entry := _endpoints(cfg).get(endpoint)):
        if endpoint == "deployment":
            raise DiagnosticError("Deployment diagnostic not declared")
        raise DiagnosticError("Undeclared diagnostic name. Check diagnostic_list")
    spec, url = entry
    if refusal := spec.get("refusal"):
        raise DiagnosticError(refusal)
    assert url is not None
    if params is None:
        params = {}
    if not isinstance(params, dict) or params.keys() - spec["params"].keys():
        raise DiagnosticError("Undeclared diagnostic parameter. Check diagnostic_list for accepted names")
    if not all(isinstance(v, str) and len(v) <= 1024 and v.isprintable() for v in params.values()):
        raise DiagnosticError("Diagnostic parameter values must be printable strings up to 1024 characters")
    query = urlencode(params)
    if len(query) > 4096:
        raise DiagnosticError("Diagnostic query exceeds 4096 bytes")
    token = token_for(cfg, spec["credential"]) if "credential" in spec else None
    status, body = request(url, token, query=query)
    try:
        text = body.decode()
    except UnicodeError:
        raise DiagnosticError("Diagnostic response must be UTF-8 text") from None
    if token and token in text:
        raise DiagnosticError("Diagnostic response withheld because it contains a credential")
    if endpoint == "deployment":
        # JSON escapes can hide an echo until the deployment reader decodes it.
        host = urlsplit(url).hostname
        try:
            decoded = json.dumps(json.loads(text), ensure_ascii=False)
        except (ValueError, RecursionError):
            decoded = text
        if (token and token in decoded) or (host and (host in text.lower() or host in decoded.lower())):
            raise DiagnosticError("Diagnostic response withheld because it contains private request data")
    return {"endpoint": endpoint, "status": status, "body": text}


def request(url: str, token: str | None, *, query: str = "", limit: int = MAX_FILE,
            confirm: list[str] | None = None, label: str = "Diagnostic") -> tuple[int, bytes]:
    # A private sm process gives the entire exchange a hard deadline, including
    # DNS, headers and a trickling body. Only stdin carries the request.
    try:
        response = subprocess.run(
            [sys.executable, "-I", "-m", "shape_manipulator.diagnostic_http"],
            input=json.dumps([url, query, token, limit, confirm]).encode(), env={}, timeout=TIMEOUT,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True,
        )
        header, _, body = response.stdout.partition(b"\n")
        status, error = json.loads(header)
    except subprocess.TimeoutExpired:
        raise RequestError(f"{label} request timed out after {TIMEOUT} seconds", retryable=True) from None
    except (OSError, ValueError, subprocess.SubprocessError):
        raise RequestError(f"{label} request failed", retryable=True) from None
    if error == "too large":
        raise RequestError(f"{label} response exceeds the {limit // 1024} KiB limit")
    if error == "incomplete response":
        raise RequestError(f"Incomplete {label.lower()} response", retryable=True)
    if error:
        raise RequestError(f"{label} {error}", retryable=status >= 500 or status in (401, 403, 408, 425, 429))
    return status, body
