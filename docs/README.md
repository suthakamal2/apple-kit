# Find the right page

This page lists the apple-kit documentation by what you want to do. It also
defines the terms the other pages use.

## Start here

| You want to | Read |
|---|---|
| Try the CLI on Linux, without a Mac | [README: try the CLI](../README.md#try-the-cli) |
| Connect a Mac and run commands on it over SSH | [Run apple-kit on a Mac over SSH](REMOTE.md) |
| Share one Mac between people and agents | [Share one Mac between people and agents](HOST.md) |
| Write `apple.toml` for an app you already have | [Describe your apps in `apple.toml`](APPLE-TOML.md) |
| Read results from a script or an agent | [Read the result of a command](CONTRACT.md) |
| Understand what the Swift checks do | [Check, build and test Swift packages](SWIFT-GATE.md) |
| Check what the tool can touch, send and store | [Security](../SECURITY.md) |
| Follow a worked example from source to simulator | [The Tick tutorial](../examples/tick/) |
| Give a coding agent its instructions | [The apple-dev skill](../skills/apple-dev/SKILL.md) |
| Change apple-kit itself | [Contributing](../CONTRIBUTING.md) |

The full list of commands is in the skill's
[command reference](../skills/apple-dev/references/commands.md). You can also
run `apple --help`, or `apple <group> --help` for one group.

## Glossary

The terms are in alphabetical order.

| Term | Meaning |
|---|---|
| app target | The Xcode target that holds your SwiftUI and Apple-framework code. It is built on the Mac. |
| `apple.toml` (the project file) | The configuration file for your apps. `apple init` writes one to `apps/<slug>/apple.toml`, and an existing repository can keep one at its root. [Describe your apps in `apple.toml`](APPLE-TOML.md) lists its keys. |
| artefact | A file or directory that a command produced and listed in its receipt. |
| blocked | A stage status. The stage could not do its work because something outside the code under test is missing, such as a toolchain, a simulator or a GUI session. A receipt with a blocked stage and no failed stage exits 2. |
| broker | A per-user launchd agent on the Mac that runs commands inside the GUI session for a caller outside it, such as an SSH login. `apple exec` uses it, and so do the simulator and device commands. If it does not answer, apple-kit falls back to a one-shot launchd job. |
| command, group | `apple sim boot` is the `boot` command in the `sim` group. |
| Core package | The Swift package that holds your app logic, at `apps/<slug>/Core`. It has no UI code, so it can be built and tested on Linux. |
| evidence directory | The directory created for one run of a command, under `~/Library/Logs/apple-kit/`. It holds the receipt, logs and screenshots. |
| GUI session | A logged-in desktop session on the Mac. Simulator UI and accessibility commands need one. The CLI's own messages call it an Aqua session. |
| host limits | The caps apple-kit applies on a shared Mac: concurrent builds, booted simulators, free disk and load. [Share one Mac](HOST.md) is their home. |
| Kit simulators | The three simulators that `apple toolchain setup` creates: `kit-iphone`, `kit-ipad` and `kit-watch`. You select them by the roles `iphone`, `ipad` and `watch`. |
| the Mac | The macOS machine with Xcode that runs forwarded commands. |
| Mac checkout | The Git working directory on the Mac in which forwarded commands run. |
| model harness | The Codex or Claude command-line tool that `apple agent run` calls to choose its next action. |
| receipt | The JSON report of one command. `--json` prints it, and every run saves it as `receipt.json` in the evidence directory. [Read the result of a command](CONTRACT.md) defines it. |
| scenario | A JSON file of scripted UI steps and assertions. `apple scenario run` replays it on a simulator through AXe. It is not XCTest or XCUITest. |
| slug | The name of an app's table in `apple.toml`, `demo` in `[apps.demo]`, passed as `--app demo`. `apple init` derives it from the name you give, in lower case with hyphens, and also uses it as the app's directory under `apps/`. |
| SSH forwarding | On a host that is not a Mac, `apple` sends the command line to the Mac over SSH and prints the Mac's result. [Run apple-kit on a Mac over SSH](REMOTE.md) is its home. |
| stage | One step of a command, recorded in the receipt with a name and a status: passed, failed, blocked or skipped. |
| Swift gate | The checks that `apple swift` runs on a Core package: static checks, a build and the tests. |
| UDID | The unique identifier of a simulator or a device. |
