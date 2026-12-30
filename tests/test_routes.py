import json
from collections import Counter

import pytest

from shape_manipulator import cli, config
from shape_manipulator.store import Store


@pytest.fixture
def store():
    cfg, _ = config.init(config.root() / "demo/config.toml", project_name="demo")
    db = Store(cfg.db_path)
    yield db
    db.close()


def test_route_labels_split_by_kickoff_name_and_settings(store, capsys):
    def kickoff(packet, route, model, effort, *, applied=None):
        settings = {"model": model, "reasoning_effort": effort}
        store.append("packet_proposed", subject=packet, actor="test", payload={"route": route})
        store.append("run_started", subject=packet, actor="test", payload={
            **settings, "applied_route": applied or route,
            "requested_implementer": settings if route != "default" else {},
        })

    kickoff("old", "default", "gpt-6.2-astra", "xhigh")
    kickoff("new", "default", "gpt-6.3-astra", "high")
    kickoff("hard", "complex", "gpt-6.3-astra", "max")
    kickoff("small", "light", "gpt-6.2-sol", "high")
    kickoff("same", "pinned", "gpt-6.3-astra", "high")
    kickoff("fallback", "light", "gpt-6.3-astra", "high", applied="default")
    kickoff("missing", "default", "gpt-6.3-astra", None)
    expected = {
        "old": "default · gpt-6.2-astra/xhigh",
        "new": "default · gpt-6.3-astra/high",
        "hard": "complex · gpt-6.3-astra/max",
        "small": "light · gpt-6.2-sol/high",
        "same": "pinned · gpt-6.3-astra/high",
        "fallback": "default · gpt-6.3-astra/high",
        "missing": "unverified",
    }
    assert cli.main(["efforts", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert {p["id"]: p["settings"] for p in report["handoffs"]} == expected
    assert {g["settings"]: g["handoffs"] for g in report["totals"]} == Counter(expected.values())

    assert cli.main(["efforts"]) == 0
    packets, totals = capsys.readouterr().out.split("Totals by settings")
    for label, count in Counter(expected.values()).items():
        assert packets.count(label) == count and totals.count(label) == 1


def test_compare_routes_by_first_start_with_lifetime_rework(store, capsys):
    def event(kind, packet, day="02", **payload):
        return store.append(kind, subject=packet, actor="test", ts=f"2026-12-{day}T00:00:00Z", payload=payload)

    choice = {"model": "lighter", "reasoning_effort": "low"}
    event("packet_proposed", "a", title="Pin the token", handle="1234", size="S", implementer=choice)
    event("run_started", "a", **choice)
    event("run_recorded", "a", run_id="initial", role="implementer", input_tokens=11, cache_read_tokens=8, output_tokens=4)
    event("run_blocked", "a")
    event("run_resumed", "a")
    event("run_started", "a", day="03", resumed=True, model="other", reasoning_effort="high")
    event("run_recorded", "a", run_id="reply", role="implementer", input_tokens=6, output_tokens=2)
    event("run_steer_requested", "a")
    event("run_steer_sending", "a")
    event("run_steer_result", "a")
    event("pr_feedback_requested", "a")
    event("pr_feedback_progress", "a")
    event("pr_feedback_delivered", "a", turn_id="t1")
    event("run_recorded", "a", run_id="feedback", role="implementer", input_tokens=3, output_tokens=1)
    event("pr_feedback_finished", "a")
    question = event("pr_feedback_requested", "a", message="Why?")
    event("pr_feedback_delivered", "a", request_seq=question.seq, turn_id="t2")
    event("run_recorded", "a", run_id="answer", role="implementer", input_tokens=4, output_tokens=3)
    event("pr_feedback_finished", "a", request_seq=question.seq, outcome="answered", reply="For consistency.")
    event("pr_check_fix_delivered", "a", request_seq=999, turn_id="t3")
    event("packet_merged", "a")
    event("run_recorded", "a", role="completion", input_tokens=999)

    event("packet_proposed", "b", title="Async refresh", size="M")
    event("run_started", "b", model="stronger", reasoning_effort="xhigh")
    event("run_recorded", "b", role="implementer", input_tokens=71, output_tokens=9, cache_read_tokens=7)
    event("run_failed", "b")
    # The catalog changed at dispatch. The recorded kickoff used the instance settings.
    event("packet_proposed", "fallback", implementer=choice)
    event("run_started", "fallback", model="stronger", reasoning_effort="xhigh")
    event("pr_feedback_requested", "fallback")  # has not reached a turn
    event("packet_abandoned", "fallback")
    event("packet_proposed", "partial", implementer={"reasoning_effort": "low"})
    event("run_started", "partial", **choice)
    event("run_recorded", "partial", role="implementer", input_tokens=1, output_tokens=2, cache_read_tokens=0)
    event("packet_proposed", "unknown", implementer=choice)
    event("run_failed", "unknown")  # failure before the thread opened
    event("packet_proposed", "old", day="01")
    event("run_started", "old", day="01")
    event("run_started", "old", resumed=True)
    event("packet_proposed", "attached", execution="attached", route="light")
    event("run_started", "attached", applied_route="light", requested_implementer=choice, **choice)
    event("packet_proposed", "unstarted")

    command = ["-i", "demo", "efforts", "--since", "2026-12-02"]
    version = store.query_one("PRAGMA data_version")[0]
    assert cli.main([*command, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    packets = {p["id"]: p for p in report["handoffs"]}
    assert set(packets) == {"a", "b", "fallback", "partial", "unknown"}
    pinned = "pinned · lighter/low"
    default = "default · stronger/xhigh"
    assert packets["a"] == {"id": "a", "handle": "1234", "title": "Pin the token", "size": "S", "state": "merged",
                            "started_at": "2026-12-02T00:00:00Z", **choice, "requested": choice, "settings": pinned,
                            "input_tokens": 24, "output_tokens": 10, "cache_tokens": 8,
                            "blocked_stops": 1, "pr_feedback_turns": 1, "check_fix_turns": 1, "steers": 1}
    assert packets["b"]["settings"] == packets["fallback"]["settings"] == default
    assert packets["fallback"]["requested"] == choice and packets["fallback"]["model"] == "stronger"
    assert packets["unknown"]["settings"] == "unverified" and packets["unknown"]["input_tokens"] is None
    totals = {g["settings"]: g for g in report["totals"]}
    assert totals[pinned] == {"settings": pinned, "handoffs": 2, "outcomes": {"merged": 1, "running": 1},
                              "input_tokens": 25, "output_tokens": 12, "cache_tokens": 8,
                              "blocked_stops": 1, "pr_feedback_turns": 1, "check_fix_turns": 1, "steers": 1}
    assert totals[default] == {"settings": default, "handoffs": 2, "outcomes": {"abandoned": 1, "failed": 1},
                               "input_tokens": 71, "output_tokens": 9, "cache_tokens": 7,
                               "blocked_stops": 0, "pr_feedback_turns": 0, "check_fix_turns": 0, "steers": 0}
    assert cli.main(command) == 0
    output = capsys.readouterr().out
    assert "Pin the token" in output and pinned in output and "Totals by settings" in output
    assert store.query_one("PRAGMA data_version")[0] == version


def test_empty_routes(store, capsys):
    assert cli.main(["efforts", "--since", "2026-12-01", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"since": "2026-12-01", "handoffs": [], "totals": []}
    assert cli.main(["efforts"]) == 0
    assert "No hand-offs" in capsys.readouterr().out
