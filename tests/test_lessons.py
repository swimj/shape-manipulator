import pytest

from shape_manipulator import cli, config
from shape_manipulator.core import Caller, HandleError

CHIEF = Caller.for_role("chief")


@pytest.fixture
def trial(tmp_path, monkeypatch):
    monkeypatch.setenv("SM_HOME", str(tmp_path))
    config.init(tmp_path / "config.toml", project_name="app")
    core = cli._core(config.load())
    item = core.intake_add(CHIEF, "Package build")["id"]
    packet = core.packet_propose(Caller.for_role("shaper"), "Release", "M", "Package it.", [item], "Need a zip")["id"]
    lesson = core.intervention_log(CHIEF, packet, "Redid packaging", "Release gates were missing")["id"]
    return core, lesson


@pytest.mark.parametrize("changes", [
    {"what_happened": "Rebuilt the release zip"},
    {"why_premature": "Signing requirements were still open"},
    {"what_happened": "Rebuilt the release zip", "why_premature": "Signing requirements were still open"},
])
def test_lesson_edit_updates_readers_and_replays(trial, changes):
    core, lesson = trial
    original, = core.store.events(kinds=["premature_delegation"])
    initial, = core.lesson_list(CHIEF)
    expected = {**initial, **changes}
    result = core.lesson_edit(CHIEF, lesson, **changes)
    edit, = core.store.events(after=lesson)
    assert result == {"id": lesson, "state": "active", "seq": edit.seq}
    assert (edit.kind, edit.ledger, edit.actor, edit.subject) == (
        "lesson_edited", "intervention", "human:chief", original.subject)
    assert edit.payload == {"lesson_id": lesson, **changes}
    assert core.store.events(kinds=["premature_delegation"]) == [original]
    assert core.lesson_edit(CHIEF, lesson, **changes)["seq"] is None
    assert core.store.max_seq() == edit.seq

    assert core.lesson_list(CHIEF) == [expected]
    assert core.store.verify() == []
    core.store.rebuild_index()
    assert core.lesson_list(CHIEF) == core.status(CHIEF)["active_lessons"] == [expected]
    shaper = core.shaper_context(Caller.for_role("shaper"))
    assert shaper["active_lessons"] == [expected]
    assert shaper["new_events"][-1]["payload"] == {"lesson_id": lesson}


def test_invalid_lesson_edits_leave_the_log_alone(trial):
    core, lesson = trial
    with pytest.raises(HandleError, match="no lesson with id"):
        core.lesson_edit(CHIEF, lesson + 1, what_happened="Rebuilt the zip")
    with pytest.raises(HandleError, match="supply what_happened or why_premature"):
        core.lesson_edit(CHIEF, lesson)
    with pytest.raises(HandleError, match="what_happened must be a non-empty string"):
        core.lesson_edit(CHIEF, lesson, what_happened="  ")
    with pytest.raises(HandleError, match="why_premature must be a non-empty string"):
        core.lesson_edit(CHIEF, lesson, what_happened="Rebuilt the zip", why_premature="")
    assert core.store.max_seq() == lesson
