"""Private client service, Home Screen app, typed actions and resumable updates."""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import time
import tomllib
from contextlib import asynccontextmanager, closing, suppress
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from weakref import WeakValueDictionary

import uvicorn
from sse_starlette import EventSourceResponse
from starlette.background import BackgroundTasks
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, Router

from . import (
    chief_events, client_chat, client_phone, client_refresh, client_timing, client_writes, config, connection_log, handins,
    inspection, overview, running, settings_view,
)
from .client_push import Push
from .client_store import BATCH, ClientStore, WriteRefused, bearer_hash, directory
from .store import dumps, open_reader

LOOPBACK = "127.0.0.1"
POLL_SECONDS = 1.0
SEND_TIMEOUT = 6
PHONE_SEND_TIMEOUT = 3
PING_SECONDS = 3
NO_STORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


@dataclass(frozen=True)
class Settings:
    host: str = LOOPBACK
    port: int = 8736
    serve_host: str = ""

    def __post_init__(self):
        if self.host != LOOPBACK:
            raise ValueError(f"The client service can listen only on {LOOPBACK}")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("Expected a port from 1 to 65535")
        if not isinstance(self.serve_host, str) or (self.serve_host and not re.fullmatch(
                r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+ts\.net", self.serve_host)):
            raise ValueError("Expected an exact lowercase Tailscale DNS name ending in .ts.net")

    def accepts_host(self, request: Request) -> bool:
        allowed = {f"{self.host}:{self.port}"}
        if self.serve_host:
            allowed.update((self.serve_host, f"{self.serve_host}:443"))
        hosts = request.headers.getlist("host")
        return len(hosts) == 1 and hosts[0].lower() in allowed


def settings(**overrides) -> Settings:
    path = directory() / "server.toml"
    data = tomllib.loads(path.read_text()) if path.exists() else {}
    if data.keys() - {"host", "port", "serve_host"}:
        raise ValueError("Unknown setting in client server.toml")
    return Settings(**{**data, **{k: v for k, v in overrides.items() if v is not None}})


def _database(cfg: config.Config) -> os.stat_result:
    info = cfg.db_path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Expected a regular database file")
    return info


def _observe(store: ClientStore) -> bool:
    positions = {}
    for name in config.instances(include_unreadable=True):
        path = config.root() / name / "config.toml"
        try:
            cfg = config.load(path)
            info = _database(cfg)
            with closing(open_reader(cfg.db_path)) as db:
                db.execute("PRAGMA busy_timeout=100")
                seq = db.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]
            positions[name] = {"database": [info.st_dev, info.st_ino], "config": path.stat().st_mtime_ns,
                               "through_seq": seq, "status": "ready"}
        except (Exception, SystemExit):
            # Includes obsolete configurations. Do not serialize or log parser errors.
            positions[name] = {"status": "unavailable", "through_seq": None}
    return store.observe(positions)


def _error(status: int, error: str, **extra) -> Response:
    return JSONResponse({"error": error, **extra}, status_code=status, headers=NO_STORE)


class BadQuery(ValueError):
    pass


def _read(cfg: config.Config, home: Path, view: str, query: dict[str, str]) -> dict | None:
    def number(key: str, default=None, *, minimum=0, maximum=2**63 - 1):
        if key not in query:
            return default
        value = query.pop(key)
        if not re.fullmatch(r"[0-9]{1,19}", value) or not minimum <= int(value) <= maximum:
            raise BadQuery
        return int(value)

    if view == "snapshot":
        mode = query.pop("view", "live")
        packet = query.pop("selected_packet", None)
        after = number("revisions_after")
        if (query or mode not in ("full", "live")
                or (packet is not None and (mode != "live" or not re.fullmatch(r"pkt_[\w-]{1,128}", packet)))):
            raise BadQuery
        result = overview.snapshot(cfg, view=mode, revisions_after=after, selected_packet=packet)
        client_timing.snapshot(result.get("events", []))
        if expiries := config.ImplementerSettings(cfg.implementer).expiries:
            result["override_expires_at"] = min(expiries.values()).isoformat()
        return result
    if view in ("notices", "merges"):
        after = number("after", 0)
        limit = number("limit", 200 if view == "notices" else 50, minimum=1, maximum=500)
        if view == "notices":
            waiting = query.pop("waiting", "false")
            if query or waiting not in ("true", "false"):
                raise BadQuery
            return chief_events.notice_page(cfg, after, limit, waiting_only=waiting == "true")
        before = number("before", minimum=1)
        if query:
            raise BadQuery
        return overview.merge_page(cfg, after, before, limit)
    if query:
        raise BadQuery
    if view == "heartbeat":
        return overview.heartbeat(cfg)
    if view == "wiki":
        return overview.snapshot(cfg, view="wiki")
    if view == "settings":
        return settings_view.settings_view(cfg, home)
    if view == "settings/catalog":
        return settings_view.catalog_view(cfg, home)
    if view == "settings/research-catalog":
        return settings_view.research_catalog(cfg)
    if match := re.fullmatch(r"packets/(pkt_[\w-]{1,128})/landing", view):
        from . import landing
        from .store import Store

        with closing(Store(cfg.db_path.resolve(), initialize=False)) as store:
            with client_timing.measure("git"):
                return landing.preview(cfg, store, home, match[1])
    if match := re.fullmatch(r"handins/(hin_[\w-]{1,128})", view):
        return handins.app_detail(cfg, match[1])
    return None


def _project(name: str, view: str, query: dict[str, str], *, phone: bool = False,
             histories: ClientStore | None = None, encodings: str = "",
             snapshots: client_refresh.Snapshots | None = None, base: str = "") -> Response:
    # Never resolve prefixes, use the process-wide instance selector or accept a path.
    if name not in config.instances(include_unreadable=True):
        return _error(404, "unknown_project")
    home = config.root() / name
    try:
        cfg = config.load(home / "config.toml")
        if phone or view.split("/", 1)[0] != "settings":
            info = _database(cfg)
        bound = histories is not None and (view == "snapshot" or view.startswith("handins/")
                                           or phone and view.startswith("packets/"))
        history = histories.history(name, info) if bound else None
        live = not phone and view == "snapshot" and query.get("view", "live") == "live"
        data = client_phone.read(cfg, view) if phone else _read(cfg, home, view, query)
        if data is None:
            return _error(404, "not_found")
        if bound:
            if not history or not os.path.samestat(info, _database(cfg)):
                return _error(503, "project_unavailable")
            data["history_id"] = history
        # Phone reads already redact the source before formatting Markdown.
        if not phone:
            data = inspection.client_public(data, cfg)
        if live and history and snapshots:
            data = snapshots.refresh(name, data, base)
        return client_refresh.response(data, NO_STORE, encodings)
    except BadQuery:
        return _error(400, "invalid_parameters")
    except (Exception, SystemExit):
        return _error(503, "project_unavailable")


async def _json(request: Request, limit: int) -> dict:
    types = request.headers.getlist("content-type")
    if len(types) != 1 or types[0].split(";")[0].strip().lower() != "application/json":
        raise WriteRefused(415, "expected_json")

    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError
        return obj

    def invalid(value):
        raise ValueError

    body = bytearray()
    try:
        with client_timing.measure("upload"):
            async with asyncio.timeout(5):
                async for chunk in request.stream():
                    if len(body) + len(chunk) > limit:
                        raise WriteRefused(413, "request_too_large")
                    body.extend(chunk)
        data = json.loads(body.decode(), object_pairs_hook=unique, parse_constant=invalid, parse_float=invalid)
        if not isinstance(data, dict):
            raise ValueError
        json.dumps(data, ensure_ascii=False).encode()  # Reject unpaired surrogate escapes.
        return data
    except (ValueError, RecursionError, TimeoutError):
        raise WriteRefused(400, "invalid_request") from None


async def _pair(request: Request, store: ClientStore, *, phone: bool = False) -> Response:
    data = await _json(request, 1024)
    if not isinstance(data.get("code"), str) or (phone and data.keys() != {"code"}):
        return _error(400, "invalid_request")
    issued = await asyncio.to_thread(store.exchange, data["code"], phone=phone)
    if not issued:
        return _error(401, "invalid_code")
    if phone:
        response = JSONResponse({"device_id": issued["device_id"]}, headers=NO_STORE)
        client_phone.set_cookie(response, issued["token"])
        return response
    return JSONResponse(issued, headers=NO_STORE)


async def _projects(store: ClientStore, session: dict, *, phone: bool = False) -> dict:
    projects = await asyncio.to_thread(store.projects)
    projects.update(session)
    if not phone:
        projects.update(mini_id=store.mini_id, receipt_only=True, mac_chat=True, mac_delivery=True,
                        stream_baseline=True)
    return projects


class _Observer:
    def __init__(self, store: ClientStore):
        self.store = store
        self.last_scan = 0.0
        self.published = asyncio.Event()

    def fresh(self) -> bool:
        return time.monotonic() - self.last_scan < 10

    async def scan(self):
        changed = await asyncio.to_thread(_observe, self.store)
        self.last_scan = time.monotonic()
        if changed:
            # Back on the service loop after commit. Never clear an event a
            # reader might still be about to wait on.
            self.published.set()
            self.published = asyncio.Event()

    async def watch(self):
        while True:
            await asyncio.sleep(POLL_SECONDS)
            with suppress(Exception):
                await self.scan()


async def _events(observer: _Observer, digest: bytes, cursor: str | None, *,
                  report_access: bool = False, include_baseline: bool = False):
    store = observer.store
    if cursor is None:
        baseline = await asyncio.to_thread(store.projects)
        cursor = baseline["cursor"]
        yield {"event": "ready", "id": cursor, "data": json.dumps(baseline)}
    touched = time.monotonic()
    access = None
    while observer.fresh():
        # Capture before reading. A publication during the read or send
        # leaves this event set, even if several batches have arrived.
        published = observer.published
        checked = time.monotonic()
        touch = time.monotonic() - touched >= 60
        if report_access:
            session = await asyncio.to_thread(store.session, digest, touch=touch)
            if not session:
                return
            if session != access:
                if access is None and include_baseline:
                    # This is the replay target, never a resumable SSE ID.
                    yield {"event": "baseline", "data": json.dumps(await _projects(store, session))}
                else:
                    yield {"event": "access", "data": json.dumps(session)}
                access = session
        elif not await asyncio.to_thread(store.authorize, digest, touch=touch):
            return
        if touch:
            touched = time.monotonic()
        rows = await asyncio.to_thread(store.after, cursor)
        if rows is None:
            yield {"event": "reload", "id": "", "data": '{"reason":"unknown_cursor"}'}
            return
        for cursor, changes in rows:
            # A backlogged client can spend several seconds sending one batch.
            if time.monotonic() - checked >= POLL_SECONDS:
                if not await asyncio.to_thread(store.authorize, digest, touch=False):
                    return
                checked = time.monotonic()
            yield {"event": "changes", "id": cursor, "data": changes}
        if len(rows) < BATCH:
            # Other processes can change access or publish without signaling.
            with suppress(TimeoutError):
                async with asyncio.timeout(POLL_SECONDS):
                    await published.wait()


def _stream(events, *, phone: bool) -> EventSourceResponse:
    # Advertise on the stream itself. A baseline can come from a different
    # version of the service when an upgrade crosses the two requests.
    headers = {**NO_STORE, "X-Sm-Ping-Seconds": str(PING_SECONDS)}
    return EventSourceResponse(events, headers=headers, ping=PING_SECONDS,
                               send_timeout=PHONE_SEND_TIMEOUT if phone else SEND_TIMEOUT)


def application(bind: Settings) -> Router:
    commit = running.installed_commit()
    release = "unknown"
    with suppress(PackageNotFoundError):
        release = version("shape-manipulator")
    store = ClientStore()
    app = client_phone.App()
    push = Push(store, bind.serve_host)
    observer = _Observer(store)
    # Reserve the default executor for discovery, authentication and stream checks.
    # Catalog probes can start provider processes. Bound them separately.
    snapshots = client_refresh.Snapshots()
    reads = asyncio.Semaphore(6)
    catalogs = asyncio.Semaphore(2)
    # Only one worker per project, including follow-on work like a restart.
    # A backlog for that project waits in asyncio, outside the thread pool.
    writes: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
    sends: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
    uploads: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    @asynccontextmanager
    async def lifespan(app):
        await observer.scan()
        tasks = [asyncio.create_task(observer.watch())]
        if bind.serve_host:
            await push.scan(startup=True)
            tasks.append(asyncio.create_task(push.run()))
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def notifications(request: Request, path: str, device: str):
        if request.method == "GET" and path == "/v1/push":
            return JSONResponse(await asyncio.to_thread(push.status, device), headers=NO_STORE)
        if request.method != "POST" or "x-sm-replay" in request.headers:
            return _error(400, "invalid_request")
        data = await _json(request, 4096)
        if path == "/v1/push/subscribe":
            await asyncio.to_thread(push.subscribe, device, data)
        elif path == "/v1/push/unsubscribe" and not data:
            await asyncio.to_thread(push.unsubscribe, device)
        elif path == "/v1/push/test" and not data:
            await asyncio.get_running_loop().run_in_executor(push.pool, push.test, device)
        else:
            return _error(400, "invalid_request")
        return JSONResponse({}, headers=NO_STORE)

    async def chat(request: Request, digest: bytes, project: str, action: str | None, *, phone: bool) -> Response:
        if request.query_params:
            return _error(400, "invalid_parameters")
        if request.method != ("POST" if action else "GET"):
            return _error(405, "method_not_allowed")
        replay = "x-sm-replay" in request.headers
        if replay and (action not in ("message", "permission", "interrupt", "stop")
                       or not phone and request.headers.getlist("x-sm-replay") != ["1"]):
            return _error(400, "invalid_request")
        mac = not phone and "x-sm-mini" in request.headers
        if mac and request.headers.getlist("x-sm-mini") != [store.mini_id]:
            return _error(409, "different_mini")
        deadline = None
        if values := request.headers.getlist("x-sm-deliver-by"):
            if (not (mac or phone) or action != "message" or replay or len(values) != 1
                    or not re.fullmatch("[1-9][0-9]{0,18}", values[0])):
                return _error(400, "invalid_request")
            deadline = int(values[0])
        bridge = client_chat.Chat(store, digest, project, mac=mac, phone=phone)
        await bridge.authorize()
        if not action:
            body = await client_timing.worker(bridge.status)
        elif action == "attach":
            data = await _json(request, 1024)
            with client_timing.measure("sm"):
                events = await bridge.attach(data)
            return _stream(events, phone=phone)
        elif action == "message" and request.headers.getlist("content-type") == ["application/octet-stream"]:
            # Bound buffered uploads per project. Never queue a permission or a
            # takeover behind a device that's still sending the body.
            slot = uploads.setdefault(project, asyncio.Lock())
            if slot.locked():
                return _error(429, "upload_busy")
            async with slot:
                with client_timing.measure("upload"):
                    data, payload = await client_chat.upload(request)
                async with client_timing.queue(sends.setdefault(project, asyncio.Lock())):
                    body = await bridge.command(action, data, payload, replay_only=replay, deliver_by=deadline)
        else:
            data = await _json(request, 1024 * 1024 if action == "message" else 1024)
            if action in ("history", "renew"):
                body = await bridge.command(action, data, None)
            else:
                async with client_timing.queue(sends.setdefault(project, asyncio.Lock())):
                    body = await bridge.command(action, data, None, replay_only=replay, deliver_by=deadline)
        await bridge.check()
        return JSONResponse(body, headers=NO_STORE)

    async def handle(request: Request) -> Response:
        if not bind.accepts_host(request):
            return _error(403, "forbidden")
        path = request.scope["path"]
        phone = path.startswith(client_phone.PREFIX)
        if phone or path in app.assets:
            if not client_phone.allowed(request, bind.serve_host, asset=not phone):
                return _error(403, "forbidden")
            if not phone:
                return app.assets[path]
            if request.headers["x-sm-phone"] != app.build:
                return _error(409, "app_updated")
            path = "/v1/" + path.removeprefix(client_phone.PREFIX)
        elif any(h in request.headers for h in ("origin", "sec-fetch-site", "x-sm-phone")):
            return _error(403, "forbidden")
        if not path.startswith("/v1/"):
            return _error(404, "unsupported_version", supported=[1])
        query = request.query_params
        if len(query.multi_items()) != len(query):
            return _error(400, "invalid_parameters")
        if request.method == "POST" and path == "/v1/pair" and not query:
            return await _pair(request, store, phone=phone)
        if not phone and request.method == "GET" and path == "/v1/health" and not query:
            if not observer.fresh():
                return _error(503, "unavailable")
            return JSONResponse({"service": "sm-client", "version": 1, "mini_id": store.mini_id,
                                 "sm_commit": commit}, headers=NO_STORE)
        if phone:
            digest = client_phone.credential(request)
        else:
            headers = request.headers.getlist("authorization")
            digest = bearer_hash(headers[0]) if len(headers) == 1 else None
        session = digest and await asyncio.to_thread(store.session, digest)
        if not session:
            return _error(401, "unauthorized")
        if not phone and request.method == "POST" and path == "/v1/connections" and not query:
            body = await _json(request, 64 * 1024)
            await asyncio.to_thread(connection_log.save, session["device_id"], body)
            return Response(status_code=204, headers=NO_STORE)
        if phone:
            if request.method == "POST":
                if request.headers.getlist("x-sm-device") != [session["device_id"]]:
                    return _error(401, "unauthorized")
                if path == "/v1/sign-out":
                    if await _json(request, 1024):
                        return _error(400, "invalid_request")
                    await asyncio.to_thread(store.revoke, session["device_id"])
                    response = JSONResponse({}, headers=NO_STORE)
                    client_phone.set_cookie(response)
                    return response
            if path == "/v1/push" or path.startswith("/v1/push/"):
                return await notifications(request, path, session["device_id"])
        if match := client_chat.PATH.fullmatch(path):
            return await chat(request, digest, *match.groups(), phone=phone)
        if request.method == "POST" and (match := client_writes.PATH.fullmatch(path)):
            if query:
                return _error(400, "invalid_parameters")
            device = await asyncio.to_thread(store.writer, digest)
            data = await _json(request, 64 * 1024)
            if phone:
                if "mini_id" in data or not (match[2] or match[3]):
                    return _error(400, "invalid_request")
                if "deliver_by" in data:
                    # The origin, build and paired device already identify this
                    # service. Use the same timed admission as the native app.
                    data["mini_id"] = store.mini_id
                if match[2] and data.get("action") not in client_phone.PACKET_ACTIONS:
                    return _error(400, "invalid_request")
                if match[3] and data.get("action") == "dismiss":
                    reason = data.get("reason")
                    if not isinstance(reason, str) or not reason.strip():
                        return _error(400, "invalid_request")
            replay = "x-sm-replay" in request.headers
            if replay and not phone and request.headers.getlist("x-sm-replay") != ["1"]:
                return _error(400, "invalid_request")
            background = None
            if request.headers.get("x-sm-confirm-save") == "1":
                background = request.state.after_save = BackgroundTasks()
            async with client_timing.queue(writes.setdefault(match[1], asyncio.Lock())):
                try:
                    status, body = await client_timing.worker(
                        client_writes.change, store, digest, device, *match.groups(), data,
                        replay_only=replay, background=background)
                except WriteRefused:
                    raise
                except (Exception, SystemExit):
                    return _error(503, "project_unavailable")
            await asyncio.to_thread(store.writer, digest)
            return Response(dumps(body), status_code=status, headers=NO_STORE, media_type="application/json")
        if request.method != "GET":
            return _error(405, "method_not_allowed")
        encodings = ",".join(request.headers.getlist("accept-encoding"))
        if path in ("/v1/projects", "/v1/updates"):
            if query:
                return _error(400, "invalid_parameters")
            if not observer.fresh():
                return _error(503, "unavailable")
            if path == "/v1/projects":
                projects = await _projects(store, session, phone=phone)
                return client_refresh.response(projects, NO_STORE, encodings)
            cursors = request.headers.getlist("last-event-id")
            if len(cursors) > 1:
                return _error(400, "invalid_cursor")
            # Older native readers reject unrecognized event names.
            events = _events(observer, digest, cursors[0] if cursors else None,
                             report_access=phone or request.headers.get("x-sm-access") == "1",
                             include_baseline=not phone and bool(cursors) and request.headers.get("x-sm-baseline") == "1")
            return _stream(events, phone=phone)
        if match := re.fullmatch(r"/v1/projects/([^/]+)/(.+)", path):
            name, view = match.groups()
            async with client_timing.queue(catalogs if view.startswith("settings/") else reads):
                histories = store if request.headers.get("x-sm-history") == "1" else None
                result = await client_timing.worker(
                    _project, name, view, dict(query), phone=phone, histories=histories,
                    encodings=encodings,
                    snapshots=snapshots if request.headers.get("x-sm-refresh") == "1" else None,
                    base=request.headers.get("x-sm-base", ""),
                )
            if not await asyncio.to_thread(store.authorize, digest, touch=False):
                return _error(401, "unauthorized")
            return result
        return _error(404, "not_found")

    async def respond(request: Request) -> Response:
        try:
            return await handle(request)
        except WriteRefused as exc:
            return _error(exc.status, exc.error)
        except (Exception, SystemExit):
            # Neither tracebacks nor framework diagnostics may echo a request.
            return _error(503, "unavailable")

    async def endpoint(request: Request) -> Response:
        if not request.scope["path"].startswith("/v1/"):
            return await respond(request)
        with client_timing.request() as timing:
            response = await respond(request)
            response.background = getattr(request.state, "after_save", response.background)
            with suppress(Exception):
                if response.status_code != 200:
                    timing.changed = None  # A late refusal must not reveal the age of a project event.
                response.headers["X-Sm-Version"] = release
                response.headers["Server-Timing"] = timing.header()
            return response

    return Router([Route("/{path:path}", endpoint, methods=["GET", "POST"])],
                  lifespan=lifespan, redirect_slashes=False)


def serve(bind: Settings) -> None:
    uvicorn.run(application(bind), host=bind.host, port=bind.port, workers=1, http="h11", ws="none",
                proxy_headers=False, access_log=False, log_level="warning", timeout_graceful_shutdown=4)


def health(bind: Settings, *, timeout: float) -> dict | None:
    """Return None for no listener and an empty dict for an unusable response."""
    with closing(HTTPConnection(bind.host, bind.port, timeout=timeout)) as conn:
        try:
            conn.request("GET", "/v1/health")
        except ConnectionRefusedError:
            return None
        response = conn.getresponse()
        if response.status != 200:
            return {}
        data = json.loads(response.read(1024))
        if isinstance(data, dict) and data.get("service") == "sm-client" and data.get("version") == 1:
            return data
        return {}


def healthy(bind: Settings) -> bool:
    try:
        return bool(health(bind, timeout=3))
    except (OSError, ValueError, HTTPException):
        return False
