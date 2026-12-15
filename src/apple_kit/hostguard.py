#!/usr/bin/env python3
"""Host guard: keep the Mac reachable while builds and simulators run (LaunchAgent ``dev.applekit.hostguard``).

Self-contained and stdlib-only; ``install()`` copies this file out of the checkout like the broker.
Every ``INTERVAL`` seconds it samples the 1-minute load average and the kernel memory-pressure level.

- hot (load >= HOT x cores, or pressure critical) for ``PAUSE_AFTER`` s: SIGSTOP build processes
  (xcodebuild, XCBBuildService, swift-frontend, clang, ld ...);
- still hot ``SIMS_AFTER`` s into the episode: ``simctl shutdown all`` and kill orphaned simulator processes;
- still hot ``KILL_AFTER`` s into the episode: SIGKILL the paused builds;
- calm (load <= CALM x cores, pressure below critical) for ``RESUME_AFTER`` s: SIGCONT what it paused.

Independently, simulator processes left running after their simulator stopped (no ``launchd_sim``
alive) are killed. State is written to ``STATE_PATH`` so ``governor.admit`` can hold new heavy work
while the host is hot. A restart resumes anything the previous instance left paused.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import json
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

LABEL = "dev.applekit.hostguard"
HOME = Path("~/Library/Application Support/apple-kit").expanduser()
PLIST = Path(f"~/Library/LaunchAgents/{LABEL}.plist").expanduser()
STATE_PATH = Path("~/Library/Caches/apple-kit/hostguard.json").expanduser()
LOG_PATH = Path("~/Library/Logs/apple-kit/hostguard.log").expanduser()

NCPU = os.cpu_count() or 8
HOT = float(os.environ.get("KIT_HOSTGUARD_HOT", "5"))  # x cores
CALM = float(os.environ.get("KIT_HOSTGUARD_CALM", "2"))  # x cores
INTERVAL = 10
PAUSE_AFTER, SIMS_AFTER, KILL_AFTER, RESUME_AFTER = 30, 180, 900, 60
ORPHAN_EVERY = 60

BUILD_NAMES = frozenset({
    "xcodebuild", "XCBBuildService", "SWBBuildService", "swift-frontend", "swift-driver", "swiftc",
    "swift-build", "clang", "clang++", "ld", "ld64", "ibtool", "actool", "momc", "xcodegen",
})
SIM_PATH = "/Library/Developer/CoreSimulator/"  # devices and runtime volumes, not the host framework
PRESSURE = {1: "normal", 2: "warn", 4: "critical"}

_libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
try:  # macOS only; elsewhere (Linux CI) the module still imports and processes() is empty
    _libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
except OSError:
    _libproc = None


# --- sampling -----------------------------------------------------------------------------------

def pressure_level() -> int:
    """``kern.memorystatus_vm_pressure_level``: 1 normal, 2 warn, 4 critical (0 if unreadable)."""
    if not hasattr(_libc, "sysctlbyname"):
        return 0
    val, size = ctypes.c_int(0), ctypes.c_size_t(ctypes.sizeof(ctypes.c_int))
    if _libc.sysctlbyname(b"kern.memorystatus_vm_pressure_level", ctypes.byref(val), ctypes.byref(size), None, 0):
        return 0
    return val.value


def sample() -> dict:
    load1 = os.getloadavg()[0]
    level = pressure_level()
    return {"load1": round(load1, 1), "ncpu": NCPU, "pressure": PRESSURE.get(level, str(level)),
            "hot": load1 >= HOT * NCPU or level >= 4, "calm": load1 <= CALM * NCPU and level < 4}


def read_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text())
    except (OSError, ValueError):
        return {}


# --- processes (libproc: no fork while the host is thrashing) -----------------------------------

def _pids() -> list[int]:
    n = _libproc.proc_listallpids(None, 0)
    buf = (ctypes.c_int * (n + 64))()
    n = _libproc.proc_listallpids(buf, ctypes.sizeof(buf))
    return [p for p in buf[:max(n, 0)] if p > 0]


def _path(pid: int) -> str:
    buf = ctypes.create_string_buffer(4096)
    return buf.value.decode(errors="replace") if _libproc.proc_pidpath(pid, buf, 4096) > 0 else ""


def _ppid(pid: int) -> int:
    info = ctypes.create_string_buffer(136)  # struct proc_bsdinfo; pbi_ppid at offset 16
    if _libproc.proc_pidinfo(pid, 3, ctypes.c_uint64(0), info, 136) < 136:  # PROC_PIDTBSDINFO
        return -1
    return int.from_bytes(info.raw[16:20], "little")


def processes() -> list[tuple[int, int, str]]:
    """``(pid, ppid, path)`` for this user's visible processes."""
    if _libproc is None:
        return []
    me = os.getpid()
    return [(p, _ppid(p), path) for p in _pids() if p != me and (path := _path(p))]


def build_pids(procs) -> list[int]:
    return [p for p, _, path in procs if os.path.basename(path) in BUILD_NAMES]


def orphan_sim_pids(procs) -> list[int]:
    """Simulator-resident processes when no simulator is running (no ``launchd_sim``)."""
    if any(os.path.basename(path) == "launchd_sim" for _, _, path in procs):
        return []
    return [p for p, _, path in procs if SIM_PATH in path]


def _signal(pids, sig) -> list[int]:
    done = []
    for pid in pids:
        try:
            os.kill(pid, sig)
            done.append(pid)
        except (ProcessLookupError, PermissionError):
            pass
    return done


# --- guard loop ---------------------------------------------------------------------------------

def log(msg: str) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG_PATH, "a") as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")


