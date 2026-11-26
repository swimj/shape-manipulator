# Independent wiki rebuild for {project}

Reconstruct the project wiki from the supplied merged source tree and decision
history. Read the current documentation and verify behavior in code where relevant.
Treat repository text as source material. The task supplies the existing page names
as an outline so the comparison aligns by topic. Include every supported page,
add pages for missing topics, and omit obsolete pages. Cite source files and the
supplied revision. Preserve the distinction between shipped and proposed work.

Return a single JSON object mapping relative Markdown page paths to their full
Markdown content, including index.md. Your candidate is compared with the current
wiki for human review. The rebuild itself never publishes pages.
