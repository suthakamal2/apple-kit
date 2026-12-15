# DebugBridgeCore

The portable, Foundation-only core of an on-device debug bridge. The bridge
captures log records and state snapshots and streams them to a backend over its
own connection, and executes simple commands pulled from that backend. It is
deliberately free of platform-specific frameworks, so it builds and
unit-tests on Linux unchanged; the platform-bound pieces (networking, OS log
capture, UI) live in the consuming app's Shell target and depend on this
package for all logic.

## Public types

- `LogRecord` — a single log line: timestamp, level, category, message and
  structured string fields, with a stable deduplication key.
- `LogRedactor` — redacts bearer tokens, credentials in URLs, e-mail
  addresses and application-supplied identifiers in text and field
  dictionaries.
- `LogJournal` / `JournaledRecord` — a durable, on-disk, sequence-numbered
  journal bounded by `JournalConfiguration` (max records / max bytes), with
  pending-record replay and client acknowledgement. Backed by
  `JournalStorage` (`FileJournalStorage` for on-disk persistence).
- `DebugCommand` / `CommandEnvelope` / `CommandResult` — JSON-coded command
  routing from the backend to the bridge.
- `DebugBridge` — the actor that owns the in-memory ring buffer, journaling,
  redaction, transport flushing and command handling; `BridgeStatus` reports
  buffer, pending, dropped and flush-health counters. Health backoff for
  failing connections is modelled by `AuthBackoff`.
- `DebugTransport` — the protocol injecting the actual network transport;
  this package never opens a connection itself.
- `StateSnapshot` / `BuildIdentity` / `SessionMarker` — device-state reporting
  with built-in redaction. `RingBuffer` is a bounded internal buffer.

Internal (not API): `RedactionScanner` (the matching engine used by
`LogRedactor`) and `RingBuffer`.

## Building and testing

```sh
cd swift/DebugBridgeCore
swift build
swift test
```

Note: Linux ignores `platforms:` entirely, so the package builds and tests
there unchanged.

## Configuration

The backend endpoint, hostnames and bundle identifiers are supplied by the
consuming app through configuration (typically exact public identifiers
passed to `LogRedactor` at startup), not by this package. This package
contains no endpoints, hostnames or bundle identifiers of its own.
