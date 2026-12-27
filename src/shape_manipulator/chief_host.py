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
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, ExitStack, redirect_stderr, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from . import chief_config, chief_limits, chief_reads, chief_shell, chief_uploads, config, inspection
from .chief_attach import FRAME_LIMIT, decode, valid_request
from .chief_timing import Timings

if TYPE_CHECKING:
    from claude_agent_sdk import ClaudeAgentOptions

    from .cli import ChiefLaunch


# Keep possible credentials and absolute paths in one sequenced frame so
# a device can filter them even on replay starting halfway through a turn.
_OPEN_VALUE = re.compile(
    r"(?i:Bearer[ \t]+[A-Za-z0-9._~+/=-]*)\Z|sm-(?:device|thread|research|implementer)\.[\w-]*\Z"
    r"""|(?:^|(?<=[\s=(`'"<:]))(?:~|(?:file:|~?/)[^\s=(`'"<>:]*)\Z"""
)


class HostError(Exception):
    """Only fixed, public diagnostics belong here."""


def emit(kind: str, **fields) -> None:
    print(json.dumps({"type": kind, **fields}), flush=True)


def _load_runtime(timings):
    # Import and compile schemas only. No Claude process, settings or grants.
    with timings.measure("sdk_import"):
        import claude_agent_sdk
    with timings.measure("tool_schemas"):
        from .mcp_server import registered_tools

        registered_tools()


def prepare(args, builder, stack):
    if getattr(args, "serve", False):
        with ThreadPoolExecutor(max_workers=1) as pool:
            runtime = pool.submit(_load_runtime, args._timings)
            result = builder(args, stack, runtime=runtime)
    else:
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


def options(launch: ChiefLaunch, permission, landing_guard=None) -> ClaudeAgentOptions:
    from claude_agent_sdk import ClaudeAgentOptions, HookMatcher

    binary = shutil.which("claude")
    if not binary:
        raise HostError("Claude Code is missing from PATH on the mini.")
    prompt = {"type": "preset", "preset": "claude_code", "append": launch.prompt}
    if launch.session.kind != "fresh":
        prompt["snapshot"] = False
    return ClaudeAgentOptions(
        cli_path=binary, cwd=launch.cwd, system_prompt=prompt,
        hooks={"PreToolUse": [HookMatcher(matcher="^mcp__sm__pr_land(_cancel)?$", hooks=[landing_guard])]}
        if landing_guard else None,
        session_id=None if launch.session.resume_arg else launch.session.id, resume=launch.session.resume_arg,
        setting_sources=[], strict_mcp_config=True, mcp_servers=launch.mcp_path,
        settings=json.dumps(launch.settings), tools=launch.tools, allowed_tools=launch.allowed,
        extra_args=launch.flags, model=launch.role.model, effort=launch.role.effort,
        permission_mode=launch.permission_mode, include_partial_messages=True, can_use_tool=permission,
        # Claude may return image content, e.g. in Read results. The public socket stays at 1 MiB.
        max_buffer_size=chief_uploads.SDK_MESSAGE_BYTES, stderr=lambda line: None,
    )


async def _messages(client):
    from claude_agent_sdk import ClaudeSDKError

    while True:
        try:
            async for message in client.receive_messages():
                yield message
            return
        except ClaudeSDKError as exc:
            # A missing required field ends the SDK iterator after it consumes
            # that frame. Continue on the same stream only for limit notices.
            data = getattr(exc, "data", None)
            if not isinstance(data, dict) or data.get("type") != "rate_limit_event":
                raise


