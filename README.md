# apple-kit

Build and test Apple apps from a terminal or a coding agent. Start with a Swift
package on Linux or macOS. Add a SwiftUI app on a Mac, run it on a simulator,
then check what changed on screen.

The `apple` CLI reports each command’s exit code and named steps in a JSON report called a
**receipt**. An agent can tell you whether a build failed, a simulator was
unavailable, or the app launched and then crashed. You can run the same commands
yourself, without a model account.

**Start here** · [Try the CLI](#try-the-cli) · [Run the Tick iPhone app](examples/tick/) ·
[Connect an existing app](docs/APPLE-TOML.md) · [Give an agent the skill](skills/apple-dev/SKILL.md)

## Try the CLI

You need Git, Python 3.11 or newer and a POSIX shell. The CLI uses only the Python
standard library at runtime. Clone this repository using the URL in GitHub’s **Code** menu.
Run the following in one shell from the parent of the checkout.

```sh
cd apple-kit
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
apple --version
```

For a persistent installation, run `uv tool install .` or `pipx install .` from
the checkout. The examples use the checkout for sample files too.

### Create a package and check it

No Mac, Swift installation, Docker or signing credentials needed for this step.
**On Linux, apple-kit forwards work to a Mac by default.** The export below
keeps these commands local.

```sh
export KIT_APPLE_REMOTE=0
work=$(mktemp -d)
cd "$work"
apple init core hello-wrist --platforms ios,watchos
apple swift discover
apple swift check apps/hello-wrist/Core --json
```

Look for `apps/hello-wrist/Core` in discovery and `"ok": true` with a passed
`check` stage in the receipt. Open the generated files to see the split.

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

### Put a button on screen

[Tick](examples/tick/) is a complete example for an iPhone simulator. It connects
the generated library to a real clock, adds a SwiftUI button and checks that a tap
changes **Ready** to **Tick recorded**. It uses a separate working directory.
No physical device, App Store Connect key or model is required.

## Driving apple-kit from an agent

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

[SSH forwarding](docs/REMOTE.md) runs in the Mac's working tree. It does **not**
sync your local edits. Verify the checkout before trusting a build.
`--mac-host` and `--mac-info` explicitly request SSH even with `KIT_APPLE_REMOTE=0`.

Treat projects, scenarios and commands as trusted code. Booting a simulator can
shut down other idle simulators. Receipts, logs and screenshots can contain
private information. Read the [security model](SECURITY.md) before enabling
automatic actions or sharing evidence.

## Contributing

[Changes](CHANGELOG.md) · [Development and tests](CONTRIBUTING.md) · [DebugBridgeCore](swift/DebugBridgeCore/) ·
[MIT licence](LICENSE)
