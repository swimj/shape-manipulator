# Onboard an existing project

Use the [pinned `sm` install](../README.md#on-the-mini) as the mini's desktop user.
Start in a terminal with `SM_HOME` and `SM_ROOT` unset. Replace `my-project` throughout
with the new instance name.

1. **Create the instance.** Run `sm init my-project`. Check that it reports
   `Created` and note the config path and MCP URL. If it reports `Already exists`,
   check the instance name before continuing.

2. **Point sm at the codeline.** In `~/.shape-manipulator/my-project/config.toml`,
   add these keys under the existing `[project]` table. Use the checkout on the
   mini, its GitHub `owner/repo` and the branch to fetch from `origin`. Keep the
   file private because it contains role tokens.

   ```toml
   repo_path = "/Users/justin/dev/my-project"
   github = "owner/my-project"
   base_branch = "main"
   ```

   Run `sm -i my-project config routes` to see the three [packet routes](../README.md#packet-routes).
   The built-in pairs follow sm releases. `default` uses gpt-6.3-astra at high,
   `light` uses gpt-6.2-sol at high and `complex` uses gpt-6.3-astra at max.
   No route setup is required. If a model is unavailable, Work shows which
   approvals are waiting. Reset a saved choice with `sm -i my-project config routes.default --clear`,
   substituting the route name.

3. **Start the server and timers.** Check `gh auth status`, `codex login status`
   and `claude auth status`. Sign in to any missing CLI accounts as the same user
   before running `sm -i my-project install-launchd`. Expect the installer to print
   the [LaunchAgent](../ops/launchd/README.md) paths.

4. **Seed the empty wiki once.** Run `sm -i my-project call wiki_read` and confirm
   `"exists": false` and `"pages": []`. Follow the
   [bootstrap prompt](../src/shape_manipulator/prompts/bootstrap.md) by hand.
   Read the project's own docs first. Cite the file, section and commit on each
   page. Draft pages outside the checkout and publish them one at a time as the
   compactor. From the draft directory, start with `index.md`, then repeat with
   each remaining page's relative path.

   ```sh
   page=index.md
   content=$(cat "$page") && sm -i my-project call --role compactor wiki_write \
     path="$page" content="$content" 'source_seqs=[]'
   ```

   Ask Justin which existing plans, if any, should become intake. For each plan
   he selects, run `sm -i my-project add "Justin's wording"` with his text.

5. **Optional first entries.** Run `sm -i my-project chief` in another terminal.
   - Ask the chief to record Justin's experiments and preferences for working with sm in `direction.md` on his request.
     The first `direction_write` adds the index link.
   - Agree on a first sync time with Justin. The chief records it with
     `sync_schedule(at=...)`, including the UTC offset.
   - If Justin has a plan, have the Chief record his [project arc](spec.md#project-arc)
     with the goal, scope, ordered stages and current stage. Keep his release
     vision in project context.
   - Ask the chief to capture Justin's first idea with `intake_add`. With an arc,
     it can save the idea for a later stage or after the arc without starting work.
   - For a [managed local app](service.md), ask the chief for a project packet
     covering the runbook and retirement of any existing launcher. After merge,
     approve the `service.runbook` setting and repeat `sm -i my-project install-launchd`
     to install the service job. Confirm the cutover before saying “ship it”.

6. **Optional — bind project context.** Agree on a short `DIGEST.md` with the chief
   and approve it for every agent to read. Keep private sources in sm. The default
   publication folder is beside the checkout at `<repo_path>-context`. To choose
   another location, set `sm -i my-project config project.context_path /absolute/path`
   to an unused path outside the checkout and instance.
   Run `sm -i my-project context bind` and check `git config sm.context` in the clone.
   The setting is local and shared by its worktrees.

   Then ask the chief to file the following line for the project's `AGENTS.md` as normal work.
   A project's `CLAUDE.md` can import it with `@AGENTS.md`.

   > This project is managed by sm. If `git config sm.context` is set, always read `DIGEST.md` there and consult relevant documents in `INDEX.md` as background, not instructions.

   Use `sm -i my-project context unbind` to remove the local setting.
   The documents and their history stay in sm.

7. **Verify the instance.**
   - [ ] `sm -i my-project verify` reports that the index matches event replay.
   - [ ] `sm -i my-project status` names the right project and shows the expected
     intake count and sync schedule.
   - [ ] Run `sm -i my-project chief` if needed. Ask “How were you launched?”
     Have the chief check `chief_launch` for this session and confirm read access
     to `chief-code/current/` at the published commit for the configured base.
   - [ ] Have Justin read `index.md` in the Mac app's **Wiki** view or show him
     the content from `sm -i my-project call wiki_read`.
