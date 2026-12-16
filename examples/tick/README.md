# Tick: from a Swift test to an iPhone screen

This tutorial takes one small app from a Swift package test on Linux to a
running iPhone simulator and a repeatable UI check on a Mac. Follow it to see
how apple-kit connects the two halves of an app.

Tick is a one-button app. The package's test passes a fake time of 42 to
`Heartbeat.ticked(using:)`. The [SwiftUI app](App/Sources/TickApp.swift) passes
a real clock to the same method. Tapping **Tick** changes **Ready** to
**Tick recorded** and shows the time. The app uses no accounts and no network
services.

## What you need

- Section 1 runs on Linux or macOS. It needs an apple-kit checkout with the
  [CLI installed](../../README.md#try-the-cli), and either Swift 6 or Docker.
- Sections 2 to 4 run on a Mac. They need full Xcode, an installed iOS
  simulator runtime, `xcodegen` on PATH and a logged-in desktop session (a GUI
  session). Section 3 also needs the `axe` executable on PATH or in
  `~/.local/bin`.

To run the whole tutorial, run every section on the Mac. The commands share
the shell variables `example`, `work` and `SIM_UDID`, so use one shell from
start to finish.

## 1. Build and test the Core package

The Core package is the portable Swift package that holds the app's logic. Run
these commands from the root of the apple-kit checkout:

```sh
example="$PWD/examples/tick"
export KIT_APPLE_REMOTE=0
work=$(mktemp -d)
cd "$work"
sh "$example/prepare.sh"
apple swift all apps/tick/Core --json
```

[`prepare.sh`](prepare.sh) runs `apple init` to generate `apps/tick/Core`,
copies [App](App/) beside it, changes `dir` in the generated `apple.toml` (the
project file) from `Core` to `App` and runs the static checks. It prints
`OK  init core`, then `OK  swift check`, and ends with `PASS`. It refuses to
replace an existing `apps/tick` and exits 1, so start in an empty directory.

`KIT_APPLE_REMOTE=0` keeps every command on this machine. Without it, apple-kit
on Linux sends commands to a Mac over SSH.

`apple swift all` builds the package and runs its test, with `swift` from PATH
or, failing that, Docker and the `swift:6.0` image. It prints a receipt, the
JSON report of the run, which lists each stage (step) of the command with its
status. Check for `"ok": true` and a stage named `all` with the status
`passed` before you continue. Exit code 0 means passed, 1 failed and 2
blocked. [Exit codes](../../docs/CONTRACT.md#exit-codes) has the details.

The [XcodeGen spec](App/project.yml) adds the package at `../Core`, links the
`TickCore` library and uses the same scheme (`Tick`) and bundle ID
(`com.example.tick`) as `apple.toml`. Copy that wiring into your own app.

## 2. Build and launch the app on a simulator

Sections 2 to 4 continue in the same shell on the Mac where you ran section 1.
Choose a disposable iPhone simulator, because the sample installs
`com.example.tick` on it. If booting it would exceed apple-kit's limit on
booted simulators, `apple sim boot` shuts down other booted simulators that no
apple-kit command holds, even one you are using in Simulator. Check for other
work on the Mac first.
[HOST.md](../../docs/HOST.md) explains the host limits.

```sh
xcodegen --version
xcrun simctl list devices available
```

`xcodegen --version` prints a version number. The device list groups
simulators by runtime. Each line shows a device name, then its UDID in
parentheses, then its state, such as `Shutdown` or `Booted`, in a second pair
of parentheses.

Set `SIM_UDID` to the UDID of the iPhone you chose. It has the form
`00000000-0000-0000-0000-000000000000`. Some device names also contain
parentheses, so take the one just before the state. Keep this variable in the same shell. If the
simulator is already booted, you can skip the boot command and leave it
running at the end.

```sh
export SIM_UDID='REPLACE_WITH_IPHONE_SIMULATOR_UDID'
export APPLE_KIT_PROJECT="$work/apps/tick/apple.toml"
apple sim boot --sim "$SIM_UDID" --json
apple sim build-run --app tick --sim "$SIM_UDID" --json
```

`APPLE_KIT_PROJECT` tells apple-kit which project file to read. In the
`apple sim boot` receipt, the stages `resolve` and `boot` pass, and the
`resolve` stage shows your UDID. In the `apple sim build-run` receipt, check
that the context names your UDID and that the stages `resolve`, `prepare`,
`generate`, `build`, `install`, `launch` and `verify` passed. `generate` runs
XcodeGen on `App/project.yml`. `verify` checks that the app is still running
three seconds after launch.

Open Simulator and tap **Tick**. **Ready** changes to **Tick recorded** and the
time appears below it.

## 3. Turn the tap into a repeatable check

A scenario is a JSON file of scripted UI steps and assertions that
`apple scenario run` replays on a simulator through AXe. It is not an XCTest
UI test. This [scenario](scenario.json) relaunches the installed app, waits
for **Ready**, taps the control with the accessibility identifier `tick` and
requires the label **Tick recorded**. No model is involved.

```sh
apple scenario run "$example/scenario.json" --sim "$SIM_UDID" --json
```

Check for `"ok": true`. The receipt has `load`, `resolve`, `run` and `boot`
stages, one stage per step (`step-1-launch`, `step-2-tap`) and one per
assertion (`step-1-assert-1`, `assert-1`). Each should show `passed`. Each assertion saves the UI tree it checked as a JSON
file in the evidence directory, the per-run directory that holds the receipt
and logs.

If an assertion fails, the scenario also saves a screenshot. Inspect the UI
tree with `apple sim ui --sim "$SIM_UDID" --json` and compare its labels and
identifiers with the scenario. A screenshot alone does not show which
identifier a control has.

## 4. Shut down the simulator you started

```sh
apple sim shutdown --sim "$SIM_UDID"
```

The command prints `OK  sim shutdown`. Shutdown keeps the installed app. The
project stays in `$work`. Receipts and logs stay in `~/Library/Logs/apple-kit`
on the machine that ran each command.

## When something stops

| Symptom | Check |
|---|---|
| No package found | Run from `$work`. `apple swift discover` should list `apps/tick/Core`. |
| `app directory unavailable` | Check that `$APPLE_KIT_PROJECT` exists and contains `[apps.tick]` with `dir = "App"`. |
| Blocked on host load or no GUI session | Run `apple host status` and `apple exec --status`. Wait for resources or log in to the Mac. |
| The `generate` stage fails | Run `xcodegen --version` and read `generate.log` in the evidence directory. |
| No UI tree | Check that AXe is installed on the Mac and that the app is on screen. |
