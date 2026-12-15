# The receipt contract

Verb handlers return a **receipt**: a small report of per-stage statuses, timings,
structured data and artefact paths. The receipt is how the CLI reports — whether the work
happened, what blocked it, and where the evidence lives. If a raw traceback escapes a verb
instead (as on a host missing the platform tooling), that is a bug in the verb, not part of
this contract.

The authoritative implementation is `src/apple_kit/receipt.py`; the JSON shape and exit-code
rules below are verified against it, not aspirational.

## Receipt stages

A verb's handler appends **stages**, each with:

| field | type | meaning |
|---|---|---|
| `name` | string | short stage name, e.g. `boot`, `build`, `install`, `launch`, `verify` |
| `status` | string | one of `passed`, `failed`, `blocked`, `skipped` |
| `detail` | string | one-line human summary (the exception text on failure) |
| `duration_s` | number | wall-clock seconds for the stage, rounded to 3 decimals |
| `log_path` | string / null | path to a per-stage log, when one is written |
| `data` | object | structured stage payload (verdicts, pids, counts, …) |

Statuses mean exactly this:

- **`passed`** — the stage completed successfully.
- **`failed`** — the stage raised. The work genuinely did not happen; the `detail` carries the
  exception type and message. Do not blindly retry: read the receipt first.
- **`blocked`** — an *environmental precondition is unmet*: missing Xcode, a locked phone,
  no GUI (Aqua) session, low disk, a busy lock. A verb raises a dedicated blocked error and
  the harness records it as `blocked` rather than `failed`. Fixing the environment and
  re-running is meaningful here, unlike after `failed`.
- **`skipped`** — the stage did not run because an earlier stage already failed or blocked
  (a well-behaved verb checks the receipt and skips the remaining work).

## Success and exit-code rules

```python
ok        = len(stages) > 0
          and all(s.status in ("passed", "skipped") for s in stages)
          and any(s.status == "passed" for s in stages)
exit_code = 0 if ok else (2 if any blocked and no failed else 1)
```

In words:

- **`0`** — the receipt is ok: at least one stage passed and no stage failed or blocked.
- **`1`** — **failure.** Some stage was `failed` (or the receipt ended up neither ok nor
  purely blocked). The command did not do what it promised.
- **`2`** — **blocked.** At least one stage was `blocked` and none were `failed` — the
  environment prevented the work. (Also used for CLI usage errors; see below.)
- An empty receipt (no stages at all) is never ok.

## JSON shape (`--json`)

`--json` may appear **anywhere** on the command line; the CLI strips it before parsing.
When present, the receipt is printed on **stdout** as indented JSON (and only the JSON is
printed), regardless of the receipt's outcome. The process exit code still follows the
rules above.

Real shape, produced by `Receipt.to_dict()` plus the `receipt.json` entry `cli._emit`
appends to `artefacts` (fake values):

```json
{
  "command": "sim launch",
  "ok": false,
  "exit_code": 2,
  "stages": [
    {
      "name": "launch",
      "status": "passed",
      "detail": "com.example.demo",
      "duration_s": 0.0,
      "log_path": null,
      "data": {
        "pid": 1234
      }
    },
    {
      "name": "verify",
      "status": "blocked",
      "detail": "simulator is not booted",
      "duration_s": 0.0,
      "log_path": null,
      "data": {}
    }
  ],
  "context": {
    "sim": "Demo iPhone"
  },
  "artefacts": [
    "/Users/you/Library/Logs/apple-kit/20261214-101500-sim-launch/shot.png",
    "/Users/you/Library/Logs/apple-kit/20261214-101500-sim-launch/receipt.json"
  ],
  "evidence_dir": "/Users/you/Library/Logs/apple-kit/20261214-101500-sim-launch"
}
```

Fields:

| field | meaning |
|---|---|
| `command` | the verb invoked, e.g. `sim launch`, `host install-guard` |
| `ok` | the rule above |
| `exit_code` | the receipt's exit code; the process exits with this |
| `stages` | the stage list, in execution order |
| `context` | verb-level context the handler chose to attach (`stdout` tails, selectors, target names) |
| `artefacts` | paths of files written this run: screenshots, logs, the receipt itself |
| `evidence_dir` | **present only once the receipt has been flushed to disk** (a verb or the CLI touched the evidence directory); omitted otherwise |

## Human-readable output (no `--json`)

Without `--json` the CLI prints a stage summary with one mark per stage —
`✓` passed, `✗` failed, `⊘` blocked, `·` skipped — then any artefact paths:

```text
FAIL  sim launch
  ✓ launch            0.0s  com.example.demo
  ⊘ verify            0.0s  simulator is not booted
```

If the handler attached a captured `stdout` string in the receipt context, it is printed
after the summary.

## Evidence directory

When a receipt is flushed by the CLI (always, on any outcome), it is written to:

```text
~/Library/Logs/apple-kit/<YYYYmmdd>-<HHMMSS>-<command-with-dashes>/receipt.json
```

The directory is created on demand; that path is listed in the receipt's `artefacts`, and
the same directory holds any other artefacts the verb wrote (screenshots, captured logs).
If the evidence directory cannot be created the failure is swallowed — the receipt still
prints and the exit code is unaffected.

## CLI-level exit codes (no receipt)

Some conditions are rejected before any verb handler runs and produce **no receipt at all**
— each with its own stderr shape, not a blanket "message plus usage":

- no arguments at all: only the usage text on stderr (no error message), exit code `2`;
- an **unknown group** (`apple nosuch … → error: unknown group 'nosuch' (try `apple --help`)`);
- a parse error within a group or verb (wrong flag, missing required argument): only
  `apple <group>: error: …` on stderr — there is no usage line next to it.

The top-level entry `apple --help` / `apple --version` / a bare group name exit `0`;
a group whose module is not part of this build (see `cli.GROUPS`) returns a single-stage
receipt with a `blocked` stage named `load`, i.e. exit code `2` (JSON when `--json` is set).

`<group> <verb> --help` prints the verb's usage and options on **stdout** and exits `0`
(verified: `python3 -m apple_kit sim boot --help` → usage text, exit `0`). A group-level
`apple <group> --help` (and a bare group name) prints the **group's own help** — its verbs
and options, not the top-level group list — also exit `0`.

On a non-macOS host the whole invocation may instead be forwarded over ssh to a Mac; the
exit codes above then come from the remote run, and a missing/unreachable ssh transport is
exit 2 with stderr text and no receipt. See [REMOTE.md](REMOTE.md).

Exit-code summary: [EXIT-CODES.md](EXIT-CODES.md). Project file reference:
[APPLE-TOML.md](APPLE-TOML.md).
