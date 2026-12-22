"""Read a hand-in's origin from its receipt, with the packet's current PR."""

# Keep this separate from an accepted item's own packet assignment. Historical
# receipts and local or research submissions have no source_packet.
SOURCE_PACKET = """(
    SELECT json_object('id', p.id, 'handle', p.handle, 'title', p.title, 'pr_url', p.pr_url,
                       'run_id', json_extract(e.payload, '$.run_id'))
    FROM packets p WHERE p.id=json_extract(e.payload, '$.packet_id')
) AS source_packet"""

# An acceptance event names the new item as its subject. A dismissal names the receipt.
APP_ACTIONS = {"item_added": "accepted hand-in", "handin_dismissed": "dismissed hand-in"}
APP_REVIEW_JOIN = """LEFT JOIN handins h ON h.id=CASE
    WHEN e.kind='item_added' THEN json_extract(e.payload, '$.handin_id')
    WHEN e.kind='handin_dismissed' THEN e.subject END"""


# Only implementer receipts count toward the quota or qualify as matches, even after review.
PACKET_RECEIPTS = """
    SELECT h.id, h.summary, h.body FROM handins h JOIN events e ON e.seq=h.created_seq
    WHERE e.actor GLOB 'implementer:*' AND json_extract(e.payload, '$.packet_id')=? ORDER BY h.created_seq
"""

WITH_SOURCE = f"""(
    SELECT h.*, e.ts AS received_at, json_extract(e.payload, '$.attachments') AS attachments, {SOURCE_PACKET}
    FROM handins h JOIN events e ON e.seq=h.created_seq
)"""


def caption(packet: dict) -> str:
    # Keep both references even when the chief's digest clips a long title.
    parts = [packet["handle"], packet["pr_url"], packet["title"]]
    return " · ".join(part for part in parts if part)
