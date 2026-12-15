# Exit codes

The definitive contract is [`CONTRACT.md`](CONTRACT.md); this is the quick table.

| code | meaning |
|---|---|
| `0` | ok — the receipt passed (all stages `passed`/`skipped`, at least one passed) |
| `1` | failed — a stage went wrong and the work did not happen; read the receipt before retrying |
| `2` | blocked — an environmental precondition is unmet (missing Xcode, locked phone, no GUI session, low disk, busy lock); alternatively a CLI usage error (unknown group, bad flag, parse error — message on stderr, no receipt), or a group whose module is not part of this build |

Notes:

- `blocked` vs `failed`: `blocked` means *fix the environment and re-run*; `failed` means
  the verb itself hit an error — do not blindly retry.
- `--json` prints the receipt JSON on stdout in **all** outcome cases; the exit code rules
  do not change.
- Receipts and artefacts are written under `~/Library/Logs/apple-kit` regardless of exit code.
- `apple --help`, `apple --version` and a bare group name exit `0`. Top-level usage errors
  exit `2` with no receipt.
- On a non-macOS host a missing ssh binary or an unreachable Mac is also exit `2` with a
  one-line stderr message and no receipt — see [REMOTE.md](REMOTE.md).
