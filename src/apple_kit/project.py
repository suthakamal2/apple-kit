"""``apple.toml`` — schema v1 (tomllib only), plus App Store Connect keychain/env credential helpers."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
KEYCHAIN_SERVICE = "dev.applekit.asc"
KEYCHAIN_BIN = "/usr/bin/security"
KEYCHAIN_TIMEOUT_S = 15

PROJECT_FILE = "apple.toml"
PROJECT_ENV = "APPLE_KIT_PROJECT"

PLATFORMS = ("iOS", "watchOS", "macOS", "tvOS", "visionOS")
SIGNING_MODES = ("asc-auto", "manual")
BUILD_MODES = ("xcodegen", "queue", "xcodebuild")
QOS_VALUES = ("utility", "user-initiated", "background")

_SLUG_RE = re.compile(r"^[a-z][a-z0-9-]*$")
_TEAM_RE = re.compile(r"^[A-Z0-9]{10}$")
_BUNDLE_RE = re.compile(r"^[A-Za-z0-9.-]+$")

_TOP_KEYS = {"schema", "team", "defaults", "hostguard", "remote", "apps"}
_TEAM_KEYS = {"id"}
_DEFAULTS_KEYS = {"device", "simulator", "configuration", "timeout_s"}
_HOSTGUARD_KEYS = {"max_builds", "max_sims", "qos", "disk_min_gb"}
_REMOTE_KEYS = {"host", "user", "path", "port", "identity"}
_APP_KEYS = {
    "bundle", "dir", "project", "scheme", "process", "product", "signing", "platforms",
    "watch", "build", "model", "ota_target", "watch_app", "signing_audit",
}
_WATCH_APP_KEYS = {"scheme", "product", "bundle"}
_SIGNING_AUDIT_KEYS = {"expected_team", "require_entitlements", "forbid_entitlements", "profile_max_age_days"}


class ProjectError(Exception):
    """``apple.toml`` is missing, malformed or fails schema validation."""


@dataclass(frozen=True)
class WatchApp:
    scheme: str
    product: str
    bundle: str


@dataclass(frozen=True)
class SigningAudit:
    expected_team: str
    require_entitlements: tuple[str, ...] = ()
    forbid_entitlements: tuple[str, ...] = ()
    profile_max_age_days: int = 365


@dataclass(frozen=True)
class App:
    slug: str
    bundle: str
    dir: str
    project: str
    scheme: str
    process: str
    product: str
    signing: str
    platforms: tuple[str, ...]
    watch: tuple[str, ...]
    build: str
    model: str | None
    ota_target: str | None
    watch_app: WatchApp | None
    signing_audit: SigningAudit | None


@dataclass(frozen=True)
class Project:
    path: Path
    root: Path
    team_id: str
    defaults: dict = field(default_factory=dict)
    hostguard: dict = field(default_factory=dict)
    remote: dict = field(default_factory=dict)
    apps: dict[str, App] = field(default_factory=dict)


# --- discovery ---------------------------------------------------------------


def find_project_file(start: Path | None = None) -> Path | None:
    """The project file: ``$APPLE_KIT_PROJECT`` if it names an existing file, else the nearest
    ``apple.toml`` at or above ``start`` (default cwd), else the single ``apps/*/apple.toml`` below it."""
    env = os.environ.get(PROJECT_ENV)
    if env:
        cand = Path(env).expanduser()
        if cand.is_file():
            return cand
    here = Path(start) if start is not None else Path.cwd()
    here = here.expanduser().absolute()
    if here.is_file():
        here = here.parent
    for base in (here, *here.parents):
        cand = base / PROJECT_FILE
        if cand.is_file():
            return cand
    # `apple init` scaffolds apps/<name>/apple.toml; from the scaffold root, one such app is unambiguous.
    scaffolded = sorted(here.glob(f"apps/*/{PROJECT_FILE}"))
    if len(scaffolded) == 1:
        return scaffolded[0]
    return None