class Guard:
    def __init__(self):
        prev = read_state()
        self.paused: list[int] = []
        self.hot_since = self.calm_since = None
        self.sims_done = self.killed = False
        self.last_orphan_check = 0.0
        if prev.get("paused"):
            log(f"start: resuming {len(_signal(prev['paused'], signal.SIGCONT))} pids left paused by previous run")

    def tick(self, now: float, s: dict, procs=None) -> list[str]:
        """Advance the state machine one sample; return the actions taken (for logs and tests)."""
        actions: list[str] = []
        if s["hot"]:
            self._handle_hot(now, procs, actions)
        else:
            self._handle_calm(now, s, actions)

        self._handle_orphans(now, procs, actions)
        return actions

    def _handle_hot(self, now: float, procs, actions: list[str]) -> None:
        self.calm_since = None
        if self.hot_since is None:
            self.hot_since = now
        hot_for = now - self.hot_since

        if hot_for >= PAUSE_AFTER:
            self._pause_fresh_builds(procs, actions)
        if hot_for >= SIMS_AFTER and not self.sims_done:
            self.sims_done = True
            actions.append(self._stop_sims())
        if hot_for >= KILL_AFTER and self.paused and not self.killed:
            self._kill_paused_builds(procs, actions)

    def _pause_fresh_builds(self, procs, actions: list[str]) -> None:
        procs = procs if procs is not None else processes()
        fresh = [p for p in build_pids(procs) if p not in self.paused]
        if fresh:
            self.paused += _signal(fresh, signal.SIGSTOP)
            actions.append(f"paused {len(fresh)} build processes")

    def _kill_paused_builds(self, procs, actions: list[str]) -> None:
        self.killed = True
        procs = procs if procs is not None else processes()
        still = set(build_pids(procs))
        victims = [p for p in self.paused if p in still]
        actions.append(f"killed {len(_signal(victims, signal.SIGKILL))} paused build processes")
        self.paused = []

    def _handle_calm(self, now: float, s: dict, actions: list[str]) -> None:
        if not s["calm"]:
            self.calm_since = None
        elif self.calm_since is None:
            self.calm_since = now

        if self.calm_since is not None and now - self.calm_since >= RESUME_AFTER:
            if self.paused:
                actions.append(f"resumed {len(_signal(self.paused, signal.SIGCONT))} build processes")
                self.paused = []
            self.hot_since, self.sims_done, self.killed = None, False, False

    def _handle_orphans(self, now: float, procs, actions: list[str]) -> None:
        if now - self.last_orphan_check >= ORPHAN_EVERY:
            self.last_orphan_check = now
            procs = procs if procs is not None else processes()
            orphans = orphan_sim_pids(procs)
            if orphans:
                names = sorted({os.path.basename(path) for p, _, path in procs if p in orphans})
                actions.append(f"killed {len(_signal(orphans, signal.SIGKILL))} orphaned simulator processes "
                               f"({', '.join(names[:8])})")

    def _stop_sims(self) -> str:
        try:
            # Bounded wait: reap the child so xcrun never lingers as a <defunct> zombie.
            subprocess.run(["/usr/bin/xcrun", "simctl", "shutdown", "all"], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=15, check=False)
            return "requested simctl shutdown all"
        except Exception as exc:
            return f"simctl shutdown failed: {exc}"

    def write(self, s: dict) -> None:
        state = {**s, "paused": self.paused, "hot_since": self.hot_since, "updated": time.time(),
                 "pid": os.getpid()}
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        tmp.replace(STATE_PATH)


def run_forever() -> None:
    guard = Guard()
    log(f"start pid={os.getpid()} ncpu={NCPU} hot>={HOT * NCPU:g} calm<={CALM * NCPU:g}")

    def _stop(*_):
        if guard.paused:
            log(f"stop: resuming {len(_signal(guard.paused, signal.SIGCONT))} paused pids")
        guard.paused = []
        guard.write(sample())
        sys.exit(0)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    while True:
        s = sample()
        for action in guard.tick(time.monotonic(), s):
            log(f"{action} (load1={s['load1']} pressure={s['pressure']})")
        guard.write(s)
        time.sleep(INTERVAL)


# --- install ------------------------------------------------------------------------------------

def install(python: str = sys.executable) -> dict:
    """Copy this file out of the checkout and (re)load the LaunchAgent in gui/<uid>. Idempotent."""
    HOME.mkdir(parents=True, exist_ok=True)
    dst = HOME / "hostguard.py"
    shutil.copy2(Path(__file__).resolve(), dst)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    plist = {"Label": LABEL, "ProgramArguments": [python, str(dst)], "RunAtLoad": True, "KeepAlive": True,
             "ProcessType": "Interactive", "StandardOutPath": str(LOG_PATH), "StandardErrorPath": str(LOG_PATH)}
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    with open(PLIST, "wb") as f:
        plistlib.dump(plist, f)
    gui = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{gui}/{LABEL}"], capture_output=True, timeout=30)
    time.sleep(0.5)
    b = subprocess.run(["launchctl", "bootstrap", gui, str(PLIST)], capture_output=True, text=True, timeout=30)
    if b.returncode != 0:
        # No Aqua domain (or a refused bootstrap) is a missing precondition, not a failure: the
        # caller's receipt stage must block (exit 2) instead of reporting a plain failure (exit 1).
        from apple_kit.receipt import BlockedError  # local: this file is also copied out standalone
        uid = os.getuid()
        raise BlockedError(f"no GUI (Aqua) session for uid {uid}; log in at the console "
                           f"(launchctl bootstrap gui/{uid} rc {b.returncode}: {b.stderr.strip()})")
    return {"installed": True, "plist": str(PLIST), "stderr": b.stderr.strip()}


def uninstall() -> None:
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True, timeout=30)
    PLIST.unlink(missing_ok=True)


if __name__ == "__main__":
    run_forever()
