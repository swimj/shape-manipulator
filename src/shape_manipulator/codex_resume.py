"""Command-line compatibility checks shared by local Codex terminal joins."""

import os
import subprocess
import tempfile


def local_command(*overrides: str) -> list[str]:
    """Validate the required options before addressing any saved thread."""
    command = ["codex", "resume", "--no-daemon"]
    for override in overrides:
        command.extend(["-c", override])

    # Codex validates -c before checking for a terminal. --help skips that
    # validation. Give the parser no terminal, project, thread ID or prompt.
    # Check before unarchiving, handing off a lane or consuming a waiting plan.
    keys = [override.partition("=")[0] for override in overrides]
    try:
        with tempfile.TemporaryDirectory() as scratch:
            env = {**os.environ, "HOME": scratch, "CODEX_HOME": scratch}
            result = subprocess.run(command, cwd=scratch, env=env,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, timeout=5)
    except subprocess.TimeoutExpired:
        raise ValueError(f"Timed out checking Codex resume settings {', '.join(keys)}. "
                         "Check the Codex installation and retry.") from None

    # Ignore the expected non-terminal error and any deprecation warnings.
    # Only report the option names we supplied, never raw config diagnostics.
    if result.returncode:
        errors = b"\n".join(line for line in result.stderr.splitlines() if not line.startswith(b"Warning:"))
        rejected = [key for key in keys if key.encode() in errors]
        if rejected or b"--config" in errors or b"'-c'" in errors:
            raise ValueError(f"Codex rejected the required resume settings {', '.join(rejected or keys)}. "
                             "Update sm or use a compatible Codex CLI (tested with 0.179.0), then retry.")
    return command
