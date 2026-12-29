"""Read GitHub checks at a project PR's current head or at pinned merge commits."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path
from tempfile import TemporaryFile
from typing import TYPE_CHECKING, BinaryIO, Callable
from urllib.parse import quote

from . import config
from .inspection import (
    GitHubHTTPError, PRReadError, gh_output, parse_pr_url, pr_secrets, project_pr, redact_pr, redacted_pr_chunks,
)
from .read_limits import ARTIFACT_BYTES

if TYPE_CHECKING:
    from .restack import Restack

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


class ProjectReader:
    """Only construct API paths relative to the verified project repository."""

    def __init__(self, cfg: config.Config, repository: tuple[str, str, str]):
        host, owner, repo = repository
        self.url = f"https://{host}/{owner}/{repo}"
        self.api = ["api", "--hostname", host]
        self.root = f"repos/{owner}/{repo}/"
        self.secrets = pr_secrets(cfg)

    def clean(self, text: str) -> str:
        return redact_pr(self.secrets, text.encode()).decode()

    def get(self, path: str) -> dict:
        with gh_output([*self.api, self.root + path], include_status=True) as output:
            return json.loads(output.read(16 * 1024 * 1024))

    def tip(self, branch: str) -> str:
        ref = self.get("git/ref/heads/" + quote(branch, safe="/"))
        if ref["ref"] != "refs/heads/" + branch or ref["object"]["type"] != "commit":
            raise PRReadError(STALE)
        return commit_sha(ref["object"]["sha"])

    def later(self, base: str, tip: str) -> bool:
        result = self.get(f"compare/{commit_sha(base)}...{commit_sha(tip)}?per_page=1")
        return (result["status"] == "ahead" and result["base_commit"]["sha"] == base
                and result["merge_base_commit"]["sha"] == base)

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
                   "link": self.clean(run.get("details_url") or run.get("html_url") or self.url + "/checks")}, run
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

    def failed_steps(self, steps: list[dict]) -> list[dict]:
        return [{"name": self.clean(s["name"]), "number": int(s["number"])}
                for s in steps if s["conclusion"] in ("failure", "timed_out")]

    def job_failure(self, job: dict, steps: list[dict], limit: int, *, max_steps: int | None = None) -> dict:
        path = f"actions/jobs/{job['id']}"
        result = {"job_id": job["id"], "attempt": job["run_attempt"], "failed_steps": steps}
        if steps and (max_steps is None or len(steps) <= max_steps) and (budget := limit // len(steps)):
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


class _GitHub(ProjectReader):
    def __init__(self, cfg: config.Config, url: str):
        host, owner, repo, self.number = project_pr(cfg, url)
        super().__init__(cfg, (host, owner, repo))
        self.url = url

    def head(self) -> str:
        pr = self.get(f"pulls/{self.number}")
        if not isinstance(pr["html_url"], str) or pr["html_url"].casefold() != self.url.casefold():
            raise PRReadError("GitHub returned a different PR from the one recorded")
        return commit_sha(pr["head"]["sha"])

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
        return self.job_failure(job, self.failed_steps(job["steps"]), limit)


FAILURES = {"failure", "error", "timed_out", "action_required", "startup_failure"}


def _result(check: dict) -> str | None:
    """Normalize gh's CheckRun / StatusContext union and the REST reader's rows."""
    status = (check.get("status") or "").lower()
    if status and status != "completed":
        return None
    result = (check.get("conclusion") or check.get("state") or "").lower()
    return None if result in ("", "pending", "expected") else result


def commit_sha(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value):
        raise PRReadError("Expected a GitHub commit SHA")
    return value


def check_key(kind: str, app: dict, name: str) -> str:
    identity = [kind, app.get("id") or app.get("slug"), name]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def notice_name(name: str) -> str:
    return "".join(c if c.isprintable() else " " for c in name).strip()[:256] or "Unnamed check"


@dataclass
class CommitChecks:
    pending: set[str] = field(default_factory=set)
    passed: set[str] = field(default_factory=set)
    failed: dict[str, dict] = field(default_factory=dict)
    other: set[str] = field(default_factory=set)


class CommitReader(_GitHub):
    """Project-bound reads pinned to commits. Charge every page to the worker's budget."""

    def __init__(self, cfg: config.Config, url: str, charge: Callable[[], None]):
        if not cfg.project.get("github"):
            charge()  # project_pr resolves the checkout's origin through gh.
        super().__init__(cfg, url)
        self.pr_prefix = self.url.removesuffix(self.number)
        self.charge = charge

    def get(self, path: str) -> dict:
        self.charge()
        return super().get(path)

    def targets(self, saved: dict) -> dict:
        """Fill missing GitHub fields without replacing known merge evidence."""
        targets = dict(saved)
        if not all(saved.get(k) for k in ("head", "base", "target")):
            pr = self.get(f"pulls/{self.number}")
            if pr["html_url"].casefold() != self.url.casefold() or pr["merged"] is not True:
                raise PRReadError("Could not confirm the recorded merge")
            for key, value in (("head", pr["head"]["sha"]), ("base", pr["merge_commit_sha"]),
                               ("target", pr["base"]["ref"]), ("before", pr["base"]["sha"])):
                if not targets.get(key):
                    targets[key] = value
        if not targets.get("before") or (targets["target"] != targets["branch"] and not targets.get("parent_checked")):
            # A stacked PR can still name its old target. Use the actual parent
            # of its landing, never the tip of that other branch.
            base = commit_sha(targets["base"])
            commit = self.get(f"git/commits/{base}")
            if commit["sha"] != base:
                raise PRReadError(STALE)
            targets["before"] = commit["parents"][0]["sha"]
            targets["parent_checked"] = True
        return targets

    def commit(self, sha: str) -> CommitChecks:
        results = CommitChecks()
        for check, raw in self.checks(commit_sha(sha)):
            # Reruns get new IDs. Keep status contexts distinct from check runs
            # and never let a passing namesake mask a failure or a pending job.
            key = check_key(check["id"].split(":")[0], raw.get("app") or {}, check["name"])
            result = _result(check)
            if result is None:
                results.pending.add(key)
            elif result == "success":
                results.passed.add(key)
            elif result in FAILURES:
                link = check["link"]
                if (len(link) > 2048 or not link.isprintable() or "[redacted]" in link
                        or not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]+)?(?:/[^\s\\<>\"\x60]*)?", link)
                        or link == self.url + "/checks"):
                    link = self.url.split("/pull/")[0] + "/commit/" + sha
                results.failed[key] = {"name": notice_name(check["name"]), "link": link, "conclusion": result}
            else:
                results.other.add(key)
        results.passed.difference_update(results.failed, results.pending, results.other)
        return results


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
    return {"head": head, "failed": sorted(failed), "pending": None in results, "passed": passed,
            "present": bool(checks)}


