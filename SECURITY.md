# Security

This page tells you how to report a vulnerability, and what apple-kit does on
the machine it runs on and on the Mac it reaches. Read it before you point the
tool at a Mac that holds private work or that other people use.

## Report a vulnerability

Use a private GitHub security advisory on the repository. Include the affected
command, version, reproduction steps and expected behaviour. If the form is
unavailable, open a public issue asking for a private contact route. Omit
sensitive details from the issue.

## What apple-kit can do

**Every command runs as your user account, with all of that account's
permissions. Nothing is sandboxed.** On a Linux client the commands are
forwarded over SSH by default, so the same holds for the account you log in to
on the Mac. [Run apple-kit on a Mac over SSH](docs/REMOTE.md) covers the
forwarding rules.

Four features deserve attention before you allow a script or an agent to call
the tool:

- `apple exec` runs any command you give it inside the GUI session, which is
  the desktop login session on the Mac. It is a remote shell for that account
  in all but name.
- Builds compile the project you name. Treat that project's build scripts and
  package manifests as code that runs as your user.
- `apple mac tree`, `press`, `click`, `type`, `scroll`, `wait`, `window` and
  `shot` read and drive one Mac app through the accessibility interface. They
  can read any text that app shows, and they post real clicks and keystrokes.
- `apple scenario run` and `apple agent run` launch apps, open URLs, tap, type
  and swipe in a simulator. A scenario is a JSON file of scripted steps, so
  review it as you would a script. With `agent run`, a model chooses each
  step.

### `apple exec` and the broker

`apple exec` reaches the GUI session through the broker, a per-user launchd
agent that `apple exec --install-broker` installs. The broker listens on a
Unix socket at `~/Library/Caches/apple-kit/broker.sock`. The socket has mode
`0600` and its directory has mode `0700`. There is no other authentication.
Any process that can open the socket can run commands as you, so treat socket
access as shell access. Do not loosen those permissions, and do not relay the
socket to another user or machine.

The broker receives the command as an argument list and starts it without a
shell. A request must name an existing absolute working directory, or accept
the broker's own, before anything runs.

When the broker is not available, `apple exec` can fall back to a one-shot
launchd job in the same GUI session. With `--via direct`, apple-kit starts the
command itself, without the broker or launchd. The command then runs in the
caller's own session, so it reaches the GUI only if the caller is already in
the GUI session.

### Limits on Mac accessibility commands

The `apple mac` accessibility commands build one request from your flags: the
target process, the element matchers and the text to type. That request is
input you trust. The code applies these checks to it:

- A process name must match a strict pattern and must not start with `-`, so
  it cannot be read as an option.
- A `--pid` value must belong to the process the request names.
- No input is posted when the screen is locked, or when the lock state cannot
  be read.
- Window ownership is checked again immediately before a click.
- Typed text is capped at 4096 characters, and one tree walk at 5000 elements.

## What it changes, and which commands only read

A failed command may already have completed some of its writes. Read the
receipt, the JSON record each command prints, to see which stages ran.

