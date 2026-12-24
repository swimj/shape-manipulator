"""Instance CLI reads for the sandbox and a separate, chief-only settings tool."""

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

SOCKET_ENV = "_SM_CHIEF_READ_SOCKET"
CHANGE_TOOL = "mcp__chief_settings__change"
READ_COMMANDS = frozenset({"status", "work", "events", "runs", "routes", "spend", "chief-tokens", "snapshot", "heartbeat"})


def split_instance(words: list[str]) -> tuple[str | None, list[str]]:
    if not words:
        return None, words
    option = words[0]
    if option in ("-i", "--instance") and len(words) > 1:
        return words[1], words[2:]
    if option.startswith("-i"):
        return option[2:].removeprefix("="), words[1:]
    if option.startswith("--instance="):
        return option.partition("=")[2], words[1:]
    return None, words


def readable(words: list[str]) -> bool:
    # The first word must be a fixed subcommand. No general "call", paths,
    # --restart, --clear, --clear-override or future config flags.
    if not words:
        return False
    if words[0] == "config":
        return len(words) == 1 or (len(words) == 2 and not words[1].startswith("-"))
    return words[0] in READ_COMMANDS


def _run(home: Path, words: list[str]) -> tuple[int, str, str]:
    env = {**os.environ, "SM_HOME": str(home), command_log.CALLER_ENV: "chief"}
    env.pop(SOCKET_ENV, None)
    secrets = config.load(home / "config.toml").tokens.values()
    result = subprocess.run(
        [sys.executable, "-I", "-m", "shape_manipulator.cli", *words],
        env=env, cwd=home, stdin=subprocess.DEVNULL, capture_output=True, text=True,
    )
    out, err = result.stdout, result.stderr
    for token in secrets:
        if token:
            out, err = out.replace(token, "[redacted]"), err.replace(token, "[redacted]")
    return result.returncode, out, err


@contextmanager
def listen(home: Path):
    """Treat every socket client as arbitrary project code, including the sm executable."""
    home = home.resolve()
    minimum = config.chief_prefix_length(home.name)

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
                instance, words = split_instance(args)
                if instance is not None and (len(instance) < minimum or not home.name.startswith(instance)):
                    result = (2, "", "The chief shell can only use its own instance\n")
                elif not readable(words):
                    result = (2, "", "The chief shell accepts only instance reads. Use chief tools for changes.\n")
                else:
                    result = _run(home, words)
                self.wfile.write(json.dumps(result).encode())
            except (OSError, ValueError, RecursionError):
                return

    # Keep the path short enough for macOS sockaddr_un even with a long SM_HOME.
    with TemporaryDirectory(dir="/tmp", prefix="sm-chief-") as directory:
        endpoint = str(Path(directory).resolve() / "read.sock")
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
            with client.makefile("rb") as stream:
                code, out, err = json.load(stream)
    except (OSError, ValueError):
        print("Could not reach the chief shell's read service.", file=sys.stderr)
        return 1
    sys.stdout.write(out)
    sys.stderr.write(err)
    return code


def server(home: Path):
    """Only Claude's main agent gets this stdio connection, never Bash or Monitor."""
    from mcp.server.mcpserver import MCPServer

    mcp = MCPServer("chief_settings")

    @mcp.tool(meta={"anthropic/requiresUserInteraction": True})
    def change(args: list[str]) -> dict:
        """On Justin's explicit request, run sm config with these arguments on this instance.
        Supply the key, value and any flags as separate strings. Read the key before and after.
        Routes are routes.default, routes.light and routes.complex. Use --clear to reset a pair
        to built-in or remove a legacy custom entry.
        """
        code, out, err = _run(home, ["config", *args])
        return {"exit_code": code, "stdout": out, "stderr": err}

    return mcp


if __name__ == "__main__":
    server(Path(sys.argv[1])).run()
