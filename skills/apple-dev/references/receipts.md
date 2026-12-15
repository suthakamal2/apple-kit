# Read a receipt

Capture stdout, stderr and the process status separately. Put `--json` on the
apple-kit side of any `--` separator, for example `apple exec --json -- pwd`.
Even a non-zero exit can carry a useful receipt.

## A local check in Python

This example verifies the bundled template without creating a project or
contacting a Mac. It prints only stage names and statuses. Keep the captured
output private when [diagnosing failures](troubleshooting.md).

```python
import json
import os
import subprocess

run = subprocess.run(
    ["apple", "init", "list-templates", "--json"],
    env={**os.environ, "KIT_APPLE_REMOTE": "0"},
    capture_output=True, text=True, check=False,
)
try:
    receipt = json.loads(run.stdout)
except ValueError:
    raise SystemExit(f"No JSON receipt (exit {run.returncode}). Inspect stderr locally.")

if (not isinstance(receipt, dict)
        or receipt.get("command") != "init list-templates"
        or receipt.get("exit_code") != run.returncode
        or not isinstance(receipt.get("stages"), list)):
    raise SystemExit("Unexpected receipt or mismatched exit code")

for stage in receipt["stages"]:
    print(stage["name"], stage["status"])
if run.returncode != 0:
    raise SystemExit(run.returncode)
if receipt.get("ok") is not True or not any(
    s["name"] == "scaffold" and s["status"] == "passed"
    and "core-shell" in s["data"].get("templates", [])
    for s in receipt["stages"]
):
    raise SystemExit("No evidence of the core-shell template")
```

For other commands, replace the command name and success check together.
For example, on `sim build-run` check `context.udid`, `context.bundle` and a
passed `verify` stage. For `scenario run`, look for the expected assertion
stages. Confirm the expected artefact exists when the request is for a file.

## Decide what happened

| Exit | With a receipt | Next step |
|---|---|---|
| 0 | `ok` is true. At least one stage passed and all others passed or were skipped. | Check that all required work actually ran. |
| 1 | A stage failed, or no stage passed and none was blocked. A failure takes precedence over a block. | Inspect failures and any partial changes. |
| 2 | One or more stages were blocked and none failed. | Resolve the named prerequisite or invalid input. |

Without a receipt, help, bare group usage, version output and the Mac info probe
can exit 0 as text. Argument errors and many SSH failures exit 2. Other remote
or runtime errors can return other codes. Missing, malformed or inconsistent
output cannot establish that work succeeded or that nothing changed.

Read every stage's `name`, `status`, `detail`, `duration_s`, optional `log_path`
and verb-specific `data`. A skipped stage can be intentional, as with
`device deploy --no-launch`. A scenario's `run` stage may summarise a later
step, so inspect that step too. A failed receipt can follow a successful
install. Check the existing state before repeating a write.

## Preserve evidence

- `context` carries verb-specific results. For example, `sim ui` returns
  `context.ui` and `swift discover` returns text in `context.stdout`.
- `artefacts` can include directories and paths relative to the working
  directory on the execution host. Use the actual paths in the receipt.
- The CLI attempts to save `receipt.json` under `~/Library/Logs/apple-kit/`.
  A directory in `evidence_dir` alone does not prove the file was written.
  Preserve stdout with the job result. Avoid constructing paths from timestamps.
- When forwarding with `--pull DIR --json`, inspect `pulled` for the mapping
  from remote paths to local files. Only eligible regular files from the Mac's
  apple-kit log and cache roots can transfer. A successful command can have a
  missing download. Check stderr and verify each required local file.
- Treat the entire receipt, logs and media as sensitive. Command arguments,
  key IDs, key paths, device details and user-visible content can appear.
  Share only the minimum redacted evidence needed to explain the result.
