"""One chief SDK conversation. Only redacted, selected fields reach either transport."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import signal
import sys
from contextlib import ExitStack, redirect_stderr
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from claude_agent_sdk import (
    AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, PermissionResultAllow,
    PermissionResultDeny, ResultMessage, SystemMessage, TextBlock, ToolUseBlock,
)
from claude_agent_sdk.types import StreamEvent

from . import chief_config, config, inspection
from .chief_attach import FRAME_LIMIT, decode, valid_request

if TYPE_CHECKING:
    from .cli import ChiefLaunch


class HostError(Exception):
    """Only fixed, public diagnostics belong here."""


def emit(kind: str, **fields) -> None:
    print(json.dumps({"type": kind, **fields}), flush=True)


def prepare(args, builder, stack):
    result = builder(args, stack)
    if isinstance(result, int):
        if getattr(args, "_error", None) == "Chief conversation is already running":
            raise HostError("Chief conversation is already running. Close it before resuming.")
        raise HostError("Could not prepare chief. Check the instance and chief launch diagnostics.")
    return result


def start(args, builder) -> int:
    from .agents import locked

    # The SDK overlays options.env on os.environ. Remove overrides in this dedicated
    # command before even the version and running-session probes spawn Claude.
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN"):
        if name in os.environ:
            del os.environ[name]
            print(f"Removed {name} from chief-host environment.", file=sys.stderr, flush=True)
    # The launch PATH may omit the mini's native Claude and sm installs.
    paths = [path for path in os.get_exec_path() if os.path.isabs(path)]
    local = str(Path.home() / ".local/bin")
    if local not in paths:
        paths.append(local)
    os.environ["PATH"] = os.pathsep.join(paths)
    if args.resume is not None:
        try:
            args.resume = str(UUID(args.resume))
        except ValueError:
            emit("error", text="Resume requires a conversation UUID.")
            return 2
    try:
        # Terminal diagnostics may include raw Git/SDK stderr. Never relay them over SSH.
        home = config.home().resolve()
        with locked(home, "chief-host"), open(os.devnull, "w") as sink, redirect_stderr(sink):
            if args.serve:
                from .chief_session import run

                return asyncio.run(run(home, args, builder))
            # Foreground JSON lines for local clients.
            with ExitStack() as stack:
                launch, cfg = prepare(args, builder, stack)
                asyncio.run(stdio(launch, cfg.tokens.values()))
        return 0
    except HostError as exc:
        emit("error", text=str(exc))
    except Exception as exc:
        emit("error", text=f"Chief host failed ({type(exc).__name__}).")
    return 1


def options(launch: ChiefLaunch, permission) -> ClaudeAgentOptions:
    binary = shutil.which("claude")
    if not binary:
        raise HostError("Claude Code is missing from PATH on the mini.")
    prompt = {"type": "preset", "preset": "claude_code", "append": launch.prompt}
    if launch.session.kind != "fresh":
        prompt["snapshot"] = False
    return ClaudeAgentOptions(
        cli_path=binary, cwd=launch.cwd, system_prompt=prompt,
        session_id=None if launch.session.resume_arg else launch.session.id, resume=launch.session.resume_arg,
        setting_sources=[], strict_mcp_config=True, mcp_servers=launch.mcp_path,
        settings=json.dumps(launch.settings), tools=launch.tools, allowed_tools=launch.allowed,
        extra_args=launch.flags, **config.JUDGMENT, include_partial_messages=True, can_use_tool=permission,
        stderr=lambda line: None,
    )


class Conversation:
    def __init__(self, tokens, publish=emit):
        self.emit = publish
        self.tokens = tuple(t for t in tokens if t)
        self.pending: dict[str, asyncio.Future] = {}
        self.initialized = asyncio.Event()
        self.busy = False
        self.partial = False
        self.tail = ""

    def redact_roles(self, text: str) -> str:
        for token in self.tokens:
            text = text.replace(token, "[redacted]")
        return text

    def clean(self, text: str) -> str:
        return re.sub(inspection.TOKEN_PATTERN, "[redacted]", self.redact_roles(text))

    def text(self, delta: str, *, flush=False) -> None:
        # Keep any partial bearer prefix off the wire across SDK chunks.
        text = self.redact_roles(self.tail + delta)
        self.tail = ""
        if not flush:
            # Keep a possible key together until its delimiter arrives so that
            # redaction also covers a key split across several text deltas.
            word = re.search(r"(?<![\w-])[\w-]+$", text)
            if word and any(prefix.startswith(word[0]) or word[0].startswith(prefix)
                            for prefix in ("gh", "github_pat_", "sk", "xo", "AK")):
                self.tail = word[0]
            for token in self.tokens:
                for length in range(min(len(token) - 1, len(text)), len(self.tail), -1):
                    if text.endswith(token[:length]):
                        self.tail = text[-length:]
                        break
        if len(text) > len(self.tail):
            self.emit("text", text=self.clean(text[:len(text) - len(self.tail)]))

    async def permission(self, tool, inputs, context):
        # SDK control requests run concurrently with the session event reader.
        await self.initialized.wait()
        command = inputs.get("command") if tool in ("Bash", "Monitor") else None
        if tool == chief_config.CHANGE_TOOL:
            args = inputs.get("args")
            if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
                return PermissionResultDeny(message="Expected sm config arguments.")
            command = shlex.join(["sm", "config", *args])
        key = str(uuid4())
        answer = self.pending[key] = asyncio.get_running_loop().create_future()
        try:
            summary = command or context.title or tool
            reason = context.decision_reason or context.description or "Claude needs your permission."
            self.emit("permission", id=key, tool=self.clean(tool), text=self.clean(summary), reason=self.clean(reason))
            if await answer:
                return PermissionResultAllow(updated_input=inputs)
            return PermissionResultDeny(message="Permission denied by the user.")
        finally:
            self.pending.pop(key, None)
            self.emit("resolved", id=key)

    def deny_pending(self):
        for answer in self.pending.values():
            if not answer.done():
                answer.set_result(False)

    async def request(self, client, item, *, echo_user=False):
        kind = item["type"]
        if kind == "message":
            if self.busy:
                self.emit("error", text="Wait for this turn to finish or interrupt it.")
                return
            self.busy = True
            if echo_user:
                self.emit("user", text=self.clean(item["text"]))
            await client.query(item["text"])
        elif kind == "permission":
            answer = self.pending.get(item["id"])
            if answer and not answer.done():
                answer.set_result(item["allow"])
            else:
                self.emit("error", text="That permission request is no longer pending.")
        elif kind == "interrupt":
            self.deny_pending()
            await client.interrupt()

    async def receive(self, client, session_id):
        async for msg in client.receive_messages():
            if isinstance(msg, SystemMessage) and msg.subtype == "init":
                if msg.data.get("apiKeySource") != "none":
                    raise HostError("Claude did not confirm key-free authentication.")
                if msg.data.get("session_id") != session_id:
                    raise HostError("Claude opened a different conversation.")
                self.emit("init", apiKeySource="none")
                self.initialized.set()
            elif not self.initialized.is_set() and isinstance(msg, (AssistantMessage, StreamEvent, ResultMessage)):
                raise HostError("Missing Claude session authentication details.")
            elif isinstance(msg, StreamEvent) and not msg.parent_tool_use_id:
                event = msg.event
                if event.get("type") == "message_start":
                    self.busy = True
                if event.get("type") == "content_block_start":
                    self.partial = False
                delta = event.get("delta", {})
                if delta.get("type") == "text_delta":
                    self.partial = True
                    self.text(delta["text"])
            elif isinstance(msg, AssistantMessage):
                if msg.error:
                    raise HostError("Claude could not complete the turn.")
                for block in msg.content:
                    if isinstance(block, ToolUseBlock):
                        self.text("", flush=True)
                        self.emit("tool", tool=self.clean(block.name))
                    elif isinstance(block, TextBlock) and not msg.parent_tool_use_id and not self.partial:
                        self.text(block.text)
                self.partial = False
            elif isinstance(msg, ResultMessage):
                self.text("", flush=True)
                self.deny_pending()
                self.busy = self.partial = False
                if msg.is_error:
                    raise HostError("Claude could not complete the turn.")
                self.emit("end")
        raise HostError("Claude disconnected.")


async def serve(launch: ChiefLaunch, conversation: Conversation, inputs):
    async with ClaudeSDKClient(options=options(launch, conversation.permission)) as client:
        info = await client.get_server_info()
        account = (info or {}).get("account") or {}
        plan = account.get("subscriptionType")
        if (account.get("apiProvider") != "firstParty" or account.get("apiKeySource") not in (None, "none")
                or plan not in ("Claude Pro", "Claude Max", "Claude Team", "Claude Enterprise")):
            raise HostError("No confirmed Claude subscription. Check the mini’s Claude Code login.")
        conversation.emit("ready", session=launch.session.id, plan=plan)
        tasks = [asyncio.create_task(inputs(client)),
                 asyncio.create_task(conversation.receive(client, launch.session.id))]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            conversation.deny_pending()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def stdio(launch, tokens):
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=FRAME_LIMIT)
    pipe, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)
    for sig in (signal.SIGHUP, signal.SIGTERM):
        loop.add_signal_handler(sig, pipe.close)

    chat = Conversation(tokens)

    async def inputs(client):
        while line := await reader.readline():
            item = decode(line)
            if not valid_request(item):
                emit("error", text="Invalid chief-host request.")
            elif item["type"] == "stop":
                break
            else:
                await chat.request(client, item)

    try:
        await serve(launch, chat, inputs)
    finally:
        pipe.close()
