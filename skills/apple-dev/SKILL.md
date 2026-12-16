---
name: apple-dev
description: Use when a repository uses apple-kit, which shows as an `apple` CLI on PATH, an `apple.toml` file, or SwiftPM packages under `apps/*/Core`. Covers checking and testing portable Swift on Linux, building, running and UI-testing an app on a simulator on a Mac reached over SSH, and reading the JSON receipt each command returns. Do not use it for Swift or Xcode work in projects that do not use apple-kit.
---

# Work in an apple-kit repository

This skill tells a coding agent which `apple` command to run, on which
machine, and how to tell whether it worked. It assumes you start on Linux and
may have a Mac over SSH.

Project terms such as receipt, stage, Core package and Kit simulators are
defined in the
[glossary](https://github.com/suthakamal2/apple-kit/blob/main/docs/README.md#glossary).

## Know where each command runs

**On a host that is not macOS, every command is sent to the Mac over SSH
unless you set `KIT_APPLE_REMOTE=0`.** That includes `init` and `swift`. Help
and `--version` stay local unless you pass `--mac-host` or `--mac-info`.

- To work on Linux, put `KIT_APPLE_REMOTE=0` in front of the command and
  leave out `--mac-host` and `--mac-info`. Those two flags force SSH even when
  `KIT_APPLE_REMOTE=0` is set.
- On Linux, only `init`, `swift` and `host status` (which reports this
  machine, not the Mac) do useful work. Every
  other group needs the Mac. Run on Linux, most of them report a blocked stage
  such as `no Xcode found`. That means wrong host, not a broken project.
- SSH forwarding sends the command line only. It does not send your
  environment variables, and it sends no source files except those that
  `apple toolchain typecheck` uploads. The Mac runs the command in its
  own checkout, so your change must already be there.
- The built-in SSH host and Mac checkout are placeholders. Pass `--mac-host`
  and `--mac-repo` on every forwarded command. The Mac's Python has no flag.
  Set `KIT_APPLE_PYTHON` on your host if it is not
  `/opt/homebrew/bin/python3`.

The full rules are in
[where each command runs](https://github.com/suthakamal2/apple-kit/blob/main/docs/REMOTE.md#where-each-command-runs).

## Read the result

Add `--json` to every command, before any `--`. A command that ran prints one
JSON receipt on stdout. Parse it, then read the exit code.

| Exit | What it means |
|---|---|
| 0 | `ok` is true. Check that the stage you needed has status `passed`, not `skipped`. |
| 0 without a receipt | You gave a group but no command, so the group help was printed. Add the command. |
| 1 with a receipt | A stage failed, or no stage passed. Read each stage's `detail`, then `context.stdout` or its `log_path`. |
| 1 or 127 without a receipt | Over SSH, the Mac checkout or its Python is wrong. Read stderr. |
| 2 with a receipt | A stage is blocked. A prerequisite is missing. Do not edit code to get past it. |
| 2 without a receipt | Usage error or SSH failure. Read stderr. |

The full rule is in
[exit codes](https://github.com/suthakamal2/apple-kit/blob/main/docs/CONTRACT.md#exit-codes).
[references/receipts.md](references/receipts.md) shows how to check a receipt
in code. [references/troubleshooting.md](references/troubleshooting.md) maps
each reason text to a next step.

After a dropped SSH connection the outcome is unknown. Check the current
state before you repeat a command that writes.

## Check portable Swift on Linux

The Core package is the SwiftPM package at `apps/<slug>/Core`. It holds logic
that builds without Apple frameworks. The Swift gate is `apple swift all`. It
runs static checks, then builds, then runs the tests.

```sh
KIT_APPLE_REMOTE=0 apple swift all apps/<slug>/Core --json
```

Expect exit 0 and one stage named `all` with status `passed`. The receipt
does not count tests. To prove a new test runs, make it fail first. Expect
exit 1 and your test name in `context.stdout`. Then make it pass.

- `swift all` uses `swift` from PATH, or else Docker with the `swift:6.0`
  image. With neither, it exits 2 and `context.stdout` says
  `swift/docker unavailable`. Report that. `swift check` alone compiles
  nothing and is not a substitute.
- The static checks reject Apple framework imports in a Core package. Keep
  clocks, sensors and storage behind a protocol and fake them in tests. Do
  not add a `// swift-ci: allow-import` comment to get past the check.
- `apple init core <name>` creates files. Do not use `--force` as a retry. It
  overwrites the generated files.

Commands and flags are in
[references/commands.md](references/commands.md#check-build-and-test-portable-swift).

## Check the Mac before you use it

You cannot discover the Mac's details. Ask the person for the SSH alias, the
path of the Mac checkout, and the UDID of a simulator you may use. Then run
this from Linux.

```sh
apple --mac-host lab-mac --mac-repo '~/work/demo' --mac-info
```

Expect one line that starts `mac=lab-mac` and carries `head=`, `dirty=` and
`python=`. Stop if `head` is not the commit you mean to test.

```sh
apple --mac-host lab-mac --mac-repo '~/work/demo' toolchain doctor --json
```

Read each stage. A blocked `gui-session` stage means nobody is logged in at
the Mac's screen. You cannot fix that over SSH.

## Prove behaviour on a simulator

Pass `--sim` with the UDID on every `sim` and `scenario` command. Without it
the command uses the Kit simulator named `kit-iphone`.

1. `apple sim boot --sim <UDID> --json`. Check `context.udid`.
2. `apple sim build-run --app <slug> --sim <UDID> --json`. Expect the `build`,
   `install`, `launch` and `verify` stages to pass. `verify` shows only that
   the process was alive three seconds after launch.
3. `apple scenario run <file> --sim <UDID> --json`. A scenario is a JSON file
   of scripted UI steps and assertions replayed through AXe. Each assertion is
   its own stage. This is the step that proves behaviour.

A screenshot is evidence, not an assertion. Nothing in apple-kit runs
`xcodebuild test`, XCTest UI tests or XCUITest.

Add the same `--mac-host` and `--mac-repo` flags to each command when you
run it from Linux. The simulator commands are in
[references/commands.md](references/commands.md#build-and-run-an-app-on-a-simulator).

## Stop and ask a person

**Stop and ask before any command that touches an Apple account, signing
assets, a physical device or a simulator you were not given.** In practice:

- every `signing` command except `signing verify`
- every `device` command
- `mac build` and `mac deploy`, which sign with account credentials by default
- `sim erase`, and `sim boot` on a shared Mac. Boot can shut down another
  idle simulator to stay under the limit on booted simulators.
- `toolchain setup`, `exec --install-broker` and `host install-guard`, which
  change the Mac itself
- `agent run`, which sends screenshots and UI text to a model
- `mac press`, `mac click`, `mac type`, `mac scroll` and `mac window`, which
  change the Mac's desktop. `click`, `type` and `scroll` send real input

None of these is a diagnosis or retry step. apple-kit has no archive,
TestFlight, App Store or notarisation command, so do not look for one.

Receipts, logs, UI trees and screenshots can hold private data. Share only
what the person asked for. See
[preserve evidence](references/receipts.md#preserve-evidence).
