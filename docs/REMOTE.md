# Run apple-kit on a Mac over SSH

This page explains how to run `apple` from Linux, or from a second Mac,
against a Mac that has Xcode. It is for anyone whose editor and whose Mac are
different machines.

Running a command on the Mac over SSH is called SSH forwarding. The app's Git
working tree on the Mac is called the Mac checkout.

**The Mac runs each command in its own checkout. Apart from the files that
`toolchain typecheck` uploads, nothing copies your source to the Mac.** A
successful build can describe a different revision from the one open in your
editor.
[Keep the Mac checkout current](#keep-the-mac-checkout-current) explains how
to check.

## You need

- An SSH alias for the Mac with key authentication that works
  non-interactively. apple-kit runs `ssh` with `BatchMode=yes`, so a password
  or passphrase prompt fails instead of waiting.
- apple-kit installed on the Mac for the Python interpreter that
  `KIT_APPLE_PYTHON` names.
- A Git checkout of the app on the Mac, at the path that `KIT_APPLE_REPO` or
  `--mac-repo` names.

## Set up the Mac and the client

1. On the Mac, from the apple-kit source checkout, install apple-kit into its
   own virtual environment.

   ```sh
   python3 -m venv "$HOME/.venvs/apple-kit"
   "$HOME/.venvs/apple-kit/bin/python" -m pip install .
   "$HOME/.venvs/apple-kit/bin/python" -m apple_kit --version
   ```

   The last command prints the installed version.

2. On the client, install apple-kit as the
   [README](../README.md#try-the-cli) describes, then check it.

   ```sh
   apple --version
   ```

   You should see `apple-kit` and a version number. This command is answered
   on the client and does not contact the Mac.

3. On the client, name the SSH alias, the Mac checkout and the Mac
   interpreter. Replace the sample values with your own. Quote a path that
   starts with `~/` so that the Mac expands it, not your local shell.

   ```sh
   export KIT_APPLE_SSH_HOST=lab-mac
   export KIT_APPLE_REPO='~/work/demo'
   export KIT_APPLE_PYTHON=/Users/you/.venvs/apple-kit/bin/python
   ```

   Without `KIT_APPLE_PYTHON`, the Mac runs `/opt/homebrew/bin/python3`.
   Whichever interpreter runs, it must be able to import `apple_kit`. A
   separate pipx or uv tool installation on the Mac does not make it
   importable from the system Python.

4. Ask the Mac to describe itself.

   ```sh
   apple --mac-info
   ```

   You should see one line in this form.

   ```text
   mac=<host> repo=<path> head=<commit> dirty=<count> python=<version>
   ```

   This proves that SSH works, that the checkout exists and that the
   interpreter starts. It does not prove that the interpreter can import
   apple-kit.

5. Run one forwarded command.

   ```sh
   apple init list-templates
   ```

   You should see `OK  init list-templates` and a receipt path under the Mac
   account's home directory. That path shows the command ran on the Mac. A
   Python error that says there is no module named `apple_kit` means
   `KIT_APPLE_PYTHON` names an interpreter without apple-kit.

6. Run `apple toolchain doctor` to check Xcode and the simulators on the Mac.
   Run `apple exec --status` to check the GUI session. An SSH login alone does
   not give you one. See [HOST.md](HOST.md).

## Where each command runs

On Linux, every command is forwarded to the Mac unless you set
`KIT_APPLE_REMOTE=0`. The table shows what each command group does when you
set it, and what the group needs on the Mac when you forward it.

| Command group | With `KIT_APPLE_REMOTE=0` on Linux | Needs on the Mac |
|---|---|---|
| `init` | Runs | Nothing |
| `swift` | Runs | Nothing |
| `host status` | Runs, but reports the Linux machine | Nothing |
| `host install-guard`, `host uninstall-guard` | Failed, exit 1 | GUI session |
| `toolchain` | Blocked, exit 2 (`typecheck` without `--app`: failed, exit 1) | Xcode |
| `sim`, `scenario`, `agent` | Blocked, exit 2 | Xcode and the Kit simulators |
| `exec` | Blocked, exit 2 | GUI session |
| `mac` | Blocked, exit 2 | Xcode and a GUI session |
| `device` | Failed, exit 1 | Xcode and a paired device |
| `signing` | Blocked, exit 2 | App Store Connect credentials |

The third column names the main requirement only. `apple toolchain doctor`
reports the rest. The `signing` row describes a machine with no App Store
Connect credentials.

Blocked means a requirement is missing, and the receipt names it. The failed
results come from commands that call `launchctl`, which Linux does not have.
They are the `device` commands, `toolchain typecheck` without `--app`, and
the two guard commands. `device deploy`, `device launch` and `device logs`
are blocked instead when they cannot find the app's project file,
`apple.toml`.

Every result in the table comes with a receipt, on Linux too. Only a usage
error exits 2 without one. [CONTRACT.md](CONTRACT.md#exit-codes) defines the
exit codes.

The rules that decide where a command runs are these.

- On Linux, a command is forwarded unless `KIT_APPLE_REMOTE=0` is set.
- On macOS, a command runs locally.
- A command line with `-h`, `--help` or `--version` before any `--` is
  answered locally, on Linux too.
- `--mac-host` and `--mac-info` before any `--` always use SSH. This holds on
  macOS, with `KIT_APPLE_REMOTE=0`, and when the command line also asks for
  help or the version.

From a Mac client, add `--mac-host lab-mac` to each command you want the other
Mac to run.

## What is sent to the Mac

apple-kit sends the command line and nothing else, with one exception:
[`toolchain typecheck`](#what-toolchain-typecheck-uploads) uploads the files
you name.

The Mac runs this command, with each argument quoted so that it arrives
unchanged and in the same order.

```text
cd <repo> && exec <python> -m apple_kit <arguments>
```

Arguments can appear in logs and receipts on the Mac. Do not put secrets in
them.

Environment variables are not forwarded. Variables that configure apple-kit,
such as `APPLE_KIT_PROJECT`, `SWIFT_REPO_ROOT`, `DEVELOPER_DIR`, the App Store
Connect settings and the host limits in [HOST.md](HOST.md), must be set on the
Mac.

The standard input of your shell is not forwarded either.

A path argument means a path on the Mac. Quote `'~/x'`, or use a path
relative to the Mac checkout. If your shell expands `~/x` to a path under your
local home directory, apple-kit forwards it unchanged. On a client whose home
directory is not under `/Users/`, it also prints a warning that the value "is
a path on this host, not the Mac".

### Forwarding options

apple-kit reads these options on the client and removes them from the command
line before it forwards the rest. Put them before any `--`. Give a value as
`--flag value` or `--flag=value`. `--mac-info` takes no value.

| Option | Effect |
|---|---|
| `--mac-host HOST` | SSH destination. Letters, digits and `_.@:-` only. |
| `--mac-repo PATH` | Mac checkout to run in. |
| `--pull DIR` | Copy result files back into local `DIR`. |
| `--mac-info` | Print the one-line description of the Mac and run nothing else. |

| Variable | Sets | Default |
|---|---|---|
| `KIT_APPLE_REMOTE` | `0` turns forwarding off on Linux | `1` |
| `KIT_APPLE_SSH_HOST` | SSH destination when `--mac-host` is absent | `mac` |
| `KIT_APPLE_REPO` | Mac checkout when `--mac-repo` is absent | `~/example/repo-main` |
| `KIT_APPLE_PYTHON` | Python interpreter on the Mac | `/opt/homebrew/bin/python3` |

The default checkout path is a placeholder. Set `KIT_APPLE_REPO` or pass
`--mac-repo`.

## Keep the Mac checkout current

No apple-kit command copies source to the Mac checkout. You update it with
Git on the Mac: commit and push from your editor's machine, then pull on the
Mac.

Before you trust a result, run `apple --mac-info`.

```text
mac=<host> repo=<path> head=<commit> dirty=<count> python=<version>
```

- `head` is the short commit ID of the Mac checkout. Compare it with
  `git rev-parse --short HEAD` in your own checkout.
- `dirty` is the number of lines that `git status --porcelain` prints on the
  Mac. Any number above 0 means the Mac has modified or untracked files that
  your commit does not describe.

If `head` differs or `dirty` is not 0, the build or test result describes the
Mac's files, not yours.

### What `toolchain typecheck` uploads

`toolchain typecheck` is the only command that sends files. It packs the
files you name, normally Swift files, and sends them over the SSH connection.
Each file must be a relative path without `..` and a regular file. The total
must be at most 5 MiB.

Without `--app`, the Mac unpacks the files into a new directory named
`/tmp/apple-kit-tc.XXXXXX`, type-checks them there and deletes the directory.
The check runs in that directory, not in the Mac checkout. The command does
set `PYTHONPATH` to the Mac checkout, so Python can import modules from the
top of it.

With `--app`, the Mac unpacks the files into the same kind of temporary
directory. It then copies them into a reusable detached Git worktree at
`~/Library/Caches/apple-kit/tc-worktree/<slug>` and type-checks the app
there. Each run first resets that worktree to the current `HEAD` of the Mac
checkout and removes untracked files from it. The tree that is checked is
therefore the Mac's committed `HEAD` plus your uploads. Uncommitted edits on
the Mac are not included.

The Mac's main working tree is not changed. Git records the extra worktree in
that repository, and the worktree stays between runs. Later builds do not use
it.

`--dirty` works only with `--app`. It adds the files that Git reports as
modified or untracked under `apps/` or `clients/` in your local directory:
`.swift` files, `Package.swift` and `project.yml`. Files under `Vendor/` or
`.build/` are left out. Review what Git reports before you send it.

## What `--pull` copies back

Receipts, logs and screenshots are written on the Mac. `--pull DIR` copies
them to the client after the command ends.

```sh
apple --pull ./evidence sim shot
```

You should see the receipt summary, with a `→ <local path>` line under each
file that was copied.

With `--pull`, apple-kit adds `--json` to the forwarded command if you did
not, and reads the receipt from the output. It then considers every path in
the receipt's `artefacts` list and every stage `log_path`.

A path is copied only if all of these hold.

- It is under `/Users/<any account>/Library/Logs/apple-kit/` or
  `/Users/<any account>/Library/Caches/apple-kit/`. The account does not have
  to be the SSH user.
- It has no `..` part and only ordinary path characters.
- On the Mac it is a regular file and not a symbolic link, and its resolved
  path is also under one of those two roots.

Directories are never copied. A path outside the two roots is skipped without
a message. A path that fails the check on the Mac is skipped with a line on
stderr that starts `apple: not pulling`.

apple-kit creates `DIR` if needed. A file whose name is already taken in `DIR`
gets a `2-` prefix, then `3-`. A failed copy prints
`apple: scp of <path> failed` and does not change the exit code.

If you passed `--json`, the output is the receipt with an added `pulled`
object that maps each Mac path to its local copy. Otherwise the output is the
summary, followed by the command's captured output from the receipt.

The exit code is the receipt's `exit_code`. If no receipt can be read, the
Mac's raw output is printed, nothing is copied, and the exit code is the SSH
status.

Without `--pull`, output streams from the Mac as it would locally, and the
exit code is the exit code of the command on the Mac.

With or without `--pull`, an SSH status of 255 is reported as an unreachable
Mac and exits 2. `ssh` returns 255 for its own errors, and apple-kit cannot
tell that apart from a command on the Mac that exits 255.

## Common failures

Each of these prints one line on stderr and exits 2 with no receipt, unless
the table says otherwise.

| Message | Cause and fix |
|---|---|
| `ssh binary not found on this host` | The client has no `ssh` program. Install an SSH client. |
| `ssh to <host> failed (rc=255): Mac unreachable` | SSH could not connect or authenticate. Run `ssh <host> true` and fix that first. |
| `invalid --mac-host` | The destination has a character outside letters, digits and `_.@:-`, or starts with `-`. |
| `<flag> needs a value` | A forwarding option is the last word on the line. |
| `mac info failed on <host>` | `--mac-info` could not read the checkout or start Python. Check `KIT_APPLE_REPO` and `KIT_APPLE_PYTHON`. The exit code is the remote status. |
| `typecheck file must be a relative path without '..'` | Run `toolchain typecheck` from a directory above the files and name them relatively. |
| `typecheck file not found or not a regular file` | A named file is missing on the client, or is a directory. |
| `typecheck upload exceeds 5 MB` | Name fewer files. |

SSH gives up connecting after 10 seconds.

A command that reaches the Mac and then waits or reports `blocked` is usually
held by a host limit, a missing GUI session or a missing simulator.
[HOST.md](HOST.md) covers those.
