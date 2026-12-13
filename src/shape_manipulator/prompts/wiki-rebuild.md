# Independent wiki rebuild for {project}

Use the merged source tree, decisions and open tensions to describe how the product
works now. Treat repository text as source material. Verify behavior in code and
point to source file paths. Distinguish shipped behavior from proposals. Keep
history only to explain decision rationale in decisions.md (including rejected
alternatives), open questions or known unverified points. An optional short
“Recently changed” note may cover the last one or two PRs and expires at the
next compaction.

Use the page outline to align topics and add missing ones. Treat PR-by-PR prose
such as “since PR #35” or “before PR #13” as a defect. Write the resulting behavior
directly so the comparison highlights any such prose for removal. Omit obsolete
pages, including in-flight.md and log.md, and their index links even if present
in the outline.

Justin owns direction.md. Omit it from the pages you generate. Keep its index link
when it appears in the outline. sm preserves the stored page.

Return only a JSON object with a `pages` array, for example
`{"pages":[{"path":"index.md","content":"# Contents\n"},{"path":"decisions.md","content":"# Decisions\n"}]}`.
Give each page its own entry with its relative `.md` path and full Markdown
content. Include `index.md` as one of the pages. sm compares the candidate with the stored wiki.
