# Troubleshooting

What agents meet in practice when driving apple-kit, and what to do. Read the receipt (or
stderr) before acting; each case below states which report you are looking at.

## Exit 2, stderr says `unknown group 'x' (try \`apple --help\`)`, no receipt

The group name is wrong. Run `apple --help` for the real group list. There is no receipt:
nothing ran.

## Exit 2, receipt with a single `load` stage: `blocked`, "group '…' is not available in this build"

The group is registered but its module is not shipped in this particular build. Do not
retry; the feature is simply absent here. Check `apple --help` for which groups exist and
pick an alternative, or report the gap.

## Exit 2, stderr: `ssh binary not found on this host` or `ssh to <host> failed (rc=255)`

You called a verb from a non-macOS host and the ssh forwarder could not reach a Mac — no
receipt, nothing ran. Install/repair ssh, point `KIT_APPLE_SSH_HOST`/`--mac-host` at a
reachable Mac (or `--mac-info` to probe), or set `KIT_APPLE_REMOTE=0` to run locally —
portable verbs like `init` scaffolding and the `swift` analysis verbs work in place. The
macOS-only verbs (simulator, device, Xcode) still need a Mac: with forwarding disabled some
report `blocked` receipts, others exit non-zero without a receipt — forward them to a Mac
instead of running them locally. Full detail:
[REMOTE.md](../../../docs/REMOTE.md).

## `swift` stage `blocked`, detail contains `swift/docker unavailable`

The swift gate could not execute at all: no native `swift` on PATH and no working `docker`.
Install either (or run where one exists, e.g. a `swift:6.0` container) and re-run. A
compile error in your package is a *failure* (exit 1), not this. See
[commands.md](commands.md) for the gate's flags and
[SWIFT-GATE.md](../../../docs/SWIFT-GATE.md) for the discovery rules.

## Exit 2, `error:` on stderr about a missing argument or unknown flag

A command-line/parse error: the flag name or argument is wrong. A parse error prints only
`apple <group>: error: …` on stderr — there is no usage line and no receipt.
(A missing required argument is the same kind of error, and no arguments at the top level
prints only the usage.) Get the exact spelling with
`<group> <verb> --help` instead of guessing (note: that help prints on stdout; usage lines
mention the verb's real options). Nothing ran.

## Stage `blocked` (exit 2, receipt exists)

The environment is unready. The `blocked` stage's `detail` names the precondition; typical
cases and fixes:

- **simulator not booted** — boot it first; the `sim` group's boot verb does that.
- **device locked** — unlock the device on the desk, or target another device.
- **missing Xcode / tooling** — the host lacks the toolchain; the `toolchain` group can
  diagnose (`doctor`) and install (`setup`).
- **no GUI (Aqua) session** — the command needs a logged-in desktop session; running it
  over a headless SSH hop will keep blocking.
- **disk below the floor** — free space below the governor's minimum; the `detail` names
  the floor. Adjust `KIT_APPLE_MIN_FREE_GIB` (a fallback applies when it is unset);
  `disk_min_gb` in `apple.toml` does not set it.
- **lock busy** — another process holds the named resource: the error line names the
  holder (`pid=… since=… what=…`). Wait or coordinate; never delete lock files by hand.
- **host not admitting work** — the host guard refuses when the box is overloaded; check
  the `host` status verb and try when the load/pressure clears.
- **ASC credentials missing** — the ASC API verbs block with a receipt whose `detail` names
  the fix: `ASC credentials missing. Run:\n  apple signing setup <p8-path> <issuer-id> <key-id>`.
  Store the credentials with `signing setup` (or the `ASC_ISSUER_ID`/`ASC_KEY_ID`/`ASC_PRIVATE_KEY_PATH`
  environment variables) instead of retrying.

After genuinely fixing the precondition, re-run. Before "fixing", read the detail — a
plain retry almost always blocks again.

## Stage `failed` (exit 1)

A real error in the requested work: bad app slug, wrong path, build failure, a missing
`.p8` key file (that one is the failed case: exit `1` with a receipt whose failed stage
`detail` says `Private key not found at <path>. Re-run setup with the .p8 path.` — the
message lives in the receipt, nothing is printed to stderr; the blocked case above covers
credentials not being *configured* at all). The `detail` carries
the exception type and message. Fix the cause;
identical retries fail identically. If the receipt mentions missing `apple.toml` or an
unknown app, create/repair the project file ([APPLE-TOML.md](../../../docs/APPLE-TOML.md)).

## Later stages all `skipped`

Not a bug: the verb stopped at the first failure. Fix the failed/blocked stage and re-run.

## No receipt at all, or exit code that looks bizarre

Recall the CLI-level cases: unknown group/option and parse errors produce stderr text and
exit 2 without a receipt. `<group> <verb> --help` prints the verb's usage on stdout and
exits `0`; group-level `apple <group> --help` prints the top-level usage, also exit `0`.
`apple --version` and `apple --help` exit 0.

## Where the evidence is

Every run that produced a receipt leaves `receipt.json` (and any screenshots/logs) under
`~/Library/Logs/apple-kit/<YYYYmmdd>-<HHMMSS>-<command>`. When you need to show why a run
failed, cite those paths — they are also listed in the receipt's `artefacts`.
