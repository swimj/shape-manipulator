"""Run named sm config commands for one interactive chief outside its file sandbox."""

from __future__ import annotations

import json
import os
import socket
import socketserver
import subprocess
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from . import command_log, config

SOCKET_ENV = "_SM_CHIEF_CONFIG_SOCKET"


@contextmanager
def listen(home: Path):
    """Only the launcher owns this socket. It needs neither sm serve nor a role bearer."""
    home = home.resolve()
    env = {**os.environ, "SM_HOME": str(home), command_log.CALLER_ENV: "chief"}

    class Handler(socketserver.StreamRequestHandler):
        timeout = 10

        def handle(self):
            try:
                line = self.rfile.readline(65536)
                if not line.endswith(b"\n"):
                    return
                args = json.loads(line)
                if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
                    return
                # Never accept a program, subcommand, cwd or environment from the shell.
                # The CLI parses the key and options again and logs the result once.
                secrets = config.load(home / "config.toml").tokens.values()
                result = subprocess.run(
                    [sys.executable, "-I", "-m", "shape_manipulator.cli", "config", *args],
                    env=env, cwd=home, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                )
                out, err = result.stdout, result.stderr
                for token in secrets:
                    if token:
                        out, err = out.replace(token, "[redacted]"), err.replace(token, "[redacted]")
                self.wfile.write(json.dumps([result.returncode, out, err]).encode())
            except (OSError, ValueError, RecursionError):
                return

    # Keep the path short enough for macOS sockaddr_un even with a long SM_HOME.
    with TemporaryDirectory(dir="/tmp", prefix="sm-chief-") as directory:
        endpoint = str(Path(directory).resolve() / "config.sock")
        with socketserver.UnixStreamServer(endpoint, Handler) as server:
            thread = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
            thread.start()
            try:
                yield endpoint
            finally:
                server.shutdown()
                thread.join()


def request(endpoint: str, args: list[str]) -> int:
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(endpoint)
            client.sendall(json.dumps(args).encode() + b"\n")
            # --restart can wait for active work. Leave the wait to sm config.
            with client.makefile("rb") as stream:
                code, out, err = json.load(stream)
    except (OSError, ValueError):
        print("Could not reach the chief's config command. Check the setting before retrying.", file=sys.stderr)
        return 1
    sys.stdout.write(out)
    sys.stderr.write(err)
    return code