def recorded_head(query_one: Callable, p: dict) -> str | None:
    """Last positive evidence for this exact PR, even after a force push."""
    row = query_one("""
        SELECT coalesce(json_extract(payload,'$.checked_head'), json_extract(payload,'$.head'))
        FROM events WHERE subject=? AND json_extract(payload,'$.pr_url')=? AND (
            (kind='pr_checks_changed' AND json_extract(payload,'$.present')=1) OR
            (kind='pr_restacked' AND json_extract(payload,'$.checked_head') IS NOT NULL))
        ORDER BY seq DESC LIMIT 1
    """, (p["id"], p["pr_url"]))
    return row[0] if row else None


# A rebase removes the previous head from the PR's commit list. The PR
# timeline still links the head before each force push. Ask only for counts.
_HISTORY = """
query($owner:String!, $repo:String!, $number:Int!, $commits:String, $pushes:String) {
  repository(owner:$owner, name:$repo) {
    pullRequest(number:$number) {
      url headRefOid
      commits(last:50, before:$commits) {
        nodes { commit { ...checks } }
        pageInfo { hasPreviousPage startCursor }
      }
      timelineItems(last:50, before:$pushes, itemTypes:[HEAD_REF_FORCE_PUSHED_EVENT]) {
        nodes { ... on HeadRefForcePushedEvent { beforeCommit { ...checks } } }
        pageInfo { hasPreviousPage startCursor }
      }
    }
  }
}
fragment checks on Commit { oid statusCheckRollup { contexts { totalCount } } }
"""


def earlier_head(stack: Restack, p: dict, pr: dict, *, preview: bool = False) -> str | None:
    """Find a different checked commit when the current rollup is empty."""
    from .dispatch import CommandError
    from .restack import RetryLater

    head = pr["headRefOid"]
    approval = p["landing"] or {}
    if approval.get("pr_url") == pr["url"] and approval.get("checked_head") not in (None, head):
        return approval["checked_head"]
    known = recorded_head(stack.store.query_one, p)
    if known and known != head:
        return known
    host, owner, repo, number = parse_pr_url(pr["url"])
    args = ["gh", "api", "graphql", "--hostname", host, "-f", "query=" + _HISTORY,
            "-f", "owner=" + owner, "-f", "repo=" + repo, "-F", "number=" + number]
    cursors = {}
    while True:
        page = [arg for name, cursor in cursors.items() for arg in ("-f", f"{name}={cursor}")]
        try:
            response = json.loads(stack.cmd(args + page, cwd=stack.project.repo))
            if not isinstance(response, dict) or response.get("errors"):
                raise ValueError
            data = response["data"]["repository"]["pullRequest"]
            if data["url"] != pr["url"]:
                raise ValueError
            if data["headRefOid"] != head:
                # Approval can overlap a verified push. Keep the preview's
                # original lease. Only the worker needs final-head evidence.
                if preview:
                    return None
                raise ValueError
            more = False
            for name, field, key in (("commits", "commits", "commit"), ("pushes", "timelineItems", "beforeCommit")):
                connection = data[field]
                for node in connection["nodes"]:
                    commit = node[key]
                    if commit and commit["oid"] != head and commit["statusCheckRollup"]:
                        if commit["statusCheckRollup"]["contexts"]["totalCount"] > 0:
                            return commit_sha(commit["oid"])
                info = connection["pageInfo"]
                if info["hasPreviousPage"]:
                    cursor = info["startCursor"]
                    if not cursor or cursor == cursors.get(name):
                        raise ValueError
                    cursors[name] = cursor
                    more = True
            if not more:
                return None
        except (CommandError, KeyError, TypeError, ValueError) as exc:
            raise RetryLater("Could not confirm this PR's earlier checks") from exc


