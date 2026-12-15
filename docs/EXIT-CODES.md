# Exit codes

| Exit | With a receipt | Without a receipt |
|---|---|---|
| `0` | At least one stage passed, others passed or skipped. Check the target and required stages. | Help, version or Mac information. |
| `1` | A failed stage, empty result or all steps skipped. | Inspect stderr for an unexpected error. |
| `2` | Blocked, with no failures. Check prerequisites and inputs. | Usually invalid usage, missing SSH or an unreachable Mac. |

Failure takes precedence over a block. Earlier stages may have changed state.
SSH can also return other process statuses. A disconnect leaves the outcome
uncertain. Check before retrying.

[Receipt contract](CONTRACT.md) · [Remote execution](REMOTE.md) ·
[Diagnose a run](../skills/apple-dev/references/troubleshooting.md)
