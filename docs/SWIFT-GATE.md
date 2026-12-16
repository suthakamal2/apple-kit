# Check, build and test Swift packages

The Swift gate is the set of checks behind `apple swift check` and
`apple swift all`. This page tells you what the gate rejects, how to read a
rejection and how it picks a Swift toolchain.

`apple swift check` reads your source files in Python and compiles nothing, so
it needs neither Swift nor Docker. `apple swift all` runs the same checks, then
builds the package and runs its tests.

The gate does more than run `swift test` in a container. Its static checks
reject code that a Linux build accepts, such as an Apple framework import
wrapped in `#if canImport` or a manifest switched back to Swift 5 mode. It also
caps the container's CPU and memory, and it reports every run as a
[receipt](README.md#glossary) with one of three
[exit codes](CONTRACT.md#exit-codes).

The examples below use a package made with `apple init demo --platforms ios`.
They set `KIT_APPLE_REMOTE=0` so that each command runs on the machine in front
of you. The [quick start](../README.md#try-the-cli) covers that setup.

## Which packages the gate looks at

The gate selects packages from directories that hold a `Package.swift` under
`apps/`. It searches `apps/**/Package.swift` and skips `.build` and `.swiftpm`
directories. `apps/` is resolved from the working directory, so run the commands
from the repository root. Set `SWIFT_REPO_ROOT` to use another root. The gate
does not read `apple.toml`.

List what the gate finds.

```sh
apple swift discover
```

You should see one path per package, such as `apps/demo/Core`. With no
packages, `discover` says so and still exits 0.

With no arguments, `check`, `build`, `test` and `all` cover every discovered
package. Pass one or more targets to narrow the run.

| Target you pass | Packages selected |
|---|---|
| A package directory, such as `apps/demo/Core` | That package |
| A directory above packages, such as `apps/demo` | Every package below it |
| A path inside a package, such as a source file | The nearest enclosing package |
| A bare name, such as `Core` | Every package whose directory has that name |

Overlapping targets select a package once. If any target matches no
discovered package, the whole run is blocked with exit 2, even when other
targets matched. Nothing is checked or built.

```text
error: no SwiftPM package found for 'apps/nope'
```

A run that finds no packages at all is blocked in the same way.

To leave a package out, set `SWIFT_GATE_EXCLUDE` to a comma-separated list of
package paths relative to the root, such as `apps/demo/Core`. Each entry must
match a package path exactly.

## What each check rejects

Every static check prints a heading, one line per finding with `file:line`, and
the marker that suppresses it. The output below is real and trimmed to the
package section.

### Apple-only imports

The Core package (`apps/<slug>/Core`) must build on Linux, so it cannot import
frameworks that exist only on Apple platforms. The gate holds a fixed list of
46 such modules, including `SwiftUI`, `UIKit`, `HealthKit` and `Combine`. It
scans every Swift file in `Sources/` and `Tests/`. `Foundation`, `Dispatch`,
`Darwin` and `Glibc` are not on the list.

The check also rejects a listed import inside `#if canImport`. Such a file
compiles on Linux, but it means platform logic has moved into the Core package.
That logic belongs in the app target.

```text
=== apps/demo/Core (static checks) ===
  ✗ Apple-only imports in a Linux/portable package:
      apps/demo/Core/Sources/DemoCore/Badge.swift:2  import SwiftUI
    (intentional? add a `// swift-ci: allow-import` comment)

FAIL — 1 package(s)
```

### Swift 5 settings in the manifest

The first non-blank line of `Package.swift` must declare
`// swift-tools-version:` 6.0 or newer. The check also rejects three settings
that weaken Swift 6 checking anywhere in the manifest:

- `.swiftLanguageMode(.v5)` on a target
- `.v5` in the package's `swiftLanguageModes` or `swiftLanguageVersions`
- `-strict-concurrency=minimal` or `-strict-concurrency=targeted`

```text
=== apps/demo/Core (static checks) ===
  ✗ Swift 6 manifest violations:
      apps/demo/Core/Package.swift:1  Package.swift must declare `// swift-tools-version: 6.0` (or newer)
      apps/demo/Core/Package.swift:14  Target explicitly downgraded to .swiftLanguageMode(.v5)
    (intentional? add a `// swift-ci: allow-swift5-mode` comment)

FAIL — 1 package(s)
```

When you run `check` or `all` with no targets, the gate also reads every
`Package.swift` and XcodeGen `project.yml` under `apps/` and `clients/`. A
`project.yml` must set `SWIFT_VERSION` to 6 or newer. It must not set
`SWIFT_STRICT_CONCURRENCY` to `minimal` or `targeted`. Those findings appear
under `=== repo manifests (Swift 6) ===`. This scan skips `Vendor/`
directories. It ignores `SWIFT_GATE_EXCLUDE`, so it can report a package that
you excluded from the rest of the gate.

### Synchronous `@MainActor` tests

In `Tests/`, the check rejects an XCTest method that is isolated to
`@MainActor` and is neither `async` nor `nonisolated`. The isolation can come
from the method or from its test class. The gate's own message says such a
method "will fail/skip on Linux".

```text
=== apps/demo/Core (static checks) ===
  ✗ Synchronous @MainActor test methods (fails on Linux):
      apps/demo/Core/Tests/DemoCoreTests/ScreenTests.swift:6  testTitle (must be async or nonisolated)
    (intentional? add a `// swift-ci: allow-sync-mainactor` comment)

FAIL — 1 package(s)
```

### Darwin C globals

The check rejects references to `vm_page_size` and `vm_kernel_page_size` in
`Sources/` and `Tests/`. The message gives the reason and names the
replacement.

```text
=== apps/demo/Core (static checks) ===
  ✗ Non-Sendable Darwin C globals:
      apps/demo/Core/Sources/DemoCore/Pages.swift:4  'vm_page_size' is non-Sendable/nonisolated-unsafe under Swift 6 on Darwin; use `host_page_size(mach_host_self(), &rawPageSize)`
    (intentional? add a `// swift-ci: allow-unsafe-c-global` comment)

FAIL — 1 package(s)
```

### Complexity ceiling

The gate measures the cyclomatic complexity of each function in `Sources/`. A
function starts at 1. Each `if`, `guard`, `for`, `while`, `repeat`, `case` and
`catch` adds 1, as does each `&&`, `||` and ternary. A function above the
ceiling of 15 is a hotspot.

**A hotspot is a warning by default, and the run still passes.**

```text
=== apps/demo/Core (static checks) ===
  ! Cyclomatic complexity hotspots (> 15, informational warning):
      apps/demo/Core/Sources/DemoCore/Grade.swift:1  grade (CC=17)
    (quarantine? add a `// swift-ci: allow-complexity` comment)
  ✓ import, manifest & test guards clean

PASS — 1 package(s)
```

Pass `--strict-complexity` to make a hotspot fail the run. The heading then
reads `(> 15, strict failure)` and the command exits 1. Pass `--max-cc N` to
change the ceiling. The gate prints the first 10 hotspots of a package.

## How to suppress a rule on one line

Each rule has a comment marker. A marker suppresses one finding and leaves the
rule in force everywhere else.

| Marker | What it allows and where to put it |
|---|---|
| `// swift-ci: allow-import` | An Apple-only import. Put it on the import line or the line before. |
| `// swift-ci: allow-swift5-mode` | A Swift 5 manifest setting. Put it on the setting's line or the line before. For the tools version, put it in the first three lines of `Package.swift`. |
| `// swift-ci: allow-sync-mainactor` | A synchronous `@MainActor` test. Put it on the `func` line, an attribute line or the line before the attributes. |
| `// swift-ci: allow-unsafe-c-global` | A Darwin C global. Put it on the reference's line or the line before. |
| `// swift-ci: allow-complexity` | A complexity hotspot. Put it on the line before the function, an attribute line or the signature. |

For example, this import passes the check.

```swift
import SwiftUI // swift-ci: allow-import
```

## How the toolchain is chosen

`apple swift build`, `apple swift test` and `apple swift all` need a Swift
toolchain. `build` runs `swift build`. `test` and `all` run `swift build`, then
`swift test`. A failed static check does not stop `all` from building, so one
run shows both kinds of problem.

The gate picks the toolchain in this order.

1. If `swift` is on `PATH`, the gate runs it directly.
2. Otherwise the gate runs the same commands in Docker with the image
   `swift:6.0`.

The package heading names the choice: `(native swift)` or
`(docker swift:6.0)`. A passing run in Docker looks like this.

```text
OK  swift all
  ✓ all                0.0s  PASS — 1 package(s)
  → /home/you/Library/Logs/apple-kit/20261216-022312-swift-all/receipt.json

=== apps/demo/Core (docker swift:6.0) ===
  ✓ import, manifest, complexity & test guards clean
  ✓ build+test (32.9s)

PASS — 1 package(s)
```

`--native` makes the gate run `swift` from `PATH` and never fall back to
Docker. `--docker` makes it use Docker even when `swift` is on `PATH`. On a
Mac, a native build tests the Mac toolchain, so use `--docker` there to test
Linux compatibility.

If the chosen tool is missing, the receipt is blocked and the command exits 2.
The output contains `swift/docker unavailable`. This run used `--native` on a
machine without Swift.

```text
FAIL  swift all
  ⊘ all                0.0s  FAIL — 1 package(s)
  → /home/you/Library/Logs/apple-kit/20261216-023539-swift-all/receipt.json

=== apps/demo/Core (native swift) ===
  ✓ import, manifest, complexity & test guards clean
  ✗ build+test (0.0s)
    | swift/docker unavailable: failed to run swift: [Errno 2] No such file or directory: 'swift'

FAIL — 1 package(s)
```

`⊘` marks a blocked stage. The text still says `FAIL` in the header and in the
summary line. Trust the `⊘` and the exit code, which is 2.

The container mounts the nearest ancestor directory named `apps` at `/apps`.
A package that depends on a path outside that directory cannot resolve it in
Docker.

These settings adjust the build.

| Setting | Effect |
|---|---|
| `--image IMAGE` or `SWIFT_IMAGE` | Docker image. The flag wins. Default `swift:6.0`. |
| `SWIFT_DOCKER_CPUS` | CPU limit for the container. Default `3`. |
| `SWIFT_DOCKER_MEMORY` | Memory limit for the container. Default `4g`. |
| `SWIFT_BUILD_JOBS` | Passed to `swift build` as `--jobs`. Unset by default. |
| `--step-timeout S` or `SWIFT_GATE_STEP_TIMEOUT` | Seconds allowed for each native command or each Docker run. The flag wins. Default 1200. A value that is not a number falls back to 1200. |

## Where build products go

The gate keeps build products out of your checkout when it can. It looks for a
scratch directory that is writable and has at least 1 GiB free, then passes it
to SwiftPM as `--scratch-path`.

| Setting | Effect |
|---|---|
| `KIT_SWIFT_SCRATCH_ROOT` | The only scratch root the gate tries when set. |
| `HOT_TMP` | When set, the gate tries `$HOT_TMP/swift-scratch` first. |
| No setting | The gate tries `/dev/shm/kit/swift-scratch`. |
| `--no-scratch-cache` or `KIT_SWIFT_NO_SCRATCH=1` | Turns scratch directories off. |
| `--cache-dir DIR` | Docker only. Uses `DIR` for build products instead of a scratch directory. |
| `FAST_TMP` | Docker only. Moves the fallback cache from `/tmp` to `$FAST_TMP`. |

Each package gets one subdirectory, named after its path under `apps/`. The
package `apps/demo/Core` builds in `demo-Core`.

**By default every clone and worktree of a repository shares one scratch
directory per package.** Set `KIT_SWIFT_SCRATCH_PER_TREE=1` when you build the
same package from several checkouts, so that each checkout gets its own.

When no scratch directory is usable, a native build writes to SwiftPM's usual
`.build` directory inside the package. A Docker build writes to
`/tmp/swiftci-cache/<hash>`, or to `$FAST_TMP/swiftci-cache/<hash>` when
`FAST_TMP` is set. If the gate cannot create that cache directory, the receipt
is blocked.

## Related commands

These commands share code with the gate but are not part of `check` or `all`.

### `apple swift complexity`

This command prints a complexity report for the paths you give it. It accepts
Swift files, directories and packages, and it defaults to `apps/`.

```sh
apple swift complexity apps/demo/Core
```

You should see a summary line and a ranked list of hotspots.

```text
=== Swift Cyclomatic Complexity (HOTSPOTS (1 > 15)) ===
  Files scanned: 3 | Functions: 5 | Max CC: 17 | Mean CC: 4.2 | P95 CC: 13.8
  Ranked hotspots exceeding CC <= 15:
     1. CC=17  apps/demo/Core/Sources/DemoCore/Grade.swift:1  grade
```

The complexity part of `check` and `all` measures `Sources/` only.
`apple swift complexity` on a package also measures `Tests/`. The command
exits 0 even with hotspots. Pass `--fail-over-ceiling` to exit 1 instead. A
path that does not exist prints a warning and is skipped.

### `apple swift boundaries`

This command enforces import and text rules that you supply. It has no rules
of its own.

```sh
apple swift boundaries --root . --require apps/demo/Core \
  --forbid-import SwiftUI
```

You should see `OK: packages passed boundary checks.` A violation exits 1 and
looks like this.

```text
FAIL: 1 package boundary violation(s) found:
  - [forbidden_import] apps/demo/Core/Sources/DemoCore/Badge.swift:1: Forbidden app-target import 'SwiftUI'
```

The command scans every `Package.swift` found under `--root`. It does not use
`apple swift discover`, and `SWIFT_GATE_EXCLUDE` does not apply. `--root`
defaults to `SWIFT_REPO_ROOT`, then to the working directory.

| Option | Effect |
|---|---|
| `--require NAME` | A package path relative to `--root` that must exist with a manifest, sources and tests. Repeatable. |
| `--forbid-import NAME` | An exact module name that no package file may import. Repeatable. |
| `--forbid-pattern REGEX` | A case-insensitive pattern tested against each line, comments and strings included. Repeatable. |

Without `--require`, the command checks every package it finds and passes when
it finds none. The `// swift-ci:` markers do not apply to this command. An
invalid pattern exits 2.

### `apple swift guard`

This command runs the manifest and Darwin C global checks across `apps/` and
`clients/` without selecting packages. It skips `Vendor/` and build
directories.

```sh
apple swift guard
```

You should see `✓ Swift 6 guards clean` when nothing is found.

Pass `--staged` or `--range RANGE` to check a Git diff instead of the whole
tree. In that mode the command checks the changed manifests and the added
lines of changed Swift files. It also does two things the full scan does not.

- It fails on a new `@unchecked Sendable`, `nonisolated(unsafe)` or
  `@preconcurrency` that has no comment on the same line or directly above
  it. The comment should say why the code is safe.
- It prints advisory findings about three Swift 6 concurrency patterns. They
  do not fail the command unless you pass `--strict-advisory`.

If `git diff` itself fails, for example outside a Git repository, the command
is blocked and exits 2.

## What the exit code means

The gate follows the [exit codes](CONTRACT.md#exit-codes) of every apple-kit
command. For the gate they mean the following.

| Exit | Cause in the Swift gate |
|---|---|
| `0` | Every selected package passed. |
| `1` | A static check, the build or a test failed, or a step timed out. |
| `2` | Blocked: no package matched, the toolchain is missing, the Docker cache could not be created or the `git diff` behind `apple swift guard` failed. |

With `--json`, the full text output is in the receipt's `context.stdout`. The
stage's `detail` holds only the last line.
