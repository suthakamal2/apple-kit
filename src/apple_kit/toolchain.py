"""Discover Apple tooling and maintain the named Kit simulator fleet.

Discovery is lazy: importing this module never invokes Apple tools. All commands,
including the MCP stdio pipeline, execute through the Aqua broker. Doctor never
creates, boots, pairs, repairs or deletes simulators.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import plistlib
import re
import shlex
import shutil
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

from apple_kit import aqua, governor, locks, project, xcode_path
from apple_kit.receipt import BlockedError, Receipt

# ``apple.toml`` keys an app entry always carries (``dataclasses.asdict`` order).
_APP_ENTRY_KEYS = (
    "bundle", "dir", "project", "scheme", "process", "product", "signing",
    "platforms", "watch", "build", "model", "ota_target", "watch_app",
)


def _repo_root() -> Path:
    """The directory holding ``apple.toml``. Raises BlockedError when no project is found."""
    try:
        return project.load_project().root
    except project.ProjectError as exc:
        raise BlockedError(str(exc)) from exc


def _app_cfg(slug: str) -> dict:
    """The app table for ``slug`` as a plain dict, with ``app_dir`` resolved against the project root."""
    try:
        loaded = project.load_project()
        found = project.app(loaded, slug)
        entry = {"slug": found.slug}
        entry.update({key: value for key, value in found.__dict__.items() if key in _APP_ENTRY_KEYS})
        app_dir = str((loaded.root / found.dir).absolute())
    except project.ProjectError as exc:
        raise BlockedError(str(exc)) from exc
    watch_app = entry.get("watch_app")
    if watch_app is not None:
        entry["watch_app"] = {
            "scheme": watch_app.scheme, "product": watch_app.product, "bundle": watch_app.bundle,
        }
    for key in ("platforms", "watch"):
        entry[key] = list(entry[key])
    return {**entry, "app_dir": app_dir}


TC_DD_ROOT = Path("~/Library/Caches/apple-kit/dd").expanduser()
TC_WORKTREE_ROOT = Path("~/Library/Caches/apple-kit/tc-worktree").expanduser()
_SWIFT_ERROR_RE = re.compile(r"^(?P<file>[^\s:][^:]*):(?P<line>\d+):(?P<col>\d+): error: (?P<msg>.+)$")
_SWIFT_WARN_RE = re.compile(r"^(?P<file>[^\s:][^:]*):(?P<line>\d+):(?P<col>\d+): warning: (?P<msg>.+)$")
_STANDALONE_ERROR_RE = re.compile(r"^(?:xcodebuild: )?error: (?P<msg>.+)$")
_CONCURRENCY_MSG_RE = re.compile(
    r"sendable|actor-isolated|mainactor|main actor|nonisolated|data race|sending|"
    r"concurrency-safe|isolation|captured var|#sendable|#mutableglobalvariable",
    re.IGNORECASE,
)

APPLICATIONS = Path("/Applications")
DATA_VOLUME = Path("/System/Volumes/Data")
GIB = 1024**3
FLEET_ROLES = ("iphone", "ipad", "watch")
PLATFORMS = {
    "ios": ("iphoneos", "iphonesimulator", "iOS"),
    "watchos": ("watchos", "watchsimulator", "watchOS"),
    "tvos": ("appletvos", "appletvsimulator", "tvOS"),
    "visionos": ("xros", "xrsimulator", "visionOS"),
    "macos": ("macosx", "macosx", "macOS"),
}
ALIASES = {
    "ipados": "ios",
    "iphone": "ios",
    "ipad": "ios",
    "watch": "watchos",
    "xros": "visionos",
    "osx": "macos",
}
PREFERRED_TYPES = {
    "iphone": ("iPhone 17 Pro",),
    "ipad": (
        "iPad Pro 13-inch (M4)",
        "iPad Pro 13-inch (M4) (16GB)",
        "iPad Pro 13-inch (M5)",
        "iPad Pro (12.9-inch) (6th generation)",
        "iPad Pro 11-inch (M4)",
        "iPad Air 13-inch (M3)",
    ),
    "watch": (
        "Apple Watch Ultra 3 (49mm)",
        "Apple Watch Ultra 3 49mm",
        "Apple Watch Ultra 2 (49mm)",
        "Apple Watch Ultra (49mm)",
        "Apple Watch Series 11 (46mm)",
        "Apple Watch Series 10 (46mm)",
    ),
}
# Selection combinations covered by tests; this is evidence, not an allowlist of
# future releases. Physical builds and simulator UI are other packages' checks.
TESTED_COMBINATIONS = (
    {"platform": "ios", "target_os": "26.4", "purpose": "device", "xcode": "26.4.1"},
    {"platform": "ios", "target_os": "27.0", "purpose": "device", "xcode": "27.0 beta"},
    {"platform": "ios", "target_os": None, "purpose": "sim", "xcode": "26.4.1"},
    {"platform": "watchos", "target_os": None, "purpose": "sim", "xcode": "26.4.1"},
)
BRIDGE_HINT = (
    "Open a project in Xcode 27 and enable Settings > Intelligence > "
    "Allow External Agents to use Xcode Tools; mcpbridge needs a running Xcode "
    "with those settings (it is not a standalone headless Simulator UI driver)."
)

# This client is launched by an Aqua shell and communicates through private
# FIFOs. It starts no subprocesses. The shell launches mcpbridge in Aqua and
# cleans up that specific child on exit. Keep requests ordered as xcode_acp.py
# does, including waiting for initialize and handling paginated tool listings.
_MCP_CLIENT = r"""
import json, os, select, sys, time

deadline = time.monotonic() + float(sys.argv[3])
writer = open(sys.argv[1], "w", buffering=1)
reader = os.open(sys.argv[2], os.O_RDONLY)
buffer = b""

def send(message):
    writer.write(json.dumps(message) + "\n")
    writer.flush()

def receive(request_id):
    global buffer
    while True:
        if b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            try:
                message = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if isinstance(message, dict) and message.get("id") == request_id:
                if "error" in message:
                    raise RuntimeError(str(message["error"]))
                return message.get("result")
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([reader], [], [], max(0, remaining))[0]:
            raise RuntimeError("timed out waiting for MCP response")
        chunk = os.read(reader, 65536)
        if not chunk:
            raise RuntimeError("mcpbridge closed stdout before responding")
        buffer += chunk

try:
    send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "apple-kit-toolchain", "version": "1"}}})
    initialized = receive(1)
    print(json.dumps({"id": 1, "result": initialized}), flush=True)
    send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    tools, cursor, seen = [], None, set()
    for request_id in range(2, 102):
        send({"jsonrpc": "2.0", "id": request_id, "method": "tools/list",
              "params": {"cursor": cursor} if cursor else {}})
        response = receive(request_id)
        if not isinstance(response, dict) or not isinstance(response.get("tools"), list):
            raise RuntimeError("tools/list did not return a tools array")
        tools.extend(response["tools"])
        cursor = response.get("nextCursor")
        if not cursor:
            print(json.dumps({"id": 2, "result": {"tools": tools}}), flush=True)
            break
        if cursor in seen:
            raise RuntimeError("tools/list repeated a pagination cursor")
        seen.add(cursor)
    else:
        raise RuntimeError("tools/list exceeded 100 pages")
except (OSError, RuntimeError) as exc:
    print(str(exc), file=sys.stderr, flush=True)
    sys.exit(2)
finally:
    writer.close()
    os.close(reader)
