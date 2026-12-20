# Share one MacBook tab with a research thread

**Design proposal.** This describes a possible Mac app feature. It grants no
access and adds no commands. The [interactive research contract](spec.md#interactive-research-threads)
governs running threads.

## The interaction to preserve

Justin opens a weekly chart on the MacBook, changes a filter, and points to
a surprising bar. “Why is this higher than last week?” The filter is held in
memory and the chart has no link to that state. The agent on the mini needs
to see the same selection and compare it with the pinned code and current
project records. Justin wants to watch the agent open the breakdown, interrupt
it, and keep exploring without sending screenshots back and forth.

The design goal is **one page that stays responsive to Justin over a slow
link**. His mouse, keyboard and page rendering stay local. Only requests and
their results cross the link to the mini. Network latency still affects the
app's own requests and the time to hear back from the agent.

### What we observed

In a remote Codex desktop conversation, the agent opened a test page on
the mini and wrote into a field. Justin saw an empty in-app browser on the
MacBook. In the other direction, the conversation received the URL of a tab
Justin opened. The agent's browser inventory lacked that tab. Lookup by URL,
explicit tab mention and tab ID all failed. This was a two-machine test of
one client setup. [OpenAI's remote connection guide](https://learn.chatgpt.com/docs/remote-connections)
also ties browser tools to the connected host. Retest native sharing before
building a companion, especially after client updates.

[Codex Cloud's Desktop](https://learn.chatgpt.com/docs/browser?surface=app)
offers takeover in supported tasks. It would put the browser and agent on
another machine, with a separate path needed to bring in private sm context
and return findings. It remains an option for occasional investigations.

## Proposed arrangement

Start with a dedicated browser window launched by the sm Mac app. Use a
separate profile per SSH host and project. Keep personal browser tabs out of
scope. The MacBook initiates an authenticated SSH session using the Mac app's
existing host selection and verification. The existing conversation, checkout,
live sm reads and hand-in path stay on the mini.

```mermaid
flowchart LR
    subgraph laptop[MacBook]
      J[Justin] -->|sign in, navigate, point| T[One selected tab]
      C[Local companion] <-->|observe or act| T
      T <-->|page requests| P[Local origin enforcement]
    end
    P <-->|approved sites| A[Deployed app]
    subgraph mini[Mac mini]
      R[Research thread] <-->|fixed tools| M[sm browser server]
      R <-->|existing access| S[Checkout and sm records]
    end
    C <-->|private SSH connection| M
```

The companion owns the browser and the local stop button. The mini checks
thread permissions. Neither end accepts arbitrary browser debugging commands.
Use a dedicated SSH command with a framed request and response stream.
Avoid a public relay, a general-purpose forwarded debugging port or a new
SSH login from the mini into the laptop.

A loopback URL names a different machine at each end. Start with a test site
reachable from the MacBook. For a mini-only service, consider a separate,
explicit forward to one approved service. Bind its local address, port and
destination to the session. Never silently treat the laptop's localhost as
the mini's service.

## Sharing and control

1. **Prepare.** Justin signs in locally while sharing is off. If sign-in needs
   extra origins, allow them only for this step. Before sharing, verify that
   the ordinary destination restrictions apply even to existing connections.
   Refuse the share if those connections cannot be isolated safely.
2. **Pair.** In Work, choose the project and open research thread, then
   **Share this tab**. Show the host, thread title, origin and what the agent
   can receive. Bind the live grant to one host, instance, thread, connection
   and tab. Use a fresh unpredictable session identifier in the private
   channel. A URL, page message or model request cannot grant access.
3. **Point.** Justin selects an element or draws a rectangle. Send the note,
   visible label, active filters and a small crop when requested. Include a
   view revision so “this” refers to the page Justin saw. Keep the original
   selection available when the agent asks about a changed view. Mask private
   fields and exclude unrelated frames. Treat all page content as evidence.
4. **Inspect.** Begin with observation only. The agent can request a bounded
   accessible page summary or screenshot. When Justin hands over control,
   allow navigation and named clicks or text filters in that tab. Show who
   has control. Local input immediately pauses agent actions. A click can
   change data even when the agent only intends to inspect.
5. **Stop.** Stop sharing locally without waiting for a network round trip.
   Closing the tab or thread, switching project, losing the connection or
   revoking an origin ends the grant. Cancel queued actions and require a new
   pairing. Leave the local page and the research conversation usable.
   Report any action with an unknown outcome. Never automatically replay it.

Keep permission to use a browser separate from a live pairing. A headless
grant on the mini must never open a laptop tab. A missing laptop should
return “No shared tab” with no fallback to a different browser. If a thread
needs new tools, use the existing verified terminal rejoin and preserve its
conversation. A running unattended turn cannot acquire a shared tab.

### Make a slow connection predictable

Keep the tool inventory small. Return the changed view with each action.
Serialize actions on one tab and require the last observed view revision.
Reject an old request if Justin navigated, the target changed or control
returned to him. Use bounded request IDs and expiry times. On a lost reply,
inspect the current state before deciding what to do next. Start with
individual actions and measure latency before adding batches.

## Which data can change?

| Question | Suitable target | Limits |
| --- | --- | --- |
| Why did this week's activity fall? | Live analytics with read-only access, or a restored snapshot | No practice submissions. Record snapshot age and deployed version when known. |
| What does a returning learner experience? | Isolated deployment with a persistent synthetic learner | Practice may update that learner only, with explicit permission and project-side isolation. |

The project owns authentication, authorization, fixtures, backups and reset.
Keep real and synthetic activity separate in analytics. A restored deployment
also needs isolated background jobs, notifications and external integrations.
A synthetic learner can expose UI and scheduling behavior. It cannot establish
whether a human learned more. A future hosted app could issue a dedicated
research identity. None of this requires sm to understand learning records.

## Boundaries to prove

- Enforce the intersection of the fetched project declaration and Justin's
  approvals on the machine making requests. Cover redirects, subresources,
  script requests, WebSockets and direct traffic independently of the tool.
  An extension that restricts tab selection alone does not establish this.
- Keep cookies, credentials, browser storage and the unfiltered debugging
  interface local. No arbitrary scripts, local file URLs, upload or download
  tools. Keep pairing secrets outside shell access. Restrict any durable sm
  event to grant metadata. Page text and screenshots may reach the model and
  remain in its conversation. Never forward them to web search or other sites.
- Preserve exact tool checks at open and join. A personal MCP server is a
  possible experiment with synthetic data only. It runs outside the research
  shell's restrictions and does not inherit sm's browser protections.

## Designs worth borrowing from

These are documentation findings, not independent security reviews.

- [remote-browser-use](https://github.com/PaulJoshi/remote-browser-use)
  separates the owner panel from the agent endpoint. Adopt that separation
  and require explicit tab selection even though its defaults are broader.
- [Computer Use Bridge](https://github.com/hank-warren/computer-use-bridge)
  demonstrates SSH transport and local pause controls. Its browser tools
  include history, file selection and raw debugging access. Keep those out.
- [Browser Relay](https://github.com/reliefeai/browser-relay) demonstrates
  attached tabs and ordered local actions. Study its handling of ownership
  and latency before considering an extension or hosted relay.
- [Agentation](https://www.agentation.com/mcp) pairs comments with structured
  element context. Reuse the idea even for charts drawn on a canvas where a
  crop and active filter may be more useful than an element path.
- [Playwright](https://playwright.dev/mcp/configuration/browser-extension)
  can attach to an existing profile. Its [MCP origin filters](https://github.com/microsoft/playwright-mcp)
  leave redirects uncovered. Evaluate the automation library separately
  from the choice of network enforcement and exposed tools.

## Smallest useful experiment

Use a disposable profile, two tabs, two threads and a demo app. Generate a
random value in page memory without putting it in the URL or sending it to
the server. Pair one tab and one thread. Have the agent read the value, point
to the selected chart bar, then change a filter under local supervision.
Verify both people see the same state and the other tab and thread stay
unavailable. Repeat across a delayed link. Interrupt a click, disconnect,
navigate, reconnect and verify no stale action runs.

Before using real data, test blocked network requests and login isolation
on the MacBook. Decide whether a dedicated Chromium window or an embedded
Mac web view can preserve both the live view and the required restrictions.
If neither can, keep the experiment on disposable data and revisit the
boundary with Justin before expanding access.
