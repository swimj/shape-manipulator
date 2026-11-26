"""The `sm` command."""

from __future__ import annotations

import argparse
import sys

from . import config
from .store import Store


def _store(cfg: config.Config) -> Store:
    return Store(cfg.db_path)


def cmd_init(args: argparse.Namespace) -> int:
    cfg, created = config.init(force=args.force)
    _store(cfg).close()
    where = config.config_path()
    print(f"{'Created' if created else 'Already exists:'} {where}")
    print(f"Database: {cfg.db_path}")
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
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="create config, role tokens and database")
    p.add_argument("--force", action="store_true", help="overwrite config and regenerate tokens")
    p.set_defaults(func=cmd_init)

    sub.add_parser("rebuild-index", help="drop the index and replay the log").set_defaults(
        func=cmd_rebuild_index
    )
    sub.add_parser("verify", help="compare the live index with a replay of the log").set_defaults(
        func=cmd_verify
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
