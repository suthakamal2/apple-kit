# Changes

## Unreleased

### For people using earlier checkouts

- **Device logs.** The default file is now `Documents/app.log`. Use
  `--log-name NAME.log` for an existing app’s filename. Photos require
  `--include-capture`. A zero tail now omits the log text from the receipt,
  and negative counts are rejected. The full log is still saved to disk.
- **Signing.** `apple signing pipeline` now adds capabilities only when
  explicitly requested with `--caps`. It still creates and installs profiles.
  Check the [signing guide](docs/APPLE-TOML.md#signing-modes) before running
  older scripts. Profile checks now retain the literal dot in a wildcard
  such as `com.example.*`.
- **Simulators.** Looking up a missing `iphone`, `ipad` or `watch` role
  returns a blocked receipt. Pass an existing simulator UDID or deliberately
  run `apple toolchain setup`. Setup stops on duplicate role names so you
  can decide which simulators to rename.
- **Swift.** A parent directory selects every package below it. An exact
  package path selects that package alone, even if it contains other packages.
  A source path selects its nearest enclosing package.
- **Scaffolding.** Names yielding a digit-leading slug and repeated platforms
  fail before generation. Existing app READMEs require `--force`. The generator
  refuses symbolic links inside generated output paths.
- **Automation.** Arguments after `--` belong to the child. Move apple-kit's
  `--json` before the separator. Concurrent commands now keep separate evidence
  directories. Read the path from the receipt. Missing Xcode for simulator
  builds and pairing, and unavailable Docker cache directories, produce
  blocked receipts.

### Examples and documentation

- Follow [Tick](examples/tick/) from a generated Swift package to a SwiftUI
  app and a repeatable simulator assertion.
- Start with the [CLI walkthrough](README.md#try-the-cli) or give a coding
  agent the [apple-dev skill](skills/apple-dev/SKILL.md).
