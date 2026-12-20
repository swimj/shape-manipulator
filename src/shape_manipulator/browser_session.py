"""Launch one isolated app browser behind sm's origin proxy, with a private pipe."""

import asyncio
import base64
import json
import os
import secrets
import socket
import sys
import tempfile
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from . import browser_proxy, inspection
from .browser_sites import RUNTIME, BrowserError, Sites

START_FAILED = ("Could not start the confined app browser. Check macOS sandbox access and the "
                "Playwright Chromium installation. See docs/research-browser.md.")
PROBE_FAILED = "Could not verify the app browser’s macOS network restrictions. Browser startup stopped."


def private_directory(root: Path) -> Path:
    directory = root / RUNTIME
    with inspection.open_readonly(directory.parent, directory=True) as parent:
        try:
            os.mkdir(directory.name, mode=0o700, dir_fd=parent)
        except FileExistsError:
            pass
    with inspection.open_readonly(directory, directory=True) as fd:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise BrowserError("Expected a private browser directory")
    return directory


def screenshot(scratch: Path, encoded: str) -> str:
    data = base64.b64decode(encoded, validate=True)
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise BrowserError("Invalid browser screenshot")
    name = "app-" + secrets.token_hex(8) + ".png"
    with inspection.open_readonly(scratch, directory=True) as parent:
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
    return str(scratch / name)


def sandbox(port: int, directory: Path, binaries: Path) -> list[str]:
    # Inherit no sockets. Restrict the Python tool worker, Node driver, browser
    # and all helpers together. No external DNS or generic loopback exception.
    policy = f"""(version 1)
(allow default)
(deny network*)
(allow system-socket (socket-domain AF_UNIX))
(deny appleevent-send)
(deny process-exec)
(allow process-exec (literal (param "PYTHON")) (subpath (param "DRIVER")) (subpath (param "BINARIES")))
(allow network-outbound (remote tcp "localhost:{port}"))
(allow network* (local unix-socket (subpath (param "RUN"))))
(allow network-outbound (remote unix-socket (subpath (param "RUN"))))
(deny mach-lookup (global-name "com.apple.mDNSResponder")
    (global-name "com.apple.dnssd.service") (global-name "com.apple.nsurlsessiond"))
(deny file-write*)
(allow file-write* (subpath (param "RUN")) (literal "/dev/null"))
(deny file-read-data (subpath "/Users") (subpath "/private/var/folders") (subpath "/private/tmp"))
(allow file-read-data (subpath (param "RUN")) (subpath (param "BINARIES"))
    (subpath (param "BASE")) (subpath (param "ENV")) (subpath (param "CODE")))
"""
    import playwright

    roots = {"PYTHON": Path(sys.executable).resolve(), "DRIVER": Path(playwright.__file__).resolve().parent / "driver",
             "RUN": directory, "BINARIES": binaries, "BASE": Path(sys.base_prefix).resolve(),
             "ENV": Path(sys.prefix).resolve(), "CODE": Path(__file__).resolve().parent.parent}
    for i, link in enumerate(inspection.interpreter_links()):
        roots[f"LINK{i}"] = link
        policy += f'(allow file-read-data (literal (param "LINK{i}")))\n'
    return ["/usr/bin/sandbox-exec", *(f"-D{k}={v}" for k, v in roots.items()), "-p", policy]


class Session:
    def __init__(self, process, proxy):
        self.process = process
        self.proxy = proxy

    async def exchange(self, request):
        async with asyncio.timeout(30):
            self.process.stdin.write(json.dumps(request).encode() + b"\n")
            await self.process.stdin.drain()
            line = await self.process.stdout.readline()
            if not line:
                raise BrowserError(START_FAILED)
            result = json.loads(line)
            blocked = self.proxy.blocked | set(result.pop("blocked", []))
            self.proxy.blocked.clear()
            if blocked:
                result["blocked"] = sorted(blocked)
            return result

    async def stop(self):
        self.process.stdin.close()
        try:
            await asyncio.wait_for(self.process.wait(), 4)
        except TimeoutError:
            with suppress(ProcessLookupError):
                self.process.kill()
            await self.process.wait()


@asynccontextmanager
async def launch(root: Path, sites: Sites):
    with tempfile.TemporaryDirectory(dir=private_directory(root)) as temp:
        directory = Path(temp)
        binaries = (Path.home() / "Library/Caches/ms-playwright").resolve()
        env = {"HOME": temp, "TMPDIR": temp, "PATH": "/usr/bin:/bin", "PLAYWRIGHT_BROWSERS_PATH": str(binaries)}
        async with browser_proxy.serve(directory, sites.origins) as (proxy, port):
            process = await asyncio.create_subprocess_exec(
                *sandbox(port, directory, binaries), sys.executable, "-I", "-B", "-m", "shape_manipulator.browser_worker",
                cwd=directory, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=32 * 1024 * 1024,
            )
            session = Session(process, proxy)
            try:
                # Require permission denial on another listening port before starting Chromium.
                with socket.socket() as probe:
                    probe.bind(("127.0.0.1", 0))
                    probe.listen()
                    try:
                        status = await session.exchange({"probe": probe.getsockname()[1]})
                    except (ValueError, OSError, TimeoutError):
                        raise BrowserError(PROBE_FAILED) from None
                    if status != {"confined": True}:
                        raise BrowserError(PROBE_FAILED)
                try:
                    ready = await session.exchange({"port": port, "pin": proxy.pin,
                                                    "origins": sorted(sites.origins), "start": sites.start})
                except (ValueError, OSError, TimeoutError):
                    if proxy.blocked:
                        raise BrowserError("Browser startup failed. Blocked sites include " +
                                           ", ".join(sorted(proxy.blocked))) from None
                    raise BrowserError(START_FAILED) from None
                if not ready.get("ready"):
                    raise BrowserError(START_FAILED)
                proxy.blocked.update(ready.get("blocked", []))
                yield session
            finally:
                await session.stop()
