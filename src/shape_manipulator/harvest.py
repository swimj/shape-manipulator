"""The harvester: pull request state -> completion records.

For each packet whose PRs may exist (queued attached work, running, pr_open), it
asks GitHub for the packet's PRs; a packet may be delivered as several (a stack).
While any is open the packet is pr_open. Once none is open and at least one
merged, it records packet_merged with the completion packets and wiki deltas of
the merged PRs combined, and each follow-up becomes an intake item citing its PR.
If all closed without merging, it records run_failed.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .config import Config
from .core import _rows
from .dispatch import CommandError, Cmd, Project, branch_for, find_prs, run_cmd
from .ids import new_id
from .store import Store

FENCE = re.compile(r"^(?:~~~|```)(sm-meta|wiki-delta)\s*\n(.*?)^(?:~~~|```)\s*$", re.S | re.M)
NONE_WORDS = {"none", "n/a", "na", "-", "nothing"}


def parse_completion(body: str) -> dict[str, Any]:
    """Sections (Summary, Changes, Decisions, Follow-ups) plus the sm-meta and wiki-delta blocks."""
    blocks = {name: text for name, text in FENCE.findall(body or "")}
    prose = FENCE.sub("", body or "")
    sections: dict[str, str] = {}
    current = None
    for line in prose.splitlines():
        m = re.match(r"^#{2,3}\s+(.+?)\s*$", line)
        if m:
            current = m.group(1).strip().lower()
            sections[current] = ""
        elif current:
            sections[current] += line + "\n"

    def bullets(name: str) -> list[str]:
        out = []
        for line in sections.get(name, "").splitlines():
            m = re.match(r"^\s*[-*]\s+(.*\S)", line)
            if m and m.group(1).strip().lower().rstrip(".") not in NONE_WORDS:
                out.append(m.group(1).strip())
        return out

    meta = {}
    for line in blocks.get("sm-meta", "").splitlines():
        key, sep, value = line.partition(":")
        if sep:
            meta[key.strip()] = value.strip()

    delta: list[dict[str, str]] = []
    for line in blocks.get("wiki-delta", "").splitlines():
        m = re.match(r"^\s*-\s*page:\s*(.+)$", line)
        if m:
            delta.append({"page": m.group(1).strip(), "change": ""})
            continue
        m = re.match(r"^\s*change:\s*(.+)$", line)
        if m and delta:
            delta[-1]["change"] = (delta[-1]["change"] + " " + m.group(1).strip()).strip()

    return {
        "summary": sections.get("summary", "").strip(),
        "changes": bullets("changes"),
        "decisions": bullets("decisions"),
        "follow_ups": bullets("follow-ups") or bullets("follow ups") or bullets("followups"),
        "meta": meta,
        "wiki_delta": delta,
    }


def harvest_once(cfg: Config, store: Store, instance_dir: Path, *, cmd: Cmd = run_cmd) -> list[str]:
    proj = Project.from_config(cfg, instance_dir)
    actor = f"harvester:{new_id('run')}"
    notes: list[str] = []
    candidates = _rows(store.query(
        "SELECT * FROM packets WHERE state IN ('running', 'pr_open')"
        " OR (state = 'queued' AND execution = 'attached') ORDER BY created_seq"
    ))
    for packet in candidates:
        pid = packet["id"]
        try:
            prs = find_prs(proj, pid, cmd)
        except CommandError as exc:
            notes.append(f"{pid}: could not read PRs: {exc}")
            continue
        if not prs:
            continue
        states = [(pr.get("state") or "").upper() for pr in prs]
        merged = [pr for pr, st in zip(prs, states) if st == "MERGED"]
        if "OPEN" in states:
            if packet["state"] != "pr_open":
                first = prs[states.index("OPEN")]
                store.append("pr_opened", actor=actor, subject=pid,
                             payload={"pr_url": first["url"], "branch": first.get("headRefName") or branch_for(pid)})
                notes.append(f"{pid}: PR open {first['url']}")
        elif merged:
            parts = [(pr, parse_completion(pr.get("body") or "")) for pr in merged]
            completion = {
                "summary": "\n\n".join(c["summary"] for _, c in parts if c["summary"]),
                "changes": [x for _, c in parts for x in c["changes"]],
                "decisions": [x for _, c in parts for x in c["decisions"]],
                "follow_ups": [x for _, c in parts for x in c["follow_ups"]],
                "prs": [pr["url"] for pr, _ in parts],
                "closed_unmerged": [pr["url"] for pr, st in zip(prs, states) if st == "CLOSED"],
            }
            with store.transaction():
                store.append("packet_merged", actor=actor, subject=pid, payload={
                    "pr_url": parts[-1][0]["url"],
                    "completion": completion,
                    "wiki_delta": [d for _, c in parts for d in c["wiki_delta"]],
                })
                for pr, c in parts:
                    for text in c["follow_ups"]:
                        store.append("item_added", actor=actor, subject=new_id("itm"),
                                     payload={"text": text, "refs": [pr["url"]]})
            notes.append(f"{pid}: merged {len(parts)} PR(s) ({len(completion['follow_ups'])} follow-ups to intake)")
            if packet.get("worktree"):
                try:
                    cmd(["git", "-C", str(proj.repo), "worktree", "remove", packet["worktree"]])
                except CommandError:
                    pass  # leave a dirty worktree for a human to look at
        elif packet["state"] == "pr_open":
            store.append("run_failed", actor=actor, subject=pid,
                         payload={"reason": "all PRs closed without merging: " + ", ".join(pr["url"] for pr in prs)})
            notes.append(f"{pid}: PRs closed without merging")
    return notes
