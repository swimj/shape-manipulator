"""One direct app request. No proxy, cookies, redirects, retries or project code."""

import http.client
import json
import sys
from contextlib import closing
from urllib.parse import urlsplit


def fetch(url: str, query: str, token: str | None, limit: int = 65536,
          confirm: list[str] | None = None) -> tuple[int, str, bytes]:
    parts = urlsplit(url)
    connection = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    target = (parts.path or "/") + ("?" + query if query else "")
    headers = {"Accept-Encoding": "identity"}
    if token:
        headers["Authorization"] = "Bearer " + token
    # Keep the validated authority intact. HTTPConnection needs IPv6 brackets
    # to distinguish an address without a port from a host:port pair.
    with closing(connection(parts.netloc)) as client:
        if confirm is None:
            client.request("GET", target, headers=headers)
        else:
            headers["Content-Type"] = "application/json"
            client.request("POST", target, body=json.dumps({"ids": confirm}).encode(), headers=headers)
        with client.getresponse() as response:
            status = response.status
            if 300 <= status < 400:
                return status, "redirect refused", b""
            if not 200 <= status < 300:
                return status, f"returned HTTP {status}", b""
            if response.getheader("Content-Encoding", "identity").lower() != "identity":
                return status, "returned unsupported compressed data", b""
            if response.length is not None and response.length > limit:
                return status, "too large", b""
            body = response.read(limit + 1)
            if len(body) > limit:
                return status, "too large", b""
            if response.length:
                return status, "incomplete response", b""
            return status, "", body


if __name__ == "__main__":
    status, error, body = fetch(*json.load(sys.stdin))
    # Separate our own fixed metadata from an arbitrary binary body.
    sys.stdout.buffer.write(json.dumps([status, error]).encode() + b"\n")
    sys.stdout.buffer.write(body)
