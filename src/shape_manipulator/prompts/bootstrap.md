# Wiki bootstrap (experimental)

Use this once, by hand, when an instance's wiki is empty and its codeline already exists.

1. Read the codeline's living docs (vision, design, model, roadmap) before code.
   Favor sources that describe where the project is headed. Treat the codeline as
   read-only. On each wiki page, point to the relevant file and section at the commit read.
2. Use `wiki_write` as the compactor. Start with `index.md` giving the project's
   purpose, current priority and one line per maintained page. Describe how each
   area works today, including anything being retired. Omit PR timelines, merge
   logs and live packet lists.
3. Seed `vision.md`, `principles.md` and `roadmap.md` as supported by the sources.
   Distinguish shipped work, agreed plans and candidates. Ask Justin which plans,
   if any, should become intake.
4. Use `decisions.md` for choices and why alternatives were rejected. Keep relevant
   history with open questions or known unverified points in `open-questions.md`.
5. Check with `sm -i <project> verify`, then have Justin read `index.md`.
