# Read the result of a command

This page is the reference for what an `apple` command prints, what its exit
code means and what it saves. Read it before you call apple-kit from a script,
a CI job or a coding agent. Terms are defined in the
[glossary](README.md#glossary).

## What a command prints

Every command that does work builds a receipt. A receipt is a JSON object that
lists the stages the command ran and the status of each one. A stage is one
step of the command, such as `build` or `install`.

Without `--json`, the command prints a summary of the receipt on stdout. This
is `apple swift check apps/tick/Core`, run on Linux with `KIT_APPLE_REMOTE=0`
set:

```text
OK  swift check
  ✓ check              0.0s  PASS — 1 package(s)
  → /home/you/Library/Logs/apple-kit/20261216-023024-swift-check/receipt.json

=== apps/tick/Core (static checks) ===
  ✓ import, manifest, complexity & test guards clean

PASS — 1 package(s)
```

The first line is `OK` when the exit code is 0 and `FAIL` for any other
result, including a blocked one. Each stage line starts with `✓` (passed),
`✗` (failed), `⊘` (blocked) or `·` (skipped). Each `→` line is a path the
command wrote. If the command captured output, it follows the summary.

With `--json`, the command prints the receipt itself on stdout. This is a
second run of the same command with `--json`. Each run gets its own directory,
so the path differs:

```json
{
  "command": "swift check",
  "ok": true,
  "exit_code": 0,
  "stages": [
    {
      "name": "check",
      "status": "passed",
      "detail": "PASS \u2014 1 package(s)",
      "duration_s": 0.0,
      "log_path": null,
      "data": {}
    }
  ],
  "context": {
    "stdout": "\n=== apps/tick/Core (static checks) ===\n  \u2713 import, manifest, complexity & test guards clean\n\nPASS \u2014 1 package(s)\n"
  },
  "artefacts": [
    "/home/you/Library/Logs/apple-kit/20261216-023036-swift-check/receipt.json"
  ],
  "evidence_dir": "/home/you/Library/Logs/apple-kit/20261216-023036-swift-check"
}
```

Put `--json` anywhere before a `--` separator. Everything after `--` belongs
to the child command. In `apple exec --json -- tool --json`, the first flag
asks for a receipt and the second is passed to `tool`. If the only `--json`
comes after the `--`, apple-kit prints the summary and no JSON.

Warnings and progress messages go to stderr. A command that is waiting for a
build slot on a busy Mac prints a line there, for example. Capture stdout and
stderr separately, or the JSON may not parse.

Some invocations print plain text and produce no receipt. They are help, a
group name with no command, `--version` and `--mac-info`. Usage errors and SSH
failures also produce no receipt. [Exit codes](#exit-codes) covers them.

## Receipt fields

**The receipt has no schema or version field.** apple-kit is at version 0.1.0
and the fields can change between versions. Check the fields you depend on,
and ignore the ones you do not know.

| Top-level field | Type | Meaning |
|---|---|---|
| `command` | string | The group and command, such as `sim boot`. |
| `ok` | boolean | True when the exit code is 0. |
| `exit_code` | integer | 0, 1 or 2. See [Exit codes](#exit-codes). |
| `stages` | array | One object per stage, in the order the stages started. |
| `context` | object | Values that describe the whole run. |
| `artefacts` | array of strings | Paths of files and directories the command wrote. |
| `evidence_dir` | string | The directory created for this run. |
| `pulled` | object | Mac paths mapped to local copies. |

The first six fields are always present. `context` and `artefacts` can be
empty.

The keys in `context` depend on the command. The `swift` commands put their
captured output in `context.stdout`. `sim build-run` sets `context.udid`,
`context.bundle` and `context.scheme`. `sim ui` puts the accessibility tree in
`context.ui`.

`exec` stores the child's output in `context.stdout` and `context.stderr`,
and keeps the last 20,000 characters of each. With `--tail N` or `--log PATH`
it keeps only the last N lines (40 by default) in `context.stdout`, with
stderr after a `--- stderr ---` line, and sets no `context.stderr`.

A path in `artefacts` is on the machine that ran the command. It can be
relative to the directory the command ran in: `apple init` lists the package
it created as `apps/tick/Core`. The last entry is normally the saved receipt.

`evidence_dir` is absent only when the directory could not be created.

`pulled` appears only when you forward a command to a Mac with both
`--pull DIR` and `--json`. [Run apple-kit on a Mac over SSH](REMOTE.md)
describes `--pull`.

Each stage has the same six fields, and all six are always present.

| Stage field | Type | Meaning |
|---|---|---|
| `name` | string | The stage, such as `resolve`, `build` or `verify`. |
| `status` | string | `passed`, `failed`, `blocked` or `skipped`. |
| `detail` | string | A message for a person. It can be empty. |
| `duration_s` | number | Seconds, rounded to milliseconds. |
| `log_path` | string or null | The log this stage wrote, if it wrote one. |
| `data` | object | Results specific to the stage. It can be empty. |

`duration_s` is 0.0 for a stage the command recorded without timing it. Do not
read a zero as proof that the stage did nothing.

The wording of `detail` is not stable. Branch on `status` and on values in
`data` and `context`, and show `detail` to a person.

## Stage statuses

| Status | Meaning |
|---|---|
| `passed` | The stage did its work. |
| `failed` | The stage ran and the work failed. |
| `blocked` | The stage could not do its work. |
| `skipped` | The command chose not to run the stage. |

A stage is blocked when something outside the code under test is missing.
Examples are a missing Swift toolchain, no GUI session (a logged-in desktop
session) on the Mac, a build slot held by another run, or a Mac that stayed
too busy to start a build. Fix the environment and run the command again.
Changing your code will not help.

A stage fails when the work itself went wrong, such as a compile error, a
failing test or an assertion that did not hold. An unexpected error inside a
stage is also recorded as a failure, and `detail` then starts with the name of
the Python exception.

A stage is skipped when the command decides it is not needed. For example,
`device deploy --no-launch` skips `launch` and `verify`. A skipped stage did
no work, so it proves nothing.

Many commands stop at the first stage that fails or is blocked. Later stages
are then missing from the receipt. They are not listed as skipped.

## Exit codes

The exit code is derived from the stage statuses and nothing else.

1. If every stage passed or was skipped, and at least one passed, the exit
   code is 0 and `ok` is true.
2. Otherwise, if a stage is blocked and no stage failed, the exit code is 2.
3. Otherwise the exit code is 1. This covers any failed stage, a receipt with
   no stages and a receipt in which every stage was skipped.

Failure takes precedence over a block. A receipt with one failed stage and one
blocked stage exits 1.

Without a receipt the code is normally one of the same three. A forwarded
command can return another value, as
[When SSH is involved](#when-ssh-is-involved) explains.

| Exit | With a receipt | Without a receipt |
|---|---|---|
| `0` | Passed. At least one stage passed and the rest passed or were skipped. | Help, `--version` or `--mac-info` printed text. |
| `1` | Failed. A stage failed, or no stage passed and none was blocked. | An unexpected error with a traceback on stderr, or a forwarded command whose remote shell failed, for example because the Mac checkout is missing. |
| `2` | Blocked. A stage was blocked and none failed. | A usage error, a missing `ssh` program or an SSH connection that failed. Read stderr. |

**A non-zero exit does not mean nothing happened.** A receipt records the
stages that ran. It does not undo them. A simulator install can pass before
the launch fails. One stage can also change state before it fails:
`signing pipeline` can enable a capability in App Store Connect and then fail
while it creates the profile. Read the passed stages and check the current
state before you run the command again.

Exit 0 means the stages that ran succeeded. It does not mean the command did
the work you care about. [What counts as proof](#what-counts-as-proof) covers
that.

### When SSH is involved

On a host that is not a Mac, apple-kit forwards the command to the Mac over
SSH by default and returns the Mac's exit code. `KIT_APPLE_REMOTE=0` turns
forwarding off. The receipt and its exit code are the Mac's, so the table
above still applies.

SSH adds these cases with no receipt.

- There is no `ssh` program on the machine you typed the command on.
  apple-kit prints one line on stderr and exits 2.
- `ssh` exits 255 when it cannot connect or when the connection is lost.
  apple-kit then prints `Mac unreachable` on stderr and exits 2. It cannot
  tell a connection that never opened from one that dropped after the command
  started. **After a disconnect the outcome is unknown.** Check the state on
  the Mac before you retry.
- The command line is rejected before anything is sent, for example because
  the host name is not valid. This exits 2 with one line on stderr.
- The remote shell fails before apple-kit starts on the Mac, for example
  because the Mac checkout (the Git working directory that forwarded commands
  run in) does not exist. The exit code is then whatever the remote shell
  returned. It can be 1, or a number other than 0, 1 or 2.
- `--mac-info` fails on the Mac. apple-kit prints `mac info failed` on stderr
  and returns the remote status, or 1.

A script must therefore not read exit 1 without a receipt as a failed stage.

[Run apple-kit on a Mac over SSH](REMOTE.md) explains forwarding and its error
messages. The skill's
[troubleshooting page](../skills/apple-dev/references/troubleshooting.md)
lists common symptoms and the next step for each.

## What counts as proof

A receipt with `ok: true` proves that its own stages passed. Before you report
a result, check that the receipt is for the right target and that the stage
you need is present and passed.

| Claim | Evidence to require |
|---|---|
| The package was created | `init core` with a passed `scaffold` stage and the expected `data.package`. |
| The tests ran | `swift all` or `swift test` with exit 0, and the expected package path in `context.stdout`. |
| The right app launched | `sim build-run` with the expected `context.udid` and `context.bundle`, and a passed `verify` stage. |
| The screen shows the change | `scenario run` with a passed assertion stage for the new state. |
| A file was produced | The path is in `artefacts` and the file exists. |

Four limits apply.

- `swift check` runs static checks and compiles nothing. It is not evidence
  that code builds or that tests pass.
- The receipt of a passing `swift` command holds the command's output and no
  structured test results. To prove that a new test runs, see it fail first.
- The `verify` stage of `sim build-run` checks that the app process is still
  running three seconds after launch. It says nothing about what is on screen.
- A screenshot is a record, not a check. To prove a screen state, assert on
  it. In a scenario, which is a JSON file of scripted UI steps and
  assertions, a `ui_contains` assertion becomes its own stage with a name
  such as `assert-1` or `step-1-assert-1`.
  [The Tick scenario](../examples/tick/scenario.json) has two.

`apple agent run` lets a model drive the simulator. Without `--success`, its
`verdict` stage passes on the model's own claim and sets `data.unverified` to
true. Pass `--success` with the label or identifier that must be on screen,
and the stage also requires that check.

## Where receipts and logs are written

Every command that builds a receipt also saves it, with or without `--json`.
The file is `receipt.json` in a new evidence directory, which is the directory
that holds the receipt, logs and screenshots of one run:

```text
~/Library/Logs/apple-kit/<YYYYMMDD-HHMMSS>-<command>/receipt.json
```

The path is the same on Linux and on macOS. Only the owner can read the
directory. The time in the name is when the directory was created, which for
many commands is when they finish. If the name is already taken, the new
directory gets a random suffix, so two runs never share a directory.

Read the path from `evidence_dir` or `artefacts`. Do not build it from the
time.

The saved file holds the same receipt that `--json` prints. The exception is
`--pull DIR --json` over SSH: the client adds a `pulled` object to the receipt
it prints, and the receipt saved on the Mac does not have it. If the file
cannot be written, the command prints `apple: could not save receipt` on
stderr and still prints the receipt. In that case `evidence_dir` can be
present although no file was saved. The entry in `artefacts` is what tells you
the receipt was written.

Stage logs and screenshots go in the same directory, and the receipt lists
them in `artefacts`. Some artefacts live elsewhere. The package that
`apple init` creates is one example.

When a command is forwarded, all of this happens on the Mac. The paths in the
receipt are Mac paths, and nothing is saved on the machine you typed the
command on. Use `--pull DIR` to copy back the receipt's artefacts and stage
logs that are regular files under the Mac's apple-kit log and cache
directories. It copies nothing else. The package that `apple init` creates,
for example, stays on the Mac.
[Run apple-kit on a Mac over SSH](REMOTE.md) gives the rules.

apple-kit does not delete evidence directories. Remove old ones yourself.

Receipts, logs and screenshots can contain command arguments, device details
and whatever the app shows on screen. Treat them as
[sensitive](../SECURITY.md).

## Parse a receipt safely

1. Capture stdout, stderr and the exit code separately.
2. Parse stdout as JSON, whatever the exit code is. A failed or blocked
   command still prints a receipt.
3. If stdout is not a JSON object with a `stages` array, there is no receipt.
   Treat the outcome as unknown and keep stderr.
4. Check that `exit_code` in the receipt equals the process exit code. If they
   differ, treat the outcome as unknown.
5. Check `command`, then the stages and the values you need.

This example does those steps and prints each stage.

```python
import json
import subprocess


def run_apple(*args):
    """Run one command. Return its exit status and its receipt, or None."""
    run = subprocess.run(
        ["apple", "--json", *args],
        capture_output=True, text=True, check=False,
    )
    try:
        receipt = json.loads(run.stdout)
    except ValueError:
        return run.returncode, None
    if (not isinstance(receipt, dict)
            or not isinstance(receipt.get("stages"), list)
            or receipt.get("exit_code") != run.returncode):
        return run.returncode, None
    return run.returncode, receipt


status, receipt = run_apple("swift", "check", "apps/tick/Core")
if receipt is None:
    raise SystemExit(f"exit {status} and no usable receipt: outcome unknown")
for stage in receipt["stages"]:
    print(stage["name"], stage["status"], stage["detail"])
if status != 0:
    raise SystemExit(status)
if receipt["command"] != "swift check":
    raise SystemExit("the receipt is for a different command")
```

Run it with `KIT_APPLE_REMOTE=0` set, in a directory where
`apple init tick` has created `apps/tick/Core`. It prints one line and exits
0:

```text
check passed PASS — 1 package(s)
```

### Oddities a parser must tolerate

- **`detail` can contradict `status`.** The `swift` commands copy the last
  line of their output into `detail`. When `swift all --native` is blocked
  because `swift` is not on PATH, the stage reads `"status": "blocked"` and
  `"detail": "FAIL \u2014 1 package(s)"`. The summary printed without
  `--json` also starts with `FAIL` for a blocked result. Trust `status` and
  `exit_code`.
- `--json` cannot be passed through as an argument to your own app.
  `apple sim launch com.example.demo --args --json` treats `--json` as the
  receipt flag, and the app never receives it.
- Non-ASCII characters are escaped in the JSON, so `✓` appears as `\u2713`.
  Use a JSON parser. Do not search the raw text.
- `command` is the full form. `apple init tick` reports `init core`.
- The stage order is the order in which stages started. In `scenario run`,
  the `run` stage comes before the `boot`, step and assertion stages it
  contains. When one of them stops the run, `run` takes that stage's status
  and its `detail` reads `stopped at` followed by the stage name.
- The same command can return different stages on different runs, because a
  command can stop early and some stages are optional.

The implementation is in [receipt.py](../src/apple_kit/receipt.py) and
[cli.py](../src/apple_kit/cli.py).
