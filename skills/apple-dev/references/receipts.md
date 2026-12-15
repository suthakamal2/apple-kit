# Working with receipts

Every apple-kit return value is a receipt. This file is the agent-facing summary; the full
contract lives in [`CONTRACT.md`](../../../docs/CONTRACT.md).

## Always run with `--json`

```sh
apple sim boot --json
```

`--json` may appear anywhere in the command line; when present, stdout carries exactly one
indented JSON object — the receipt — and nothing else. The exit code still tells you 0/1/2.

## Reading the receipt

```json
{
  "command": "sim launch",
  "ok": false,
  "exit_code": 2,
  "stages": [
    { "name": "launch", "status": "passed", "detail": "com.example.demo",
      "duration_s": 0.0, "log_path": null, "data": {} },
    { "name": "verify", "status": "blocked", "detail": "simulator is not booted",
      "duration_s": 0.0, "log_path": null, "data": {} }
  ],
  "context": { "sim": "Demo iPhone" },
  "artefacts": [
    "/Users/you/Library/Logs/apple-kit/20261215-090500-sim-launch/receipt.json"
  ],
  "evidence_dir": "/Users/you/Library/Logs/apple-kit/20261215-090500-sim-launch"
}
```

Field notes for agents:

- `ok` / `exit_code`: the receipt's verdict. `ok` is true only when all stages
  `passed`/`skipped` and at least one passed.
- `stages[]`: read them in order. A verb that hits a failure typically marks later stages
  `skipped`; the first non-passed stage is the real problem.
- `context`: verb-level extras (selectors used, captured `stdout`, target names).
- `artefacts`: files written this run — screenshots, logs, `receipt.json`. Quote these paths.
- `evidence_dir`: present once the receipt (and artefacts) were flushed to disk; it is
  omitted when nothing was written. The same directory contains the artefacts.

## Status semantics and what to do

| status | meaning | agent action |
|---|---|---|
| `passed` | stage completed | continue reading |
| `failed` | an exception; the work did not happen | read `detail`, change something, do not blind-retry |
| `blocked` | environment precondition unmet (locked phone, missing Xcode/tooling, no GUI session, low disk, busy lock) | fix the named precondition, then re-run; a plain retry without a fix will block again |
| `skipped` | stage skipped because an earlier stage failed/blocked | not itself a problem |

## Exit codes

| exit | agent action |
|---|---|
| `0` | proceed |
| `1` | the request failed: inspect the failed stage, adjust, retry only after a change |
| `2` | blocked, or the command line/usage was wrong: a usage error prints to **stderr** with no receipt at all; a blocked receipt has a `blocked` stage |

A group that exists in the registry but ships no module in this build also returns exit 2,
with a single `load` stage blocked (`group '…' is not available in this build`). Treat that
as "feature not installed here", not as an argument error.

## Hygiene

- Never print or log receipt `data` entries that name credential material; current receipts
  store environment-variable names only (e.g. `env_keys`), and issuer ids are redacted as
  `<redacted>` — keep it that way when you quote receipts.
- Evidence paths are stable per run (`~/Library/Logs/apple-kit/<timestamp>-<command>`); cite
  them rather than re-running commands.
