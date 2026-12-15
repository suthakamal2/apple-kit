# Run apple-kit on a Mac over SSH

The Mac executes commands in **its own checkout of your app**. Apart from the
[typecheck upload](#special-case-toolchain-typecheck), ordinary commands
transfer no source files. A successful build can describe a different revision
from the one open in your editor.

## Connect a Linux client

1. Install apple-kit on both machines. On the Mac, from the apple-kit source
   checkout, create an isolated environment for the remote CLI.

```sh
python3 -m venv "$HOME/.venvs/apple-kit"
"$HOME/.venvs/apple-kit/bin/python" -m pip install .
"$HOME/.venvs/apple-kit/bin/python" -m apple_kit --version
```

2. On the client, use an existing SSH alias with non-interactive access.
   Replace the sample paths with the Mac account's paths. The interpreter
   must be able to import `apple_kit`. A separate pipx or uv tool installation
   does not make it importable from the system Python.

```sh
export KIT_APPLE_REMOTE=1
export KIT_APPLE_SSH_HOST=lab-mac
export KIT_APPLE_REPO='~/work/demo'
export KIT_APPLE_PYTHON=/Users/builder/.venvs/apple-kit/bin/python
apple --mac-info
apple init list-templates --json
```

3. Compare the reported Git revision and dirty-file count with the project
   you intend to test. The information probe checks the directory and Python
   version. The second command actually imports the remote package. If both
   succeed, try `apple swift discover --json` and check the paths.

4. Run `apple toolchain doctor --json` for Xcode and simulator diagnostics.
   A remote login alone does not supply a GUI session. Use `apple exec --status`
   to check the Mac session before requesting GUI automation.

To return to local execution, set `KIT_APPLE_REMOTE=0` and omit explicit host
flags. On a Mac client, use `--mac-host lab-mac` on each remote command.

## When forwarding happens

`apple` is a single program on every host, but the entry point chooses where the command runs.

- On **macOS**, the CLI runs locally — except when `--mac-info`/`--mac-host` is given,
  which always forward (handy for probing the remote setup).
- On a **non-macOS** host, every invocation is re-run over ssh on the Mac **except**:
  - `apple --help` / `apple -h`, and any command line that contains `-h`/`--help` before a
    `--` separator (argparse can answer those without touching the Mac);
  - `apple --version`.
- The forwarder's own flags are the exception to `KIT_APPLE_REMOTE=0`: a command line
  carrying `--mac-info` or `--mac-host` is **always handled by the forwarder** — those flags
  need the Mac (an ssh round trip) even when forwarding is switched off for the verb itself.

`KIT_APPLE_REMOTE=0` therefore runs the CLI **locally** even on Linux: useful for the
portable verbs (`init` scaffolding, the `swift` gate, `--help`) and for testing the receipt
machinery. The macOS-only verbs (simulator, device, Xcode, Aqua session) still need a Mac:
with forwarding disabled they fail on Linux — some report `blocked` receipts, others exit
non-zero without a receipt — so the supported way to use these verbs from a Linux host is
ssh forwarding to a Mac.

## Forwarder-only flags

These are parsed on the calling host and **never forwarded** (they are stripped before the
remote command is built):

| flag | meaning |
|---|---|
| `--mac-host H` | ssh destination (default from `KIT_APPLE_SSH_HOST`, else the module default `mac`) |
| `--mac-repo P` | path of the app working directory on the Mac (default from `KIT_APPLE_REPO`, else `~/example/repo-main`; a leading `~/` is expanded by the remote shell) |
| `--pull DIR` | after the run, `scp` allow-listed artefacts from the receipt back into local `DIR` |
| `--mac-info` | do not run a verb; print one line describing the Mac (host, repo, git `HEAD`, dirty-file count, python version) |

Environment fallbacks for the first two, plus the interpreter used on the Mac:

| env var | overrides |
|---|---|
| `KIT_APPLE_SSH_HOST` | the `--mac-host` default |
| `KIT_APPLE_REPO` | the `--mac-repo` default |
| `KIT_APPLE_PYTHON` | the python binary invoked on the Mac (default `/opt/homebrew/bin/python3`) |

A forwarder flag may be given as `--flag value` or `--flag=value`. The host value must
match `[A-Za-z0-9_.@:-]+` and must not start with `-`; anything else is refused with one
stderr line and exit 2.

## Transport and failure modes

- Transport is **ssh only**, wherever an `ssh` binary exists. Arguments are quoted with
  `shlex` and reach the Mac byte-for-byte (order preserved); the remote command is
  `cd <repo> && exec <python> -m apple_kit <argv>`.
- **Missing ssh binary** (e.g. a container with no ssh): one clean error line on stderr —
  `apple: ssh binary not found on this host, …` — and **exit 2**. No receipt: nothing ran.
- **Unreachable Mac** (ssh rc 255): one explanation line ("Mac unreachable; check …") and
  **exit 2**.
- **Local path warning:** arguments that your shell expanded into a path on the calling
  host (e.g. an unquoted `~/x` became `/home/you/x`) are flagged on stderr as "a path on
  this host, not the Mac"; use an absolute Mac path or a path relative to its checkout.

## `--pull`: artefact retrieval

Without `--pull`, output behaves exactly like a local run: the remote stdout/stderr streams
through, and the process exit code is the remote receipt's exit code. With `--pull DIR`:

1. The CLI forces `--json` on the forwarded command (adding it before any child arguments when absent).
2. The last JSON object on stdout that looks like a receipt is parsed.
3. Every path in the receipt's `artefacts` and stage `log_path` fields that matches the
   allow-list (`/Users/<name>/Library/Logs|Caches/apple-kit/...`, no `..`, only ordinary
   path characters) is checked on the Mac. A regular file whose resolved path also
   passes the filter and which is not a symlink is copied with `scp` into local `DIR` (created on demand; name clashes
   get a `2-`, `3-`, … prefix). Failed copies print a line but do not change the exit code.
4. Output is the receipt summary — with the local copies appended as `→ <local path>` lines
   and the receipt's captured `stdout`/`stderr` context printed after it — or the receipt
   JSON with an added `"pulled": {remote path: local path}` object when the caller passed
   `--json`. The exit code is the remote receipt's exit code.

## Special case: `toolchain typecheck`

Plain forwarding would typecheck files that only exist on the calling host. For
`toolchain typecheck` the forwarder instead: validates the file arguments (relative paths,
no `..`, regular files, at most 5 MiB in total), tars them onto stdin, and rebuilds the
command around a temporary directory on the Mac. `--dirty` additionally uploads locally
modified/untracked Swift and manifest files under `apps/` or `clients/`. With `--app`, the
uploaded files are applied to a temporary copy of the app tree.
Review modified and untracked files before sending them. Command arguments
are sent to the Mac and may appear in logs.