def load_project(path: Path | None = None) -> Project:
    """Parse ``path`` (or the discovered file). Raises ProjectError when none is found."""
    if path is None:
        found = find_project_file()
        if found is None:
            several = sorted(Path.cwd().glob(f"apps/*/{PROJECT_FILE}"))
            if len(several) > 1:
                names = ", ".join(str(c.relative_to(Path.cwd())) for c in several)
                raise ProjectError(
                    f"several {PROJECT_FILE} files below {Path.cwd()} ({names}); cd into one app or set {PROJECT_ENV}"
                )
            raise ProjectError(
                f"no {PROJECT_FILE} found (searched upward from {Path.cwd()} and its apps/*/; set {PROJECT_ENV} to a file path)"
            )
        path = found
    path = Path(path).expanduser()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise ProjectError(f"cannot read {path}: {e}") from e
    return parse_project(text, path)


# --- validation helpers ------------------------------------------------------


def _where(table: str) -> str:
    return f"[{table}]"


def _check_keys(table: str, data: dict, allowed: set[str]) -> None:
    if not isinstance(data, dict):
        raise ProjectError(f"{_where(table)} must be a table, got {type(data).__name__}")
    for key in data:
        if key not in allowed:
            raise ProjectError(f"unknown key {key!r} in {_where(table)}")


def _table(data: dict, key: str, where: str) -> dict:
    if key not in data:
        return {}
    val = data[key]
    if not isinstance(val, dict):
        raise ProjectError(f"{where} must be a table, got {type(val).__name__}")
    return val


def _str(obj: dict, key: str, where: str, *, required: bool, default: str | None = None) -> str:
    if key not in obj:
        if required:
            raise ProjectError(f"missing required field {key!r} in {_where(where)}")
        assert default is not None
        return default
    val = obj[key]
    if not isinstance(val, str):
        raise ProjectError(f"field {key!r} in {_where(where)} must be a string, got {type(val).__name__}")
    return val


def _opt_str(obj: dict, key: str, where: str, *, default: str | None = None) -> str | None:
    if key not in obj:
        return default
    val = obj[key]
    if not isinstance(val, str):
        raise ProjectError(f"field {key!r} in {_where(where)} must be a string, got {type(val).__name__}")
    return val


def _int(obj: dict, key: str, where: str) -> int:
    val = obj[key]
    if isinstance(val, bool) or not isinstance(val, int):
        raise ProjectError(f"field {key!r} in {_where(where)} must be an integer, got {type(val).__name__}")
    return val


def _str_list(obj: dict, key: str, where: str) -> tuple[str, ...]:
    val = obj[key]
    if not isinstance(val, list) or not all(isinstance(v, str) for v in val):
        raise ProjectError(f"field {key!r} in {_where(where)} must be a list of strings")
    return tuple(val)


def _team_id(value: Any, where: str) -> str:
    if not isinstance(value, str) or not _TEAM_RE.match(value):
        raise ProjectError(f"field 'id' in {_where(where)} must be 10 characters [A-Z0-9], got {value!r}")
    return value


def _timeout_s(obj: dict, where: str) -> None:
    val = _int(obj, "timeout_s", where)
    if val <= 0:
        raise ProjectError(f"field 'timeout_s' in {_where(where)} must be > 0, got {val}")


def _parse_defaults(raw: dict) -> dict:
    where = "defaults"
    _check_keys(where, raw, _DEFAULTS_KEYS)
    out: dict[str, Any] = {}
    for key in ("device", "simulator", "configuration"):
        if key in raw:
            out[key] = _str(raw, key, where, required=True)
    if "timeout_s" in raw:
        _timeout_s(raw, where)
        out["timeout_s"] = raw["timeout_s"]
    return out


