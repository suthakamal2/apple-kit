# Choose a command

Use `apple --help` for groups, `apple sim --help` for simulator verbs and
`apple sim launch --help` for flags. With nested verbs, continue to the leaf,
for example `apple signing profiles list --help`. Help describes the installed
version on the host answering the query. Run each work command separately and
[check its receipt](receipts.md) before continuing.

## Portable Swift

In a new, empty directory, run the following locally. The first command writes
files. Discovery and static checks need neither Swift nor Docker.

```sh
KIT_APPLE_REMOTE=0 apple init core demo --json
KIT_APPLE_REMOTE=0 apple swift discover --json
KIT_APPLE_REMOTE=0 apple swift check apps/demo/Core --json
```

1. Look for `apps/demo/Core` in the scaffold stage's `data.package`. Expect a
   Swift 6 package with Foundation source, tests and a Git ignore file, plus an
   app README and a starter `apple.toml` beside `Core/`. Generation runs no tests
   and creates no SwiftUI shell, Xcode project, signing setup or CI workflow.
2. Check that `context.stdout` from discovery includes that exact path. Discovery
   searches `apps/**/Package.swift` under `SWIFT_REPO_ROOT` or the current directory.
   It skips `.build`, `.swiftpm` and comma-separated paths in `SWIFT_GATE_EXCLUDE`.
   A custom `init core --apps-dir` outside this tree requires a separate SwiftPM workflow.
3. Confirm that `check` examined the intended package. Omitting paths selects all
   discovered packages. A bare `Core` can match several. A parent path
   selects all packages below it, unless it names an exact package, which selects that package alone. Check the paths
   in `context.stdout` before reporting coverage.

Choose a lowercase slug starting with an ASCII letter. `apple init demo` is shorthand
for `apple init core demo`, so use the explicit form to avoid accidental writes
from a misspelt verb. `--platforms ios,macos` changes SwiftPM deployment targets.
List each platform once. By default, an existing `Core/` or README blocks
generation. Inspect both before using `--force`, which can replace source, tests
and the README. An existing `apple.toml` is preserved.

For a trusted package, `KIT_APPLE_REMOTE=0 apple swift all apps/demo/Core --json`
checks, builds and tests. `swift test` builds and tests without the static gate.
Both prefer native Swift on PATH and otherwise use Docker. Select `--native` or
`--docker` explicitly when it matters. Builds can run project code and fetch
dependencies or images. Local execution alone does not imply offline operation.

Use `swift guard --staged` for a Git diff, `swift complexity` with
`--fail-over-ceiling` to enforce a threshold, and `swift boundaries` for explicit
import or pattern restrictions. Check verb help for their distinct selectors.

## Mac host

The remaining workflows assume execution on a trusted Mac with the project
available there. For a local Mac, run from the project root. For a remote Mac,
verify the SSH alias, checkout and Python interpreter first. This example
**contacts the named host**. Replace the synthetic values before use.

```sh
KIT_APPLE_PYTHON=/Users/builder/.venv/bin/python3 \
  apple --mac-host lab-mac --mac-repo '~/work/demo' --mac-info
```

Check the reported Git revision, dirty file count and Python version. This probe
prints text and does not verify that Python can import `apple_kit`. Use the same
host, checkout and interpreter for the work command. For example, on a non-Mac
client with forwarding enabled, set the values for one call.

```sh
KIT_APPLE_REMOTE=1 KIT_APPLE_SSH_HOST=lab-mac KIT_APPLE_REPO='~/work/demo' \
  KIT_APPLE_PYTHON=/Users/builder/.venv/bin/python3 apple toolchain doctor --json
```

- On macOS, pass `--mac-host` to force a remote run. On any host, `--mac-host`
  and `--mac-info` override `KIT_APPLE_REMOTE=0`. The `[remote]` table in
  `apple.toml` does not configure the forwarder.
- The Mac runs `python -m apple_kit` from the named checkout. Ensure the chosen
  interpreter has apple-kit installed. Repeat your host, checkout and interpreter
  settings on each remote call. The remaining examples show local Mac commands.
  Use paths relative to the Mac checkout or absolute Mac paths.
- Remote `toolchain typecheck` can upload explicitly named local files. Use
  relative paths without `..` and keep the total at or below 5 MiB. With
  `--app demo --dirty` it can also upload modified and untracked Swift and project
  files under `apps/` and `clients/`. Review the selection before transmitting it.
- `apple toolchain doctor --json` checks Xcode, runtimes, GUI tools, the Kit
  simulator fleet and physical devices. Check the relevant stages individually.
  `apple host status --json` reports resource limits and load.
- `apple exec --status --json` inspects the GUI session and broker. `exec` runs
  arbitrary commands as the Mac user. The broker provides no sandbox.
  `exec --install-broker` and `host install-guard` change background services.

## Simulator

For an existing app, identify the `apple.toml` **on the execution host**. Discovery
uses an existing `APPLE_KIT_PROJECT` file, then the nearest file in or above the
working directory, then a single `apps/*/apple.toml` below it. A missing override
can fall through to another project. Verify the file exists and inspect its contents.

The simulator examples use the Tick app from the apple-kit checkout. To
prepare it, run `sh /path/to/apple-kit/examples/tick/prepare.sh` in a fresh
directory on the Mac with `apple` installed. This adds an XcodeGen shell to a
new Core package and runs a static check. It needs XcodeGen for the later build.

For `[apps.tick]`, `--app tick` selects the project entry. `com.example.tick` is
the corresponding bundle ID. Check the app’s `project`, `scheme`, `bundle` and
`dir` relative to the TOML file. For a different scaffold, add
a real app target that depends on the Core package, update the starter paths
and replace the placeholder identifiers. A `project.yml` in the app directory
can trigger XcodeGen, including during `toolchain typecheck --app tick`.

