# apple-kit

**Build and test your app's Swift core on Linux. Use a Mac when you need Xcode.**

apple-kit is a command-line tool, `apple`, for developers and coding agents who
build Apple apps and cannot always have the Mac to themselves. Put the
app's logic in a portable Swift package and build and test every change to it
on Linux. When you need Apple's SDKs, the same CLI runs Xcode, the simulator
and devices on a Mac over SSH. Each command that does work records its result
in a receipt, and `--json` prints it as JSON for a script or an agent to read. apple-kit wraps `xcodebuild`,
`simctl` and `devicectl`. It does not replace Xcode.

![Linux checks, builds and tests the Swift package that holds the app logic. Commands for app builds, signing, simulators and devices go over SSH to a Mac with Xcode, and commands on both sides return a JSON receipt and an exit code: 0 passed, 1 failed, 2 blocked.](docs/workflow.svg)

[Try the CLI](#try-the-cli) · [Run the iPhone example](examples/tick/) ·
[Connect a Mac](docs/REMOTE.md) · [Give an agent the skill](skills/apple-dev/SKILL.md)

## One feature, two tests

In [Tick](examples/tick/), tapping a button records the time. The logic lives
in a package that imports only Foundation, and it never reads the clock
itself. It asks for the time through a protocol. This is the code that
`apple init tick` generates, without its import line and comments:

```swift
public protocol TimeSource {
    func now() -> Double
}

public struct Heartbeat: Equatable {
    public let lastTick: Double

    public init(lastTick: Double = 0) {
        self.lastTick = lastTick
    }

    public func ticked(using time: TimeSource) -> Heartbeat {
        Heartbeat(lastTick: time.now())
    }
}
```

On Linux, the generated test supplies a clock that always returns `42`
and checks the exact time recorded. No simulator or delay is involved. The
output below omits the receipt path.

```swift
final class TickCoreTests: XCTestCase {
    private struct FakeTimeSource: TimeSource {
        let value: Double
        func now() -> Double { value }
    }

    func testTickedUsesInjectedTime() {
        let beat = Heartbeat().ticked(using: FakeTimeSource(value: 42))
        XCTAssertEqual(beat, Heartbeat(lastTick: 42))
    }
}
```

```text
$ apple swift all apps/tick/Core
OK  swift all
  ✓ all                0.0s  PASS — 1 package(s)

=== apps/tick/Core (docker swift:6.0) ===
  ✓ import, manifest, complexity & test guards clean
  ✓ build+test (4.7s)

PASS — 1 package(s)
```

On a Mac, the [SwiftUI app](examples/tick/App/Sources/TickApp.swift)
passes a real clock to the same method. A [scenario](examples/tick/scenario.json),
a JSON script of UI steps and assertions, taps **Tick** and checks that
**Ready** becomes **Tick recorded**. apple-kit replays it on a simulator
through [AXe](https://github.com/cameroncooke/AXe). It is not an XCTest UI
test, and no model is involved. This is step 3 of the
[Tick tutorial](examples/tick/README.md), which sets `example` and `SIM_UDID`,
as run on a Mac to check the tutorial. Timings and artefact paths are removed
and the UDID is masked:

```text
$ apple scenario run "$example/scenario.json" --sim "$SIM_UDID"
OK  scenario run
  ✓ load             Record a tick
  ✓ resolve          <simulator UDID>
  ✓ run              scenario execution complete
  ✓ boot             simulator booted and ready
  ✓ step-1-launch    launch
  ✓ step-1-assert-1  label='Ready' present
  ✓ step-2-tap       tick
  ✓ assert-1         label='Tick recorded' present
```

The design has costs:

- You write a protocol and a fake for each device capability the logic uses.
- The static check rejects Apple-only frameworks such as `SwiftUI`, `UIKit`
  and `HealthKit` in the package, even inside `#if canImport`. Platform code
  stays in the app target.
- A Linux pass covers the logic. The screen still needs a simulator.
- `init` writes the package, its test, a README and a project file. The app target,
  signing and CI are yours to add.

## Receipts and exit codes

With `--json`, a command prints one receipt on stdout. Each stage of the work
reports `passed`, `failed`, `blocked` or `skipped`, and the receipt names the
evidence directory where logs and screenshots were saved. This is the receipt
from a passing run of the same command with `--json`. The home directory is
shortened, the `stdout` text is trimmed and `\u2014` escapes are shown as `—`:

```jsonc
{
  "command": "swift all",
  "ok": true,
  "exit_code": 0,
  "stages": [
    {
      "name": "all",
      "status": "passed",
      "detail": "PASS — 1 package(s)",
      "duration_s": 0.0,
      "log_path": null,
      "data": {}
    }
  ],
  "context": {
    "stdout": "\n=== apps/tick/Core (docker swift:6.0) ===\n ... PASS — 1 package(s)\n"
  },
  "artefacts": [
    "/home/you/Library/Logs/apple-kit/20261215-233148-swift-all/receipt.json"
  ],
  "evidence_dir": "/home/you/Library/Logs/apple-kit/20261215-233148-swift-all"
}
```

The exit code mostly keeps a blocked environment apart from broken code, so an
agent knows whether to edit the code or ask for help. It is not perfect: a
Docker daemon that is installed but not running reports failed (exit 1).

| Exit | Meaning | Seen on Linux while writing this page |
|---|---|---|
| `0` | Passed | `apple swift all` on the generated package |
| `1` | Failed | The same command with the test expecting `43` |
| `2` | Blocked | `apple swift all apps/tick/Core --native` with no `swift` installed |

A usage error also exits 2, with a message on stderr and no receipt. So does
forwarding when the Mac cannot be reached or `ssh` is missing. If the Mac
checkout or its Python is wrong, the Mac shell's exit code comes back with no
receipt. Check the exit code and the receipt together. [The receipt contract](docs/CONTRACT.md) lists the fields and
[exit codes](docs/CONTRACT.md#exit-codes) in full.

## Try the CLI

You need Git, Python 3.11 or newer and a POSIX shell. To build and test Swift
you also need Swift 6 on PATH or Docker. The CLI uses only the Python standard
library at runtime. Start in a clone of this repository.

**On Linux, `apple` sends commands to a Mac over SSH by default.** Set
`KIT_APPLE_REMOTE=0` to keep these steps on this machine.

```sh
export KIT_APPLE_REMOTE=0
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
apple --version
```

`apple --version` prints `apple-kit 0.1.0`. For an installation that outlives
the virtual environment, run `uv tool install .` or `pipx install .` from the
clone instead. Keep the shell open, because the next steps use the activated
environment.

Create a package and test it in an empty directory:

```sh
work=$(mktemp -d)
cd "$work"
apple init tick --platforms ios
apple swift check apps/tick/Core
apple swift all apps/tick/Core --json
```

`init` writes `apps/tick/Core`, `apps/tick/apple.toml` and a short
`apps/tick/README.md`. Running it again stops if `Core/` or `README.md`
already exists. `--force` rewrites the template files, including source and
tests. `init` never overwrites an existing `apple.toml`.

`check` runs the static checks in Python and compiles nothing. `all` runs the
checks, builds the package and runs its test, with `swift` from PATH or,
failing that, in Docker with the `swift:6.0` image. Docker must be running,
and may pull the image on the first run. Look for `"ok": true` and a `passed`
stage named `all`.

To see a failure, change `Heartbeat(lastTick: 42)` to
`Heartbeat(lastTick: 43)` on line 14 of
`apps/tick/Core/Tests/TickCoreTests/TickCoreTests.swift` and run `all` again.
The command exits 1, and the human-readable output (without `--json`) shows
the failed `XCTAssertEqual` with its file and line.

| File under `apps/tick/` | What to change |
|---|---|
| `Core/Sources/TickCore/TickCore.swift` | Replace the example heartbeat with your logic. Describe external inputs as protocols. |
| `Core/Tests/TickCoreTests/TickCoreTests.swift` | Supply fake inputs and assert the result. |
| `apple.toml` | Point it at your app target when you add one. The team and bundle values are placeholders. |

The [Tick tutorial](examples/tick/README.md) continues from here in a fresh
directory. It adds the SwiftUI app, builds it on a simulator and turns the tap
into the scenario above. It needs no physical device, App Store Connect key or
model account. [The Swift checks guide](docs/SWIFT-GATE.md) explains package
selection, the checks and the toolchain choice.

## When you need the Mac

To run Mac commands from Linux you need SSH access to a Mac with Xcode, and
apple-kit installed there under Python 3.11 or newer. The Mac runs each
command in its own clone of your project, the Mac checkout. apple-kit does
not sync your source, so move your changes there yourself.
[Remote setup](docs/REMOTE.md) covers the SSH settings and what is sent.

Before you trust a build, ask the Mac what it has. Replace `lab-mac` with your
SSH alias and `~/work/demo` with the Mac checkout:

```sh
apple --mac-host lab-mac --mac-repo '~/work/demo' --mac-info
apple --mac-host lab-mac --mac-repo '~/work/demo' toolchain doctor --json
```

The first command prints the checkout's Git revision, its count of changed
files and the Python version. Compare the revision with yours. The second
checks Xcode, the simulator runtimes, AXe, free disk space and whether
someone is logged in to the Mac's desktop, which simulator and UI work need.
`--mac-host` and `--mac-info` send the command to the Mac even when
`KIT_APPLE_REMOTE=0` is set.

On a shared Mac, apple-kit limits load. By default it runs one Xcode build at
a time. Other builds wait, and report blocked if the wait runs out. Booting a
simulator can shut down idle simulators that no apple-kit command holds.
[Host limits](docs/HOST.md) lists the defaults and how to change them.

Treat projects, scenarios and commands as trusted code. Nothing is sandboxed:
`apple exec` runs any command as the Mac user. Receipts, logs and screenshots
can hold private data. Read the [security model](SECURITY.md) before you share
evidence or let an agent act on its own.

## Driving apple-kit from a coding agent

Point your agent at [skills/apple-dev/SKILL.md](skills/apple-dev/SKILL.md). If
it supports local skills, copy the whole `skills/apple-dev/` directory into
its skills folder so the linked references travel with it. Install the CLI
separately. Give the agent a narrow task with an observable result, such as:

> In the generated tick package, add a test for a second tick at a later
> time. Keep the clock fake. Run the Swift checks for this package only. Report
> the package path, any failed stage and the receipt path. Stop before any
> simulator, account or device change.

Ask the agent to put `--json` before any `--` separator, to read stdout and
stderr separately, and to check the exit code as well as the receipt. A later
failed stage does not undo the changes earlier stages made.

`apple agent run` is a different thing. It sends simulator observations (the
goal, UI text and a screenshot) to the Codex or Claude command-line tool and
acts on the replies. Use synthetic data with it, and pass `--success` so a UI
check, not the model's claim, decides the result. For a repeatable test,
prefer `apple scenario run`.

## Commands

`apple --help` lists eleven groups, and `apple <group> --help` shows a group's
commands and options. `exec` takes a command line instead of commands. [Command examples](skills/apple-dev/references/commands.md) cover
each group.

| Group | What it does |
|---|---|
| `init`, `swift` | Create a Swift package and check, build and test it. Linux or macOS. |
| `host`, `exec`, `toolchain` | Inspect a Mac and run commands on it: load, GUI session, Xcode, runtimes. |
| `sim`, `scenario`, `agent` | Build, run and drive apps in a simulator. Needs a Mac with Xcode. |
| `signing` | Audit and set up certificates, profiles and capabilities. Automatic signing can change your developer account: see [signing modes](docs/APPLE-TOML.md#signing-modes). |
| `device`, `mac` | Deploy to a paired device, or run and drive the iOS app natively on an Apple silicon Mac. Needs signing. |

## Status

- Version 0.1.0. MIT licence. No tagged release, no package on PyPI and no
  hosted CI. Install from a clone as shown above.
- Run for this page: The Linux output above came from Linux x86_64 with
  Python 3.13 and Docker's `swift:6.0` image. The Tick tutorial, from
  `prepare.sh` to the scenario and shutdown, passed on a Mac with macOS 27.3
  and Xcode 27.3.
- Not exercised on hardware: The `device`, `signing` and `mac` groups have
  unit tests but were not run against a real device or developer account for
  this release.
- Not provided: Source sync, sandboxing and over-the-air deployment. The
  `[remote]` table in `apple.toml` is validated and has no effect.

## Documentation

- [Tick tutorial](examples/tick/README.md): from a Swift test to a tested tap.
- [Documentation index](docs/README.md): every guide and the glossary.
- [Receipt contract](docs/CONTRACT.md): fields, exit codes and when to continue.
- [Swift checks](docs/SWIFT-GATE.md): package selection, checks and toolchains.
- [Remote setup](docs/REMOTE.md): SSH settings and what is sent to the Mac.
- [Host limits](docs/HOST.md): how a shared Mac is protected from overload.
- [apple.toml reference](docs/APPLE-TOML.md): app fields and signing modes.
- [Security model](SECURITY.md): what changes state or leaves the machine.
- [Agent skill](skills/apple-dev/SKILL.md): how a coding agent drives the CLI.
- [Troubleshooting](skills/apple-dev/references/troubleshooting.md): what to do
  after a failed or blocked run.
- [Contributing](CONTRIBUTING.md), [changelog](CHANGELOG.md),
  [DebugBridgeCore](swift/DebugBridgeCore/), [licence](LICENSE).