def _parse_hostguard(raw: dict) -> dict:
    where = "hostguard"
    _check_keys(where, raw, _HOSTGUARD_KEYS)
    out: dict[str, Any] = {}
    if "max_builds" in raw:
        val = _int(raw, "max_builds", where)
        if val < 1:
            raise ProjectError(f"field 'max_builds' in {_where(where)} must be >= 1, got {val}")
        out["max_builds"] = val
    if "max_sims" in raw:
        val = _int(raw, "max_sims", where)
        if val < 0:
            raise ProjectError(f"field 'max_sims' in {_where(where)} must be >= 0, got {val}")
        out["max_sims"] = val
    if "qos" in raw:
        val = _str(raw, "qos", where, required=True)
        if val not in QOS_VALUES:
            raise ProjectError(f"field 'qos' in {_where(where)} must be one of {', '.join(QOS_VALUES)}, got {val!r}")
        out["qos"] = val
    if "disk_min_gb" in raw:
        val = raw["disk_min_gb"]
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ProjectError(f"field 'disk_min_gb' in {_where(where)} must be a number, got {type(val).__name__}")
        if val < 0:
            raise ProjectError(f"field 'disk_min_gb' in {_where(where)} must be >= 0, got {val}")
        out["disk_min_gb"] = val
    return out


def _parse_remote(raw: dict) -> dict:
    where = "remote"
    _check_keys(where, raw, _REMOTE_KEYS)
    out: dict[str, Any] = {}
    for key in ("host", "user", "path", "identity"):
        if key in raw:
            out[key] = _str(raw, key, where, required=True)
    if "port" in raw:
        val = _int(raw, "port", where)
        if not 1 <= val <= 65535:
            raise ProjectError(f"field 'port' in {_where(where)} must be 1..65535, got {val}")
        out["port"] = val
    return out


def _check_relative_dir(value: str, where: str) -> str:
    if value.startswith("/"):
        raise ProjectError(f"field 'dir' in {_where(where)} must be a relative path, got {value!r}")
    if ".." in Path(value).parts:
        raise ProjectError(f"field 'dir' in {_where(where)} must not contain '..', got {value!r}")
    return value


def _parse_watch_app(raw: dict, where_full: str) -> WatchApp:
    _check_keys(where_full, raw, _WATCH_APP_KEYS)
    return WatchApp(
        scheme=_str(raw, "scheme", where_full, required=True),
        product=_str(raw, "product", where_full, required=True),
        bundle=_str(raw, "bundle", where_full, required=True),
    )


def _parse_signing_audit(raw: dict, where_full: str, team_id: str) -> SigningAudit:
    _check_keys(where_full, raw, _SIGNING_AUDIT_KEYS)
    expected = _team_id(raw.get("expected_team", team_id), where_full)
    require = _str_list(raw, "require_entitlements", where_full) if "require_entitlements" in raw else ()
    forbid = _str_list(raw, "forbid_entitlements", where_full) if "forbid_entitlements" in raw else ()
    max_age = 365
    if "profile_max_age_days" in raw:
        max_age = _int(raw, "profile_max_age_days", where_full)
        if max_age <= 0:
            raise ProjectError(f"field 'profile_max_age_days' in {_where(where_full)} must be > 0, got {max_age}")
    return SigningAudit(
        expected_team=expected,
        require_entitlements=require,
        forbid_entitlements=forbid,
        profile_max_age_days=max_age,
    )


