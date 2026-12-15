"""Admission control for heavy Apple work so builds and simulators cannot take the Mac off the tailnet.

- ``heavy(what)``: wait while the host is hot (load, memory pressure, or the host guard holding builds
  paused), then take the machine-wide build slot. Take it innermost, after sim/device/derived locks,
  and hold no other lock acquisition inside it, so lock order cannot deadlock. Slot waiters are
  served first-come first-served (device work first) and print who holds the slot while waiting.
- ``xcodebuild(cmd)``: add ``-jobs N`` when the caller did not choose one.
- ``wrap(cmd)``: run under a utility QoS clamp so sshd, Tailscale and WindowServer win the CPU.
- ``room_for_sim(udid)``: cap booted simulators; idle (unlocked) ones are shut down to make room.

Overrides: ``KIT_APPLE_BUILD_JOBS``, ``KIT_APPLE_BUILD_SLOTS`` (default 1),
``KIT_APPLE_MAX_SIMS`` (default 2: an iPhone and its paired watch), ``KIT_APPLE_ADMIT_WAIT`` (s).
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import sys
import time
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path

from apple_kit import hostguard, locks
from apple_kit.receipt import BlockedError

ADMIT_LOAD = 3.0  # x cores: refuse to start new heavy work above this 1-minute load
POLL = 15
STALE_GUARD_S = 120
DEVICE_PENDING_TTL_S = 900.0
_FALLBACK_MIN_FREE_GIB = 30.0


def _default_min_free_gib() -> float:
    return _FALLBACK_MIN_FREE_GIB


def _resolve_min_free_gib() -> float:
    raw = os.environ.get("KIT_APPLE_MIN_FREE_GIB")
    if raw is not None:
        return float(raw)
    return _default_min_free_gib()


MIN_FREE_GIB = _resolve_min_free_gib()
DISK_PATH = Path(os.environ.get("KIT_APPLE_DISK_PATH", "/"))
PENDING_PATH: Path | None = None
BUILD_RE = re.compile(r"(^|[\s/;&|(])(xcodebuild|swift build|swift test|xcodegen)\b")


def _pending_file() -> Path:
    return PENDING_PATH if PENDING_PATH is not None else (locks.LOCK_DIR / "device-pending.json")


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False



def _read_raw_pending_markers(path: Path):
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _extract_items_from_raw(raw) -> tuple[list[dict], bool]:
    items: list[dict] = []
    dirty = False
    if isinstance(raw, dict):
        if isinstance(raw.get("markers"), list):
            items = [m for m in raw["markers"] if isinstance(m, dict)]
        elif isinstance(raw.get("waiters"), dict):
            items = [m for m in raw["waiters"].values() if isinstance(m, dict)]
        elif raw.get("pid") or raw.get("what"):
            items = [raw]
            dirty = True
    return items, dirty


def _process_item_for_active(item: dict, ts: float) -> tuple[dict | None, bool]:
    try:
        expires_at = float(item.get("expires_at") or (float(item.get("created_at") or ts) + DEVICE_PENDING_TTL_S))
        pid = int(item.get("pid") or 0)
    except (TypeError, ValueError):
        return None, True
    if expires_at <= ts:
        return None, True
    if pid > 0 and not _pid_alive(pid):
        return None, True
    norm_item = dict(item)
    norm_item.setdefault("id", str(pid or uuid.uuid4().hex[:12]))
    norm_item["expires_at"] = expires_at
    return norm_item, False


def _load_pending_markers(now: float | None = None, *, prune_disk: bool = False) -> list[dict]:
    ts = time.time() if now is None else now
    raw = _read_raw_pending_markers(_pending_file())
    if raw is None:
        return []

    items, extracted_dirty = _extract_items_from_raw(raw)

    active: list[dict] = []
    items_dirty = False
    for item in items:
        norm_item, item_dirty = _process_item_for_active(item, ts)
        if item_dirty:
            items_dirty = True
        if norm_item is not None:
            active.append(norm_item)

    active.sort(key=lambda m: float(m.get("created_at") or 0.0))

    if prune_disk and (extracted_dirty or items_dirty):
        try:
            with locks.hold("pending:device", timeout=1):
                _save_pending_markers(active)
        except Exception:
            pass

    return active


def _save_pending_markers(markers: list[dict]) -> None:
    path = _pending_file()
    if not markers:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    waiters = {str(m.get("pid") or m.get("id")): m for m in markers if isinstance(m, dict)}
    payload = {
        "markers": markers,
        "waiters": waiters,
        "updated_at": time.time(),
    }
    tmp = path.with_suffix(f".tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def mark_device_pending(
    what: str,
    *,
    ttl_s: float = DEVICE_PENDING_TTL_S,
    pid: int | None = None,
) -> str:
    """Publish a pending physical-device priority marker so simulator loops yield."""
    now = time.time()
    effective_pid = os.getpid() if pid is None else int(pid)
    marker_id = uuid.uuid4().hex[:12]
    entry = {
        "id": marker_id,
        "what": what,
        "pid": effective_pid,
        "created_at": now,
        "expires_at": now + max(1.0, float(ttl_s)),
    }
    with locks.hold("pending:device", timeout=5):
        markers = _load_pending_markers(now=now)
        markers.append(entry)
        _save_pending_markers(markers)
    return marker_id


def clear_device_pending(
    marker_id: str | None = None,
    *,
    expected_pid: int | None = None,
) -> None:
    """Clear a specific pending physical-device marker (or PID's markers, or all when both are None)."""
    try:
        with locks.hold("pending:device", timeout=5):
            if marker_id is None and expected_pid is None:
                _save_pending_markers([])
                return
            markers = _load_pending_markers()
            kept: list[dict] = []
            for m in markers:
                if marker_id is not None and m.get("id") == marker_id:
                    continue
                if expected_pid is not None and int(m.get("pid") or 0) == int(expected_pid):
                    continue
                kept.append(m)
            _save_pending_markers(kept)
    except Exception:
        pass


def device_pending() -> dict | None:
    """Return the oldest active physical-device pending marker, or None."""
    markers = _load_pending_markers(prune_disk=True)
    return markers[0] if markers else None


def yield_if_device_pending(what: str = "simulator") -> None:
    """Raise BlockedError when a physical-device build is waiting for host resources."""
    pending = device_pending()
    if pending is not None:
        raise BlockedError(
            f"device_priority_yield: {what} yielded to pending physical-device work ({pending.get('what', 'device')})"
        )


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default)))
    except ValueError:
        return default


