"""Claude Code PreToolUse hook for the chief's Edit and Write tools.

Invoked with the canonical instance memory directory as its sole argument.
Claude Code treats exit 2 as a hard refusal, including in interactive sessions.
"""

import json
import sys
from pathlib import Path


def main() -> int:
    root = Path(sys.argv[1])
    try:
        event = json.load(sys.stdin)
        # Both tools specify an absolute file_path. Refuse ambiguous paths before
        # Claude's own working-directory and tilde expansion can interpret them.
        target = Path(event["tool_input"]["file_path"])
        if not target.is_absolute():
            raise ValueError("expected absolute file_path")
        target = target.resolve()
        if root.resolve(strict=True) == root and root in target.parents:
            if not target.exists() or (target.is_file() and target.stat().st_nlink == 1):
                return 0
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        pass
    print(f"The chief may edit only files in {root}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