def _parse_app(slug: str, raw: dict, team_id: str) -> App:
    where = f"apps.{slug}"
    if not isinstance(raw, dict):
        raise ProjectError(f"{_where(where)} must be a table, got {type(raw).__name__}")
    _check_keys(where, raw, _APP_KEYS)

    bundle = _str(raw, "bundle", where, required=True)
    if not _BUNDLE_RE.match(bundle) or "." not in bundle:
        raise ProjectError(f"field 'bundle' in {_where(where)} must be reverse-DNS (e.g. com.example.app), got {bundle!r}")

    dir_ = _check_relative_dir(_str(raw, "dir", where, required=True), where)
    project = _str(raw, "project", where, required=True)
    scheme = _str(raw, "scheme", where, required=True)
    process = _str(raw, "process", where, required=False, default=scheme)
    product = _str(raw, "product", where, required=False, default=scheme)

    signing = _str(raw, "signing", where, required=False, default="asc-auto")
    if signing not in SIGNING_MODES:
        raise ProjectError(
            f"field 'signing' in {_where(where)} must be one of {', '.join(SIGNING_MODES)}, got {signing!r}"
        )

    platforms: tuple[str, ...] = ("iOS",)
    if "platforms" in raw:
        platforms = _str_list(raw, "platforms", where)
        if not platforms:
            raise ProjectError(f"field 'platforms' in {_where(where)} must not be empty")
        for p in platforms:
            if p not in PLATFORMS:
                raise ProjectError(
                    f"field 'platforms' in {_where(where)} has unknown platform {p!r} (allowed: {', '.join(PLATFORMS)})"
                )

    watch = _str_list(raw, "watch", where) if "watch" in raw else ()

    build = _str(raw, "build", where, required=False, default="xcodebuild")
    if build not in BUILD_MODES:
        raise ProjectError(
            f"field 'build' in {_where(where)} must be one of {', '.join(BUILD_MODES)}, got {build!r}"
        )

    model = _opt_str(raw, "model", where)
    ota_target = _opt_str(raw, "ota_target", where)

    watch_app = _parse_watch_app(raw["watch_app"], f"{where}.watch_app") if "watch_app" in raw else None
    signing_audit = (
        _parse_signing_audit(raw["signing_audit"], f"{where}.signing_audit", team_id)
        if "signing_audit" in raw
        else None
    )

    return App(
        slug=slug,
        bundle=bundle,
        dir=dir_,
        project=project,
        scheme=scheme,
        process=process,
        product=product,
        signing=signing,
        platforms=platforms,
        watch=watch,
        build=build,
        model=model,
        ota_target=ota_target,
        watch_app=watch_app,
        signing_audit=signing_audit,
    )


# --- parsing -----------------------------------------------------------------