def mem_gb() -> float:
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**30
    except (ValueError, OSError):
        return 16.0


def build_jobs() -> int:
    """Parallel build tasks: about one per 6 GB of RAM, at most cores-2 (24 GB / 8 cores -> 4)."""
    return _env_int("KIT_APPLE_BUILD_JOBS", max(2, min(hostguard.NCPU - 2, int(mem_gb() // 6))))


def _measure_free_gib(disk_path: Path) -> float:
    st = os.statvfs(str(disk_path))
    return (st.f_bavail * st.f_frsize) / (1024**3)


def _disk_busy_reason() -> str | None:
    try:
        free_gib = _measure_free_gib(DISK_PATH)
    except OSError as exc:
        return f"disk space unreadable ({exc})"
    if free_gib >= MIN_FREE_GIB:
        return None
    try:
        free_gib = _measure_free_gib(DISK_PATH)
    except OSError as exc:
        return f"disk space unreadable ({exc})"
    if free_gib < MIN_FREE_GIB:
        return f"disk free={free_gib:.1f} GiB < {MIN_FREE_GIB:g} GiB floor"
    return None


def busy_reason() -> str | None:
    """Why new heavy work should wait, or None when the host has headroom."""
    s = hostguard.sample()
    if s["load1"] >= ADMIT_LOAD * s["ncpu"]:
        return f"load1={s['load1']} >= {ADMIT_LOAD * s['ncpu']:g}"
    if s["pressure"] == "critical":
        return "memory pressure critical"
    g = hostguard.read_state()
    if g.get("paused") and time.time() - g.get("updated", 0) < STALE_GUARD_S:
        return f"host guard has {len(g['paused'])} build processes paused"
    disk_msg = _disk_busy_reason()
    if disk_msg is not None:
        return disk_msg
    return None


NOTICE_EVERY = 60


def _say_waiting(reason: str, elapsed: float, wait: float) -> None:
    """One stderr progress line, so a caller watching a quiet verb knows it is queued, not hung."""
    print(f"[apple] waiting for the Mac: {reason} ({elapsed:.0f}s of {wait:.0f}s; "
          "exits 2 blocked host_overloaded at the limit)", file=sys.stderr, flush=True)


def admit(what: str, wait: float | None = None) -> float:
    """Block until the host has headroom; return seconds waited. BlockedError after ``wait``."""
    wait = float(os.environ.get("KIT_APPLE_ADMIT_WAIT", 600)) if wait is None else wait
    start = time.monotonic()
    is_device_work = what.startswith("device ")
    admit_marker: str | None = None
    last_notice: float | None = None
    try:
        while (reason := busy_reason()) is not None:
            elapsed = time.monotonic() - start
            if last_notice is None or elapsed - last_notice >= NOTICE_EVERY:
                _say_waiting(reason, elapsed, wait)
                last_notice = elapsed
            if is_device_work and admit_marker is None:
                admit_marker = mark_device_pending(what, ttl_s=max(wait, 60.0))
            if time.monotonic() - start >= wait:
                raise BlockedError(f"host_overloaded: {what} not started after {wait:.0f}s: {reason}")
            time.sleep(POLL)
        return time.monotonic() - start
    finally:
        if admit_marker is not None:
            clear_device_pending(admit_marker)


@contextmanager
def heavy(what: str, timeout: float = 3600):
    """Admission plus one of ``KIT_APPLE_BUILD_SLOTS`` machine-wide build slots."""
    waited = admit(what)
    with ExitStack() as stack:
        slot = _take_slot(stack, what, timeout)
        yield {"slot": slot, "admit_wait_s": round(waited, 1)}


# --- build slot queue ---------------------------------------------------------------------------
# Waiters for the build slot queue first-come first-served. Before this, every waiter polled the
# slot lock every 2 s and a newcomer tried it at once, so a waiting build (e.g. the OTA worker's
# companion Mac deploy) lost the slot to agent builds that arrived later and was starved until its
# watchdog killed it. A waiter writes a ticket; only the oldest ``slots`` live tickets may try the
# lock. Device work queues ahead of everything else (the same priority as the device marker).
# A waiter holds an exclusive flock on its own ticket for the whole wait. The kernel drops it when
# the process dies (a watchdog SIGKILL skips ``finally``), so an unlocked ticket is an abandoned
# one and is pruned. Unlike a pid check this cannot be fooled by pid reuse.
SLOT_POLL = 2.0


def _queue_dir() -> Path:
    return locks.LOCK_DIR / "build-slot-queue"


def _enqueue(what: str) -> tuple[Path, int]:
    """Create and lock this waiter's ticket; return (path, fd). Closing the fd abandons it."""
    queue = _queue_dir()
    queue.mkdir(parents=True, exist_ok=True)
    klass = 0 if what.startswith("device ") else 1
    name = f"{klass}-{time.time_ns():020d}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    tmp = queue / f".{name}.tmp"
    fd = os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)  # held before the ticket is visible
        os.write(fd, json.dumps({"pid": os.getpid(), "what": what}).encode())
        ticket = queue / f"{name}.ticket"
        os.replace(tmp, ticket)
    except BaseException:
        os.close(fd)
        tmp.unlink(missing_ok=True)
        raise
    return ticket, fd


def _ticket_abandoned(ticket: Path) -> bool:
    try:
        fd = os.open(ticket, os.O_RDONLY)
    except OSError:
        return True  # already removed by its owner
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return False  # its waiter is alive and holds it
    finally:
        os.close(fd)  # also releases the probe lock
    return True


def _live_tickets() -> list[Path]:
    """Queued tickets in service order; prunes tickets whose waiter is gone."""
    live = []
    for ticket in sorted(_queue_dir().glob("*.ticket")):
        if _ticket_abandoned(ticket):
            ticket.unlink(missing_ok=True)
            continue
        live.append(ticket)
    return live


def _waiters_ahead(ticket: Path) -> int:
    live = _live_tickets()
    return live.index(ticket) if ticket in live else 0


def _try_slots(stack: ExitStack, what: str, slots: int) -> int | None:
    for i in range(slots):
        try:
            stack.enter_context(locks.hold(f"host:build-slot-{i}", timeout=0, note=what))
            return i
        except locks.LockTimeout:
            continue
    return None


def _slot_holders(slots: int) -> str:
    return "; ".join(locks.holder(f"host:build-slot-{i}") for i in range(slots))


def _say_slot_wait(what: str, reason: str, elapsed: float, timeout: float) -> None:
    print(f"[apple] {what} waiting for a build slot: {reason} ({elapsed:.0f}s of {timeout:.0f}s; "
          "exits 2 blocked build_slot_busy at the limit)", file=sys.stderr, flush=True)


def _slot_attempt(stack: ExitStack, what: str, slots: int, ticket: Path) -> tuple[int | None, str]:
    """One pass: (slot, "") when taken, else (None, why this waiter is still waiting)."""
    if not what.startswith("device ") and device_pending() is not None:
        return None, "deferred for physical device"
    ahead = _waiters_ahead(ticket)
    if ahead >= slots:
        return None, f"{ahead} earlier waiter(s) queued; held by {_slot_holders(slots)}"
    slot = _try_slots(stack, what, slots)
    return (slot, "") if slot is not None else (None, f"held by {_slot_holders(slots)}")


def _take_slot(stack: ExitStack, what: str, timeout: float) -> int:
    slots = _env_int("KIT_APPLE_BUILD_SLOTS", 1)
    start = time.monotonic()
    is_device_work = what.startswith("device ")
    marker_id: str | None = None
    last_notice: float | None = None
    ticket, ticket_fd = _enqueue(what)
    try:
        while True:
            slot, why = _slot_attempt(stack, what, slots, ticket)
            if slot is not None:
                return slot
            if is_device_work and marker_id is None:
                marker_id = mark_device_pending(what, ttl_s=max(timeout, 60.0))
            elapsed = time.monotonic() - start
            if elapsed >= timeout:
                suffix = "(deferred for physical device)" if why.startswith("deferred") else f"for a build slot: {why}"
                raise BlockedError(f"build_slot_busy: {what} waited {timeout:.0f}s {suffix}")
            if last_notice is None or elapsed - last_notice >= NOTICE_EVERY:
                _say_slot_wait(what, why, elapsed, timeout)
                last_notice = elapsed
            time.sleep(SLOT_POLL)
    finally:
        ticket.unlink(missing_ok=True)
        os.close(ticket_fd)
        if marker_id is not None:
            clear_device_pending(marker_id)


def wrap(cmd: list[str]) -> list[str]:
    """Utility QoS clamp, inherited by children. Not DARWIN_BG: DarkWake suspends background work."""
    return ["/usr/sbin/taskpolicy", "-c", "utility", *cmd] if os.path.exists("/usr/sbin/taskpolicy") else cmd


def xcodebuild(cmd: list[str]) -> list[str]:
    """``cmd`` with ``-jobs`` added before the first action when the caller set none."""
    if not cmd or os.path.basename(cmd[0]) != "xcodebuild" or "-jobs" in cmd:
        return cmd
    return [cmd[0], "-jobs", str(build_jobs()), *cmd[1:]]


def is_build(cmd: list[str]) -> bool:
    """True when an ``exec`` command line runs a build (directly or inside ``bash -c``)."""
    return bool(BUILD_RE.search(" ".join(cmd)))


def room_for_sim(udid: str, booted: list[str], shutdown) -> list[str]:
    """Shut down idle booted simulators until ``udid`` fits under the cap; return those stopped.

    ``booted``: udids currently booted. ``shutdown(udid)`` stops one. A simulator whose ``sim:`` lock
    is held is in use and is never stopped; if the cap still cannot be met, raise BlockedError.
    """
    cap = _env_int("KIT_APPLE_MAX_SIMS", 2)
    others = [u for u in booted if u != udid]
    need = len(others) + 1 - cap
    stopped = []
    for other in others:
        if need <= 0:
            break
        try:
            with locks.hold(f"sim:{other}", timeout=0):
                shutdown(other)
        except locks.LockTimeout:
            continue
        stopped.append(other)
        need -= 1
    if need > 0:
        raise BlockedError(f"sim_cap: {len(others)} other simulators booted and in use "
                           f"(KIT_APPLE_MAX_SIMS={cap})")
    return stopped


def register(sub) -> None:
    p = sub.add_parser("host", help="host protection: admission state and the host-guard LaunchAgent")
    p.add_argument("verb", choices=["status", "install-guard", "uninstall-guard"])
    p.set_defaults(handler=_cli)


def _cli(args):
    from apple_kit.receipt import Receipt

    r = Receipt(command=f"host {args.verb}")
    if args.verb == "install-guard":
        with r.stage("install-guard") as st:
            st.data = hostguard.install()
            if not st.data["installed"]:
                raise RuntimeError(f"launchctl bootstrap failed: {st.data['stderr']}")
            st.detail = st.data["plist"]
    elif args.verb == "uninstall-guard":
        with r.stage("uninstall-guard") as st:
            hostguard.uninstall()
    with r.stage("status") as st:
        g = hostguard.read_state()
        fresh = bool(g) and time.time() - g.get("updated", 0) < STALE_GUARD_S
        st.data = {"sample": hostguard.sample(), "busy": busy_reason(), "build_jobs": build_jobs(),
                   "build_slots": _env_int("KIT_APPLE_BUILD_SLOTS", 1),
                   "max_sims": _env_int("KIT_APPLE_MAX_SIMS", 2), "guard": g, "guard_running": fresh,
                   "device_pending": device_pending()}
        s = st.data["sample"]
        st.detail = (f"load1={s['load1']}/{s['ncpu']} cores, pressure={s['pressure']}, "
                     f"{'busy: ' + st.data['busy'] if st.data['busy'] else 'admitting'}, "
                     f"guard {'running' if fresh else 'NOT running'}, jobs={st.data['build_jobs']}")
    return r
