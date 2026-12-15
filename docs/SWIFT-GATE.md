# The Swift gate (`apple swift`)

The `swift` group ([`src/apple_kit/swift_gate.py`](../src/apple_kit/swift_gate.py)) is the
Linux build/test/lint gate for portable SwiftPM packages: **`swift check`** (lint Apple-only
framework imports and Swift guards, no build), **`swift build`**, **`swift test`**
(swift build + test), **`swift all`** (check + build + test, the CI gate), plus four analysis
verbs that need no Swift toolchain at all: **`swift discover`**, **`swift complexity`**,
**`swift guard`** and **`swift boundaries`** (forbidden imports/text rules). This file
states exactly how the gate decides what to build and what "blocked" means.

## Package discovery: empty by default

The gate has **no knowledge of any particular repository**. The built-in package sets are
empty at source:

- `APPLE_ONLY_PACKAGES`, `VENDOR_EXCLUDED_PACKAGES`, `HYBRID_APPLE_PACKAGES` — all empty.
- The excluded set actually used is `LINUX_EXCLUDED_PACKAGES = (those three empty sets) ∪
  {paths named in `SWIFT_GATE_EXCLUDE`}`.

So out of the box every gate verb operates on **every SwiftPM package it discovers** under
`apps/` of the resolved repo root (`discover` lists them; with `--json` the CLI still
prints the receipt with the list as plain text inside `context.stdout`, not the list as
JSON).
You shape that with flags and environment, never by editing the module:

| control | effect |
|---|---|
| `SWIFT_REPO_ROOT` | repo root the gate resolves packages against (**default: the current working directory** at import time) |
| `SWIFT_GATE_EXCLUDE` | comma-separated repo-relative package paths the Linux gate must skip, e.g. `apps/ios/AppUI,apps/ios/Vendor/BinaryDep` |
| positional `packages ...` | per-invocation: only the named package directories (or any path inside one); none given = all discovered, minus excludes |
| `--require NAME` / `--forbid-import NAME` / `--forbid-pattern REGEX` (boundaries) | boundary rules, each repeatable |

The gate's import lint flags Apple-only frameworks (`SwiftUI`, `UIKit`, `AppKit`, `WatchKit`,
`ARKit`, `HealthKit`, …) — a package that builds on Linux is by definition the portable
layer, so such an import belongs in the Mac-only Shell target. Deliberately *not* flagged:
`Darwin`, `Glibc`, `Foundation`, `Dispatch` — guarding a Darwin-only call behind
`#if canImport(Darwin)` is the portable pattern, and guarded Apple-framework code is still
reported because the logic leaked into the core.

## Toolchain selection (native vs docker), and exit 2

Per build/test/check invocation the gate picks an execution plan:

- runs `swift` **natively** when it is on `PATH` (e.g. inside a `swift:6.0` CI container, or
  a Mac with Xcode's toolchain on PATH);
- otherwise wraps each package step in **`docker run`** with the gate image;
- `--native` forces the native swift (no docker), `--docker` forces docker (ignoring native
  swift), and `--image IMAGE` overrides the image (`--image` default `swift:6.0`, itself
  overridable through the `SWIFT_IMAGE` environment variable);
- docker runs are capped so one runaway build cannot starve the host: `SWIFT_DOCKER_CPUS`
  (default `3`), `SWIFT_DOCKER_MEMORY` (default `4g`); `SWIFT_BUILD_JOBS` caps parallel
  `swift-frontend` processes (unset keeps SwiftPM's default of one per core).

**`blocked` (exit 2)** means the gate could not run, and the stage's detail names why. The
most common cause is an *environmental problem the gate diagnosed itself*: the verb could
not run at all because there is **no usable Swift toolchain** — neither a native `swift` on
PATH nor a working `docker`. That cause's detail contains the fixed phrase
`swift/docker unavailable` followed by the underlying error. Install one of the two and
re-run. Other causes exist too: `boundaries --forbid-pattern` with an invalid regular
expression and `guard --range` with an invalid git range also exit 2 with their own detail
text (`invalid --forbid-pattern: …`, a `git diff failed: …` message). A compile error in
your package is a **failure (exit 1)**, never blocked — even if its message happens to
contain the word "unavailable".

The same distinction is visible in the receipt: the group maps each verb's return code onto
a stage status (`rc 0` → passed, `rc 2` or the unavailable phrase → blocked, anything else →
failed) and keeps the verb's captured output in the receipt `context.stdout`.

## Caching and timeouts

| flag / env | effect |
|---|---|
| `--cache-dir DIR` | persistent build cache directory (overrides the default `$FAST_TMP/swiftci-cache/<sha1>`, falling back to `/tmp/swiftci-cache/<sha1>` when `$FAST_TMP` is unset) |
| `--step-timeout S` | per-step wall-clock timeout in seconds (default: 1200, or `SWIFT_GATE_STEP_TIMEOUT` when set) |
| `--no-scratch-cache` | disable the RAM-disk scratch cache (the `--scratch-path` mechanism that keeps root-owned `.build` data out of the mounted source tree) |
| `--max-cc N` | cyclomatic complexity ceiling (default 15) |
| `--strict-complexity` (check verbs) | fail `check` when any Swift function exceeds `--max-cc` |
| `--fail-over-ceiling` (complexity) | exit non-zero if any unsuppressed function exceeds `--max-cc` |

## The other verbs

- **`swift discover [--json]`** — list discovered SwiftPM packages (respects
  `SWIFT_REPO_ROOT` and `SWIFT_GATE_EXCLUDE`).
- **`swift complexity [PATH ...] [--max-cc N] [--json] [--fail-over-ceiling]`** — scan Swift
  files or directories for complexity hotspots; no toolchain needed.
- **`swift guard [--staged | --range R] [--strict-advisory] [--json]`** — run the Swift 6
  manifest, unsafe-C-global and diff concurrency guards over the current working tree
  (`--staged` for the staged diff, `--range` for a git range such as `origin/main...HEAD`;
  the two are mutually exclusive). `--strict-advisory` makes advisory findings exit
  non-zero too.
- **`swift boundaries [--root DIR] [--require NAME] [--forbid-import NAME]
  [--forbid-pattern REGEX] [--json]`** — check package boundary hygiene: a `--require`
  package must exist and pass, sources/tests must not import a `--forbid-import` module or
  contain a `--forbid-pattern` match (case-insensitive). No Swift toolchain needed.

## Checking this repository's Swift package

There is no hosted CI. Run `swift build` and `swift test` in `swift/DebugBridgeCore`, natively
or inside a `swift:6.0` container (the native-swift path, no docker). The toolchain is the same one
`swift check/build/test/all` would pick there.
