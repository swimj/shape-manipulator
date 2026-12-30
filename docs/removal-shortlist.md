# What can come out of sm?

**Done** — Items 1, 2 and 4–8 are removed. Item 3 is also complete.
The original numbers below keep the remaining recommendations easy to reference.

1. Removed the one-time hold review. Ordinary waits and deadline repair remain.
2. Removed live Terminal turns. Both Chief chats catch up on the next message.
3. Shortened AGENTS.md and kept the Mac details in the spec.
4. Removed the custom notification command. Inbox and banners remain.
5. Removed shaper read measurements. Spend still reports costs and tokens.
6. Removed the detached host timeout.
7. Linked the setup guides from the Chief prompt without repeating the walkthroughs.
8. Removed bulk cleanup of copied defaults. Saved values and individual resets remain.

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
