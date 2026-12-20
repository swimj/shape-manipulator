# Inspect a deployed app from a research thread

Use this for rendered pages and UI questions on the mini. **A click or a filter
can change real data.** sm restricts destinations. It cannot tell which actions
are safe inside the app. Prefer a read-only or isolated deployment. Use a URL the mini can reach
without signing in. Never weaken login requirements to enable inspection. Pick
data you are comfortable showing to the model and saving in its conversation.
For a read-only HTTP endpoint see [app diagnostics](diagnostics.md).

## 1. Declare the sites in the project

Commit a file such as `ops/browser.toml` on the base branch. Choose a
landing page. Include any script, API, font or image origins the app needs.

```toml
start = "https://app.example.org/analytics"
origins = ["https://app.example.org", "https://static.example.org"]
```

Use HTTPS with lowercase hosts. Omit default ports. Use an explicit port for
any other port. HTTP is allowed only on `127.0.0.1` or `[::1]`. Use no wildcards,
credentials, query strings or fragments. Only `start` takes a path.
Each origin covers **all paths** and the corresponding WebSocket service.

## 2. Approve the origins on the mini

Ask the chief to run `chief_refresh` to fetch the merged base. Review the file.
Edit the instance's private `~/.shape-manipulator/<project>/config.toml` yourself.
Approve only the origins you trust.

```toml
[browser]
declaration = "ops/browser.toml"
origins = ["https://app.example.org", "https://static.example.org"]
```

sm allows only origins that appear in both files at the last fetch and current
approval check. If a page is missing something, review the blocked origins
in the tool result. Add only necessary, trusted origins to both files.
Removing an instance approval stops active browser sessions.

## 3. Install the browser on the mini

Run this as the user who runs sm. Use the Playwright version in sm’s lockfile.

```sh
uvx --from playwright==1.66.1 playwright install --only-shell chromium
```

Each connection gets a fresh headless browser. sm never imports a login or
saves a profile for the next session. If the app requires sign-in, use a
suitable test deployment. Service workers, popups and downloads are disabled.

## 4. Ask for the browser

Tell the chief “Open a research thread and look at the deployed analytics page.”
This grants the browser immediately, including the unattended turn. Or run the following with your project name in place of `demo`.

```sh
sm -i demo research-thread open "Analytics" --browser --framing-file question.md
```

For an existing thread, ask the chief to enable the browser or run
`sm -i demo research-thread browser <id>`. Exit any current session and use
`sm -i demo research-thread join <id>` in a terminal. The conversation stays intact.
The agent can read the page, click named controls, fill filters and save viewport
screenshots in scratch. Save any screenshots you want before closing the thread.
Closing stops its browser and removes scratch.

sm runs Playwright and Chromium under one macOS Seatbelt policy, with a local
proxy as the only network exit. Chromium helpers share this policy because
macOS can reject a nested sandbox. This gives renderers more access inside
the worker than Chromium's separate renderer sandbox would. Only approve
sites you trust. The proxy terminates HTTPS locally with a temporary key
trusted only by this browser and verifies the site's certificate separately.
No system certificate or personal browser profile is required.
