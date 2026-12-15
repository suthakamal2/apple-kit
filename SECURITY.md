# Security model

This document describes what `apple-kit` trusts, what it does not protect you from, and how to
report a vulnerability. It is deliberately plain: most of the tool's risk comes from a few
powerful local features, not from a hidden attack surface.

## The GUI broker is a same-user execution bridge

`apple exec` can route a command into the logged-in GUI session through a small broker process
(a per-user LaunchAgent listening on a unix socket inside a `0700` directory, with the socket
itself at `0600`).

That broker does **not** sandbox anything. Any process running as the same user that can connect
to the socket can already run commands as that user; the broker only moves those commands into
the GUI session so GUI-only tooling works. Treat socket access as equivalent to shell access for
that account. Do not widen the socket or directory permissions, and do not proxy the socket to
other users or machines.

Command arguments are passed as an argv list, never through a local shell, and a request must
name an existing absolute working directory (or explicitly accept the broker's own directory)
before anything runs.

## Explicit destinations are the caller's choice

Flags such as `--log PATH` and `--pull DIR`, and other destinations you name on the command
line, are honoured exactly as given. They are a deliberate instruction from the caller, not a
vulnerability: a path you choose can be anywhere your account can write. Relative `--log` paths
are resolved inside the receipt's evidence directory; the forwarder's `--pull` destination is
created if missing.

Pulled artefacts are filtered: only receipt artefacts and stage log paths under the tool's
`~/Library/Logs/apple-kit` and `~/Library/Caches/apple-kit` roots are candidates, and before each
copy the remote host must confirm the path is a regular file (not a symlink) whose real path is
still inside those roots. Anything else is skipped with a warning.

## Key and profile storage

`apple signing setup` copies your App Store Connect `.p8` key to
`~/.appstoreconnect/private_keys/AuthKey_<KEY_ID>.p8`, the location Apple's own tooling expects.
The file is created with mode `0600` at open time (and an existing file is tightened to `0600`),
so it is never world-readable. The key id must be 8-12 uppercase letters and digits, so a value
from the command line cannot choose an unexpected path.

Provisioning profiles are written to Xcode's provisioning directories
(`~/Library/Developer/Xcode/UserData/Provisioning Profiles` and the legacy
`~/Library/MobileDevice/Provisioning Profiles`) because Xcode reads them from there. The file name
is derived from the profile UUID after validating and canonicalising it; a profile whose UUID does
not parse is rejected before anything is written.

Bearer tokens are minted per call window and attached as unredirected headers, so they are not
replayed to a redirect target, and pagination links are only followed when they point at the App
Store Connect origin over HTTPS.

## Accessibility automation (`mac_ax`)

`mac_ax` reads and drives the accessibility tree of the app you target: it can enumerate on-screen
elements, post clicks and keystrokes, and read element titles, labels and values. Its output can
therefore contain text that is on screen, including anything sensitive displayed by that app.

Scenario files passed to it are trusted like code: a scenario decides which app to drive and what
to type or click. Only run scenarios you would run as a script. Request validation keeps process
names away from option injection, binds any caller-supplied pid to the named process, refuses to
post input when screen-lock state cannot be read, re-checks window ownership immediately before a
click, and caps typed text (4096 characters) and tree size (5000 nodes).

## Network and telemetry

There is no telemetry and no analytics. Network calls go to App Store Connect (signing and
provisioning) and to hosts you configure (for example the Mac you forward to, or a build farm you
set up yourself). Credentials stay on your machine: the Keychain, the environment, or the key
file described above.

## Reporting a vulnerability

Please open a private GitHub security advisory on the repository rather than a public issue.
Include the affected verb or module, the version, reproduction steps, and what you expected to
happen. If the advisory form is unavailable, contact the maintainers through the repository's
listed contact channel and ask for a private route before sharing details.
