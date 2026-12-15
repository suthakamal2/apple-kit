# Configure an app with `apple.toml`

Use [`apple.toml.example`](../apple.toml.example) for the full schema. For an existing
Xcode project at `apps/demo/Demo.xcodeproj`, start with these fields in a repository-root
`apple.toml`. Replace the example team ID, bundle identifier and project details.

```toml
schema = 1

[team]
id = "ABCDE12345"

[apps.demo]
bundle = "com.example.demo"
dir = "apps/demo"
project = "Demo.xcodeproj"
scheme = "Demo"
```

The table name supplies the app slug, here `demo`. Commands such as
`apple sim build-run --app demo` use it to select an app. The [Swift gate](SWIFT-GATE.md)
works directly with Swift packages and needs no project file.

For a new project, `KIT_APPLE_REMOTE=0 apple init demo` creates `apps/demo/Core/` and a
starter `apps/demo/apple.toml`. It preserves an existing descriptor even with `--force`.
The starter contains placeholders for a future Xcode project. When you add the app
under `apps/demo/App/`, set `dir = "App"` in that descriptor and update `project` and
`scheme` to match.

## Which file is used?

Discovery runs on the host executing the command. With [SSH forwarding](REMOTE.md),
that means the Mac's checkout and environment.

1. `apple signing verify --project FILE` uses that exact file. A missing file blocks the audit.
2. Otherwise, `APPLE_KIT_PROJECT` wins if it names an existing file. A missing path
   falls through to discovery.
3. The nearest `apple.toml` in the working directory or a parent wins.
4. As a last resort, a single `apps/*/apple.toml` under the working directory wins.
   With multiple matches, change into one app directory or set `APPLE_KIT_PROJECT`.

The parser reads one file. A root descriptor takes precedence over scaffolded files
when running from the root. A validation error stops the search.

To check discovery and schema locally with the Python interpreter that has
`apple_kit` installed, run the following from the app repository.

```sh
python3 -c 'from apple_kit.project import load_project
p = load_project()
print(p.path, sorted(p.apps))'
```

This reads the descriptor without checking Xcode, model files or credentials.

## Schema 1

[`project.py`](../src/apple_kit/project.py) accepts the top-level integer `schema = 1`
and the tables below. Write `schema` before the first table header. The only other
required field is `[team].id`, a string of ten uppercase letters or digits (`A-Z0-9`).
You can omit `[apps]` until a command needs an app. Unknown keys are errors.
Boolean values are invalid for numeric fields.

### `[apps.<slug>]`

Use one table per app. A slug starts with a lower-case ASCII letter and may contain
lower-case ASCII letters, digits and hyphens. Use the exact slug on the command line.

