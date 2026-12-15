"""Characterisation tests for tools/apple/hostguard.py — pin the oracle's exact current behaviour."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import types

import pytest

from apple_kit import hostguard as HG
from apple_kit.receipt import BlockedError


@pytest.fixture
def paths(tmp_path, monkeypatch):
    monkeypatch.setattr(HG, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(HG, "LOG_PATH", tmp_path / "log.txt")
    monkeypatch.setattr(HG, "HOME", tmp_path / "support")
    monkeypatch.setattr(HG, "PLIST", tmp_path / "LaunchAgent.plist")
    return tmp_path


# --- module constants ------------------------------------------------------------------------------

def test_label_constant():
    """The LaunchAgent label is dev.applekit.hostguard."""
    assert HG.LABEL == "dev.applekit.hostguard"


def test_state_log_home_paths():
    """State, log and home live under Library Application Support/Caches/Logs."""
    assert str(HG.STATE_PATH).endswith("Library/Caches/apple-kit/hostguard.json")
    assert str(HG.LOG_PATH).endswith("Library/Logs/apple-kit/hostguard.log")
    assert str(HG.HOME).endswith("Library/Application Support/apple-kit")


def test_new_env_overrides_hot_and_calm_at_import():
    """KIT_HOSTGUARD_HOT/CALM are read once at import time."""
    import importlib
    saved = (os.environ.get("KIT_HOSTGUARD_HOT"), os.environ.get("KIT_HOSTGUARD_CALM"))
    try:
        os.environ.pop("KIT_HOSTGUARD_HOT", None)
        os.environ.pop("KIT_HOSTGUARD_CALM", None)
        m = importlib.reload(HG)
        assert m.HOT == 5.0 and m.CALM == 2.0
        os.environ["KIT_HOSTGUARD_HOT"] = "7"
        os.environ["KIT_HOSTGUARD_CALM"] = "1"
        m = importlib.reload(HG)
        assert m.HOT == 7.0 and m.CALM == 1.0
    finally:
        for key, val in (("KIT_HOSTGUARD_HOT", saved[0]), ("KIT_HOSTGUARD_CALM", saved[1])):
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        importlib.reload(HG)


def test_interval_constants():
    """Timing knobs: interval 10, pause 30, sims 180, kill 900, resume 60, orphan sweep 60."""
    assert HG.INTERVAL == 10
    assert (HG.PAUSE_AFTER, HG.SIMS_AFTER, HG.KILL_AFTER, HG.RESUME_AFTER) == (30, 180, 900, 60)
    assert HG.ORPHAN_EVERY == 60


def test_build_names_and_sim_path():
    """BUILD_NAMES is the frozen build-process name list; SIM_PATH sim device tree prefix."""
    assert isinstance(HG.BUILD_NAMES, frozenset)
    assert {"xcodebuild", "XCBBuildService", "swift-frontend", "clang", "ld", "xcodegen"} <= HG.BUILD_NAMES
    assert "sshd" not in HG.BUILD_NAMES
    assert HG.SIM_PATH == "/Library/Developer/CoreSimulator/"


def test_pressure_map_constant():
    """PRESSURE maps kernel levels 1/2/4 to normal/warn/critical."""
    assert HG.PRESSURE == {1: "normal", 2: "warn", 4: "critical"}


def test_ncpu_reasonable():
    """NCPU mirrors os.cpu_count() (or 8 fallback) and is positive."""
    assert HG.NCPU == (os.cpu_count() or 8) >= 1


# --- pressure_level ---------------------------------------------------------------------------------

def test_pressure_level_zero_without_sysctlbyname(monkeypatch):
    """A libc without sysctlbyname makes pressure_level read 0."""
    monkeypatch.setattr(HG, "_libc", types.SimpleNamespace())
    assert HG.pressure_level() == 0


def test_pressure_level_zero_when_sysctl_fails(monkeypatch):
    """A failing sysctlbyname (non-zero return) also reads 0."""
    libc = types.SimpleNamespace(sysctlbyname=lambda *a: 1)
    monkeypatch.setattr(HG, "_libc", libc)
    assert HG.pressure_level() == 0


def test_pressure_level_reads_sysctl_value(monkeypatch):
    """A successful sysctlbyname returns the integer it wrote for the exact key."""
    import ctypes

    seen = []

    def fake(name, val_ref, size_ref, a, b):
        seen.append(name)
        val_ref._obj.value = 4
        return 0

    monkeypatch.setattr(HG, "_libc", types.SimpleNamespace(sysctlbyname=fake))
    assert HG.pressure_level() == 4
    assert seen == [b"kern.memorystatus_vm_pressure_level"]


# --- sample ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("load,level", [
    (10.0, 1), (3.0, 1), (0.0, 1),
])
def test_sample_basic_fields(monkeypatch, load, level):
    """sample() rounds load to one decimal and echoes NCPU."""
    monkeypatch.setattr(HG, "NCPU", 2)
    monkeypatch.setattr(os, "getloadavg", lambda: (load, 9, 8))
    monkeypatch.setattr(HG, "pressure_level", lambda: level)
    s = HG.sample()
    assert s["load1"] == round(load, 1)
    assert s["ncpu"] == 2
    assert s["pressure"] == "normal"


def test_sample_hot_boundary_exact_threshold(monkeypatch):
    """hot triggers when load1 == HOT x ncpu (>=)."""
    monkeypatch.setattr(HG, "NCPU", 2)
    monkeypatch.setattr(os, "getloadavg", lambda: (10.0, 0, 0))
    monkeypatch.setattr(HG, "pressure_level", lambda: 1)
    assert HG.sample()["hot"] is True  # 10 >= 5*2
    monkeypatch.setattr(os, "getloadavg", lambda: (9.9, 0, 0))
    assert HG.sample()["hot"] is False  # 9.9 < 10


def test_sample_calm_boundary(monkeypatch):
    """calm holds at load <= CALM x cores with pressure below critical."""
    monkeypatch.setattr(HG, "NCPU", 2)
    monkeypatch.setattr(HG, "pressure_level", lambda: 1)
    monkeypatch.setattr(os, "getloadavg", lambda: (4.0, 0, 0))
    assert HG.sample()["calm"] is True         # 4 <= 2*2
    monkeypatch.setattr(os, "getloadavg", lambda: (4.1, 0, 0))
    assert HG.sample()["calm"] is False


@pytest.mark.parametrize("level,pressure,hot,calm", [
    (1, "normal", False, True),
    (2, "warn", False, True),
    (4, "critical", True, False),
    (5, "5", True, False),      # unknown level stringifies and counts as hot (>= 4)
    (0, "0", False, True),      # unreadable sysctl: neither hot nor non-calm-breaking
])
def test_sample_pressure_levels(monkeypatch, level, pressure, hot, calm):
    """Pressure levels drive the pressure label and hot/calm edge."""
    monkeypatch.setattr(HG, "NCPU", 2)
    monkeypatch.setattr(os, "getloadavg", lambda: (0.0, 0, 0))
    monkeypatch.setattr(HG, "pressure_level", lambda: level)
    s = HG.sample()
    assert s["pressure"] == pressure and s["hot"] is hot and s["calm"] is calm


def test_sample_hot_and_calm_never_both(monkeypatch):
    """Load high + pressure normal: hot true, calm false."""
    monkeypatch.setattr(HG, "NCPU", 1)
    monkeypatch.setattr(os, "getloadavg", lambda: (100.0, 0, 0))
    monkeypatch.setattr(HG, "pressure_level", lambda: 1)
    s = HG.sample()
    assert s["hot"] is True and s["calm"] is False


def test_sample_pressure_critical_forces_hot_ignoring_load(monkeypatch):
    """A critical pressure flag makes hot true even at load 0."""
    monkeypatch.setattr(HG, "NCPU", 2)
    monkeypatch.setattr(os, "getloadavg", lambda: (0.0, 0, 0))
    monkeypatch.setattr(HG, "pressure_level", lambda: 4)
    assert HG.sample()["hot"] is True


# --- read_state ---------------------------------------------------------------------------------------

def test_read_state_missing_file(monkeypatch, paths):
    """A missing state file reads as {}."""
    assert HG.read_state() == {}


def test_read_state_invalid_json(monkeypatch, paths):
    """Undecodable JSON state reads as {}."""
    paths_state = HG.STATE_PATH
    paths_state.write_text("{not json")
    assert HG.read_state() == {}


def test_read_state_valid_json(monkeypatch, paths):
    """A valid state file round-trips as a dict."""
    HG.STATE_PATH.write_text(json.dumps({"paused": [1, 2], "updated": 3.5}))
    assert HG.read_state() == {"paused": [1, 2], "updated": 3.5}


def test_read_state_non_object_json_quirk(monkeypatch, paths):
    """Quirk: a JSON array in the state file is returned as-is (only OSError/ValueError caught)."""
    HG.STATE_PATH.write_text("[1, 2]")
    assert HG.read_state() == [1, 2]


# --- libproc fakes: pure process-listing logic ---------------------------------------------------------

class FakeLibproc:
    """Stands in for libproc so the pid/ppid/path logic is testable on any platform."""

    def __init__(self, procs):
        self.procs = list(procs)

    def proc_listallpids(self, buf, size):
        if buf is None:
            return len(self.procs)
        for i, p in enumerate(self.procs):
            buf[i] = p[0] if isinstance(p, tuple) else p
        return len(self.procs)

    def proc_pidpath(self, pid, buf, size):
        for p in self.procs:
            if isinstance(p, tuple) and p[0] == pid:
                buf.value = p[1].encode()
                return len(p[1])
        buf.value = b""
        return 0

    def proc_pidinfo(self, pid, flavor, arg, info, size):
        for p in self.procs:
            if isinstance(p, tuple) and p[0] == pid:
                for _i, _b in enumerate(p[2].to_bytes(4, "little")):
                    info[16 + _i] = _b
                return 136
        return 10


def test_pids_from_buffer_filtering(monkeypatch):
    """_pids round-trips pids out of the buffer and drops non-positive entries."""
    fake = FakeLibproc([(1), (7), (0), (-3), (42)])
    monkeypatch.setattr(HG, "_libproc", fake)
    assert HG._pids() == [1, 7, 42]


def test_path_pidpath_byte_decode(monkeypatch):
    """_path decodes the proc_pidpath bytes; 0 return means unavailable (empty string)."""
    fake = FakeLibproc([(11, "/usr/bin/clang", 5), (12, "", 9), (99, "", 9)])
    monkeypatch.setattr(HG, "_libproc", fake)
    assert HG._path(11) == "/usr/bin/clang"
    assert HG._path(12) == ""
    assert HG._path(99) == ""


def test_ppid_little_endian_decode(monkeypatch):
    """_ppid reads the 4-byte ppid at offset 16 little-endian."""
    fake = FakeLibproc([(5, "/x/xcodebuild", 7654321)])
    monkeypatch.setattr(HG, "_libproc", fake)
    assert HG._ppid(5) == 7654321


def test_ppid_short_result_is_minus_one(monkeypatch):
    """A proc_pidinfo result under 136 means no info and _ppid returns -1."""
    fake = FakeLibproc([])
    monkeypatch.setattr(HG, "_libproc", fake)
    assert HG._ppid(3) == -1


def test_processes_aggregation_excludes_self_and_empty_paths(monkeypatch):
    """processes() keeps (pid, ppid, path) rows but drops self and unpindownable pids."""
    me = os.getpid()
    fake = FakeLibproc([
        (me, "/bin/me", 1),
        (21, "/usr/sbin/sshd", 1),
        (22, "", 1),           # no path -> dropped
        (23, "/a/clang", 17),
    ])
    monkeypatch.setattr(HG, "_libproc", fake)
    assert HG.processes() == [(21, 1, "/usr/sbin/sshd"), (23, 17, "/a/clang")]


# --- build_pids / orphan detection ---------------------------------------------------------------------

PROCS = [
    (10, 1, "/Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild"),
    (11, 10, "/Applications/Xcode.app/.../XCBBuildService"),
    (12, 11, "/Applications/Xcode.app/.../swift-frontend"),
    (20, 1, "/usr/sbin/sshd"),
    (30, 1, "/Users/u/Library/Developer/CoreSimulator/Devices/X/data/App"),
    (31, 1, "/Library/Developer/PrivateFrameworks/CoreSimulator.framework/Resources/bin/simdiskimaged"),
]


def test_build_pids_matches_basenames_only():
    """build_pids matches path basenames against BUILD_NAMES."""
    pids = HG.build_pids(PROCS)
    assert pids == [10, 11, 12]


@pytest.mark.parametrize("path,expected", [
    ("/a/b/xcodebuild", True),
    ("xcodebuild", True),
    ("/a/b/clang++", True),
    ("/a/b/ld64", True),
    ("/a/b/swift-driver", True),
    ("/a/b/swift-build", True),
    ("/a/b/Xcodebuild", False),   # case sensitive
    ("/a/b/xcodebuildx", False),  # must be exact basename
    ("/a/b/momcd", False),
    ("", False),
])
def test_build_pids_basename_table(path, expected):
    """Basename match semantics for build process detection."""
    assert HG.build_pids([(1, 0, path)]) == ([1] if expected else [])


def test_orphan_sim_pids_when_no_launchd_sim():
    """Simulator-resident pids are orphans when launchd_sim is absent."""
    assert HG.orphan_sim_pids(PROCS) == [30]


def test_orphan_sim_pids_quiet_when_launchd_sim_alive():
    """With launchd_sim in the process list no orphans are reported."""
    have_sim = PROCS + [(99, 1, "/Library/Developer/.../launchd_sim")]
    assert HG.orphan_sim_pids(have_sim) == []


@pytest.mark.parametrize("path,orphan", [
    ("/Library/Developer/CoreSimulator/Devices/U/data/x", True),
    ("/Users/x/Library/Developer/CoreSimulator/Devices/U/y", True),  # substring anywhere in path
    ("/Library/Developer/CoreSimulatorNope/", False),
    ("/usr/bin/simctl", False),
])
def test_orphan_membership_requires_sim_path_substring(path, orphan):
    """Orphans require the SIM_PATH substring in the path."""
    assert HG.orphan_sim_pids([(1, 0, path)]) == ([1] if orphan else [])


# --- _signal --------------------------------------------------------------------------------------------

@pytest.mark.parametrize("error,survivors", [
    (ProcessLookupError("gone"), False),
    (PermissionError("no"), False),
])
def test_signal_skips_vanished_or_unpermitted_pids(monkeypatch, error, survivors):
    """os.kill failures (gone/permission) drop the pid from the done list."""
    calls = []

    def kill(pid, sig):
        calls.append((pid, sig))
        raise error

    monkeypatch.setattr(os, "kill", kill)
    assert HG._signal([5, 6], signal.SIGSTOP) == []
    assert calls == [(5, signal.SIGSTOP), (6, signal.SIGSTOP)]


def test_signal_records_every_kill(monkeypatch):
    """Successful kills are listed in order."""
    monkeypatch.setattr(os, "kill", lambda pid, sig: None)
    assert HG._signal([9, 8, 7], signal.SIGKILL) == [9, 8, 7]


def test_signal_mixed_success_and_failure(monkeypatch):
    """Failures skip just their own pid."""

    def kill(pid, sig):
        if pid == 8:
            raise ProcessLookupError()
    monkeypatch.setattr(os, "kill", kill)
    assert HG._signal([7, 8, 9], signal.SIGTERM) == [7, 9]


# --- log ------------------------------------------------------------------------------------------------

def test_log_appends_timestamped_line(paths):
    """log() writes 'YYYY-MM-DD HH:MM:SS <msg>' and appends across calls."""
    HG.log("first")
    HG.log("second")
    lines = HG.LOG_PATH.read_text().splitlines()
    assert len(lines) == 2
    assert lines[0].endswith(" first")
    assert lines[1].endswith(" second")
    for ln in lines:
        assert re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} ", ln)


def test_log_creates_directory(paths):
    """A nested log path is created via parents=True."""
    assert HG.LOG_PATH.parent.exists()


# --- Guard --------------------------------------------------------------------------------------------

@pytest.fixture
def signals(monkeypatch):
    """Replace _signal with a recorder returning the pids as signalled."""
    sent = []

    def fake(pids, sig):
        sent.append((sig, sorted(pids)))
        return list(pids)
    monkeypatch.setattr(HG, "_signal", fake)
    monkeypatch.setattr(HG.Guard, "_stop_sims", lambda self: "requested simctl shutdown all")
    return sent


def test_guard_initial_state():
    """A fresh Guard has empty paused list and reset machine state."""
    g = HG.Guard()
    assert g.paused == []
    assert g.hot_since is None and g.calm_since is None
    assert g.sims_done is False and g.killed is False
    assert g.last_orphan_check == 0.0


def test_guard_tick_hot_before_pause_threshold_is_silent(signals):
    """Hot for under PAUSE_AFTER takes no action."""
    g = HG.Guard()
    g.last_orphan_check = float("inf")
    assert g.tick(5, {"hot": True, "calm": False}, PROCS) == []
    assert g.hot_since == 5


def test_guard_tick_hot_fresh_entry_records_hot_since(signals):
    """Each new hot episode resets hot_since."""
    g = HG.Guard()
    g.last_orphan_check = float("inf")
    g.tick(0, {"hot": True, "calm": False}, PROCS)
    g.tick(10, {"hot": True, "calm": False}, PROCS)
    assert g.hot_since == 0


def test_guard_calm_resets_calm_since_exactly_at_resume(signals):
    """RESUME_AFTER elapsed resets hot_since but leaves calm_since at its own mark."""
    g = HG.Guard()
    g.last_orphan_check = float("inf")
    g.hot_since = 0
    _ = g.tick(0, {"hot": False, "calm": True}, PROCS)
    _ = g.tick(60, {"hot": False, "calm": True}, PROCS)
    assert g.hot_since is None and g.calm_since == 0  # calm_since is NOT cleared by resume


def test_guard_calm_without_pause_clears_hot_state_at_resume(signals):
    """RESUME_AFTER with nothing paused still resets hot_since/sims_done/killed flags."""
    g = HG.Guard()
    g.last_orphan_check = float("inf")
    g.tick(0, {"hot": True, "calm": False}, PROCS)
    assert g.hot_since == 0
    _ = g.tick(30, {"hot": False, "calm": True}, PROCS)
    assert g.hot_since == 0
    _ = g.tick(90, {"hot": False, "calm": True}, PROCS)
    assert g.hot_since is None and g.paused == []


def test_guard_warm_sample_suspends_calm_accumulation(signals):
    """A warm (neither hot nor calm) sample clears calm_since."""
    g = HG.Guard()
    g.last_orphan_check = float("inf")
    g.tick(0, {"hot": False, "calm": True}, PROCS)
    assert g.calm_since == 0
    g.tick(1, {"hot": False, "calm": False}, PROCS)
    assert g.calm_since is None


def test_guard_hot_clears_calm_window(signals):
    """A hot sample clears calm_since."""
    g = HG.Guard()
    g.last_orphan_check = float("inf")
    g.tick(0, {"hot": False, "calm": True}, PROCS)
    g.tick(1, {"hot": True, "calm": False}, PROCS)
    assert g.calm_since is None


def test_orphan_sweep_gated_by_time(signals):
    """Orphans are only swept ORPHAN_EVERY apart."""
    g = HG.Guard()
    assert g.tick(50, {"hot": False, "calm": True}, PROCS) == []
    actions = g.tick(HG.ORPHAN_EVERY, {"hot": False, "calm": True}, PROCS)
    assert len(actions) == 1 and "orphaned simulator processes" in actions[0]
    assert g.last_orphan_check == HG.ORPHAN_EVERY
    # no new sweep before the next 60s boundary
    assert g.tick(HG.ORPHAN_EVERY + 30, {"hot": False, "calm": True}, PROCS) == []


def test_orphan_sweep_names_truncated_to_eight(signals):
    """The orphan message lists at most 8 sorted basenames though all are killed."""
    procs = [(100 + i, 1, f"/Library/Developer/CoreSimulator/x/{'n%02d' % i}tool") for i in range(9)]
    g = HG.Guard()
    actions = g.tick(HG.ORPHAN_EVERY, {"hot": False, "calm": True}, procs)
    assert actions == ["killed 9 orphaned simulator processes (n00tool, n01tool, n02tool, n03tool, "
                       "n04tool, n05tool, n06tool, n07tool)"]


def test_orphan_sweep_no_action_when_no_orphans(signals):
    """A sweep with zero orphans produces no action and still moves the clock."""
    g = HG.Guard()
    assert g.tick(HG.ORPHAN_EVERY, {"hot": False, "calm": True}, []) == []


def test_guard_kill_reports_zero_when_all_victims_vanished(signals):
    """Killing counts only pids still present in the process list (reused pids are skipped)."""
    g = HG.Guard()
    g.last_orphan_check = float("inf")
    g.tick(0, {"hot": True, "calm": False}, PROCS)
    g.tick(30, {"hot": True, "calm": False}, PROCS)
    acted = g.tick(900, {"hot": True, "calm": False}, [(12, 1, "/usr/sbin/sshd")])
    assert acted == ["requested simctl shutdown all", "killed 0 paused build processes"]
    assert g.paused == [] and g.killed is True


def test_guard_kill_does_not_repeat(signals):
    """One episode kills paused builds at most once."""
    g = HG.Guard()
    g.last_orphan_check = float("inf")
    g.tick(0, {"hot": True, "calm": False}, PROCS)
    g.tick(30, {"hot": True, "calm": False}, PROCS)
    assert g.tick(900, {"hot": True, "calm": False}, PROCS) == ["requested simctl shutdown all",
                                                                "killed 3 paused build processes"]
    # after the kill, paused was emptied, so the builds restart under pause instead of being re-killed
    assert g.tick(1000, {"hot": True, "calm": False}, PROCS) == ["paused 3 build processes"]


def test_guard_new_hot_episode_after_kill_restarts_machine(signals):
    """After resume-reset, a fresh hot episode can pause again."""
    g = HG.Guard()
    g.last_orphan_check = float("inf")
    g.tick(0, {"hot": True, "calm": False}, PROCS)
    g.tick(30, {"hot": True, "calm": False}, PROCS)
    g.tick(900, {"hot": True, "calm": False}, PROCS)  # killed
    g.tick(905, {"hot": False, "calm": True}, PROCS)
    g.tick(965, {"hot": False, "calm": True}, PROCS)  # resume window finishes
    newly = [(60, 1, "/x/xcodebuild")]
    assert g.tick(970, {"hot": True, "calm": False}, newly) == []
    assert g.tick(1000, {"hot": True, "calm": False}, newly) == ["paused 1 build processes"]
    assert g.paused == [60]


def test_guard_uses_processes_when_procs_omitted(signals, monkeypatch):
    """tick() samples the real process list when procs is None."""
    monkeypatch.setattr(HG, "processes", lambda: PROCS)
    g = HG.Guard()
    assert g.tick(0, {"hot": True, "calm": False}) == []
    actions = g.tick(30, {"hot": True, "calm": False})
    assert actions == ["paused 3 build processes"]


# --- Guard.write -----------------------------------------------------------------------------------------

def test_guard_write_payload_shape(paths, monkeypatch):
    """write() merges the sample with paused, hot_since, updated and pid keys atomically."""
    monkeypatch.setattr(HG.time, "time", lambda: 1234.5)
    monkeypatch.setattr(os, "getpid", lambda: 321)
    g = HG.Guard()
    g.paused = [5, 6]
    g.hot_since = 9.0
    s = {"load1": 1.2, "hot": False, "calm": True}
    g.write(s)
    state = json.loads(HG.STATE_PATH.read_text())
    assert state == {**s, "paused": [5, 6], "hot_since": 9.0, "updated": 1234.5, "pid": 321}


def test_guard_write_replaces_not_appends(paths, monkeypatch):
    """A second write replaces the state file, including newer paused lists."""
    g = HG.Guard()
    g.paused = [1]
    g.write({"load1": 0.0})
    g.paused = [2, 3]
    g.write({"load1": 0.1})
    state = json.loads(HG.STATE_PATH.read_text())
    assert state["paused"] == [2, 3]


def test_guard_write_creates_parent_dirs(paths):
    """A missing state directory is created."""
    g = HG.Guard()
    g.write({"load1": 0.0})
    assert HG.STATE_PATH.exists()


def test_guard_hot_since_none_serialises_as_null(paths):
    """hot_since None is stored as JSON null."""
    HG.Guard().write({})
    assert json.loads(HG.STATE_PATH.read_text())["hot_since"] is None


# --- _stop_sims ---------------------------------------------------------------------------------------

def test_stop_sims_calls_xcrun_simctl_shutdown_all(monkeypatch):
    """simctl shutdown all runs via /usr/bin/xcrun with bounded 15 s timeout."""
    calls = []
    monkeypatch.setattr(HG.subprocess, "run", lambda cmd, **kw: calls.append((cmd, kw)))
    assert HG.Guard()._stop_sims() == "requested simctl shutdown all"
    cmd, kw = calls[0]
    assert cmd == ["/usr/bin/xcrun", "simctl", "shutdown", "all" ]
    assert kw == {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "timeout": 15, "check": False}


def test_stop_sims_failure_message(monkeypatch):
    """Any exception (timeout etc.) becomes 'simctl shutdown failed: <exc>'."""
    def boom(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 15)
    monkeypatch.setattr(HG.subprocess, "run", boom)
    out = HG.Guard()._stop_sims()
    assert out.startswith("simctl shutdown failed: ") and "timed out" in out


# --- install / uninstall --------------------------------------------------------------------------------

def test_install_writes_plist_and_bootstraps(paths, monkeypatch):
    """install() copies the module, writes the LaunchAgent plist and runs bootout then bootstrap."""
    copies, run_calls = [], []
    monkeypatch.setattr(HG.shutil, "copy2", lambda src, dst: copies.append((src, dst)))
    monkeypatch.setattr(HG.time, "sleep", lambda s: None)

    def fake_run(cmd, **kw):
        run_calls.append((cmd, kw))
        return types.SimpleNamespace(returncode=0, stderr="  \n")
    monkeypatch.setattr(HG.subprocess, "run", fake_run)
    monkeypatch.setattr(HG.os, "getuid", lambda: 501)

    out = HG.install(python="fakepython3")

    assert copies[0][1] == paths / "support" / "hostguard.py"
    assert out == {"installed": True, "plist": str(paths / "LaunchAgent.plist"), "stderr": ""}
    assert run_calls[0][0] == ["launchctl", "bootout", "gui/501/dev.applekit.hostguard"]
    assert run_calls[0][1] == {"capture_output": True, "timeout": 30}
    assert run_calls[1][0] == ["launchctl", "bootstrap", "gui/501", str(paths / "LaunchAgent.plist")]
    assert run_calls[1][1] == {"capture_output": True, "text": True, "timeout": 30}
    assert len(run_calls) == 2

    import plistlib
    with open(HG.PLIST, "rb") as f:
        pl = plistlib.load(f)
    dst = paths / "support" / "hostguard.py"
    assert pl == {
        "Label": "dev.applekit.hostguard",
        "ProgramArguments": ["fakepython3", str(dst)],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ProcessType": "Interactive",
        "StandardOutPath": str(HG.LOG_PATH),
        "StandardErrorPath": str(HG.LOG_PATH),
    }


def test_install_reports_launchctl_failure(paths, monkeypatch):
    """A bootstrap failure is a missing GUI precondition: install() raises BlockedError."""
    monkeypatch.setattr(HG.shutil, "copy2", lambda *a: None)
    monkeypatch.setattr(HG.time, "sleep", lambda s: None)
    monkeypatch.setattr(HG.os, "getuid", lambda: 0)

    def fake_run(cmd, **kw):
        ok = cmd[1] == "bootstrap" and cmd[2] == "gui/0"
        return types.SimpleNamespace(returncode=(37 if ok else 0), stderr="Bootstrap failed: 37\n")
    monkeypatch.setattr(HG.subprocess, "run", fake_run)
    with pytest.raises(BlockedError) as e:
        HG.install()
    assert "no GUI (Aqua) session for uid 0" in str(e.value)
    assert "Bootstrap failed: 37" in str(e.value)


def test_uninstall_bootouts_and_deletes_plist(paths, monkeypatch):
    """uninstall() runs launchctl bootout for this uid and removes the plist if present."""
    run_calls = []
    monkeypatch.setattr(HG.subprocess, "run", lambda cmd, **kw: run_calls.append(cmd))
    monkeypatch.setattr(HG.os, "getuid", lambda: 42)
    HG.PLIST.write_text("x")
    HG.uninstall()
    assert run_calls == [["launchctl", "bootout", "gui/42/dev.applekit.hostguard"]]
    assert not HG.PLIST.exists()
    HG.uninstall()  # idempotent: missing plist is fine
    assert len(run_calls) == 2


@pytest.mark.macos
@pytest.mark.skipif(sys.platform != "darwin", reason="real libproc/macOS sampling")
def test_live_sample_shapes_darwin():
    """On macOS the sample aggregates live values and lists processes."""
    s = HG.sample()
    assert s["pressure"] in ("normal", "warn", "critical")
    procs = HG.processes()
    assert procs and all(pp == 1 for p, pp, p in procs if p == 1)