def parse_project(text: str, path: Path | None = None) -> Project:
    """Parse ``apple.toml`` text. Pure; raises ProjectError on any schema violation."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ProjectError(f"invalid TOML: {e}") from e

    for key in data:
        if key not in _TOP_KEYS:
            raise ProjectError(f"unknown key {key!r} at top level")

    schema = data.get("schema", None)
    if schema is None:
        raise ProjectError(f"missing top-level 'schema' (expected schema = {SCHEMA_VERSION})")
    if isinstance(schema, bool) or not isinstance(schema, int) or schema != SCHEMA_VERSION:
        raise ProjectError(f"unsupported schema {schema!r} (expected schema = {SCHEMA_VERSION})")

    team_raw = _table(data, "team", "team")
    _check_keys("team", team_raw, _TEAM_KEYS)
    if "id" not in team_raw:
        raise ProjectError(f"missing required field 'id' in {_where('team')}")
    team_id = _team_id(team_raw["id"], "team")

    defaults = _parse_defaults(_table(data, "defaults", "defaults"))
    hostguard = _parse_hostguard(_table(data, "hostguard", "hostguard"))
    remote = _parse_remote(_table(data, "remote", "remote"))

    apps_raw = _table(data, "apps", "apps")
    apps: dict[str, App] = {}
    for slug, raw in apps_raw.items():
        if not _SLUG_RE.match(slug):
            raise ProjectError(f"app slug {slug!r} in {_where('apps')} must match ^[a-z][a-z0-9-]*$")
        apps[slug] = _parse_app(slug, raw, team_id)

    toml_path = Path(path) if path is not None else Path(PROJECT_FILE)
    return Project(
        path=toml_path,
        root=toml_path.parent,
        team_id=team_id,
        defaults=defaults,
        hostguard=hostguard,
        remote=remote,
        apps=apps,
    )


def app(project: Project, slug: str) -> App:
    """Look up an app by slug. Also accepts the slug with dashes removed (``my-app`` → ``myapp``)."""
    if slug in project.apps:
        return project.apps[slug]
    compact = slug.replace("-", "")
    if compact in project.apps:
        return project.apps[compact]
    known = ", ".join(project.apps) or "(none)"
    raise ProjectError(f"unknown app {slug!r}; known: {known}")


# --- App Store Connect credentials -------------------------------------------


def _run_security(account: str, runner=None):
    cmd = [KEYCHAIN_BIN, "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", account, "-w"]
    run = runner if runner is not None else subprocess.run
    return run(cmd, capture_output=True, text=True, timeout=KEYCHAIN_TIMEOUT_S)


def keychain_read(account: str, *, runner=None) -> str | None:
    """Read a generic password ``account`` from the ``dev.applekit.asc`` keychain item, or None."""
    if runner is None and sys.platform != "darwin":
        return None
    try:
        r = _run_security(account, runner=runner)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    out = (r.stdout or "").strip()
    return out or None


def _keychain_then_env(account: str, env_name: str, runner=None) -> str | None:
    val = keychain_read(account, runner=runner)
    if val:
        return val
    return os.environ.get(env_name) or None


def asc_issuer(*, runner=None) -> str | None:
    """ASC issuer id: keychain account ``ASC_ISSUER_ID`` first, then env ``ASC_ISSUER_ID``. Never log it."""
    return _keychain_then_env("ASC_ISSUER_ID", "ASC_ISSUER_ID", runner=runner)


def asc_key_id(*, runner=None) -> str | None:
    """ASC key id: keychain account ``ASC_KEY_ID`` first, then env ``ASC_KEY_ID``."""
    return _keychain_then_env("ASC_KEY_ID", "ASC_KEY_ID", runner=runner)


def asc_key_path(key_id: str | None) -> Path | None:
    """``$ASC_PRIVATE_KEY_PATH`` if set, else ``~/.appstoreconnect/private_keys/AuthKey_<key_id>.p8``."""
    env = os.environ.get("ASC_PRIVATE_KEY_PATH")
    if env:
        return Path(env).expanduser()
    if key_id:
        return Path("~/.appstoreconnect/private_keys").expanduser() / f"AuthKey_{key_id}.p8"
    return None


def asc_credentials(project: Project, *, runner=None) -> dict | None:
    """``{key_id, issuer, key_path, team}`` for ASC-key automatic signing, or None if incomplete."""
    issuer = asc_issuer(runner=runner)
    key_id = asc_key_id(runner=runner)
    if not issuer or not key_id:
        return None
    key_path = asc_key_path(key_id)
    if key_path is None or not key_path.exists():
        return None
    return {"key_id": key_id, "issuer": issuer, "key_path": str(key_path), "team": project.team_id}


def signing_args(signing: str, creds: dict | None) -> list[str]:
    """xcodebuild arguments for the ``signing`` mode. Manual = the project's pinned settings."""
    if signing == "manual":
        return []
    if signing != "asc-auto":
        raise ValueError(f"unknown signing mode {signing!r}")
    if not creds:
        raise ValueError("asc-auto signing needs ASC credentials")
    return [
        "-allowProvisioningUpdates", "-allowProvisioningDeviceRegistration",
        "-authenticationKeyID", creds["key_id"], "-authenticationKeyIssuerID", creds["issuer"],
        "-authenticationKeyPath", creds["key_path"],
        "CODE_SIGN_STYLE=Automatic", f"DEVELOPMENT_TEAM={creds['team']}", "PROVISIONING_PROFILE_SPECIFIER=",
        "CODE_SIGN_IDENTITY=Apple Development",
    ]


def redact(cmd: list[str], creds: dict | None) -> list[str]:
    secret = (creds or {}).get("issuer")
    return ["<redacted>" if secret and c == secret else c for c in cmd]
