# Act on a receipt

This page tells a coding agent what to do with the result of an `apple`
command and which evidence to keep. The full definition of the receipt, with
every field and a tested parser, is in
[Read the result of a command](https://github.com/suthakamal2/apple-kit/blob/main/docs/CONTRACT.md).

## Capture the result

1. Add `--json` before any `--` separator, for example
   `apple exec --json -- pwd`.
2. Capture stdout, stderr and the exit code separately. Progress messages go
   to stderr.
3. Parse stdout as JSON whatever the exit code is. A failed or blocked command
   still prints a receipt.
4. Accept the receipt only if it is a JSON object, it has a `stages` array and
   its `exit_code` equals the process exit code.

If any check in step 4 fails, you have no receipt.

## Decide what to do next

| Result | Do this |
|---|---|
| Exit 0 | Confirm the receipt proves your claim. See the next section. |
| Exit 1 with a receipt | Find the stage with status `failed`. Read its `detail`, then `context.stdout` or the file at `log_path`. Fix the cause. |
| Exit 2 with a receipt | Find the stage with status `blocked`. A prerequisite is missing. Fix the environment or report it. Do not edit code to get past it. |
| No receipt, exit 2 | Usage error or SSH failure. Read stderr and correct the command or the connection. After a lost connection, check the state on the Mac first. |
| No receipt, any other exit | Treat the outcome as unknown. Keep stdout and stderr. |

Trust `status` and `exit_code` over the text in `detail`. A blocked `swift`
stage can carry a `detail` that starts with `FAIL`.

**Check the current state before you repeat a command that writes.** A
non-zero exit does not undo the stages that passed. An install can succeed
before the launch fails. After a dropped SSH connection the command may have
run on the Mac, so the outcome is unknown.

[Troubleshooting](troubleshooting.md) lists common symptoms and the next step
for each. The rule that derives the exit code is in
[exit codes](https://github.com/suthakamal2/apple-kit/blob/main/docs/CONTRACT.md#exit-codes).

## Confirm the receipt proves your claim

Exit 0 means the stages that ran succeeded. Before you report success, check
these.

- `command` is the command you meant. `apple init demo` reports `init core`.
- The stage you depend on is present and its status is `passed`. A `skipped`
  stage did no work. `device deploy --no-launch` skips `launch` and `verify`,
  for example.
- The target is right. For `sim build-run`, compare `context.udid` and
  `context.bundle` with what you intended.
- For `scenario run`, the assertion stages you expect are present and passed.
  When the `run` stage reads `stopped at` followed by a stage name, read that
  stage.
- For `agent run`, you passed `--success`. Without it the `verdict` stage
  passes on the model's own claim and sets `data.unverified` to true.
- For a file, its path is in `artefacts` and the file exists.

`swift check` compiles nothing. Do not report it as a build or a test run.

## Preserve evidence

Keep the command line, the host that ran it, the exit code, stdout and stderr
together with your result.

- Every run saves its receipt as `receipt.json` in a new evidence directory
  under `~/Library/Logs/apple-kit/`. Take the path from `artefacts` or
  `evidence_dir` in the receipt. Do not build it from the time.
- If saving fails, the command warns on stderr and still prints the receipt.
  `evidence_dir` alone does not prove the file was written, so keep the stdout
  you captured.
- Paths in `artefacts` and `log_path` are on the machine that ran the command.
  For a forwarded command that is the Mac. A path can be a directory, and it
  can be relative to the directory the command ran in.
- To copy evidence from the Mac, forward the command with `--pull DIR --json`
  and read the `pulled` object, which maps each Mac path to its local copy.
  Only regular files under the Mac's apple-kit log and cache directories are
  copied. A command can pass while a copy fails, so check stderr and confirm
  that each file you need exists locally.
- Treat receipts, logs and screenshots as sensitive. They can contain command
  arguments, key IDs, key paths, device details and whatever the app shows on
  screen. Share only the redacted part that explains the result.
