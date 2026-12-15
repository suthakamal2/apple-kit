"""Tailnet bridge for physical devices off this Mac's LAN, via RoamRun-style tooling (``roamrun``).

CoreDevice finds devices by Bonjour, which Tailscale does not carry. The bridge tool republishes a saved
device's ``_remotepairing._tcp`` record on this Mac's LAN and relays the tunnel to the device's Tailscale
address. On the Mac's own LAN it stands aside, so starting it is harmless there. The device must be on some
Wi-Fi: iOS does not accept new RemotePairing connections over cellular.

Only devices saved by the bridge tool (matched by hardware UDID) are bridged. Every call runs in Aqua via
``aqua.run``. Built-in ``PRIMARY_DEVICE_DEFAULTS`` is empty: nothing device-specific ships in apple-kit; it
is the fallback table for names discovered by ``sync_bonjour_profiles``.
"""

from __future__ import annotations

import argparse
import json
import os
import pty
import re
import select
import shutil
import subprocess
import sys
import time
from pathlib import Path

from apple_kit import aqua

CANDIDATES = (Path("/opt/homebrew/bin/roamrun"), Path("~/.local/bin/roamrun").expanduser())
TAILSCALE_CANDIDATES = (Path("/opt/homebrew/bin/tailscale"), Path("/usr/local/bin/tailscale"))
PROFILES_PATH = Path("~/Library/Application Support/RoamRun/profiles.json").expanduser()
ROAMRUN_PREFS_DOMAIN = "io.github.mh-mobile.roamrun"
DERP_RECONNECT_WAIT_S = 3  # relay connections re-establish within a couple of seconds
UP_TIMEOUT_S = 90       # `up -d` itself waits up to 60 s for Ready
READY_WAIT_S = 60

PRIMARY_DEVICE_DEFAULTS: dict[str, dict[str, str]] = {}


def binary() -> str | None:
    found = shutil.which("roamrun")
    if found:
        return found
    return next((str(p) for p in CANDIDATES if p.is_file()), None)


def tailscale_binary() -> str | None:
    found = shutil.which("tailscale")
    if found:
        return found
    return next((str(p) for p in TAILSCALE_CANDIDATES if p.is_file()), None)


def _entries(res: aqua.Result) -> list[dict]:
    try:
        data = json.loads(res.stdout)
    except (json.JSONDecodeError, TypeError):
        return []
    return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []


def _load_profiles(profiles_path: Path = PROFILES_PATH) -> list[dict]:
    if not profiles_path.exists():
        return []
    try:
        loaded = json.loads(profiles_path.read_text(encoding="utf-8"))
        if isinstance(loaded, list):
            return [item for item in loaded if isinstance(item, dict)]
    except (OSError, json.JSONDecodeError):
        pass
    return []


def _wake_tailscale_peer(name: str) -> None:
    """Best-effort single Tailscale ping to wake an idle/DERP peer before the bridge probes TCP."""
    ts = tailscale_binary()
    if not ts:
        return
    peer = name
    for meta in PRIMARY_DEVICE_DEFAULTS.values():
        if meta["displayName"] == name or meta["udid"] == name:
            peer = meta.get("providerIP") or meta.get("providerHostName") or name
            break
    else:
        for prof in _load_profiles():
            if prof.get("displayName") == name or prof.get("id") == name:
                peer = str(prof.get("providerIP") or prof.get("providerHostName") or name)
                break
    if _tailscale_quiet(ts, ["ping", "-c", "1", "--timeout", "2s", peer], timeout=4):
        return
    # A long-lived relay (DERP) connection can die in one direction: peers reached directly keep
    # working while relay-only peers (iPhone/iPad off the LAN) time out. Reset the relay connections
    # and ping once more.
    _tailscale_quiet(ts, ["debug", "break-derp-conns"], timeout=6)
    time.sleep(DERP_RECONNECT_WAIT_S)
    _tailscale_quiet(ts, ["ping", "-c", "1", "--timeout", "3s", peer], timeout=5)