| Area | What changes |
| --- | --- |
| Simulators | `apple toolchain setup` creates any missing Kit simulator (`kit-iphone`, `kit-ipad`, `kit-watch`) and pairs the watch with the phone. It renames an outdated Kit simulator to `kit-<role>-preserved-<UDID>` and does not delete it. With `--runtimes` it downloads simulator platforms. `apple sim boot` shuts down other booted simulators when more than `KIT_APPLE_MAX_SIMS` (default 2) would be running. It spares a simulator that another apple-kit command has locked. `apple sim erase` works only on simulators named `kit-*`. A role that does not resolve to exactly one available simulator blocks the command. Other `apple sim` commands install apps, set permissions and change simulator state. |
| Build products | Builds write derived data under `~/Library/Caches/apple-kit/dd`. `apple mac build` and `apple mac deploy` replace the app's installed copy in `/Applications` or `~/Applications`, keep one backup of the previous copy, and stop the running copy before launch. `apple device deploy` installs and launches the app on a physical device. |
| Signing assets | These commands write to your Apple developer account: `signing bundles register`, `caps enable`, `caps ensure`, `devices register`, `devices sync --apply`, `profiles create`, `profiles ensure`, `profiles ensure-adhoc` and `pipeline`. `signing pipeline` creates and installs a new profile for each bundle on every run. It enables only the capabilities you list with `--caps`. `signing profiles download`, `profiles create --install`, `profiles ensure`, `profiles ensure-adhoc` and `pipeline` also write the profile into Xcode's two provisioning directories on the Mac. |
| Signing during a build | `apple mac build`, `apple mac deploy` and `apple device deploy` sign automatically by default (`asc-auto`, see [signing modes](docs/APPLE-TOML.md#signing-modes)). In that mode they pass `-allowProvisioningUpdates` and `-allowProvisioningDeviceRegistration` to `xcodebuild`, so the build itself can update provisioning and register devices in your developer account. To opt out, pass `--signing manual` to the `apple mac` commands. For `apple device deploy`, set `signing = "manual"` in `apple.toml`. |
| Keychain items | Only `apple signing setup` writes to the macOS Keychain. It stores the App Store Connect issuer ID and key ID as two generic passwords under the service `dev.applekit.asc`. |
| launchd jobs | `apple exec --install-broker` installs the agent `dev.applekit.broker`. `apple host install-guard` installs the agent `dev.applekit.hostguard`, and `apple host uninstall-guard` removes it. launchd starts both at login and restarts them if they exit. The one-shot fallback loads a temporary job named `dev.applekit.oneshot.<tag>` and removes it when the command ends. |

The host guard acts on your whole account, not only on work apple-kit started.
When the Mac stays overloaded it pauses your build processes, then shuts down
all your simulators, then kills the paused builds. It also kills simulator
processes left behind when no simulator is running.
[`docs/HOST.md`](docs/HOST.md) covers the host limits.

These commands only read, apart from writing their own receipt:

- `apple toolchain doctor`, `apple host status` and `apple device list`
- `apple signing verify`, `signing bundles list`, `signing bundles get`,
  `signing certs list`, `signing devices list` and `signing profiles list`
- `apple signing devices sync` without `--apply`, which is a dry run
- `apple sim ui`, `apple mac tree` and `apple mac wait`

## What leaves the machine

apple-kit has no analytics and reports nothing to its authors. Data leaves in
these ways.

### Over SSH to the Mac

Forwarding sends the command line, including every argument, to the Mac.
Environment variables are not sent. Source files are not copied, with one
exception: `apple toolchain typecheck` uploads the files you name, up to 5 MB
in total. With `--app` and `--dirty` it also uploads modified and untracked
`.swift`, `Package.swift` and `project.yml` files under `apps/` and `clients/`.
The upload is unpacked in a temporary directory on the Mac, and that directory
is removed when the command ends.

With `--app`, the uploaded files are also copied into a detached Git worktree
at `~/Library/Caches/apple-kit/tc-worktree/<slug>` on the Mac. The worktree is
not removed when the command ends, and it appears in `git worktree list` in
the Mac checkout. The next run resets it, so an uploaded file stays on the Mac
until then.

`--pull DIR` copies files back from the Mac into `DIR`, which is created if it
does not exist. Only receipt artefacts and stage logs under
`/Users/<account>/Library/Logs/apple-kit/` or
`/Users/<account>/Library/Caches/apple-kit/` are candidates. The account does
not have to be the one you logged in as. A candidate must also use only safe
path characters, contain no `..`, and be a regular file, not a symlink, whose
real path is inside those roots. Paths outside the roots are skipped without a
message. apple-kit prints a warning when a path inside the roots fails the
file check, or when the copy itself fails.

### To App Store Connect

The `apple signing` commands send requests to
`https://api.appstoreconnect.apple.com`. `apple signing setup` makes one
authenticated test request. A new token with a 20-minute lifetime is minted
for each request. It is sent only to the App Store Connect origin over HTTPS,
as an unredirected header, so a redirect never receives it. Pagination links
that leave that origin are refused.

### To a model provider

`apple agent run` calls the model harness, which is the Codex or Claude
command-line tool, on the machine where the command runs. At each step it
passes the goal, the screen size, up to 6000 bytes of the simulator's
accessibility tree, the last five actions and their results, and a screenshot.
The harness sends that to its provider under its own configuration. The
default `--harness auto` tries Codex first and falls back to Claude, so two
providers can receive the data.

The harness is not isolated. apple-kit starts it in that run's evidence
directory with read access, so it can read every file there, including
earlier screenshots and model replies, not only the ones apple-kit attaches.
apple-kit removes `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`,
`OPENAI_API_KEY` and `CODEX_API_KEY` from the harness environment. The harness
inherits every other variable and runs as your user.

Name one harness you have approved, use a simulator that holds synthetic data,
and keep account screens out of view. For a UI check without a model, use
`apple scenario run`.

### Downloads by other tools

A build can fetch Swift packages. The [Swift gate](docs/SWIFT-GATE.md) is the
set of checks `apple swift` runs on a Swift package. It builds and tests in
the `swift:6.0` Docker image when `swift` is not on the `PATH`, and Docker may
pull that image.

### Sessions for unreachable devices

`apple device deploy`, `launch`, `logs` and `crashlogs` look for a tool named
`roamrun` when the device cannot be reached. If the tool is installed and has
that device saved, apple-kit runs `roamrun up` for it and leaves the session
running after the command exits.

If `roamrun up` reports a conflicting or stuck session, apple-kit recovers in
three steps. It pings the device with the `tailscale` command-line tool, if
that is installed, and runs `tailscale debug break-derp-conns` when the ping
fails. It sends SIGTERM to the `roamrun` process named in the report or in
that device's `roamrun` log. It then runs `roamrun down` and `roamrun up` for
the device. **On a shared Mac this can stop a session that someone else
started.** Pass `--no-bridge` to prevent all of this.

## What it stores and where

Everything below is on the machine where the command runs. With SSH forwarding
that is the Mac.

| Path | Contents |
| --- | --- |
| `~/Library/Logs/apple-kit/<time>-<command>/` | The evidence directory for one run, created with mode `0700`. It holds `receipt.json` plus logs, screenshots and UI trees. For `agent run` it also holds each prompt and model reply. |
| `~/Library/Logs/apple-kit/broker.log`, `hostguard.log` | Output of the two launchd agents. |
| `~/Library/Caches/apple-kit/` | Working files such as the broker socket, lock files, derived data, app backups, one-shot request files, the `toolchain typecheck` worktree (`tc-worktree/`) and the host guard's state file (`hostguard.json`). |
| `~/Library/Application Support/apple-kit/` | Copies of the broker and host guard programs that launchd runs. |
| `~/Library/LaunchAgents/dev.applekit.*.plist` | The launchd job definitions. |
| `~/.appstoreconnect/private_keys/AuthKey_<KEY_ID>.p8` | The App Store Connect private key that `signing setup` copies. |
| Xcode's provisioning directories | Profiles named `<UUID>.mobileprovision`, in `~/Library/Developer/Xcode/UserData/Provisioning Profiles` and `~/Library/MobileDevice/Provisioning Profiles`. |

Some of these files hold secrets or private text:

- Signing key: `signing setup` opens the key file without following a
  symlink and creates it with mode `0600`. It tightens an existing file to the
  same mode. The key ID must be 8 to 12 uppercase letters and digits, so the
  value cannot choose another path. A profile whose UUID does not parse is
  rejected before anything is written.
- `apple exec` output and environment: a receipt records the names of
  `--env` variables, never their values. The one-shot fallback is the
  exception on disk. It writes the whole request, including `--env` values, to
  owner-only files in `~/Library/Caches/apple-kit/oneshot` and deletes them
  when the job ends. Without `--log` or `--tail`, the receipt keeps up to the
  last 20,000 characters of each output stream. A relative `--log PATH`
  lands in the evidence directory. An absolute path is used as given.
- Device logs: `apple device logs` copies the whole of `Documents/app.log`
  from the app into the evidence directory. `--log-name` selects another plain
  `.log` filename. The receipt includes the last 20 lines, and `--tail 0`
  leaves them out. `--include-capture` also copies
  `Documents/last_capture.jpg`. `apple device crashlogs` copies the newest
  crash reports.

Files copied with `--pull`, and files written to a path you chose, take the
permissions of that destination.

Inspect and redact evidence before you share it. When the `tailscale` tool is
installed, a `toolchain doctor` receipt lists the names of the Mac, iPhone and
iPad peers it reports, and those are often personal device names. Prefer a
minimal synthetic project to a receipt from a real app.
[Preserve evidence](skills/apple-dev/references/receipts.md#preserve-evidence)
explains what to keep.

## Check these before you use a shared Mac

apple-kit assumes one person owns the account it runs in. On a Mac that other
people or other tools share, check the following first.

1. **Use an account of your own.** Anyone who can act as that account can use
   the broker socket, read the evidence directories and use the signing key.
2. Check which launchd agents are loaded. Run `apple exec --status` and
   `apple host status`. Each prints a receipt that says whether the broker or
   the host guard is running.
3. Install the host guard only if the account's builds and simulators are all
   yours. It pauses and kills build processes by name.
4. Select simulators by UDID, not by role. A simulator that holds no apple-kit
   lock may still be in use by a person or another tool, and `apple sim boot`
   can shut it down. Run `apple toolchain setup` only when you intend to
   change the Kit simulators. It blocks when two simulators share a Kit name.
5. Preview signing changes. Run `apple signing devices sync` without `--apply`
   first. Automatic signing is the default for builds, and it can register
   devices in a team that other people share.
6. Pass `--no-bridge` to the `apple device` commands unless you accept that
   they can start a `roamrun` session, leave it running and stop a
   conflicting one.
7. Keep secrets off the command line. Arguments are sent to the Mac over
   SSH, and receipts keep command output.
