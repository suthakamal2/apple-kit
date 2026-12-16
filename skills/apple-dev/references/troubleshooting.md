# Troubleshooting

This page maps what an agent sees after an `apple` command to the next
action. Look up the exit code first, then the stage name, then the reason
text.

The reason texts below are the ones the source prints. Words in angle
brackets vary. Search this page for a fixed part of the text you have.

## Start from the exit code

| Exit code | Meaning | Go to |
|---|---|---|
| 0 | At least one stage passed and none failed or was blocked | [Exit 0 but the proof is missing](#exit-0-but-the-proof-is-missing) |
| 0 without a receipt | You gave a group but no command, so the group help was printed | Add the command and run it again |
| 1 | A stage failed. The command ran and found a problem. | [Exit 1: a stage failed](#exit-1-a-stage-failed) |
| 2 with a receipt | A stage was blocked. A precondition was not met. | The sections for exit 2 below |
| 2 without a receipt | Usage error or SSH failure | [No receipt was printed](#no-receipt-was-printed) |

In a receipt, read `stages` in order. The first stage whose `status` is
`failed` or `blocked` holds the reason in `detail`. If `detail` is a summary
line such as `FAIL — 1 package(s)`, the reason is in `context.stdout`. If
the stage has a `log_path`, read that file. The full rules are in the
[exit code contract](https://github.com/suthakamal2/apple-kit/blob/main/docs/CONTRACT.md#exit-codes)
and the [receipt reference](receipts.md).

Do not retry a blocked command unchanged. Fix the precondition, or report
the reason text to a person.

## No receipt was printed

No stage ran, so there is no receipt. The message is on stderr. The exit
code is usually 2. Text that came back from the Mac, such as
`mac info failed` or a forwarded usage error, carries the Mac's exit code.

| Text on stderr | What to do |
|---|---|
| `usage: apple [--json] <group> <command> [options]` | You gave no group. Run `apple --help`. |
| `apple: error: unknown group '<name>'` | Check the group name with `apple --help`. |
| `apple: error: unrecognised option '<option>'` | An option came before the group. Put the group first. |
| `apple <group>: error: ...` | The arguments are wrong. Run `apple <group> <command> --help`. |
| `unrecognized arguments: -- --json` | `--json` cannot be a `sim launch --args` value. Remove it. |
| `apple: <flag> needs a value` | `--mac-host`, `--mac-repo` or `--pull` is missing its value. |
| `apple: invalid --mac-host '<host>'` | Pass an SSH host name or alias. |
| `apple: ssh binary not found on this host` | Install an SSH client, or set `KIT_APPLE_REMOTE=0` for `init` and `swift`. |
| `apple: ssh to <host> failed (rc=255): Mac unreachable` | Run `ssh <host> true` yourself. Fix the host or key, or ask a person. |
| `apple: mac info failed on <host> (rc=<n>)` | SSH worked. Check the `--mac-repo` path and `KIT_APPLE_PYTHON`. |
| `apple: typecheck file must be a relative path without '..'` | Pass file paths relative to the current directory. |
| `apple: typecheck file not found or not a regular file` | Fix the path. The file is read on your host. |
| `apple: typecheck upload exceeds 5 MB` | Typecheck fewer files. |

A forwarded command can also exit without a receipt and with other stderr
text. That text came from the Mac's shell or Python. It usually means the
Mac checkout path or the Mac Python path is wrong, or that the Mac's Python
cannot import `apple_kit` from that checkout. The defaults and overrides are
in
[docs/REMOTE.md](https://github.com/suthakamal2/apple-kit/blob/main/docs/REMOTE.md#where-each-command-runs).

These stderr lines are warnings. The command still ran and printed a
receipt.

| Text on stderr | What to do |
|---|---|
| `apple: warning: <path> is a path on this host, not the Mac` | Your shell expanded `~`. Quote the path, as in `'~/work/demo'`. |
| `apple: not pulling <path>: not a regular file inside the allow-listed roots` | `--pull` skipped that file. See [preserve evidence](receipts.md#preserve-evidence). |
| `apple: scp of <path> failed (rc=<n>)` | The copy failed. The file is still on the Mac at that path. |
| `apple: could not save receipt: ...` | The receipt on stdout is complete. Only the copy on disk is missing. |
| `[apple] waiting for the Mac: <reason>` | The Mac is busy and the command is queued. Wait for it. |

## Exit 2: the command ran on the wrong host

A Mac-only command that ran on Linux blocks at its first stage. On Linux
this happens when `KIT_APPLE_REMOTE=0` is set. Unset it, or pass
`--mac-host`, and run the command again.

| Stage | Reason text |
|---|---|
| `resolve` or `load` | `no Xcode found: DEVELOPER_DIR is unset, ...` |
| `domain` | `Aqua/launchctl is macOS-only: exec needs a macOS host with launchctl` |
| `tree`, `press` and the other `mac` UI stages | `mac UI verbs run on the Mac; ...` |
| `codesign` | `codesign is unavailable on this host (not darwin and no runner)` |

`device list` on Linux does not block. It exits 1 with `FileNotFoundError`
naming `launchctl`. The cause and the fix are the same.

If `no Xcode found` appears on the Mac itself, no Xcode is installed where
apple-kit looks. Ask a person. `--developer-dir PATH` selects an Xcode for
one command.

## Exit 2: project file and Swift packages

| Stage | Reason text | What to do |
|---|---|---|
| `check`, `build`, `test`, `all` | `error: no SwiftPM package found for '<path>'` in `context.stdout` | Run `apple swift discover` and pass a path it lists. |
| `check`, `build`, `test`, `all` | `No SwiftPM packages found under apps` | Change to the repository root, or set `SWIFT_REPO_ROOT` to it. Packages must be at `apps/**/Package.swift`. Check that `SWIFT_GATE_EXCLUDE` does not name the package. |
| `build`, `test`, `all` | `swift/docker unavailable` in `context.stdout` | Neither `swift` nor Docker was found. Run `swift check` only, or forward to the Mac. |
| `load` | `group '<group>' is not available in this build` | The installed apple-kit is incomplete. Reinstall it. |
| `resolve` or `load` | `no apple.toml found (searched upward from <dir> and its apps/*/; ...)` | Run from the repository root. When forwarding, the file must be in the Mac checkout. |
| `resolve` or `load` | `several apple.toml files below <dir>` | Change into one app directory, or set `APPLE_KIT_PROJECT` on the host that runs the command. |
| `resolve` | `unknown app '<slug>'; known: <slugs>` | Use one of the listed slugs. |
| `resolve` | `app directory unavailable: <path>` | Fix `dir` in the `[apps.<slug>]` table. |

Environment variables are not forwarded. `APPLE_KIT_PROJECT` set on Linux
has no effect on a forwarded command.

## Exit 2: the Mac is not ready

| Stage | Reason text | What to do |
|---|---|---|
| `gui-session`, `run`, `install-broker`, `install-guard` | `no GUI (Aqua) session for uid <uid>; log in at the console ...` | A person must log in at the Mac's screen. For a command that needs no GUI, use `apple exec --via direct`. |
| `gui-session` | `no logged-in GUI session in gui/<uid>; log into this Mac` | The same. |
| `broker` (in `toolchain doctor`) | `Aqua broker unavailable; one-shot fallback may work` | Often harmless. Run the command you need and read its own receipt. |
| `axe` (in `toolchain doctor`) | `AXe not found on PATH or ~/.local/bin/axe` | Ask a person to install AXe on the Mac. |
| `tap`, `ui`, `swipe` and the other UI stages | `AXe unavailable; install axe or provide ~/.local/bin/axe` | The same. |
| `disk` | `<volume>: <n> GiB free; at least <n> GiB required` | Ask a person to free disk space. |
| `disk` | `cannot inspect free disk on <volume>: ...` | The volume could not be read. On Linux this means the command ran on the wrong host. Forward it. |
| `shot` (in `mac`) | `screencapture produced no image: grant Screen Recording ...` | A person must grant the permission on the Mac. |
| `prepare` (in `mac`) | `native_iOS_on_Mac_requires_Apple_silicon_macOS` | The `mac` group needs an Apple silicon Mac. Use a simulator. |
| `prepare` (in `mac`) | `app_has_no_iOS_target` | The app has no iOS target to run on the Mac. |

## Exit 2: the Mac is busy

apple-kit queues builds and simulator boots to protect the Mac. The limits
and their variables are in
[docs/HOST.md](https://github.com/suthakamal2/apple-kit/blob/main/docs/HOST.md).
Run `apple host status --json` and read `data.busy` before you retry.

| Reason text starts with | What it means | What to do |
|---|---|---|
| `host_overloaded:` | The Mac stayed busy for the whole admission wait. The text names the cause, such as `load1=`, `memory pressure critical` or `disk free=`. | Wait and retry once. If it repeats, report the cause. |
| `build_slot_busy:` | Another build held the build slot for the whole wait. | Wait for the other build, then retry. |
| `sim_cap:` | Every other booted simulator is in use. | Wait, or ask whoever owns the other runs. Do not shut their simulators down. |
| `device_priority_yield:` | Physical-device work is pending and goes first. | Retry after it finishes. |
| `lock '<name>' busy for <n>s (holder: <holder>)` | Another apple-kit command holds that simulator or build directory. | Wait for the holder. Do not delete lock files. |

## Exit 2: simulator state

| Reason text | What to do |
|---|---|
| `simulator '<name>' unavailable; run` then `apple toolchain setup` | The simulator does not exist. Pass the UDID of one that does, or ask a person before you run setup. |
| `simulator '<name>': expected one available match, found <n>; run toolchain setup` | The same, from `scenario run`. With more than one match, pass a UDID. |
| `simulator <udid> unavailable` | The UDID is wrong or its runtime is missing. List simulators with `apple exec -- xcrun simctl list devices available`. |
| `simulator name '<name>' is ambiguous; use a UDID` | Pass `--sim <UDID>`. |
| `simulator '<name>' runtime unavailable` | The runtime is not installed. Ask a person. |
| `simulator <udid> is not booted; run` then `apple sim boot` | Run `apple sim boot --sim <udid>`, then repeat the command. |
| `erase is restricted to simulators named kit-*` | `sim erase` refuses other simulators. Do not work around it. |
| `app bundle unavailable: <path>` | The `.app` path does not exist on the Mac. |
| `payload file unavailable: <file>` | The push payload path does not exist on the Mac. |
| `AXe returned no screen geometry; specify swipe coordinates` | Use `sim swipe --coords X1 Y1 X2 Y2`. |
| `recording pidfile already exists; run` then `apple sim record stop` | A recording is running. Stop it first. |
| `no recording pidfile for this simulator` | No recording is running. Run `sim record start` first. |
| `recording pidfile simulator mismatch` | The recording belongs to another simulator. Pass that simulator's `--sim`. |
| `recorder PID identity changed; refusing to signal another process` | The recorder is no longer running. Ask a person before you remove its pidfile. |
| `multiple simulators named <name>: rename duplicates before setup` | A person must rename or delete the duplicates. |
| `kit-watch or kit-iphone already belongs to another pair; existing pairing preserved` | Setup left the pairing alone. Ask a person. |
| `scenario not found: <name>` | The path is read on the Mac. Check that the file is in the Mac checkout. |

## Exit 2: devices and signing

Stop and report these to a person. Each needs a physical action, an account
credential or a project decision.

| Reason text starts with | What it means |
|---|---|
| `device_unavailable:` | The device is not paired, not connected or not reachable. |
| `needs_unlock:` | The device is locked. Someone must unlock it. |
| `platform_mismatch:` | The app's platform does not match the device. |
| `no_watch_target` | The app has no watchOS target. |
| `asc_credentials_missing:` | App Store Connect credentials are not configured on the Mac. `mac build` also accepts `--signing manual`. |
| `ASC credentials missing` in a `signing` stage | The same, for the `signing` group. |
| `crashlogs_unavailable:` | Crash reports could not be read from the device. |
| `ota is not available in apple-kit` | Remove `--ota`. Over-the-air install is not implemented. |
| `iOS_App_Installer_did_not_install_expected_build: inspect installer UI` | The installer on the Mac needs a person to look at it. |
| `cannot identify the app for <dir>: ...` | Pass `--app-slug <slug>` to `signing verify`. |
| `no signing_audit configured` | `signing verify` needs a `[apps.<slug>.signing_audit]` table in `apple.toml`. |
| `no embedded.mobileprovision in <dir>` | The built app carries no provisioning profile. There is nothing to audit. |

## Exit 1: a stage failed

A failed stage means the command ran and the result is wrong. The detail
often starts with a Python exception name or `rc=<n>:`.

| Stage | Reason text | What to do |
|---|---|---|
| `scaffold` | `FileExistsError: <path> already exists (use --force to overwrite)` | Keep the existing package. Use `--force` only if a person asked to regenerate it. |
| `scaffold` | `ValueError: invalid name '<name>': ...` | Choose a name whose first letter or digit is an ASCII letter. |
| `scaffold` | `ValueError: duplicate platforms: specify each platform once` | Fix `--platforms`. |
| `check` | Lines in `context.stdout` name the file and the rule | Fix the source. Do not move the code to avoid the check. |
| `build`, `test`, `all` | Compiler errors or failing tests in `context.stdout` | Fix the code or the test. Do not weaken the test. |
| `build`, `test`, `all` | `Cannot connect to the Docker daemon` in `context.stdout` | Docker is installed but not running. Ask a person, or run `swift check` only. |
| `build` (in `sim build-run`) | `rc=<n>: ...` | Read `build.log` in the evidence directory for the first `error:` line. |
| `generate` | `rc=<n>: ...` | `xcodegen generate` failed. Fix `project.yml`. |
| `install` | `expected one simulator .app for <bundle>, found <n>` | The build produced no app with that bundle ID, or several. Check `bundle` and `scheme` in `apple.toml`. |
| `verify` | `<bundle> exited after launch (check ~/Library/Logs/DiagnosticReports)` | The app exited within three seconds. Read the newest crash report on the Mac. |
| `verify-binary` | `version mismatch: expected ...` or `UUID mismatch: expected ...` | The simulator holds a different build. Run `sim build-run` again. |
| `load` (in `scenario run`) | `ValueError: ...` | The scenario file is invalid. The text names the field. |
| `step-N-tap` and other steps | `rc=<n>: ...` | AXe could not perform the step, often because the element is not on screen. Open the `-failure.png` artefact. |
| `step-N-assert-M`, `assert-M` | `AssertionError: label='<text>' absent from UI` | The element did not appear before the timeout. Compare with the saved UI tree artefact. |
| `run` (in `scenario run`) | `stopped at <stage>` | Read the named stage. This stage only summarises. |
| `run` (in `exec`) | `rc=<n> via=... domain=...` | Your command exited non-zero. Read `context.stderr`. With `--tail` or `--log`, read the part of `context.stdout` after `--- stderr ---`. `(timed out)` means it hit `--timeout`. |
| `typecheck` | `no files specified for typecheck` | Pass `--app <slug>` or file paths. |
| `typecheck` | Compiler diagnostics | Read `typecheck.log` when the stage has a `log_path`. |
| `verdict` | `model gave up: ...` or `no done after <n> steps` | The model did not reach the goal. Read the `step-N` stages. |
| `verdict` | `model claimed done but deterministic check failed: ...` | The `--success` element was not in the UI. Treat the goal as not met. |
| `run` | `handler returned <type>, expected Receipt` | This is a bug in apple-kit. Report it with the command you ran. |

To copy a log or screenshot from the Mac, add `--pull DIR` to the command,
as described under [preserve evidence](receipts.md#preserve-evidence).

## Exit 0 but the proof is missing

Exit 0 means no stage failed or blocked. It does not mean the command did
what you intended. Check these cases before you report success.

| What you see | What it means |
|---|---|
| A `swift` receipt whose `context.stdout` does not list your package | The command covered other packages. Pass the package path. |
| `swift discover` with `No SwiftPM packages found under apps/.` | Nothing was found. `discover` still exits 0. |
| A stage with status `skipped` | That step did not run. Its `detail` gives the reason, such as `no project.yml` or `--no-launch`. |
| `input delivered` on `tap`, `type` or `swipe` | AXe sent the input. Check the effect with `sim ui` or a scenario assertion. |
| A `step-N-tap` stage skipped with `optional selector absent` | A tap marked `if_present` found nothing to tap. |
| `verdict` with `model claim only` and `data.unverified` true | `agent run` had no `--success` check. The goal is unproven. |
| `verify` passed in `sim build-run` | The app process was alive after three seconds. No screen was checked. |
| `devices sync` passed without `--apply` | It was a dry run. Nothing was registered. |
