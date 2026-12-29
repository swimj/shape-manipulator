"""One mini check with a disposable browser, local app, Codex home and model provider."""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mini-only", action="store_true",
                        help="Run only the opt-in tests when the rest of the suite runs separately.")
    args = parser.parse_args()
    tests = [] if args.mini_only else [
        "tests/test_browser_proxy.py",
        "tests/test_chief_shell.py::test_installed_sm_in_macos_sandbox",
        "tests/test_research_turn.py::test_here_document_after_join",
        "tests/test_research_turn.py::test_approved_shell_command",
        "tests/test_research_turn.py::test_shell_scope_and_scratch_script",
        "tests/test_research_turn.py::test_file_tool_denials_and_late_upload",
    ]
    if sys.platform != "darwin" or not shutil.which("codex"):
        raise SystemExit("Run on the mini with Codex installed.")
    with tempfile.TemporaryDirectory(prefix="sm-browser-", dir="/private/tmp") as folder:
        print(f"Temporary test folder  {folder}", flush=True)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("SM_", "_SM_", "GIT_", "CODEX_", "PLAYWRIGHT_", "PYTEST_"))}
        env.update(HOME=folder, TMPDIR=folder, CODEX_HOME=f"{folder}/codex", SM_ROOT=f"{folder}/instances",
                   PLAYWRIGHT_BROWSERS_PATH=f"{folder}/browsers", GIT_CONFIG_NOSYSTEM="1",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
        command = [sys.executable, "-I", "-m"]
        repo = Path(__file__).resolve().parents[1]
        try:
            subprocess.run([*command, "playwright", "install", "--only-shell", "chromium"],
                           cwd=repo, env=env, check=True)
            subprocess.run([*command, "pytest", "-qs", "--tb=short", "-x", "-p", "no:cacheprovider",
                            "--basetemp", f"{folder}/checks", *tests,
                            "tests/test_browser_mini.py"], cwd=repo, check=True,
                           env={**env, "SM_TEST_APP_BROWSER": folder})
        except subprocess.CalledProcessError:
            raise SystemExit("App browser checks failed. Temporary test folder removed.") from None
    print("Passed. Removed the browser, screenshots, instance, Codex home and local app.")


if __name__ == "__main__":
    main()
