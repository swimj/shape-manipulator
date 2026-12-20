import asyncio
import json
import shlex
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from claude_agent_sdk import AssistantMessage, RateLimitEvent, RateLimitInfo, SystemMessage, TextBlock

from shape_manipulator import chief_host, chief_limits, cli, config
from shape_manipulator.store import Store


def test_terminal_command_is_scoped_quiet_and_atomic(tmp_path, monkeypatch):
    home = tmp_path / "private instance"
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg, _ = config.init(home / "config.toml", project_name="trial")
    settings = cli.chief_launch_config(cfg, home, False).settings
    assert "statusLine" not in cli.chief_launch_config(cfg, home, False, hosted=True).settings
    assert {"SessionStart", "PreToolUse", "PostToolUse", "UserPromptSubmit"} <= settings["hooks"].keys()
    cmd = shlex.split(settings["statusLine"]["command"])

    def refresh(data):
        result = subprocess.run(cmd, input=data, capture_output=True, timeout=2, check=True)
        assert not result.stdout and not result.stderr

    def sample(percent, reset=2000000000, agent="chief"):
        return json.dumps({
            "agent": {"name": agent}, "transcript_path": "SECRET", "session_name": "SECRET",
            "rate_limits": {
                "five_hour": {"used_percentage": percent, "resets_at": reset, "extra": "SECRET"},
                "seven_day": {"used_percentage": 3.5, "resets_at": 2000000100},
                "spend_limit": {"used_usd": 111}, "unknown": "SECRET",
            },
        }).encode()

    with closing(Store(cfg.db_path)) as store:
        for data in (b"bad", b"[]", b"{}", b'{"rate_limits":[]}', b" " * 65536 + sample(20),
                     sample(20, agent="investigator")):
            refresh(data)
        with store.transaction():
            refresh(sample(90))  # A busy writer cannot stall the chief.
        assert not store.events()
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(refresh, [sample(75)] * 8))
        for percent in (75, 79.99, 80, 96, 100, 100):
            refresh(sample(percent))
        refresh(sample(100, 2000000001))
        events = store.events()
        assert all(e.kind == chief_limits.EVENT and e.subject == "terminal" for e in events)
        assert [e.payload["windows"]["five_hour"]["used_percentage"] for e in events] == [75, 80, 100, 100]
        assert events[0].payload == {"windows": {
            "five_hour": {"used_percentage": 75, "resets_at": 2000000000},
            "seven_day": {"used_percentage": 3.5, "resets_at": 2000000100}}}
        assert "SECRET" not in str(events)
        assert store.rebuild_index() == 4 and store.verify() == []
        refresh(sample(100, 2000000001))
        assert store.events() == events


def test_sdk_changes_and_silence(tmp_path):
    path = tmp_path / "state.db"
    at = datetime(2026, 12, 10, tzinfo=UTC)

    def send(seconds, **fields):
        reading = chief_limits.hosted(RateLimitInfo("allowed_warning", **fields))
        chief_limits.record(path, "hosted", reading, at + timedelta(seconds=seconds))

    with closing(Store(path)) as store:
        send(0, utilization=.85)
        send(1, utilization=.95)
        send(2, utilization=.95, overage_status="allowed")
        send(3, utilization=.95, overage_status="allowed", raw={"isUsingOverage": False})
        send(3602, utilization=.95, overage_status="allowed", raw={"isUsingOverage": False})
        send(3603, utilization=.95, overage_status="allowed", raw={"isUsingOverage": False})
        send(2, utilization=.2)  # Late concurrent write.
        assert len(store.events()) == 4
        assert store.events()[0].payload["used_percentage"] == 85
        assert store.events()[1].payload["overage_status"] == "allowed"
        assert store.events()[2].payload["is_using_overage"] is False


def test_bad_limit_values_are_not_copied_or_counted_as_below():
    reading = chief_limits.hosted(RateLimitInfo(
        "SECRET", resets_at=10**50, rate_limit_type=["SECRET"], utilization=True,
        overage_status={"SECRET": 1}, overage_resets_at=-1,
        raw={"isUsingOverage": "SECRET", "unifiedWindows": {"seven_day": {}, "five_hour": "SECRET"}}))
    assert reading == dict(status="unknown", rate_limit_type="unknown", overage_status="unknown", windows={})
    assert chief_limits.classify(reading) == ("unknown", None)
    for bad in (None, False, "100", -1, 101, float("inf"), float("nan")):
        partial = chief_limits.terminal({"rate_limits": {
            "five_hour": {"used_percentage": bad}, "seven_day": {"used_percentage": 45}}})
        assert partial == {"windows": {"seven_day": {"used_percentage": 45}}}
        assert chief_limits.classify(partial) == ("unknown", None)


@pytest.mark.parametrize("info, state, near", [
    (RateLimitInfo("allowed", overage_status="rejected"), "not_at_limit", False),
    (RateLimitInfo("allowed_warning", overage_status="allowed"), "not_at_limit", True),
    (RateLimitInfo("allowed", raw={"isUsingOverage": True}), "at_limit", False),
    (RateLimitInfo("rejected", overage_status="allowed"), "at_limit", False),
    (RateLimitInfo("allowed", rate_limit_type="overage"), "unknown", None),
    (RateLimitInfo("allowed", raw={"unifiedWindows": {"five_hour": {"status": "unfamiliar"}}}), "unknown", None),
])
def test_overage_availability_is_distinct_from_usage(info, state, near):
    reading = chief_limits.hosted(info)
    assert chief_limits.classify(reading) == (state, near)
    assert reading.get("is_using_overage") is info.raw.get("isUsingOverage")


def test_host_never_waits_for_or_relays_recorder_failure(tmp_path, monkeypatch):
    blocked, release = threading.Event(), threading.Event()
    seen = []

    def fail(*args):
        blocked.set()
        release.wait(3)
        raise RuntimeError("private")

    class Client:
        async def receive_messages(self):
            yield SystemMessage("init", {"apiKeySource": "none", "session_id": "s"})
            yield RateLimitEvent(None, "malformed", "s")
            yield RateLimitEvent(RateLimitInfo("allowed"), "id", "s")
            yield AssistantMessage(content=[TextBlock("still here.")], model="opus")

    async def check():
        chat = chief_host.Conversation([], lambda kind, **fields: seen.append((kind, fields)))
        with ThreadPoolExecutor(max_workers=1) as writer:
            try:
                with pytest.raises(chief_host.HostError, match="disconnected"):
                    await asyncio.wait_for(chat.receive(Client(), "s", tmp_path / "state.db", writer), 1)
                assert blocked.wait(1)
                assert seen == [("init", {"apiKeySource": "none"}), ("text", {"text": "still here."})]
            finally:
                release.set()

    monkeypatch.setattr(chief_limits, "record", fail)
    asyncio.run(check())
