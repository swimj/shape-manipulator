"""Read current GitHub checks and failed Actions steps for a recorded project PR."""

from __future__ import annotations

import json
import re
from itertools import chain
from pathlib import Path
from tempfile import TemporaryFile
from typing import BinaryIO

from . import config
from .inspection import (
    GitHubHTTPError, PRReadError, gh_output, pr_secrets, project_pr, redact_pr, redacted_pr_chunks,
)
from .read_limits import ARTIFACT_BYTES

EXPIRED = "The Actions log has expired or was deleted."
RUNNING = "The Actions job is still running or queued. Retry after it finishes."
STALE = "This check is not on the current PR head or latest attempt. List pr_checks again."


_SIGNAL = re.compile(
    rb"(?P<marker>##\[error\])|(?<!##\[)\b(?:fail(?:ed|ure)?|error|fatal|panic|traceback)\b"
    rb"|(?:error|exception):|not found|permission denied|no such file or directory",
    re.IGNORECASE,
)
_GAP = b"\n[... omitted ...]\n"


def _windows(points: list[int], size: int, budget: int) -> list[tuple[int, int]]:
    """Share space across distant signals, favoring context before each one."""
    if size <= budget or not points:
        return [(max(0, size - budget), size)]
    # Group nearby matches before dividing the budget. Each group spans
    # at most an eighth of the budget and there are at most four groups.
    groups = []
    for point in points:
        if groups and point - groups[-1][0] <= budget // 8:
            groups[-1] = (groups[-1][0], point)
        else:
            groups.append((point, point))
    # Prefer later evidence if a small per-step share cannot fit all groups.
    while len(groups) > 1 and budget < len(groups) * (64 + len(_GAP)):
        groups.pop(0)
    width = (budget - (len(groups) - 1) * len(_GAP)) // len(groups)
    windows = []
    for first, last in groups:
        before = (width - (last - first)) * 2 // 3
        left = min(size - width, max(0, first - before))
        if windows and left <= windows[-1][1]:
            windows[-1] = (windows[-1][0], left + width)
        else:
            windows.append((left, left + width))
    return windows


def _excerpt(stream: BinaryIO, secrets: list[bytes], budget: int) -> tuple[str, bool]:
    """Choose context only after redacting the entire stream in bounded reads."""
    start = stream.tell()
    first, last = {}, {}
    carry = b""
    with TemporaryFile() as clean:
        for chunk in chain(redacted_pr_chunks(stream, secrets), [b""]):
            data = carry + chunk
            base = clean.tell() - len(carry)
            clean.write(chunk)
            # The first four bytes of a full overlap supply lookbehind.
            for match in _SIGNAL.finditer(data, 4 if base else 0):
                # A word break at the end of a chunk needs the next byte or EOF.
                if match.end() == len(data) and chunk:
                    continue
                point = base + match.start()
                first.setdefault(match.lastgroup, point)
                last[match.lastgroup] = point
            carry = data[-32:]  # longest signal plus lookbehind

        size = clean.tell()
        points = sorted(set(first.values()) | set(last.values()))
        windows = _windows(points, size, budget)
        parts = []
        for left, right in windows:
            clean.seek(left)
            parts.append(clean.read(right - left))
        text = _GAP.join(parts).decode("utf-8", "ignore")
        return text, size > budget or stream.tell() - start > budget


