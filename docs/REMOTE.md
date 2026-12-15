# Running apple-kit from a non-macOS host

Every apple-kit verb that drives Apple tooling needs macOS (`launchctl`, the Aqua GUI
session, `simctl`, CoreDevice, the Keychain). To keep a Linux box (or a headless container)
usable as the *driver*, the module `src/apple_kit/remote.py` forwards the command to a Mac
over `ssh`. This file documents that forwarding behaviour; the entry point is
`src/apple_kit/__main__.py`.

## When forwarding happens

`apple` is a single program on every host, but the same argv may be executed twice in
disguise:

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
| `--mac-repo P` | path of the apple-kit checkout on the Mac (default from `KIT_APPLE_REPO`, else `~/example/repo-main`; a leading `~/` is expanded by the remote shell) |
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
- **Local-heap warning:** arguments that your shell expanded into a path on the calling
  host (e.g. an unquoted `~/x` became `/home/you/x`) are flagged on stderr as "a path on
  this host, not the Mac"; quote `'~/...'` to mean the Mac's home, or pass a relative path.

## `--pull`: artefact retrieval

Without `--pull`, output behaves exactly like a local run: the remote stdout/stderr streams
through, and the process exit code is the remote receipt's exit code. With `--pull DIR`:

1. The CLI forces `--json` on the forwarded command (appending it when absent).
2. The last JSON object on stdout that looks like a receipt is parsed.
3. Every path in the receipt's `artefacts` and stage `log_path` fields that matches the
   allow-list (`/Users/<name>/Library/Logs|Caches/apple-kit/...`, no `..`, only ordinary
   path characters) is copied with `scp` into local `DIR` (created on demand; name clashes
   get a `2-`, `3-`, … prefix). Failed copies print a line but do not change the exit code.
4. Output is the receipt summary — with the local copies appended as `→ <local path>` lines
   and the receipt's captured `stdout`/`stderr` context printed after it — or the receipt
   JSON with an added `"pulled": {remote path: local path}` object when the caller passed
   `--json`. The exit code is the remote receipt's exit code.

## Special case: `toolchain typecheck`

Plain forwarding would typecheck files that only exist on the calling host. For
`toolchain typecheck` the forwarder instead: validates the file arguments (relative paths,
no `..`, regular files, at most 5 MB in total), tars them onto stdin, and rebuilds the
command around a temporary directory on the Mac. `--dirty` additionally uploads locally
modified/untracked Swift and manifest files under `apps/` or `clients/`. With `--app`, the
package is overlayed into the app's tree before typechecking.
