# What can come out of sm?

**I'd take the first three.** They retire a migration, a second way to wake
the Chief and a second copy of Mac behavior. The rest depend more on which
conveniences you still use.

Ranked by simplicity gained for what you'd give up. I checked one project's
first 6,332 events (Nov 27–Dec 30 UTC), 1,297 runs and current settings.
That covers 298 merges. Settings show today's choices only. The log can't
tell me which reports you read or what other projects rely on. Sizes are
rough deletion estimates. Keep old events readable and replayable throughout.

1. **Retire the one-time review of parked ideas.** When holds learned to
   wait for work, [#233](https://github.com/swimj/shape-manipulator/pull/233)
   let the shaper convert old reminders without moving their dates. One
   request appeared here on Dec 19, followed by 374 shaper input records. The review
   only appears before the shaper passes that request. Once each project's
   pass is done, drop the text exceptions, special tool argument, checks,
   prompt and upgrade cases (about 100 lines). A late upgrade would miss
   automatic suggestions. Keep deadline repair and ordinary waits.

2. **Stop project events starting Terminal Chief turns.** This opt-in
   channel brings news while you're away from the keyboard. It's off here.
   [#262](https://github.com/swimj/shape-manipulator/pull/262) already
   catches both chats up on your next message. Drop the special protocol
   handshake, live stream, switching rules and roughly five channel tests
   (around 300 lines). You lose unsolicited Terminal reactions between
   messages. Timed checks and the Mac Inbox remain.

3. **Cut the Mac behavior manual from AGENTS.md.** It puts details in
   front of every coding agent. The Mac section alone runs 4,500 words.
   Both it and [the spec](spec.md#native-mac-client) spell out polling,
   reconnects and refresh intervals. Keep the spec link, safety rules and
   unique build or test instructions. Drop several thousand repeated words.
   Mac contributors would have to follow the link. I can't measure how
   often having both copies helps.

4. **Drop the custom notification command** if no project sends alerts
   this way. It runs an outside program for blocked work, check-ins, failed
   checks and service trouble. Disabled here despite 11 blocked runs.
   The Inbox shows work needing attention, but won't deliver to your own
   destination. Give up that extra reach and lose the command runner,
   six calls and configuration handling (dozens of lines).

5. **Stop recording the size of each shaper read.** The spend report uses
   these counts to explain expensive passes. They account for 612 events,
   nearly one in ten, including repeated wiki reads. They count entries
   and bytes, a rough proxy for tokens. Unless you use that table, drop
   the recording, special filtering, query and table (roughly 50 lines
   plus tests). You keep run costs but lose the input breakdown. Event
   volume alone says little about speed.

6. **Retire the detached Chief shutdown timer** if every project wants
   continuous chat. It frees resources and denies pending approvals on
   expiry. It's off here. [#319](https://github.com/swimj/shape-manipulator/pull/319)
   made staying up the default and retained saved timeouts. Drop expiry,
   its setting and timer cases (dozens of lines). You'd have to use Stop
   to reclaim resources. Unanswered approvals would stay pending.

7. **Trim first-time setup from the Chief prompt.** About 500 words walk
   through diagnostics, collections and local service setup in every
   project. The prompt already links the [diagnostics](diagnostics.md),
   [collection](collections.md) and [service](service.md) guides.
   Drop a few hundred procedural words. Keep permissions, private settings
   boundaries and everyday operation. Setup may take an extra lookup and
   linked guides may be unavailable offline. Setup frequency is unknown.

8. **Retire the saved-default cleanup command after reviewing old installs.**
   It finds settings copied by old installers. The read-only preview still
   found two retired keys here, so use it first. New installs inherit
   defaults and individual resets exist ([#281](https://github.com/swimj/shape-manipulator/pull/281)).
   Then drop the historical value list, upgrade reminder, command and
   dedicated tests (about 180 lines). You lose bulk discovery of old pins.
   Leave saved choices untouched.

9. **Drop XML-only test timing reports** unless you import outside results.
   The reader even guesses JavaScript filenames for Playwright.
   [sm's timing runs](test-time.md) record pytest phases directly.
   Remove about 30 parser lines and two XML-only tests. Keep XML output.
   You lose replay of bare JUnit files and records missing phase data.
   I found tests for both formats but no measure of outside use.

10. **Remove the Mac Work timing harness** if latency tuning is finished.
    Two scripts simulate slow connections and time changes through screen
    layout. They earned their keep twice, in #360 and #370. The
    [published comparison](mac-work-latency.md) shows buffered updates
    improving from 8.33 to 2.04 seconds. Removing 539 lines costs an easy
    repeat of that experiment against current clients. I'd keep them while
    tuning continues.

**Keep the slow recovery and Git tests.** The [timing study](test-time.md)
saved 186 seconds by sharing Swift builds. Silent connections still need
real waiting to expose missed updates. Similar-looking Git cases protect
different histories, including another writer's push. A quick fix on main
can't recover lost work reliably.
