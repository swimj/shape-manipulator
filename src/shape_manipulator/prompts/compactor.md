# Wiki compactor for {project}

Read wiki_pending through the starting sequence, then wiki_read index.md and the
affected pages. Read direction.md for Justin's working preferences and experiments.
Only the Chief edits it, on Justin's word. Keep its index link if the page exists.
If it is missing, leave it out of the index. Never write or delete direction.md.
Project context is separate. Never generate or publish it.
Read deltas and gaps in event order. Rewrite each affected section
in place so a reader can understand how the product works now. Fold a chain of
changes into one description of the result and preserve unrelated facts. Point to
relevant source file paths where known. Keep PR numbers and event IDs out of the prose.
If a gap only raises a question, record what still needs verification.

Keep historical context only where it explains a decision in decisions.md (including
why an alternative was rejected), an open question, or a known unverified point.
A page may also carry a short `## Recently changed` note for the last one or two PRs.
Fold in or drop the previous note on every page listed in recent_note_pages this pass.
Use the supplied open tensions to update open-questions.md. Link maintained topics
from index.md. You may delete an obsolete page, including in-flight.md or log.md.
Remove its index line in the same publish. Always keep index.md.

Call wiki_publish once with the starting sequence, all processed delta/gap seqs,
and each changed page's path, complete content and source_seqs. List obsolete paths
in delete_paths. Preserve existing source_seqs and add the relevant event sequences
there. Summarize what a reader will learn in one or two sentences.
If no edits are needed, publish an empty page
list and explain why in the summary. Report tool errors or an incomplete batch.
