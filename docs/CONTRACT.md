# Reading an apple-kit receipt

A receipt records one command on the host that ran it. Use it to answer three
questions. Did the command finish? Did it act on the intended target? Which
steps have already changed state?

## A first receipt

```sh
KIT_APPLE_REMOTE=0 apple init list-templates --json
```

This command lists the bundled templates. It writes a receipt without creating
a project. A successful result looks like this, with example paths and timing.

```json
{
  "command": "init list-templates",
  "ok": true,
  "exit_code": 0,
  "stages": [
    {
      "name": "scaffold",
      "status": "passed",
      "detail": "1 template set(s)",
      "duration_s": 0.0,
      "log_path": null,
      "data": {"templates": ["core-shell"]}
    }
  ],
  "context": {"stdout": "core-shell"},
  "artefacts": [
    "/Users/you/Library/Logs/apple-kit/20261214-101500-init-list-templates/receipt.json"
  ],
  "evidence_dir": "/Users/you/Library/Logs/apple-kit/20261214-101500-init-list-templates"
}
```

[Run a Python parser for this example](../skills/apple-dev/references/receipts.md#a-local-check-in-python).
It checks the process status, command, specific stage and template name. Capture
stdout and stderr separately, including on non-zero exits. Mixing progress
messages from stderr into stdout can corrupt the JSON.

## Decide whether to continue

| Receipt | Process exit | Meaning |
|---|---|---|
| At least one stage passed and all others passed or skipped | 0 | `ok` is true. Confirm the required work ran on the intended target. |
| At least one stage failed | 1 | `ok` is false. Failure takes precedence over a blocked stage. |
| At least one stage blocked and none failed | 2 | `ok` is false. Inspect the missing prerequisite, selector or input. |
| No stages or only skipped stages | 1 | There is no positive result. |

For example, a simulator install can pass before launch fails. An account
change can succeed before a later profile step blocks. A receipt records
progress without rolling back earlier changes. Inspect state before retrying.

**No receipt** is a separate outcome. Help, bare group usage, `--version`
and [`--mac-info`](REMOTE.md) print text. Bad arguments and common SSH
failures exit 2 with stderr. If the connection drops, the remote command may
have started. Treat a traceback, malformed output or mismatched exit code as
an unknown result and keep the diagnostics.

## Fields

| Top-level field | Meaning |
|---|---|
| `command` | String identifying the operation. Shorthand `init demo` reports `init core`. |
| `ok`, `exit_code` | Boolean and integer derived from the stage list. |
| `stages` | Ordered array. A command may stop early or explicitly skip optional work. |
| `context` | Object with command-specific values such as `udid`, `bundle` or captured `stdout`. |
| `artefacts` | Array of file or directory paths on the executing host. Relative paths use the command's working directory. |
| `evidence_dir` | Optional directory allocated for this run. Its presence alone cannot confirm that a file was saved. |
| `pulled` | With remote `--pull DIR --json`, a map of successfully copied remote paths to local paths. |

| Stage field | Meaning |
|---|---|
| `name` | Step identifier such as `resolve`, `install` or `verify`. |
| `status` | `passed`, `failed`, `blocked` or `skipped`. |
| `detail` | Human-readable diagnostic. Avoid using its wording as an API. |
| `duration_s` | Seconds, rounded to milliseconds for timed stages. Untimed stages report zero. |
| `log_path` | Log path or `null`. |
| `data` | Object of step-specific results. It can be empty. |

## Choose proof that matches the task

| Claim | Evidence to require |
|---|---|
| Generated the right package | Passed `scaffold` stage with the expected `data.package`. |
| Ran tests | Passing `swift all` or `swift test` for the selected path. Inspect `context.stdout` for scope. `swift check` runs static checks only. |
| Launched the right app | `sim build-run` with the expected `context.udid`, `context.bundle` and passed `verify`. |
| Verified a UI change | A passed assertion on the new state, as in [Tick](../examples/tick/scenario.json). With `agent run`, require `--success` and inspect the `verdict` stage. |

## Storage and output

Without `--json` the CLI prints a human summary. Put `--json` before any
`--` separator. For example, in `apple --json exec -- tool --json`, the
second flag belongs to the child.

The CLI tries to save `receipt.json` under `~/Library/Logs/apple-kit/` on
every handled outcome. Same-second commands get distinct directories.
Use the returned path instead of constructing it. If saving the receipt fails,
the CLI warns on stderr and still emits the result. Preserve stdout in your
job runner. Copying artefacts from a Mac is best effort and can fail separately.

Treat receipts, logs and screenshots as [sensitive](../SECURITY.md).
The implementation lives in [receipt.py](../src/apple_kit/receipt.py) and
[cli.py](../src/apple_kit/cli.py).
