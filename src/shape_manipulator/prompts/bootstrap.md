# Wiki bootstrap (experimental)

Use this when an instance's wiki is empty and its codeline already exists. It is a one-time full
ingest, done by hand for now; the procedure will be revised after trying it.

1. **Find the forward-looking sources.** Read the codeline's own living docs (vision, design,
   model, roadmap or delivery docs) before code. Prefer the part of the codebase where the
   project's future is being built; skim legacy areas only for what moves forward.
2. **Treat sources as immutable.** Never edit the codeline. The wiki summarizes and cites; the
   repo's docs stay the authority on detail.
3. **Write index-first, forward-looking pages** with `wiki_write` (compactor role):
   - `index.md`: what the project is now, the current priority, one line per page, source docs.
   - `vision.md`, `principles.md`, `roadmap.md` (built / not built / candidates / later),
     `open-questions.md`, `decisions.md` (newest first), and a page for anything being retired.
   - `log.md`: one dated entry for the bootstrap, naming the commit read.
4. **Cite every page:** the source file and section, and the commit, e.g. `DESIGN.md §Focus now @a2bbcfd8`.
5. **Don't seed intake from docs by default.** Agreed but unbuilt work goes in `roadmap.md`; ask
   Justin which of it, if any, should become intake.
6. Check with `sm -i <project> verify`, then have Justin read `index.md`.
