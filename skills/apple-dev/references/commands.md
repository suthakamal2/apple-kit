# Command reference

This page lists every `apple` group and command by task, for an agent that
needs to pick one. For each command it says what the command changes and what
in the receipt proves it worked.

A group is the first word after `apple`, such as `sim`. A command is the word
after it, such as `boot`. Other project terms are in the
[glossary](https://github.com/suthakamal2/apple-kit/blob/main/docs/README.md#glossary).

## Conventions that apply to every command

- `apple --help` lists the groups. `apple sim --help` lists a group's
  commands. `apple sim launch --help` lists a command's flags. Help is
  answered on the host you type it on and exits 0, unless you also pass
  `--mac-host` or `--mac-info`.
- A group with no command, such as `apple sim`, prints the group's help and
  exits 0. It prints no receipt, even with `--json`.
- Add `--json` to get the receipt as JSON on stdout. Put it before any `--`.
  Some help pages do not list `--json`. It works on every command.
- Run one command at a time and
  [read its receipt](receipts.md) before the next.
- On a host that is not macOS, a command is sent to the Mac over SSH unless
  `KIT_APPLE_REMOTE=0` is set. The examples for `init` and `swift` set it.
  The other examples show the command as the Mac runs it. From Linux, add
  the flags in [Reach the Mac over SSH](#reach-the-mac-over-ssh).

## Create a Core package

The `init` group writes a Core package, which is a SwiftPM package of
portable logic at `apps/<slug>/Core`. Run it in the repository root.

```sh
KIT_APPLE_REMOTE=0 apple init core demo --json
```

Expect exit 0 and a `scaffold` stage whose `data.package` is
`apps/demo/Core`. The command writes these files and runs no build or test.

| Path | Content |
|---|---|
| `apps/demo/Core/Package.swift` | Swift 6 package manifest |
| `apps/demo/Core/Sources/DemoCore/DemoCore.swift` | Starter source that imports Foundation only |
| `apps/demo/Core/Tests/DemoCoreTests/DemoCoreTests.swift` | Starter test |
| `apps/demo/Core/.gitignore` | Ignore rules for build output |
| `apps/demo/README.md` | Notes for the app |
| `apps/demo/apple.toml` | Starter project file with placeholder team and bundle IDs |

It creates no app target, Xcode project, signing setup or CI workflow. The
`[apps.demo]` entry in the starter `apple.toml` names an Xcode project that
does not exist yet, so `sim build-run` cannot work until you add one.

| Command or flag | What it does |
|---|---|
| `init core <name>` | Writes the package. The first letter or digit of the name must be an ASCII letter. The slug is the name in lowercase kebab case, so `Demo App` gives `apps/demo-app`. |
| `init <name>` | Shorthand for `init core <name>`. Prefer the full form. |
| `--platforms ios,macos` | Sets the SwiftPM platforms. The default is `macos,ios,watchos,visionos`. List each once. |
| `--apps-dir DIR` | Writes under `DIR` in place of `apps`. `swift discover` only searches `apps`. |
| `--force` | Overwrites the generated files. See below. |
| `init list-templates` | Changes nothing. Lists template sets in `data.templates`. |

If `apps/demo/Core` or `apps/demo/README.md` already exists, the command
exits 1 with `already exists (use --force to overwrite)` in the stage detail.
**`--force` overwrites the generated `Package.swift` (the manifest and its
platforms), `.gitignore`, starter source, starter test and README.** It
leaves other files in place. An existing `apple.toml` is never overwritten.

## Check, build and test portable Swift

The `swift` group works on SwiftPM packages found at `apps/**/Package.swift`
below the current directory. It needs no Mac. `SWIFT_REPO_ROOT` names the
root to search in place of the current directory. `SWIFT_GATE_EXCLUDE` is a
comma-separated list of package paths, relative to that root, to leave out.
The search skips `.build` and `.swiftpm` directories.

```sh
KIT_APPLE_REMOTE=0 apple swift check apps/demo/Core
```

Without `--json` the command prints a summary. This is the output for a
freshly created package, with the home directory replaced.

```text
OK  swift check
  ✓ check              0.0s  PASS — 1 package(s)
  → /home/you/Library/Logs/apple-kit/20261216-022235-swift-check/receipt.json

=== apps/demo/Core (static checks) ===
  ✓ import, manifest, complexity & test guards clean

PASS — 1 package(s)
```

Every `swift` receipt has one stage, named after the command. The command's
text output is in `context.stdout`. The stage `detail` is only the last line
of that output, so read `context.stdout` for the reason.

| Command | What it does | Proof |
|---|---|---|
| `swift discover` | Lists packages | Your path in `context.stdout` |
| `swift check [packages]` | Static checks, no compile | `PASS` and your path in `context.stdout` |
| `swift build [packages]` | `swift build` | Stage `build` passed |
| `swift test [packages]` | Build and test, no static checks | Stage `test` passed |
| `swift all [packages]` | The Swift gate: check, build, test | Stage `all` passed |
| `swift complexity [paths]` | Reports complex functions | Report in `context.stdout` |
| `swift guard` | Swift 6 manifest and C-global checks on the whole tree, or on a Git diff with `--staged` or `--range` | Stage `guard` passed |
| `swift boundaries` | Import and pattern rules you pass | Stage `boundaries` passed |

None of these edits your source. `build`, `test` and `all` write build
output and may fetch package dependencies or the Docker image.

- With no package argument, a command covers every discovered package. A
  path to one package selects that package. A parent directory selects every
  package below it. Check the paths in `context.stdout` before you report
  coverage.
- `build`, `test` and `all` use `swift` from PATH. Without it they use Docker
  with the `swift:6.0` image. `--native` and `--docker` force one or the
  other. `--image` names a different image.
- A passing receipt does not count tests. A failing test gives exit 1 with
  the test name and assertion in `context.stdout`.
- `check` rejects imports of Apple frameworks such as SwiftUI, UIKit and
  HealthKit. It also checks the manifest and function complexity.
  `--max-cc` sets the complexity ceiling, which defaults to 15.
  `--strict-complexity` makes a function over the ceiling fail the check.
- `guard --staged` reads the staged diff. `guard --range origin/main...HEAD`
  reads a range.
- `complexity --fail-over-ceiling` makes a function over `--max-cc` a failure.
- `boundaries` has no built-in rules. Pass `--forbid-import NAME` or
  `--forbid-pattern REGEX`, and `--root` or `--require` to choose packages.
- `discover` exits 0 even when it finds nothing. `check`, `build`, `test`
  and `all` exit 2 when no package matches.

## Reach the Mac over SSH

These flags belong to SSH forwarding, not to any group. Put them anywhere
before a `--`.

| Flag | What it does |
|---|---|
| `--mac-host HOST` | SSH destination. Forces forwarding. Environment fallback `KIT_APPLE_SSH_HOST`. |
| `--mac-repo PATH` | The Mac checkout to run in. Environment fallback `KIT_APPLE_REPO`. |
| `--mac-info` | Runs no command. Prints the Mac checkout's commit, dirty file count and Python version. |
| `--pull DIR` | After the run, copies allow-listed receipt artefacts and stage logs from the Mac into `DIR`. |

`KIT_APPLE_PYTHON` on the client names the Python the Mac runs. It has no
flag. The `[remote]` table in `apple.toml` is parsed and ignored. It does not
configure SSH forwarding.

```sh
apple --mac-host lab-mac --mac-repo '~/work/demo' --mac-info
```

Expect one text line with `mac=`, `repo=`, `head=`, `dirty=` and `python=`,
and exit 0. This is not a receipt. It does not prove that the Mac's Python
can import `apple_kit`. A first forwarded command with `--json` proves that.

Quote `'~/work/demo'` so that your shell does not expand `~` to a Linux
path. Paths in other arguments are read on the Mac.

A forwarded command returns the Mac's exit code and prints the Mac's
receipt. With `--pull DIR --json` the receipt gains a `pulled` map from Mac
paths to local files. What `--pull` may copy is described under
[preserve evidence](receipts.md#preserve-evidence).

The forwarding rules, defaults and failure modes are in
[docs/REMOTE.md](https://github.com/suthakamal2/apple-kit/blob/main/docs/REMOTE.md#where-each-command-runs).
Before a forwarded build, check that the
[Mac checkout is current](https://github.com/suthakamal2/apple-kit/blob/main/docs/REMOTE.md#keep-the-mac-checkout-current).

## Check that the Mac is ready

Three commands read the Mac's state and change nothing.

| Command | What it reports | Proof |
|---|---|---|
| `toolchain doctor` | GUI session, broker, Xcode, runtimes, Kit simulators, AXe, disk, devices | One stage each |
| `exec --status` | Whether the broker is up | Stage `status`, `context.gui_session` |
| `host status` | Load, limits and whether new work is admitted | Stage `status`, `data.max_sims`, `data.busy` |

The GUI session is the logged-in desktop session on the Mac. The broker is a
background helper that runs commands inside that session. `doctor` stages
are named `gui-session`, `broker`, `xcodes`, `runtimes`, `fleet`, `axe`,
`xcbeautify`, `cli-tools`, `devices`, `disk` and `tailnet`. One blocked stage
makes the whole receipt exit 2. Read the stages you depend on. A blocked
`broker` stage alone can be harmless, because commands fall back to a
one-shot launch.

`toolchain doctor --developer-dir PATH` checks a named Xcode.
`toolchain probe-mcpbridge` checks whether Xcode's `mcpbridge` tool responds.
It has one stage, `mcpbridge`.

The commands below change the Mac. Run them only when a person asked for it.

| Command | What it changes |
|---|---|
| `toolchain setup` | Creates the Kit simulators `kit-iphone`, `kit-ipad` and `kit-watch` and pairs the watch with the iPhone |
| `toolchain setup --runtimes ios,watchos` | Also downloads simulator runtimes. Blocks below 25 GiB free. |
| `exec --install-broker` | Installs or reloads the broker LaunchAgent |
| `host install-guard` | Installs the host guard LaunchAgent |
| `host uninstall-guard` | Removes it |

Host limits cap concurrent builds and booted simulators. Their names and
defaults are in
[docs/HOST.md](https://github.com/suthakamal2/apple-kit/blob/main/docs/HOST.md).

## Run a command in the Mac's GUI session

`apple exec` runs any command as the Mac user inside the GUI session. There
is no sandbox. Use it for read-only tools the other groups do not cover.

```sh
apple exec --json -- xcrun simctl list devices available
```

Expect a `run` stage with detail `rc=0 via=... domain=...`. The command's
output is in `context.stdout` and `context.stderr`. With `--tail` or `--log`,
both streams are in `context.stdout`, and stderr follows a `--- stderr ---`
line. A non-zero status from the command gives a failed `run` stage and
exit 1.

| Flag | What it does |
|---|---|
| `--timeout SECONDS` | Kills the command after this long. Default 900. |
| `--cwd DIR` | Working directory on the Mac |
| `--env KEY=VALUE` | Sets a variable for the command. Repeatable. The receipt records keys only. |
| `--log PATH` | Writes full output to a file. A relative path lands in the evidence directory. |
| `--tail N` | Keeps only the last N lines in the receipt |
| `--via direct` | Runs without the GUI session. The other values are `auto`, `broker` and `oneshot`. |
| `--developer-dir PATH` | Sets `DEVELOPER_DIR` for the command |
| `--selftest` | Runs live checks of the session and the timeout kill |

## Typecheck Swift against an Apple SDK

`toolchain typecheck` compiles nothing you can run. It reports type errors
for code that imports Apple frameworks. It has two forms.

```sh
apple toolchain typecheck --app demo --json
apple toolchain typecheck Sources/View.swift --json
```

The first form typechecks an app target from `apple.toml` with `xcodebuild`.
Expect `resolve`, `prepare` and `typecheck` stages. The log is
`typecheck.log` in the evidence directory. The second form runs `swiftc` on
the named files. Expect `resolve-sdk` and `typecheck` stages.

| Flag | What it does |
|---|---|
| `--scheme`, `--platform`, `--build-config` | Override the scheme, platform (`ios`, `watchos`, `macos`, `visionos`) and configuration for `--app` |
| `--no-xcodegen` | Skips `xcodegen generate` for `--app` |
| `--overlay DIR` | Applies files from `DIR` in a scratch worktree before checking |
| `--dirty` | When forwarding `--app`, uploads your modified and untracked Swift and manifest files |
| `--sdk`, `--target`, `--swift-version`, `--extra-args` | Compiler settings for the file form. Defaults `iphonesimulator`, `arm64-apple-ios17.0-simulator`, `6`. |
| `--timeout SECONDS` | Limit for the `xcodebuild` form. Default 900. |

This is the only command that sends source to the Mac. Forwarded file
arguments must be relative paths without `..`, and the upload is capped at
5 MB. `--dirty` looks under `apps/` and `clients/`. Check what you are about
to send.

## Build and run an app on a simulator

The `sim` group needs a logged-in GUI session, Xcode and a simulator that
already exists. `--sim` takes a UDID, an exact simulator name, or a role.
The roles `iphone`, `ipad` and `watch` mean the Kit simulators `kit-iphone`,
`kit-ipad` and `kit-watch`. The default is `iphone`. A missing simulator
blocks the command. No `sim` command creates one.

`--app` takes a slug, which is the key of an `[apps.<slug>]` table in the
`apple.toml` on the Mac. That table gives the app directory, Xcode project,
scheme and bundle ID. The file is described in
[docs/APPLE-TOML.md](https://github.com/suthakamal2/apple-kit/blob/main/docs/APPLE-TOML.md).

Check which `apple.toml` the command will read, on the host that runs it. The
search takes the file named by `APPLE_KIT_PROJECT` if that file exists, then
the nearest `apple.toml` in or above the working directory, then a single
`apps/*/apple.toml` below it. An `APPLE_KIT_PROJECT` path that does not exist
is skipped without an error, so the command can pick up another project's
file. `[defaults].simulator` in `apple.toml` is not read. Pass `--sim`.

```sh
apple sim boot --sim 00000000-0000-0000-0000-000000000000 --json
apple sim build-run --app demo --sim 00000000-0000-0000-0000-000000000000 --json
```

After `boot`, expect a `boot` stage with detail `booted; bootstatus ready`
and the UDID in `context.udid`. After `build-run`, expect these stages.

| Stage | What passed means |
|---|---|
| `resolve` | The app entry and the simulator were found |
| `prepare` | The simulator is booted and its lock is held |
| `generate` | `xcodegen generate` ran. Skipped when the app directory has no `project.yml`. |
| `build` | `xcodebuild` built the scheme for that simulator. The log is `build.log`. |
| `install` | The built `.app` was installed |
| `launch` | The app started. The process ID is in `context.pid`. |
| `verify` | The process was still running three seconds later |

`build-run` does not boot the simulator. Run `boot` first. A passed `verify`
stage does not show that any screen is correct. Use a scenario for that.

**`sim boot` can shut down other simulators.** The cap is
`KIT_APPLE_MAX_SIMS` (default 2, shown as `max_sims` by `apple host status`).
To stay under it, `boot` shuts down booted simulators that hold no apple-kit
lock. If every other booted simulator holds a lock, `boot` blocks with
`sim_cap`.

| Command | What it changes | Proof |
|---|---|---|
| `sim boot` | Boots the simulator | Detail ends `bootstatus ready` |
| `sim shutdown` | Shuts it down | Detail `shutdown` |
| `sim erase` | Deletes all its content | Detail `erased kit-...` |
| `sim install <path.app>` | Installs a built app | Detail is the app path |
| `sim launch <bundle>` | Starts the app | `context.pid` |
| `sim terminate <bundle>` | Stops the app | Stage `terminate` passed |
| `sim build-run --app <slug>` | Builds, installs, launches | Stage `verify` passed |
| `sim verify-binary <bundle>` | Nothing | Detail lists version and UUIDs |

- `sim erase` only works on simulators whose name starts with `kit-`.
- Every command except `boot`, `shutdown` and `erase` needs a booted
  simulator and blocks with `is not booted` otherwise.
- `sim verify-binary --expected-uuid UUID` or `--expected-version VERSION`
  fails the stage when the installed binary does not match.
- `sim launch <bundle> --args <arguments>` passes launch arguments to the
  app. Put `--sim` before `--args`.
- A literal `--json` cannot be passed as a launch argument. It is always
  taken as the CLI flag, and putting `--` before it is rejected. When
  forwarding, the same holds for `--mac-host`, `--mac-repo`, `--mac-info` and
  `--pull`. Reordering does not help.

## Inspect and drive the simulator UI

These commands use AXe, a command-line tool that reads and drives the
simulator's accessibility tree. It must be on the Mac's PATH or at
`~/.local/bin/axe`.

```sh
apple sim ui --sim 00000000-0000-0000-0000-000000000000 --json
```

Expect a `ui` stage with detail such as `12 compact elements`. The elements
are in `context.ui`. Each has `label`, `id`, `role`, `value`, `frame` and
`enabled`. Use those labels and IDs in taps and scenario assertions.

| Command | What it changes | Proof |
|---|---|---|
| `sim ui [--full]` | Nothing | `context.ui` |
| `sim shot [--out PATH]` | Writes a PNG | Path in `artefacts` |
| `sim tap --label L`, `--id I` or `-x X -y Y` | Taps | Detail `input delivered` |
| `sim type <text>` | Types into the focused field | Detail `input delivered` |
| `sim swipe --direction D` or `--coords X1 Y1 X2 Y2` | Swipes | Detail `input delivered` |
| `sim button home`, `lock` or `siri` | Presses a hardware button | Detail `input delivered` |
| `sim openurl <url>` | Opens a URL | Stage `openurl` passed |
| `sim record start`, then `stop` | Writes an MP4 | `stop` detail starts `stopped; finalised` |

`input delivered` means AXe accepted the input. It does not mean the app
reacted. Run `sim ui` again, or use a scenario assertion, to check the
effect.

These commands change simulator state for the app under test.

| Command | What it changes |
|---|---|
| `sim location <lat> <lon>` | Sets the simulated location |
| `sim appearance light` or `dark` | Sets the appearance |
| `sim privacy grant`, `revoke` or `reset` `<service> [bundle]` | Changes a privacy permission such as `photos` or `location` |
| `sim push <bundle>` | Delivers a simulated push notification. Build it with `--title` and `--body`, or pass `--payload-file`. |
| `sim pair [watch] [phone]` | Pairs a watch simulator with a phone simulator. `--list` only lists pairs. |

## Replay a scenario

A scenario is a JSON file of scripted UI steps and assertions that
`scenario run` replays through AXe. It is not XCTest or XCUITest. The app
must already be installed on the simulator.

```json
{
  "name": "tick-smoke",
  "app": "com.example.tick",
  "steps": [
    {"action": "launch", "assert": [{"kind": "ui_contains", "id": "tick"}]},
    {"action": "tap", "id": "tick"}
  ],
  "assert": [
    {"kind": "ui_contains", "label": "Tick recorded", "timeout": 10},
    {"kind": "screenshot"}
  ]
}
```

```sh
apple scenario run tick-smoke.json --sim 00000000-0000-0000-0000-000000000000 --json
```

Expect exit 0 and these stages in order: `load`, `resolve`, `run`, `boot`,
`step-1-launch`, `step-1-assert-1`, `step-2-tap`, `assert-1` and `assert-2`. The path is read on the Mac. When you forward, the file must be in
the Mac checkout.

| Field | Meaning |
|---|---|
| `app` | Bundle ID that `launch` starts |
| `sim` | Optional simulator. `--sim` overrides it. |
| `steps[].action` | One of `launch`, `tap`, `type`, `swipe`, `wait`, `openurl` |
| `tap` | Needs exactly one of `label` or `id`. Optional `scroll` (`up` or `down`), `max_swipes` and `if_present`. |
| `type`, `openurl`, `swipe`, `wait` | Need `text`, `url`, `direction` and optional `seconds` |
| `launch` | Restarts the app. Optional `bundle` and `args`. |
| `assert` | A list on a step or on the scenario |

- `ui_contains` passes when an element's whole `label` or `id` equals the
  value. It waits up to `timeout` seconds, 10 by default. It saves the UI
  tree it saw as an artefact.
- `screenshot` saves a PNG. It compares nothing.
- A failed step or assertion stops the run and adds a `-screenshot` stage
  with a picture of the screen at that moment.
- A name with no path, such as `settings-smoke`, selects a scenario bundled
  with apple-kit unless a file of that name exists. `settings-smoke` drives
  the English Settings app.

### Let a model drive the simulator

`agent run` asks a model harness, which is the `codex` or `claude`
command-line tool on the Mac, to choose UI actions towards a goal. **It
sends screenshots and UI text to that model.** Run it only when a person
asked for it.

```sh
apple agent run --app demo --sim 00000000-0000-0000-0000-000000000000 \
  --harness codex --goal "Tap Tick and check the status" \
  --success "label:Tick recorded" --max-steps 6 --json
```

Expect `resolve` and `boot` stages, then `step-N` stages, then a `verdict`
stage, then a `scenario` stage. The
`verdict` stage passes only when the model said it was done and the
`--success` label or ID is in the live UI. Without `--success` the verdict
rests on the model's claim and carries `data.unverified` set to true. Treat
that as unproven.

| Flag | What it does |
|---|---|
| `--goal TEXT` | Required. What the model should achieve. |
| `--app` | Bundle ID or slug to launch first |
| `--success` | Exact label or ID that must be present. Prefix `id:` or `label:` to narrow. |
| `--max-steps N` | 1 to 50. Default 15. |
| `--harness` | `auto`, `codex` or `claude`. `auto` tries `codex` and falls back to `claude`. |
| `--model` | Model name for the chosen harness |

The run writes `scenario.json` to the evidence directory. Its `replay_gaps`
list names actions a scenario cannot replay. Review the file before you
reuse it.

## Install on a physical device

**Ask a person before any `device` command.** These commands reach a real
iPhone, iPad or Apple Watch paired with the Mac, and `deploy` signs with the
Apple account.

| Command | What it changes | Proof |
|---|---|---|
| `device list` | Nothing | `context.devices` |
| `device deploy --app <slug>` | Builds, signs, installs, launches | Stage `verify` passed |
| `device launch --app <slug>` | Starts the installed app | Stage `verify` passed |
| `device logs --app <slug>` | Copies the app's log file to the Mac | File in `artefacts` |
| `device crashlogs` | Copies recent crash reports to the Mac | Files in `artefacts` |

- `--device` takes a device name from `device list`, a UDID, or `watch`,
  `iphone` or `ipad`. Pass the UDID of the device you were given. A name
  matches the first device that carries it, and two devices can share a name.
  `watch`, `iphone` and `ipad` pick the first device of that kind, reachable
  ones first.
- Without `--device` the selector is the literal text `device`. That matches
  only a device with that name, so the command normally blocks with
  `device_unavailable:`.
- `device list --no-lock-probe` skips the check of each device's lock state.
- `device deploy --no-launch` installs and marks `launch` and `verify`
  skipped. `--ota` is not available and blocks with
  `ota is not available in apple-kit`.
- `device logs` copies `Documents/app.log` from the app's container.
  `--log-name` picks another `.log` file. `--tail N` sets how many lines go
  in the receipt. The default is 20, and 0 keeps the text out of the receipt.
  `--include-capture` also copies `Documents/last_capture.jpg`.
- `device crashlogs --app <slug> --limit N` filters to one app. The default
  limit is 3.
- `--no-bridge` on `deploy`, `launch`, `logs` and `crashlogs` stops the
  command from starting a network bridge to reach the device. A bridge that
  a command starts is left running after the command ends.
- `device deploy` signs in the mode the app's `apple.toml` entry sets. The
  default is `asc-auto`. In that mode `xcodebuild` may update provisioning
  profiles and register the device in the account. `signing = "manual"`
  uses the project's pinned settings.

## Inspect or change signing

**Ask a person before any `signing` command except `signing verify`.** The
others read or change an Apple developer account through the App Store
Connect API. How an app chooses a signing mode is in
[signing modes](https://github.com/suthakamal2/apple-kit/blob/main/docs/APPLE-TOML.md#signing-modes).

```sh
apple signing verify build/Demo.app --app-slug demo --json
```

`signing verify` audits a built `.app` on disk against the
`[apps.<slug>.signing_audit]` table in `apple.toml`. It changes nothing.
Expect `load`, `profile`, `profile-audit`, `codesign`, `entitlements` and
`summary` stages. It blocks when the table is missing, when the app has no
embedded profile, or when `codesign` is not available. `--project PATH`
names the `apple.toml` to use. A warning does not fail a stage. Read each
audit stage's `data.warnings` count and `data.findings` list even when the
receipt passed.

| Command | What it changes |
|---|---|
| `signing setup <p8_path> <issuer_id> <key_id>` | Stores API credentials on the Mac |
| `signing bundles list`, `bundles get <bundle_id>` | Nothing |
| `signing bundles register <bundle_id>` | Registers a bundle ID in the account |
| `signing caps enable <bundle_id> <capability>`, `caps ensure` | Enables capabilities on a bundle ID |
| `signing certs list`, `devices list`, `profiles list` | Nothing |
| `signing devices register <udid>` | Registers a device in the account |
| `signing devices sync` | Nothing. Reports devices the account lacks. |
| `signing devices sync --apply` | Registers every missing device |
| `signing profiles create`, `ensure`, `ensure-adhoc` | Creates a provisioning profile when needed |
| `signing profiles download <profile_id>` | Writes a profile file on the Mac |
| `signing pipeline <bundle_ids>` | Creates and installs a new profile for each bundle ID on every run. `--caps` also enables capabilities. |

Each of these has one stage, named after the command, with its text output
in `context.stdout`. Missing credentials block the stage with
`ASC credentials missing`. `signing pipeline` does not reuse a profile from
an earlier run, so list the existing profiles before you run it again.

## Run an iOS app on an Apple silicon Mac

The `mac` group builds an iOS app and runs it natively on the Mac, then
drives its window. `mac build` and `mac deploy` sign with account
credentials by default, so ask a person first.

| Command | What it changes | Proof |
|---|---|---|
| `mac build --app <slug>` | Builds and signs | Stage `build` passed |
| `mac deploy --app <slug>` | Builds, installs, launches | Stage `verify` passed |
| `mac tree` | Nothing | Elements in `context.stdout` |
| `mac wait` | Nothing | Stage `wait` passed |
| `mac shot [--out PATH]` | Writes a PNG | Path in `artefacts` |
| `mac press` | Presses one element | Stage `press` passed |
| `mac click` | Real mouse click | Stage `click` passed |
| `mac type --text T` or `--key K` | Real keyboard input | Stage `type` passed |
| `mac scroll` | Scrolls the window | Stage `scroll` passed |
| `mac window --move X,Y --size W,H --raise` | Moves or resizes the window | Stage `window` passed |

- `build` and `deploy` take `--signing asc-auto` or `--signing manual`. The
  default is `asc-auto`, whatever `apple.toml` says. `deploy --no-launch`
  installs without launching.
- The UI commands need `--app <slug>` or `--process <name>`. They pick an
  element with `--id`, `--label`, `--contains` or `--role`, and `--nth` when
  several match.
- `mac wait --gone` waits for an element to disappear. `--value-contains`
  waits for a value. `--timeout` sets the limit.
- `press` acts through the accessibility API inside the app. `click` and
  `type` send real input to the desktop and can land in another window.
