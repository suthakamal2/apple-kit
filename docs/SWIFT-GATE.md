# Check, build and test Swift packages

Run `apple swift` from the directory **containing** `apps/`. On Linux the CLI
[forwards to a Mac](REMOTE.md) by default. For local development or Linux CI,
set `KIT_APPLE_REMOTE=0`. The gate works without `apple.toml`.

Try this in an empty directory with `apple` installed. These commands use Python only.

```sh
export KIT_APPLE_REMOTE=0
apple init demo
apple swift discover
apple swift check apps/demo/Core --strict-complexity
```

Discovery should print `apps/demo/Core` and the check should report one passing package.
With Swift 6 or Docker available, run the build and unit tests too.

```sh
KIT_APPLE_REMOTE=0 apple swift all apps/demo/Core --json
```

## Choose a command

| Command | What runs | Needs Swift or Docker |
|---|---|---|
| `apple swift discover` | List eligible package paths under `apps/`. | No |
| `apple swift check` | Check imports, manifests, tests, unsafe C globals and complexity. | No |
| `apple swift build` | Run `swift build`. | Yes |
| `apple swift test` | Run `swift build`, then `swift test` if the build passed. | Yes |
| `apple swift all` | Run `check` and `test` for each selected package. A failed check still allows the build to run. | Yes |
| `apple swift complexity` | Report estimated cyclomatic complexity by function. | No |
| `apple swift guard` | Check Swift 6 migration rules across the repository or a Git diff. | No |
| `apple swift boundaries` | Enforce explicit package, import and text rules. | No |

### Select packages

`SWIFT_REPO_ROOT` sets the repository root, which defaults to the working directory.
[`swift_gate.py`](../src/apple_kit/swift_gate.py) discovers `apps/**/Package.swift`
in sorted order, skipping `.build` and `.swiftpm`. There are no built-in package exclusions.
Set `SWIFT_GATE_EXCLUDE` to comma-separated, repository-relative package directories,
e.g. `apps/demo/Interface,apps/demo/Vendor/BinaryDep`. Matches are exact.

The same selection rules apply to `check`, `build`, `test` and `all`.

- **Omit targets to run every discovered package.** A parent directory such as
  `apps` selects every package beneath it. An exact package path selects that package alone. Overlapping targets are deduplicated.
- A path inside a discovered package also selects it. A bare name such as `Core`
  selects every directory of that name if there is no direct path match.
- An unmatched target blocks the whole run, even if another target matched.
  Empty discovery blocks these four commands. `discover` itself succeeds with an empty list.

With no targets, `check` and `all` also audit non-vendored `Package.swift` and
`project.yml` files under `apps/` and `clients/`. That extra scan can include packages
excluded by `SWIFT_GATE_EXCLUDE`. The three analysis commands below also have their
own scope.

### Understand a failed check

- The import check scans Swift files in `Sources/` and `Tests/`. It flags Apple
  frameworks such as `SwiftUI`, `UIKit` and `HealthKit` even inside `#if canImport`.
  Keep platform code in the app target. `Foundation`, `Dispatch`, `Darwin` and
  `Glibc` are allowed.
- The gate expects `// swift-tools-version: 6.0` or newer and checks for Swift 5
  language settings, synchronous `@MainActor` XCTest methods and unsafe references
  to `vm_page_size` or `vm_kernel_page_size`.
- Functions over the complexity ceiling (default 15) produce warnings. Use
  `--strict-complexity` on `check` or `all` to fail on unsuppressed findings.
  `--max-cc N` changes the ceiling.

## Analyse a directory or diff

These examples use the same scaffold. Each command can run independently.

```sh
export KIT_APPLE_REMOTE=0
apple swift complexity apps/demo/Core --max-cc 15 --fail-over-ceiling
apple swift guard
apple swift boundaries --root apps/demo --require Core \
  --forbid-import UIKit --forbid-pattern 'example[.]invalid'
```

**Complexity** accepts Swift files, directories or packages. It scans `apps/` by
default and uses `Sources/` and `Tests/` when given a package. The report is advisory
unless you pass `--fail-over-ceiling`. A missing path produces a warning and can
leave you with an empty report.

**Guard** checks manifests and unsafe C globals in `apps/` and `clients/`, skipping
`Vendor/` and build directories. Use either `--staged` or `--range origin/main...HEAD`
to check a Git diff instead. Diff checks include concurrency rules.
`--strict-advisory` makes advisory findings fail the command.

**Boundaries** scans packages recursively from `--root` (default `SWIFT_REPO_ROOT`
or the working directory). Each `--require` selects a package path relative to that
root and requires a manifest, Swift sources and tests. Without `--require`, the
command scans all discovered packages and can pass with none. Repeat
`--forbid-import` for exact module names and `--forbid-pattern` for case-insensitive,
line-by-line regular expressions, including comments and strings. There are no
default forbidden imports or patterns. See [`boundaries.py`](../src/apple_kit/boundaries.py).

## Choose a build environment

The gate uses `swift` on `PATH` when available and otherwise tries Docker. Use
`--native` or `--docker` to choose explicitly. A native Mac build exercises the
Mac toolchain. To check Linux compatibility on a Mac, use `--docker`. The container
mounts the nearest ancestor named `apps` at `/apps`, so dependencies outside that
tree may be unavailable.

| Control | Behaviour |
|---|---|
| `--image IMAGE` | Overrides `SWIFT_IMAGE`. Default Docker image is `swift:6.0`. |
| `SWIFT_DOCKER_CPUS`, `SWIFT_DOCKER_MEMORY` | Docker limits, default `3` CPUs and `4g` memory. |
| `SWIFT_BUILD_JOBS` | Passes `--jobs` to SwiftPM. Leave unset for SwiftPM's own default. |
| `--step-timeout S` | Overrides `SWIFT_GATE_STEP_TIMEOUT` (default 1200 seconds). Applies per native command or per Docker run, which can include both build and test. |
| `--no-scratch-cache` | Disables automatic scratch directory selection. Equivalent to `KIT_SWIFT_NO_SCRATCH=1`. |
| `--cache-dir DIR` | Docker only. Overrides automatic scratch selection. Multiple packages get separate subdirectories. |

Automatic scratch selection looks for a writable location with at least 1 GiB free.
Set `KIT_SWIFT_SCRATCH_ROOT` to choose a root. Otherwise the gate tries
`$HOT_TMP/swift-scratch` when configured, then `/dev/shm/kit/swift-scratch`.
Without a scratch directory, native SwiftPM uses its normal build location and
Docker uses a per-package cache under `$FAST_TMP/swiftci-cache` or `/tmp/swiftci-cache`.

## Read the result

`--json` returns an [apple-kit receipt](CONTRACT.md). Use `exit_code` and
`stages[0].status` for automation. The full command output, including diagnostic
text, is in `context.stdout`. For example, the paths from `discover` are plain text
in that field. A stage's `detail` may show just the final summary.

| Exit | Meaning |
|---|---|
| `0` | Passed. See the scope notes above for commands that allow empty results. |
| `1` | Failed. Examples include lint findings, compilation errors, failed tests, timeouts and a Docker process exiting with an error. |
| `2` | Blocked. Check for unmatched packages, a missing executable (`swift/docker unavailable`), an unwritable Docker cache, an invalid regular expression or a failed Git diff. CLI usage errors also exit 2 and have no receipt. |

## Test apple-kit's own Swift package

`swift/DebugBridgeCore` sits outside `apps/`. From the apple-kit checkout, use
SwiftPM directly with Swift 6.

```sh
swift build --package-path swift/DebugBridgeCore
swift test --package-path swift/DebugBridgeCore
```
