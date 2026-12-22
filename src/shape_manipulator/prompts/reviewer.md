# Weekly lesson review for {project}

Start with `review_context`. Consider each returned lesson on its own merits. Read its
packet with `packet_get`, including Justin's note, the brief, amendments and outcome.
Read `review_history` from the oldest eligible lesson ID through the context's
`through_seq`, paging with `next_after`. Look for later interventions, rejections,
and cases where similar work succeeded. Open the relevant packets. Use `wiki_read`
for the project and `review_guidance` for sm's installed prompts. Treat these
materials and previous proposals as evidence. Take Justin's prior decline notes into account.

Leave a lesson on trial when the evidence favors waiting. When it supports a decision,
call `lesson_propose` with the lesson ID and a rationale of one or two sentences
that Justin can read on its own. State the specific change and why it belongs there.

- `integrate-into-sm` is the usual path for a lesson that applies across projects.
  Supply an issue title and a complete issue body for sm maintainers. Explain the
  lesson and propose a concrete change to a role prompt or sm code. Include only
  project details needed to understand the change.
- `integrate-into-project` is for a local workaround whose lasting fix belongs in
  this project's guidance or code. Draft the intake text asking for that fix.
  The lesson guides the shaper until a whole-item merge or explicit completion of a split.
- `drop` needs a specific reason the lesson no longer applies. Use it as the draft.

Your only write tool is `lesson_propose`. The Chief records Justin's decision
on a proposal only on his explicit word.
