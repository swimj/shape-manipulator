"""The research browser's only network exit. One HTTP request per connection.

Terminate CONNECT locally. Never forward a tunnel, browser-supplied TLS or an
unparsed request to an upstream. In particular Host and SNI cannot be used to
reach a different virtual host on an approved address.
"""

import asyncio
import base64
import hashlib
import ssl
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import certifi
import h11
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from .browser_sites import BrowserError, origin


def _local_tls(directory: Path) -> tuple[ssl.SSLContext, str]:
    """Trust one disposable public key only in this Chromium process. Never install a CA."""
    key = ec.generate_private_key(ec.SECP256R1())
    public = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    pin = base64.b64encode(hashlib.sha256(public).digest()).decode("ascii")
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "sm.invalid")])
    now = datetime.now(UTC)
    certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                   .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
                   .not_valid_after(now + timedelta(days=1)).sign(key, hashes.SHA256()))
    local = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    path = directory / "local.pem"
    try:
        path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()) +
                         certificate.public_bytes(serialization.Encoding.PEM))
        local.load_cert_chain(path)
    finally:
        path.unlink(missing_ok=True)
    return local, pin


async def _event(connection, reader):
    while (event := connection.next_event()) is h11.NEED_DATA:
        connection.receive_data(await reader.read(65536))
    return event


def _request_target(request, tunnel: str | None) -> tuple[str, str]:
    if not isinstance(request, h11.Request) or request.method not in (
            b"GET", b"HEAD", b"POST", b"PUT", b"PATCH", b"DELETE", b"OPTIONS"):
        raise ValueError
    target = request.target.decode("ascii")
    host = dict(request.headers)[b"host"].decode("ascii")
    if tunnel:
        site = tunnel
    else:
        # A cleartext proxy request must carry an absolute HTTP URI.
        site = origin(target)
        if not site.startswith("http://"):
            raise ValueError
        parts = urlsplit(target)
        target = (parts.path or "/") + ("?" + parts.query if parts.query else "")
    parsed = urlsplit(site)
    hosts = {parsed.netloc}
    if not parsed.port:
        hosts.add(parsed.netloc + (":443" if parsed.scheme == "https" else ":80"))
    if (not target.startswith("/") or target.startswith("//") or "\\" in target
            or "#" in target or host not in hosts):
        raise ValueError
    return site, target


async def _copy(reader, writer):
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()


class Proxy:
    def __init__(self, directory: Path, allowed: frozenset[str]):
        self.allowed = allowed
        self.blocked = set()
        self.clients = set()
        self.local, self.pin = _local_tls(directory)
        self.upstream = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.upstream.load_verify_locations(cafile=certifi.where())

    def check(self, site):
        if site not in self.allowed:
            if len(self.blocked) < 64:
                self.blocked.add(site)
            raise BrowserError("Blocked site")

    async def accept(self, reader, writer):
        task = asyncio.current_task()
        self.clients.add(task)
        try:
            async with asyncio.timeout(30):
                await self.request(reader, writer)
        except Exception:
            # HTTP parsing, DNS, TLS and socket errors can all contain private data.
            with suppress(Exception):
                writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
        finally:
            writer.close()
            self.clients.remove(task)

    async def request(self, reader, writer):
        client = h11.Connection(h11.SERVER)
        request = await _event(client, reader)
        tunnel = None
        if isinstance(request, h11.Request) and request.method == b"CONNECT":
            authority = request.target.decode("ascii")
            if any(c in authority for c in "/?#") or not urlsplit("//" + authority).port:
                raise ValueError
            tunnel = origin("https://" + authority)
            # Chromium also uses CONNECT for unencrypted ws:// over an HTTP proxy.
            plain = origin("http://" + authority)
            websocket = plain in self.allowed and tunnel not in self.allowed
            if websocket:
                tunnel = plain
            self.check(tunnel)
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            if not websocket:
                await writer.start_tls(self.local, ssl_handshake_timeout=5)
            client = h11.Connection(h11.SERVER)
            request = await _event(client, reader)
        site, target = _request_target(request, tunnel)
        self.check(site)
        parsed = urlsplit(site)
        secure = parsed.scheme == "https"
        upgrade = dict(request.headers).get(b"upgrade", b"").lower()
        if upgrade and (upgrade != b"websocket" or request.method != b"GET"):
            raise ValueError
        if tunnel and not secure and not upgrade:
            raise ValueError

        body = bytearray()
        while isinstance(event := await _event(client, reader), h11.Data):
            body.extend(event.data)
            if len(body) > 16 * 1024 * 1024:
                raise ValueError
        if not isinstance(event, h11.EndOfMessage):
            raise ValueError

        # Reframe the request once. Never pass through proxy credentials,
        # arbitrary upgrades, a second request or client-selected framing.
        drop = {b"host", b"connection", b"content-length", b"transfer-encoding", b"upgrade", b"expect", b"trailer", b"te"}
        headers = [(k, v) for k, v in request.headers if k not in drop and not k.startswith(b"proxy-")]
        headers.append((b"host", parsed.netloc.encode()))
        if upgrade:
            headers.extend([(b"connection", b"Upgrade"), (b"upgrade", b"websocket")])
        else:
            headers.append((b"connection", b"close"))
        headers.append((b"content-length", str(len(body)).encode()))
        remote = h11.Connection(h11.CLIENT)
        head = remote.send(h11.Request(method=request.method, target=target.encode(), headers=headers))
        # DNS, SNI and Host all come from the checked origin. Do not use system proxies.
        source, sink = await asyncio.open_connection(parsed.hostname, parsed.port or (443 if secure else 80),
                                                     ssl=self.upstream if secure else None)
        try:
            sink.write(head)
            sink.write(remote.send(h11.Data(data=bytes(body))))
            sink.write(remote.send(h11.EndOfMessage()))
            await sink.drain()
            if upgrade:
                response = await _event(remote, source)
                if (not isinstance(response, h11.InformationalResponse) or response.status_code != 101
                        or dict(response.headers).get(b"upgrade", b"").lower() != b"websocket"):
                    raise ValueError
                writer.write(client.send(response))
                writer.write(remote.trailing_data[0])
                async with asyncio.TaskGroup() as group:
                    upload = group.create_task(_copy(reader, sink))
                    await _copy(source, writer)
                    upload.cancel()
            else:
                await _copy(source, writer)
        finally:
            sink.close()


@asynccontextmanager
async def serve(directory, allowed):
    proxy = Proxy(directory, allowed)
    async with await asyncio.start_server(proxy.accept, "127.0.0.1", 0) as server:
        try:
            yield proxy, server.sockets[0].getsockname()[1]
        finally:
            server.close()
            for task in proxy.clients:
                task.cancel()
            await asyncio.gather(*proxy.clients, return_exceptions=True)
