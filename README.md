# apple-kit

**Build and test your app’s Swift core on Linux. Use a Mac when you need Xcode.**

Put your app’s rules, calculations and state in a portable Swift package.
You and your coding agents can compile and test every change to that package
on Linux, even if you all share one Mac. When you need Apple’s SDKs, the
same `apple` CLI can run Xcode on the Mac over SSH.

![Linux builds and tests the Swift core. A Mac builds and signs the app and runs simulator tests.](docs/workflow.svg)

[Try the CLI](#try-the-cli) · [Run the iPhone example](examples/tick/) ·
[Connect a Mac](docs/REMOTE.md) · [Give an agent the skill](skills/apple-dev/SKILL.md)

## One feature, two tests

In [Tick](examples/tick/), tapping a button records the time. The Swift code
that records a tick takes a clock as an argument.

- **On Linux**, a test supplies a clock that always returns `42`. The test
  checks the exact time recorded, with no delays or simulator.
- **On a Mac**, [SwiftUI](examples/tick/App/Sources/TickApp.swift) passes the
  real clock to the same function. A [simulator test](examples/tick/scenario.json)
  taps **Tick** and checks that **Ready** becomes **Tick recorded**.

Imagine a running app. You could test pace calculations and pause behaviour
on Linux, keeping HealthKit and SwiftUI in the app target. Changing how you
round a split time would take a unit test instead of an Xcode build.

## Try the CLI

You’ll need Git, Python 3.11 or newer and a POSIX shell. The CLI uses only
the Python standard library at runtime. Start in the cloned `apple-kit`
directory and keep the same shell open.

**On Linux, apple-kit forwards commands to a Mac over SSH by default.** Set
`KIT_APPLE_REMOTE=0` to keep the following steps on this machine.

```sh
export KIT_APPLE_REMOTE=0
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
apple --version
```

For a persistent installation, run `uv tool install .` or `pipx install .` from
the checkout. Keep the checkout for the example files.

### Create a package and check it

This step needs only Python. It checks the source and package structure
without compiling Swift.

```sh
work=$(mktemp -d)
cd "$work"
apple init core hello-wrist --platforms ios,watchos
apple swift discover
apple swift check apps/hello-wrist/Core --json
```

Discovery should list `apps/hello-wrist/Core`. The check prints a JSON report
called a [receipt](docs/CONTRACT.md). Look for `"ok": true` and a passed
`check` stage.

| File under `apps/hello-wrist/` | What to change |
|---|---|
| `Core/Sources/HelloWristCore/HelloWristCore.swift` | Replace the example heartbeat with your app logic. Describe external inputs as Swift protocols. |
| `Core/Tests/HelloWristCoreTests/HelloWristCoreTests.swift` | Supply fake inputs and assert the result without a device. |
| `apple.toml` | Connect an Xcode project when you add a UI. The team and bundle values are placeholders. |

`init` creates a library, its tests and starter files. It leaves the SwiftUI
app target, signing and CI to you. `--platforms` sets package deployment targets.
Use a name starting with a letter. Repeating the command refuses to overwrite
the Core directory or app README. `--force` rewrites template files, including
source and tests, and keeps the existing `apple.toml`.

### Run the tests

With Swift 6 on PATH, run the full check, build and unit tests. Without native
Swift the command tries Docker, which may pull the `swift:6.0` image.

```sh
apple swift all apps/hello-wrist/Core --json
```

Read `context.stdout` for package paths and diagnostics. For a quick experiment,
change the test's expected time from `42` to `43` and rerun. The test should
fail with exit 1. Restore the expectation and rerun to get a passing receipt.
[How package selection, checks and toolchains work](docs/SWIFT-GATE.md)

### When you need the Mac

Use [Tick](examples/tick/) to connect a generated package to a SwiftUI
button, build with Xcode and test a tap. The example runs on a simulator without a physical
device, App Store Connect key or model account. For your own app, start with
[the project configuration](docs/APPLE-TOML.md).

To run these next two commands from Linux, you’ll need a Mac with Xcode
and [SSH configured](docs/REMOTE.md). Replace `lab-mac` with your SSH alias.
Only these commands run remotely. The rest of your shell stays in local mode.

```sh
apple --mac-host lab-mac --mac-info
apple --mac-host lab-mac toolchain doctor --json
```

**The Mac builds its own checkout.** Sync your changes separately and compare
the reported Git revision and dirty-file count before trusting a build.

## Driving apple-kit from an agent

A receipt gives your agent an exit code and the result of each stage. It
can tell a failed build from an unavailable simulator and show you which
checks ran. You can run the same commands by hand.

Point your agent at [skills/apple-dev/SKILL.md](skills/apple-dev/SKILL.md).
If it supports local skills, copy the whole `skills/apple-dev/` directory into
its skills folder so the linked references travel with it. Install the CLI
separately. Give it a narrow task with an observable result, like this one.

> In the generated hello-wrist package, add a test for a second tick at a later
> time. Keep the clock fake. Run the local Swift gate for just this package.
> Report the tested path, failing stage if any, and receipt path. Stop before
> simulator, account or device changes.

Pass `--json` before any `--` separator. Capture stdout and stderr separately.
Check the process exit code **and** the receipt. Earlier stages can have changed
state even when a later stage fails.

| Exit | What to do |
|---|---|
| `0` | Confirm the intended target and required stages passed. Help and version commands return text. |
| `1` | Inspect the failed stage and logs before editing or retrying. |
| `2` | Read the blocked stage. With no receipt, inspect stderr for usage or SSH errors. |

[Receipt format and parser example](docs/CONTRACT.md) · [Troubleshooting](skills/apple-dev/references/troubleshooting.md)

The optional `apple agent run` command is different from using a coding agent
to call the CLI. It sends simulator observations to a model harness and acts
on its replies. Use synthetic data and specify `--success` to require a UI
check. Without it a model's completion claim can pass unverified. Prefer
`apple scenario run` for a repeatable test with explicit assertions.

## Choose the next tool

| Goal | Commands | Requirements and limits |
|---|---|---|
| Start a project or check Swift | `init`, `swift` | Linux or macOS. Static analysis runs in Python. |
| Inspect the Mac | `host status`, `exec --status`, `toolchain doctor` | Apple tools need Xcode. GUI work needs a logged-in session. |
| Build and drive an iOS simulator | `sim`, `scenario`, `agent` | Mac and simulator runtime. UI interactions use AXe. XcodeGen runs when the app directory contains `project.yml`. |
| Audit or provision an app | `signing` | Local profile audit and account writes are separate operations. [Signing guide](docs/APPLE-TOML.md#signing-modes) |
| Install on hardware | `device`, `mac` | Paired device or compatible Apple silicon Mac, app target and signing setup. Automatic signing can change your developer account. |

Run `apple --help`, `apple sim --help` or `apple sim build-run --help` for
successively narrower help. [Command examples](skills/apple-dev/references/commands.md)
cover each group.

## Before using a shared Mac

`--mac-host` and `--mac-info` explicitly request SSH even with `KIT_APPLE_REMOTE=0`.
Check [what the forwarder sends](docs/REMOTE.md) before using a private project.

Treat projects, scenarios and commands as trusted code. Booting a simulator can
shut down other idle simulators. Receipts, logs and screenshots can contain
private information. Read the [security model](SECURITY.md) before enabling
automatic actions or sharing evidence.

## Contributing

[Changes](CHANGELOG.md) · [Development and tests](CONTRIBUTING.md) · [DebugBridgeCore](swift/DebugBridgeCore/) ·
[MIT licence](LICENSE)
