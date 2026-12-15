# `apple.toml` — the project descriptor (schema 1)

The groups that read project settings from an `apple.toml` file are `signing`, `toolchain`,
`sim`, `device`, `mac`, and `agent` (when `--app` names a slug rather than a bundle id);
`init` writes a starter `apple.toml` but does not read one, and `exec`, `swift`,
`scenario` and `host` do not use the file.
The authoritative parser is `src/apple_kit/project.py` (stdlib `tomllib`, schema version 1);
this document is the field-by-field reference. A fully annotated example lives in
[`apple.toml.example`](../apple.toml.example) — every value in it is fake.

## Discovery

1. If the environment variable `APPLE_KIT_PROJECT` is set to the path of an existing file,
   that file is the project file.
2. Otherwise the nearest `apple.toml` at or above the current working directory wins.
3. If neither is found: `no apple.toml found (searched upward from <cwd>; set
   APPLE_KIT_PROJECT to a file path)`.

## Top-level keys

Allowed keys: `schema`, `team`, `defaults`, `hostguard`, `remote`, `apps`. An unknown key
anywhere is an error (the message names the table).

### `[schema]` — the key itself

| key | type | default | rule |
|---|---|---|---|
| `schema` | integer | — (required) | must be exactly `1`; booleans are rejected |

Missing or wrong: `missing top-level 'schema' (expected schema = 1)` / `unsupported schema
… (expected schema = 1)`.

### `[team]`

| key | type | default | rule |
|---|---|---|---|
| `id` | string | — (required) | exactly 10 characters from `A-Z0-9` (an Apple Developer team id) |

### `[defaults]` — parsed but not yet consumed

All keys optional. The parser accepts and validates these keys, but no verb reads them yet
(no code outside `project.py` accesses `.defaults`); they are forward-compatible schema.

| key | type | default | rule |
|---|---|---|---|
| `device` | string | none | default physical device name |
| `simulator` | string | none | default simulator name |
| `configuration` | string | none | default build configuration (e.g. `Debug`) |
| `timeout_s` | integer | none | default command timeout in seconds; must be `> 0`; booleans are rejected |

### `[hostguard]` — parsed but not yet consumed

All keys optional. These are schema-compatible governor-style limits, but the host guard's
limits come from `governor.MIN_FREE_GIB` / `KIT_APPLE_MIN_FREE_GIB`, not from this table;
`disk_min_gb` in particular is a no-op. No verb reads `.hostguard` today.

| key | type | default | rule |
|---|---|---|---|
| `max_builds` | integer | none | concurrent builds allowed; `>= 1` |
| `max_sims` | integer | none | concurrent simulators allowed; `>= 0` |
| `qos` | string | none | one of `utility`, `user-initiated`, `background` |
| `disk_min_gb` | number (int or float) | none | free-disk floor in GiB; `>= 0`; booleans are rejected |

### `[remote]` — parsed but not yet consumed

All keys optional. The forwarding host is picked from the `KIT_APPLE_*` environment and the
forwarder flags (`--mac-host`, `--mac-repo`) — see [REMOTE.md](REMOTE.md) — never from this
table; no verb reads `.remote` today.

| key | type | default | rule |
|---|---|---|---|
| `host` | string | none | hostname
| `user` | string | none | SSH user |
| `path` | string | none | path on the remote host |
| `port` | integer | none | must be `1..65535` |
| `identity` | string | none | path to the identity file |

### `[apps]` and `[apps.<slug>]`

The `apps` table maps a slug to an app; it may be absent entirely. Each slug must match
`^[a-z][a-z0-9-]*$` (else the parse fails with `app slug … must match ^[a-z][a-z0-9-]*$`).

| key | type | default | rule |
|---|---|---|---|
| `bundle` | string | — (required) | reverse-DNS bundle identifier (characters `A-Za-z0-9.-` and it must contain a `.`), e.g. `com.example.demo` |
| `dir` | string | — (required) | app source directory **relative** to the project file: no leading `/`, no `..` component |
| `project` | string | — (required) | the Xcode project, e.g. `Demo.xcodeproj` |
| `scheme` | string | — (required) | the Xcode scheme to build/test, e.g. `Demo` |
| `process` | string | = `scheme` | the running process name (differs when the executable is named differently) |
| `product` | string | = `scheme` | the built product name |
| `signing` | string | `"asc-auto"` | one of `asc-auto`, `manual` |
| `platforms` | list of strings | `["iOS"]` | non-empty subset of `iOS`, `watchOS`, `macOS`, `tvOS`, `visionOS` |
| `watch` | list of strings | `[]` | rebuild watch paths — validated and stored, but no verb acts on them yet |
| `build` | string | `"xcodebuild"` | one of `xcodegen`, `queue`, `xcodebuild` — validated and stored, but no verb acts on it yet |
| `model` | string | none | optional path to a (gitignored) model |
| `ota_target` | string | none | optional OTA target name |

#### `[apps.<slug>.watch_app]` — the embedded watchOS companion

All three keys required: `scheme`, `product`, `bundle` (strings).

#### `[apps.<slug>.signing_audit]` — expected signing profile

| key | type | default | rule |
|---|---|---|---|
| `expected_team` | string | = `[team].id` | 10 characters `A-Z0-9` |
| `require_entitlements` | list of strings | `[]` | entitlements the build must carry |
| `forbid_entitlements` | list of strings | `[]` | entitlements the build must not carry |
| `profile_max_age_days` | integer | `365` | provisioning profile age limit; must be `> 0` |

The audit is what [`apple signing verify`](../README.md#quick-start) checks against a
built `.app`.

## Error style

Validation failures raise a `ProjectError` whose message names the offending table:

```text
unknown key 'x' in [apps.demo]
missing required field 'scheme' in [apps.demo]
field 'timeout_s' in [defaults] must be > 0, got 0
field 'qos' in [hostguard] must be one of utility, user-initiated, background, got 'realtime'
app slug 'Demo' in [apps] must match ^[a-z][a-z0-9-]*$
```

Malformed TOML is reported as `invalid TOML: …`. Parsing is pure: no filesystem, network
or tool access beyond reading the file.

## Automatic (`asc-auto`) signing credentials

`asc-auto` signing needs App Store Connect API credentials. Two accounts/keys are resolved
in this order, and the values are never logged:

1. **macOS Keychain**: generic password accounts `ASC_ISSUER_ID` and `ASC_KEY_ID` under the
   keychain service `dev.applekit.asc` (stored via `/usr/bin/security`; skipped on Linux).
2. **Environment**: the same-named variables `ASC_ISSUER_ID` and `ASC_KEY_ID`.

The private key path comes from the `ASC_PRIVATE_KEY_PATH` environment variable if set,
otherwise `~/.appstoreconnect/private_keys/AuthKey_<key_id>.p8`. If issuer, key id or key
file are missing, ASC credentials are considered incomplete and the verb reports it
(manually signed projects do not need any of this — set `signing = "manual"`).

When a command line containing the issuer id is echoed or logged, the issuer id is replaced
by `<redacted>`.
