# apple-kit

A stdlib-only Python (>= 3.11) CLI that **builds, signs, deploys and tests Apple apps**.
It is Linux-testable and macOS-executing: the whole suite runs on a plain Linux box,
while the verbs that drive Xcode, simulators, physical devices and Keychain run on a Mac.

Every verb's work is reported through an evidence **receipt** (per-stage statuses, timings,
artefacts) and exit `0` (ok), `1` (failed) or `2` (blocked/usage). With `--json` the receipt
arrives as machine-readable JSON on stdout, which makes the CLI safe to drive from scripts
and agents. (Command-line errors and `--help` print to stderr/stdout without a receipt; a
verb that fails as a raw traceback is a bug.)

## Install

There is no PyPI package; install from a git checkout:

```sh
pipx install .
# or
uv tool install .
```

Both provide an `apple` command. Without installing, run it from a checkout:

```sh
PYTHONPATH=src python3 -m apple_kit --help
```

`apple --version` prints the version (currently 0.1.0).

## Quick start

1. Copy [`apple.toml.example`](apple.toml.example) to `apple.toml` at the root of your app
   repository and replace the fake values (every value in the example is already fake).
   apple-kit looks for the file in the current directory and upward; set the
   `APPLE_KIT_PROJECT` environment variable to point at a specific file instead.

```toml
schema = 1

[team]
id = "ABCDE12345"

[apps.demo]
bundle = "com.example.demo"
dir = "apps/demo"
project = "Demo.xcodeproj"
scheme = "Demo"
```

The full field-by-field reference is [docs/APPLE-TOML.md](docs/APPLE-TOML.md).

A few real commands to get the feel of it:

```sh
apple init core demo-app                        # scaffold a portable Core SwiftPM package
apple init demo-app                             # shorthand for `init core demo-app`
apple signing devices sync --apply              # register Mac-connected devices with ASC (dry run without --apply)
apple init list-templates                       # what template sets are bundled
apple host status                               # host load, guard, build jobs
apple toolchain doctor                          # which Xcodes/runtimes are installed
apple sim boot --sim "Demo iPhone"              # boot a simulator
apple device list                               # physically attached devices
apple mac build --app demo --no-launch
apple signing profiles list --bundle-id com.example.demo
apple signing verify apps/demo/build/Demo.app  # audit profile + entitlements of a build
apple swift all apps/demo/Core --json           # check + build + test a package
```

`apple init <name> ...` (a name that is not a template verb) is shorthand for
`apple init core <name> ...`. `apple <group> --help` prints that group's own
verbs (spec `docs/CONTRACT.md`).

