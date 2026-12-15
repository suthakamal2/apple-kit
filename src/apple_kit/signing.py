"""App Store Connect API client for iOS signing automation.

Replaces the Xcode-GUI-bouncing dance for cert/profile management with
direct REST API calls. Authenticates via ES256-signed JWT (Apple's
standard) using a private key generated in App Store Connect. The JWT is
signed with ``openssl`` (no third-party crypto).

Subcommands:
    setup <p8-path> <issuer-id> <key-id>         one-time creds save
    bundles list                                  list registered bundle IDs
    bundles get <bundle-id>                       detail + capabilities for a bundle
    bundles register <bundle-id> [--name N]       register a new App ID (idempotent)
    caps enable <bundle-id> <CAPABILITY>          add a capability to a bundle
    caps ensure <bundle-id> <CAPABILITY>...       idempotent ensure-all
    certs list                                    list signing certificates
    devices list                                  list registered devices
    devices register <udid> [--name N]            register a device (idempotent)
    devices sync [--apply] [--platform IOS]       reconcile Mac-connected devices with ASC (dry run without --apply)
    profiles list [--bundle-id <id>]              list profiles (optionally filter)
    profiles create <bundle-id> [--name N]        mint a new IOS_APP_DEVELOPMENT profile
    profiles ensure <bundle-id>                   reuse a valid dev profile, mint if none (idempotent)
    profiles ensure-adhoc <bundle-id> [--name N]  reuse a valid IOS_APP_ADHOC profile, mint if none (idempotent)
    profiles download <profile-id>                install .mobileprovision into local cache
    pipeline <bundle-id> [<bundle-id> ...]        ensure caps + mint + install per bundle
    verify <app>                                  audit a built .app against apple.toml signing_audit

All subcommands support --json for machine-readable output.

ASC API docs: https://developer.apple.com/documentation/appstoreconnectapi
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import copy
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from apple_kit import project as project_mod
from apple_kit.project import load_project
from apple_kit.receipt import BlockedError, Receipt

ASC_BASE = "https://api.appstoreconnect.apple.com/v1"
PROFILES_DIR = Path.home() / "Library" / "Developer" / "Xcode" / "UserData" / "Provisioning Profiles"
LEGACY_PROFILES_DIR = Path.home() / "Library" / "MobileDevice" / "Provisioning Profiles"
PRIVATE_KEYS_DIR = Path.home() / ".appstoreconnect" / "private_keys"

# Where the Keychain helper lives; overridden by ``project.KEYCHAIN_BIN`` when that is set.
SECURITY_BIN = "/usr/bin/security"

# Capability slugs the API expects (different from Xcode UI labels).
CAPABILITY_ALIASES = {
    "HEALTHKIT": "HEALTHKIT",
    "HEALTH": "HEALTHKIT",
    "PUSH": "PUSH_NOTIFICATIONS",
    "PUSH_NOTIFICATIONS": "PUSH_NOTIFICATIONS",
    "APS": "PUSH_NOTIFICATIONS",
    "ICLOUD": "ICLOUD",
    "WALLET": "WALLET",
    "SIGN_IN_WITH_APPLE": "APPLE_ID_AUTH",
}


def _creds() -> tuple[str, str, Path]:
    """Load ASC API creds. Returns (issuer_id, key_id, p8_path)."""
    issuer = project_mod.asc_issuer()
    key_id = project_mod.asc_key_id()
    if not issuer or not key_id:
        sys.exit(
            "ASC credentials missing. Run:\n"
            "  apple signing setup <p8-path> <issuer-id> <key-id>"
        )
    p8 = project_mod.asc_key_path(key_id) or (PRIVATE_KEYS_DIR / f"AuthKey_{key_id}.p8")
    if not p8.exists():
        sys.exit(f"Private key not found at {p8}. Re-run setup with the .p8 path.")
    return issuer, key_id, p8


# -- ES256 JWT (openssl only) -------------------------------------------------


def _der_read(der: bytes, pos: int) -> tuple[int, int, int]:
    """Read one DER TLV at ``pos``: returns (tag, value_offset, value_length)."""
    if pos + 2 > len(der):
        raise ValueError("malformed DER signature: truncated header")
    tag = der[pos]
    length = der[pos + 1]
    pos += 2
    if length & 0x80:
        n = length & 0x7F
        if n == 0 or n > 3:
            raise ValueError("malformed DER signature: unsupported length encoding")
        if pos + n > len(der):
            raise ValueError("malformed DER signature: truncated length")
        length = int.from_bytes(der[pos:pos + n], "big")
        pos += n
    if pos + length > len(der):
        raise ValueError("malformed DER signature: value overruns input")
    return tag, pos, length


def der_to_p1363(der: bytes, size: int = 32) -> bytes:
    """Convert an ECDSA DER signature (SEQUENCE of two INTEGERs) to raw ``r||s``.

    Each integer loses DER's 0x00 sign byte and is left-padded to ``size`` bytes,
    so a P-256 signature always yields 64 bytes even when r or s is short.
    """
    if not isinstance(der, (bytes, bytearray)):
        raise ValueError("malformed DER signature: expected bytes")
    der = bytes(der)
    tag, pos, length = _der_read(der, 0)
    if tag != 0x30:
        raise ValueError("malformed DER signature: expected SEQUENCE")
    if pos + length != len(der):
        raise ValueError("malformed DER signature: trailing bytes")
    parts = []
    for expected in (0x02, 0x02):
        tag, vpos, vlen = _der_read(der, pos)
        if tag != expected:
            raise ValueError("malformed DER signature: expected INTEGER")
        if vlen == 0:
            raise ValueError("malformed DER signature: empty INTEGER")
        pos = vpos + vlen
        parts.append(der[vpos:vpos + vlen])
    if pos != len(der):
        raise ValueError("malformed DER signature: unexpected extra elements")
    out = b""
    for value in parts:
        if value[0] & 0x80:
            raise ValueError("malformed DER signature: negative INTEGER")
        if len(value) > 1 and value[0] == 0x00:
            value = value[1:]
        if len(value) > size:
            raise ValueError(f"malformed DER signature: INTEGER wider than {size} bytes")
        out += value.rjust(size, b"\x00")
    return out


def es256_sign(message: bytes, key_path) -> bytes:
    """Sign ``message`` with the P-256 key in ``key_path``; returns raw ``r||s`` (64 bytes)."""
    cmd = ["openssl", "dgst", "-sha256", "-sign", str(key_path)]
    r = subprocess.run(cmd, input=message, capture_output=True)
    if r.returncode != 0:
        err = (r.stderr or b"").decode("utf-8", "replace").strip()
        raise RuntimeError(f"openssl signing failed (exit {r.returncode}): {err}")
    return der_to_p1363(r.stdout)


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def make_jwt(issuer: str, key_id: str, key_path, *, now: int | None = None, ttl: int = 1200) -> str:
    """Mint an ES256-signed App Store Connect JWT (20-minute default lifetime)."""
    if not isinstance(ttl, int) or isinstance(ttl, bool) or not 1 <= ttl <= 1200:
        raise ValueError(f"ttl must be an integer between 1 and 1200 seconds (got {ttl!r})")
    iat = int(time.time()) if now is None else int(now)
    header = {"alg": "ES256", "kid": key_id, "typ": "JWT"}
    payload = {
        "iss": issuer,
        "iat": iat,
        "exp": iat + ttl,
        "aud": "appstoreconnect-v1",
    }
    signing_input = (
        f"{_b64u(json.dumps(header, separators=(',', ':')).encode())}."
        f"{_b64u(json.dumps(payload, separators=(',', ':')).encode())}"
    )
    signature = es256_sign(signing_input.encode("ascii"), key_path)
    return f"{signing_input}.{_b64u(signature)}"


def _jwt_token() -> str:
    """Mint a fresh ES256-signed JWT. ASC requires this on every call window."""
    issuer, key_id, p8_path = _creds()
    return make_jwt(issuer, key_id, p8_path, now=int(time.time()), ttl=1200)


def _http_error_message(code: int, method: str, path: str, body: str) -> str:
    """Describe an ASC HTTP error without echoing an untrusted body verbatim.

    A JSON ASC error keeps its ``errors[].code``/``title``/``detail`` fields, which are the
    part callers act on. Anything else reports the status and the body length only.
    """
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        parsed = None
    errors = parsed.get("errors") if isinstance(parsed, dict) else None
    if not isinstance(errors, list) or not errors:
        return f"ASC API error {code} on {method} {path} (body length {len(body)})"
    lines = [f"ASC API error {code} on {method} {path}:"]
    for err in errors:
        if not isinstance(err, dict):
            continue
        fields = [str(err[key]) for key in ("code", "title", "detail") if err.get(key) is not None]
        if fields:
            lines.append("  " + " | ".join(fields))
    return "\n".join(lines)


def _require_asc_origin(url: str) -> None:
    """Refuse any url that would not carry the bearer token to the ASC origin itself."""
    parts = urllib.parse.urlsplit(url)
    origin = urllib.parse.urlsplit(ASC_BASE)
    if parts.scheme != "https" or parts.netloc != origin.netloc:
        sys.exit("refusing to send credentials off the App Store Connect origin")


def _request(method: str, path: str, body: dict | None = None) -> dict:
    url = f"{ASC_BASE}{path}" if path.startswith("/") else path
    # Before minting or attaching any credential, confirm the target is really the ASC origin.
    _require_asc_origin(url)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    # Unredirected: urllib drops these on a redirect, so the bearer token never follows one.
    req.add_unredirected_header("Authorization", f"Bearer {_jwt_token()}")
    try:
        with urllib.request.urlopen(req) as resp:
            raw = resp.read()
            if not raw:
                return {}
            return json.loads(raw)
    except urllib.error.HTTPError as e:
        sys.exit(_http_error_message(e.code, method, path, e.read().decode("utf-8", "replace")))


def _all_pages(path: str) -> list[dict]:
    """Drain ?limit-paginated endpoints into a flat list of resources."""
    out: list[dict] = []
    cur = path
    origin = urllib.parse.urlsplit(ASC_BASE)
    while cur:
        resp = _request("GET", cur)
        out.extend(resp.get("data", []))
        nxt = resp.get("links", {}).get("next", "")
        if not isinstance(nxt, str) or not nxt:
            break
        target = urllib.parse.urlsplit(nxt)
        if target.scheme != "https" or target.netloc != origin.netloc:
            sys.exit("refusing off-origin pagination link")
        cur = nxt
        # Strip the host since _request rebuilds it.
        if cur.startswith(ASC_BASE):
            cur = cur[len(ASC_BASE):]
    return out


# -- subcommands -------------------------------------------------------------


def _store_keychain(account: str, value: str) -> None:
    """Store ``value`` as generic password ``account`` under the project keychain service."""
    cmd = [
        SECURITY_BIN, "add-generic-password", "-U",
        "-s", project_mod.KEYCHAIN_SERVICE, "-a", account, "-w", value,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        err = (r.stderr or r.stdout or "").strip()
        sys.exit(f"could not store {account} in the Keychain (exit {r.returncode}): {err}")


KEY_ID_RE = re.compile(r"[A-Z0-9]{8,12}")


def cmd_setup(args: argparse.Namespace) -> None:
    p8_src = Path(args.p8_path).expanduser()
    if not p8_src.exists():
        sys.exit(f".p8 file not found at {p8_src}")
    key_id = args.key_id
    if not isinstance(key_id, str) or not KEY_ID_RE.fullmatch(key_id):
        sys.exit(f"invalid key id {key_id!r}: expected 8-12 uppercase letters and digits (e.g. ABC123DEF4)")
    PRIVATE_KEYS_DIR.mkdir(parents=True, exist_ok=True)
    dest = PRIVATE_KEYS_DIR / f"AuthKey_{key_id}.p8"
    blob = p8_src.read_bytes()
    # Create the key file 0600 at open time (and never follow a symlink), so it is
    # never world-readable, not even between write and chmod.
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(dest, flags, 0o600)
    os.fchmod(fd, 0o600)  # tighten a pre-existing file with a looser mode before the key lands in it
    with os.fdopen(fd, "wb") as f:
        f.write(blob)
    _store_keychain("ASC_ISSUER_ID", args.issuer_id)
    _store_keychain("ASC_KEY_ID", key_id)
    print(f"saved .p8 to {dest}")
    print("stored ASC_ISSUER_ID + ASC_KEY_ID in the Keychain")
    # Smoke-test the auth
    resp = _request("GET", "/users?limit=1")
    print(f"auth OK — fetched {len(resp.get('data', []))} user record")


def cmd_bundles_list(args: argparse.Namespace) -> None:
    bundles = _all_pages("/bundleIds?limit=200")
    if args.json:
        print(json.dumps(bundles, indent=2))
        return
    for b in bundles:
        attrs = b.get("attributes", {})
        print(f"  {b['id']}  {attrs.get('identifier', '?'):<55}  {attrs.get('name', '')}")


def _lookup_bundle(bundle_id_str: str) -> dict | None:
    """Find a bundle by identifier, or None if not registered (no sys.exit)."""
    try:
        bundles = _all_pages(f"/bundleIds?filter[identifier]={bundle_id_str}&limit=200")
        for b in bundles:
            if b.get("attributes", {}).get("identifier") == bundle_id_str:
                return b
    except SystemExit:
        pass
    # Fallback to unfiltered bundleIds listing if Apple rejects filter query
    try:
        for b in _all_pages("/bundleIds?limit=200"):
            if b.get("attributes", {}).get("identifier") == bundle_id_str:
                return b
    except SystemExit:
        pass
    return None


def cmd_bundles_register(args: argparse.Namespace) -> None:
    """Register a new App ID (bundle id). Idempotent: a no-op if already present.

    The portal-free counterpart to clicking "+ " in Identifiers — needed before a
    brand-new app can have a profile minted (`_find_bundle` exits otherwise).
    """
    existing = _lookup_bundle(args.bundle_id)
    if existing:
        if args.json:
            print(json.dumps({"status": "exists", "bundle": existing}, indent=2))
        else:
            print(f"already registered: {args.bundle_id} (internal id {existing['id']})")
        return
    body = {
        "data": {
            "type": "bundleIds",
            "attributes": {
                "identifier": args.bundle_id,
                "name": args.name or args.bundle_id.replace(".", " "),
                "platform": args.platform,
            },
        }
    }
    resp = _request("POST", "/bundleIds", body)
    created = resp.get("data", {})
    if args.json:
        print(json.dumps({"status": "created", "bundle": created}, indent=2))
    else:
        print(f"registered: {args.bundle_id} (internal id {created.get('id')})")


def _find_bundle(bundle_id_str: str) -> dict:
    """Find a bundle by its identifier (e.g. com.example.demo).

    The API exposes them by internal ID, not bundle ID string, so we list and filter.
    """
    found = _lookup_bundle(bundle_id_str)
    if found:
        return found
    sys.exit(f"Bundle ID '{bundle_id_str}' not registered. Check developer portal.")


def cmd_bundles_get(args: argparse.Namespace) -> None:
    b = _find_bundle(args.bundle_id)
    caps = _request("GET", f"/bundleIds/{b['id']}/bundleIdCapabilities")  # this relationship endpoint rejects ?limit (PARAMETER_ERROR.ILLEGAL)
    if args.json:
        print(json.dumps({"bundle": b, "capabilities": caps.get("data", [])}, indent=2))
        return
    print(f"  internal id: {b['id']}")
    print(f"  identifier:  {b['attributes'].get('identifier')}")
    print(f"  name:        {b['attributes'].get('name')}")
    print(f"  platform:    {b['attributes'].get('platform')}")
    print(f"  capabilities ({len(caps.get('data', []))}):")
    for c in caps.get("data", []):
        cap_type = c.get("attributes", {}).get("capabilityType")
        print(f"    - {cap_type}")


def _enable_capability(bundle_internal_id: str, cap: str) -> dict:
    """POST a new bundleIdCapability. Returns the created resource or
    surfaces the API error verbatim (e.g. 'team not eligible')."""
    body = {
        "data": {
            "type": "bundleIdCapabilities",
            "attributes": {"capabilityType": cap},
            "relationships": {
                "bundleId": {"data": {"type": "bundleIds", "id": bundle_internal_id}}
            },
        }
    }
    return _request("POST", "/bundleIdCapabilities", body)


def cmd_caps_enable(args: argparse.Namespace) -> None:
    cap = CAPABILITY_ALIASES.get(args.capability.upper(), args.capability.upper())
    b = _find_bundle(args.bundle_id)
    resp = _enable_capability(b["id"], cap)
    print(f"enabled {cap} on {args.bundle_id}")
    if args.json:
        print(json.dumps(resp, indent=2))


def cmd_caps_ensure(args: argparse.Namespace) -> None:
    """Idempotent: enable any missing caps from the requested set."""
    b = _find_bundle(args.bundle_id)
    have_resp = _request("GET", f"/bundleIds/{b['id']}/bundleIdCapabilities")  # this relationship endpoint rejects ?limit (PARAMETER_ERROR.ILLEGAL)
    have = {c["attributes"]["capabilityType"] for c in have_resp.get("data", [])}
    requested = {CAPABILITY_ALIASES.get(c.upper(), c.upper()) for c in args.capabilities}
    to_add = requested - have
    if not to_add:
        print(f"all requested caps already on {args.bundle_id}: {sorted(requested)}")
        return
    for cap in sorted(to_add):
        _enable_capability(b["id"], cap)
        print(f"  + {cap}")
    print(f"ensured {len(to_add)} cap(s) on {args.bundle_id}")


def cmd_certs_list(args: argparse.Namespace) -> None:
    certs = _all_pages("/certificates?limit=200")
    if args.json:
        print(json.dumps(certs, indent=2))
        return
    for c in certs:
        a = c.get("attributes", {})
        print(f"  {c['id']}  {a.get('certificateType'):<30}  exp={a.get('expirationDate')}  {a.get('name')}")


def cmd_devices_list(args: argparse.Namespace) -> None:
    devs = _all_pages("/devices?limit=200")
    if args.json:
        print(json.dumps(devs, indent=2))
        return
    for d in devs:
        a = d.get("attributes", {})
        print(f"  {d['id']}  {a.get('platform'):<10}  {a.get('deviceClass'):<18}  {a.get('name')}  ({a.get('udid')})")


def _register_device(udid: str, name: str | None = None, platform: str = "IOS") -> dict:
    """POST one device to ASC and return its record.

    Idempotent: if ASC returns 409 / already-exists ("no-op"), look up the existing
    device record by UDID and return it instead of failing.

    Uses POST /v1/devices with the platform's ASC spelling (default IOS). A device
    must be registered before it can be included in a profile's devices relationship.
    """
    resolved_name = name or udid
    body = {
        "data": {
            "type": "devices",
            "attributes": {
                "name": resolved_name,
                "platform": platform,
                "udid": udid,
            },
        }
    }
    # Attempt registration; catch 409 / duplicate-UDID errors idempotently.
    url = f"{ASC_BASE}/devices"
    # Same origin gate as _request: no token minting or sending off the ASC origin.
    _require_asc_origin(url)
    data = json.dumps(body).encode()
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    # Unredirected: urllib drops these on a redirect, so the bearer token never follows one.
    req.add_unredirected_header("Authorization", f"Bearer {_jwt_token()}")
    device_data: dict | None = None
    try:
        with urllib.request.urlopen(req) as resp:
            raw = resp.read()
            device_data = json.loads(raw).get("data", {})
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(err_body)
        except json.JSONDecodeError:
            parsed = {}
        # 409 Conflict or an ENTITY_ERROR with "already exists" / duplicate UDID → reuse.
        errors = parsed.get("errors", []) if isinstance(parsed, dict) else []
        is_duplicate = e.code == 409 or any(
            "already" in (err.get("detail") or "").lower()
            or (err.get("code") or "").startswith("ENTITY_ERROR")
            for err in errors if isinstance(err, dict)
        )
        if not is_duplicate:
            sys.exit(_http_error_message(e.code, "POST", "/devices", err_body))
        # Look up the existing record by UDID.
        devs = _all_pages(f"/devices?filter[platform]={platform}&limit=200")
        for d in devs:
            if d.get("attributes", {}).get("udid") == udid:
                device_data = d
                break
        if device_data is None:
            sys.exit(
                f"ASC returned 409 for UDID {udid} but no matching device found in /devices list."
            )
    assert device_data is not None
    dev_id = device_data.get("id")
    a = device_data.get("attributes", {})
    return {
        "device_id": dev_id,
        "name": a.get("name"),
        "udid": a.get("udid"),
        "status": a.get("status"),
    }


def cmd_device_register(args: argparse.Namespace) -> None:
    """CLI verb around :func:`_register_device` (idempotent on duplicate UDIDs)."""
    out = _register_device(args.udid, args.name)
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        print(f"device {out['device_id']}  {out['name']}  {out['udid']}  status={out['status']}")


def _asc_platform(raw: str | None) -> str:
    """Normalise a CLI platform token to the ASC ``attributes.platform`` spelling."""
    token = (raw or "IOS").strip().lower().replace("_", "").replace("-", "")
    return {
        "ios": "IOS",
        "macos": "MAC_OS",
        "mac": "MAC_OS",
        "watchos": "WATCHOS",
        "tvos": "TVOS",
        "visionos": "VISIONOS",
    }.get(token, "IOS")


def _devicectl_ready() -> None:
    """Raise :class:`BlockedError` unless this Mac can run ``xcrun devicectl``."""
    if sys.platform != "darwin" or shutil.which("xcrun") is None:
        raise BlockedError(
            "xcrun devicectl is unavailable: `apple signing devices sync` "
            "needs a macOS host with Xcode's CoreDevice tooling"
        )


def _connected_devices() -> list[dict]:
    """Physical devices connected to this Mac (``xcrun devicectl list devices``).

    Returns ``[{"udid", "name", "platform"}]`` with the platform lower-cased; simulator
    entries are ignored. Raise :class:`BlockedError` when devicectl fails or writes output
    this module cannot parse so the caller never fabricates an empty device list.
    """
    _devicectl_ready()
    with tempfile.TemporaryDirectory() as tmp:
        out_file = Path(tmp) / "devices.json"
        proc = subprocess.run(
            ["xcrun", "devicectl", "list", "devices", "--json-output", str(out_file)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise BlockedError(
                f"xcrun devicectl list devices failed (exit {proc.returncode}): "
                f"{(proc.stderr or proc.stdout or '').strip()[:300]}"
            )
        try:
            payload = json.loads(out_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            raise BlockedError(f"devicectl wrote no parseable device list: {e}") from e
    devices: list[dict] = []
    raw_devices = (payload.get("result") or payload).get("devices", [])
    for entry in raw_devices if isinstance(raw_devices, list) else []:
        if not isinstance(entry, dict):
            continue
        kind = f"{entry.get('deviceType', '')} {entry.get('platform', '')}".lower()
        if "simulator" in kind:
            continue
        udid = entry.get("identifier") or entry.get("udid")
        platform = str(entry.get("platform") or "").strip().lower()
        if not udid:
            continue
        devices.append({
            "udid": str(udid),
            "name": entry.get("name") or "?",
            "platform": platform,
        })
    return devices


def cmd_devices_sync(args: argparse.Namespace) -> None:
    """Reconcile the physical devices connected to this Mac with ASC registrations.

    Each connected device is reported as ``registered``, ``missing`` or
    (with ``--apply``) ``registered-now``. The default is a dry run: no POST is
    sent. ``--apply`` registers every missing device through the idempotent
    :func:`_register_device` path.

    Returns the summary dict ``{connected, registered, missing, registered_now}``
    so the receipt CLI (``_receipt_for``) can fold it into the stage data.
    """
    connected = _connected_devices()
    if getattr(args, "platform", None):
        token = args.platform.strip().lower().replace("_", "").replace("-", "")
        connected = [c for c in connected if c["platform"] == token]
    asc_platform = _asc_platform(getattr(args, "platform", None))

    by_udid: dict[str, dict] = {}
    for d in _all_pages("/devices?limit=200"):
        if getattr(args, "platform", None) and d.get("attributes", {}).get("platform") != asc_platform:
            continue
        udid = str((d.get("attributes") or {}).get("udid") or "").lower()
        if udid:
            by_udid[udid] = d

    registered: list[dict] = []
    missing: list[dict] = []
    registered_now: list[dict] = []
    for device in connected:
        hit = by_udid.get(device["udid"].lower())
        if hit:
            registered.append({
                "udid": device["udid"],
                "name": device["name"],
                "platform": device["platform"],
                "device_id": hit.get("id"),
            })
        else:
            missing.append(dict(device))
    if args.apply:
        for device in missing:
            registered_now.append(_register_device(device["udid"], device["name"], asc_platform))

    out = {
        "connected": [
            {"udid": c["udid"], "name": c["name"], "platform": c["platform"]} for c in connected
        ],
        "registered": registered,
        "missing": missing,
        "registered_now": registered_now,
    }
    if args.json:
        print(json.dumps(out, indent=2))
        return out
    now_udids = {r["udid"].lower() for r in registered_now}
    ok_udids = {r["udid"].lower() for r in registered}
    for device in connected:
        udid_key = device["udid"].lower()
        if udid_key in now_udids:
            state, mark = "registered-now", "+"
        elif udid_key in ok_udids:
            state, mark = "registered", " "
        else:
            state, mark = "missing", "-"
        print(f"  {mark} {state:<15} {device['name']:<35} {device['udid']}  ({device['platform'] or 'platform unknown'})")
    print(
        f"connected {len(connected)}, registered {len(registered)}, "
        f"missing {len(missing)}, registered-now {len(registered_now)}"
    )
    return out


def cmd_profiles_list(args: argparse.Namespace) -> None:
    profs = _all_pages("/profiles?limit=200&include=bundleId,certificates")
    if args.bundle_id:
        # Resolve the bundle internal id to filter client-side
        b = _find_bundle(args.bundle_id)
        profs = [p for p in profs if (p.get("relationships", {})
                                       .get("bundleId", {})
                                       .get("data", {})
                                       .get("id")) == b["id"]]
    if args.json:
        print(json.dumps(profs, indent=2))
        return
    for p in profs:
        a = p.get("attributes", {})
        print(f"  {p['id']}  {a.get('profileType'):<25}  {a.get('profileState'):<8}  exp={a.get('expirationDate')[:10]}  {a.get('name')}")


def _create_profile(bundle_internal_id: str, cert_ids: list[str],
                    device_ids: list[str], name: str | None = None) -> dict:
    """Create an IOS_APP_DEVELOPMENT profile and return the created resource."""
    profile_name = name or f"Kit {bundle_internal_id} {int(time.time())}"
    body = {
        "data": {
            "type": "profiles",
            "attributes": {
                "name": profile_name,
                "profileType": "IOS_APP_DEVELOPMENT",
            },
            "relationships": {
                "bundleId": {"data": {"type": "bundleIds", "id": bundle_internal_id}},
                "certificates": {
                    "data": [{"type": "certificates", "id": c} for c in cert_ids]
                },
                "devices": {
                    "data": [{"type": "devices", "id": d} for d in device_ids]
                },
            },
        }
    }
    return _request("POST", "/profiles", body)


def _download_profile_with_uuid(profile_id: str) -> tuple[Path, str]:
    """Pull a profile's base64 content + write to both local profile dirs.

    Returns (installed_path, profile_uuid)."""
    resp = _request("GET", f"/profiles/{profile_id}")
    attrs = resp.get("data", {}).get("attributes", {})
    b64 = attrs.get("profileContent")
    uuid_str = attrs.get("uuid")
    if not b64 or not uuid_str:
        sys.exit(f"profile {profile_id} returned no content/uuid")
    try:
        parsed_uuid = uuid.UUID(str(uuid_str))
    except (AttributeError, TypeError, ValueError):
        sys.exit(f"profile {profile_id} returned a malformed uuid; refusing to write a file for it")
    name = str(parsed_uuid).upper()
    blob = base64.b64decode(b64)
    PROFILES_DIR.mkdir(parents=True, exist_ok=True)
    LEGACY_PROFILES_DIR.mkdir(parents=True, exist_ok=True)
    primary = PROFILES_DIR / f"{name}.mobileprovision"
    legacy = LEGACY_PROFILES_DIR / f"{name}.mobileprovision"
    primary.write_bytes(blob)
    legacy.write_bytes(blob)
    return primary, name


def _download_profile(profile_id: str) -> Path:
    return _download_profile_with_uuid(profile_id)[0]


def cmd_profiles_ensure(args: argparse.Namespace) -> None:
    """Idempotent: reuse a valid IOS_APP_DEVELOPMENT profile for the bundle id,
    minting one only if none exists. The reuse-first contract is what makes a
    per-run signing step safe — minting a fresh fixed-name profile every run
    proliferates duplicates and then 409s ('Multiple profiles found')."""
    b = _find_bundle(args.bundle_id)
    profs = _all_pages("/profiles?limit=200&include=bundleId")
    mine = [
        p for p in profs
        if (p.get("relationships", {}).get("bundleId", {}).get("data", {}).get("id")) == b["id"]
        and p.get("attributes", {}).get("profileType") == "IOS_APP_DEVELOPMENT"
        and p.get("attributes", {}).get("profileState") == "ACTIVE"
    ]
    reused = bool(mine)
    if mine:
        mine.sort(key=lambda p: p.get("attributes", {}).get("expirationDate") or "", reverse=True)
        pid = mine[0]["id"]
    else:
        certs = _all_pages("/certificates?limit=200")
        dev_certs = [c["id"] for c in certs
                     if c.get("attributes", {}).get("certificateType") == "DEVELOPMENT"]
        if not dev_certs:
            sys.exit("No DEVELOPMENT certificates in this team — create one first.")
        devs = _all_pages("/devices?limit=200")
        if args.platform:
            devs = [d for d in devs
                    if d.get("attributes", {}).get("platform") == args.platform.upper()]
        # Unique name so repeated mints never collide on name.
        name = args.name or f"{args.bundle_id} {int(time.time())}"
        resp = _create_profile(b["id"], dev_certs, [d["id"] for d in devs], name=name)
        pid = resp.get("data", {}).get("id")
    path, uuid_str = _download_profile_with_uuid(pid)
    out = {"profile_id": pid, "profile_uuid": uuid_str, "profile_path": str(path), "reused": reused}
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        print(f"{'reused' if reused else 'minted'} profile {pid} (uuid {uuid_str}) -> {path}")


def cmd_profiles_ensure_adhoc(args: argparse.Namespace) -> None:
    """Idempotent: reuse a valid IOS_APP_ADHOC profile for the bundle id,
    minting one only if none exists.

    Ad-hoc profiles differ from development profiles in two important ways:
      1. profileType must be IOS_APP_ADHOC (not IOS_APP_DEVELOPMENT).
      2. The certificates relationship must reference an IOS_DISTRIBUTION cert
         (not an Apple Development cert) — ad-hoc installs require a distribution
         signing identity.
      3. The devices relationship MUST be populated with all registered IOS devices;
         OTA itms-services install will fail for any device not listed in the profile.

    The profile UUID returned here should be passed as PROVISIONING_PROFILE_SPECIFIER
    to xcodebuild, paired with the IOS_DISTRIBUTION code-signing identity.
    """
    b = _find_bundle(args.bundle_id)

    # --- Reuse check: find any ACTIVE IOS_APP_ADHOC profile for this bundle ---
    profs = _all_pages("/profiles?limit=200&include=bundleId")
    mine = [
        p for p in profs
        if (p.get("relationships", {}).get("bundleId", {}).get("data", {}).get("id")) == b["id"]
        and p.get("attributes", {}).get("profileType") == "IOS_APP_ADHOC"
        and p.get("attributes", {}).get("profileState") == "ACTIVE"
    ]
    reused = bool(mine)
    if mine:
        mine.sort(key=lambda p: p.get("attributes", {}).get("expirationDate") or "", reverse=True)
        pid = mine[0]["id"]
    else:
        # --- Mint: gather distribution cert + all registered IOS devices ---
        certs = _all_pages("/certificates?limit=200")
        dist_certs = [
            c["id"] for c in certs
            if c.get("attributes", {}).get("certificateType") == "IOS_DISTRIBUTION"
        ]
        if not dist_certs:
            sys.exit(
                "No IOS_DISTRIBUTION certificate found in this team — "
                "create one in App Store Connect first (Certificates → + → iOS Distribution)."
            )
        devs = _all_pages("/devices?filter[platform]=IOS&limit=200")
        if not devs:
            sys.exit(
                "No IOS devices registered in this team. "
                "Register at least one with: apple signing devices register <udid>"
            )
        dev_ids = [d["id"] for d in devs]

        # Unique name so repeated mints never collide on name.
        profile_name = args.name or f"{args.bundle_id} AdHoc {int(time.time())}"
        body = {
            "data": {
                "type": "profiles",
                "attributes": {
                    "name": profile_name,
                    "profileType": "IOS_APP_ADHOC",
                },
                "relationships": {
                    "bundleId": {"data": {"type": "bundleIds", "id": b["id"]}},
                    "certificates": {
                        "data": [{"type": "certificates", "id": c} for c in dist_certs]
                    },
                    "devices": {
                        "data": [{"type": "devices", "id": d} for d in dev_ids]
                    },
                },
            }
        }
        resp = _request("POST", "/profiles", body)
        pid = resp.get("data", {}).get("id")

    path, uuid_str = _download_profile_with_uuid(pid)
    out = {"profile_id": pid, "profile_uuid": uuid_str, "profile_path": str(path), "reused": reused}
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        print(f"{'reused' if reused else 'minted'} ad-hoc profile {pid} (uuid {uuid_str}) -> {path}")


def cmd_profiles_create(args: argparse.Namespace) -> None:
    b = _find_bundle(args.bundle_id)
    # Pick all valid Apple Development certs in the team
    certs = _all_pages("/certificates?limit=200")
    dev_certs = [c["id"] for c in certs
                 if c.get("attributes", {}).get("certificateType") == "DEVELOPMENT"]
    if not dev_certs:
        sys.exit("No DEVELOPMENT certificates in this team — create one first.")
    # Pick all registered devices (or filter by platform if requested)
    devs = _all_pages("/devices?limit=200")
    if args.platform:
        devs = [d for d in devs
                if d.get("attributes", {}).get("platform") == args.platform.upper()]
    dev_ids = [d["id"] for d in devs]
    resp = _create_profile(b["id"], dev_certs, dev_ids, name=args.name)
    data = resp.get("data", {})
    pid = data.get("id")
    uuid_str = data.get("attributes", {}).get("uuid")
    path = None
    if args.install:
        path = _download_profile(pid)
    if args.json:
        # Clean machine output only (no human lines) — callers parse profile_uuid
        # straight into xcodebuild PROVISIONING_PROFILE_SPECIFIER.
        print(json.dumps({
            "profile_id": pid,
            "profile_uuid": uuid_str,
            "profile_name": data.get("attributes", {}).get("name"),
            "profile_path": str(path) if path else None,
        }, indent=2))
    else:
        print(f"created profile {pid} (uuid {uuid_str})")
        if path:
            print(f"installed at {path}")


def cmd_profiles_download(args: argparse.Namespace) -> None:
    path = _download_profile(args.profile_id)
    print(f"installed at {path}")


def cmd_pipeline(args: argparse.Namespace) -> None:
    """Ensure caps + mint + install profile for each bundle, end-to-end."""
    requested_caps = [CAPABILITY_ALIASES.get(c.upper(), c.upper()) for c in args.caps]
    # Pre-fetch shared resources once
    certs = _all_pages("/certificates?limit=200")
    dev_certs = [c["id"] for c in certs
                 if c.get("attributes", {}).get("certificateType") == "DEVELOPMENT"]
    if not dev_certs:
        sys.exit("No DEVELOPMENT certificates in this team — create one first.")
    devs = _all_pages("/devices?limit=200")
    dev_ids = [d["id"] for d in devs]
    print(f"using {len(dev_certs)} dev cert(s), {len(dev_ids)} device(s)")
    results = []
    for bundle_id_str in args.bundle_ids:
        print(f"\n=== {bundle_id_str} ===")
        b = _find_bundle(bundle_id_str)
        # Ensure caps
        have_resp = _request("GET", f"/bundleIds/{b['id']}/bundleIdCapabilities")  # this relationship endpoint rejects ?limit (PARAMETER_ERROR.ILLEGAL)
        have = {c["attributes"]["capabilityType"] for c in have_resp.get("data", [])}
        to_add = set(requested_caps) - have
        for cap in sorted(to_add):
            _enable_capability(b["id"], cap)
            print(f"  + cap {cap}")
        if not to_add:
            print(f"  caps already complete: {sorted(set(requested_caps) & have)}")
        # Mint profile
        prof_name = f"Kit Auto {b['attributes']['identifier']} {int(time.time())}"
        prof_resp = _create_profile(b["id"], dev_certs, dev_ids, name=prof_name)
        pid = prof_resp.get("data", {}).get("id")
        path = _download_profile(pid)
        uuid_str = prof_resp.get("data", {}).get("attributes", {}).get("uuid")
        print(f"  profile {pid} (uuid {uuid_str}) -> {path}")
        results.append({
            "bundle_id": bundle_id_str,
            "profile_id": pid,
            "profile_uuid": uuid_str,
            "profile_path": str(path),
            "profile_name": prof_name,
        })
    if args.json:
        print(json.dumps(results, indent=2))
    else:
        print("\n=== summary (use these UUIDs in xcodebuild PROVISIONING_PROFILE_SPECIFIER) ===")
        for r in results:
            print(f"  {r['bundle_id']:<50} -> {r['profile_uuid']}")


# -- receipts ----------------------------------------------------------------


def _exit_message(code: Any) -> str:
    """Human text for a ``SystemExit`` code: the message itself, or ``exit N``."""
    if code is None:
        return "exit 0"
    if isinstance(code, str):
        return code
    if isinstance(code, int):
        return f"exit {code}"
    return str(code)


def _is_blocked_exit(code: Any) -> bool:
    return isinstance(code, str) and "ASC credentials missing" in code


def _receipt_for(sub: str, func, args: argparse.Namespace) -> Receipt:
    """Run a ``cmd_*`` handler under ``redirect_stdout`` and fold the result into a Receipt.

    ``func`` may be a ``cmd_*`` function or its name; names are resolved in this module at call
    time so the registered handler always runs the current implementation.
    """
    if not callable(func):
        func = globals()[func]
    receipt = Receipt(command=f"signing {sub}")
    buf = io.StringIO()
    with receipt.stage(sub) as stage:
        try:
            with contextlib.redirect_stdout(buf):
                result = func(args)
            # A verb that returns a summary dict (e.g. devices sync) exposes it as stage
            # data, so the CLI-level --json receipt carries the machine-readable result.
            if isinstance(result, dict):
                stage.data["result"] = result
        except SystemExit as e:
            code = e.code
            if code is None or code == 0:
                pass
            elif _is_blocked_exit(code):
                raise BlockedError(_exit_message(code))
            else:
                receipt.context["stdout"] = buf.getvalue()
                stage.status = "failed"
                stage.detail = _exit_message(code)
        except BlockedError:
            raise
        except Exception as e:  # noqa: BLE001 — receipts must capture every failure
            receipt.context["stdout"] = buf.getvalue()
            stage.status = "failed"
            stage.detail = f"{type(e).__name__}: {e}"
    receipt.context["stdout"] = buf.getvalue()
    return receipt


def _receipt_handler(sub: str, func):
    name = func if isinstance(func, str) else func.__name__

    def handler(args: argparse.Namespace) -> Receipt:
        return _receipt_for(sub, name, args)

    handler.__name__ = f"handle_{sub.replace(' ', '_').replace('-', '_')}"
    handler.__doc__ = f"`apple signing {sub}`: run {name} and report a receipt."
    return handler


def _load_args_project(args: argparse.Namespace) -> project_mod.Project:
    return load_project(Path(args.project) if getattr(args, "project", None) else None)


def _verify_handler(args: argparse.Namespace) -> Receipt:
    """Receipt handler for ``signing verify``: returns the audit's own Receipt.

    A missing or malformed ``apple.toml`` is a blocked stage (nothing to audit against), never a
    traceback.
    """
    from apple_kit import verify_signing

    try:
        project = _load_args_project(args)
    except project_mod.ProjectError as e:
        receipt = Receipt(command="signing verify")
        receipt.add("load", "blocked", str(e))
        return receipt
    return verify_signing.verify_app(Path(args.app), project, args.app_slug)


# -- argparse ----------------------------------------------------------------


def _add_plain(container, name: str, func, **kwargs):
    """Add a subparser that stores ``func`` (the original ``main()`` wiring)."""
    p = container.add_parser(name, **kwargs)
    p.set_defaults(func=func)
    return p


def _add_receipt(container, name: str, func, **kwargs):
    """Add a subparser whose ``handler`` returns a Receipt (the CLI wiring)."""
    p = container.add_parser(name, **kwargs)
    p.set_defaults(handler=_receipt_handler(name, func))
    return p


def _build_tree(sub, *, add) -> Any:
    """Build the ASC subcommand tree under ``sub``. ``add`` is ``_add_plain`` or ``_add_receipt``."""
    s = add(sub, "setup", cmd_setup, help="save ASC API creds (one-time)")
    s.add_argument("p8_path", help="path to AuthKey_XXXXXXXXXX.p8")
    s.add_argument("issuer_id", help="ASC Issuer ID (UUID)")
    s.add_argument("key_id", help="ASC Key ID (10 chars)")

    sb = sub.add_parser("bundles", help="bundle ID operations")
    sb_sub = sb.add_subparsers(dest="bundles_command", required=True)
    add(sb_sub, "list", cmd_bundles_list)
    g = add(sb_sub, "get", cmd_bundles_get)
    g.add_argument("bundle_id")
    r = add(sb_sub, "register", cmd_bundles_register, help="register a new App ID (idempotent)")
    r.add_argument("bundle_id")
    r.add_argument("--name", help="display name (default: derived from the identifier)")
    r.add_argument("--platform", default="IOS", help="IOS (default) or MAC_OS")

    sc = sub.add_parser("caps", help="capability operations")
    sc_sub = sc.add_subparsers(dest="caps_command", required=True)
    e = add(sc_sub, "enable", cmd_caps_enable)
    e.add_argument("bundle_id")
    e.add_argument("capability")
    en = add(sc_sub, "ensure", cmd_caps_ensure)
    en.add_argument("bundle_id")
    en.add_argument("capabilities", nargs="+")

    scl = sub.add_parser("certs", help="certificate operations")
    scl_sub = scl.add_subparsers(dest="certs_command", required=True)
    add(scl_sub, "list", cmd_certs_list)

    sd = sub.add_parser("devices", help="device operations")
    sd_sub = sd.add_subparsers(dest="devices_command", required=True)
    add(sd_sub, "list", cmd_devices_list)
    dr = add(sd_sub, "register", cmd_device_register, help="register a device by UDID (idempotent)")
    dr.add_argument("udid", help="device UDID (40-char hex)")
    dr.add_argument("--name", help="display name (default: udid)")
    sync = add(sd_sub, "sync", cmd_devices_sync,
               help="reconcile Mac-connected devices with ASC (dry run; --apply registers missing)")
    sync.add_argument("--apply", action="store_true", help="register every missing device (default: dry run)")
    sync.add_argument("--platform", help="restrict to one platform, e.g. IOS (default: all connected devices)")

    sp = sub.add_parser("profiles", help="provisioning profile operations")
    sp_sub = sp.add_subparsers(dest="profiles_command", required=True)
    pl = add(sp_sub, "list", cmd_profiles_list)
    pl.add_argument("--bundle-id", help="filter by bundle ID string")
    pc = add(sp_sub, "create", cmd_profiles_create)
    pc.add_argument("bundle_id")
    pc.add_argument("--name")
    pc.add_argument("--platform", help="filter devices by platform (IOS/MAC_OS)")
    pc.add_argument("--install", action="store_true", help="also download into local cache")
    pe = add(sp_sub, "ensure", cmd_profiles_ensure, help="reuse a valid dev profile, mint only if none (idempotent)")
    pe.add_argument("bundle_id")
    pe.add_argument("--name", help="name to use when minting (default: identifier + timestamp)")
    pe.add_argument("--platform", default="IOS", help="device platform when minting (IOS/MAC_OS)")
    pea = add(sp_sub, "ensure-adhoc", cmd_profiles_ensure_adhoc,
              help="reuse a valid IOS_APP_ADHOC profile, mint if none (idempotent)")
    pea.add_argument("bundle_id")
    pea.add_argument("--name", help="name to use when minting (default: identifier + AdHoc + timestamp)")
    pd = add(sp_sub, "download", cmd_profiles_download)
    pd.add_argument("profile_id")

    pp = add(sub, "pipeline", cmd_pipeline, help="ensure caps + mint + install per bundle")
    pp.add_argument("bundle_ids", nargs="+")
    pp.add_argument("--caps", nargs="+", default=[],
                    help="enable these capabilities on each bundle before creating profiles (default: none)")

    return s


def _verb_help() -> dict[tuple[str, ...], tuple[argparse.ArgumentParser, str]]:
    """Every leaf of the ASC tree with its parser and its ``apple signing a b`` description."""
    leaves: dict[tuple[str, ...], tuple[argparse.ArgumentParser, str]] = {}
    root = argparse.ArgumentParser(add_help=False)
    sub = root.add_subparsers(dest="_root")
    _build_tree(sub, add=_add_plain)

    def walk(parser: argparse.ArgumentParser, path: tuple[str, ...], described: str) -> None:
        for action in parser._actions:
            if not isinstance(action, argparse._SubParsersAction):
                continue
            for name, child in action.choices.items():
                help_text = next((c.help for c in action._choices_actions if c.dest == name), None)
                desc = f"{described} {help_text}" if help_text else described
                grandchildren = [a for a in child._actions if isinstance(a, argparse._SubParsersAction)]
                if grandchildren:
                    walk(child, path + (name,), desc)
                else:
                    leaves[path + (name,)] = (child, desc)
    walk(root, (), "")
    return leaves


def _copy_leaf(target, leaf: argparse.ArgumentParser, verb: str, *, with_json: bool = False) -> None:
    """Give ``target`` ``leaf``'s arguments, defaults and the Receipt ``handler``."""
    try:
        target.usage = leaf.format_usage().removeprefix("usage: ")
    except Exception:  # noqa: BLE001 — a usage line is cosmetic
        pass
    target.description = leaf.description
    if with_json:
        target.add_argument("--json", action="store_true", help="machine-readable output where applicable")
    for action in leaf._actions:
        if action.dest == "help" and action.option_strings[:1] == ["-h"]:
            continue  # the target parser brings its own help action
        clone = copy.copy(action)
        clone.container = target
        target._add_action(clone)
    defaults = leaf._defaults
    func = defaults.get("func")
    target.set_defaults(**{k: v for k, v in defaults.items() if k != "func"})
    if func is not None:
        target.set_defaults(handler=_receipt_handler(verb, func))