@dataclass
class RequiredChecks:
    # Keep the links in memory to disambiguate jobs with the same display name.
    failures: list[tuple[str, str]] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)

    @property
    def failed(self) -> list[str]:
        return sorted(name for name, _ in self.failures)


def required(cfg: config.Config, stack: Restack, pr: dict) -> RequiredChecks:
    """Only GitHub decides which checks are required for this PR."""
    from .dispatch import CommandError
    from .restack import RetryLater

    try:
        data = stack.gh(pr["url"], "checks", "--required", "--json", "name,bucket,state,link")
    except CommandError as exc:
        # gh can exit 8 for pending checks or 1 for failures and still return JSON.
        # Its error text can include that JSON, including arbitrary check names.
        if exc.returncode in (1, 8) and exc.stdout.lstrip().startswith("["):
            data = exc.stdout
        elif not exc.stdout.strip() and ("no required checks reported" in str(exc)
                                         or "no checks reported" in str(exc)):
            return RequiredChecks()
        else:
            raise RetryLater("Could not read required checks") from exc
    secrets = pr_secrets(cfg)
    result = RequiredChecks()
    try:
        rows = json.loads(data)
    except ValueError as exc:
        raise RetryLater("Unreadable required checks") from exc
    if not isinstance(rows, list) or not all(
            isinstance(c, dict) and isinstance(c.get("name"), str) and isinstance(c.get("link") or "", str)
            and isinstance(c.get("state"), str) and isinstance(c.get("bucket"), str) for c in rows):
        raise RetryLater("Incomplete required checks")
    for row in rows:
        name = redact_pr(secrets, row["name"].encode()).decode()
        if row["bucket"] == "fail" or row["state"] == "STARTUP_FAILURE":
            link = redact_pr(secrets, (row.get("link") or "").encode()).decode()
            result.failures.append((name, link))
        elif row["bucket"] == "cancel":
            result.cancelled.append(name)
        elif row["bucket"] == "pending":
            result.pending.append(name)
        elif row["bucket"] not in ("pass", "skipping"):
            raise RetryLater("Unknown required check state")
    result.failures.sort()
    return result


def _required_rows(rows: list, required: RequiredChecks, url: str) -> tuple[list, list[dict]]:
    """Never send a same-named optional job's log, even on an ambiguous match."""
    selected, missing = [], []
    for name, link in required.failures:
        matches = [(c, raw) for c, raw in rows if c["name"] == name and (not link or c["link"] == link)]
        if len(matches) != 1:
            # gh has an authoritative, paged required-only list. An absent
            # or ambiguous log match needn't cause an endless queue/cancel loop.
            missing.append({"name": name, "link": link or url + "/checks",
                            "message": "Could not match the required check to a unique log."})
        elif _result(matches[0][0]) not in FAILURES:
            return [], []
        else:
            selected.extend(matches)
    return selected, missing


def failure_evidence(cfg: config.Config, pr: dict, *, required: RequiredChecks | None = None) -> list[dict]:
    """Refresh latest attempts once, then share the log budget across failed jobs."""
    sha = pr["headRefOid"]
    github = _GitHub(cfg, pr["url"])
    try:
        rows = list(github.checks(sha))
    except PRReadError as exc:
        # Some installations allow the GraphQL PR lookup but restrict the
        # Checks API. Only a complete, fresh rollup can stand in for that list.
        if str(exc) == STALE:
            raise
        if required is not None:
            return [{"name": name, "link": link or pr["url"] + "/checks", "message": str(exc)}
                    for name, link in required.failures]
        checks = pr.get("statusCheckRollup") or []
        if not checks or len(checks) >= 100:
            raise
        if any(_result(c) is None for c in checks):
            return []
        return [{"name": github.clean(c.get("name") or c.get("context") or "Unnamed check"),
                 "link": github.clean(c.get("detailsUrl") or c.get("targetUrl") or pr["url"] + "/checks"),
                 "conclusion": _result(c), "message": str(exc)} for c in checks if _result(c) in FAILURES]
    evidence = []
    if required is not None:
        rows, evidence = _required_rows(rows, required, pr["url"])
    if any(_result(check) is None for check, _ in rows):
        return []
    failures = [(check, raw) for check, raw in rows if _result(check) in FAILURES]
    budget = ARTIFACT_BYTES // max(1, sum(c["actions"] for c, _ in failures))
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
