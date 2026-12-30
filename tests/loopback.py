"""Loopback services that need a port number before the server can bind."""

import errno
import os
import random
import socket
from pathlib import Path


def free_port() -> int:
    # Some tests write the port to a config, deliberately go offline and
    # restart on the same address. Claim it for the entire run, outside the
    # mini's ephemeral range so bind(0) and outbound connections don't take it.
    claims = Path(os.environ["SM_TEST_PORTS"])
    claims.mkdir(exist_ok=True)
    for port in random.sample(range(15000, 32000), 100):
        try:
            (claims / str(port)).touch(exist_ok=False)
        except FileExistsError:
            continue
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError as exc:
                if exc.errno == errno.EADDRINUSE:
                    continue
                raise
            return port
    raise RuntimeError("No available loopback test port")