Select an existing simulator by UDID. Read `data.fleet` in the doctor's `fleet`
stage for Kit roles. To list other available simulators in the Mac GUI session,
use `apple exec --json -- xcrun simctl list devices available` and inspect
`context.stdout`. Roles `iphone` (default), `ipad` and `watch` mean the named
`kit-*` simulators. A missing role blocks without provisioning a simulator.
Exact names must be unique. Pass the verified UDID every time, including for
scenarios. Do not rely on `[defaults].simulator`.

Before booting, check other users' work. To enforce its cap, `sim boot` can
shut down other simulators without an apple-kit lock. With `SIM_UDID` set in
the calling shell, run one step at a time.

```sh
apple sim boot --sim "${SIM_UDID:?}" --json
apple sim build-run --app tick --sim "${SIM_UDID:?}" --json
apple sim ui --sim "${SIM_UDID:?}" --json
apple sim shot --sim "${SIM_UDID:?}" --json
```

Check `context.udid` after boot. `build-run` needs a booted simulator. It
builds, installs, launches and checks that the process is still running after
three seconds. For a prebuilt simulator app, use the following two commands in
place of `build-run`. Put simulator options before any `--args` launch arguments.

```sh
apple sim install build/Tick.app --sim "${SIM_UDID:?}" --json
apple sim launch com.example.tick --sim "${SIM_UDID:?}" --json
```

Read `context.ui` for accessible IDs and labels. AXe (`axe`) is required for
UI inspection and interaction. For a specific build, use `sim verify-binary`
with the bundle ID and a known `--expected-uuid` or `--expected-version`.
Treat `erase`, `privacy`, `pair` and other state changes as separate operations.

## UI tests

Use a reviewed scenario on an isolated simulator with the app already installed.
Save this example as `tick-smoke.json` in the Mac working directory. It
restarts Tick, waits for the button, taps it and checks the updated label.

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
apple scenario run tick-smoke.json --sim "${SIM_UDID:?}" --json
```

Check the individual assertion stages. `ui_contains` matches an exact `id`
or `label`. A screenshot records evidence without comparing pixels. The bundled
`settings-smoke` scenario checks the English Settings UI. A local file matching
the supplied name takes precedence. Inspect steps such as `openurl`, `tap` and
`type` for effects beyond the intended app.

Use `agent run` only when model access to the goal, screenshots, accessibility
text and prior actions is authorised. Use synthetic data. Pin an approved
harness because `auto` can fall back from Codex to Claude.

```sh
apple agent run --app tick --sim "${SIM_UDID:?}" --harness codex \
  --goal "Tap Tick and verify the status" --success "label:Tick recorded" --max-steps 6 --json
```

Require the `verdict` stage to pass its live selector check. Without `--success`,
a model claim can pass with `data.unverified = true`. Inspect any generated
`scenario.json` for sensitive text and `replay_gaps` such as coordinate taps or
hardware buttons. Resolve gaps and rerun deterministically before relying on it.

## Devices, signing and Mac apps

These examples assume an existing project configured for signing, with a
verified `[apps.demo]` entry. The Tick simulator tutorial uses placeholder IDs.

### Physical device

Use `apple device list --no-lock-probe --json` and match
the intended `context.devices[]` entry. Pin its CoreDevice identifier or hardware
UDID. Names can collide and type aliases such as `iphone` can pick the first
candidate. The default selector is the literal `device`. Check the app's
signing mode, team, bundle and destination before an authorised install.

```sh
apple device deploy --app demo --device "${DEVICE_ID:?}" --no-bridge --json
```

`--no-bridge` avoids starting a network bridge. `--no-launch` still installs
the app and skips launch and verification. OTA deployment is unavailable.
Use the same selector for `launch`, `logs` and `crashlogs`. A started
bridge can remain active after the command finishes.

```sh
apple device logs --app demo --device "${DEVICE_ID:?}" --no-bridge --log-name app.log --tail 0 --json
```

This copies the app’s complete `Documents/app.log` into evidence and omits
its text from the receipt. Without `--tail 0` the default is 20 lines. Only
add `--include-capture` if the user wants `Documents/last_capture.jpg` too.
Keep both files private.

### Signing

The device build defaults to `asc-auto` unless the app sets
`signing = "manual"`. Automatic signing allows Xcode to update provisioning and
register devices. Confirm that those account changes are in scope.
For an offline audit of an already signed build, configure
`[apps.demo.signing_audit]` and provide a build with an embedded profile.

```sh
apple signing verify build/Demo.app --project apple.toml --app-slug demo --json
```

This checks the profile and entitlements using local tools including `codesign`.
Inspect warning findings even on success. App Store Connect queries require
credentials. `signing devices sync` previews registration by default. Adding
`--apply` registers **every** missing device in scope. `setup` stores credentials,
`profiles download` writes files, and `register`, `enable`, `ensure`, `create`
and `pipeline` operations can change the account. The pipeline creates and installs
a profile for each bundle on every invocation. It adds capabilities only if
`--caps` is supplied. Inspect existing profiles before retrying.

### Apple silicon Mac

`mac build` builds a signed iOS app for the Designed for
iPad destination. `mac deploy` also installs it and normally launches it. Both
default to `--signing asc-auto` independently of the project's signing mode.
Pass `--signing manual` for a project with pinned manual settings. For a running
app, inspect `apple mac tree --app demo --json` before targeting a specific
element. `click` and `type` can send real desktop input.
