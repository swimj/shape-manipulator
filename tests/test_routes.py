import json

import pytest

from shape_manipulator import cli, config
from shape_manipulator.store import Store


@pytest.fixture
def store():
    cfg, _ = config.init(config.root() / "demo/config.toml", project_name="demo")
    db = Store(cfg.db_path)
    yield db
    db.close()


def test_compare_routes_by_first_start_with_lifetime_rework(store, capsys):
    def event(kind, packet, day="02", **payload):
        return store.append(kind, subject=packet, actor="test", ts=f"2026-12-{day}T00:00:00Z", payload=payload)

    choice = {"model": "lighter", "reasoning_effort": "low"}
    event("packet_proposed", "a", title="Pin the token", handle="1234", size="S", implementer=choice)
    event("run_started", "a", **choice)
    event("run_recorded", "a", run_id="initial", role="implementer", input_tokens=11, cache_read_tokens=8, output_tokens=4)
    event("run_blocked", "a")
    event("run_resumed", "a")
    event("run_started", "a", day="03", resumed=True, **choice)
    event("run_recorded", "a", run_id="reply", role="implementer", input_tokens=6, output_tokens=2)
    event("run_steer_requested", "a")
    event("run_steer_sending", "a")
    event("run_steer_result", "a")
    event("pr_feedback_requested", "a")
    event("pr_feedback_progress", "a")
    event("pr_feedback_delivered", "a", turn_id="t1")
    event("run_recorded", "a", run_id="feedback", role="implementer", input_tokens=3, output_tokens=1)
    event("pr_feedback_finished", "a")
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
    event("packet_proposed", "attached", execution="attached")
    event("run_started", "attached")
    event("packet_proposed", "unstarted")

    command = ["-i", "demo", "routes", "--since", "2026-12-02"]
    version = store.query_one("PRAGMA data_version")[0]
    assert cli.main([*command, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    packets = {p["id"]: p for p in report["handoffs"]}
    assert set(packets) == {"a", "b", "fallback", "partial", "unknown"}
    assert packets["a"] == {"id": "a", "handle": "1234", "title": "Pin the token", "size": "S", "state": "merged",
                            "started_at": "2026-12-02T00:00:00Z", **choice, "requested": choice, "route": "lighter/low",
                            "input_tokens": 20, "output_tokens": 7, "cache_tokens": 8,
                            "blocked_stops": 1, "pr_feedback_turns": 1, "steers": 1}
    assert packets["b"]["route"] == packets["fallback"]["route"] == "default"
    assert packets["fallback"]["requested"] == choice and packets["fallback"]["model"] == "stronger"
    assert packets["unknown"]["route"] == "unverified" and packets["unknown"]["input_tokens"] is None
    totals = {g["route"]: g for g in report["totals"]}
    assert totals["lighter/low"] == {"route": "lighter/low", "handoffs": 2, "outcomes": {"merged": 1, "running": 1},
                                     "input_tokens": 21, "output_tokens": 9, "cache_tokens": 8,
                                     "blocked_stops": 1, "pr_feedback_turns": 1, "steers": 1}
    assert totals["default"] == {"route": "default", "handoffs": 2, "outcomes": {"abandoned": 1, "failed": 1},
                                 "input_tokens": 71, "output_tokens": 9, "cache_tokens": 7,
                                 "blocked_stops": 0, "pr_feedback_turns": 0, "steers": 0}
    assert cli.main(command) == 0
    output = capsys.readouterr().out
    assert "Pin the token" in output and "lighter/low" in output and "Totals by route" in output
    assert store.query_one("PRAGMA data_version")[0] == version


def test_empty_routes(store, capsys):
    assert cli.main(["routes", "--since", "2026-12-01", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"since": "2026-12-01", "handoffs": [], "totals": []}
    assert cli.main(["routes"]) == 0
    assert "No hand-offs" in capsys.readouterr().out
