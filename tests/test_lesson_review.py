"""Lesson decisions on a throwaway instance, including the gh process boundary."""
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from shape_manipulator import cli, config
from shape_manipulator.core import Caller, Core, HandleError
from shape_manipulator.store import Store

CHIEF = Caller.for_role("chief")
REVIEWER = Caller.for_role("reviewer", "run_review")


@pytest.fixture
def trial(tmp_path, monkeypatch):
    monkeypatch.setenv("SM_HOME", str(tmp_path))
    config.init(tmp_path / "config.toml", project_name="app")
    with config.edit_config(tmp_path / "config.toml") as doc:
        doc["policy"]["lesson_issue_repo"] = "example/upstream"
        doc["project"]["github"] = "example/app"
    core = cli._core(config.load())
    item = core.intake_add(CHIEF, "Package build")["id"]
    packet = core.packet_propose(Caller.for_role("shaper"), "Release", "M", "Package it.", [item], "Need a zip")["id"]
    lesson = core.intervention_log(CHIEF, packet, "Redid packaging", "Release gates were missing")["id"]
    return core, lesson


def test_decline_clears_specific_draft_and_reviewer_can_propose_drop(trial):
    core, lesson = trial
    def propose():
        return core.lesson_propose(REVIEWER, lesson, "drop", "The pipeline was retired.", "Packaging is gone.")["proposal_id"]

    first = propose()
    core.lesson_decide(CHIEF, first, "decline", "Wait for a release")
    assert core.status(CHIEF)["lesson_proposals"] == []
    context, = core.review_context(REVIEWER)["lessons"]
    decline, = context["declines"]
    assert decline["decision_note"] == "Wait for a release" and decline["draft"] == "Packaging is gone."
    next_id = propose()
    with pytest.raises(HandleError, match="declined"):
        core.lesson_decide(CHIEF, first, "approve")
    assert core.lesson_proposal_list(CHIEF)[0]["proposal_id"] == next_id
    result = core.lesson_decide(CHIEF, next_id, "approve")
    assert result["state"] == "dropped" and core.lesson_list(CHIEF, "dropped")[0]["note"] == "Packaging is gone."
    assert cli.main(["rebuild-index"]) == 0 and cli.main(["verify"]) == 0
    assert core.review_context(REVIEWER)["lessons"] == []


def test_concurrent_reviewers_can_record_only_one_proposal(trial):
    core, lesson = trial
    def submit(_):
        other = Core(Store(core.store.path))
        try:
            other.lesson_propose(REVIEWER, lesson, "drop", "Reason", "Retired")
            return True
        except HandleError:
            return False
        finally:
            other.store.close()
    with ThreadPoolExecutor(max_workers=2) as threads:
        assert sum(threads.map(submit, range(2))) == 1
    assert len(core.store.events(kinds=["lesson_proposed"])) == 1


@pytest.mark.parametrize("first_attempt", ["success", "offline", "lost_response"])
def test_issue_requires_committed_approval_and_recovers_on_retry(trial, tmp_path, monkeypatch, first_attempt):
    core, lesson = trial
    proposal = core.lesson_propose(REVIEWER, lesson, "integrate-into-sm", "All shapers need this check.",
                                   "Check whether this job belongs in the workflow.\n\nUpdate prompts/shaper.md.",
                                   "Check the job context")["proposal_id"]
    assert core.lesson_proposal_list(CHIEF)[0]["issue_repo"] == "example/upstream"
    gh = tmp_path / "gh"
    gh.write_text(f"#!{sys.executable}\n" + """
import json, os, sqlite3, sys
from pathlib import Path
root = Path(os.environ["SM_HOME"])
db = sqlite3.connect(root / "state.db")
row, = db.execute("SELECT payload FROM events WHERE kind = 'lesson_proposal_decided'").fetchone()
approval = json.loads(row)
assert approval["decision"] == "approve" and approval["issue_repo"] == "example/upstream"
args = sys.argv[1:]
body = sys.stdin.read()
with (root / "calls").open("a") as stream:
    print(json.dumps([args, body]), file=stream)
url = "https://github.com/example/upstream/issues/52"
if args[0] == "api":
    assert "repos/example/upstream/issues?state=all&per_page=100" in args
    if (root / "remote").exists():
        assert (root / "remote").read_text().splitlines()[-1] in args[-1]
        print(url)
else:
    assert args == ["issue", "create", "--repo", "example/upstream", "--title", "Check the job context", "--body-file", "-"]
    if os.environ["ATTEMPT"] == "offline":
        sys.exit("offline")
    assert not (root / "remote").exists()
    (root / "remote").write_text(body)
    if os.environ["ATTEMPT"] == "lost_response":
        sys.exit("connection lost after send")
    print(url)
""")
    gh.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("ATTEMPT", first_attempt)
    if first_attempt != "success":
        with pytest.raises(HandleError, match="Issue filing failed"):
            core.lesson_decide(CHIEF, proposal, "approve")
        assert core.lesson_list(CHIEF)[0]["id"] == lesson
        actionable, = core.status(CHIEF)["lesson_proposals"]
        assert actionable["state"] == "approved" and actionable["error"]
        assert core.review_context(REVIEWER)["lessons"] == []
        with pytest.raises(HandleError, match="awaiting"):
            core.lesson_close(CHIEF, lesson, "dropped", "Skip filing")
        assert cli.main(["verify"]) == 0
        core = cli._core(config.load())  # Retry from a fresh service, even if config changed.
        core.policy["lesson_issue_repo"] = "elsewhere/other"
    monkeypatch.setenv("ATTEMPT", "success")
    core.lesson_decide(CHIEF, proposal, "approve")
    core.lesson_decide(CHIEF, proposal, "approve")
    calls = [json.loads(line) for line in (tmp_path / "calls").read_text().splitlines()]
    operations = [args[0] for args, _ in calls]
    assert operations == {"success": ["issue"], "offline": ["issue", "api", "issue"],
                          "lost_response": ["issue", "api"]}[first_attempt]
    assert "Update prompts/shaper.md." in calls[0][1]
    assert len(core.store.events(kinds=["lesson_proposal_decided"])) == 1
    closed, = core.lesson_list(CHIEF, "integrated")
    assert closed["note"] == "https://github.com/example/upstream/issues/52"
    assert core.lesson_proposal_list(CHIEF) == []
    assert cli.main(["rebuild-index"]) == 0 and cli.main(["verify"]) == 0
