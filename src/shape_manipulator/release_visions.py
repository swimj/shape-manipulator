"""Named release sections in the current, stored project context."""

from __future__ import annotations

import re
import sqlite3

_HEADING = re.compile(r"release\s+vision\s*[-–—]\s*(.+)", re.IGNORECASE)


def sections(content: str) -> dict[str, str]:
    """Preserve the Markdown body, including subheadings. Never guess between duplicate names."""
    if "release" not in content.lower():
        return {}
    from markdown_it import MarkdownIt

    content = content.replace("\r\n", "\n").replace("\r", "\n")
    lines = content.split("\n")
    tokens = MarkdownIt().parse(content)
    headings = [(t.map, tokens[i + 1].content if t.tag == "h2" else "")
                for i, t in enumerate(tokens)
                if t.type == "heading_open" and t.level == 0 and t.tag in ("h1", "h2")]
    result = {}
    for i, ((_, start), title) in enumerate(headings):
        if match := _HEADING.fullmatch(title):
            name = " ".join(match[1].split())
            end = headings[i + 1][0][0] if i + 1 < len(headings) else len(lines)
            result[name] = "" if name in result else "\n".join(lines[start:end]).strip()
    return result


def choices(db: sqlite3.Connection) -> list[dict]:
    return [{"path": path, "name": name} for path, name in db.execute(
        "SELECT path, name FROM release_visions ORDER BY path, name")]


def body(db: sqlite3.Connection, plan: dict) -> str | None:
    row = db.execute("SELECT body FROM release_visions WHERE path=? AND name=?",
                     (plan["vision_path"], plan["vision"])).fetchone()
    return row[0] if row else None