def _tailscale_quiet(ts: str, args: list[str], timeout: float) -> bool:
    """Run one Tailscale CLI call, discarding output. True only on exit 0."""
    try:
        done = subprocess.run(
            [ts, *args],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


def ensure_preferences(active_ids: list[str] | None = None) -> None:
    """Ensure the bridge tool has tailscaleCLIPath, keepDebuggingOnCellular, and clean wasActiveIDs."""
    if sys.platform != "darwin" or not shutil.which("defaults"):
        return
    ts = tailscale_binary()
    try:
        if ts:
            subprocess.run(
                ["defaults", "write", ROAMRUN_PREFS_DOMAIN, "tailscaleCLIPath", "-string", ts],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        subprocess.run(
            ["defaults", "write", ROAMRUN_PREFS_DOMAIN, "keepDebuggingOnCellular", "-bool", "true"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
        if active_ids is not None:
            clean_ids = [str(i) for i in active_ids if i]
            if clean_ids:
                subprocess.run(
                    ["defaults", "write", ROAMRUN_PREFS_DOMAIN, "wasActiveIDs", "-array", *clean_ids],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                )
    except (OSError, subprocess.TimeoutExpired):
        pass


def profile_for(udid: str | None) -> str | None:
    """Name of the device saved with hardware UDID ``udid``, or None (no bridge tool, no profile)."""
    rr = binary()
    if not rr or not udid:
        return None
    res = aqua.run([rr, "devices", "--json"], timeout=30)
    match = next((d for d in _entries(res) if d.get("udid") == udid), None)
    return (match.get("name") or match.get("id")) if match else None


_CONFLICT_PID_RE = re.compile(r"Another RoamRun process \(pid\s+(\d+)\)\s+is already bridging", re.IGNORECASE)


def _needs_bridge_restart(up_output: str) -> bool:
    """True when ``roamrun up -d`` refused because an existing daemon owns the bridge in a non-ready state."""
    lower = (up_output or "").lower()
    if any(
        tok in lower
        for tok in (
            "roamrun down",
            "already handled by roamrun up",
            "another roamrun process",
            "stop it there first",
            "needs attention",
        )
    ):
        return not any(ok in up_output for ok in ("Ready for Xcode", "Standing aside", "Starting"))
    return False


def _kill_conflicting_roamrun(name: str, up_output: str) -> None:
    """Terminate an orphaned ``RoamRun up <old-id> --detached-child`` when ``profiles.json`` rotated IDs."""
    text = up_output or ""
    log_file = Path(f"~/Library/Logs/RoamRun/{name}.log").expanduser()
    if log_file.is_file():
        try:
            text = f"{text}\n{log_file.read_text(encoding='utf-8', errors='replace')}"
        except OSError:
            pass
    for pid_str in set(_CONFLICT_PID_RE.findall(text)):
        try:
            pid = int(pid_str)
            if pid > 1:
                os.kill(pid, 15)
        except (ValueError, OSError):
            pass


def up(name: str, wait: int = READY_WAIT_S) -> dict:
    """Start the bridge (left running afterwards) and wait until Xcode can use the device.

    ``roamrun up -d`` exits 1 when not Ready within 60 s yet keeps trying in the background, so its exit
    code is ignored; ``roamrun status --wait`` decides (exit 0 = bridged and ready, or standing aside).
    If an existing bridge daemon is stuck in ``Needs attention`` / ``Waiting for device`` on its 10-minute
    retry backoff, ``roamrun up -d`` exits immediately telling the caller to run ``roamrun down`` first;
    we tear down that stale session and start a fresh ``roamrun up -d`` so it probes immediately.
    """
    rr = binary()
    if not rr:
        return {"name": name, "ready": False, "status": "roamrun not installed"}
    up_res = aqua.run([rr, "up", name, "-d"], timeout=UP_TIMEOUT_S)
    up_msg = f"{up_res.stdout or ''}\n{up_res.stderr or ''}"
    if _needs_bridge_restart(up_msg):
        _wake_tailscale_peer(name)
        _kill_conflicting_roamrun(name, up_msg)
        aqua.run([rr, "down", name], timeout=15)
        aqua.run([rr, "up", name, "-d"], timeout=UP_TIMEOUT_S)
    res = aqua.run([rr, "status", name, "--wait", str(wait), "--json"], timeout=wait + 60)
    entries = _entries(res)
    entry = next((e for e in entries if e.get("name") == name), entries[0] if entries else {})
    return {**entry, "name": name, "ready": res.rc == 0}


_SRV_RE = re.compile(
    r"^(?P<instance>[A-Za-z0-9-]+)\._remotepairing\._tcp\s+SRV\s+\d+\s+\d+\s+(?P<port>\d+)\s+(?P<host>[A-Za-z0-9._-]+?)\.?(?:\s*;.*)?$"
)
_TXT_RE = re.compile(
    r"^(?P<instance>[A-Za-z0-9-]+)\._remotepairing\._tcp\s+TXT\s+(?P<kv>.+)$"
)


def _canonical_bonjour_host(host: str) -> str:
    """Normalise ``device-2.local.`` -> ``device.local`` so mDNS collision suffixes still match."""
    h = host.rstrip(".").lower()
    return re.sub(r"-\d+\.local$", ".local", h)


def parse_dns_sd_zone(output: str) -> dict[str, dict]:
    """Parse ``dns-sd -Z _remotepairing._tcp local.`` output keyed by canonical lowercase ``bonjourHost``."""
    srv_by_instance: dict[str, tuple[int, str]] = {}
    txt_by_instance: dict[str, dict[str, str]] = {}
    for raw_line in (output or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue
        m_srv = _SRV_RE.match(line)
        if m_srv:
            srv_by_instance[m_srv.group("instance")] = (
                int(m_srv.group("port")),
                m_srv.group("host").rstrip(".").lower(),
            )
            continue
        m_txt = _TXT_RE.match(line)
        if m_txt:
            kvs: dict[str, str] = {}
            for tok in re.findall(r'"([^"]+)"', m_txt.group("kv")):
                if "=" in tok:
                    k, v = tok.split("=", 1)
                    kvs[k] = v
            if kvs:
                txt_by_instance[m_txt.group("instance")] = kvs

    by_host: dict[str, dict] = {}
    for instance, (port, raw_host) in srv_by_instance.items():
        if raw_host.endswith(".roamrun.local"):
            continue
        host = _canonical_bonjour_host(raw_host)
        txt = txt_by_instance.get(instance) or {}
        identifier = txt.get("identifier") or instance
        auth_tag = txt.get("authTag")
        if not auth_tag:
            continue
        by_host[host] = {
            "id": identifier,
            "instanceName": instance,
            "remotePairingPort": port,
            "bonjourHost": raw_host,
            "txt": {
                "identifier": identifier,
                "authTag": auth_tag,
                "ver": txt.get("ver", "26"),
                "minVer": txt.get("minVer", "8"),
                "flags": txt.get("flags", "0"),
            },
        }
    return by_host


def _nudge_local_mdns() -> list[subprocess.Popen]:
    """Fire non-blocking 1-packet pings to primary ``.local`` hosts to wake idle iOS mDNS responders."""
    if not shutil.which("ping"):
        return []
    procs: list[subprocess.Popen] = []
    for host in PRIMARY_DEVICE_DEFAULTS:
        try:
            procs.append(
                subprocess.Popen(
                    ["ping", "-c", "1", "-t", "1", host],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            )
        except OSError:
            pass
    return procs


def _run_dns_sd_pty(timeout_s: float) -> str:
    master_fd, slave_fd = pty.openpty()
    try:
        proc = subprocess.Popen(
            ["dns-sd", "-Z", "_remotepairing._tcp", "local."],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except OSError:
        os.close(master_fd)
        os.close(slave_fd)
        raise

    os.close(slave_fd)
    buf = bytearray()
    deadline = time.monotonic() + timeout_s
    try:
        while time.monotonic() < deadline:
            rem = max(0.05, deadline - time.monotonic())
            ready_fds, _, _ = select.select([master_fd], [], [], rem)
            if ready_fds:
                try:
                    chunk = os.read(master_fd, 4096)
                    if not chunk:
                        break
                    buf.extend(chunk)
                except OSError:
                    break
        proc.terminate()
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            proc.kill()
        return buf.decode("utf-8", errors="replace").replace("\r\n", "\n")
    finally:
        try:
            os.close(master_fd)
        except OSError:
            pass


def _run_dns_sd_pipe(timeout_s: float) -> str:
    proc = subprocess.Popen(
        ["dns-sd", "-Z", "_remotepairing._tcp", "local."],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        out, _ = proc.communicate(timeout=timeout_s)
        return out or ""
    except subprocess.TimeoutExpired:
        proc.terminate()
        out, _ = proc.communicate(timeout=1.0)
        return out or ""


def _snapshot_dns_sd(timeout_s: float = 3.0) -> str:
    if not shutil.which("dns-sd"):
        return ""
    ping_procs = _nudge_local_mdns()
    try:
        try:
            return _run_dns_sd_pty(timeout_s)
        except OSError:
            return _run_dns_sd_pipe(timeout_s)
    finally:
        for p in ping_procs:
            try:
                p.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                p.kill()


def _find_existing_profile_idx(existing: list[dict], host: str) -> int | None:
    return next(
        (
            i
            for i, p in enumerate(existing)
            if _canonical_bonjour_host(str(p.get("bonjourHost") or "")) == host
            or (
                host in PRIMARY_DEVICE_DEFAULTS
                and p.get("udid") == PRIMARY_DEVICE_DEFAULTS[host]["udid"]
            )
        ),
        None,
    )


def _check_pairing_rejected(prof: dict, status_by_name: dict[str, dict] | None) -> tuple[bool, dict[str, dict] | None]:
    rr = binary()
    if not rr:
        return False, status_by_name

    if status_by_name is None:
        st_res = aqua.run([rr, "status", "--json"], timeout=15)
        status_by_name = {str(e.get("name")): e for e in _entries(st_res) if e.get("name")}

    dev_st = status_by_name.get(str(prof.get("displayName") or "")) or {}
    st_text = f"{dev_st.get('status') or ''} {dev_st.get('detail') or ''}".lower()
    pairing_rejected = "recognize" in st_text or "identity nil" in st_text

    return pairing_rejected, status_by_name


def _should_update_existing_profile(
    prof: dict, record: dict, dns_sd_output: str | None, pairing_rejected: bool
) -> bool:
    endpoint_changed = (
        prof.get("remotePairingPort") != record["remotePairingPort"]
        or prof.get("bonjourHost") != record["bonjourHost"]
        or not (prof.get("txt") or {}).get("authTag")
    )
    if endpoint_changed or pairing_rejected:
        return True

    if dns_sd_output is not None:
        if (
            prof.get("id") != record["id"]
            or prof.get("instanceName") != record["instanceName"]
            or prof.get("txt") != record["txt"]
        ):
            return True
    return False

def _update_existing_profile(
    prof: dict,
    record: dict,
    host: str,
    dns_sd_output: str | None,
    profiles_path: Path,
    activate_changes: bool | None,
) -> str | None:
    old_id = prof.get("id")
    dev_label = str(prof.get("displayName") or host)
    should_stop_old = (
        old_id
        and old_id != record["id"]
        and ((profiles_path == PROFILES_PATH and dns_sd_output is None) if activate_changes is None else activate_changes)
    )
    if should_stop_old:
        rr = binary()
        if rr:
            aqua.run([rr, "down", dev_label], timeout=15)

    prof.update(
        id=record["id"],
        instanceName=record["instanceName"],
        remotePairingPort=record["remotePairingPort"],
        bonjourHost=record["bonjourHost"],
        txt=record["txt"],
    )
    return dev_label


def _process_existing_profile(
    prof: dict,
    record: dict,
    host: str,
    dns_sd_output: str | None,
    profiles_path: Path,
    activate_changes: bool | None,
    status_by_name: dict[str, dict] | None,
) -> tuple[bool, str | None, dict[str, dict] | None]:
    endpoint_changed = (
        prof.get("remotePairingPort") != record["remotePairingPort"]
        or prof.get("bonjourHost") != record["bonjourHost"]
        or not (prof.get("txt") or {}).get("authTag")
    )

    pairing_rejected = False
    if not endpoint_changed and dns_sd_output is None:
        pairing_rejected, status_by_name = _check_pairing_rejected(prof, status_by_name)

    if _should_update_existing_profile(prof, record, dns_sd_output, pairing_rejected):
        dev_label = _update_existing_profile(prof, record, host, dns_sd_output, profiles_path, activate_changes)
        return True, dev_label, status_by_name

    return False, None, status_by_name


def _process_new_profile(host: str, record: dict) -> tuple[dict | None, str | None]:
    if host in PRIMARY_DEVICE_DEFAULTS:
        defaults = PRIMARY_DEVICE_DEFAULTS[host]
        new_prof = {
            "id": record["id"],
            "displayName": defaults["displayName"],
            "instanceName": record["instanceName"],
            "serviceType": "_remotepairing._tcp",
            "domain": "local",
            "remotePairingPort": record["remotePairingPort"],
            "bonjourHost": record["bonjourHost"] or defaults["bonjourHost"],
            "txt": record["txt"],
            "providerID": defaults["providerID"],
            "providerHostName": defaults["providerHostName"],
            "providerIP": defaults["providerIP"],
            "udid": defaults["udid"],
            "deviceType": defaults["deviceType"],
        }
        return new_prof, defaults["displayName"]
    return None, None


def _save_and_activate_profiles(
    existing: list[dict],
    profiles_path: Path,
    dns_sd_output: str | None,
    activate_changes: bool | None,
    updated_names: list[str],
) -> None:
    profiles_path.parent.mkdir(parents=True, exist_ok=True)
    profiles_path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")

    should_activate = (profiles_path == PROFILES_PATH and dns_sd_output is None) if activate_changes is None else activate_changes
    if should_activate:
        ensure_preferences([str(p.get("id")) for p in existing if p.get("id")])
        rr = binary()
        if rr:
            for dev_name in updated_names:
                aqua.run([rr, "down", dev_name], timeout=15)
                aqua.run([rr, "up", dev_name, "-d"], timeout=UP_TIMEOUT_S)


def sync_bonjour_profiles(
    profiles_path: Path = PROFILES_PATH,
    dns_sd_output: str | None = None,
    *,
    activate_changes: bool | None = None,
) -> list[str]:
    """Refresh the bridge tool's ``profiles.json`` from live ``_remotepairing._tcp`` Bonjour advertisements.

    iOS periodically rotates a device's RemotePairing ``identifier`` and ``authTag``. Whenever a
    known device is connected over USB-C or local Wi-Fi and advertises ``<device>.local``, this
    updates (or adds) its profile so subsequent off-LAN / AP-isolated Tailscale bridges
    never fail due to stale Bonjour credentials.
    """
    raw = _snapshot_dns_sd() if dns_sd_output is None else dns_sd_output
    discovered = parse_dns_sd_zone(raw)
    if not discovered:
        return []

    existing = _load_profiles(profiles_path)
    updated_names: list[str] = []
    changed = False
    status_by_name: dict[str, dict] | None = None

    for host, record in discovered.items():
        idx = _find_existing_profile_idx(existing, host)
        if idx is not None:
            prof = dict(existing[idx])
            updated, dev_label, status_by_name = _process_existing_profile(
                prof, record, host, dns_sd_output, profiles_path, activate_changes, status_by_name
            )
            if updated:
                existing[idx] = prof
                changed = True
                if dev_label:
                    updated_names.append(dev_label)
        else:
            new_prof, dev_label = _process_new_profile(host, record)
            if new_prof:
                existing.append(new_prof)
                changed = True
                if dev_label:
                    updated_names.append(dev_label)

    if changed:
        _save_and_activate_profiles(
            existing, profiles_path, dns_sd_output, activate_changes, updated_names
        )

    return updated_names


def _build_configured_profiles(
    profiles: list[dict],
) -> tuple[list[dict], list[dict]]:
    configured_by_udid = {str(p.get("udid")): p for p in profiles if p.get("udid")}
    configured_profiles = []
    missing_profiles = []
    for host, meta in PRIMARY_DEVICE_DEFAULTS.items():
        prof = configured_by_udid.get(meta["udid"])
        if prof:
            configured_profiles.append(
                {
                    "name": prof.get("displayName") or meta["displayName"],
                    "udid": meta["udid"],
                    "id": prof.get("id"),
                    "bonjourHost": prof.get("bonjourHost") or host,
                    "providerIP": prof.get("providerIP") or meta["providerIP"],
                    "remotePairingPort": prof.get("remotePairingPort"),
                }
            )
        else:
            missing_profiles.append(
                {
                    "name": meta["displayName"],
                    "udid": meta["udid"],
                    "bonjourHost": host,
                    "providerIP": meta["providerIP"],
                    "deviceType": meta["deviceType"],
                }
            )
    return configured_profiles, missing_profiles


def _check_and_start_bridges(
    configured_profiles: list[dict],
    wait: int,
) -> dict[str, dict]:
    rr = binary()
    bridges: dict[str, dict] = {}
    if not rr:
        return bridges

    status_res = aqua.run([rr, "status", "--json"], timeout=30)
    current_by_name = {str(e.get("name")): e for e in _entries(status_res) if e.get("name")}

    for item in configured_profiles:
        name = str(item["name"])
        cur = current_by_name.get(name) or {}
        if cur.get("ready"):
            state = {**cur, "name": name, "ready": True}
        else:
            _wake_tailscale_peer(name)
            state = up(name, wait=wait)
        doc_res = aqua.run([rr, "doctor", name, "--json"], timeout=30)
        doc_entries = _entries(doc_res)
        doc = next((d for d in doc_entries if d.get("name") == name), doc_entries[0] if doc_entries else {})
        bridges[name] = {
            "ready": bool(state.get("ready")),
            "status": state.get("status"),
            "state": state.get("state"),
            "detail": state.get("detail"),
            "network": state.get("network"),
            "vpnAddress": state.get("vpnAddress") or item["providerIP"],
            "doctor": doc.get("checks") if isinstance(doc, dict) else None,
        }
    return bridges


def ensure_all(
    profiles_path: Path = PROFILES_PATH,
    *,
    wait: int = 20,
) -> dict:
    """Sync local Bonjour profiles, configure bridge preferences, and ensure bridges are running."""
    updated = sync_bonjour_profiles(profiles_path=profiles_path)
    profiles = _load_profiles(profiles_path)
    if profiles_path == PROFILES_PATH:
        ensure_preferences([str(p.get("id")) for p in profiles if p.get("id")])

    configured_profiles, missing_profiles = _build_configured_profiles(profiles)
    bridges = _check_and_start_bridges(configured_profiles, wait)

    all_ready = (
        not missing_profiles
        and bool(configured_profiles)
        and all(bridges.get(str(p["name"]), {}).get("ready") for p in configured_profiles)
    )
    return {
        "roamrun_installed": bool(binary()),
        "updated_profiles": updated,
        "configured_profiles": configured_profiles,
        "missing_profiles": missing_profiles,
        "bridges": bridges,
        "all_ready": all_ready,
    }


def _bridge_target(args) -> str:
    """The requested UDID, or the built-in device whose kind matches ``--kind``."""
    target_udid = args.udid.strip()
    if not target_udid and args.kind.strip():
        kind_lower = args.kind.strip().lower()
        for meta in PRIMARY_DEVICE_DEFAULTS.values():
            if kind_lower in meta["deviceType"].lower():
                target_udid = meta["udid"]
                break
    return target_udid


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync bridge Bonjour profiles and bring up the tailnet bridge.")
    parser.add_argument("--sync-only", action="store_true", help="Only sync live _remotepairing._tcp records.")
    parser.add_argument(
        "--ensure-all",
        action="store_true",
        help="Sync Bonjour profiles, configure bridge preferences, and ensure all saved bridges are active.",
    )
    parser.add_argument("--udid", default="", help="Hardware UDID to bridge.")
    parser.add_argument("--kind", default="", help="Device kind fallback (iphone or ipad) when UDID is not pinned.")
    parser.add_argument("--wait", type=int, default=25, help="Seconds to wait for Ready state.")
    args = parser.parse_args(argv)

    if args.ensure_all:
        summary = ensure_all(wait=args.wait)
        print(json.dumps(summary, indent=2))
        return 0

    sync_bonjour_profiles()
    if args.sync_only:
        return 0

    target_udid = _bridge_target(args)

    if not binary():
        print("bridge: roamrun not installed", file=sys.stderr)
        return 1

    prof = profile_for(target_udid)
    if not prof:
        print(
            f"bridge: no saved profile for {target_udid or '(unspecified)'} "
            "(pair once on this Mac's LAN or USB, then rerun)",
            file=sys.stderr,
        )
        return 1
    state = up(prof, wait=args.wait)
    if state.get("ready"):
        return 0
    detail = " / ".join(str(state[key]) for key in ("status", "detail") if state.get(key)) or "status unavailable"
    print(
        f"bridge: {prof} not Ready after {args.wait}s: {' '.join(str(detail).splitlines())}",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
