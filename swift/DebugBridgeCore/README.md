# DebugBridgeCore

This page is for a Swift developer who wants to add a debug channel to an app,
and for anyone who wants to know how this package relates to apple-kit. It
covers what the package does, its public API, how an app adopts it and how to
run its tests.

## What the package does

DebugBridgeCore is the logic of an on-device debug bridge. The bridge lets an
app send its log records and state snapshots to a backend you run, and lets
that backend send the app a few simple commands. It redacts common secret
patterns before a record is stored. It keeps records that have not been
uploaded in a journal file, so a crash or a failed upload does not lose them.

A bridge created with `DebugBridge(journal:identity:sessionID:)` and a journal
does the following:

- It redacts each record before storing it: bearer tokens, credentials in URLs
  and in `key=value` text, email addresses and long token-like strings. The
  [redaction table](#redaction-table) lists the rules.
- It stamps each record with the build (`b`, `v`, `sha`, `plat`), the session
  ID (`sid`) and a journal sequence number (`seq`).
- It writes each record to a file journal before `record` returns, and keeps it
  there until an upload of it succeeds. If the file cannot be written, records
  stay in memory and the next write tries again.
- When the journal is full, it discards the oldest records and counts them. The
  next upload reports the count in a `records_dropped` record.
- On `start()` it records `session_start`. If the previous session's last
  record was not `session_end`, it also records `previous_session_unclean`, or
  `previous_session_ended_in_background` when the `SessionMarker` your app saved
  for that session says it was in the background.
- It runs the commands `ping`, `dump_logs`, `snapshot_state`, `trigger_sync`
  and `set_flag` (see [Command format](#command-format)).

The package does not open network connections, read the system log, poll for
commands or save the app's state. It contains no backend address. Your app does
all of that, and passes its network code in through the `DebugTransport`
protocol.

The sources import only Foundation, so the package builds and tests on Linux.
`Package.swift` uses Swift tools 6.0 and sets a minimum of iOS 17 and macOS 13.
Linux ignores that platform list.

## How it relates to apple-kit

The `apple` CLI does not use this package. Nothing under `src/` imports or
builds it. The [Swift gate](../../docs/SWIFT-GATE.md) (`apple swift`) only
accepts packages under `apps/`, so it does not run on this package either:
`apple swift check` reports that it found no SwiftPM package. It ships with
apple-kit's source distribution as a standalone package.

It has the same split that apple-kit expects of an app: portable logic in a
package that builds and tests on Linux, and the Apple framework code
(networking, system log capture, UI) in the
[app target](../../docs/README.md#glossary) that depends on it.

## Public API

| Type | What it does |
|---|---|
| `DebugBridge` | The actor your app talks to. It records, uploads (`flush`), runs commands (`handle`) and reports `status()`. |
| `BridgeStatus` | Counts of buffered, pending and dropped records, flushes that failed in a row, and the time of the last successful flush. |
| `DebugTransport` | The protocol your network code implements: send records, a state snapshot or a command result, and pull pending commands. |
| `LogRecord` | One log line: time, level, category, message and string fields, with a deduplication key. |
| `LogRedactor` | Removes secrets and personal data from text and field values, then truncates them. |
| `LogJournal` | An actor that keeps records on disk as JSON lines until you acknowledge them. Sequence numbers start at 1 and never repeat within one journal file, even across reloads and compactions. |
| `JournaledRecord` | A record with the sequence number the journal gave it. |
| `JournalConfiguration` | The journal's limits: 2000 records and 1,000,000 bytes of record JSON by default. |
| `JournalLoadReport` | What `LogJournal.load()` found: unacknowledged records recovered, lines skipped as torn or unreadable, and the last sequence number. |
| `JournalStorage` | The protocol for the journal's bytes: read, append, and replace atomically. |
| `FileJournalStorage` | Journal storage in one file. A replace writes a temporary file and renames it over the journal. |
| `BuildIdentity` | Version, build number, Git SHA and platform, stamped on each record. |
| `SessionMarker` | The app state (`active`, `inactive` or `background`) your app last saved for a session. |
| `StateSnapshot` | Device ID, app version, build SHA, chosen config values, sync times and recent errors. `redacted()` returns a cleaned copy. |
| `DebugCommand` | The five commands the backend can send. |
| `CommandEnvelope` | A command with an ID, so the result can be matched to it. |
| `CommandResult` | The app's answer to one envelope: ID, success, optional detail and time. |
| `AuthBackoff` | The wait between command polls after the backend rejects the app's token. |
| `RingBuffer` | A fixed-capacity buffer that drops its oldest element when full. `DebugBridge` uses it for its in-memory buffer. |

Other types in the sources, such as `RedactionScanner` and `JournalCore`, are
internal.

### How AuthBackoff behaves

`AuthBackoff` is a plain value with no I/O. `DebugBridge` does not use it. Your
app applies it in its own command-poll loop:

1. Call `recordAuthFailure()` when the backend rejects the token (HTTP 401).
2. Call `recordSuccess()` after a request succeeds. This resets the count.
3. Wait `delay` seconds before the next poll.

With the defaults (`base` 20, `threshold` 3, `cap` 1800), `delay` is 20 seconds
until the third failure in a row. From then on `needsRepair` is true, so your
app can tell the user the device must be paired again. The delay is 40 seconds
after the third failure and doubles with each further failure, up to 1800
seconds from the ninth.

## Adopt it in an app

This repository has no `Package.swift` at its root, so add the package as a
local dependency, for example `.package(path: "../apple-kit/swift/DebugBridgeCore")`.
Then depend on the `DebugBridgeCore` product from the target that uses it.

1. Implement `DebugTransport` with your networking code.
2. Create a `LogJournal` on a `FileJournalStorage` whose file is in a directory
   your app owns. Set attributes such as "excluded from backup" on that
   directory, not on the file, because each compaction replaces the file.
3. Create the bridge with the journal, a `BuildIdentity`, a new session ID and
   the `SessionMarker` your app saved last time, if it has one.
4. Call `start()` once.
5. Call `record` for each log line. Call `flush(using:)` when you want to
   upload.
6. Poll `pullCommands()` on your transport, pass each envelope to `handle`, and
   send the result back.
7. Save a `SessionMarker` when the app changes state. Call `markCleanExit()`
   when you observe the process ending normally.

```swift
import DebugBridgeCore

let journal = LogJournal(storage: FileJournalStorage(url: journalURL))
let bridge = DebugBridge(
    journal: journal,
    identity: BuildIdentity(version: "1.4.0", build: "212", sha: nil, platform: "ios"),
    sessionID: UUID().uuidString,
    previousSession: savedMarker   // the SessionMarker saved last time, or nil
)
await bridge.start()
await bridge.record(level: "info", category: "sync", message: "token=abc123 refreshed")
try await bridge.flush(using: transport)

for envelope in try await transport.pullCommands() {
    let result = await bridge.handle(
        envelope,
        using: transport,
        stateProvider: { currentSnapshot() },
        syncTrigger: { domain in await runSync(domain) },
        flagSetter: { name, value in setFlag(name, value) }
    )
    try await transport.send(result: result)
}
```

`journalURL`, `savedMarker`, `transport` and the three functions in the
closures are your app's own code. `runSync` returns `Bool`. The closures are
`@Sendable`, and `stateProvider` and `flagSetter` are synchronous, so they
cannot call main-actor code directly.

The recorded message reaches the transport as `token=[redacted] refreshed`,
with `b`, `v`, `plat`, `sid` and `seq` in its fields.

With a journal, a flush sends records oldest first, in batches of at most 200.
It acknowledges each batch only after `send(records:)` returns. On the first
failure it stops and rethrows the error, and nothing unsent is lost. A second
flush called while one is running returns at once.

**`DebugBridge(capacity:)` does not redact or stamp records.** It keeps them in
memory only, and `start()` and `markCleanExit()` do nothing. Use
`DebugBridge(journal:identity:sessionID:)` for real logs. If you pass it
`journal: nil`, it still redacts and stamps records, but it keeps them in memory
only and adds no `seq`.

## Command format

Each command is a JSON object with a `type` field. An envelope wraps it with an
ID:

```json
{"id":"1","command":{"type":"set_flag","name":"verbose","value":true}}
```

| `type` | What `handle` does |
|---|---|
| `ping` | Returns success with the detail `pong`. |
| `dump_logs` | Sends the in-memory buffer through `send(records:)`. |
| `snapshot_state` | Calls your `stateProvider`, applies `redacted()` and sends the snapshot. |
| `trigger_sync` | Calls your `syncTrigger` with the optional `domain`. Its return value is the result. |
| `set_flag` | Calls your `flagSetter` with `name` and `value`. |

`StateSnapshot.redacted()` replaces a config value with `<redacted>` when its
key contains `token`, `secret`, `key`, `password` or `authorization`, or is a
key the redactor treats as secret. It runs the other config values and every
error string through the standard redactor.

## Redaction table

`LogRedactor` applies these rules to a message and to each field value. Matching
ignores case.

| Input | Output |
|---|---|
| `Bearer <token>` | `Bearer [redacted]` |
| Unquoted `Authorization:` or `Cookie:` value | `[redacted]` to the end of the line |
| URL user and password | `https://[redacted]@host/path` |
| URL query or fragment | `?[redacted]` or `#[redacted]` |
| Value of a secret key in `key=value`, `key: value` or JSON | `[redacted]` |
| Email address with a dotted domain | `[email]` |
| 32 or more letters, digits, `-` or `_` in a row | `[redacted:<length>]` |

A key is secret when it contains `token`, `secret`, `password`, `passwd`,
`apikey`, `api_key`, `api-key`, `authorization`, `cookie` or `signature`,
starts with `x-amz-` or `x_amz_`, or has `sig` as a whole part (so `signal` is
kept). In a field dictionary, a secret key's whole value becomes `[redacted]`.

The long-run rule keeps UUIDs, HealthKit type identifiers and any exact string
you pass in `allowlistedIdentifiers`. After redaction, text longer than the
limit (2000 characters for a message, 500 for a field value by default) is cut
and ends in `…[+N]`, where N is the number of characters removed. Redacting
text twice gives the same result as redacting it once.

To change the limits or add allowlisted identifiers, create
`LogRedactor(maxMessageLength:maxFieldLength:allowlistedIdentifiers:)` and pass
it to the bridge as `redactor:`.

## Run the tests

From the apple-kit checkout, with Swift 6 installed:

```sh
cd swift/DebugBridgeCore
swift test
```

Without a native Swift toolchain, run the tests in Docker:

```sh
cd swift/DebugBridgeCore
docker run --rm -v "$PWD":/pkg -w /pkg swift:6.0 swift test
```

Either way, XCTest should print
`Executed 118 tests, with 0 failures (0 unexpected)`. A Swift Testing line
follows and reports 0 tests, because the package has only XCTest tests. Build
products go to `.build/` in the package directory, which Git ignores.
