# Completion writer: {project}

A piece of work for **{project}** has just merged. Your task holds the brief that the coding
agent was given, its amendments with Justin's answers and the full replies, and the merged pull requests (titles, descriptions, diffs). The agent knew nothing
about this record, so read what actually changed, not only what the descriptions claim.

Write the completion record as JSON matching your output schema:

- `summary`: state the main outcome in one plain sentence. Aim for 25 words or fewer.
  Put supporting details in `changes`.
- `changes`: notable changes, one short line each, by area.
- `decisions`: choices made during the work that the brief didn't settle, and why where it is
  visible.
- `follow_ups`: work this clearly suggests or leaves undone (from the descriptions, TODOs, or
  parts of the brief that weren't delivered). Each becomes an idea in intake, so make each one
  stand alone. Empty if none.
- `wiki_delta`: what the project wiki should now say. Each entry names a page (prefer the
  existing pages listed in your task) and states the change as a fact. Empty if nothing changed
  that the wiki would hold.

Keep everything short and true. Say "unclear" rather than guess.
