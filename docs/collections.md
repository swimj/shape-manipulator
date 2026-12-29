# Collect app entries in the sm Inbox

An app can offer developer notes, findings or other reports to one project's
sm instance. The mini makes every connection. Each entry becomes a pending
hand-in showing its collection and app origin. Justin reviews the text and files
as untrusted evidence. Delivery starts no work.

## Give the app a durable queue

Choose a permanent collection name and a permanent string ID for each entry.
sm recognizes a delivery by that pair, even after review. Keep IDs unique forever,
including after deletion, imports and restores. Keep the name when moving the app.
Use a new name for an independent list.

Store the entry before offering it. Wait for a screenshot to finish uploading,
but set a short deadline, for example one minute. Once that passes, offer the
entry with a note about the missing image. Freeze the content and file URLs when
ready. An older entry can become ready after a newer one has already been confirmed.

**Before enabling the collection**, stop any overlapping sender and mark
everything the old script already delivered as collected in the app. The first
read picks up everything still listed. sm cannot infer which hand-ins came
from another sender.

## Serve two routes and the files

Use HTTPS and a dedicated bearer scoped to reading this list and its files and
confirming its IDs. Check the `Authorization: Bearer <token>` header on every
request, including file GETs. Keep
credentials out of URLs, logs, responses and screenshots. Use direct responses
without redirects, compression, cookies or sign-in pages. Give every response
a correct length or use chunked transfer. Each exchange has a ten-second deadline.
Disable caching of the list.

### Read with `GET /sm/reports`

Return HTTP 200 and UTF-8 JSON. Take no position or query parameters. A GET
has no side effects. Return the oldest ready, unconfirmed entries first with
a stable tie-breaker. Stop at **20 entries or 1 MiB of encoded JSON**, whichever
comes first. Always return whole entries. Return `{"entries":[]}` when empty.

```json
{
  "entries": [
    {
      "id": "142",
      "at": "2026-12-28T21:14:03Z",
      "summary": "The photo disappears after I save",
      "body": "On the edit screen, tap **Save** and reopen the record.",
      "attachments": [
        {"url": "/notes/142.jpg", "type": "image/jpeg"}
      ]
    }
  ]
}
```

| Field | Contract |
| --- | --- |
| `id` | Nonblank, printable string, up to 128 characters. Compare exactly. |
| `at` | ISO 8601 date and time with seconds, optional 1–9 fractional digits and `Z` or a numeric offset such as `-05:00`. |
| `summary` | One nonblank printable line, up to 280 characters. |
| `body` | Nonblank text or Markdown without NUL, up to 256 KiB of decoded UTF-8 text. |
| `attachments` | Optional array. Each object has a direct `url` and a bare MIME `type` such as `image/png`. |

For a nonblank summary within the length limit, sm replaces each character
Python considers unprintable with `�` (U+FFFD). This includes line breaks,
control characters and some newer emoji. If the entry otherwise meets the
contract, sm keeps the body, timestamp and files as usual.

Serve nonempty bytes directly from a root-relative path or an absolute URL
on the exact same origin. sm sends the same token. Proxy storage bytes through
the app if needed. A redirect to a signed storage link will fail.

Allow **10 files, 10 MiB each, 32 MiB combined**. A body over 32 KiB uses one
slot and its full byte length for `full-text.txt`. sm keeps the beginning in
the hand-in and includes the complete text in that file. Leave room for any
missing-file notes. If they push the body past the limit, the same rule applies.

### Confirm with `POST /sm/reports/confirm`

Accept `Content-Type: application/json` and an explicit subset of saved IDs.

```json
{"ids":["141","143"]}
```

Mark just those IDs collected, even if 142 is still waiting. Make the update
durable and hide those entries from reads immediately before returning success.
Treat repeated confirmations as success. Return HTTP 204 with an empty body.
Keep confirmed entries for about 30 days. **Never clean up an uncollected
entry or its files.** A lost reply or a stopped collector can lead to another
read and confirm of an entry that sm has already saved.

## Connect the project

Commit a table like this alongside any read-only diagnostics in the project's
declaration file, for example `ops/diagnostics.toml`. Deploy the routes and
fetch the merged base on the mini with Chief's `chief_refresh`. sm reads the
last fetched `origin/<base_branch>` and accepts a regular TOML file up to 64 KiB.

```toml
[reports]
kind = "collection"
read = "/sm/reports"
confirm = "/sm/reports/confirm"
credential = "report_reader"
```

Start names with an ASCII letter and use up to 64 ASCII letters, digits,
hyphens or underscores. To keep the app address private, set `credential`
and use paths starting with a single `/`. sm takes the origin from that
credential's binding in the private `diagnostics.origins` table below.
Either route can also use an absolute URL such as `https://app.example.org/sm/reports`.
Both must resolve to distinct addresses on the same HTTPS origin.
Use a lowercase host and match explicit ports exactly. Full URLs must be printable ASCII,
up to 2048 characters, without userinfo, spaces, backslashes, queries or fragments.
Keep collection routes separate from diagnostics. Agents cannot call them
with the diagnostic tools, even before the collection is enabled.

Justin installs the bearer in `~/.shape-manipulator/<project>/diagnostic-tokens.toml`
on the mini using a private editor. Keep this file outside the repository, owned
by the current user, mode `0600`, with no links.

```toml
report_reader = "replace-in-private-editor"
```

Justin adds the following to the instance's private `config.toml`, preserving
any existing approvals. Each credential name belongs to only one origin.
For a list that needs no authentication, omit `credential`, use absolute URLs
for both routes and approve the origin with an empty list if it has no other credentials.

```toml
[diagnostics]
declaration = "ops/diagnostics.toml"
collections = ["reports"]

[diagnostics.origins]
"https://app.example.org" = ["report_reader"]
```

The name in `collections` switches collection on. Removing it stops requests.
Re-enable the same name to catch up. A commit alone cannot enable a new name.
Changes to an enabled table can change the paths on an approved origin, so
restrict the token's permissions in the app.

## Verify and recover

The per-instance LaunchAgent checks about every five minutes. Install it
with `sm -i <project> install-launchd` if needed. Run `sm -i <project> collect`
for a manual check. It can file and confirm real entries. Check the Inbox and
`sm -i <project> status` for the last successful check, latest saved entry and
current problem. Chief status also lists these under `collections`.

sm reads again after each confirmation, up to five pages per list, and stops
starting entries after three minutes. It retries failed reads and confirms on
the next check. A temporary file failure leaves the entry pending for up to
three checks while other IDs proceed. A missing, oversized, refused or persistently
failing file gets a note in the hand-in.

For a malformed entry with a usable ID, sm saves an explanation followed by
the summary and body in separate sections marked as untrusted app text.
It keeps string fields, replacing NUL and unpaired surrogates with `�`.
It skips downloads and notes any omitted files. If the brief exceeds 32 KiB,
sm keeps the beginning in the Inbox and attaches the complete brief as
`full-text.txt`, even when the body exceeds 256 KiB. Confirmation still
requires a successful save.

Fix unusable IDs in the app. sm leaves them unconfirmed, processes the rest
and reports the problem. Three consecutive failed checks produce one Inbox
notice. A clean check clears it.
