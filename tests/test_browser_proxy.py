"""Exercise the actual network boundary without relying on Playwright URL filtering."""

import asyncio
import base64
import hashlib
import ssl
from contextlib import asynccontextmanager, suppress

import pytest

from shape_manipulator import browser_proxy


@asynccontextmanager
async def network(tmp_path):
    hits = []

    async def destination(reader, writer):
        with suppress(OSError, asyncio.IncompleteReadError):
            head = await reader.readuntil(b"\r\n\r\n")
            hits.append(head)
            if b"upgrade: websocket" in head.lower():
                writer.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
                await writer.drain()
                writer.write(await reader.readexactly(4))
            else:
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
        writer.close()

    async with (await asyncio.start_server(destination, "127.0.0.1", 0) as app,
                await asyncio.start_server(destination, "127.0.0.1", 0) as forbidden):
        allowed = f"127.0.0.1:{app.sockets[0].getsockname()[1]}"
        denied = f"127.0.0.1:{forbidden.sockets[0].getsockname()[1]}"
        async with browser_proxy.serve(tmp_path, {f"http://{allowed}"}) as (proxy, port):
            yield proxy, port, allowed, denied, hits


async def send(port, request):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(request.encode())
    await writer.drain()
    return reader, writer


def test_proxy_only_forwards_approved_requests(tmp_path):
    async def exercise():
        async with network(tmp_path) as (proxy, port, allowed, denied, hits):
            for target in (
                f"GET http://{denied}/secret HTTP/1.1\r\nHost: {denied}",
                f"GET http://{allowed}/ HTTP/1.1\r\nHost: {denied}",
                f"GET http://{allowed}/ HTTP/1.1\r\nHost: {allowed}\r\nHost: {denied}",
                f"GET https://{allowed}/ HTTP/1.1\r\nHost: {allowed}",
                f"GET http://{denied}/ws HTTP/1.1\r\nHost: {denied}\r\nConnection: Upgrade\r\nUpgrade: websocket",
                f"GET http://{allowed}/ HTTP/1.1\r\nHost: {allowed}\r\nUpgrade: h2c",
                f"CONNECT {denied} HTTP/1.1\r\nHost: {denied}",
                f"CONNECT {allowed}@{denied} HTTP/1.1\r\nHost: {denied}",
                f"GET file:///etc/hosts HTTP/1.1\r\nHost: {allowed}",
            ):
                reader, writer = await send(port, target + "\r\n\r\n")
                assert b"403" in await reader.read()
                writer.close()
            assert not hits
            assert proxy.blocked == {f"http://{denied}", f"https://{denied}"}
            reader, writer = await send(port, f"GET http://{allowed}/path?q=1 HTTP/1.1\r\nHost: {allowed}\r\n"
                                             "Proxy-Authorization: secret\r\nCookie: test=1\r\n\r\n"
                                             f"GET http://{denied}/ HTTP/1.1\r\nHost: {denied}\r\n\r\n")
            assert (await reader.read()).endswith(b"ok")
            writer.close()
            assert len(hits) == 1 and b"GET /path?q=1 HTTP/1.1" in hits[0] and b"cookie: test=1" in hits[0]
            assert b"secret" not in hits[0] and denied.encode() not in hits[0]

    asyncio.run(asyncio.wait_for(exercise(), 5))


def test_proxy_websocket_upgrade(tmp_path):
    async def exercise():
        async with network(tmp_path) as (proxy, port, allowed, denied, hits):
            reader, writer = await send(port, f"CONNECT {allowed} HTTP/1.1\r\nHost: {allowed}\r\n\r\n")
            assert b"200" in await reader.readuntil(b"\r\n\r\n")
            writer.write((f"GET /ws HTTP/1.1\r\nHost: {allowed}\r\nUpgrade: websocket\r\n"
                          "Connection: Upgrade\r\n\r\n").encode())
            assert b"101" in await reader.readuntil(b"\r\n\r\n")
            writer.write(b"data")
            assert await reader.read() == b"data"
            writer.close()
            assert len(hits) == 1

    asyncio.run(asyncio.wait_for(exercise(), 5))


def test_connect_terminates_tls_before_checking_host(tmp_path):
    async def exercise():
        async with network(tmp_path) as (proxy, port, allowed, denied, hits):
            from cryptography import x509
            from cryptography.hazmat.primitives import serialization

            proxy.allowed = {f"https://{allowed}"}
            reader, writer = await send(port, f"CONNECT {allowed} HTTP/1.1\r\nHost: {allowed}\r\n\r\n")
            assert b"200" in await reader.readuntil(b"\r\n\r\n")
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE  # Pin the ephemeral key here as Chromium does.
            await writer.start_tls(context, server_hostname="localhost")
            der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
            key = x509.load_der_x509_certificate(der).public_key().public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
            assert base64.b64encode(hashlib.sha256(key).digest()).decode() == proxy.pin
            writer.write(f"GET / HTTP/1.1\r\nHost: {denied}\r\n\r\n".encode())
            assert b"403" in await reader.read()
            writer.close()
            assert not hits
            assert proxy.upstream.verify_mode == ssl.CERT_REQUIRED and proxy.upstream.check_hostname

    asyncio.run(asyncio.wait_for(exercise(), 5))


def test_proxy_validates_https_and_preserves_app_cookies(tmp_path):
    import ipaddress
    from datetime import UTC, datetime, timedelta

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    # Only the test proxy trusts this loopback certificate.
    key = ec.generate_private_key(ec.SECP256R1())
    host = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(host).issuer_name(host).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(minutes=5)).add_extension(
                x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
            .sign(key, hashes.SHA256()))
    path = tmp_path / "site.pem"
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(path)
    hits = []

    async def destination(reader, writer):
        hits.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(b"HTTP/1.1 200 OK\r\nSet-Cookie: demo=2; Secure\r\nConnection: close\r\n\r\nSigned in")
        await writer.drain()
        writer.close()

    async def exercise():
        async with await asyncio.start_server(destination, "127.0.0.1", 0, ssl=tls) as app:
            address = f"127.0.0.1:{app.sockets[0].getsockname()[1]}"
            async with browser_proxy.serve(tmp_path, {"https://" + address}) as (proxy, port):
                for trusted in (False, True):
                    if trusted:
                        proxy.upstream.load_verify_locations(cafile=path)
                    reader, writer = await send(port, f"CONNECT {address} HTTP/1.1\r\nHost: {address}\r\n\r\n")
                    assert b"200" in await reader.readuntil(b"\r\n\r\n")
                    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                    context.check_hostname = False
                    context.verify_mode = ssl.CERT_NONE  # Browser side only. The pin is tested separately.
                    await writer.start_tls(context, server_hostname="localhost")
                    writer.write(f"GET / HTTP/1.1\r\nHost: {address}\r\nCookie: demo=1\r\n\r\n".encode())
                    data = await reader.read()
                    writer.close()
                    if not trusted:
                        assert b"403" in data and not hits and b"demo=1" not in data
                    else:
                        assert b"Signed in" in data and b"demo=2" in data and b"demo=1" in hits[0]

    asyncio.run(asyncio.wait_for(exercise(), 5))
