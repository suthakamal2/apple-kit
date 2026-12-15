# Diagnose a run

Start with the [receipt rules](receipts.md). Keep the original command,
execution host and evidence together. Check current state before repeating an
install, write or account change, especially after an SSH disconnect.

## No receipt

| Symptom | What to check |
|---|---|
| Exit 0 with usage or version text | A bare group prints that group's help. Supply the intended verb and `--json`. `--mac-info` is also text only. |
| Exit 2 with `apple … error` on stderr | Check the exact verb's `--help`. For example, `apple sim build-run --json` omits required `--app`. |
| Missing SSH binary or SSH status 255 | For portable local work, set `KIT_APPLE_REMOTE=0` and omit `--mac-host` and `--mac-info`. Otherwise verify the authorised alias and non-interactive SSH access. A dropped connection can leave the outcome unknown. |
| Mac probe works but a command fails to import `apple_kit` | Check `KIT_APPLE_PYTHON` on the client. It must name a Mac interpreter with apple-kit installed. A checkout alone may not be importable. |
| Traceback, invalid JSON or inconsistent status | Record a redacted reproducer with version, host OS and exit status. Treat the outcome as unknown. Do not parse a human summary as proof. |

## Receipt present

Read the specific failed or blocked stage, even if another stage also reports a
summary. Fix the cause before retrying. The following are common cases.

### Project and Swift

- **Scaffold conflict.** Inspect the existing app directory and choose a fresh
  slug or merge deliberately. Never use `--force` as a generic retry.
- **Unknown app or several project files.** Verify the actual `apple.toml`,
  execution directory and exact `[apps.<slug>]` table. Set `APPLE_KIT_PROJECT`
  to a verified file on the execution host. A local environment override does
  not configure the remote process.
- **Missing Xcode project.** A scaffold supplies a package only. Check the app
  shell, scheme and project paths before invoking a build.
- **No SwiftPM package found.** Run `KIT_APPLE_REMOTE=0 apple swift discover --json`
  from the intended local repository root. Inspect `SWIFT_REPO_ROOT` and
  `SWIFT_GATE_EXCLUDE`. Discovery can succeed with no packages.
- **Swift or Docker unavailable.** Static checks can still run. For a build,
  verify the selected Swift toolchain or Docker daemon and image. For a compiler
  error, inspect `context.stdout` for the first diagnostic.

### Mac, simulator and device

- **Missing group.** A blocked `load` stage naming a group unavailable in this
  build means the dispatcher registered it but could not load its module.
  Check the installed version on the execution host.
- **GUI session unavailable.** Inspect `apple exec --status --json`. A reachable
  SSH host may have no logged-in desktop. A missing broker alone can be harmless
  because one-shot execution is available.
- **Xcode, runtime or fleet issue.** Inspect the relevant `toolchain doctor`
  stages. For example, a missing watchOS runtime can block the overall report
  while an existing iOS simulator remains usable. Check the intended simulator
  by UDID. Treat `toolchain setup` as a separate operation that can download
  runtimes, create or rename simulators and change pairings. Duplicate Kit
  role names block setup. Identify the devices before renaming anything.
- **Simulator unavailable, ambiguous or shut down.** List available simulators,
  match the exact UDID and runtime, and boot the intended one if necessary.
  Never erase a simulator as a general recovery step.
- **AXe unavailable or selector missing.** Check `axe` on the Mac's PATH or
  at `~/.local/bin/axe`. Inspect the current `sim ui` tree for IDs, locale,
  first-launch prompts and navigation state. Preserve the original assertion
  until you know why it failed.
- **Admission, disk or lock issue.** Check `apple host status --json`, free
  space and any named lock holder. Wait for capacity or coordinate with the
  owner. Leave lock files and resource limits intact.
- **Physical device unavailable or locked.** Match the intended identifier in
  `device list`. Check pairing, reachability, Developer Mode and any need for
  the owner to unlock it. Never switch to another device to bypass the block.
- **Signing or profile issue.** Confirm the account, team, app and signing mode.
  Missing App Store Connect IDs can block a command. A configured but missing
  private key can instead fail it. Verify Keychain or environment configuration
  on the Mac without exposing values. A local `signing verify` audit needs a
  configured signing audit and an embedded provisioning profile. Do not register
  devices or regenerate profiles to diagnose an unrelated error.

See the [command workflows](commands.md) for target selection and prerequisites.