"""


@dataclass
class Xcode:
    path: str
    version: str
    build: str
    sdks: dict[str, str] = field(default_factory=dict)
    sdk_error: str = ""

    @property
    def developer_dir(self) -> str:
        return str(Path(self.path) / "Contents/Developer")

    @property
    def is_beta(self) -> bool:
        return "beta" in (self.path + " " + self.version).lower()

    @property
    def sdk_versions(self) -> dict[str, str]:
        return self.sdks


# Updated in place so consumers retaining a reference see refreshed discovery.
XCODES: list[Xcode] = []


def _version(value: str) -> tuple[int, int, int]:
    match = re.search(r"\d+(?:\.\d+){0,2}", str(value))
    if not match:
        raise ValueError(f"invalid OS/tool version: {value!r}")
    parts = [int(p) for p in match.group().split(".")]
    return tuple([*parts, 0, 0][:3])


def _platform(value: str) -> str:
    value = value.lower()
    value = ALIASES.get(value, value)
    for name, (device_sdk, sim_sdk, _) in PLATFORMS.items():
        if value in (name, device_sdk, sim_sdk):
            return name
    raise ValueError(f"unsupported platform {value!r}; choose {', '.join(PLATFORMS)}")


def _checked(
    cmd: list[str], *, developer_dir: str | None = None, timeout: float = 60,
    allow_default_cwd: bool | None = None,
) -> aqua.Result:
    result = aqua.run(cmd, developer_dir=developer_dir, timeout=timeout, allow_default_cwd=allow_default_cwd)
    if result.timed_out:
        raise BlockedError(f"{' '.join(cmd[:4])} timed out after {timeout:g}s")
    if result.rc:
        detail = " ".join(result.tail(800).split())
        if result.rc in (125, 127):
            raise BlockedError(f"{' '.join(cmd[:4])}: rc={result.rc}: {detail}")
        raise RuntimeError(f"{' '.join(cmd[:4])}: rc={result.rc}: {detail}")
    return result


def _json_command(cmd: list[str], developer_dir: str) -> dict | list:
    # Toolchain queries (-showsdks, simctl list) read no checkout, so the broker's
    # stale-checkout cwd guard does not apply; without this, Xcode selection fails.
    return json.loads(_checked(cmd, developer_dir=developer_dir, allow_default_cwd=True).stdout)


def _discover_one(path: Path) -> Xcode:
    info = plistlib.loads((path / "Contents/Info.plist").read_bytes())
    version_path = path / "Contents/version.plist"
    version = plistlib.loads(version_path.read_bytes()) if version_path.exists() else {}
    xcode = Xcode(
        str(path),
        str(
            version.get("CFBundleShortVersionString")
            or info.get("CFBundleShortVersionString")
            or "unknown"
        ),
        str(
            version.get("ProductBuildVersion")
            or info.get("DTXcodeBuild")
            or info.get("CFBundleVersion")
            or "unknown"
        ),
    )
    try:
        rows = _json_command(["xcodebuild", "-showsdks", "-json"], xcode.developer_dir)
        for row in rows:
            sdk = row.get("platform") or re.sub(r"[\d.]+$", "", row["canonicalName"])
            value = str(row.get("sdkVersion") or row.get("platformVersion"))
            if sdk not in xcode.sdks or _version(value) > _version(xcode.sdks[sdk]):
                xcode.sdks[sdk] = value
        if not xcode.sdks:
            raise BlockedError("xcodebuild returned no SDKs")
    except (BlockedError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        xcode.sdk_error = str(exc)
        xcode.sdks.clear()
    return xcode


def discover_xcodes(*, refresh: bool = False) -> list[Xcode]:
    if XCODES and not refresh:
        return XCODES
    paths = sorted(APPLICATIONS.glob("Xcode*.app"))
    if not paths:
        raise BlockedError(f"no Xcode*.app installations found in {APPLICATIONS}")
    try:
        with ThreadPoolExecutor(max_workers=min(4, len(paths))) as pool:
            found = list(pool.map(_discover_one, paths))
    except (OSError, plistlib.InvalidFileException) as exc:
        raise BlockedError(f"cannot read Xcode installation metadata: {exc}") from exc
    XCODES[:] = found
    return XCODES


def _ordered_xcodes(xcodes: list[Xcode]) -> list[Xcode]:
    # Stable is preferred even when the beta's SDK is newer.
    return sorted(
        xcodes,
        key=lambda x: (not x.is_beta, _version(x.version) if x.version != "unknown" else (0, 0, 0)),
        reverse=True,
    )


def _runtime_platform(runtime: dict) -> str:
    label = str(runtime.get("platform") or runtime.get("name") or runtime.get("identifier", ""))
    for key, (_, _, display) in PLATFORMS.items():
        if display.lower() in label.lower():
            return key
    return "unknown"


def _available(row: dict) -> bool:
    return row.get("isAvailable", False) is True


def _runtimes(xcode: Xcode) -> list[dict]:
    return _json_command(["xcrun", "simctl", "list", "runtimes", "-j"], xcode.developer_dir)[
        "runtimes"
    ]


def select_xcode(*, platform: str, target_os: str | None, purpose: str) -> Xcode:
    """Select a suitable SDK for a device, or an Xcode with a visible sim runtime.

    ``target_os`` is the physical device OS for ``purpose='device'``. Simulator
    selection uses installed runtimes, independently of a deployment target.
    """
    platform = _platform(platform)
    if purpose not in ("device", "sim"):
        raise ValueError("purpose must be 'device' or 'sim'")
    if purpose == "device" and not target_os:
        raise ValueError("target_os is required for device selection")
    sdk = PLATFORMS[platform][purpose == "sim"]
    reasons = []
    for xcode in _ordered_xcodes(discover_xcodes()):
        if sdk not in xcode.sdks:
            reasons.append(f"{xcode.path}: {xcode.sdk_error or 'missing ' + sdk + ' SDK'}")
            continue
        if purpose == "device":
            if _version(xcode.sdks[sdk])[0] >= _version(target_os)[0]:
                return xcode
            reasons.append(
                f"Xcode {xcode.version}: {sdk} SDK {xcode.sdks[sdk]} < OS major {_version(target_os)[0]}"
            )
        else:
            try:
                if any(
                    _available(r) and _runtime_platform(r) == platform for r in _runtimes(xcode)
                ):
                    return xcode
                reasons.append(f"Xcode {xcode.version}: no available {platform} simulator runtime")
            except (BlockedError, RuntimeError) as exc:
                reasons.append(f"Xcode {xcode.version}: {exc}")
    raise BlockedError(
        f"no Xcode fits {platform} {purpose} OS {target_os or 'installed runtime'}: "
        + "; ".join(reasons)
    )


def _requested_xcode(developer_dir: str | None, *, for_sim: bool = True) -> Xcode:
    requested = developer_dir or os.environ.get("DEVELOPER_DIR")
    if requested:
        path = Path(requested).expanduser().resolve()
        for xcode in discover_xcodes():
            if path in (Path(xcode.path).resolve(), Path(xcode.developer_dir).resolve()):
                if xcode.sdk_error:
                    raise BlockedError(f"requested Xcode is unusable: {xcode.sdk_error}")
                return xcode
        raise BlockedError(
            f"DEVELOPER_DIR {path} is not a discovered Xcode app or Contents/Developer directory"
        )
    if for_sim:
        return select_xcode(platform="ios", target_os=None, purpose="sim")
    usable = [x for x in _ordered_xcodes(discover_xcodes()) if x.sdks]
    if not usable:
        raise BlockedError("no usable Xcode SDKs: " + "; ".join(x.sdk_error for x in XCODES))
    return usable[0]


def _simctl(xcode: Xcode, *args: str) -> aqua.Result:
    return _checked(["xcrun", "simctl", *args], developer_dir=xcode.developer_dir)


def _devices(xcode: Xcode) -> list[dict]:
    groups = json.loads(_simctl(xcode, "list", "devices", "-j").stdout)["devices"]
    return [dict(d, runtime=runtime) for runtime, rows in groups.items() for d in rows]


def _pairs(xcode: Xcode) -> dict[str, dict]:
    return json.loads(_simctl(xcode, "list", "pairs", "-j").stdout)["pairs"]


def _pair_end(pair: dict, key: str) -> str | None:
    value = pair.get(key, {})
    return value.get("udid") if isinstance(value, dict) else value


def _pair_matches(pair: dict, fleet: dict[str, str]) -> bool:
    return bool(fleet.get("watch") and fleet.get("iphone")) and (
        _pair_end(pair, "watch") == fleet["watch"] and _pair_end(pair, "phone") == fleet["iphone"]
    )


def _paired(pairs: dict, fleet: dict[str, str]) -> bool:
    return any(
        _pair_matches(p, fleet)
        and "unavailable" not in str(p.get("state", "")).lower()
        and p.get("isAvailable") is not False
        for p in pairs.values()
    )


def _choose_type(role: str, types: list[dict], runtime: dict) -> dict:
    family = {"iphone": "iPhone", "ipad": "iPad", "watch": "Apple Watch"}[role]
    supported = runtime.get("supportedDeviceTypes")
    supported_ids = {r["identifier"] if isinstance(r, dict) else r for r in supported or []}
    version = _version(runtime["version"])
    candidates = [
        t
        for t in types
        if t.get("productFamily") == family
        and (supported is None or t["identifier"] in supported_ids)
        and _version(t.get("minRuntimeVersionString", "0"))
        <= version
        <= _version(t.get("maxRuntimeVersionString", "65535.255.255"))
    ]
    for name in PREFERRED_TYPES[role]:
        found = next((t for t in candidates if t["name"] == name), None)
        if found:
            return found
    if candidates and role != "iphone":
        # Device catalogue order is newest first; prefer the nearest family/size.
        def rank(t):
            name = t["name"]
            return (
                "Ultra" in name if role == "watch" else "Pro" in name,
                "49mm" in name if role == "watch" else "13-inch" in name or "12.9-inch" in name,
            )

        return max(candidates, key=rank)
    raise BlockedError(
        f"no compatible {PREFERRED_TYPES[role][0]} device type for {runtime['name']}"
    )


def _fleet_plan(xcode: Xcode) -> dict[str, tuple[dict, dict]]:
    runtimes = _runtimes(xcode)
    types = json.loads(_simctl(xcode, "list", "devicetypes", "-j").stdout)["devicetypes"]
    plan = {}
    for role in FLEET_ROLES:
        platform = "watchos" if role == "watch" else "ios"
        candidates = [r for r in runtimes if _available(r) and _runtime_platform(r) == platform]
        if not candidates:
            raise BlockedError(
                f"no installed, available {platform} runtime in Xcode {xcode.version}; "
                f"install it with toolchain setup --runtimes {platform}"
            )
        runtime = max(candidates, key=lambda r: _version(r["version"]))
        plan[role] = (_choose_type(role, types, runtime), runtime)
    return plan


@contextmanager
def _hold(name: str):
    try:
        with locks.hold(name, timeout=30):
            yield
    except locks.LockTimeout as exc:
        raise BlockedError(str(exc)) from exc


def _matching(device: dict, wanted: tuple[dict, dict]) -> bool:
    dtype, runtime = wanted
    return (
        _available(device)
        and device["runtime"] == runtime["identifier"]
        and device.get("deviceTypeIdentifier") == dtype["identifier"]
    )


def _keepers(devices: list[dict], plan: dict, pairs: dict) -> dict[str, dict]:
    paired_ids = {_pair_end(p, end) for p in pairs.values() for end in ("watch", "phone")}
    names = {d["name"] for d in devices if d["name"].startswith("kit-")}
    keep = {}
    candidates_by_name = {}
    for name in sorted(names):
        rows = [d for d in devices if d["name"] == name]
        role = name.removeprefix("kit-")
        candidates = [d for d in rows if _matching(d, plan[role])] if role in plan else rows
        # If no current match exists, retain one old device for preservation.
        # setup will rename it rather than delete a singleton with app data.
        candidates = candidates or rows
        candidates_by_name[name] = {d["udid"]: d for d in candidates}
        keep[name] = max(
            candidates,
            key=lambda d: (
                d["udid"] in paired_ids,
                d.get("state") == "Booted",
                _available(d),
                d["udid"],
            ),
        )
    # With duplicate phone/watch names, independent UUID tie-breaking can keep
    # opposite ends of two different pairs. Retain a coherent compatible pair.
    phones = candidates_by_name.get("kit-iphone", {})
    watches = candidates_by_name.get("kit-watch", {})
    coherent = [
        p
        for p in pairs.values()
        if _pair_end(p, "phone") in phones and _pair_end(p, "watch") in watches
    ]
    if coherent:
        chosen = max(
            coherent,
            key=lambda p: (
                "unavailable" not in str(p.get("state", "")).lower(),
                str(_pair_end(p, "phone")),
                str(_pair_end(p, "watch")),
            ),
        )
        keep["kit-iphone"] = phones[_pair_end(chosen, "phone")]
        keep["kit-watch"] = watches[_pair_end(chosen, "watch")]
    return keep


def _partially_preserved_pair(pairs: dict, keep: dict, devices: list[dict]) -> set[str]:
    """Recover a previous migration interrupted between endpoint renames."""
    by_udid = {d["udid"]: d for d in devices}
    names = set()
    for pair in pairs.values():
        for role, end, partner_role, partner_end in (
            ("iphone", "phone", "watch", "watch"),
            ("watch", "watch", "iphone", "phone"),
        ):
            name = f"kit-{role}"
            partner = by_udid.get(_pair_end(pair, partner_end), {})
            if (
                name in keep
                and _pair_end(pair, end) == keep[name]["udid"]
                and partner.get("name", "").startswith(f"kit-{partner_role}-preserved-")
            ):
                names.add(name)
    return names


def _preserve_old_fleet(xcode: Xcode, keep: dict, plan: dict, events: list[str]) -> dict[str, str]:
    names = {
        f"kit-{role}"
        for role in FLEET_ROLES
        if f"kit-{role}" in keep and not _matching(keep[f"kit-{role}"], plan[role])
    }
    old_pair = {
        role: keep[f"kit-{role}"]["udid"]
        for role in ("iphone", "watch")
        if f"kit-{role}" in keep
    }
    pairs = _pairs(xcode)
    names.update(_partially_preserved_pair(pairs, keep, _devices(xcode)))
    linked = any(_pair_matches(p, old_pair) for p in pairs.values())
    if linked and (names & {"kit-iphone", "kit-watch"} or not _paired(pairs, old_pair)):
        # Preserve a previous phone/watch pair intact, even if only one runtime
        # changed; otherwise the current member would still be paired to the old.
        names.update(("kit-iphone", "kit-watch"))
    preserved = {}
    # Acquire all endpoint locks before the first rename. An occupied watch
    # lock must not leave its phone already renamed and the migration partial.
    with ExitStack() as stack:
        for udid in sorted(keep[name]["udid"] for name in names):
            stack.enter_context(_hold(f"sim:{udid}"))
        for name in sorted(names):
            device = keep[name]
            archived = f"{name}-preserved-{device['udid']}"
            _simctl(xcode, "rename", device["udid"], archived)
            preserved[archived] = device["udid"]
            del keep[name]
            events.append(f"preserved previous {name} as {archived}")
    return preserved


def _pair_fleet(xcode: Xcode, fleet: dict[str, str], events: list[str]) -> None:
    pairs = _pairs(xcode)
    if _paired(pairs, fleet):
        return
    for pair in pairs.values():
        ends = {_pair_end(pair, "watch"), _pair_end(pair, "phone")}
        if ends & {fleet["watch"], fleet["iphone"]}:
            raise BlockedError(
                "kit-watch or kit-iphone already belongs to another pair; "
                "existing pairing preserved"
            )
    with ExitStack() as stack:
        for udid in sorted((fleet["watch"], fleet["iphone"])):
            stack.enter_context(_hold(f"sim:{udid}"))
        _simctl(xcode, "pair", fleet["watch"], fleet["iphone"])
    events.append("paired kit-watch with kit-iphone")


def _remove_exact_duplicates(xcode, devices, keep, events) -> None:
    for device in devices:
        name = device["name"]
        if name in keep and device["udid"] != keep[name]["udid"]:
            with _hold(f"sim:{device['udid']}"):
                _simctl(xcode, "delete", device["udid"])
            events.append(f"deleted exact duplicate {name} {device['udid']}")


def _create_missing_fleet(xcode, plan, keep, events) -> dict[str, str]:
    fleet = {}
    for role, (dtype, runtime) in plan.items():
        name = f"kit-{role}"
        if name in keep:
            fleet[role] = keep[name]["udid"]
        else:
            udid = _simctl(
                xcode, "create", name, dtype["identifier"], runtime["identifier"]
            ).stdout.strip()
            if not re.fullmatch(r"[0-9A-Fa-f-]{36}", udid):
                raise RuntimeError(f"simctl create {name} did not return a UUID: {udid!r}")
            fleet[role] = udid
            events.append(f"created {name} ({dtype['name']}; {runtime['name']})")
    return fleet


def _verify_fleet(xcode, fleet, preserved, plan) -> None:
    observed = _devices(xcode)
    if any(
        not any(d["name"] == name and d["udid"] == udid for d in observed)
        for name, udid in preserved.items()
    ):
        raise RuntimeError("fleet verification failed: preserved simulator not observed")
    for role, udid in fleet.items():
        rows = [d for d in observed if d["name"] == f"kit-{role}"]
        if len(rows) != 1 or rows[0]["udid"] != udid or not _matching(rows[0], plan[role]):
            raise RuntimeError(f"fleet verification failed for kit-{role}")
    if not _paired(_pairs(xcode), fleet):
        raise RuntimeError("fleet verification failed: watch/iphone pair not observed")


def _ensure_fleet(xcode: Xcode, events: list[str]) -> dict[str, str]:
    with _hold("fleet:kit"):
        plan = _fleet_plan(xcode)  # Validate all three roles before any mutation.
        devices = _devices(xcode)
        keep = _keepers(devices, plan, _pairs(xcode))
        _remove_exact_duplicates(xcode, devices, keep, events)
        preserved = _preserve_old_fleet(xcode, keep, plan, events)
        fleet = _create_missing_fleet(xcode, plan, keep, events)
        _pair_fleet(xcode, fleet, events)
        _verify_fleet(xcode, fleet, preserved, plan)
        return fleet


def ensure_fleet(*, developer_dir: str | None = None) -> dict[str, str]:
    """Create missing fleet members, remove exact Kit duplicates and verify pairing."""
    return _ensure_fleet(_requested_xcode(developer_dir), [])


def _require_gui() -> None:
    if not aqua.gui_available():
        raise BlockedError(f"no logged-in GUI session in gui/{os.getuid()}; log into this Mac")


def _disk(minimum: int) -> float:
    try:
        free = shutil.disk_usage(DATA_VOLUME).free / GIB
    except OSError as exc:
        raise BlockedError(f"cannot inspect free disk on {DATA_VOLUME}: {exc}") from exc
    if free < minimum:
        raise BlockedError(f"{DATA_VOLUME}: {free:.1f} GiB free; at least {minimum} GiB required")
    return free


def _binary(name: str) -> str | None:
    path = shutil.which(name)
    for candidate in (
        Path("~/.local/bin").expanduser() / name,
        Path("/opt/homebrew/bin") / name,
        Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale")
        if name == "tailscale"
        else Path("/nonexistent"),
    ):
        if not path and candidate.is_file() and os.access(candidate, os.X_OK):
            path = str(candidate)
    return path


def _fleet_status(xcode: Xcode, st) -> None:
    devices = _devices(xcode)
    rows = {role: [d for d in devices if d["name"] == f"kit-{role}"] for role in FLEET_ROLES}
    fleet = {role: ds[0]["udid"] for role, ds in rows.items() if len(ds) == 1 and _available(ds[0])}
    st.data.update(fleet=fleet, devices=rows, paired=_paired(_pairs(xcode), fleet))
    problems = [f"kit-{role}: {len(ds)} found" for role, ds in rows.items() if len(ds) != 1]
    problems += [
        f"kit-{role}: unavailable"
        for role, ds in rows.items()
        if len(ds) == 1 and not _available(ds[0])
    ]
    if not st.data["paired"]:
        problems.append("watch/iphone pair missing or unavailable")
    plan = _fleet_plan(xcode)
    problems += [
        f"kit-{role}: older runtime or different device type (data will be preserved)"
        for role, ds in rows.items()
        if len(ds) == 1 and not _matching(ds[0], plan[role])
    ]
    if problems:
        raise BlockedError("; ".join(problems) + "; run toolchain setup")
    st.detail = ", ".join(f"{role}={udid}" for role, udid in fleet.items()) + "; paired"


def _cli_tools(xcode: Xcode, st) -> None:
    result = aqua.run(["pkgutil", "--pkg-info", "com.apple.pkg.CLTools_Executables"], timeout=15)
    if result.rc or result.timed_out:
        raise BlockedError(
            "Command Line Tools package metadata unavailable: " + " ".join(result.tail(300).split())
        )
    match = re.search(r"^version:\s*(\S+)", result.stdout, re.MULTILINE)
    if not match:
        raise BlockedError("Command Line Tools package version is not available")
    value = match.group(1)
    old = _version(value)[0] < _version(xcode.version)[0]
    st.data.update(version=value, xcode_version=xcode.version, older_than_xcode=old)
    st.detail = f"CLT {value}; selected Xcode {xcode.version}" + (
        "; WARNING: CLT major is older" if old else ""
    )


def _physical_devices(xcode: Xcode, st) -> None:
    # CoreDevice's supported machine interface is a file, not its stdout table.
    with tempfile.TemporaryDirectory(prefix="apple-kit-devices-") as directory:
        output = Path(directory) / "devices.json"
        _checked(
            [
                "xcrun",
                "devicectl",
                "list",
                "devices",
                "--timeout",
                "20",
                "--json-output",
                str(output),
            ],
            developer_dir=xcode.developer_dir,
            timeout=30,
        )
        if not output.exists():
            raise RuntimeError("devicectl did not produce its --json-output file")
        payload = json.loads(output.read_text())
    if payload.get("info", {}).get("outcome") == "failed" or payload.get("error"):
        raise BlockedError(
            f"devicectl device discovery failed: {payload.get('error') or payload['info']}"
        )
    devices = payload.get("result", {}).get("devices")
    if not isinstance(devices, list):
        raise RuntimeError("devicectl JSON is missing result.devices")
    st.data.update(developer_dir=xcode.developer_dir, devices=devices)
    descriptions = [
        f"{d.get('deviceProperties', {}).get('name', d.get('identifier', '?'))}: "
        f"{d.get('connectionProperties', {}).get('tunnelState', 'unknown')}"
        for d in devices
    ]
    st.detail = f"{len(devices)} CoreDevice devices" + (
        ": " + "; ".join(descriptions) if devices else ""
    )


def _tailnet(st) -> None:
    binary = _binary("tailscale")
    if not binary:
        st.status, st.detail = "skipped", "tailscale not installed"
        return
    status = json.loads(_checked([binary, "status", "--json"], timeout=15).stdout)
    peers = [status.get("Self", {}), *(status.get("Peer") or {}).values()]
    relevant = [
        p
        for p in peers
        if p
        and (
            p.get("OS", "").lower() in ("macos", "darwin", "ios")
            or re.search(r"iphone|ipad", _peer_name(p), re.IGNORECASE)
        )
    ]
    st.data.update(
        backend_state=status.get("BackendState"),
        peers=[
            {
                "name": _peer_name(p),
                "os": p.get("OS"),
                "online": p.get("Online"),
                "self": p is peers[0],
            }
            for p in relevant
        ],
    )
    st.detail = (
        "; ".join(
            f"{_peer_name(p)}={('online' if p['Online'] else 'offline') if isinstance(p.get('Online'), bool) else 'unknown'}"
            for p in relevant
        )
        or "no Mac/iPhone/iPad peers reported"
    )
    if status.get("BackendState") != "Running":
        raise BlockedError(f"tailscale backend is {status.get('BackendState', 'unknown')}")



def _doctor_gui_broker(receipt: Receipt) -> bool:
    with receipt.stage("gui-session") as st:
        _require_gui()
        st.detail = f"gui/{os.getuid()} available; caller domain={aqua.current_domain()}"
    gui_ok = not receipt.failed
    with receipt.stage("broker") as st:
        status = aqua.broker_status()
        st.data = status or {}
        if not status or not status.get("pong") or status.get("domain") != "Aqua":
            raise BlockedError("Aqua broker unavailable; one-shot fallback may work")
        st.detail = f"Aqua broker up (pid={status.get('pid', '?')}, v{status.get('version', '?')})"
    return gui_ok

def _doctor_xcodes(receipt: Receipt, args: argparse.Namespace, gui_ok: bool) -> Optional[Xcode]:
    xcode = None
    with receipt.stage("xcodes") as st:
        if not gui_ok:
            raise BlockedError("Xcode SDK discovery requires the GUI session")
        found = discover_xcodes(refresh=True)
        st.data["xcodes"] = [
            asdict(x) | {"developer_dir": x.developer_dir, "beta": x.is_beta} for x in found
        ]
        xcode = _requested_xcode(getattr(args, "developer_dir", None), for_sim=False)
        receipt.context["xcode"] = asdict(xcode) | {"developer_dir": xcode.developer_dir}
        st.detail = "; ".join(
            f"{x.version} ({x.build}){' beta' if x.is_beta else ''}: {x.path}" for x in found
        )
        broken = [x for x in found if x.sdk_error]
        if broken:
            raise BlockedError("; ".join(f"{x.path}: {x.sdk_error}" for x in broken))
    return xcode

def _doctor_runtimes(receipt: Receipt, xcode: Optional[Xcode]) -> None:
    with receipt.stage("runtimes") as st:
        if not xcode:
            raise BlockedError("runtime discovery requires a usable Xcode")
        rows = _runtimes(xcode)
        st.data["runtimes"] = [
            {
                k: r.get(k)
                for k in ("identifier", "name", "version", "isAvailable", "availabilityError")
            }
            for r in rows
        ]
        st.detail = "; ".join(
            f"{r['name']} ({'available' if _available(r) else 'unavailable'})" for r in rows
        )
        missing = [
            p
            for p in ("ios", "watchos")
            if not any(_available(r) and _runtime_platform(r) == p for r in rows)
        ]
        if missing:
            raise BlockedError("no available runtimes for " + ", ".join(missing))

def _doctor_fleet(receipt: Receipt, xcode: Optional[Xcode]) -> None:
    with receipt.stage("fleet") as st:
        if not xcode:
            raise BlockedError("fleet inspection requires a usable Xcode")
        _fleet_status(xcode, st)

def _doctor_tools(receipt: Receipt, gui_ok: bool) -> None:
    with receipt.stage("axe") as st:
        binary = _binary("axe")
        if not binary:
            raise BlockedError("AXe not found on PATH or ~/.local/bin/axe")
        if not gui_ok:
            raise BlockedError("AXe requires the GUI session")
        st.detail = f"{binary}: {_checked([binary, '--version'], timeout=15).stdout.strip()}"
    with receipt.stage("xcbeautify") as st:
        binary = _binary("xcbeautify")
        if binary:
            st.detail = f"{binary}: {_checked([binary, '--version'], timeout=15).stdout.strip()}"
        else:
            st.status, st.detail = "skipped", "optional xcbeautify not installed"

def _doctor_cli_tools(receipt: Receipt, xcode: Optional[Xcode]) -> None:
    with receipt.stage("cli-tools") as st:
        if not xcode:
            raise BlockedError("CLT comparison requires a usable Xcode")
        _cli_tools(xcode, st)

def _doctor_devices(receipt: Receipt, xcode: Optional[Xcode]) -> None:
    with receipt.stage("devices") as st:
        if not xcode:
            raise BlockedError("device discovery requires a usable Xcode")
        device_xcode = max((x for x in XCODES if x.sdks), key=lambda x: _version(x.version))
        _physical_devices(device_xcode, st)


def doctor(args: argparse.Namespace) -> Receipt:
    receipt = Receipt("toolchain doctor")
    gui_ok = _doctor_gui_broker(receipt)
    xcode = _doctor_xcodes(receipt, args, gui_ok)
    _doctor_runtimes(receipt, xcode)
    _doctor_fleet(receipt, xcode)
    _doctor_tools(receipt, gui_ok)

    with receipt.stage("disk") as st:
        free = _disk(20)
        st.data.update(free_gib=round(free, 2), minimum_gib=20, volume=str(DATA_VOLUME))
        st.detail = f"{free:.1f} GiB free on {DATA_VOLUME} (minimum 20 GiB)"

    _doctor_cli_tools(receipt, xcode)
    _doctor_devices(receipt, xcode)

    with receipt.stage("tailnet") as st:
        _tailnet(st)
    return receipt


def _setup_resolve_runtimes(args: argparse.Namespace, receipt: Receipt) -> list[str]:
    platforms = []
    if args.runtimes is not None:
        with receipt.stage("disk") as st:
            free = _disk(25)  # Before any discovery or download command.
            st.detail = f"{free:.1f} GiB free (runtime download minimum 25 GiB)"
        if receipt.failed:
            return platforms
        with receipt.stage("runtime-request") as st:
            platforms = list(
                dict.fromkeys(_platform(p.strip()) for p in args.runtimes.split(",") if p.strip())
            )
            if not platforms or "macos" in platforms:
                raise ValueError("--runtimes requires simulator platforms, e.g. ios,watchos")
            st.detail = ", ".join(platforms)
    return platforms

def _setup_download_platforms(platforms: list[str], xcode: Xcode, receipt: Receipt) -> None:
    for platform in platforms:
        with receipt.stage(f"download-{platform}") as st:
            _disk(25)  # Recheck before each potentially multi-GB download.
            result = _checked(
                ["xcodebuild", "-downloadPlatform", PLATFORMS[platform][2]],
                developer_dir=xcode.developer_dir,
                timeout=3600,
            )
            st.detail = " ".join(result.tail(400).split()) or "downloadPlatform completed"
        if receipt.failed:
            return

def setup(args: argparse.Namespace) -> Receipt:
    receipt = Receipt("toolchain setup")
    platforms = _setup_resolve_runtimes(args, receipt)
    if receipt.failed:
        return receipt
    with receipt.stage("gui-session") as st:
        _require_gui()
        st.detail = "logged-in GUI session available"
    if receipt.failed:
        return receipt
    xcode = None
    with receipt.stage("xcode") as st:
        xcode = _requested_xcode(args.developer_dir, for_sim=not platforms)
        receipt.context["xcode"] = asdict(xcode) | {"developer_dir": xcode.developer_dir}
        st.detail = f"Xcode {xcode.version} ({xcode.build}); {xcode.developer_dir}"
    if receipt.failed:
        return receipt
    _setup_download_platforms(platforms, xcode, receipt)
    if receipt.failed:
        return receipt
    with receipt.stage("fleet") as st:
        events = []
        st.data["changes"] = events
        fleet = _ensure_fleet(xcode, events)
        receipt.context["fleet"] = fleet
        st.data.update(fleet=fleet, changed=bool(events))
        st.detail = (
            "; ".join(events)
            if events
            else "no changes (3 existing simulators; watch/iphone pair verified)"
        )
    return receipt


def _bridge_responses(stdout: str) -> dict:
    responses = {}
    for line in stdout.splitlines():
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(message, dict) and "id" in message:
            responses[message["id"]] = message
    return responses


def _bridge_exchange(xcode: Xcode, timeout: float) -> aqua.Result:
    with tempfile.TemporaryDirectory(prefix="apple-kit-mcp-") as directory:
        request, response = (Path(directory) / name for name in ("requests", "responses"))
        os.mkfifo(request, 0o600)
        os.mkfifo(response, 0o600)
        # No Background-domain spawn: both the bridge and its FIFO client live
        # in the same broker-managed Aqua process group. Kill only this bridge
        # child when the client finishes; the broker also bounds the whole job.
        pipeline = (
            'bridge_pid=; trap \'if [ -n "$bridge_pid" ]; then kill "$bridge_pid" 2>/dev/null || :; '
            'wait "$bridge_pid" 2>/dev/null || :; fi\' EXIT; '
            f"xcrun mcpbridge < {shlex.quote(str(request))} > {shlex.quote(str(response))} & bridge_pid=$!; "
            + shlex.join(
                [sys.executable, "-c", _MCP_CLIENT, str(request), str(response), str(timeout)]
            )
        )
        return aqua.run(
            ["/bin/sh", "-c", pipeline], developer_dir=xcode.developer_dir, timeout=timeout + 2
        )



def _get_mcpbridge_xcode(args_developer_dir: str | None) -> Xcode:
    candidates = [x for x in discover_xcodes() if _version(x.version)[0] >= 27 and x.sdks]
    if args_developer_dir:
        xcode = _requested_xcode(args_developer_dir, for_sim=False)
    elif candidates:
        xcode = _ordered_xcodes(candidates)[0]
    else:
        raise BlockedError("no usable Xcode 27 installation for mcpbridge")
    if _version(xcode.version)[0] < 27:
        raise BlockedError(
            f"mcpbridge probe requires Xcode 27; requested Xcode {xcode.version}"
        )
    return xcode

def _check_mcpbridge_tools(tools: list | None, result_timed_out: bool, errors: list, stderr: str) -> None:
    if errors or not isinstance(tools, list):
        reason = " ".join(
            str(errors or stderr[:1000] or "no tools/list response").split()
        )
        raise BlockedError(
            f"mcpbridge {'timed out' if result_timed_out else 'cannot list tools'}: {reason}. {BRIDGE_HINT}"
        )
    if any(
        not isinstance(t, dict)
        or not isinstance(t.get("name"), str)
        or not t["name"].strip()
        or not isinstance(t.get("description", ""), str)
        for t in tools
    ):
        raise RuntimeError(
            "mcpbridge tools/list returned a malformed tool (expected non-empty name and optional string description)"
        )

def _get_ui_tools(tools: list) -> list[str]:
    # Report candidate UI capabilities using both name and description;
    # listing alone cannot demonstrate that a tool actually drives the UI.
    return [
        t["name"]
        for t in tools
        if re.search(
            r"simulator|\bsimctl\b",
            t.get("name", "") + " " + t.get("description", ""),
            re.IGNORECASE,
        )
        and re.search(
            r"\b(tap|swipe|click|screenshot|accessibility|ui)\b",
            t.get("name", "") + " " + t.get("description", ""),
            re.IGNORECASE,
        )
    ]

def probe_mcpbridge(args: argparse.Namespace) -> Receipt:
    receipt = Receipt("toolchain probe-mcpbridge")
    with receipt.stage("mcpbridge") as st:
        if args.timeout <= 0:
            raise ValueError("--timeout must be positive")
        _require_gui()

        xcode = _get_mcpbridge_xcode(args.developer_dir)
        receipt.context["xcode"] = asdict(xcode) | {"developer_dir": xcode.developer_dir}

        try:
            _checked(
                ["xcrun", "--find", "mcpbridge"], developer_dir=xcode.developer_dir, timeout=15
            )
        except RuntimeError as exc:
            raise BlockedError(f"mcpbridge unavailable in Xcode {xcode.version}: {exc}") from exc

        result = _bridge_exchange(xcode, args.timeout)
        responses = _bridge_responses(result.stdout)
        st.data.update(rc=result.rc, timed_out=result.timed_out, stderr=result.stderr[-2000:])

        errors = [m["error"] for m in responses.values() if "error" in m]
        tools = responses.get(2, {}).get("result", {}).get("tools")

        _check_mcpbridge_tools(tools, result.timed_out, errors, result.stderr)

        ui_tools = _get_ui_tools(tools)

        st.data.update(
            tools=tools,
            simulator_ui_tools=ui_tools,
            ui_classification="name/description inspection; no tool invoked",
        )
        st.detail = (
            f"{len(tools)} tools found; Simulator UI candidates: {', '.join(ui_tools) or 'none'}"
        )
        if result.timed_out:
            st.detail += "; listing observed before transport timeout"
    return receipt



def _is_focus_match(diag_file: str, focus_files: list[str]) -> bool:
    for f in focus_files:
        norm = f.lstrip("/")
        if diag_file == f or diag_file.endswith("/" + norm):
            return True
    return False


def parse_swift_diagnostics(
    output: str, focus_files: list[str] | None = None
) -> dict[str, object]:
    """Parse compiler errors, warnings, and Swift 6 concurrency diagnostics from build output."""
    errors: list[str] = []
    warnings: list[str] = []
    seen_errors: set[str] = set()
    seen_warnings: set[str] = set()
    focused: list[str] = []
    concurrency: list[str] = []

    for raw in output.splitlines():
        line = raw.strip()
        if not line:
            continue
        m_err = _SWIFT_ERROR_RE.match(line) or _STANDALONE_ERROR_RE.match(line)
        if m_err:
            if line not in seen_errors:
                seen_errors.add(line)
                errors.append(line)
                if _CONCURRENCY_MSG_RE.search(line):
                    concurrency.append(line)
                if focus_files and "file" in m_err.groupdict() and _is_focus_match(m_err.group("file"), focus_files):
                    focused.append(line)
            continue
        m_warn = _SWIFT_WARN_RE.match(line)
        if m_warn and line not in seen_warnings:
            seen_warnings.add(line)
            warnings.append(line)

    ordered_errors = focused + [e for e in errors if e not in set(focused)] if focused else errors
    return {
        "errors": ordered_errors[:50],
        "focused_errors": focused[:50],
        "concurrency_errors": concurrency[:50],
        "error_count": len(ordered_errors),
        "warning_count": len(warnings),
    }


def _tc_cache_slug(cfg: dict) -> str:
    return "kit-health" if cfg["slug"] == "kithealth" else cfg["slug"]


def _resolve_app_dirs(cfg: dict, cwd: str | None) -> tuple[Path, Path]:
    rel_dir = str(cfg.get("dir") or "").strip("/")
    candidates: list[Path] = []
    if cwd:
        candidates.append(Path(cwd).expanduser().resolve())
    else:
        candidates.append(Path.cwd().resolve())

    for cand in candidates:
        if rel_dir and (cand / rel_dir).is_dir():
            return cand, (cand / rel_dir).resolve()
        if (cand / "project.yml").is_file():
            if rel_dir:
                suffix = "/" + rel_dir
                posix = cand.as_posix()
                if posix.endswith(suffix):
                    root = Path(posix[: -len(suffix)] or "/")
                    if (root / ".git").exists():
                        return root, cand
            return _repo_root().resolve(), cand
    return _repo_root().resolve(), Path(cfg["app_dir"]).resolve()


def _resolve_app_scheme_and_dest(
    cfg: dict, platform: str, scheme_override: str | None
) -> tuple[str, str, str]:
    norm = _platform(platform)
    if norm == "watchos":
        watch = cfg.get("watch_app")
        if not scheme_override and not watch:
            raise BlockedError(f"no_watch_target: {cfg['slug']} has no watchOS target")
        return norm, scheme_override or watch["scheme"], "generic/platform=watchOS Simulator"
    if norm == "macos":
        return norm, scheme_override or cfg["scheme"], "generic/platform=macOS"
    if norm == "visionos":
        return norm, scheme_override or cfg["scheme"], "generic/platform=visionOS Simulator"
    if norm == "ios":
        return norm, scheme_override or cfg["scheme"], "generic/platform=iOS Simulator"
    raise ValueError(f"unsupported typecheck platform {norm!r}")


def _seed_package_pins(app_dir: Path, cfg: dict) -> str:
    rel_pins = Path(cfg["project"]) / "project.xcworkspace/xcshareddata/swiftpm/Package.resolved"
    dest = app_dir / rel_pins
    if dest.is_file():
        return "pins present"
    rel_dir = str(cfg.get("dir") or "").strip("/")
    if not rel_dir:
        return "no pins"
    sources = (
        _repo_root() / rel_dir / rel_pins,
        Path.home() / "example/repo" / rel_dir / rel_pins,
        Path.home() / "example/repo-main" / rel_dir / rel_pins,
    )
    for src in sources:
        if src.is_file() and src.resolve() != dest.resolve():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
            return f"pins seeded from {src.parents[4].name}"
    return "no pins"


def _tc_checked(cmd: list[str], *, cwd: str, developer_dir: str | None = None, timeout: float = 120) -> aqua.Result:
    res = aqua.run(cmd, cwd=cwd, developer_dir=developer_dir, timeout=timeout)
    if res.timed_out:
        raise BlockedError(f"{' '.join(cmd[:3])} timed out after {timeout:g}s")
    if res.rc in (125, 127):
        raise BlockedError(f"{' '.join(cmd[:3])}: rc={res.rc}: {res.tail(400)}")
    if res.rc != 0:
        raise RuntimeError(f"{' '.join(cmd[:3])}: rc={res.rc}: {res.tail(600)}")
    return res


def _ensure_overlay_worktree(
    repo_root: Path, wt_dir: Path, overlay_dir: Path
) -> list[str]:
    if not overlay_dir.is_dir():
        raise BlockedError(f"overlay directory does not exist: {overlay_dir}")
    head_sha = _tc_checked(["git", "rev-parse", "HEAD"], cwd=str(repo_root), timeout=30).stdout.strip()
    if not head_sha:
        raise RuntimeError(f"cannot resolve HEAD in {repo_root}")
    if wt_dir.exists() and not (wt_dir / ".git").exists():
        shutil.rmtree(wt_dir, ignore_errors=True)
    if not wt_dir.exists():
        wt_dir.parent.mkdir(parents=True, exist_ok=True)
        _tc_checked(
            ["git", "worktree", "add", "--detach", str(wt_dir), head_sha],
            cwd=str(repo_root),
            timeout=180,
        )
    else:
        _tc_checked(
            ["git", "checkout", "--detach", "--force", head_sha],
            cwd=str(wt_dir),
            timeout=90,
        )
        _tc_checked(["git", "clean", "-fd"], cwd=str(wt_dir), timeout=90)

    copied: list[str] = []
    wt_resolved = wt_dir.resolve()
    for src in sorted(overlay_dir.rglob("*")):
        if not src.is_file():
            continue
        rel_p = src.relative_to(overlay_dir)
        if rel_p.is_absolute() or ".." in rel_p.parts:
            raise ValueError(f"unsafe overlay path: {rel_p}")
        dst = (wt_dir / rel_p).resolve()
        if not dst.is_relative_to(wt_resolved):
            raise ValueError(f"overlay path escapes worktree: {rel_p}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied.append(rel_p.as_posix())
    return copied


def _xcodegen_digest(app_dir: Path, project_name: str) -> str:
    h = hashlib.sha256()
    h.update(str(app_dir.resolve()).encode("utf-8"))
    h.update(b"\0")
    proj_yml = app_dir / "project.yml"
    pbx = app_dir / project_name / "project.pbxproj"
    h.update(proj_yml.read_bytes() if proj_yml.is_file() else b"")
    h.update(b"\0")
    h.update(pbx.read_bytes() if pbx.is_file() else b"")
    h.update(b"\0")
    skip_parts = {".build", ".git", "build", "DerivedData", project_name}
    rel_files = sorted(
        p.relative_to(app_dir).as_posix()
        for p in app_dir.rglob("*")
        if p.is_file() and not any(part in skip_parts for part in p.relative_to(app_dir).parts)
    )
    for rf in rel_files:
        h.update(rf.encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def _maybe_run_xcodegen(
    app_dir: Path, cfg: dict, developer_dir: str, dd: Path, *, no_xcodegen: bool
) -> str:
    if no_xcodegen:
        return "skipped (--no-xcodegen)"
    if not (app_dir / "project.yml").is_file():
        return "skipped (no project.yml)"
    pbx = app_dir / cfg["project"] / "project.pbxproj"
    sha_file = dd / ".tc_xcodegen.sha256"
    current = _xcodegen_digest(app_dir, cfg["project"])
    if pbx.is_file() and sha_file.is_file():
        try:
            if sha_file.read_text(encoding="utf-8").strip() == current:
                return "cached (project.yml & file tree unchanged)"
        except OSError:
            pass
    _tc_checked(["xcodegen", "generate"], cwd=str(app_dir), developer_dir=developer_dir, timeout=180)
    if pbx.is_file():
        sha_file.parent.mkdir(parents=True, exist_ok=True)
        sha_file.write_text(_xcodegen_digest(app_dir, cfg["project"]) + "\n", encoding="utf-8")
    return "generated"


def _is_package_resolution_failure(output: str) -> bool:
    low = output.lower()
    return any(
        frag in low
        for frag in (
            "failed to clone",
            "failed to fetch",
            "could not resolve package",
            "package resolution failed",
            "automatic package resolution is disabled",
            "missing package product",
        )
    )


def _run_xcodebuild_typecheck(
    app_dir: Path,
    cfg: dict,
    scheme: str,
    destination: str,
    configuration: str,
    dd: Path,
    developer_dir: str,
    log_path: Path,
    timeout: float,
) -> tuple[aqua.Result, bool]:
    packages_dir = dd / "SourcePackages"
    pins = app_dir / cfg["project"] / "project.xcworkspace/xcshareddata/swiftpm/Package.resolved"
    cached_pkgs = pins.is_file() and (packages_dir / "checkouts").is_dir()
    base_cmd = [
        "xcodebuild",
        "-project",
        cfg["project"],
        "-scheme",
        scheme,
        "-configuration",
        configuration,
        "-destination",
        destination,
        "-derivedDataPath",
        str(dd),
        "-clonedSourcePackagesDirPath",
        str(packages_dir),
        "-skipMacroValidation",
        *(["-onlyUsePackageVersionsFromResolvedFile"] if pins.is_file() else []),
    ]
    flags = [
        "CODE_SIGNING_ALLOWED=NO",
        "CODE_SIGNING_REQUIRED=NO",
        "ONLY_ACTIVE_ARCH=YES",
        "ARCHS=arm64",
        "DEBUG_INFORMATION_FORMAT=dwarf",
        "ENABLE_BITCODE=NO",
        "build",
    ]
    cmd = [*base_cmd, *(["-disableAutomaticPackageResolution"] if cached_pkgs else []), *flags]
    res = aqua.run(
        governor.wrap(governor.xcodebuild(cmd)),
        cwd=str(app_dir),
        developer_dir=developer_dir,
        timeout=timeout,
        log_path=str(log_path),
    )
    retried = False
    if res.rc != 0 and not res.timed_out and cached_pkgs:
        raw = (
            log_path.read_text(encoding="utf-8", errors="replace")
            if log_path.is_file()
            else (res.stdout + "\n" + res.stderr)
        )
        if _is_package_resolution_failure(raw):
            retried = True
            retry_cmd = [*base_cmd, *flags]
            res = aqua.run(
                governor.wrap(governor.xcodebuild(retry_cmd)),
                cwd=str(app_dir),
                developer_dir=developer_dir,
                timeout=timeout,
                log_path=str(log_path),
            )
    return res, retried


def _typecheck_app(
    *,
    app: str,
    files: list[str],
    scheme: str | None,
    platform: str,
    configuration: str,
    no_xcodegen: bool,
    overlay: str | None,
    cwd: str | None,
    developer_dir: str | None,
    timeout: float = 900.0,
) -> Receipt:
    receipt = Receipt("toolchain typecheck")
    receipt.context.update(
        app=app,
        files=files,
        platform=platform,
        configuration=configuration,
        overlay=overlay,
        cwd=cwd,
    )
    cfg: dict = {}
    app_dir: Path = Path.cwd().resolve()  # repo_root is resolved inside the "resolve" stage
    norm_platform = "ios"
    resolved_scheme = ""
    destination = ""
    dev_dir = ""

    with receipt.stage("resolve") as st:
        repo_root = _repo_root().resolve()  # project load inside the receipt contract
        cfg = _app_cfg(app)
        norm_platform, resolved_scheme, destination = _resolve_app_scheme_and_dest(
            cfg, platform, scheme
        )
        dev_dir = xcode_path.stable_developer_dir(developer_dir)
        repo_root, app_dir = _resolve_app_dirs(cfg, cwd)
        receipt.context.update(
            app=cfg["slug"],
            scheme=resolved_scheme,
            platform=norm_platform,
            destination=destination,
            developer_dir=dev_dir,
            app_dir=str(app_dir),
        )
        st.detail = f"{cfg['slug']} scheme={resolved_scheme} ({destination})"
    if receipt.failed:
        return receipt

    cache_slug = _tc_cache_slug(cfg)
    dd = TC_DD_ROOT / f"tc-{cache_slug}-{norm_platform}"
    with ExitStack() as stack:
        if overlay:
            with receipt.stage("overlay") as st:
                wt_dir = TC_WORKTREE_ROOT / cache_slug
                try:
                    stack.enter_context(locks.hold(f"tc-tree:{cache_slug}", timeout=120))
                except locks.LockTimeout as exc:
                    raise BlockedError(str(exc)) from exc
                copied = _ensure_overlay_worktree(repo_root, wt_dir, Path(overlay).expanduser().resolve())
                rel_dir = str(cfg.get("dir") or "").strip("/")
                app_dir = (wt_dir / rel_dir).resolve() if rel_dir else wt_dir.resolve()
                receipt.context["app_dir"] = str(app_dir)
                st.data.update(worktree=str(wt_dir), overlaid_files=copied)
                st.detail = f"overlaid {len(copied)} file(s) in {wt_dir.name}"
            if receipt.failed:
                return receipt

        with receipt.stage("prepare") as st:
            try:
                stack.enter_context(locks.hold(f"derived:{dd}", timeout=1800))
            except locks.LockTimeout as exc:
                raise BlockedError(str(exc)) from exc
            xg_status = _maybe_run_xcodegen(app_dir, cfg, dev_dir, dd, no_xcodegen=no_xcodegen)
            pins_status = _seed_package_pins(app_dir, cfg)
            st.data.update(derived_data=str(dd), xcodegen=xg_status, pins=pins_status)
            st.detail = f"xcodegen: {xg_status}; {pins_status}"
        if receipt.failed:
            return receipt

        with receipt.stage("typecheck") as st:
            log_path = receipt.evidence_dir() / "typecheck.log"
            st.log_path = str(log_path)
            receipt.artefacts.append(str(log_path))
            with governor.heavy(f"typecheck {cfg['slug']}") as slot:
                st.data["governor"] = slot
                res, retried = _run_xcodebuild_typecheck(
                    app_dir,
                    cfg,
                    resolved_scheme,
                    destination,
                    configuration,
                    dd,
                    dev_dir,
                    log_path,
                    timeout,
                )
            raw_output = (
                log_path.read_text(encoding="utf-8", errors="replace")
                if log_path.is_file()
                else (res.stdout + "\n" + res.stderr)
            )
            diag = parse_swift_diagnostics(raw_output, focus_files=files or None)
            st.data.update(
                rc=res.rc,
                timed_out=res.timed_out,
                duration_s=res.duration_s,
                package_fetch_retry=retried,
                **diag,
            )
            receipt.context["diagnostics"] = diag
            if res.timed_out:
                raise BlockedError(f"xcodebuild typecheck timed out after {timeout:g}s")
            if res.rc != 0:
                if res.rc in (125, 127):
                    raise BlockedError(res.tail(400) or f"xcodebuild blocked rc={res.rc}")
                err_lines = diag["errors"]
                err_block = "\n".join(err_lines) if err_lines else (res.tail(1500) or f"xcodebuild failed rc={res.rc}")
                receipt.context["stderr"] = err_block
                summary = " | ".join(err_lines[:3])[:400] if err_lines else f"xcodebuild rc={res.rc}"
                raise RuntimeError(summary)
            st.detail = f"{resolved_scheme} ({norm_platform}) passed ({diag['warning_count']} warning(s))"

    return receipt


def typecheck(
    files: list[str] | argparse.Namespace | None = None,
    sdk: str = "iphonesimulator",
    target: str = "arm64-apple-ios17.0-simulator",
    swift_version: str = "6",
    extra_args: list[str] | None = None,
    cwd: str | None = None,
    developer_dir: str | None = None,
    *,
    app: str | None = None,
    scheme: str | None = None,
    platform: str = "ios",
    configuration: str = "Debug",
    no_xcodegen: bool = False,
    overlay: str | None = None,
    timeout: float = 900.0,
) -> Receipt:
    """Typecheck Swift source files or an Xcode app target against an Apple SDK."""
    if isinstance(files, argparse.Namespace):
        args = files
        resolved_files = getattr(args, "files_opt", None) or getattr(args, "files", []) or []
        return typecheck(
            files=resolved_files,
            sdk=getattr(args, "sdk", "iphonesimulator"),
            target=getattr(args, "target", "arm64-apple-ios17.0-simulator") or "arm64-apple-ios17.0-simulator",
            swift_version=getattr(args, "swift_version", "6"),
            extra_args=getattr(args, "extra_args", None),
            cwd=getattr(args, "cwd", None),
            developer_dir=getattr(args, "developer_dir", None),
            app=getattr(args, "app", None),
            scheme=getattr(args, "scheme", None),
            platform=getattr(args, "platform", "ios") or "ios",
            configuration=getattr(args, "configuration", "Debug") or "Debug",
            no_xcodegen=bool(getattr(args, "no_xcodegen", False)),
            overlay=getattr(args, "overlay", None),
            timeout=float(getattr(args, "timeout", 900.0) or 900.0),
        )

    if files is None:
        files = []
    if isinstance(files, str):
        files = [files]

    if app:
        return _typecheck_app(
            app=app,
            files=files,
            scheme=scheme,
            platform=platform,
            configuration=configuration,
            no_xcodegen=no_xcodegen,
            overlay=overlay,
            cwd=cwd,
            developer_dir=developer_dir,
            timeout=timeout,
        )

    receipt = Receipt("toolchain typecheck")
    receipt.context.update(
        files=files,
        sdk=sdk,
        target=target,
        swift_version=swift_version,
        extra_args=extra_args or [],
        cwd=cwd,
    )
    if not files:
        with receipt.stage("typecheck") as st:
            raise ValueError("no files specified for typecheck")
        return receipt

    sdk_path = ""
    with receipt.stage("resolve-sdk") as st:
        sdk_res = aqua.run(
            ["xcrun", "--sdk", sdk, "--show-sdk-path"],
            cwd=cwd,
            developer_dir=developer_dir,
            timeout=15,
        )
        if sdk_res.timed_out:
            raise BlockedError(f"xcrun --sdk {sdk} --show-sdk-path timed out")
        if sdk_res.rc != 0:
            raise BlockedError(
                f"failed to resolve SDK path for {sdk}: {sdk_res.stderr.strip() or sdk_res.stdout.strip()}"
            )
        sdk_path = sdk_res.stdout.strip()
        if not sdk_path:
            raise BlockedError(f"empty SDK path for {sdk}")
        st.detail = sdk_path
        st.data.update(sdk=sdk, sdk_path=sdk_path)

    if receipt.failed:
        return receipt

    with receipt.stage("typecheck") as st:
        cmd = [
            "xcrun",
            "--sdk",
            sdk,
            "swiftc",
            "-typecheck",
            "-swift-version",
            swift_version,
            "-target",
            target,
            "-sdk",
            sdk_path,
        ]
        if extra_args:
            cmd.extend(extra_args)
        cmd.extend(files)
        st.data.update(cmd=cmd)

        res = aqua.run(cmd, cwd=cwd, developer_dir=developer_dir, timeout=60)
        st.data.update(
            rc=res.rc,
            stdout=res.stdout,
            stderr=res.stderr,
            timed_out=res.timed_out,
            duration_s=res.duration_s,
        )
        receipt.context["stdout"] = res.stdout
        receipt.context["stderr"] = res.stderr
        if res.timed_out:
            raise BlockedError("swiftc typecheck timed out")
        if res.rc != 0:
            detail = res.stderr.strip() or res.stdout.strip() or f"swiftc failed with rc={res.rc}"
            if res.rc in (125, 127):
                raise BlockedError(detail)
            raise RuntimeError(detail)
        st.detail = f"typecheck passed for {len(files)} file(s)"

    return receipt


def _typecheck_cli_handler(args: argparse.Namespace) -> Receipt:
    return typecheck(args)


def register(subparsers) -> None:
    parser = subparsers.add_parser("toolchain", help="Xcodes, runtimes and Kit simulator fleet")
    verbs = parser.add_subparsers(dest="verb", required=True)
    for name, handler in (
        ("doctor", doctor),
        ("setup", setup),
        ("probe-mcpbridge", probe_mcpbridge),
        ("typecheck", _typecheck_cli_handler),
    ):
        verb = verbs.add_parser(name, help=(typecheck.__doc__ if name == "typecheck" else handler.__doc__))
        verb.add_argument(
            "--developer-dir",
            help="Xcode app or Contents/Developer directory; never changes xcode-select",
        )
        verb.set_defaults(handler=handler)
        if name == "setup":
            verb.add_argument(
                "--runtimes",
                metavar="ios,watchos",
                help="download these simulator platforms (requires 25 GiB free)",
            )
        if name == "probe-mcpbridge":
            verb.add_argument(
                "--timeout", type=float, default=15, help="MCP transport timeout in seconds"
            )
        if name == "typecheck":
            verb.add_argument("files", nargs="*", help="Swift files to typecheck (or focus files with --app)")
            verb.add_argument(
                "--files",
                nargs="*",
                dest="files_opt",
                default=None,
                help="Swift files to typecheck",
            )
            verb.add_argument(
                "--app",
                default=None,
                help="App slug from apple.toml (e.g. paper-notes) for project-aware SDK typechecking",
            )
            verb.add_argument(
                "--scheme",
                default=None,
                help="Override Xcode scheme when using --app",
            )
            verb.add_argument(
                "--platform",
                default="ios",
                help="Target platform when using --app: ios (default), watchos, macos, visionos",
            )
            verb.add_argument(
                "--build-config",
                dest="configuration",
                default="Debug",
                help="Build configuration when using --app (default: Debug)",
            )
            verb.add_argument(
                "--no-xcodegen",
                action="store_true",
                help="Skip xcodegen generate when using --app",
            )
            verb.add_argument(
                "--dirty",
                action="store_true",
                help="Include locally modified/untracked Swift & manifest files when forwarding --app from Linux",
            )
            verb.add_argument(
                "--overlay",
                default=None,
                help="Directory of overlaid files to apply in a scratch worktree (used with --app)",
            )
            verb.add_argument(
                "--timeout",
                type=float,
                default=900.0,
                help="Timeout in seconds for xcodebuild typecheck (default: 900)",
            )
            verb.add_argument(
                "--sdk",
                default="iphonesimulator",
                help="SDK to typecheck against (default: iphonesimulator)",
            )
            verb.add_argument(
                "--target",
                default="arm64-apple-ios17.0-simulator",
                help="Target triple (default: arm64-apple-ios17.0-simulator)",
            )
            verb.add_argument(
                "--swift-version",
                default="6",
                help="Swift language version (default: 6)",
            )
            verb.add_argument(
                "--extra-args",
                nargs="*",
                default=None,
                help="Extra compiler arguments to pass to swiftc",
            )
            verb.add_argument(
                "--cwd",
                default=None,
                help="Working directory for typecheck command",
            )


def _peer_name(peer: dict) -> str:
    """Tailnet machine name. iOS peers report HostName 'localhost'; the MagicDNS label is the real name."""
    dns = (peer.get("DNSName") or "").split(".")[0]
    host = peer.get("HostName") or ""
    return dns or (host if host and host != "localhost" else "?")
