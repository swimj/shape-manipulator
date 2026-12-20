# Inspect a signed-in app from a research thread

Use this for rendered pages and UI questions on the mini. **A click or a filter
can change real data.** sm restricts destinations. It cannot tell which actions
are safe inside the app. Use a dedicated view-only account when possible. Pick
data you are comfortable showing to the model and saving in its conversation.
For a read-only HTTP endpoint see [app diagnostics](diagnostics.md).

## 1. Declare the sites in the project

Commit a file such as `ops/browser.toml` on the base branch. Use a protected
landing page. Include any script, API, font or image origins the app needs.

```toml
start = "https://app.example.org/analytics"
origins = ["https://app.example.org", "https://static.example.org"]
sign_in_origins = ["https://login.example.org"]
```

Use HTTPS with lowercase hosts. Omit default ports. Use an explicit port for
any other port. HTTP is allowed only on `127.0.0.1` or `[::1]`. Use no wildcards,
credentials, query strings or fragments. Only `start` takes a path.
Each origin covers **all paths** and the corresponding WebSocket service.
Use the optional `sign_in_origins` only for sites needed during manual sign-in.

## 2. Approve the origins on the mini

Ask the chief to run `chief_refresh` to fetch the merged base. Review the file.
Edit the instance's private `~/.shape-manipulator/<project>/config.toml` yourself.
Approve only the origins you trust.

```toml
[browser]
declaration = "ops/browser.toml"
origins = ["https://app.example.org", "https://static.example.org"]
sign_in_origins = ["https://login.example.org"]
```

sm checks each list separately against the last fetched base. Keep the lists
disjoint. If a page is missing something, check the blocked origins in the
terminal or tool result. Review each before adding it to both files. Remove
an approval to cut off access. Close open browser threads when revoking a login.

## 3. Sign in once

In a terminal on the mini, install the matching Playwright browser and open
the sign-in window. Substitute your instance name for `demo`.

```sh
uvx --from playwright==1.66.1 playwright install --no-shell chromium
sm -i demo research-thread sign-in
```

Sign in in that window. Return to the app, leave the window open and press
Return in the terminal. Type `q` and Return to cancel. Never paste a password
or cookie into a command or chat. sm saves app cookies, local storage and
IndexedDB in the instance's private `mcp-browser.json`. Protect this file like
a password. Threads load independent copies. If the login expires, run the
sign-in command again, then navigate again. Apps that depend on session
storage, service workers or device checks may require another way to inspect them.

## 4. Ask for the browser

Tell the chief “Open a research thread and look at the deployed analytics page.”
This grants the browser immediately, including the unattended turn. Or run

```sh
sm -i demo research-thread open "Analytics" --browser --framing-file question.md
```

For an existing thread, ask the chief to enable the browser or run
`sm -i demo research-thread browser <id>`. Exit any current session and use
`sm -i demo research-thread join <id>` in a terminal. The conversation stays intact.
The agent can read the page, click named controls, fill filters and save viewport
screenshots in scratch. Save any screenshots you want before closing the thread.
Closing stops its browser and keeps the sign-in.

sm runs Playwright and Chromium under one macOS Seatbelt policy, with a local
proxy as the only network exit. Chromium helpers share this policy because
macOS can reject a nested sandbox. This gives renderers more access inside
the worker than Chromium's separate renderer sandbox would. Only approve
sites you trust. The proxy terminates HTTPS locally with a temporary key
trusted only by this browser and verifies the site's certificate separately.
No system certificate or personal browser profile is required.
