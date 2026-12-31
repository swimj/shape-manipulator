"""Claude Code PreToolUse hook for the chief's Edit and Write tools.

Invoked with the canonical instance memory directory and optional private notes file.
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
        if len(sys.argv) > 2 and str(target) == sys.argv[2] and target.resolve() == target:
            if not target.exists() or (target.is_file() and target.stat().st_nlink == 1):
                print(json.dumps({"hookSpecificOutput": {
                    "hookEventName": "PreToolUse", "permissionDecision": "allow"}}))
                return 0
        target = target.resolve()
        if root.resolve(strict=True) == root and root in target.parents:
            if not target.exists() or (target.is_file() and target.stat().st_nlink == 1):
                return 0
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        pass
    extra = f" or {sys.argv[2]}" if len(sys.argv) > 2 and sys.argv[2] else ""
    print(f"The chief may edit only files in {root}{extra}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
