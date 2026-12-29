# LSM-Style Agentic Workflow: Design Notes

Nov 25, 2026 · Justin

Agent output is no longer bound by how fast agents write code but by how well work is shaped before they get it. This doc states that problem and proposes a structure for solving it, modeled on an LSM tree.

## Problem statement

Parallel agents multiply output by a constant factor, but output stays bounded by the human's orchestration time and judgment.

### Where AI development work is now

Coding agents can now take a well-specified task end to end. The industry's main answer to "what next" has been more agents at once: parallel sessions, mission-control dashboards, and coordinator agents that fan work out to workers ([Cursor Projects](https://yage.ai/share/cursor-projects-bet-en-20260925.html), [Devin Bots](https://thenewstack.io/cognition-devin-bots-management/), [Gas City](https://every.to/context-window/inside-the-100-agent-software-factory)).

Practice is converging on something narrower. Cognition reports that multi-agent systems work best when writes stay single-threaded and other agents add intelligence rather than actions; parallel writer swarms see little real adoption ([Cognition, Apr 2026](https://cognition.com/blog/multi-agents-working)). Thoughtworks' Nov 2026 Radar treats human attention as the scarce resource, warns about approval steps that become "human-in-the-loop theater", and finds one agent enough for unattended overnight builds ([Thoughtworks Radar](https://www.thoughtworks.com/de/radar/techniques?blipid=1035)).

### What actually bounds output

- **Orchestration time.** Running agents in parallel mostly amortized waiting time while at the computer. That raised output by a constant factor, but it stayed bound by how much orchestrating the human could do.
- **Delegating the wrong work at the wrong time.** The costly failure is not reviewing one PR. It is handing off work before it was ready, or that didn't serve the current priority, then spending time making up for it. Short-term productivity hurts long-term progress.

### Goal

The human spends time on intent and taste: dictating what should exist, judging go/no-go on shaped work, and reading completion packets. Everything else runs asynchronously.

## What an idealized solution does

The core unit is shaped work: shaped well enough for the human to judge go/no-go quickly, and well enough for any agentic coding system to pick up once approved.

### Behaviors

- **Cheap intake, with friction where it's real.** Ideas go in at the speed of thought, in any order, with no upfront structure: cheap for the human, not shallow for the system. An idea that genuinely conflicts with other intake, a settled decision or work in flight is raised with the human, not waved through.
- **Work shaping.** Intake is grouped into coherent units, checked for contradictions, and held until it's ready to delegate.
- **Go/no-go on shaped work.** The human approves or rejects a shaped unit, rather than supervising its execution.
- **Async execution.** Approved work is picked up and run without the human watching. How it runs stays open: serially by default, in parallel where units are clearly orthogonal.
- **Review and merge.** Finished work lands through normal PR review.
- **Legible outcomes.** The human reads completion packets that say what was done, not raw diffs.
- **A current picture of the project.** The system knows the present state of the work, so shaping is judged against reality.

### Constraints

- **Cost efficiency.** Total cost stays close to the cost of implementation itself; coordination shouldn't multiply it.
- **Consistent project knowledge.** Every agent reasons from the same, up-to-date picture of the project.

## The LSM tree, abstractly

An LSM (log-structured merge) tree makes writes cheap by deferring the work of organizing data to a background process. Only five of its properties matter here:

- **Cheap appends.** New writes go into an in-memory buffer (the memtable) without being sorted into existing data.
- **Background compaction.** A separate process later merges buffered writes into organized, sorted files.
- **Read-optimized output.** Compacted files are structured so readers can find what they need without scanning everything.
- **Tombstones.** A deletion is itself a write: a marker that compaction uses to drop the old entry.
- **Write amplification.** The same data may be rewritten several times across compactions. The compaction policy (when to merge, and how much at once) trades this cost against how organized the data is.

## Applying it: intake and work shaping

Intake is the write path and shaping is compaction; the reader is the agentic coding system, handed a clear packet of work.

| LSM concept | Workflow concept |
| --- | --- |
| Memtable (cheap appends) | Intake: ideas captured as they come, unordered |
| Compaction | Shaping: grouping related intake, resolving conflicts, sizing units |
| Compacted file | A shaped work packet for go/no-go, or a surfaced tension (open question, contradiction, research to do) |
| Tombstone | On the human's word, a drop retires an intake item from shaping and records the reason |
| Two writes to the same key | Two intents touching the same part of the project: newer wins, or the human decides |
| Write amplification | Re-shaping the same intake over and over |
| Compaction policy | When to shape and delegate: small packets often, or larger strategic merges |
| Reader | The agentic coding system that picks up approved packets |

### Approval governs implementation

Only approved packets and Justin’s guidance authorize changes to a codeline. An implementer can check intake, packets and open questions to avoid submitting a duplicate finding. The brief waits in Hand-ins alongside concerns from merge review. The Mac Inbox shows notices across projects, including pending hand-ins. Acceptance creates intake that still needs shaping and approval.

### Compaction policy is delegation timing

**A project arc** carries scope and order of work between conversations. It delivers a named release vision or describes the part it covers. Without a release vision it has its own goal. The Chief keeps track of the current stage and evidence of progress. Ideas can wait for their stage or until after the arc without a date. Justin decides when to move on. A release vision still sets the bar for a release.

Because the costly failure is delegating at the wrong time, shaping weighs readiness signals before proposing a packet. They are strong influences, not a gate that every packet must pass:

- **Decision-complete.** Open questions only the human can answer stay in intake, and the shaper asks rather than guesses.
- **Stable intent.** The idea has sat long enough, or been confirmed by related intake, that it isn't a passing thought.
- **No conflict with in-flight work.** It doesn't collide with work already underway.
- **Strategic timing.** It serves the current priority rather than being locally productive and globally a distraction.

Shaping also has a bias to build. Without one, the system just waits for items to crystallize into a perfect packet. A small open item, like a UI tweak, can be proposed after a few hours of inactivity. Saved ideas stay quiet. The shaper can propose one early when it needs little input, depends on nothing unfinished and helps now. It explains why.

When the human has to step in and redo or redirect something, the reason goes into a premature-delegation log. The shaper reads it before shaping the next batch, so its timing improves over time.

## The cost problem

With well-shaped packets, implementation should dominate total cost; the hidden cost is how much the shaper must re-read on every run.

- **Implementation stays near 1×.** Each approved packet is one logical delivery. Coordination happens at the shaping level, at a coarser granularity than code, so it doesn't multiply the implementation cost the way agent swarms do. Gas City's experience shows the opposite case: a six-step job cost about six times a single session, partly because each task starts fresh and re-reads context ([Every](https://every.to/context-window/inside-the-100-agent-software-factory)).
- **Compaction is read-heavy.** To judge readiness and conflicts, the shaper has to know the project's current state. Re-reading the whole repo and every past PR on each run makes shaping the expensive part.
- **Implementation agents pay the same tax.** Every agent that evaluates work against project state repeats those reads.

The fix is a cheap, current view of the project's state, built once and shared, which the next section describes.

## The second compaction: outcomes into a living project wiki

The same LSM structure runs in reverse: the stream of merged PRs is the write path, and compaction turns it into a digestible view of the project's current state.

This is the pattern Karpathy calls an LLM Wiki: raw sources the agent reads but never changes, a wiki the agent maintains, and a schema guiding how it does so. Thoughtworks lists agent-maintained knowledge bases at Trial in its Nov 2026 Radar, and warns that generated knowledge can drift from reality without regular upkeep ([Thoughtworks Radar](https://www.thoughtworks.com/de/radar/techniques?blipid=1035)).

| Wiki part | In this workflow |
| --- | --- |
| Raw sources | Merged PRs, completion packets, the repo |
| Maintained wiki | Current architecture and behavior, decision rationale, open questions |
| Working direction | On Justin's word the Chief records his principles, attitudes and experiments in working with sm |
| Schema | The packet and completion-packet formats, plus the wiki's own structure |

How it stays cheap and correct:

- **Write-through deltas.** Every completion packet carries a short delta to the state view: what changed, which decisions it locked in, what it made obsolete. The human reads the packet; the shaper applies the delta. One artifact, two readers.
- **Ordered by merge.** However work is executed, merges land one at a time, so deltas arrive in order. They can be ingested in batches, so related changes are reconciled together.
- **Layered reads.** An index first, with links down to detail. Agents load deeper only when they need to, which cuts the redundant reads from the cost section.
- **Treated as a cache.** Deltas drift, so a periodic full rebuild from the repo plus the decision log is compared with the incremental view. A disagreement means a stale entry or an undocumented decision, both worth surfacing to the human.

## Shared project context

Justin can give every agent a common picture of the product, its audience and its principles.
With his approval the Chief writes a short digest and focused documents on
the release, architecture direction or feel. sm publishes these as read-only background the project's own
guidance can point to. Sources and the wiki stay private. The same background reaches
agents Justin starts himself and agents working from self-contained briefs.

## Where the judgment sits

Two roles carry the coherence of the whole project's delivery, and they are where the system spends its thinking.

- **The Chief** is the project's general intelligence. Justin works with the same Chief in the main chat, in a review beside a proposal and in a sync. More interfaces can follow. Together they make sense of recent work, consider where the project should go and coordinate the agents. Each interface can look up what it needs, use its tools on Justin's explicit word and leave records or a gist for the others.
- **The shaper** compacts intake into packets and tensions, deciding what is ready, what conflicts and what to ask.

Both are immersed in the project's state: the wiki for the stable picture, and the control state (intake, open questions, packets in flight) for everything moving. Both get the strongest models and room to reason. The other roles are scoped: the implementer works from one packet with shared project background, and the wiki compactor folds deltas into pages. Neither owns the project's coherence.

## The full loop

The two compactions are one structure seen from two sides, and they meet at the shaper.

```mermaid
flowchart LR
  Intake["Intake<br/>through the chief"] -->|compaction 1| Shaper["Shaper<br/>compacts + gates"]
  Shaper -->|packet| Go{"Go / no-go<br/>your judgment"}
  Go -->|go| Coding["Coding system<br/>reads approved work"]
  Go -->|no-go on the last live part| Intake
  Coding -->|merged PR| Merge["Record merge<br/>release waiting work"]
  Merge -->|in merge order| Completion["Completion packet<br/>you read it"]
  Completion -->|"delta (compaction 2)"| Wiki["Project wiki<br/>current state view"]
  Wiki -->|current state| Shaper
```

Compaction 1 turns intake into packets you approve. Compaction 2 turns merged work into the internal wiki the shaper and chief read.

## Other topics to consider later

These deserve their own treatment once the core above is solid:

- **Proactive proposals.** The shaper comes to the human with a work stream it thinks is reasonable, for approval. *(Note: likely just a policy tweak within the shaper.)*
- **Strategy forks.** Splitting off a research or planning task that returns with a work plan.
- **Formats.** The work packet, the completion packet with its delta, and the state view's schema. *(Note: figure out through building.)*
- **Execution modes.** When to run approved work serially and when orthogonal units can run in parallel. *(Note: implementation detail; start serial.)*
- **Review depth.** Matching how closely a change is reviewed to what it could break. *(Note: fairly orthogonal; revisit after real use.)*
- **Tooling.** Which intake store, shaper runtime, and coding system to use for each component.