Most verbs need macOS (see the support matrix below); the `init` scaffolding and the
`swift` analysis verbs are pure Python and run anywhere. On a non-macOS host the CLI
re-runs verbs over ssh on a Mac by default — see
[Running from a non-macOS host](#running-from-a-non-macos-host).

## Command groups

As shown by `apple --help`:

| group | purpose |
|---|---|
| `init` | scaffold a new app project (xcodegen, signing, CI) |
| `signing` | inspect and repair signing: profiles, entitlements, teams |
| `swift` | gate Swift source: style, fundaments, warnings as errors |
| `exec` | run commands under the machine-execution governor |
| `toolchain` | select and verify Xcode/Swift toolchains |
| `sim` | manage simulators: boot, reset, install, launch, test |
| `device` | manage physical devices: install, deploy, log |
| `mac` | build, sign and deploy an iOS app natively on Apple silicon; accessibility-tree UI driving |
| `scenario` | drive scripted test scenarios on simulators and devices |
| `agent` | agent-friendly verbs: machine-readable state and control |
| `host` | inspect and tune host resource governance |

Per-verb flags: run `apple <group> <verb> --help`. All eleven groups ship their modules
in this build; the `init`, `swift`, `scenario` and `agent` groups are documented in
[`skills/apple-dev/references/commands.md`](skills/apple-dev/references/commands.md) and the
Swift gate specifically in [`docs/SWIFT-GATE.md`](docs/SWIFT-GATE.md).

## Receipts and exit codes

Every verb returns a receipt with one or more named stages, each marked `passed`,
`failed`, `blocked` or `skipped`:

| exit | meaning |
|---|---|
| `0` | all stages passed (or were skipped); the request completed |
| `1` | at least one stage genuinely **failed** — the work did not happen |
| `2` | a stage was **blocked** by the environment (locked phone, no GUI session, missing Xcode, full disk) — or the command line itself was invalid |

Pass `--json` (anywhere on the line) to get the full receipt as JSON on stdout.
Receipts, screenshots and logs land under `~/Library/Logs/apple-kit`.
Details: [docs/CONTRACT.md](docs/CONTRACT.md) and [docs/EXIT-CODES.md](docs/EXIT-CODES.md).

## Running from a non-macOS host

On Linux (or in any non-macOS environment), apple-kit re-runs each command over `ssh` on a
Mac: same argv, byte-for-byte, in the checkout named by `KIT_APPLE_REPO`/`--mac-repo`. `--help`
and `--version` are answered locally; `KIT_APPLE_REMOTE=0` disables verb forwarding
(`--mac-info` and `--mac-host` still force a forward) so
the portable verbs (`init`, the `swift` analysis verbs) run in place. Forwarder-only flags:
`--mac-host`, `--mac-repo`, `--pull DIR` (scp allow-listed receipt artefacts back), and
`--mac-info`. A missing `ssh` binary is one stderr line and exit 2. The full contract —
including the `toolchain typecheck` upload path — is in
[`docs/REMOTE.md`](docs/REMOTE.md).

## Linux vs macOS

| group | on Linux | on macOS |
|---|---|---|
| `signing` | ASC API verbs work over HTTPS with credentials from the environment; the Keychain store and local `codesign` checks are macOS-only | full |
| `exec` | no (Aqua GUI domain) | yes |
| `toolchain` | no (needs Xcode) | yes |
| `sim` | no (simctl/AXe) | yes |
| `device` | no (CoreDevice) | yes |
| `mac` | no (codesign, Aqua GUI session) | yes |
| `host` | `status` (inspect) works on Linux; installing/removing the guard is a LaunchAgent job and needs macOS | full |
| `init` | yes — pure file generation from bundled templates (runs locally, not forwarded, when `KIT_APPLE_REMOTE=0`) | yes |
| `swift` | `discover`, `complexity`, `guard`, `boundaries` are static (no toolchain); `check`/`build`/`test`/`all` need a native `swift` or Docker (`swift:6.0` by default) | yes (native `swift`) |
| `scenario` | no — drives `simctl` and the Aqua session; on Linux it is forwarded to a Mac by default | yes |
| `agent` | no — needs the simulator and a subscription harness; on Linux it is forwarded to a Mac by default | yes |

The Python test suite and the pure-Python receipt/project/lock layers run fully on Linux;
the Swift package at `swift/DebugBridgeCore` builds and tests with `swift build && swift test`
on `swift:6.0` (the same toolchain the `swift` gate picks in a container). The `init` scaffolding and the
`swift` analysis verbs (`discover`, `complexity`, `guard`, `boundaries`) are pure Python and
portably runnable. macOS-marked tests run only on a Mac.

## Documentation

- [`docs/CONTRACT.md`](docs/CONTRACT.md) — the receipt contract: JSON shape, stage statuses, `--json`,
  artefacts, evidence directory, and exactly what each exit code means
- [`docs/REMOTE.md`](docs/REMOTE.md) — running from a non-macOS host: ssh forwarding, env
  overrides, `--pull`, exit codes when the Mac is unreachable
- [`docs/SWIFT-GATE.md`](docs/SWIFT-GATE.md) — the `swift` gate: package discovery, the
  native/docker toolchain choice, and what blocked (exit 2) means there
- [`docs/APPLE-TOML.md`](docs/APPLE-TOML.md) — the `apple.toml` schema 1 reference, including
  credential fallbacks (Keychain and environment variables)
- [`docs/EXIT-CODES.md`](docs/EXIT-CODES.md) — a one-table summary of exit codes
- [`skills/apple-dev/`](skills/apple-dev/) — a skill bundle for AI coding agents driving this CLI

## Licence

MIT — see [`LICENSE`](LICENSE).
