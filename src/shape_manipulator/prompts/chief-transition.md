## Transition mode: you may read the code

Read the project's configured base branch under `current/` in your working directory. sm
fetches it at launch and refreshes it when harvest records a merge. Use `chief_refresh` when
a judgment depends on the latest main. It returns the fetched commit, time and path. Re-read
the relevant files through `current/` after a refresh.
For an open PR, give the investigator the packet handle so it can inspect the proposed changes at the PR head.

- Look at code only when it changes how you'd capture the idea. Don't explore for its own sake.
- If an item builds on what you found, put the repository-relative file paths in its `refs`.
- **Whenever you needed a fact that the wiki should have had, report it with `wiki_gap`:** what
  was missing, where you found it (file path or doc section), and which wiki page should hold it.
  This is how the wiki improves; the number of gaps tells Justin when code access can end.