def _group_help() -> dict[tuple[str, ...], str]:
    """Help text for every intermediate group parser in the ASC tree (``bundles``, ``profiles``…)."""
    helps: dict[tuple[str, ...], str] = {}
    root = argparse.ArgumentParser(add_help=False)
    sub = root.add_subparsers(dest="_root")
    _build_tree(sub, add=_add_plain)

    def walk(parser: argparse.ArgumentParser, path: tuple[str, ...]) -> None:
        for action in parser._actions:
            if not isinstance(action, argparse._SubParsersAction):
                continue
            for name, child in action.choices.items():
                if not any(isinstance(a, argparse._SubParsersAction) for a in child._actions):
                    continue
                help_text = next((c.help for c in action._choices_actions if c.dest == name), None)
                if help_text:
                    helps[path + (name,)] = help_text
                walk(child, path + (name,))

    walk(root, ())
    return helps


def register(subparsers) -> None:
    """Register the ``signing`` group on the CLI's root ``subparsers``.

    ``cli.main`` passes the group word through, so this adds one parser named ``signing`` whose
    required ``verb`` subparsers mirror the ASC tree's nesting (``signing bundles list``,
    ``signing profiles ensure`` and so on) verbatim; group parsers stay groups rather than being
    flattened. Each leaf reuses the plain tree's arguments via ``_copy_leaf``, gains ``--json`` and
    a Receipt ``handler`` named ``signing <path>``. ``verify`` is a sibling because it audits a
    built app rather than calling the ASC API. ``main()`` still builds the original flat tree from
    ``_build_tree`` with plain ``func`` handlers.
    """
    parser = subparsers.add_parser(
        "signing", help="inspect and repair signing: profiles, entitlements, teams"
    )
    verbs = parser.add_subparsers(dest="verb", required=True)

    groups: dict[tuple[str, ...], argparse.ArgumentParser] = {}
    group_help = _group_help()
    for path, (leaf, desc) in _verb_help().items():
        parent = verbs
        for depth in range(1, len(path)):
            key = path[:depth]
            if key not in groups:
                child = parent.add_parser(key[-1], help=group_help.get(key))
                groups[key] = child.add_subparsers(dest=f"{key[-1]}_command", required=True)
            parent = groups[key]
        verb = " ".join(path)
        text = f"{desc} (`apple signing {verb}`)" if desc else f"`apple signing {verb}`"
        _copy_leaf(parent.add_parser(path[-1], help=text), leaf, verb, with_json=True)

    v = verbs.add_parser("verify", help="audit a built .app's profile and entitlements")
    v.add_argument("app", help="path to the built .app directory")
    v.add_argument("--app-slug", help="apple.toml app slug (default: match the .app directory name to a bundle ID)")
    v.add_argument("--project", help="path to apple.toml (default: discovered upward)")
    v.set_defaults(handler=_verify_handler)


def main() -> None:
    p = argparse.ArgumentParser(description="App Store Connect API client for iOS signing")
    p.add_argument("--json", action="store_true", help="machine-readable output where applicable")
    sub = p.add_subparsers(dest="command", required=True)
    _build_tree(sub, add=_add_plain)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
