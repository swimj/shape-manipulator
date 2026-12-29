"""Read project Actions jobs by immutable identifiers, independent of a live PR head."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from urllib.parse import quote

from . import action_logs, config
from .inspection import GitHubHTTPError, PRReadError, gh_output, parse_pr_url, project_repository
from .pr_checks import EXPIRED, FAILURES, RUNNING, ProjectReader, check_key, commit_sha, notice_name
from .read_limits import ARTIFACT_BYTES

MAX_RUNS = 10
MAX_JOBS = 100
MAX_FAILURES = 4
NUMBER = r"[1-9][0-9]{0,18}"
LINK = re.compile(rf"(https://[\w.-]+/[\w.-]+/[\w.-]+)/actions/runs/({NUMBER})"
                  rf"(?:/attempts/({NUMBER}))?(?:/jobs?/({NUMBER}))?/?(?:[?#][^\s\\]*)?", re.ASCII)
MISMATCH = "GitHub did not confirm the project, run, commit and job. No log was read."
OUTSIDE = "This check is outside GitHub Actions. No Actions log is available."


def _number(value: int) -> int:
    if type(value) is not int or not 0 < value < 10**19:
        raise PRReadError("Expected a positive GitHub identifier or attempt number.")
    return value


class Actions(ProjectReader):
    def __init__(self, cfg: config.Config):
        repository = project_repository(cfg)
        super().__init__(cfg, repository)
        self.repo = "/".join(repository[1:]).casefold()
        self.branch = cfg.base_branch
        self.limits: list[str] = []

    def limit(self, reason: str) -> None:
        if reason not in self.limits:
            self.limits.append(reason)

    def label(self, text: str) -> str:
        clean = self.clean(text)
        if len(clean) > 256:
            self.limit("Long names or fields shortened to 256 characters.")
        return clean[:256]

    def run_url(self, run_id: int) -> str:
        return f"{self.url}/actions/runs/{_number(run_id)}"

    def verify_run(self, run: dict, run_id: int, sha: str | None = None) -> None:
        if (_number(run["id"]) != run_id or run["repository"]["full_name"].casefold() != self.repo
                or run["html_url"].casefold() != self.run_url(run_id).casefold()
                or sha is not None and run["head_sha"] != sha):
            raise PRReadError(MISMATCH)
        commit_sha(run["head_sha"])
        _number(run["workflow_id"])
        _number(run["run_attempt"])

    def verify_job(self, run: dict, job: dict, job_id: int, attempt: int | None = None) -> None:
        if job.get("run_attempt") is None:
            raise PRReadError("GitHub omitted the job attempt. Use a run link with an explicit attempt.")
        if (_number(job["id"]) != job_id or job["run_id"] != run["id"] or job["head_sha"] != run["head_sha"]
                or _number(job["run_attempt"]) > run["run_attempt"]
                or attempt is not None and job["run_attempt"] != attempt):
            raise PRReadError(MISMATCH)
        link = job.get("html_url")
        if link:
            path = re.split(r"[?#]", link, maxsplit=1)[0].casefold()
            if path not in (f"{self.run_url(run['id'])}/job/{job_id}".casefold(),
                            f"{self.url}/runs/{run['id']}/jobs/{job_id}".casefold()):
                raise PRReadError(MISMATCH)
        for step in job.get("steps") or []:
            _number(step["number"])

    def base_runs(self, *, sha: str | None = None, workflow: int | None = None) -> list[dict]:
        path = "actions/runs" if workflow is None else f"actions/workflows/{_number(workflow)}/runs"
        query = f"branch={quote(self.branch, safe='')}&per_page={MAX_RUNS}"
        if sha:
            query += f"&head_sha={commit_sha(sha)}"
        response = self.get(f"{path}?{query}")
        runs = []
        for run in response["workflow_runs"][:MAX_RUNS]:
            self.verify_run(run, run["id"], sha)
            if workflow is not None and run["workflow_id"] != workflow:
                raise PRReadError(MISMATCH)
            # A fork PR can have a branch with exactly the base branch's name.
            source = (run.get("head_repository") or {}).get("full_name", "")
            if (run["head_branch"] != self.branch or source.casefold() != self.repo
                    or run["event"].startswith("pull_request")):
                self.limit("Excluded runs without a confirmed project base branch.")
                continue
            runs.append(run)
        if response["total_count"] > min(len(response["workflow_runs"]), MAX_RUNS):
            self.limit(f"Only the {MAX_RUNS} most recent runs were requested.")
        return runs

    def jobs(self, run: dict, attempt: int | None) -> list[dict]:
        prefix = f"actions/runs/{run['id']}"
        if attempt is not None:
            if attempt > run["run_attempt"]:
                raise PRReadError("That attempt has not occurred. Check the run's latest_attempt.")
            path = f"{prefix}/attempts/{attempt}/jobs?per_page={MAX_JOBS}"
        else:
            # 'latest' hides the exact jobs that failed before a successful retry.
            path = f"{prefix}/jobs?filter=all&per_page={MAX_JOBS}"
        response = self.get(path)
        jobs = response["jobs"][:MAX_JOBS]
        if len(jobs) < response["total_count"]:
            self.limit(f"Only the first {MAX_JOBS} jobs per run were requested. Select an attempt or job link.")
        for job in jobs:
            # The attempt-specific endpoint pins the attempt even on servers
            # that omit run_attempt in their job rows. Never copy the latest
            # run attempt onto an old job from filter=all or a job link.
            if attempt is not None and job.get("run_attempt") is None:
                job["run_attempt"] = attempt
            self.verify_job(run, job, job["id"], attempt)
        return jobs

    def identity(self, job: dict) -> dict:
        return {"head_sha": job["head_sha"], "run_id": job["run_id"], "attempt": job["run_attempt"],
                "job_id": job["id"], "link": f"{self.run_url(job['run_id'])}/job/{job['id']}"}

    def describe(self, job: dict) -> dict:
        row = {**self.identity(job), "name": self.label(job["name"]), "status": self.label(job["status"]),
               "conclusion": self.label(job["conclusion"]) if job["conclusion"] else None,
               "time": self.label(job.get("started_at") or job["created_at"]),
               "failed_steps": self.failed_steps(job.get("steps") or [])}
        if len(row["failed_steps"]) > 16:
            self.limit("Showing the first 16 failed steps per job.")
            del row["failed_steps"][16:]
        for step in row["failed_steps"]:
            step["name"] = self.label(step["name"])
        if job["status"] != "completed":
            row["message"] = RUNNING
        return row

    def summarize(self, jobs: list[dict], *, history: bool = False) -> list[dict]:
        if len(jobs) > MAX_JOBS:
            self.limit(f"Showing {MAX_JOBS} jobs. Select a run or job link for details.")
        jobs = jobs[:MAX_JOBS]
        rows = [self.describe(job) for job in jobs]
        if history:
            counts = Counter((row["run_id"], row["attempt"]) for row in rows)
            for row in rows:
                if counts[row["run_id"], row["attempt"]] > 1:
                    row["same_name_in_attempt"] = True
            return rows
        failures = [(job, row) for job, row in zip(jobs, rows)
                    if job["status"] == "completed" and job["conclusion"] in FAILURES]
        if len(failures) > MAX_FAILURES:
            self.limit("More failures available. Pass a job link for its excerpt.")
        budget = ARTIFACT_BYTES // max(1, min(len(failures), MAX_FAILURES))
        for job, row in failures[:MAX_FAILURES]:
            try:
                # At most one step request and one job fallback per failure.
                row.update(self.job_failure(job, row["failed_steps"], budget, max_steps=1))
            except PRReadError as exc:
                row["message"] = str(exc)
            if row.get("message"):
                self.limit("Some logs were unavailable.")
        return rows

    def details(self, runs: list[dict], attempt: int | None, selected: dict | None) -> dict:
        info = []
        jobs = []
        for run in runs:
            info.append({"run_id": run["id"], "workflow_id": run["workflow_id"], "workflow": self.label(run["name"] or ""),
                         "branch": self.label(run["head_branch"] or ""), "head_sha": run["head_sha"],
                         "link": self.run_url(run["id"]), "latest_attempt": run["run_attempt"],
                         "latest_status": self.label(run["status"]),
                         "latest_conclusion": self.label(run["conclusion"]) if run["conclusion"] else None})
            jobs.extend([selected] if selected else self.jobs(run, attempt))
        result = {"runs": info, "jobs": self.summarize(jobs)}
        if not jobs:
            result["message"] = "GitHub reported no jobs for these runs."
        return result

    def history(self, source: dict, selected: dict) -> dict:
        workflow = source["workflow_id"]
        runs = self.base_runs(workflow=workflow)
        matches = []
        times = []
        for run in runs:
            try:
                jobs = self.jobs(run, None)
            except GitHubHTTPError as exc:
                self.limit(f"Stopped before run {run['id']}. {exc}")
                break
            times.append(self.label(run["created_at"]))
            matches.extend(job for job in jobs if job["name"] == selected["name"])
        return {"branch": self.label(self.branch), "workflow_id": workflow, "name": self.label(selected["name"]),
                "source": self.identity(selected), "runs_inspected": len(times), "run_limit": MAX_RUNS,
                "oldest_run": min(times, default=None), "newest_run": max(times, default=None),
                "history": self.summarize(matches, history=True)}

    def log_page(self, job: dict, search: str | None, after: int | str) -> dict:
        result = self.identity(job)
        if job["status"] != "completed":
            return {**result, "message": RUNNING}
        try:
            with gh_output([*self.api, self.root + f"actions/jobs/{job['id']}/logs"], include_status=True) as raw:
                return {**result, **action_logs.page(raw, self.secrets, job["id"], search, after)}
        except GitHubHTTPError as exc:
            if exc.status not in (404, 410):
                raise
            return {**result, "message": EXPIRED}

    def commit_view(self, sha: str) -> dict:
        tip = self.tip(self.branch)
        if tip != sha and not self.later(sha, tip):
            raise PRReadError("That commit is not on the project's base branch.")
        runs = self.base_runs(sha=sha)
        if runs:
            return self.details(runs, None, None)
        return {"head_sha": sha, "runs": [], "jobs": [],
                "message": "No GitHub Actions runs found on the base branch for this commit."}

    def commit_notice(self, notice: dict) -> tuple[dict, dict] | None:
        """A notice can have just a safe commit link. Never infer its provider from a name."""
        sha = commit_sha(notice["sha"])
        response = self.get(f"commits/{sha}/check-runs?filter=all&per_page=100")
        checks = set()
        for check in response["check_runs"]:
            app = check.get("app") or {}
            if (check["head_sha"] == sha and app.get("slug") == "github-actions"
                    and check_key("check", app, self.clean(check["name"])) == notice["key"]
                    and check["conclusion"] == notice["conclusion"]):
                checks.add(check["url"])
        if response["total_count"] > len(response["check_runs"]):
            raise PRReadError("Incomplete check list. Pass the job link or base sha to inspect candidate jobs.")
        if not checks:
            return None
        matches = [(run, job) for run in self.base_runs(sha=sha) for job in self.jobs(run, None)
                   if job["check_run_url"] in checks]
        if len(matches) != 1 or self.limits:
            raise PRReadError("No unique Actions job for this notice. Use its base sha to compare jobs.")
        return matches[0]

    def resolve(self, url: str | None, notice: dict | None, attempt: int | None, *,
                require_job: bool) -> tuple[dict, dict | None, int | None] | None:
        sha = None
        if notice is not None:
            host, owner, repo, _ = parse_pr_url(notice["pr_url"])
            if f"https://{host}/{owner}/{repo}".casefold() != self.url.casefold():
                raise PRReadError("The notice is outside the project repository.")
            sha = commit_sha(notice["sha"])
            url = notice["link"]
            if url.casefold() == f"{self.url}/commit/{sha}".casefold():
                pair = self.commit_notice(notice)
                return (*pair, attempt) if pair else None
        match = LINK.fullmatch(url) if isinstance(url, str) and len(url) <= 2048 else None
        if not match:
            if notice is not None:
                return None
            raise PRReadError("Expected a project GitHub Actions run or job link.")
        if match[1].casefold() != self.url.casefold():
            raise PRReadError("This Actions link is outside the project repository.")
        if not match[4] and notice is None and require_job:
            raise PRReadError("Pass a job link for history, log or search.")
        run_id = int(match[2])
        if match[3]:
            if attempt is not None and attempt != int(match[3]):
                raise PRReadError("The attempt differs from the link.")
            attempt = int(match[3])
        run = self.get(f"actions/runs/{run_id}")
        self.verify_run(run, run_id, sha)
        selected = None
        if match[4]:
            job_id = int(match[4])
            selected = self.get(f"actions/jobs/{job_id}")
            self.verify_job(run, selected, job_id, attempt)
        elif notice is not None:
            matches = [job for job in self.jobs(run, attempt)
                       if notice_name(self.clean(job["name"])) == notice["name"]
                       and job["conclusion"] == notice["conclusion"]]
            if len(matches) != 1 or self.limits:
                raise PRReadError("No unique job for this notice. Use its run link to compare attempts.")
            selected, = matches
        return run, selected, attempt


def read(home: Path, *, url: str | None, sha: str | None, notice: dict | None, attempt: int | None,
         history: bool, log: bool, search: str | None, after: int | str) -> dict:
    if attempt is not None:
        _number(attempt)
    if search is not None and (not isinstance(search, str) or not 1 <= len(search.encode()) <= 256):
        raise PRReadError("Supply 1 to 256 UTF-8 bytes of literal search text.")
    if history and (log or search is not None or attempt is not None):
        raise PRReadError("History covers all attempts. Request a log or attempt separately.")
    single_job = history or log or search is not None
    reader = Actions(config.load(home / "config.toml"))
    if sha is not None:
        if single_job or attempt is not None:
            raise PRReadError("Select a returned run or job link first.")
        result = reader.commit_view(commit_sha(sha))
    else:
        target = reader.resolve(url, notice, attempt, require_job=single_job)
        if not target:
            return {"head_sha": notice["sha"], "message": OUTSIDE}
        run, job, attempt = target
        if notice is not None and (notice_name(reader.clean(job["name"])) != notice["name"]
                                  or job["conclusion"] != notice["conclusion"]
                                  or attempt is not None and attempt != job["run_attempt"]):
            raise PRReadError(MISMATCH)
        if history:
            result = reader.history(run, job)
        elif log or search is not None:
            return reader.log_page(job, search, after)
        else:
            result = reader.details([run], attempt, job)
    return {**result, "partial": bool(reader.limits), "limits": reader.limits}
