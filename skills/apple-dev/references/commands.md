# Command reference

Shape of every command:

```sh
apple [--json] <group> <verb> [options]
```

`--json` is accepted anywhere on the line and switches stdout to the receipt JSON. Prefer
it at the **end** so it does not interfere with argument parsing of verbs that accept
arbitrary flags.

## Discovering commands

```sh
apple --help                      # usage line + all groups
apple <group> <verb> --help       # a verb's flags (usage text is printed on stdout)
apple --version                   # the version, e.g. "apple-kit 0.1.0"
```

Never guess a group or verb name: run the help first. Two things look like commands but are
not: a group whose module is not part of the build returns a one-stage **blocked** receipt
(stage `load`), and a misspelled group prints `error: unknown group '…' (try `apple --help`)`
on stderr with exit code 2 and no receipt.

## Safe-driving rules

- **Always `--json` at the end.** Parse the receipt; do not grep human output.
- A receipt with a `blocked` stage (exit 2) is an *environment* problem: name the fix
  (boot the simulator, unlock the phone, free disk) rather than retrying as-is.
- A `failed` stage (exit 1) is a real error in the requested work: read `detail`, then
  fix the request. Retrying an identical failed command is wasted work.
- Never print credentials: ASC issuer ids, key ids and private-key paths are resolved from
  the Keychain or environment (`ASC_ISSUER_ID`, `ASC_KEY_ID`, `ASC_PRIVATE_KEY_PATH`) and
  must never be echoed into logs, receipts or chat. The CLI already replaces the issuer id
  with `<redacted>` in echoed command lines; keep it that way. Receipt `data` blocks carry
  environment-variable *names* only, never values.
- Artefacts (screenshots, logs, the receipt) live under `~/Library/Logs/apple-kit/<…>-<command>`;
  cite those paths in your report instead of re-running a command "to check".
