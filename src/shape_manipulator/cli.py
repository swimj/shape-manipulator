"""The `sm` command."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from . import config
from .core import HANDLES, Caller, Core, HandleError, RoleError
from .store import Store


def _store(cfg: config.Config) -> Store:
    return Store(cfg.db_path)


def _core(cfg: config.Config) -> Core:
    return Core(_store(cfg), policy=cfg.policy, project=cfg.project)


def _print(value: Any) -> None:
    print(json.dumps(value, indent=2, ensure_ascii=False, default=str))


def _parse_kv(pairs: list[str]) -> dict[str, Any]:
    """key=value pairs; values are parsed as JSON when they parse, else kept as strings."""
    out: dict[str, Any] = {}
    for pair in pairs:
        key, sep, raw = pair.partition("=")
        if not sep:
            raise SystemExit(f"expected key=value, got {pair!r}")
        try:
            out[key] = json.loads(raw)
        except json.JSONDecodeError:
            out[key] = raw
    return out


def _invoke(cfg: config.Config, role: str, name: str, kwargs: dict[str, Any]) -> int:
    try:
        _print(_core(cfg).call(Caller.for_role(role, "cli"), name, **kwargs))
    except (RoleError, HandleError, TypeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


def cmd_call(args: argparse.Namespace) -> int:
    kwargs = json.loads(args.json) if args.json else _parse_kv(args.args)
    return _invoke(config.load(), args.role, args.handle, kwargs)


def cmd_add(args: argparse.Namespace) -> int:
    return _invoke(config.load(), "front", "intake_add", {"text": " ".join(args.text)})


def cmd_status(args: argparse.Namespace) -> int:
    return _invoke(config.load(), "front", "status", {})


def cmd_events(args: argparse.Namespace) -> int:
    store = _store(config.load())
    after = max(store.max_seq() - args.last, 0) if args.after is None else args.after
    for e in store.events(after=after):
        print(f"{e.seq:>6} {e.ts[:19]} {e.ledger:<12} {e.kind:<20} {e.subject:<32} {e.actor}")
        if args.payload:
            print("       " + json.dumps(e.payload, ensure_ascii=False))
    return 0


def mcp_client_config(
    cfg: config.Config, role: str, run_id: str | None = None, name: str = "sm"
) -> dict[str, Any]:
    """MCP config for `claude --mcp-config` (also the shape `.mcp.json` uses).

    Headless role runs connect to one instance and use the name `sm` (tools: mcp__sm__*).
    Interactive sessions that see several instances need a distinct name per instance.
    """
    headers = {"Authorization": f"Bearer {cfg.tokens[role]}"}
    if run_id:
        headers["X-SM-Run"] = run_id
    return {"mcpServers": {name: {"type": "http", "url": cfg.mcp_url, "headers": headers}}}


def cmd_mcp_config(args: argparse.Namespace) -> int:
    text = json.dumps(mcp_client_config(config.load(), args.role, args.run_id, args.name), indent=2)
    if args.out:
        import os

        fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text + "\n")
        print(f"Wrote {args.out} (contains the {args.role} token; mode 0600)")
    else:
        print(text)
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    from .mcp_server import serve

    cfg = config.load()
    if args.port:
        cfg.port = args.port
    serve(_core(cfg), cfg)
    return 0


FRONT_DENIED_TOOLS = ["Edit", "Write", "NotebookEdit", "Bash"]


def _prompt(name: str) -> str:
    from importlib.resources import files

    return (files("shape_manipulator") / "prompts" / name).read_text()


def front_command(cfg: config.Config, instance_dir: "Path", allow_bash: bool = False) -> tuple["Path", list[str], "Path"]:
    """(working directory, argv, mcp config path) for an interactive front-door session."""
    from pathlib import Path

    transition = bool(cfg.project.get("transition"))
    if transition:
        repo = cfg.project.get("repo_path")
        if not repo:
            raise SystemExit("transition = true needs [project] repo_path in config.toml")
        cwd = Path(repo).expanduser()
        mode = _prompt("front-transition.md")
    else:
        cwd = instance_dir
        mode = _prompt("front-wiki-only.md")
    prompt = _prompt("front.md").replace("{project}", cfg.name).replace("{mode_section}", mode)
    mcp_path = instance_dir / "mcp-front.json"
    denied = [t for t in FRONT_DENIED_TOOLS if not (allow_bash and t == "Bash")]
    argv = [
        "claude",
        "--strict-mcp-config", "--mcp-config", str(mcp_path),
        "--allowedTools", "mcp__sm",
        "--disallowedTools", *denied,
        "--append-system-prompt", prompt,
    ]
    return cwd, argv, mcp_path


def cmd_front(args: argparse.Namespace) -> int:
    import os

    cfg = config.load()
    instance_dir = config.config_path().parent
    cwd, argv, mcp_path = front_command(cfg, instance_dir, allow_bash=args.allow_bash)
    if args.dry_run:
        print(f"cd {cwd}")
        print(" ".join(json.dumps(a) if (" " in a or not a) else a for a in argv[:-1]) + " <front prompt>")
        return 0
    fd = os.open(mcp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(mcp_client_config(cfg, "front"), indent=2))
    os.chdir(cwd)
    os.execvp(argv[0], argv)
    return 0  # not reached


def cmd_tick(args: argparse.Namespace) -> int:
    from . import agents

    cfg = config.load()
    instance_dir = config.config_path().parent
    store = _store(cfg)
    if not args.force and not agents.has_work(store, args.role):
        print(f"{args.role}: nothing new since the last run")
        return 0
    plan = agents.plan_run(cfg, instance_dir, args.role)
    if args.dry_run:
        print(f"cd {plan.cwd}")
        print(" ".join(json.dumps(a) if (" " in a or not a) else a for a in plan.argv[:-1]) + " <prompt>")
        return 0
    try:
        with agents.locked(instance_dir, args.role):
            print(f"{args.role} run {plan.run_id} started; log: {plan.log_path}")
            code = agents.execute(cfg, plan, timeout=args.timeout)
    except agents.LockBusy as exc:
        print(str(exc))
        return 0
    print(f"{args.role} run {plan.run_id} exited {code}")
    return code


def cmd_init(args: argparse.Namespace) -> int:
    config.select(args.project)
    cfg, created = config.init(force=args.force, project_name=args.project, port=args.port)
    _store(cfg).close()
    where = config.config_path()
    print(f"{'Created' if created else 'Already exists:'} {where}")
    print(f"Database: {cfg.db_path}")
    print(f"Project: {cfg.name}   MCP: {cfg.mcp_url}")
    return 0


def cmd_rebuild_index(args: argparse.Namespace) -> int:
    store = _store(config.load())
    n = store.rebuild_index()
    print(f"Replayed {n} events into a fresh index.")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    store = _store(config.load())
    problems = store.verify()
    if problems:
        print(f"Index differs from a replay of the log ({len(problems)} rows):")
        for p in problems[:50]:
            print("  " + p)
        return 1
    print(f"OK: index matches a replay of {store.max_seq()} events.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sm", description="shape-manipulator control plane")
    parser.add_argument("-i", "--instance", help="project instance to act on (or set SM_INSTANCE)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("instances", help="list instances and their ports").set_defaults(func=cmd_instances)

    p = sub.add_parser("init", help="create an instance for one project: config, role tokens, database")
    p.add_argument("--force", action="store_true", help="overwrite config and regenerate tokens")
    p.add_argument("project", help="name of the one project (codeline) this instance manages")
    p.add_argument("--port", type=int, help=f"MCP port; give each instance its own (default {config.DEFAULT_PORT})")
    p.set_defaults(func=cmd_init)

    sub.add_parser("rebuild-index", help="drop the index and replay the log").set_defaults(
        func=cmd_rebuild_index
    )
    sub.add_parser("verify", help="compare the live index with a replay of the log").set_defaults(
        func=cmd_verify
    )

    p = sub.add_parser("call", help="call any handle as a role, e.g. sm call packet_list state=proposed")
    p.add_argument("handle", choices=sorted(HANDLES))
    p.add_argument("args", nargs="*", help="key=value arguments (values parsed as JSON if possible)")
    p.add_argument("--role", default="front", choices=config.ROLES)
    p.add_argument("--json", help="arguments as one JSON object instead of key=value pairs")
    p.set_defaults(func=cmd_call)

    p = sub.add_parser("add", help="add an intake item (front role)")
    p.add_argument("text", nargs="+")
    p.set_defaults(func=cmd_add)

    sub.add_parser("status", help="status digest (front role)").set_defaults(func=cmd_status)

    p = sub.add_parser("events", help="print the event log")
    p.add_argument("--after", type=int, help="print events after this seq")
    p.add_argument("--last", type=int, default=30, help="print the last N events (default 30)")
    p.add_argument("--payload", action="store_true", help="also print payloads")
    p.set_defaults(func=cmd_events)

    p = sub.add_parser("serve", help="run the MCP server (streamable HTTP, localhost only)")
    p.add_argument("--port", type=int, help="override the configured port")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("tick", help="run one headless role pass if there is new work")
    p.add_argument("role", choices=["shaper"])
    p.add_argument("--force", action="store_true", help="run even with nothing new")
    p.add_argument("--dry-run", action="store_true", help="print the command instead of running it")
    p.add_argument("--timeout", type=int, default=1800, help="seconds before the run is killed")
    p.set_defaults(func=cmd_tick)

    p = sub.add_parser("front", help="start an interactive front-door Claude session for this instance")
    p.add_argument("--dry-run", action="store_true", help="print the command instead of running it")
    p.add_argument("--allow-bash", action="store_true", help="allow Bash (asks per command); denied by default")
    p.set_defaults(func=cmd_front)

    p = sub.add_parser("mcp-config", help="print an MCP client config for a role (contains its token)")
    p.add_argument("role", choices=config.ROLES)
    p.add_argument("--run-id", help="sent as X-SM-Run so events record <role>:<run id>")
    p.add_argument("--name", default="sm", help="MCP server name (default sm; use sm-<project> when a "
                   "session connects to several instances)")
    p.add_argument("--out", help="write to this file with mode 0600 instead of stdout")
    p.set_defaults(func=cmd_mcp_config)
    return parser


def cmd_instances(args: argparse.Namespace) -> int:
    names = config.instances()
    if not names:
        print(f"No instances under {config.root()}. Create one with `sm init <project>`.")
    for name in names:
        cfg = config.load(config.root() / name / "config.toml")
        print(f"{name:<24} {cfg.mcp_url}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config.select(args.instance)
    try:
        return args.func(args)
    except (config.InstanceError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
