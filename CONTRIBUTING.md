# Contributing

This page is for anyone who wants to change apple-kit. It covers how to set up
a checkout, which checks to run, what a change must include and how the code
and the documentation are written. Terms such as Core package, receipt and
stage are defined in the [glossary](docs/README.md#glossary).

## Set up a development checkout

You need Git and Python 3.11 or newer. You do not need a Mac.

```sh
git clone https://github.com/suthakamal2/apple-kit.git
cd apple-kit
python3 -m venv .venv && . .venv/bin/activate
python -m pip install -e '.[dev]'
apple --version
```

The last command should print `apple-kit 0.1.0`.

The CLI imports only the Python standard library. The `dev` extra installs
`pytest` and its dependencies, which only the tests need.

## Run the tests

From the root of the checkout, with the virtual environment active, run:

```sh
python -m pytest -q
```

The run should end with a line that reports passed tests and no failures.

The suite runs on Linux without a Mac, Xcode, a Swift toolchain or Docker. A
test that samples real macOS processes is skipped off macOS. A few signing
tests use the `openssl` command and are skipped when it is not installed.

The characterisation tests in `tests/characterisation/retargeted/` pin the
current behaviour of most modules. If you change behaviour on purpose, update
the test and put a comment that starts with `# INTENDED-CHANGE:` above it. Say
what changed and why. The existing tests show the pattern.

### Test the Swift package

`swift/DebugBridgeCore` is a separate Swift package. The CLI does not use it.
If you change it, build and test it with Swift 6, natively or in Docker:

```sh
cd swift/DebugBridgeCore
docker run --rm -v "$PWD":/src -w /src swift:6.0 sh -c 'swift build && swift test'
```

XCTest should report 0 failures. With a native Swift 6 toolchain, run
`swift build && swift test` in the same directory instead.

### Try the installed command

For a change to the CLI, also run the installed `apple` command outside the
checkout. From the root of the checkout, with the virtual environment active,
run:

```sh
example="$PWD/examples/tick"
(
  set -eu
  cd "$(mktemp -d)"
  export KIT_APPLE_REMOTE=0
  sh "$example/prepare.sh"
  apple swift all apps/tick/Core
)
```

`KIT_APPLE_REMOTE=0` keeps the commands on your machine instead of forwarding
them to a Mac over SSH. The script creates the Tick example's Core package in
a temporary directory and runs the static checks on it. `apple swift all` then
builds and tests that package, with `swift` from your `PATH` or, failing that,
Docker and the `swift:6.0` image. Each command should print a summary whose
first line starts with `OK`. If you have neither Swift nor Docker, the last
command exits 2 and reports `swift/docker unavailable`. If Docker is installed
but its daemon is not running, the last command fails with exit 1 and prints
Docker's own error.

For a change that needs the Mac, follow the [Tick tutorial](examples/tick/)
on a simulator you can throw away, including its UI assertion.

## What a change must include

Each change needs three things:

- A test that fails without your change and passes with it. For a new
  command or a change to a command's output, test the receipt: its stages,
  its exit code and its JSON. A receipt is the JSON report each command
  prints with `--json`.
- Documentation. Update every page that describes the behaviour you changed.
  That usually means the command reference in
  [`skills/apple-dev/references/commands.md`](skills/apple-dev/references/commands.md),
  the [agent skill](skills/apple-dev/SKILL.md) and, for receipt fields or exit
  codes, the [receipt contract](docs/CONTRACT.md).
- A changelog line. Add one line to [`CHANGELOG.md`](CHANGELOG.md) for each
  change a user would notice. Put it under a `## Unreleased` heading above
  the latest version, and create that heading if it is not there.

## Use synthetic identifiers

**Never commit team IDs, key IDs, device UDIDs, bundle IDs, or the names of
real apps, people, hosts or companies. Never commit private URLs or private
repository paths.**

Use obviously fake values instead, such as `ABCDE12345`, `com.example.demo`
and `build-host.example.com`. This applies to test fixtures as well. Make any
material you take from elsewhere generic before you add it.

## Follow the code rules

- Code in `src/apple_kit/` uses the Python standard library only. Do not add a
  third-party import, not even an optional one inside `try`.
- `from __future__ import annotations` is the first import of every module.
- Importing a module has no side effects. It starts no process, calls no Apple
  tool and touches no file or network. The CLI imports a group's module only
  when you use that group.
- Every module must import, and the test suite must pass, on Linux. Put
  macOS-only behaviour behind a platform check. Mark a test that needs macOS
  with `@pytest.mark.macos` and skip it when `sys.platform != "darwin"`.

## Add a command

`apple sim boot` is the `boot` command in the `sim` group. Each group lives in
one module under `src/apple_kit/`.

1. In the group's module, add the command's parser inside `register()` and set
   its handler.
2. Make the handler return a `Receipt` from `apple_kit.receipt`. The CLI saves
   the receipt, prints it and takes the exit code from it. Do not call
   `sys.exit` from a handler or print your own success text. If a handler
   returns anything else, the CLI reports a failed stage.
3. Record each step as a named stage with the status `passed`, `failed`,
   `blocked` or `skipped`. Put machine-readable values in the stage's `data` or
   the receipt's `context`. Add the path of every file you write, such as a log
   or a screenshot, to `receipt.artefacts`.
4. Do the work inside `with receipt.stage(...)` blocks. An exception raised
   in a stage marks that stage failed (exit 1). Raise `BlockedError` instead
   when something outside the code is missing, such as Xcode, a GUI session or
   free disk. The stage then reports blocked (exit 2), so a caller knows a
   retry may work. The CLI does not catch an exception raised outside a stage.
5. To add a group, add an entry to `GROUPS` in `src/apple_kit/cli.py` with the
   module name and a one-line help text. The module must define
   `register(subparsers)`.

Keep the human summary short. Details belong in stage data and in files in the
evidence directory, not in extra output. Every command uses the same exit
codes: 0 passed, 1 failed, 2 blocked. The full rules are in
[the receipt contract](docs/CONTRACT.md#exit-codes).

## Write the documentation

Use the terms in the [glossary](docs/README.md#glossary), and use one name for
each thing. Four more rules matter most:

- Write short sentences in British English, one fact each. Do not use em
  dashes or semicolon chains. Never respell a flag, a field or a file name.
- After each command block, say what the reader should see.
- Give each rule one home and link to it elsewhere. Exit codes live in
  [`docs/CONTRACT.md`](docs/CONTRACT.md#exit-codes).
- Say what the tool does not do as plainly as what it does.

## Open a pull request

There is no hosted CI. Run the checks on your own machine before you open a
pull request, and say in it which checks you ran.

In the pull request, include:

- a small reproducer, with the expected and the observed behaviour
- your operating system and Python version
- which Mac, simulator or signing paths you could not test
- redacted stage details instead of full receipts

## Prepare release files

This section is for maintainers. Build from a reviewed commit in a clean
directory. An ordinary source archive can record the build account's user and
group names in its tar headers, even when no file mentions them. The script
below uses Git, uv and GNU tar on Linux. It keeps the original build apart and
writes the files for review to `$work/release`.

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

The listing should show `0/0` as the owner of each entry and an
`apple_kit-0.1.0/` package directory. Then:

1. Check both archives for private identifiers.
2. Install the wheel in a fresh environment and follow the
   [Try the CLI](README.md#try-the-cli) outside the source tree.
3. Run the tests from the extracted source distribution.
4. Record the exact commit and the checksums of both files.