- Verbs that drive simulators, devices, Xcode or the Aqua GUI domain need a logged-in macOS
  host. On a non-macOS host the CLI forwards them to a Mac over ssh by default; see
  [Running from a non-macOS host](#running-from-a-non-macos-host) below.

## Running from a non-macOS host

If you are driving apple-kit from a Linux box or container, the CLI re-runs your command
over `ssh` on a Mac unless you disable it:

- `--help` and `--version` are always answered locally; **every other verb is forwarded**
  (including portable ones like `init core`), so set `KIT_APPLE_REMOTE=0` for a local run.
- Forwarder-only flags, stripped before forwarding: `--mac-host H` (ssh destination),
  `--mac-repo P` (checkout path on the Mac), `--pull DIR` (scp allow-listed receipt
  artefacts back after the run), `--mac-info` (print the Mac's repo state and python
  version, run nothing).
- Environment fallbacks/overrides: `KIT_APPLE_SSH_HOST`, `KIT_APPLE_REPO`,
  `KIT_APPLE_PYTHON`, `KIT_APPLE_REMOTE` (`0` disables verb forwarding; `--mac-info` and
  `--mac-host` still force a forward).
- A missing `ssh` binary or an unreachable Mac is one stderr line and **exit 2**, no
  receipt — fix the transport, do not retry blindly.
- Quote Mac paths as `'~/...'` so *your* shell does not expand them first; the CLI warns
  when an argument looks like a path on the calling host.

Full contract: [`docs/REMOTE.md`](../../../docs/REMOTE.md).

## Group and verb inventory

Every group/verb below is real as of writing. Flags not shown here: get them from
`apple <group> <verb> --help` instead of guessing.

### `host`

The host group takes its verb as a positional choice; `status` is inspection, the other two
install or remove the host-guard LaunchAgent.

```sh
apple host status            # load, pressure, admission, build jobs/slots, guard state
apple host install-guard
apple host uninstall-guard
```

### `exec`

Runs a command inside the graphical (Aqua) session on the Mac, under the governor (build
admission, QoS clamp, shared lock). There is no sub-verb: the command itself is the
arguments. Useful options: `--via {auto,direct,broker,oneshot}`, `--timeout`, `--cwd`,
`--env KEY=VALUE` (repeatable), `--log PATH`, `--tail N`, `--status`, `--selftest`,
`--install-broker`, `--developer-dir`. Separate a command whose first argument looks like
an option with `--`. Note: like every group, `apple exec --help` prints that group's own
option list (see `docs/CONTRACT.md`).

### `toolchain`

Xcode selection, simulator runtimes, typecheck.

```sh
apple toolchain doctor --json            # what toolchains/runtimes exist on this host
apple toolchain setup --runtimes ios,watchos
apple toolchain typecheck --app demo     # typecheck an app's Swift via the project
apple toolchain probe-mcpbridge
```

Common optional flag for all four: `--developer-dir` (points at an Xcode without running
`xcode-select`).

### `sim`

```sh
apple sim boot --json
apple sim install path/to/Demo.app --json
apple sim launch com.example.demo --json
apple sim build-run --app demo --json
apple sim shot --out path/to/shot.png --json
```

All verbs take `--sim` (simulator name/UDID selector, default `iphone`) and
`--developer-dir`. The full verb list: `boot`, `shutdown`, `erase`, `install`, `launch`,
`terminate`, `openurl`, `ui`, `shot`, `tap`, `type`, `swipe`, `button`, `record`, `location`,
`appearance`, `build-run`, `push`, `privacy`, `pair`, `verify-binary`. Interaction verbs
(`tap`, `swipe`, `type`, `button`, …) drive the simulator UI; `push` sends an APNs payload
(`--title`, `--body`, `--badge`, `--payload-file`, …); `privacy` grants/revokes TCC
permissions; `pair` pairs a watch and phone simulator; `verify-binary` compares the
installed app's Mach-O UUID/version against expectations.

### `device`

Physical iPhone/iPad/Apple Watch over CoreDevice.

```sh
apple device list --json
apple device deploy --app demo --json
apple device launch --app demo --json
apple device logs --app demo --tail 50 --json
apple device crashlogs --json
```

`deploy` is the full pipeline: generate → signed build → install → launch → verify, with
`--no-launch` and `--device` selectors. `--ota` is accepted but reports itself blocked in
apple-kit (OTA hand-off is not available). `--no-bridge` — carried by `deploy`, `launch`,
`logs` and `crashlogs`, but not by `list` — skips starting the
tailnet bridge for devices off the Mac's LAN.

### `mac`

Builds, signs and deploys an iOS app natively on Apple silicon — the Designed for iPad
destination, never Catalyst or an iOS simulator — installing the signed app and verifying
the running code identity, plus element-level accessibility driving:
`build`, `deploy`; and `tree`, `press`, `click`, `type`, `scroll`, `wait`, `window`,
`shot` for accessibility queries and interaction.

```sh
apple mac build --app demo --no-launch --json
apple mac deploy --app demo --json
apple mac tree --app demo --json
apple mac shot --app demo --json
apple mac wait --app demo --contains "Done" --timeout 10 --json
```

`build`/`deploy` options: `--app`, `--signing {asc-auto,manual}`, `--no-launch`,
`--build-number` (digits-only CFBundleVersion stamp), `--developer-dir`. UI verbs select
the target element with `--app` / `--process` / `--pid` plus a finder (`--id`, `--label`,
`--contains`, `--role`, `--nth`); `window` accepts `--move X,Y`, `--size W,H`, `--raise`;
`scroll` accepts `--up`, `--amount`, `--steps`, `--max-rounds`, `--x-frac`, `--y-frac`;
`wait` accepts `--value-contains`, `--gone`, `--timeout`, `--interval`.

### `signing`

App Store Connect inspection and repair: bundle ids, capabilities, certificates, devices,
profiles; a one-shot `pipeline` that ensures profiles for several bundles; and `verify`,
which audits a built `.app` on disk (profile team, age and entitlements) — this one needs
no ASC network access and no ASC credentials.

```sh
apple signing bundles list --json
apple signing caps ensure com.example.demo apn --json
apple signing certs list --json
apple signing devices list --json
apple signing devices sync --json                        # dry run: connected vs registered/missing
apple signing devices sync --apply --platform IOS --json # register every missing device
apple signing profiles list --bundle-id com.example.demo --json
apple signing profiles ensure com.example.demo --json
apple signing pipeline com.example.demo com.example.demo.watchkitapp --json
apple signing verify path/to/Demo.app --json
```

`signing setup <p8_path> <issuer_id> <key_id>` stores API credentials into the keychain;
the credential values themselves are never printed. Verbs that talk to the ASC API accept
`--json` for machine-readable output.

### `init`

Scaffolds a new app project. The shipped verb, `core`, generates a Foundation-only **Core**
SwiftPM package under `<apps-dir>/<slug>/` — `Core/Package.swift`, a
`Sources/<Module>Core/<Module>Core.swift` type + capability protocol, a passing
`Tests/<Module>CoreTests` using a fake, `Core/.gitignore`, a `README.md` describing the
Core/Shell convention, and a starter `apple.toml` written **only if none exists yet**. The
generated package is "born green": it builds and tests immediately. Pure file generation —
no Apple tooling, runs on Linux.

```sh
apple init core demo-app --json                       # default platforms, ./apps/demo-app/Core
apple init demo-app --json                            # shorthand: same as `init core demo-app`
apple init core demo-vision --platforms macos,visionos --apps-dir apps --force --json
apple init list-templates --json                      # list the bundled template sets
```

Flags (exactly as `apple init core --help` prints them): `name` (positional, e.g.
`demo-app`); `--platforms` (comma-separated, default `macos,ios,watchos,visionos`; choices
`macos,ios,watchos,visionos,tvos`); `--apps-dir` (default `./apps`); `--force` (overwrite an
existing package). `core` refuses to overwrite without `--force` (a `failed` stage, exit 1).
`list-templates` takes no verb-specific flags. `apple init <name> ...` (where `<name>` is not
`core`/`list-templates` and does not start with `-`) is rewritten pre-argparse into
`apple init core <name> ...`, so both forms scaffold identically.

### `swift`

The portable Swift gate; see [`docs/SWIFT-GATE.md`](../../../docs/SWIFT-GATE.md) for the
full behaviour (package discovery, `SWIFT_GATE_EXCLUDE`, `SWIFT_REPO_ROOT`, the
native-vs-docker toolchain choice). Verbs:

```sh
apple swift discover --json                  # list discovered SwiftPM packages
apple swift check apps/demo/Core --json      # lint Apple-only imports and Swift guards (no build)
apple swift complexity Path/To/Sources --max-cc 15 --json
apple swift build apps/demo/Core --json
apple swift test apps/demo/Core --json       # swift build + swift test
apple swift all apps/demo/Core --json        # check + build + test (the CI gate)
apple swift guard --staged --json            # Swift 6 manifest / unsafe C global / diff concurrency guards
apple swift boundaries --root apps --require demo --forbid-import SwiftUI --json
```

`check`, `build`, `test` and `all` share this option set (copied from `--help`):
positional `packages` (package dirs/paths, default all), `--json`, `--image IMAGE` (Swift
docker image, default `swift:6.0`), `--native` (force native swift, no docker), `--docker`
(force docker, ignore native swift), `--cache-dir CACHE_DIR` (overrides the default
`$FAST_TMP/swiftci-cache/<sha1>`), `--step-timeout STEP_TIMEOUT` (per-step wall-clock
timeout in seconds, default 1200 or `SWIFT_GATE_STEP_TIMEOUT`), `--no-scratch-cache`
(disable the RAM-disk scratch cache), `--max-cc MAX_CC` (complexity ceiling, default 15),
and `--strict-complexity` (fail check when any Swift function exceeds `--max-cc`).

`complexity` takes positional paths (`PATH`, "Swift files or directories"), `--max-cc`,
`--json` and `--fail-over-ceiling` (exit non-zero if any unsuppressed function exceeds
`--max-cc`). `guard` takes `--staged` (staged git diff) or `--range` (a git range such as
`origin/main...HEAD` — mutually exclusive), `--strict-advisory` (exit non-zero on advisory
Swift 6 findings too) and `--json`. `boundaries` takes `--root` (packages directory,
default cwd), repeatable `--require NAME` (package that must exist and pass; default: all
discovered), repeatable `--forbid-import NAME`, repeatable `--forbid-pattern REGEX`
(case-insensitive text a package file must not contain) and `--json`.

Exit codes: `0` all selected packages passed; `1` a package failed check/build/test (a
compile error is a failure); `2` **blocked** — the gate could not run, and the stage detail
names why. The usual cause is a missing toolchain (neither native `swift` on PATH nor
working `docker`; detail contains `swift/docker unavailable`) — install one of the two and
re-run — but invalid arguments exit 2 the same way: `boundaries --forbid-pattern` with an
invalid regex (`invalid --forbid-pattern: …`) and `guard --range` with an invalid git range
(`git diff failed: …`).

### `scenario`

Runs a deterministic simulator scenario and asserts against live screens — the promoted,
replayable form of UI testing.

```sh
apple scenario run settings-smoke --json           # bundled scenario (installed with apple-kit)
apple scenario run path/to/scenario.json --json    # or an explicit JSON file
apple scenario run settings-smoke --sim "Demo iPhone" --json
```

Arguments/flags (exactly as `--help` prints them): `name` (positional: a bundled scenario
name — `settings-smoke` ships with apple-kit — or a JSON path), `--sim SIM` (fleet role,
name or UDID; default: the scenario's `sim`, else `iphone`), `--developer-dir`.

A scenario JSON has `name`, `app` (a bundle identifier), optional `sim`, `steps`, and
optional `assert`. Actions: `launch`, `openurl`, `tap` (optionally `scroll: up|down`,
`max_swipes`, and `if_present: true` for first-launch permission prompts — reported as
skipped if absent), `type`, `swipe` (`direction: up|down|left|right`), `wait` (`seconds`).
`type`, `swipe` (`direction: up|down|left|right`), `wait` (`seconds`).
A `tap` step selects its target by exactly one `label` or `id`. Assertions (per-step or
top-level `assert`)
are `ui_contains` (a label/id that must be present) or `screenshot` (artefact evidence).

Receipt stages: `load` (find + validate the scenario), `resolve` (pick the simulator),
`run` (execute under the simulator's exclusive lock). Exit 2 blocked cases include
`scenario not found: <name>`, `command unavailable: <binary>` and
`simulator <target>: expected one available match, found <n>; run toolchain setup` —
fix the named precondition rather than retrying.

### `agent`

`agent run` is an unattended computer-use loop: it drives the simulator towards a
natural-language goal using a subscription vision model (never metered API keys — those are
stripped from the child environment).

```sh
apple agent run --goal "open Settings and capture the build number" --json
apple agent run --goal "tap the done button" --app demo --sim iphone --max-steps 15 \
  --success label:Done --harness auto --json
```

Loop per step: observe (compact accessibility tree + screenshot) → ask the harness for ONE
next action as strict JSON (`tap`, `type`, `swipe`, `button`, `wait`, `done`, `fail`) →
execute it through the sim primitives → record. It stops on `done`/`fail` or at
`--max-steps`.

Flags (from `--help`): `--goal GOAL` (required, natural language); `--app APP` (bundle id
or an `apple.toml` app slug to launch first); `--sim SIM` (default `iphone`);
`--max-steps MAX_STEPS` (default 15, range 1–50); `--success SUCCESS` (exact label or id
that must be present — prefix `id:`/`label:` to narrow); `--harness {auto,codex,claude}`
(default `auto`: `codex exec` with a `claude -p` fallback); `--model MODEL` (for the chosen
harness; codex default `gpt-6.2-sol`); `--developer-dir`.

Semantics worth knowing:

- The simulator lock is held for the whole run (as in `scenario run`), so the screen does
  not move between observe and act.
- The model's `done` is a **claim, never a verdict**: the verdict stage passes only when
  the model said done **and** — when `--success` was given — a deterministic
  `ui_contains`-style check against the live UI tree passes; otherwise exit 1 with detail
  like "model claimed done but deterministic check failed". Without `--success`, the
  receipt marks the verdict `unverified`.
- Every run writes the executed actions as `scenario.json` (scenario v1 form) into the
  evidence directory, so a good run can be promoted to a deterministic `scenario run`
  regression.
- A missing harness binary, a harness non-zero exit or timeout fail the run (exit 1);
  a blocked stage inside the loop ("loop blocked before the model reached a conclusion")
  is exit 2.
