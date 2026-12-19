"""One direct GET for sm. No proxy, cookies, redirects, retries or project code."""

import http.client
import json
import sys
from contextlib import closing
from urllib.parse import urlsplit

MAX_BODY = 64 * 1024


def fetch(url: str, query: str, token: str | None) -> dict:
    parts = urlsplit(url)
    connection = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    target = (parts.path or "/") + ("?" + query if query else "")
    headers = {"Accept-Encoding": "identity"}
    if token:
        headers["Authorization"] = "Bearer " + token
    # Keep the validated authority intact. HTTPConnection needs IPv6 brackets
    # to distinguish an address without a port from a host:port pair.
    with closing(connection(parts.netloc)) as client:
        client.request("GET", target, headers=headers)
        with client.getresponse() as response:
            if 300 <= response.status < 400:
                return {"error": "Diagnostic redirect refused"}
            if not 200 <= response.status < 300:
                return {"error": f"Diagnostic returned HTTP {response.status}"}
            if response.getheader("Content-Encoding", "identity").lower() != "identity":
                return {"error": "Diagnostic returned unsupported compressed data"}
            if response.length is not None and response.length > MAX_BODY:
                return {"error": "Diagnostic response exceeds the 64 KiB limit"}
            body = response.read(MAX_BODY + 1)
            if len(body) > MAX_BODY:
                return {"error": "Diagnostic response exceeds the 64 KiB limit"}
            if response.length:
                return {"error": "Incomplete diagnostic response"}
            try:
                return {"status": response.status, "body": body.decode()}
            except UnicodeError:
                return {"error": "Diagnostic response must be UTF-8 text"}


if __name__ == "__main__":
    json.dump(fetch(*json.load(sys.stdin)), sys.stdout)
