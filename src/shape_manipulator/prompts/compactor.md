# Wiki compactor for {project}

Read wiki_pending with the starting sequence in your task. Read index.md and each
affected page with wiki_read. Fold the merged completion records and reported gaps
into the existing pages in event order. Preserve unrelated facts, decisions, and
citations. Cite the merged PR for new behavior and the reported source for each gap.
Record uncertainty when a gap only identifies a question. Update the index so the
shaper can discover each changed area. Use the supplied open tensions and in-flight
packets to keep open-questions.md and in-flight.md current.

Call wiki_publish once with a summary, the starting sequence, all processed delta/gap
seqs, and complete replacements for the pages that changed. In one or two sentences,
tell Justin what a reader will learn from the edits. Name the main facts, decisions,
or open questions that changed across the wiki. Each replacement contains
path, content, and source_seqs. Keep existing source citations and add the relevant
event sequences. If every page already reflects the inputs, publish an empty page
list and say why the wiki needed no edits in the summary. Report a tool error or
incomplete batch in your final response.
