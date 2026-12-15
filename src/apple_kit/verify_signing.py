"""Audit a provisioning profile and a built ``.app`` against ``apple.toml`` ``signing_audit`` expectations."""

from __future__ import annotations

import plistlib
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from apple_kit import project as project_mod
from apple_kit.project import App, Project, SigningAudit, app
from apple_kit.receipt import BlockedError, Receipt

CODESIGN_TIMEOUT_S = 60
PROFILE_TIMEOUT_S = 60
EMBEDDED_PROFILE = "embedded.mobileprovision"
SECURITY_BIN = "/usr/bin" + "/security"  # macOS `security cms -D`, alongside the openssl fallback

ERROR = "error"
WARN = "warn"


@dataclass(frozen=True)
class Finding:
    level: str  # "error" | "warn"
    code: str
    message: str

    def as_dict(self) -> dict:
        return {"level": self.level, "code": self.code, "message": self.message}


# --- input decoding -----------------------------------------------------------


def _as_bytes(value) -> bytes:
    if value is None:
        return b""
    if isinstance(value, bytes):
        return value
    return str(value).encode("utf-8", "replace")


def _run(runner, cmd: list[str]) -> tuple[int, bytes, bytes]:
    """Run ``cmd`` through ``runner`` (a ``subprocess.run`` lookalike); returns (rc, stdout, stderr)."""
    try:
        r = runner(cmd, capture_output=True)
    except (OSError, subprocess.SubprocessError) as e:
        return 127, b"", str(e).encode("utf-8", "replace")
    return (
        int(getattr(r, "returncode", 1)),
        _as_bytes(getattr(r, "stdout", b"")),
        _as_bytes(getattr(r, "stderr", b"")),
    )


def _looks_like_plist(data: bytes) -> bool:
    head = data.lstrip(b"\xef\xbb\xbf \t\r\n")[:8]
    return head.startswith(b"<?xml") or head.startswith(b"bplist")


def _parse_plist(data: bytes, what: str) -> dict:
    """Parse a property list; the XML declaration must sit at offset 0, so re-parse its slice."""
    candidates = [data]
    body = data.lstrip()
    if body != data and _looks_like_plist(body):
        candidates.insert(0, body)
    else:
        body = data.lstrip(b"\xef\xbb\xbf")
        candidates.append(body)
    error: Exception | None = None
    for candidate in candidates:
        try:
            parsed = plistlib.loads(candidate)
        except Exception as e:  # noqa: BLE001 — plistlib raises many types on junk
            error = e
            continue
        if not isinstance(parsed, dict):
            raise ValueError(f"the {what} is not a plist dictionary (got {type(parsed).__name__})")
        return parsed
    raise ValueError(f"cannot parse the {what} as a property list: {error}") from error


def _cms_commands(path: Path) -> list[list[str]]:
    cmds: list[list[str]] = []
    if sys.platform == "darwin":
        security = SECURITY_BIN if Path(SECURITY_BIN).exists() else "security"
        cmds.append([security, "cms", "-D", "-i", str(path)])
    cmds.append(["openssl", "smime", "-inform", "DER", "-verify", "-noverify", "-in", str(path)])
    return cmds


def decode_profile(path, *, runner=None) -> dict:
    """Decode a ``.mobileprovision``: plain XML/binary plist, else CMS unwrap then plist parse."""
    path = Path(path)
    try:
        data = path.read_bytes()
    except OSError as e:
        raise ValueError(f"cannot read provisioning profile {path}: {e}") from e
    if not data:
        raise ValueError(f"provisioning profile {path} is empty")
    if _looks_like_plist(data):
        return _parse_plist(data, f"provisioning profile {path}")
    run = runner if runner is not None else subprocess.run
    reasons: list[str] = []
    for cmd in _cms_commands(path):
        rc, out, err = _run(run, cmd)
        if rc != 0:
            detail = (err or out).decode("utf-8", "replace").strip().splitlines()
            reasons.append(f"{Path(cmd[0]).name} exited {rc}" + (f": {detail[0]}" if detail else ""))
            continue
        if not out.strip():
            reasons.append(f"{Path(cmd[0]).name} produced no output")
            continue
        try:
            return _parse_plist(out, f"decoded provisioning profile {path}")
        except ValueError as e:
            reasons.append(str(e))
    why = "; ".join(reasons) if reasons else "no decoder available"
    raise ValueError(f"cannot decode provisioning profile {path} ({why})")


# --- audit logic --------------------------------------------------------------


