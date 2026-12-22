"""Web Push for the iPhone Home Screen app. Never log a subscription or an HTTP error."""

import base64
import re
import ssl
import time
from contextlib import closing
from http.client import HTTPSConnection

import certifi
import http_ece
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from .client_store import ClientStore, WriteRefused
from .store import dumps

HOST = "web.push.apple.com"
ORIGIN = "https://" + HOST


def _path(endpoint: str) -> str:
    # Never let the device choose the connection authority, even after a
    # round trip through storage. Only accept Apple's opaque path segment.
    if not isinstance(endpoint, str) or not endpoint.startswith(ORIGIN):
        raise ValueError
    path = endpoint[len(ORIGIN):]
    if not re.fullmatch(r"/[a-zA-Z0-9_-]{1,2048}={0,2}", path):
        raise ValueError
    return path


def _encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _decode(value: str, size: int) -> bytes:
    if not isinstance(value, str) or not re.fullmatch("[A-Za-z0-9_-]+", value):
        raise ValueError
    raw = base64.urlsafe_b64decode(value + "==")
    if len(raw) != size or _encode(raw) != value:
        raise ValueError
    return raw


def subscription(data: dict) -> tuple[str, bytes, bytes]:
    try:
        if data.keys() != {"endpoint", "keys"} or not isinstance(data["keys"], dict):
            raise ValueError
        keys = data["keys"]
        if keys.keys() != {"p256dh", "auth"}:
            raise ValueError
        _path(data["endpoint"])
        dh = _decode(keys["p256dh"], 65)
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), dh)
        return data["endpoint"], dh, _decode(keys["auth"], 16)
    except ValueError:
        raise WriteRefused(400, "invalid_subscription") from None


def _public(key) -> str:
    return _encode(key.public_key().public_bytes(serialization.Encoding.X962,
                                                  serialization.PublicFormat.UncompressedPoint))


def public_key(store: ClientStore) -> str:
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT signing_key FROM push_identity").fetchone()
        if row:
            key = serialization.load_der_private_key(row[0], password=None)
        else:
            key = ec.generate_private_key(ec.SECP256R1())
            raw = key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption())
            db.execute("INSERT INTO push_identity(singleton, signing_key) VALUES(1,?)", (raw,))
        return _public(key)


def _authorization(store: ClientStore, subject: str) -> str:
    # Apple limits how frequently providers may refresh the token. Share
    # one per mini, including across service restarts.
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        identity = db.execute("SELECT * FROM push_identity").fetchone()
        key = serialization.load_der_private_key(identity["signing_key"], password=None)
        token = identity["token"]
        now = int(time.time())
        if identity["subject"] != subject or identity["expires"] < now + 3600:
            expires = now + 12 * 3600
            token = jwt.encode({"aud": ORIGIN, "exp": expires, "sub": subject}, key, algorithm="ES256")
            db.execute("UPDATE push_identity SET subject=?, token=?, expires=?", (subject, token, expires))
        return f"vapid t={token}, k={_public(key)}"


def connect():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=certifi.where())
    context.set_alpn_protocols(["http/1.1"])
    connection = HTTPSConnection(HOST, timeout=4, context=context)
    connection.connect()
    return connection


def send(connection, store: ClientStore, registration, payload: dict, ttl: int) -> int:
    """One direct POST, no proxy, redirects, response body or HTTP request logging."""
    path = _path(registration["endpoint"])
    body = http_ece.encrypt(dumps(payload).encode(), private_key=ec.generate_private_key(ec.SECP256R1()),
                            dh=registration["dh"], auth_secret=registration["auth"], version="aes128gcm")
    if len(body) > 4096:
        raise ValueError
    headers = {"Authorization": _authorization(store, registration["origin"]),
               "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream",
               "Urgency": "high", "Topic": payload["tag"], "TTL": str(ttl)}
    connection.request("POST", path, body=body, headers=headers)
    with closing(connection.getresponse()) as response:
        return response.status
