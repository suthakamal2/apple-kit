# Changes

This page lists what each version of apple-kit contains and what changed for
people who used it before. Terms such as receipt, stage and blocked are
defined in the [glossary](docs/README.md#glossary).

## 0.1.0

This is the first public version, and it has no Git tag.

### What you can do with it

- Create an app with `apple init <name>`. It writes a Core package (a
  Foundation-only Swift package with tests), a starter `apple.toml` and a
  README in `apps/<slug>/`.
- Check, build and test Core packages on Linux with `apple swift`. It uses
  `swift` from your `PATH` or, failing that, Docker and the `swift:6.0` image.
- Run commands from Linux against a Mac. By default, on a host that is not a
  Mac, `apple` forwards each command to the Mac over SSH and prints the Mac's
  result. [Run apple-kit on a Mac over SSH](docs/REMOTE.md) explains SSH
  forwarding.
- Boot simulators, and install, launch, screenshot and tap apps on them, with
  `apple sim`. `apple toolchain setup` creates the Kit simulators
  `kit-iphone`, `kit-ipad` and `kit-watch`.
- Replay a scenario, a JSON file of UI steps and assertions, on a simulator
  with `apple scenario run`. Scenarios drive the simulator through AXe. They
  are not XCTest or XCUITest.
- Let the Codex or Claude command-line tool drive a simulator towards a goal
  with `apple agent run`.
- Build, install and launch an app on a physical device, and copy its logs and
  crash reports, with `apple device`.
- Build, sign and run an iOS app on an Apple silicon Mac, as a Designed for
  iPad app, with `apple mac build` and `apple mac deploy`. Inspect and drive
  its window through accessibility with `apple mac tree`, `press`, `click`,
  `type` and the other `apple mac` commands.
- Manage development and ad hoc signing through the App Store Connect API with
  `apple signing`: bundle IDs, capabilities, certificates, devices and
  profiles. `apple signing verify` audits a built app.
- Run a command inside the Mac's GUI session with `apple exec`.
- See the host limits on a shared Mac with `apple host status`.
- Read the outcome of any command from its receipt. Every command exits 0 when
  it passed, 1 when it failed and 2 when it was blocked. The full rules are in
  [the receipt contract](docs/CONTRACT.md#exit-codes).
- Follow the [Tick example](examples/tick/) from a generated Swift package to
  a SwiftUI app and a repeatable simulator check, or give a coding agent the
  [apple-dev skill](skills/apple-dev/SKILL.md).

apple-kit does not archive apps, upload to TestFlight or the App Store, or
notarise. Over-the-air deployment is not available, so
`apple device deploy --ota` reports blocked.

### Changes if you used an earlier checkout

Device logs:

- `apple device logs` copies `Documents/app.log` by default. If your app
  writes another file, pass its name with `--log-name NAME.log`.
- `apple device logs` copies `Documents/last_capture.jpg` only when you pass
  `--include-capture`.
- `--tail 0` leaves the log text out of the receipt. The full log is still
  saved in the evidence directory. A negative `--tail` is rejected.

Signing:

- `apple signing pipeline` adds capabilities only when you name them with
  `--caps`. It still creates and installs profiles. Read
  [Signing modes](docs/APPLE-TOML.md#signing-modes) before you run an older
  script.
- `apple signing verify` treats the dot before the asterisk in a wildcard App
  ID such as `com.example.*` as a literal dot. The wildcard no longer matches
  `com.exampledemo`.

Simulators:

- A role (`iphone`, `ipad` or `watch`) whose Kit simulator does not exist
  gives a blocked receipt. Pass the UDID of an existing simulator, or run
  `apple toolchain setup` to create it.
- `apple toolchain setup` reports blocked when more than one simulator has a
  Kit simulator name, such as two named `kit-iphone`. Rename the ones you do
  not want, then run it again.
- `apple sim boot`, `apple sim build-run` and `apple sim pair` report blocked
  when they find no Xcode.

Swift packages:

- A directory that contains packages selects every package below it.
- The path of a package selects that package alone, even if other packages
  sit inside it.
- The path of a source file selects the nearest package that contains it.
- If `apple swift` cannot create its Docker build cache directory, for example
  one given with `--cache-dir`, the receipt is blocked instead of failed.

New apps:

- `apple init` requires the first ASCII letter or digit of a name to be a
  letter, so it rejects `3d-app`. It also rejects a platform listed twice,
  such as `--platforms ios,ios`. It writes nothing in either case.
- `apple init` overwrites an existing `README.md` in the app directory only
  when you pass `--force`.
- `apple init` refuses to write through a symbolic link at the app directory
  or anywhere below it. It writes nothing in that case. A symbolic link in the
  path to `--apps-dir` is still accepted.

Automation:

- Arguments after `--` belong to the command that `apple` runs, as in
  `apple exec -- <command>`. Put `--json` before the `--`. A `--json` after it
  goes to the child command.
- Two runs of the same command that start in the same second get separate
  evidence directories. Read the path from the receipt instead of predicting it.
