"""Chief MCP budgets must preserve a path to every row and every character."""

import json

import pytest

from shape_manipulator import command_log, config
from shape_manipulator.chief_pages import ChiefPages, LISTS, PAGED_READS, size
from shape_manipulator.core import Caller, Core, HandleError, receive_handin
from shape_manipulator.mcp_server import registered_tools
from shape_manipulator.read_limits import MAX_ROWS, PAGE_BYTES
from shape_manipulator.store import Store
from test_mcp_server import TOKENS, call, free_port, payload, serving

CHIEF = Caller.for_role("chief")
SHAPER = Caller.for_role("shaper")
BIG = '字🦚"\n' * 3000


def pages(read):
    after = 0
    seen = set()
    while True:
        assert after not in seen
        seen.add(after)
        page = read(after)
        assert size(page) <= PAGE_BYTES
        yield page
        after = page["next_after"]
        if after is None:
            break
        assert "next_after" in page["continue"]


def collect(read):
    chunks = list(pages(read))
    assert len(chunks) > 1
    field = chunks[0]["field"]
    text = ""
    for chunk in chunks:
        assert chunk["offset"] == len(text)
        assert field in chunk["truncated"]
        text += chunk[field]
    assert len(text) == chunks[0]["total_chars"]
    return json.loads(text) if field == "fragment_json" else text


def test_tool_schemas():
    by_name = {t.name: t for t in registered_tools()}
    for name in PAGED_READS:
        assert "after" in by_name[name].parameters["properties"]
        assert "next_after" in by_name[name].description


def test_list_order_budget_and_role_boundaries(tmp_path, monkeypatch):
    core = Core(Store(":memory:"), instance_dir=tmp_path)
    config.init(tmp_path / "config.toml")
    diagnostics = []
    projects = []
    monkeypatch.setattr(core, "diagnostic_list", lambda caller: diagnostics)
    monkeypatch.setattr(core, "project_list", lambda caller: projects)
    for i in range(25):
        text = str(i) + BIG[:400]
        diagnostics.append({"endpoint": str(i), "purpose": text})
        projects.append(text)
        core.store.append("project_message_created", actor=CHIEF.actor, subject=f"hin_sent{i}", payload={
            "request_id": str(i), "summary": text,
            "project_message": {"sender": "here", "recipient": "there", "thread_id": f"hin_sent{i}"},
        })
        handin = receive_handin(core.store, "Brief", "source", b"Body", [], [])
        core.handin_reference(CHIEF, handin, text)
        core.tension_open(SHAPER, str(i), text)
        core.candidate_add(CHIEF, "project", text, "why", "asked")
        item = core.intake_add(CHIEF, text)
        p = core.packet_propose(SHAPER, text, "S", "Brief", [item["id"]], "Why")
        lesson = core.intervention_log(CHIEF, p["id"], text, "why")
        core.lesson_propose(Caller.for_role("reviewer"), lesson["id"], "drop", "Reason", text)
        core.store.append("packet_merged", actor="harvester", subject=p["id"],
                          payload={"completion": {"follow_ups": [text]}})
        command_log._append(tmp_path, json.dumps({"command": "verify", "error": text}).encode() + b"\n")

    pager = ChiefPages()
    cfg = config.Config(port=free_port(), tokens=dict(TOKENS), instance_dir=tmp_path)
    with serving(cfg, core):
        for name, key in {**LISTS, "item_list": "items", "packet_list": "packets"}.items():
            filters = {"full": True} if name in ("item_list", "packet_list") else {}
            if filters:
                filters["state"] = "merged" if key == "packets" else "in_packet"
            options = {"limit": MAX_ROWS} if filters or name == "command_history" else {}
            expected = core.call(CHIEF, name, **filters, **options)
            if filters:
                expected = expected[key]
            assert len(expected) == 25 and size(expected) > PAGE_BYTES, name
            def read(after):
                result = call(cfg, "chief", name, {**filters, "after": after, "limit": 20})
                page = payload(result)
                assert sum(len(block.text.encode()) for block in result.content) <= PAGE_BYTES
                assert page["total"] == 25 and 0 < len(page[key]) < 20
                return page

            assert [row for page in pages(read) for row in page[key]] == expected
            with pytest.raises(HandleError, match="limit"):
                pager.read(core, CHIEF, name, {"limit": MAX_ROWS + 1})
        assert payload(call(cfg, "shaper", "tension_list")) == core.tension_list(SHAPER)
        assert payload(call(cfg, "shaper", "lesson_list")) == core.lesson_list(SHAPER)
    research = Caller.for_role("research")
    assert pager.read(core, research, "reference_list", {}) == core.reference_list(CHIEF)


