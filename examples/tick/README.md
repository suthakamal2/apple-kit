# Tick · from a Swift test to an iPhone screen

Tick is a one-button app. The package's test injects a fake time of 42. The
[SwiftUI app](App/Sources/TickApp.swift) supplies a real clock to the **same**
`Heartbeat.ticked(using:)` method. Tapping **Tick** changes **Ready** to
**Tick recorded** and displays the time. The example uses no accounts or network
services in the app.

## 1. Assemble the sample

Start in the apple-kit checkout with the [CLI installed](../../README.md#try-the-cli).
Use one shell for all steps. You can run this first section on Linux or macOS.
For the whole tutorial, start on the Mac.

```sh
example="$PWD/examples/tick"
export KIT_APPLE_REMOTE=0
work=$(mktemp -d)
cd "$work"
sh "$example/prepare.sh"
apple swift all apps/tick/Core --json
```

The [script](prepare.sh) generates `apps/tick/Core`, copies [App](App/) beside
it, changes `dir` in the generated `apple.toml` to `App` and runs static checks.
It refuses to replace `apps/tick`. The last command requires Swift 6 or Docker.
Check for a passing `all` stage before continuing.

The [XcodeGen spec](App/project.yml) points to `../Core`, links the
`TickCore` library and uses the same scheme and bundle ID as the app descriptor.
That's the wiring to copy into your own app.

## 2. Choose an iPhone simulator

Use a logged-in Mac with full Xcode, an installed iOS simulator runtime and
`xcodegen` on PATH. Check the available devices and pick a disposable iPhone.
The sample installs `com.example.tick` there. Booting can shut down other
simulators when apple-kit reaches its limit, so check for other work first.

```sh
xcodegen --version
xcrun simctl list devices available
```

Set `SIM_UDID` to the identifier in parentheses beside your chosen iPhone.
Keep this variable in the same shell. If the device is already booted, you
can skip the boot command and leave it running at the end.

```sh
export SIM_UDID='REPLACE_WITH_IPHONE_SIMULATOR_UDID'
export APPLE_KIT_PROJECT="$work/apps/tick/apple.toml"
apple sim boot --sim "$SIM_UDID" --json
apple sim build-run --app tick --sim "$SIM_UDID" --json
```

Check that the receipt names your UDID and that `generate`, `build`, `install`,
`launch` and `verify` passed. The last stage checks that the process survived
three seconds. Open Simulator and tap **Tick** to test the behaviour.

## 3. Turn the tap into a repeatable test

With the `axe` executable available on PATH or in `~/.local/bin`, run the
[scenario](scenario.json). It relaunches the installed app, waits for **Ready**,
taps the control with accessibility identifier `tick` and requires the new label.
This uses no model.

```sh
apple scenario run "$example/scenario.json" --sim "$SIM_UDID" --json
```

If the assertion fails, inspect the UI tree with
`apple sim ui --sim "$SIM_UDID" --json`. Compare the label and identifier
with the scenario. A screenshot alone cannot establish that the tap worked.

## 4. Stop the simulator you started

```sh
apple sim shutdown --sim "$SIM_UDID"
```

Shutdown preserves the installed app. The project stays in `$work` and the
evidence stays in `~/Library/Logs/apple-kit` on the executing host.

## When something stops

| Symptom | Check |
|---|---|
| No package found | Run from `$work`. `apple swift discover` should list `apps/tick/Core`. |
| App or directory unavailable | Verify `$APPLE_KIT_PROJECT` exists and contains `[apps.tick]` with `dir = "App"`. |
| Blocked on host load or no GUI session | Check `apple host status` and `apple exec --status`. Wait for resources or sign in to the Mac. |
| Generation fails | Check `xcodegen --version` and inspect the generation log. |
| No UI tree | Confirm AXe is available on the executing Mac and the intended app is visible. |