class Conversation:
    def __init__(self, tokens, publish=emit, *, timings=None):
        self.timings = timings or Timings()
        self.emit = publish
        self.tokens = tuple(t for t in tokens if t)
        self.upload_session: str | None = None
        self.pending: dict[str, asyncio.Future] = {}
        self.initialized = asyncio.Event()
        self.busy = False
        self.phone_turn = False
        self.interrupted = False
        self.partial = False
        self.tail = ""

    def redact_roles(self, text: str) -> str:
        for token in self.tokens:
            text = text.replace(token, "[redacted]")
        return text

    def clean(self, text: str) -> str:
        return inspection.redact_pr([], self.redact_roles(text).encode()).decode()

    def text(self, delta: str, *, flush=False) -> None:
        # Keep any partial bearer prefix off the wire across SDK chunks.
        text = self.redact_roles(self.tail + delta)
        self.tail = ""
        if not flush:
            # Keep a possible key together until its delimiter arrives so that
            # redaction also covers a key split across several text deltas.
            word = re.search(r"(?<![\w-])[\w-]+$", text)
            if word and (any(prefix.startswith(word[0]) or word[0].startswith(prefix)
                             for prefix in ("gh", "github_pat_", "sk", "xo", "AK", "sm-"))
                         or "bearer".startswith(word[0].lower()) or "file".startswith(word[0])):
                self.tail = word[0]
            if value := _OPEN_VALUE.search(text):
                self.tail = value[0]
            for token in self.tokens:
                for length in range(min(len(token) - 1, len(text)), len(self.tail), -1):
                    if text.endswith(token[:length]):
                        self.tail = text[-length:]
                        break
        if len(text) > len(self.tail):
            self.emit("text", text=self.clean(text[:len(text) - len(self.tail)]))

    async def permission(self, tool, inputs, context):
        from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

        # SDK control requests run concurrently with the session event reader.
        await self.initialized.wait()
        command = None
        reason = context.decision_reason or context.description or "Claude needs your permission."
        if tool in ("Bash", "Monitor"):
            command = inputs.get("command")
            # The SDK's decision reason can omit the requested hosts.
            if network := chief_shell.network_decision(inputs):
                if network.action == "deny":
                    return PermissionResultDeny(message=network.reason)
                reason = network.reason
                if context.decision_reason and context.decision_reason != reason:
                    reason += "\n" + context.decision_reason
        elif tool == chief_config.CHANGE_TOOL:
            args = inputs.get("args")
            if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
                return PermissionResultDeny(message="Expected sm config arguments.")
            command = shlex.join(["sm", "config", *args])
        key = str(uuid4())
        answer = self.pending[key] = asyncio.get_running_loop().create_future()
        try:
            summary = command or context.title or tool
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

    async def landing_guard(self, event, tool_use_id, context):
        # Keep the origin of the initiating message across device takeovers.
        if self.phone_turn:
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                            "permissionDecisionReason": "Use the Mac app or terminal for landing."}}
        return {}

    async def request(self, client, item, *, echo_user=False, upload: bytes | None = None, phone=False) -> str:
        kind = item["type"]
        if kind == "message":
            if self.busy:
                self.emit("error", text="Wait for this turn to finish or interrupt it.", busy=True)
                return "busy"
            self.busy = True
            self.phone_turn = phone
            display = prompt = item["text"]
            refs = item.get("attachments")
            if refs or upload is not None:
                try:
                    if not self.upload_session:
                        raise ValueError
                    if upload is not None:
                        refs = await asyncio.to_thread(chief_uploads.save, self.upload_session, item["files"], upload)
                    display, content = await asyncio.to_thread(chief_uploads.message, self.upload_session, refs, display)
                except (ValueError, OSError):
                    self.busy = False
                    self.emit("error", text="Cannot open these attachments. Check the files and try again.", busy=False)
                    return "invalid_attachments"

                async def multimodal():
                    yield {"type": "user", "message": {"role": "user", "content": content},
                           "parent_tool_use_id": None}

                prompt = multimodal()
            if echo_user:
                self.emit("user", text=self.clean(display))
            await client.query(prompt)
        elif kind == "permission":
            answer = self.pending.get(item["id"])
            if answer and not answer.done():
                answer.set_result(item["allow"])
            else:
                self.emit("error", text="That permission request is no longer pending.")
                return "permission_gone"
        elif kind == "interrupt":
            self.interrupted = self.busy
            self.deny_pending()
            await client.interrupt()
        return "delivered"

    async def receive(self, client, session_id, db_path: Path, writer: ThreadPoolExecutor):
        from claude_agent_sdk import (
            AssistantMessage, RateLimitEvent, ResultMessage, SystemMessage, TextBlock, ToolUseBlock,
        )
        from claude_agent_sdk.types import StreamEvent

        async for msg in _messages(client):
            if isinstance(msg, SystemMessage) and msg.subtype == "init":
                if msg.data.get("apiKeySource") != "none":
                    raise HostError("Claude did not confirm key-free authentication.")
                if msg.data.get("session_id") != session_id:
                    raise HostError("Claude opened a different conversation.")
                self.emit("init", apiKeySource="none")
                self.initialized.set()
            elif not self.initialized.is_set() and isinstance(msg, (AssistantMessage, StreamEvent, ResultMessage)):
                raise HostError("Missing Claude session authentication details.")
            elif isinstance(msg, RateLimitEvent) and self.initialized.is_set():
                # Queue only allowlisted values. Never wait for SQLite in the
                # message loop or send recording failures down the chat stream.
                with suppress(Exception):
                    if msg.session_id == session_id:
                        reading = chief_limits.hosted(msg.rate_limit_info)
                        writer.submit(chief_limits.record, db_path, "hosted", reading, datetime.now(UTC))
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
                self.interrupted = False
        raise HostError("Claude disconnected.")


async def serve(launch: ChiefLaunch, conversation: Conversation, inputs):
    from claude_agent_sdk import ClaudeSDKClient

    uploads = chief_reads.session_uploads(launch.session.id)
    if uploads and str(uploads) in launch.settings["permissions"].get("additionalDirectories", ()):
        conversation.upload_session = launch.session.id
    async with AsyncExitStack() as stack:
        with conversation.timings.measure("claude_start"):
            client = await stack.enter_async_context(ClaudeSDKClient(options=options(launch, conversation.permission, conversation.landing_guard)))
        with conversation.timings.measure("subscription_check"):
            info = await client.get_server_info()
            account = (info or {}).get("account") or {}
            plan = account.get("subscriptionType")
            if (account.get("apiProvider") != "firstParty" or account.get("apiKeySource") not in (None, "none")
                    or plan not in ("Claude Pro", "Claude Max", "Claude Team", "Claude Enterprise")):
                raise HostError("No confirmed Claude subscription. Check the mini’s Claude Code login.")
        conversation.emit("ready", session=launch.session.id, plan=plan)
        writer = ThreadPoolExecutor(max_workers=1)
        tasks = [asyncio.create_task(inputs(client)),
                 asyncio.create_task(conversation.receive(client, launch.session.id, launch.db_path, writer))]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            conversation.deny_pending()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            writer.shutdown(wait=False)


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
