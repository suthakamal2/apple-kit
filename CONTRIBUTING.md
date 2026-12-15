# Contributing

Short version: stdlib-only Python (>= 3.11), receipts everywhere, and no private
identifiers of any kind. New verbs must follow the receipt contract so that agents and
scripts can drive every command the same way.

## Setup

From a checkout, no external services needed:

```sh
python -m venv .venv && . .venv/bin/activate
pip install -e .[dev]
python -m pytest -q
```

There is no third-party runtime dependency: the CLI imports only the Python standard
library. Test dependencies are limited to `pytest` (the `[dev]` extra).

## The stdlib-only rule

- Python >= 3.11, standard library only. No third-party imports in `src/apple_kit/` — not
  even at optional/try levels.
- `from __future__ import annotations` is the first import of every module.
- Importing a module must be side-effect free: no subprocesses, no Apple tooling, no
  filesystem or network access at import time (that is what makes the CLI's lazy group
  loading work on Linux).
- Everything must run, and the test suite must pass, on Linux; macOS-only behaviour sits
  behind platform guards and `pytest.mark.macos` tests.

## Adding a verb

1. Add the verb to the group's module as a `register(subparsers)`-driven `add_parser` entry
   whose handler returns a `Receipt`.
2. The handler **must** return a `Receipt` (from `apple_kit.receipt`) — the CLI wraps
   stages, prints `--json`, and derives the process exit code from it. Never `sys.exit`
   from a handler and never print raw success text.
3. Stages, not prints: model steps as named stages (`passed`/`failed`/`blocked`/`skipped`),
   attach machine-readable values to the stage or receipt `context`, and put the paths of
   anything written (logs, screenshots) into `receipt.artefacts`. Use `BlockedError` for
   environmental preconditions (missing tooling, locked device, low disk) so retries are
   distinguishable from real failures.
4. Register new top-level groups in `cli.GROUPS` with the same
   `(module_name, one-line-help)` pattern; the group module exposes `register(subparsers)`
   and the CLI loads it lazily on first use.
5. Keep the human summary compact (the receipt renders it); details belong in stage
   `data`/`context` and in evidence files, never in ad-hoc stdout.

## Exit codes (do not reinvent)

Every verb: `0` ok, `1` failed, `2` blocked (see `receipt.py`; the fuller contract is in
[`docs/CONTRACT.md`](docs/CONTRACT.md)). CLI-level usage errors (unknown group, bad flag,
missing argument) also exit `2` with text on stderr and no receipt.

## No private identifiers

Never commit team ids, key ids, device UDIDs, bundle ids or names of real apps, people,
hosts or companies, and never private URLs or repo paths. Use obviously fake values
(`ABCDE12345`, `com.example.demo`, `build-host.example.com`). Maintainers run an
identifier scrub over the tree and history before every release; the list of banned
literals is kept out of the repository. If external material must be referenced, genericise it first — also for anything in the
characterisation fixtures.

## Tests

- There is no hosted CI: run the checks below locally before sending a change.
- `python -m pytest -q` runs the default suite (the pre-port characterisation tests under
  `tests/characterisation/original/` are opt-in via `AK_ORIGINAL=1` and not collected).
- Keep `pytest.mark.macos` for tests that need macOS tooling so the Linux suite stays green.
- Swift: `cd swift/DebugBridgeCore && swift build && swift test` (natively, or in a
  `swift:6.0` container).
- New behaviour: prefer tests that pin the receipt (stages, exit code, JSON) — they break
  loudly when a CLI contract changes.