| Field | Default | Meaning |
|---|---|---|
| `bundle` | Required | Reverse-DNS identifier such as `com.example.demo`. The parser permits letters, digits, dots and hyphens and requires a dot. |
| `dir` | Required | App directory relative to the descriptor's directory. No leading `/` or `..` path component. |
| `project` | Required | Xcode project relative to `dir`, e.g. `Demo.xcodeproj`. |
| `scheme` | Required | Xcode scheme name. |
| `process` | `scheme` | Running process name. |
| `product` | `scheme` | Built product name without `.app`. |
| `signing` | `"asc-auto"` | Device build signing mode, `"asc-auto"` or `"manual"`. See [Signing modes](#signing-modes). |
| `platforms` | `["iOS"]` | Non-empty list drawn from `iOS`, `watchOS`, `macOS`, `tvOS`, `visionOS`. The list describes targets. Deployment support depends on the command. |
| `model` | Unset | Asset path. Device and Mac builds check that it exists. Relative paths start at the descriptor's directory. |
| `ota_target` | Unset | Label shown during OTA resolution. OTA deployment is unavailable in this build. |
| `watch` | `[]` | List of path strings. Reserved for rebuild tracking. |
| `build` | `"xcodebuild"` | Reserved selector accepting `"xcodegen"`, `"queue"` or `"xcodebuild"`. Device and Mac builds run XcodeGen when `project.yml` exists in `dir`. |

### `[apps.<slug>.watch_app]`

For a watchOS companion, supply all three strings, `scheme`, `product` and `bundle`.
Adding `"watchOS"` to `platforms` alone leaves device deployment without a watch target.

### `[apps.<slug>.signing_audit]`

`apple signing verify` requires this table. An empty table enables the defaults.
The starter from `apple init` omits it.

```toml
[apps.demo.signing_audit]
```

| Field | Default | Check |
|---|---|---|
| `expected_team` | `team.id` | Team ID in the profile and its application identifier. Same format as `team.id`. |
| `require_entitlements` | `[]` | List of keys that must appear in both the profile and the signed app. |
| `forbid_entitlements` | `[]` | List of keys that must be absent from both. |
| `profile_max_age_days` | `365` | Positive integer. An older profile triggers a warning. An expired profile fails the audit. |

On a Mac with a built app containing `embedded.mobileprovision`, run the audit from the
directory containing the descriptor.

```sh
apple signing verify apps/demo/build/Demo.app --app-slug demo --project apple.toml
```

Pass `--app-slug` for a product named `Demo.app`. Without it the verifier matches the
directory name minus `.app` against `bundle`. Only a directory named
`com.example.demo.app` would match this example automatically.
For a profile wildcard such as `com.example.*`, the verifier treats the dot
as literal. It accepts `com.example.demo` and rejects `com.exampleother.demo`
and `com.example`. See [Apple’s wildcard App ID examples](https://developer.apple.com/library/archive/qa/qa1713/_index.html).

The [verifier](../src/apple_kit/verify_signing.py) checks entitlement **key presence**.
A key whose value is `false` still counts as present. The audit reads the embedded
profile and `codesign` output locally and needs no App Store Connect credentials.

## Signing modes

`apple device deploy` reads the app's `signing` field. `apple mac build` and
`apple mac deploy` have a separate `--signing` option that defaults to `asc-auto`.
Choose `--signing manual` on those commands to keep the project's pinned settings.

Automatic signing allows Xcode to update provisioning and register devices. On the
build host, apple-kit resolves each App Store Connect identifier (`ASC_ISSUER_ID`
and `ASC_KEY_ID`) from the matching macOS Keychain account under service
`dev.applekit.asc`, then from the same-named environment variable. Other hosts
use the environment. `ASC_PRIVATE_KEY_PATH` overrides the default private key path
`~/.appstoreconnect/private_keys/AuthKey_<key_id>.p8`.

**Account writes.** `apple signing devices sync` previews missing devices. Adding
`--apply` registers every missing device in scope. `apple signing pipeline`
creates and installs a new profile for each requested bundle on every run.
It adds capabilities only when you supply `--caps`. If an older script relied
on the previous defaults, specify `--caps HEALTHKIT PUSH_NOTIFICATIONS`
only for bundles that actually need both. Use `signing profiles ensure`
to reuse an existing valid development profile when possible.

Keep private keys outside the repository. Build receipts redact the issuer ID from
the recorded argument list. Key IDs, file paths and tool output may still be visible.
Review receipts and logs before sharing them. See [SECURITY.md](../SECURITY.md).

## Reserved tables

The parser validates these optional fields. **They have no effect on commands.**
Use command flags for device and simulator selection, `KIT_APPLE_MIN_FREE_GIB` for
the governor's disk floor and [forwarder settings](REMOTE.md) for SSH.

| Table | Accepted fields |
|---|---|
| `[defaults]` | Strings `device`, `simulator`, `configuration`. Positive integer `timeout_s`. |
| `[hostguard]` | Integer `max_builds` ≥ 1, integer `max_sims` ≥ 0, number `disk_min_gb` ≥ 0. String `qos` must be `utility`, `user-initiated` or `background`. |
| `[remote]` | Strings `host`, `user`, `path`, `identity`. Integer `port` from 1 to 65535. |
