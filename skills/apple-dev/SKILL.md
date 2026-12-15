---
name: apple-dev
description: Use apple-kit to scaffold and check SwiftPM packages, build or test Apple apps on a Mac, drive simulators, inspect signing, or deploy to an authorised device. Use for the apple CLI, apple.toml projects, remote Mac execution and JSON receipts.
---

# Drive apple-kit

## Choose the host first

On non-macOS hosts, `apple` forwards work over SSH by default, **including
`init` and `swift`**. Set `KIT_APPLE_REMOTE=0` for local work. Omit `--mac-host`
and `--mac-info` when staying local. Either flag forces SSH even with forwarding
disabled. Plain help and version queries stay local.

Start with a local check that needs only Python 3.11+ and an installed CLI.

```sh
apple --version
apple --help
apple sim --help
apple sim build-run --help
KIT_APPLE_REMOTE=0 apple init list-templates --json
```

Expect a passed `scaffold` stage listing `core-shell` in `data.templates`.
From an apple-kit source checkout, use `PYTHONPATH=src python3 -m apple_kit`
in place of `apple` if the command is missing. The skill itself installs no tools.

## Choose the smallest operation that proves the result

| Goal | Start here |
|---|---|
| New project or portable Swift change | [Create and check a Core package](references/commands.md#portable-swift). A scaffold has no launchable Xcode target. |
| Mac build or simulator test | [Check the execution host](references/commands.md#mac-host) and [select the app and simulator](references/commands.md#simulator). |
| Verify a screen | [Run an assertion](references/commands.md#ui-tests). A running process or a screenshot alone cannot prove UI behaviour. |
| Install, sign or drive a real app | [Check the destination and side effects](references/commands.md#devices-signing-and-mac-apps) before acting. |

Keep the operation within the authorised scope. Pin the intended host, project,
app and device. Do not infer permission to erase data, change a signing account,
install background services or send UI content to a model from a request to
diagnose a failure. Review code, build scripts and scenarios before executing them.

## Check the result

1. Pass `--json` to work commands, before any `--` separator. Capture stdout,
   stderr and the process exit code separately.
2. Check the [receipt](references/receipts.md) for the expected target and the
   stages that prove the user's goal. Some optional steps can be skipped on success.
3. On failure, [diagnose the specific stage or transport error](references/troubleshooting.md)
   before retrying. Earlier steps may already have changed state.
4. Report the result, what remains unverified and the relevant evidence paths.
   Keep raw logs, identifiers, credentials, UI trees and screenshots private.