def test_oversized_records_and_changed_continuation(tmp_path):
    core = Core(Store(":memory:"), instance_dir=tmp_path)
    handin = receive_handin(core.store, "Brief", "source", b"x" * 32000, [], [])
    item = core.intake_add(CHIEF, BIG)
    tension = core.tension_open(SHAPER, "Question", BIG)
    core.store.append("page_written", actor="compactor", subject="index.md",
                      payload={"content": BIG, "source_seqs": []})
    for version in range(3):
        core.store.append("context_written", actor=CHIEF.actor, subject="DIGEST.md",
                          payload={"content": BIG + str(version)})
    cfg = config.Config(port=free_port(), tokens=dict(TOKENS), instance_dir=tmp_path)
    with serving(cfg, core):
        for name, args, expected in (
            ("handin_get", {"id": handin}, "x" * 32000),
            ("tension_get", {"id": tension["id"]}, BIG),
            ("item_get", {"id": item["id"]}, BIG),
            ("wiki_read", {}, BIG),
            ("context_read", {"path": "DIGEST.md"}, BIG + "2"),
            ("context_read", {"path": "DIGEST.md", "history": True},
             core.context_read(CHIEF, "DIGEST.md", history=True)),
        ):
            assert collect(lambda after: payload(call(cfg, "chief", name, {**args, "after": after}))) == expected
        assert payload(call(cfg, "compactor", "wiki_read"))["content"] == BIG
        assert payload(call(cfg, "shaper", "context_read", {"path": "DIGEST.md"}))["content"] == BIG + "2"
        first = payload(call(cfg, "chief", "wiki_read"))
        core.store.append("page_written", actor="compactor", subject="index.md",
                          payload={"content": BIG + "changed", "source_seqs": []})
        assert call(cfg, "chief", "wiki_read", {"after": first["next_after"]}).is_error


def test_event_totals_and_original_payload():
    core = Core(Store(":memory:"))
    for i in range(40):
        core.intake_add(CHIEF, BIG + str(i))
    core.tension_open(SHAPER, "Unrelated", "skip")
    pager = ChiefPages()
    def read(after):
        page = pager.read(core, CHIEF, "event_query", {"kinds": "item_added", "limit": 50, "after": after})
        assert page["total"] == 40
        return page
    events = [event for page in pages(read) for event in page["events"]]
    assert [e["seq"] for e in events] == list(range(1, 41))
    assert all(e["payload_truncated"] and "payload_seq" in e["continue"] for e in events)
    original = collect(lambda after: pager.read(core, CHIEF, "event_query", {"payload_seq": 1, "after": after}))
    assert json.loads(original)["text"] == BIG + "0"
    with pytest.raises(HandleError):
        pager.read(core, Caller.for_role("research"), "event_query", {"payload_seq": 1})


def test_giant_row_followed_by_more_rows():
    core = Core(Store(":memory:"))
    for body in ("First", BIG, "Last"):
        core.tension_open(SHAPER, "Question", body)
    pager = ChiefPages()
    result = list(pages(lambda after: pager.read(core, CHIEF, "tension_list", {"after": after})))
    assert result[0]["tensions"][0]["body"] == "First"
    assert "".join(p["body"] for p in result[1:-1]) == BIG
    assert result[-1]["tensions"][0]["body"] == "Last"
    assert all(p["total"] == 3 for p in result)


@pytest.mark.parametrize("name", ["config_view", "research_get", "packet_get", "chief_launch", "service_status",
                                  "handoff_run"])
def test_large_nested_detail(monkeypatch, name):
    core = Core(Store(":memory:"))
    record = {"entries": [{"text": BIG}, {"other": BIG}]}
    monkeypatch.setattr(core, name, lambda caller: record)
    pager = ChiefPages()
    assert collect(lambda after: pager.read(core, CHIEF, name, {"after": after})) == record


def test_status_continuations_are_one_check_even_across_another_merge():
    core = Core(Store(":memory:"))
    pager = ChiefPages()
    ids = []
    for i in range(120):
        pid = f"pkt_{i}"
        ids.append(pid)
        core.store.append("packet_proposed", actor=SHAPER.actor, subject=pid,
                          payload={"title": "字" * 120, "handle": f"w{i}"})
    first = core.store.append("packet_merged", actor="harvester", subject=ids[0])
    def read(after):
        result = pager.read(core, CHIEF, "status", {"after": after})
        if not after:
            core.store.append("packet_merged", actor="harvester", subject=ids[1])
        return result
    results = list(pages(read))
    assert len(results) > 1
    assert all(page["total_pages"] == len(results) and page["through_seq"] == first.seq for page in results)
    assert [p["id"] for page in results for p in page.get("awaiting_decision", [])] == ids[1:]
    assert [p["packet_id"] for page in results for p in page.get("completions_since_last_look", [])] == ids[:1]
    assert core.status(CHIEF)["completions_since_last_look"][0]["packet_id"] == ids[1]
    with pytest.raises(HandleError, match="unavailable"):
        ChiefPages().read(core, CHIEF, "status", {"after": results[0]["next_after"]})


def test_event_page_preserves_long_identity_and_pages_payload_over_mcp(tmp_path):
    cfg = config.Config(port=free_port(), tokens=dict(TOKENS), instance_dir=tmp_path)
    core = Core(Store(":memory:"))
    event = core.store.append("page_written", actor="worker" * 100, subject="p" * 1500 + ".md",
                              payload={"content": BIG, "source_seqs": []})
    with serving(cfg, core):
        row, = payload(call(cfg, "chief", "event_query"))["events"]
        assert row["actor"] == event.actor and row["subject"] == event.subject
        assert row["payload_truncated"]
        original = collect(lambda after: payload(call(cfg, "chief", "event_query",
                                                      {"payload_seq": event.seq, "after": after})))
        assert json.loads(original) == event.payload
