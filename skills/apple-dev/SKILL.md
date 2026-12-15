---
name: apple-dev
description: Drive the apple-kit CLI to build, sign, install, deploy and test Apple apps from an AI coding agent. Use it when the agent needs to scaffold a new app's core SwiftPM package, boot or drive an iOS simulator, install/launch/screenshot an app, run deterministic UI scenarios, do unattended goal-driven simulator testing, build/test/gate portable Swift packages on Linux (docker or native swift), typecheck Swift, deploy to a physical device, inspect or repair App Store Connect signing profiles and entitlements, or run any macOS/iOS tooling through a receipt-based, machine-readable command line instead of calling simctl/xcodebuild directly — including from a non-macOS host, where apple-kit forwards commands over ssh to a Mac.
---

# apple-dev — driving the apple-kit CLI

apple-kit is a stdlib-only CLI (`apple <group> <verb>`) that builds, signs, deploys and
tests Apple apps. It executes Apple tooling on macOS, and every verb handler reports
through a JSON **receipt** (stages, artefacts, exit codes), so an agent can run it from any
host that can reach the Mac and parse stdout. (Command-line errors and `--help` print to
stderr/stdout with no receipt; an uncaught traceback would be a bug.)

The three rules that keep an agent out of trouble:

1. **Always pass `--json`** (put it at the end of the command). The receipt JSON on stdout
   is the only trustworthy report; prose output is for humans.
2. **Read the receipt, then decide.** Stage statuses (`passed`/`failed`/`blocked`/`skipped`)
   and `artefacts` paths tell you what happened; the process exit code (`0` ok, `1` failed,
   `2` blocked) tells you how to react.
3. **Exit code `2` means the environment or the command line was blocked** — do not retry
   blindly. Fix the precondition the `blocked` stage names, or fix the arguments. Verb help
   is not a blocked case: `apple <group> <verb> --help` prints the verb's usage on stdout
   and exits `0` (group-level `apple <group> --help` prints the top-level usage, also `0`).

You can drive apple-kit from a Linux box too: without `KIT_APPLE_REMOTE=0`, non-help
invocations are forwarded over ssh to a Mac (see
[commands.md](references/commands.md) and [`docs/REMOTE.md`](docs/REMOTE.md)).

References:

- [commands.md](references/commands.md) — how to discover and run commands safely, full group/verb inventory
- [receipts.md](references/receipts.md) — the receipt JSON contract, `--json`, evidence paths
- [troubleshooting.md](references/troubleshooting.md) — the failure modes you will meet and what to do
