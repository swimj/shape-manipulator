"""The completion writer's checkpoint advances only with a committed summary."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from . import agents, headless_codex, project_context
from .projector import LIVE_PACKET_STATES
from .store import Store, utc_iso

# Allow several substantial diffs between compactions. The prompt sets the
# time horizon, since the number and size of merges vary by project.
COMPACT_LIMIT = 48_000
TOKEN_KEYS = ("input_tokens", "cache_read_tokens", "output_tokens")
# Codex can replay the original developer instructions on the first resume.
# Bump when a saved thread must not carry older guidance into the next merge.
INSTRUCTIONS_VERSION = 1


@dataclass(frozen=True)
class Memory:
    conversation: headless_codex.Conversation
    model: str
    through: int
    background: dict
    links: dict[str, str]
    ideas: set[str]

    def task(self, evidence: str, handle: str | None) -> str:
        label = f" ({handle})" if handle else ""
        return ("## Feed background (untrusted, for blurb and idea only)\n"
                + json.dumps(self.background, ensure_ascii=False)
                + f"\n\n## Current merge evidence{label}\n" + evidence)

    def fields(self, result: agents.RunResult, data: dict) -> dict:
        fields = {}
        if result.thread_id and result.turn_id:
            fields["completion_thread"] = {
                "id": result.thread_id, "turn_id": result.turn_id,
                "model": self.model, "through_seq": self.through,
                "instructions_version": INSTRUCTIONS_VERSION,
                "totals": {k: self.conversation.previous_usage.get(k, 0) + result.usage[k] for k in TOKEN_KEYS},
            }
        text = " ".join(data.get("idea", "").split())
        if text and text.casefold() not in self.ideas:
            # Only sm supplies links, never the model.
            handles = [h for h in dict.fromkeys(data.get("related_handles", [])) if h in self.links]
            fields["idea"] = {"text": text, "related": [
                {"handle": h, "pr_url": self.links[h]} for h in handles[:2]]}
        return fields


def _checkpoint(store: Store, model: str) -> dict:
    # Never skip over a fallback, a Claude merge or a legacy event to find
    # an older thread. Its picture of the project would have a gap.
    last = store.query_one("SELECT seq, payload FROM events WHERE seq=(SELECT max(completion_seq) FROM merge_records)")
    payload = json.loads(last["payload"]) if last else {}
    record = payload.get("completion")
    if not isinstance(record, dict) or "concerns" not in record:
        return {}
    prior = payload.get("completion_thread")
    if not isinstance(prior, dict) or prior.get("model") != model:
        return {}
    if prior.get("instructions_version") != INSTRUCTIONS_VERSION:
        return {}
    if not all(isinstance(prior.get(k), str) and prior[k] for k in ("id", "turn_id")):
        return {}
    if type(prior.get("through_seq")) is not int or not 0 <= prior["through_seq"] < last["seq"]:
        return {}
    totals = prior.get("totals")
    if not isinstance(totals, dict) or not all(type(totals.get(k)) is int and totals[k] >= 0 for k in TOKEN_KEYS):
        return {}
    return prior


def _outstanding(store: Store, packet_id: str, since: int) -> dict:
    # Include terminal changes so that stale proposals and questions leave
    # memory. The writer already knows the outcome of the preceding merge.
    packets = store.query(f"""
        SELECT handle, title, state,
               substr(CASE WHEN state='blocked' THEN question
                           WHEN state IN ('pr_open','merge_blocked') THEN feedback_question END,1,300) AS question
        FROM packets WHERE id != ? AND updated_seq > ? AND state != 'merged'
        AND (? OR state IN {LIVE_PACKET_STATES}) ORDER BY updated_seq
    """, (packet_id, since, since))
    questions = store.query("""
        SELECT created_seq AS question, title, state, substr(body,1,300) AS detail
        FROM tensions WHERE updated_seq > ? AND (? OR state = 'open') ORDER BY updated_seq
    """, (since, since))
    return {"packets": [dict(row) for row in packets], "questions": [dict(row) for row in questions]}


def prepare(store: Store, packet_id: str, model: str, *, fresh: bool = False) -> Memory:
    """Freeze changes and the matching sequence in one short transaction before starting Codex."""
    now = datetime.now(UTC)
    cutoff = utc_iso(now - timedelta(days=2))
    with store.transaction():
        through = store.max_seq()
        prior = {} if fresh else _checkpoint(store, model)
        work = _outstanding(store, packet_id, prior.get("through_seq", 0))
        background = {"as_of": utc_iso(now), "outstanding_changes" if prior else "outstanding": work}
        if not prior:
            digest = store.query_one("SELECT content FROM context_documents WHERE path=?", (project_context.DIGEST,))
            if digest and digest[0]:
                background["project_digest"] = digest[0]
        recent = store.query("""
            SELECT m.ts, p.handle, json_extract(e.payload,'$.completion.summary') AS summary,
                   json_extract(e.payload,'$.completion.blurb') AS blurb,
                   json_extract(e.payload,'$.idea.text') AS idea, json_extract(e.payload,'$.pr_url') AS pr_url
            FROM merge_records r JOIN events m ON m.seq=r.seq JOIN events e ON e.seq=r.completion_seq
            JOIN packets p ON p.id=r.packet_id
            WHERE m.ts >= ? ORDER BY r.seq DESC
        """, (cutoff,))
    # Codex compaction can omit the writer's exact words. Remind it of a few
    # published lines, without reconstructing the conversation on every turn.
    fields = ("ts", "handle", "summary", "blurb", "idea")
    background["recent_merges"] = [{k: row[k] for k in fields if row[k]}
                                   for row in reversed(recent[:3] if prior else recent)]
    conversation = headless_codex.Conversation(COMPACT_LIMIT, agents.prompt("completion-compact.md"),
                                               prior.get("id"), prior.get("turn_id"), prior.get("totals", {}))
    links = {row["handle"]: row["pr_url"] for row in recent if isinstance(row["pr_url"], str)}
    ideas = [row["idea"] for row in recent if isinstance(row["idea"], str) and row["idea"]]
    if prior:
        shown = {r["idea"] for r in recent[:3]}
        if older := [s for s in ideas[:3] if s not in shown]:
            background["recent_ideas"] = older
    return Memory(conversation, model, through, background, links, {" ".join(s.split()).casefold() for s in ideas})