class _GitHub:
    def __init__(self, cfg: config.Config, url: str):
        host, owner, repo, number = project_pr(cfg, url)
        self.url = url
        self.number = number
        self.api = ["api", "--hostname", host]
        self.root = f"repos/{owner}/{repo}/"
        self.secrets = pr_secrets(cfg)

    def clean(self, text: str) -> str:
        return redact_pr(self.secrets, text.encode()).decode()

    def get(self, path: str) -> dict:
        with gh_output([*self.api, self.root + path], include_status=True) as output:
            return json.loads(output.read(16 * 1024 * 1024))

    def head(self) -> str:
        pr = self.get(f"pulls/{self.number}")
        if not isinstance(pr["html_url"], str) or pr["html_url"].casefold() != self.url.casefold():
            raise PRReadError("GitHub returned a different PR from the one recorded")
        sha = pr["head"]["sha"]
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
            raise PRReadError("GitHub returned no valid PR head SHA")
        return sha

    def pages(self, sha: str, key: str):
        path = "check-runs?filter=latest&" if key == "check_runs" else "status?"
        seen = set()
        page = 1
        while True:
            response = self.get(f"commits/{sha}/{path}per_page=100&page={page}")
            if key == "statuses" and response["sha"] != sha:
                raise PRReadError(STALE)
            for row in response[key]:
                if row["id"] in seen or (key == "check_runs" and row["head_sha"] != sha):
                    raise PRReadError(STALE)
                seen.add(row["id"])
                yield row
            if len(seen) >= response["total_count"]:
                return
            if not response[key]:
                raise PRReadError("GitHub returned an incomplete check list. Retry pr_checks.")
            page += 1

    def checks(self, sha: str):
        # Both endpoints resolve reruns server-side. Never group matrix jobs by name.
        for run in self.pages(sha, "check_runs"):
            actions = (run.get("app") or {}).get("slug") == "github-actions"
            yield {"id": f"check:{run['id']}", "name": self.clean(run["name"]),
                   "status": run["status"], "conclusion": run["conclusion"], "actions": actions,
                   "link": self.clean(run.get("details_url") or run["html_url"])}, run
        for status in self.pages(sha, "statuses"):
            state = status["state"]
            yield {"id": f"status:{status['id']}", "name": self.clean(status["context"]),
                   "status": "pending" if state == "pending" else "completed",
                   "conclusion": None if state == "pending" else state, "actions": False,
                   "link": self.clean(status.get("target_url") or self.url + "/checks")}, status

    def log(self, path: str, budget: int) -> dict:
        with gh_output([*self.api, self.root + path], include_status=True) as output:
            text, truncated = _excerpt(output, self.secrets, budget)
        return {"log": text, "log_truncated": truncated}

    def failure(self, sha: str, check: dict, run: dict, *, limit: int = ARTIFACT_BYTES) -> dict:
        if not check["actions"]:
            return {"message": "This check is outside GitHub Actions. See its link for details."}
        if check["status"] != "completed":
            return {"message": RUNNING}
        if check["conclusion"] in ("success", "neutral", "skipped"):
            return {"message": "This job has no failed steps."}

        # Derive only a number from the link. The job must point back to this
        # specific check run in the project, even when several jobs share a name.
        match = re.search(r"/actions/runs/[0-9]+/job/([1-9][0-9]*)$", run["details_url"])
        if not match:
            raise PRReadError("GitHub returned no Actions job for this check.")
        path = f"actions/jobs/{match[1]}"
        job = self.get(path)
        if (str(job["id"]) != match[1] or job["head_sha"] != sha or job["check_run_url"] != run["url"]):
            raise PRReadError(STALE)
        if job["status"] != "completed":
            return {"message": RUNNING}
        steps = [{"name": self.clean(s["name"]), "number": int(s["number"])}
                 for s in job["steps"] if s["conclusion"] in ("failure", "timed_out")]
        result = {"job_id": job["id"], "attempt": job["run_attempt"], "failed_steps": steps}
        if steps and (budget := limit // len(steps)):
            try:
                logs = [self.log(f"{path}/steps/{step['number']}/logs", budget)
                        for step in steps]
                result["failed_steps"] = [{**step, **log} for step, log in zip(steps, logs)]
                result["log_truncated"] = any(log["log_truncated"] for log in logs)
                return result
            except GitHubHTTPError as exc:
                if exc.status not in (404, 410):
                    raise
        # Older servers may provide only the job log. Some jobs fail outside a step.
        try:
            result.update(self.log(f"{path}/logs", limit))
        except GitHubHTTPError as exc:
            if exc.status not in (404, 410):
                raise
            result["message"] = EXPIRED
        return result


FAILURES = {"failure", "error", "timed_out", "action_required", "startup_failure"}


def _result(check: dict) -> str | None:
    """Normalize gh's CheckRun / StatusContext union and the REST reader's rows."""
    status = (check.get("status") or "").lower()
    if status and status != "completed":
        return None
    result = (check.get("conclusion") or check.get("state") or "").lower()
    return None if result in ("", "pending", "expected") else result


def observation(cfg: config.Config, pr: dict) -> dict:
    """Use the PR listing for ordinary polls. A full page can hide more checks."""
    head = pr["headRefOid"]
    checks = pr.get("statusCheckRollup") or []
    if len(checks) >= 100:
        checks = [check for check, _ in _GitHub(cfg, pr["url"]).checks(head)]
    results = [_result(c) for c in checks]
    secrets = pr_secrets(cfg)
    failed = [redact_pr(secrets, (c.get("name") or c.get("context") or "Unnamed check").encode()).decode()
              for c, result in zip(checks, results) if result in FAILURES]
    passed = "success" in results and all(r in ("success", "neutral", "skipped") for r in results)
    return {"head": head, "failed": sorted(failed), "pending": None in results, "passed": passed}


def failure_evidence(cfg: config.Config, pr: dict) -> list[dict]:
    """Refresh latest attempts once, then share the log budget across failed jobs."""
    sha = pr["headRefOid"]
    github = _GitHub(cfg, pr["url"])
    try:
        rows = list(github.checks(sha))
    except PRReadError as exc:
        # Some installations allow the GraphQL PR lookup but restrict the
        # Checks API. Only a complete, fresh rollup can stand in for that list.
        checks = pr.get("statusCheckRollup") or []
        if not checks or len(checks) >= 100 or str(exc) == STALE:
            raise
        if any(_result(c) is None for c in checks):
            return []
        return [{"name": github.clean(c.get("name") or c.get("context") or "Unnamed check"),
                 "link": github.clean(c.get("detailsUrl") or c.get("targetUrl") or pr["url"] + "/checks"),
                 "conclusion": _result(c), "message": str(exc)} for c in checks if _result(c) in FAILURES]
    if any(_result(check) is None for check, _ in rows):
        return []
    failures = [(check, raw) for check, raw in rows if _result(check) in FAILURES]
    budget = ARTIFACT_BYTES // max(1, sum(c["actions"] for c, _ in failures))
    evidence = []
    for check, raw in failures:
        try:
            detail = github.failure(sha, check, raw, limit=budget)
        except PRReadError as exc:
            detail = {"message": str(exc)}
        except (KeyError, TypeError, ValueError, OSError):
            detail = {"message": "GitHub returned unreadable job or log data."}
        if detail.get("message") in (STALE, RUNNING):
            return []
        evidence.append({**check, **detail})
    return evidence


def read(home: Path, url: str, check_id: str | None = None) -> dict:
    """The caller supplies the URL from the packet record, never a client URL."""
    github = _GitHub(config.load(home / "config.toml"), url)
    sha = github.head()
    result = {"url": github.clean(url), "head_sha": sha}
    if check_id is None:
        result["checks"] = [check for check, _ in github.checks(sha)]
        if not result["checks"]:
            result["message"] = "This PR has no checks on its current head."
    else:
        for check, raw in github.checks(sha):
            if check["id"] == check_id:
                result["check"] = check
                result.update(github.failure(sha, check, raw))
                break
        else:
            raise PRReadError(STALE)
    if github.head() != sha:
        raise PRReadError("The PR head changed during the read. Retry pr_checks.")
    return result