def _utc(value: datetime) -> datetime:
    """Naive datetimes (as plistlib returns for <date> without a zone) are treated as UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _now(now: datetime | None) -> datetime:
    return _utc(now) if now is not None else datetime.now(timezone.utc)


def _entitlements(profile: dict) -> dict:
    ents = profile.get("Entitlements")
    return ents if isinstance(ents, dict) else {}


def _team_prefix(application_identifier: str) -> str | None:
    team, _, _rest = application_identifier.partition(".")
    return team or None


def _app_id_matches(app_id: str, team: str, bundle: str) -> bool:
    """``<team>.<bundle>``, ``<team>.*``, or a ``<team>.<prefix>*`` wildcard that covers ``bundle``."""
    expected = f"{team}.{bundle}"
    if app_id in (expected, f"{team}.*"):
        return True
    prefix = f"{team}."
    if not app_id.startswith(prefix):
        return False
    pattern = app_id[len(prefix):]
    if not pattern.endswith("*"):
        return False
    literal = pattern[:-1]
    # `<team>.<prefix>*` covers every bundle starting with `<prefix>`; macOS moreover treats a
    # trailing `.*` as "." followed by the wildcard, so `<team>.com.example.*` covers
    # `com.example.demo` — match on the literal prefix with a separating dot stripped.
    if literal.endswith("."):
        literal = literal[:-1]
    # `<team>.<prefix>*` (the lone `*` matches the separator dot too)
    return bundle.startswith(literal)


def _entitlement_findings(entitlements: dict, audit: SigningAudit) -> list[Finding]:
    out: list[Finding] = []
    for key in audit.require_entitlements:
        if key not in entitlements:
            out.append(Finding(ERROR, "entitlement-missing", f"required entitlement {key!r} is missing"))
    for key in audit.forbid_entitlements:
        if key in entitlements:
            out.append(Finding(ERROR, "entitlement-forbidden", f"forbidden entitlement {key!r} is present"))
    return out


def audit_entitlements(entitlements: dict, audit: SigningAudit) -> list[Finding]:
    """Apply the require/forbid entitlement checks to a bare entitlements dictionary."""
    ents = entitlements if isinstance(entitlements, dict) else {}
    return _entitlement_findings(ents, audit)


def audit_profile(profile: dict, audit: SigningAudit, bundle: str, *,
                  now: datetime | None = None) -> list[Finding]:
    """Check team, application identifier, validity window and entitlements of a decoded profile."""
    out: list[Finding] = []
    ents = _entitlements(profile)
    app_id = ents.get("application-identifier")
    app_id = app_id if isinstance(app_id, str) and app_id else None

    teams = profile.get("TeamIdentifier")
    team = teams[0] if isinstance(teams, (list, tuple)) and teams else None
    if not isinstance(team, str) or team != audit.expected_team:
        shown = team if team is not None else "(absent)"
        out.append(Finding(
            ERROR, "team-mismatch",
            f"profile team {shown} does not match expected team {audit.expected_team}",
        ))

    if app_id is None:
        out.append(Finding(ERROR, "app-id-mismatch", "profile has no application-identifier entitlement"))
    else:
        prefix_team = _team_prefix(app_id)
        if prefix_team is not None and prefix_team != audit.expected_team:
            out.append(Finding(
                ERROR, "team-mismatch",
                f"application-identifier {app_id!r} belongs to team {prefix_team}, "
                f"expected {audit.expected_team}",
            ))
        if not _app_id_matches(app_id, audit.expected_team, bundle):
            out.append(Finding(
                ERROR, "app-id-mismatch",
                f"application-identifier {app_id!r} does not cover bundle {bundle!r}",
            ))

    reference = _now(now)
    expires = profile.get("ExpirationDate")
    if isinstance(expires, datetime):
        if _utc(expires) < reference:
            out.append(Finding(
                ERROR, "profile-expired",
                f"profile expired on {_utc(expires):%Y-%m-%dT%H:%M:%SZ}",
            ))
    elif expires is not None:
        out.append(Finding(ERROR, "profile-expired", f"profile ExpirationDate is not a date: {expires!r}"))

    created = profile.get("CreationDate")
    if isinstance(created, datetime):
        age = reference - _utc(created)
        if age > timedelta(days=audit.profile_max_age_days):
            out.append(Finding(
                WARN, "profile-stale",
                f"profile was created {age.days} days ago "
                f"(limit {audit.profile_max_age_days} days)",
            ))

    out.extend(_entitlement_findings(ents, audit))
    return out


# --- app audit ----------------------------------------------------------------


def _read_codesign_entitlements(app: Path, runner) -> dict:
    """``codesign -d --entitlements :- <app>`` prints the entitlements plist on stdout (stderr on
    some versions), so both streams are searched for the plist."""
    rc, out, err = _run(runner, ["codesign", "-d", "--entitlements", ":-", str(app)])
    for label, stream in (("stdout", out), ("stderr", err)):
        text = stream.decode("utf-8", "replace")
        start = text.find("<?xml")
        if start < 0:
            start = text.find("<plist")
        if start >= 0:
            return _parse_plist(text[start:].encode("utf-8"), f"entitlements of {app}")
    detail = (err or out).decode("utf-8", "replace").strip()
    raise ValueError(f"codesign produced no entitlements (exit {rc})" + (f": {detail}" if detail else ""))


def _codesign_runner(runner):
    """An explicit runner, else ``subprocess.run`` on darwin, else None (blocked)."""
    if runner is not None:
        return runner
    if sys.platform == "darwin":
        return subprocess.run
    return None


def _slug_for_app_path(project: Project, app_path) -> str | None:
    """The project app whose bundle equals the ``<Name>.app`` directory name, if any."""
    name = Path(app_path).name if app_path is not None else ""
    bundle = name[:-4] if name.endswith(".app") else name
    for slug, candidate in project.apps.items():
        if candidate.bundle == bundle:
            return slug
    return None


def _known_apps(project: Project) -> str:
    return ", ".join(project.apps) or "(none)"


def _resolve_app(project: Project, app_path, slug: str | None) -> App:
    """``project.app(project, slug)``; a blank slug falls back to the app matching ``<Name>.app``."""
    if slug:
        return app(project, slug)
    derived = _slug_for_app_path(project, app_path)
    if derived is None:
        raise project_mod.ProjectError(
            f"no app bundle matches {Path(app_path).name!r}; pass --app-slug (known: {_known_apps(project)})"
        )
    return app(project, derived)


def _audit_stage(receipt: Receipt, name: str, findings: list[Finding]) -> None:
    """Record one audit stage: errors fail it, warnings alone pass it."""
    errors = [f for f in findings if f.level == ERROR]
    detail = "; ".join(f"{f.code}: {f.message}" for f in errors) or "; ".join(
        f"{f.code}: {f.message}" for f in findings
    )
    status = "failed" if errors else "passed"
    receipt.add(name, status, detail, findings=[f.as_dict() for f in findings],
                errors=len(errors), warnings=len(findings) - len(errors))


def _verify_target(receipt: Receipt, project: Project, app_path, slug: str | None):
    """Run the ``load`` stage: resolved app, audit, bundle and ``.app`` directory (or None)."""
    directory = Path(app_path)
    with receipt.stage("load") as stage:
        try:
            resolved = _resolve_app(project, directory, slug)
        except project_mod.ProjectError as e:
            raise BlockedError(f"cannot identify the app for {directory}: {e}") from e
        audit = resolved.signing_audit
        if audit is None:
            raise BlockedError("no signing_audit configured")
        stage.data.update(app=resolved.slug, bundle=resolved.bundle, team=audit.expected_team)
        if not directory.is_dir():
            raise ValueError(f"{directory} is not an .app directory")
        return resolved, audit, directory


def _write_summary(receipt: Receipt) -> None:
    """Final stage: passes only when no audit stage recorded an error."""
    with receipt.stage("summary"):
        failures = [s for s in receipt.stages if s.status == "failed" and s.name != "summary"]
        if failures:
            raise ValueError(f"{len(failures)} signing check(s) failed")


def verify_app(app_path, project: Project, slug: str | None = None, *, runner=None, now=None) -> Receipt:
    """Audit ``app_path`` (a built ``.app``) against the app's ``signing_audit``; returns a Receipt.

    The app is ``project.app(project, slug)``; with no slug it is the app whose bundle id
    matches the ``.app`` directory name, so ``Demo.app`` resolves ``bundle = "com.example.demo"``.
    """
    receipt = Receipt(command=f"signing verify {slug}" if slug else "signing verify")
    receipt.context["app"] = str(app_path)
    target = _verify_target(receipt, project, app_path, slug)
    if target is None:
        return receipt
    resolved, audit, directory = target
    bundle = resolved.bundle
    receipt.context["bundle"] = bundle

    with receipt.stage("profile") as profile_stage:
        embedded = directory / EMBEDDED_PROFILE
        if not embedded.is_file():
            raise BlockedError(f"no {EMBEDDED_PROFILE} in {directory}")
        _audit_stage(receipt, "profile-audit",
                     audit_profile(decode_profile(embedded, runner=runner), audit, bundle, now=now))
    if profile_stage.status == "blocked":
        # Without a profile there is nothing to verify. Running codesign anyway would let an
        # unrelated host-tool outcome turn the blocker into a failure (exit 1 instead of 2).
        return receipt

    with receipt.stage("codesign") as stage:
        run = _codesign_runner(runner)
        if run is None:
            raise BlockedError("codesign is unavailable on this host (not darwin and no runner)")
        entitlements = _read_codesign_entitlements(directory, run)
        stage.data["entitlements"] = sorted(entitlements)
        _audit_stage(receipt, "entitlements", audit_entitlements(entitlements, audit))

    _write_summary(receipt)
    return receipt


__all__ = [
    "CODESIGN_TIMEOUT_S",
    "EMBEDDED_PROFILE",
    "ERROR",
    "PROFILE_TIMEOUT_S",
    "WARN",
    "Finding",
    "audit_entitlements",
    "audit_profile",
    "decode_profile",
    "verify_app",
]
