# Contributing

Short version: stdlib-only Python (>= 3.11), receipts everywhere, and no private
identifiers of any kind. New verbs must follow the receipt contract so that agents and
scripts can drive every command the same way.

## Setup

From a checkout, no external services needed:

```sh
python -m venv .venv && . .venv/bin/activate
python -m pip install -e '.[dev]'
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
- `python -m pytest -q` includes the characterisation suite in
  `tests/characterisation/retargeted/`. Explain intentional behaviour changes and
  include a regression that failed before your fix.
- Keep `pytest.mark.macos` for tests that need macOS tooling so the Linux suite stays green.
- Swift: `cd swift/DebugBridgeCore && swift build && swift test` (natively, or in a
  `swift:6.0` container).
- New behaviour: prefer tests that pin the receipt (stages, exit code, JSON) — they break
  loudly when a CLI contract changes.

## Before opening a pull request

Include a small reproducer, expected and observed behaviour, the OS and Python
version, and the checks you ran. State which Mac, simulator or signing paths
remain untested. Share redacted stage details instead of full receipts.

For CLI changes, exercise the installed entry point outside the checkout.
From the source root, with the development environment active, run

```sh
example="$PWD/examples/tick"
(
  set -eu
  cd "$(mktemp -d)"
  export KIT_APPLE_REMOTE=0
  sh "$example/prepare.sh"
  apple swift check apps/tick/Core --json
)
```

This tests scaffold generation and static checks without Xcode. For a Mac
integration change, follow the [Tick walkthrough](examples/tick/) on a disposable
simulator and check the UI assertion too. Keep the [agent skill](skills/apple-dev/)
and [receipt contract](docs/CONTRACT.md) in sync with command behaviour.

## Prepare release files

Build from a reviewed commit in a clean directory. An ordinary source archive
can contain the build account’s username and group in its tar headers, even
when no file mentions them. The following uses Git, uv and GNU tar on Linux.
It keeps the original build separate and writes the files for review under
`$work/release`.

```sh
set -eu
work=$(mktemp -d)
mkdir "$work/source" "$work/unpack" "$work/release"
git archive HEAD | tar -xf - -C "$work/source"
(
  cd "$work/source"
  uv build --out-dir "$work/build"
)
cp "$work/build/"*.whl "$work/release/"
for archive in "$work/build/"*.tar.gz; do
  name=$(basename "$archive")
  tar -xzf "$archive" -C "$work/unpack"
  tar -C "$work/unpack" --sort=name --format=posix \
    --pax-option=delete=atime,delete=ctime --numeric-owner --owner=0 --group=0 \
    --mode='u+rwX,go+rX,go-w' -czf "$work/release/$name" "${name%.tar.gz}"
  tar -tvzf "$work/release/$name" | sed -n '1,10p'
done
```

Check for `0/0` ownership and the expected package directory. Inspect both
archives for private identifiers. Install the wheel in a fresh environment,
try the README walkthrough outside the source tree and run the tests from
the extracted source distribution. Record the exact commit and checksums.
