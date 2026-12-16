# Describe your apps in `apple.toml`

This page is for anyone who points apple-kit at an app repository. It lists
what `apple.toml`, the project file, must contain, how apple-kit finds it and
what each key does.

[`apple.toml.example`](../apple.toml.example) shows every key in one file.
The parser is [`project.py`](../src/apple_kit/project.py). Terms such as
slug and Core package are defined in the [glossary](README.md#glossary).

## What apple-kit expects of your repository

apple-kit needs one `apple.toml`. The directory that holds the file is the
project root. Everything else is named by keys in the file.

Each app has its own table. The table name is the slug, `demo` in
`[apps.demo]`, and you pass it to commands as `--app demo`. The table names
four things.

- `dir`, a directory relative to the project root.
- `project`, an Xcode project relative to `dir`.
- `scheme`, a scheme in that project.
- `bundle`, the bundle identifier of the app.

The parser checks the shape of the values. It does not check that the
directory, the Xcode project or the scheme exist. A command that needs them
finds out when it runs. `apple sim build-run` is blocked with
`app directory unavailable` when `dir` is missing.

Commands that build with Xcode run from `dir`. If `dir` contains a
`project.yml`, `apple sim build-run`, `apple device deploy` and the Mac build
commands run `xcodegen generate` there first. Otherwise they use the Xcode
project already in the directory. The `apple toolchain` commands that take
`--app` skip the XcodeGen step when `project.yml` and the file tree are
unchanged, or when you pass `--no-xcodegen`.

The [Swift gate](SWIFT-GATE.md) does not read `apple.toml`. It works on Swift
packages, and by default it looks for them under `apps/` in the working
directory. Keep each Core package at `apps/<slug>/Core` and the gate finds it
without arguments.

## The smallest file that works

This is the file that `apple init demo` writes to `apps/demo/apple.toml`,
without its comments.

```toml
schema = 1

[team]
id = "ABCDE12345"

[apps.demo]
bundle = "com.example.demo"
dir = "Core"
project = "Demo.xcodeproj"
scheme = "Demo"
```

`schema`, `[team].id` and the four keys of each app are required. The `[apps]`
table itself is optional, so a file with only `schema` and `[team]` parses.
Write `schema` before the first table header. TOML reads a key written after
a header as part of that table.

The starter file is a placeholder until an Xcode project exists. Replace the
team ID and the bundle identifier with your own. When you add an app target,
set `dir` to its directory and check `project` and `scheme`. The
[`examples/tick`](../examples/tick) example does this. Its `prepare.sh` copies
an app into `apps/tick/App` and changes `dir = "Core"` to `dir = "App"`.

`apple init` never overwrites an existing `apple.toml`, even with `--force`.

To check that a file parses, run this from your repository with the Python
that has apple-kit installed.

```sh
python3 -c 'from apple_kit.project import load_project
p = load_project()
print(p.path, sorted(p.apps))'
```

You should see the path of the file and the list of slugs. A missing or
invalid file raises `ProjectError`. For a wrong key or value, the message
names the key and its table, such as `unknown key 'foo' in [apps.demo]`. This
check reads the file only. It does not look for Xcode, model files or
credentials.

## How apple-kit finds the file

apple-kit looks in this order and reads the first file it finds.

1. The path in the `APPLE_KIT_PROJECT` environment variable, if it names an
   existing file. A path that does not exist is ignored without a message.
2. The nearest `apple.toml` in the working directory or one of its parents.
3. A single `apps/*/apple.toml` below the working directory. This lets
   commands run from the directory where you ran `apple init`.

With several `apps/*/apple.toml` files and none above them, the command
stops. The message lists the files and tells you to change into one app
directory or set `APPLE_KIT_PROJECT`. With no file at all, the message says
where apple-kit searched.

Only one file is read. Files are not merged. If the file found is invalid,
the command stops there and does not try the next location.

`apple signing verify --project FILE` is the one exception. It reads exactly
that file, and a missing file blocks the audit.

The search runs on the machine that executes the command. With
[SSH forwarding](REMOTE.md#where-each-command-runs), that is the Mac. The
file in the Mac checkout and the environment on the Mac decide.

## Top-level keys

An unknown key in any table is an error. So is an unknown table. `true` and
`false` are not accepted where a number is expected.

| Key | Type, default and effect |
|---|---|
| `schema` | Integer, required. Must be `1`. |
| `[team].id` | String, required. Ten characters from `A-Z` and `0-9`. This is your Apple developer team ID. Builds with `asc-auto` signing pass it to Xcode as `DEVELOPMENT_TEAM`. It is also the default `expected_team` of the signing audit. |
| `[apps.<slug>]` | One table per app. The slug starts with a lowercase letter and continues with lowercase letters, digits or hyphens. |

Pass the slug to `--app` exactly as the table names it.

## Keys of `[apps.<slug>]`

| Key | Type, default and effect |
|---|---|
| `bundle` | String, required. Letters, digits, dots and hyphens, with at least one dot. The bundle identifier of the app. Simulator builds pass it to Xcode as `PRODUCT_BUNDLE_IDENTIFIER`. `apple mac build` fails when the built app carries a different identifier. |
| `dir` | String, required. A path relative to the project root. It must not start with `/` or contain `..`. Xcode commands run from this directory. |
| `project` | String, required. The Xcode project, relative to `dir`. Passed to `xcodebuild -project`. |
| `scheme` | String, required. Passed to `xcodebuild -scheme`. |
| `process` | String. Defaults to `scheme`. The name of the running process. |
| `product` | String. Defaults to `scheme`. The name of the built `.app` without the suffix. |
| `signing` | String, `"asc-auto"` or `"manual"`. Defaults to `"asc-auto"`. Read by `apple device deploy` only. See [Signing modes](#signing-modes). |
| `platforms` | Non-empty list of strings from `iOS`, `watchOS`, `macOS`, `tvOS` and `visionOS`. Defaults to `["iOS"]`. `apple device deploy` is blocked when the platform of the device is not listed. The Mac build commands are blocked when `iOS` is not listed. |
| `model` | String, optional. A path to a model asset, absolute or relative to the project root. `apple device deploy` and the Mac build commands are blocked with `model asset missing` when the path does not exist. Nothing downloads or creates the asset. |
| `watch` | List of strings. Defaults to `[]`. **No effect.** |
| `build` | String, one of `xcodegen`, `queue` and `xcodebuild`. Defaults to `"xcodebuild"`. **No effect.** Whether XcodeGen runs depends on `project.yml` in `dir`, not on this key. |
| `ota_target` | String, optional. **No effect** beyond one line of receipt text. Over-the-air deployment is not available in apple-kit. |

### `[apps.<slug>.watch_app]`

Add this table when the app has a watchOS companion. All three keys are
required strings.

| Key | Effect |
|---|---|
| `scheme` | The scheme that builds the watch app. |
| `product` | The name of the built watch app. Also used as its process name. |
| `bundle` | The bundle identifier of the watch app. |

Listing `"watchOS"` in `platforms` is not enough. Without this table, a
command that targets a watch is blocked with `no_watch_target`.

### `[apps.<slug>.signing_audit]`

`apple signing verify` needs this table. Without it the command is blocked
with `no signing_audit configured`. An empty table turns the audit on with the
defaults. The starter file from `apple init` does not include it.

| Key | Type, default and effect |
|---|---|
| `expected_team` | String in the same format as `[team].id`, which is the default. The team that the provisioning profile and its application identifier must carry. |
| `require_entitlements` | List of strings. Defaults to `[]`. Each key must be present in both the profile and the signed app. |
| `forbid_entitlements` | List of strings. Defaults to `[]`. Each key must be absent from both. |
| `profile_max_age_days` | Positive integer. Defaults to `365`. An older profile is reported as a warning and the audit still passes. An expired profile fails the audit. |

On the Mac, run the audit against a built app that contains
`embedded.mobileprovision`.

```sh
apple signing verify apps/demo/build/Demo.app --app-slug demo
```

The command exits 0 when no check fails. See
[exit codes](CONTRACT.md#exit-codes) for the other outcomes.

Pass `--app-slug`. Without it, the audit takes the name of the `.app`
directory, removes the suffix and looks for an app whose `bundle` equals it.
`Demo.app` does not match `com.example.demo`.

The audit checks that an entitlement key is present. It does not look at the
value, so a key set to `false` counts as present.

A profile may carry a wildcard application identifier such as
`ABCDE12345.com.example.*`. The audit treats the dot before the star as
literal. That profile accepts `com.example.demo` and rejects
`com.exampleother.demo` and `com.example`. Apple describes
[wildcard App IDs](https://developer.apple.com/library/archive/qa/qa1713/_index.html)
in a technical note.

The audit reads the profile inside the app and the output of `codesign`. It
changes nothing on the Mac or in the developer account, and it needs no
App Store Connect credentials.

## Signing modes

A signing mode decides which signing arguments apple-kit adds to a device or
Mac build. There are two. `asc-auto` is automatic signing with an App Store
Connect API key. `manual` leaves signing to the settings in your Xcode
project.

Two places choose the mode.

- `apple device deploy` reads the `signing` key of the app.
- `apple mac build` and `apple mac deploy` ignore that key. They take a
  `--signing` option, which defaults to `asc-auto`.

Simulator builds ignore the mode. They sign ad hoc with no provisioning
profile.

### `asc-auto`

- **Reads:** `[team].id`, the App Store Connect key ID and issuer ID, and the
  private key file. If an ID or the key file is missing, the build is blocked
  with `asc_credentials_missing`.
- **Can change on the Mac:** apple-kit itself writes only the build output.
  Signing assets are managed by `xcodebuild`, as the next line describes.
- **Can change in the developer account:** apple-kit makes no account call of
  its own during a build. It passes `-allowProvisioningUpdates` and
  `-allowProvisioningDeviceRegistration` to `xcodebuild`. According to
  `man xcodebuild`, the first lets `xcodebuild` create and update profiles,
  App IDs and certificates for automatically signed targets. The second lets
  it register the destination device.

**Treat an `asc-auto` build as one that can write to your developer
account.** apple-kit sets no limit on what `xcodebuild` does with those two
flags.

For this build only, apple-kit overrides four build settings. They are
`CODE_SIGN_STYLE=Automatic`, `DEVELOPMENT_TEAM` set to `[team].id`, an empty
`PROVISIONING_PROFILE_SPECIFIER` and `CODE_SIGN_IDENTITY=Apple Development`.
Your project files are not edited.

### `manual`

- **Reads:** nothing for signing. The credentials are not looked up.
- **Can change on the Mac:** apple-kit adds no signing arguments. The signing
  settings pinned in your Xcode project apply as they are.
- **Can change in the developer account:** apple-kit passes neither
  provisioning flag and makes no account call.

### Where the credentials come from

apple-kit resolves the key ID and the issuer ID one at a time. On macOS it
first reads the Keychain service `dev.applekit.asc`, accounts `ASC_KEY_ID`
and `ASC_ISSUER_ID`. If an entry is missing, or on another system, it reads
the environment variable of the same name.

The private key is the file named by `ASC_PRIVATE_KEY_PATH`. If that variable
is unset, the file is `~/.appstoreconnect/private_keys/AuthKey_<key_id>.p8`.

`apple signing setup` stores all three for you. It copies the key file to
that default path with owner-only permissions and writes the two IDs to the
Keychain.

### Commands that write to the developer account

These commands are separate from the two modes. They do not read `apple.toml`.

**`apple signing pipeline` creates a new provisioning profile for every
bundle identifier you pass, on every run.** It does not reuse an earlier one.

| Command | What it changes |
|---|---|
| `apple signing pipeline` | In the account, one new iOS development profile per bundle, named `Kit Auto <identifier> <timestamp>`. The profile includes every development certificate and every registered device. Capabilities are enabled only for names you pass to `--caps`. On the Mac, the profile is written to both Xcode profile directories under `~/Library`. |
| `apple signing profiles ensure` | Reuses the active development profile for the bundle that expires last. Creates one only when none exists. On the Mac, it writes that profile to the same two directories. |
| `apple signing devices sync` | Nothing. It lists connected devices that the account lacks. With `--apply` it registers every one of them. |

Prefer `apple signing profiles ensure` unless you need a fresh profile.

### Keep credentials out of shared output

Keep the private key outside the repository. A receipt records the build
command with the issuer ID replaced by `<redacted>`. The key ID, the path of
the key file and the output of the tools are not redacted. Read a receipt and
its logs before you share them. See [SECURITY.md](../SECURITY.md).

## Tables that are parsed and ignored

**The three tables below have no effect on any command.** The parser checks
their keys and values, and nothing reads the result.

| Table | Accepted keys |
|---|---|
| `[defaults]` | Strings `device`, `simulator` and `configuration`. Positive integer `timeout_s`. |
| `[hostguard]` | Integer `max_builds`, at least 1. Integer `max_sims`, at least 0. Number `disk_min_gb`, at least 0. String `qos`, one of `utility`, `user-initiated` and `background`. |
| `[remote]` | Strings `host`, `user`, `path` and `identity`. Integer `port` from 1 to 65535. |

Use these instead.

- Choose a device or simulator with the options of each command.
- Set host limits as [HOST.md](HOST.md) describes. The disk floor is the
  environment variable `KIT_APPLE_MIN_FREE_GIB`, not `disk_min_gb`. See
  [Disk floor](HOST.md#disk-floor).
- Set up SSH forwarding as [REMOTE.md](REMOTE.md) describes. A host written
  in `[remote]` does not forward anything.
