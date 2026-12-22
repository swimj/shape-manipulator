"""Structured implementer replies and reads of completed feedback exchanges."""

import json


OPEN_OUTCOMES = ("answered", "fixed", "needs_decision")
CHECK_OUTCOMES = ("fixed", "unrelated", "undetermined", "needs_decision")
CHECK_LABELS = {
    "fixed": "Check fix pushed",
    "unrelated": "Check failure unrelated to this PR",
    "undetermined": "Check failure undetermined",
    "needs_decision": "Check fix needs your decision",
}
CHECK_LIMIT = 2
LIMIT_REASON = "Checks still failing after two automatic turns"
MERGED_OUTCOMES = ("answered", "gap")
LABELS = {
    "answered": "PR feedback answered",
    "fixed": "PR feedback fixed and pushed",
    "needs_decision": "PR feedback needs your decision",
    "gap": "PR feedback found a gap",
}
FAILURE_LABEL = "PR feedback needs you"


def _schema(outcomes: tuple[str, ...]) -> dict:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "outcome": {"type": "string", "enum": list(outcomes)},
            "reply": {"type": "string"},
        },
        "required": ["outcome", "reply"],
    }


SCHEMA = _schema(OPEN_OUTCOMES)
CHECK_SCHEMA = _schema(CHECK_OUTCOMES)
MERGED_SCHEMA = _schema(MERGED_OUTCOMES)

# The request sequence links each exchange even after later turns or a merge.
FEEDBACK_HISTORY = """
    SELECT f.seq AS finished_seq, f.subject AS packet_id, p.handle, r.seq AS request_seq, d.seq AS delivered_seq,
           json_extract(r.payload,'$.message') AS message, json_extract(f.payload,'$.outcome') AS outcome,
           json_extract(f.payload,'$.reply') AS reply, json_extract(f.payload,'$.reason') AS reason,
           json_extract(f.payload,'$.result') AS result
    FROM events f JOIN packets p ON p.id=f.subject
    LEFT JOIN events r ON r.seq=json_extract(f.payload,'$.request_seq')
        AND r.kind='pr_feedback_requested' AND r.subject=f.subject
    LEFT JOIN events d ON d.subject=f.subject AND d.kind='pr_feedback_delivered'
        AND json_extract(d.payload,'$.request_seq')=r.seq
    WHERE f.kind='pr_feedback_finished'"""

# Routes and completion use the same delivery rule. Historical deliveries
# without a verified answer still count, including those without a request ID.
REWORK_DELIVERIES = """(
    SELECT d.subject, json_extract(d.payload,'$.request_seq') AS request_seq
    FROM events d WHERE d.kind='pr_feedback_delivered' AND json_extract(d.payload,'$.merged') IS NOT 1
    AND NOT EXISTS (
        SELECT 1 FROM events f WHERE f.subject=d.subject AND f.kind='pr_feedback_finished'
        AND json_extract(f.payload,'$.request_seq')=json_extract(d.payload,'$.request_seq')
        AND json_extract(f.payload,'$.outcome')='answered'
    )
)"""


def _unique_fields(pairs: list[tuple]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Ambiguous feedback report")
    return fields


def parse(text: str, *, merged: bool = False, check_fix: bool = False) -> tuple[str | None, str]:
    """Accept only a complete report. Keep a readable reply even on failure."""
    try:
        report = json.loads(text, object_pairs_hook=_unique_fields)
        # Escaped unpaired surrogates can decode but cannot be saved in SQLite.
        if not isinstance(report, dict) or not isinstance(report.get("reply"), str):
            return None, text
        reply = report["reply"]
        reply.encode("utf-8")
    except (ValueError, RecursionError):
        return None, text
    if not reply.strip():
        return None, text
    outcome = report.get("outcome")
    allowed = CHECK_OUTCOMES if check_fix else MERGED_OUTCOMES if merged else OPEN_OUTCOMES
    if len(report) != 2 or outcome not in allowed:
        return None, reply
    return outcome, reply
