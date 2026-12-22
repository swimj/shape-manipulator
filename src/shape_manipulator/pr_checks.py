"""Read current GitHub checks and failed Actions steps for a recorded project PR."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import BinaryIO

from . import config
from .inspection import GitHubHTTPError, PRReadError, gh_output, pr_secrets, project_pr, redact_pr
from .read_limits import ARTIFACT_BYTES

EXPIRED = "The Actions log has expired or was deleted."
RUNNING = "The Actions job is still running or queued. Retry after it finishes."
STALE = "This check is not on the current PR head or latest attempt. List pr_checks again."


def _excerpt(stream: BinaryIO, secrets: list[bytes], budget: int) -> tuple[str, bool]:
    """Keep the first Actions error with context, even with a long postamble."""
    start = stream.tell()
    end = stream.seek(0, os.SEEK_END)
    right = end
    if end - start > budget:
        stream.seek(start)
        marker = b"##[error]"
        carry = b""
        while chunk := stream.read(64 * 1024):
            data = carry + chunk
            offset = data.find(marker)
            if offset >= 0:
                error = stream.tell() - len(data) + offset
                right = min(end, max(start + budget, error + budget // 3))
                break
            carry = data[1 - len(marker):]

    # Protect literal credentials that cross either cut. If the right edge
    # bisects a known secret, include its end in the input to redaction.
    guard = max([512, *map(len, secrets)])
    left = max(start, right - budget - guard)
    stream.seek(left)
    raw = stream.read(right - left + guard)
    cut = right - left
    for secret in secrets:
        pos = raw.find(secret, max(0, cut - len(secret) + 1))
        if 0 <= pos < cut:
            cut = pos + len(secret)
    clean = redact_pr(secrets, raw[:cut])
    if left > start:
        # A bearer of arbitrary length can start before the lookbehind.
        # Discard the ambiguous leading token, including a partial scheme.
        clean = re.sub(rb"^(?:[A-Za-z]{0,6}[ \t]+)?[A-Za-z0-9._~+/=-]+", b"[redacted]", clean)
    truncated = end - start > budget or len(clean) > budget
    if len(clean) > budget:
        marker_at = clean.find(b"##[error]")
        if marker_at >= 0:
            clean = clean[:max(budget, marker_at + budget // 3)]
        clean = clean[-budget:]
    return clean.decode("utf-8", "ignore"), truncated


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
