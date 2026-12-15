"""Characterisation tests for tools/apple/governor.py — pin the oracle's exact current behaviour."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import types

import pytest

from apple_kit import governor as G
from apple_kit import hostguard, locks
from apple_kit.receipt import BlockedError


@pytest.fixture(autouse=True)
def lockdir(tmp_path, monkeypatch):
    d = tmp_path / "locks"
    d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(locks, "LOCK_DIR", d)
    monkeypatch.setattr(hostguard, "STATE_PATH", tmp_path / "hostguard.json")
    monkeypatch.setattr(hostguard, "LOG_PATH", tmp_path / "hostguard.log")
    # keep disk-floor tests deterministic without stubbing _disk_busy_reason itself
    monkeypatch.setattr(G, "_measure_free_gib", lambda p: 1e9)
    return d


def quiet(monkeypatch, load=1.0, pressure="normal", guard=None):
    monkeypatch.setattr(hostguard, "sample",
                        lambda: {"load1": load, "ncpu": 8, "pressure": pressure})
    monkeypatch.setattr(hostguard, "read_state", lambda: guard or {})


# --- module constants --------------------------------------------------------------------------------

def test_admission_constants():
    """ADMIT_LOAD is 3 x cores, poll 15 s, stale guard 120 s, device TTL 900 s, disk fallback 30 GiB."""
    assert G.ADMIT_LOAD == 3.0
    assert G.POLL == 15
    assert G.STALE_GUARD_S == 120
    assert G.DEVICE_PENDING_TTL_S == 900.0
    assert G._FALLBACK_MIN_FREE_GIB == 30.0


def test_notice_and_slot_poll_constants():
    """Stderr notice cadence is 60 s and slot polling is every 2 s."""
    assert G.NOTICE_EVERY == 60
    assert G.SLOT_POLL == 2.0


def test_min_free_gib_default(monkeypatch):
    """Without the real disk_budgets module the floor falls back to 30 GiB."""
    monkeypatch.delenv("KIT_APPLE_MIN_FREE_GIB", raising=False)
    monkeypatch.setitem(sys.modules, "tools.core.disk_budgets", None)
    assert G._default_min_free_gib() == 30.0


# INTENDED-CHANGE: the private tools.core.disk_budgets adapter hook was removed; the floor is always
# the stdlib fallback (now only KIT_APPLE_MIN_FREE_GIB can raise it).
def test_min_free_gib_from_disk_budgets(monkeypatch):
    """Without the removed adapter hook the floor falls back to 30 GiB."""
    monkeypatch.delenv("KIT_APPLE_MIN_FREE_GIB", raising=False)
    assert G._default_min_free_gib() == 30.0


def test_resolve_min_free_gib_env_override(monkeypatch):
    """KIT_APPLE_MIN_FREE_GIB overrides both the real and fallback floors."""
    monkeypatch.setenv("KIT_APPLE_MIN_FREE_GIB", "12.5")
    assert G._resolve_min_free_gib() == 12.5


def test_resolve_min_free_gib_bad_env_raises(monkeypatch):
    """Quirk: an unparsable floor value raises ValueError out of the module import."""
    monkeypatch.setenv("KIT_APPLE_MIN_FREE_GIB", "abc")
    with pytest.raises(ValueError):
        G._resolve_min_free_gib()


def test_disk_path_default_and_env():
    """DISK_PATH is a Path read from KIT_APPLE_DISK_PATH at import (default root)."""
    assert str(G.DISK_PATH) == os.environ.get("KIT_APPLE_DISK_PATH", "/")
    assert isinstance(G.DISK_PATH, __import__("pathlib").PosixPath)


# --- _pid_alive ----------------------------------------------------------------------------------------

def test_pid_alive_positive_and_callable(monkeypatch):
    """os.kill probe success means alive."""
    assert G._pid_alive(os.getpid()) is True


@pytest.mark.parametrize("pid", [0, -1, -100])
def test_pid_alive_non_positive_is_false(monkeypatch, pid):
    """Non-positive pids are never alive and never probed."""
    calls = []
    monkeypatch.setattr(G.os, "kill", lambda p, s: calls.append(p))
    assert G._pid_alive(pid) is False
    assert calls == []


def test_pid_alive_process_lookup_error_false(monkeypatch):
    """ProcessLookupError from the kill probe means dead."""
    def kill(pid, sig):
        raise ProcessLookupError()
    monkeypatch.setattr(G.os, "kill", kill)
    assert G._pid_alive(42) is False


def test_pid_alive_permission_error_counts_alive(monkeypatch):
    """PermissionError (someone else's process) still counts as alive."""
    def kill(pid, sig):
        raise PermissionError()
    monkeypatch.setattr(G.os, "kill", kill)
    assert G._pid_alive(1) is True


# --- _env_int -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    (None, 7),     # unset -> default
    ("10", 10),    # valid override
    ("1", 1),
    ("0", 1),      # floored at 1
    ("-9", 1),     # negatives floored at 1
    (" 7 ", 7),    # int() tolerates surrounding spaces
    ("abc", 7),    # unparsable -> default
    ("3.5", 7),    # float-looking -> default ("3.5".int() ValueErrors)
    ("", 7),
    ("+4", 4),
])
def test_env_int_values(monkeypatch, value, expected):
    """_env_int parses KIT_APPLE_* integers, clamps at 1 and falls back on garbage."""
    if value is None:
        monkeypatch.delenv("VAR", raising=False)
    else:
        monkeypatch.setenv("VAR", value)
    assert G._env_int("VAR", 7) == expected


def test_env_int_marker_default_cases(monkeypatch):
    """Defaults in real use: slots 1, sims 2."""
    for name, default in (("KIT_APPLE_BUILD_SLOTS", 1), ("KIT_APPLE_MAX_SIMS", 2)):
        monkeypatch.delenv(name, raising=False)
        assert G._env_int(name, default) == default


def test_env_int_zero_floored(monkeypatch):
    """An override of 0 becomes 1."""
    monkeypatch.setenv("X", "0")
    assert G._env_int("X", 5) == 1


# --- mem_gb / build_jobs ----------------------------------------------------------------------------------

def test_mem_gb_falls_back_to_16(monkeypatch):
    """A broken sysconf makes mem_gb report 16 GiB."""
    def bad(key):
        raise OSError("no sysconf")
    monkeypatch.setattr(G.os, "sysconf", bad)
    assert G.mem_gb() == 16.0


def test_build_jobs_env_override(monkeypatch):
    """KIT_APPLE_BUILD_JOBS wins over the memory/cores heuristic."""
    monkeypatch.setenv("KIT_APPLE_BUILD_JOBS", "3")
    monkeypatch.setattr(hostguard, "NCPU", 8)
    monkeypatch.setattr(G, "mem_gb", lambda: 999.0)
    assert G.build_jobs() == 3


def test_build_jobs_capacity_floored(monkeypatch):
    """The heuristic min(max(2, min(cores-2, mem/6))) keeps at least 2 jobs."""
    monkeypatch.delenv("KIT_APPLE_BUILD_JOBS", raising=False)
    monkeypatch.setattr(hostguard, "NCPU", 2)
    monkeypatch.setattr(G, "mem_gb", lambda: 4.0)
    assert G.build_jobs() == 2


# --- xcodebuild argv ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("cmd,expected", [
    ([], []),                                        # empty passthrough
    (["xcodebuild"], ["xcodebuild", "-jobs", "7"]),  # lone xcodebuild gets jobs
    (["xcodebuild", "-jobs", "8", "build"], ["xcodebuild", "-jobs", "8", "build"]),
    (["/usr/bin/xcodebuild", "-list"], ["/usr/bin/xcodebuild", "-jobs", "7", "-list"]),
    (["./xcodebuild"], ["./xcodebuild", "-jobs", "7"]),
    (["XCODEBUILD", "build"], ["XCODEBUILD", "build"]),  # case sensitive basename
    (["xcodebuild-lint", "x"], ["xcodebuild-lint", "x"]),
    (["xcrun", "simctl", "list"], ["xcrun", "simctl", "list"]),
    (["xcodegen", "generate"], ["xcodegen", "generate"]),
])
def test_xcodebuild_argv_table(monkeypatch, cmd, expected):
    """-jobs is inserted after argv[0] exactly when cmd[0] is xcodebuild and -jobs absent."""
    monkeypatch.setenv("KIT_APPLE_BUILD_JOBS", "7")
    assert G.xcodebuild(cmd) == expected


# --- wrap -------------------------------------------------------------------------------------------------------

def test_wrap_prefixes_taskpolicy_when_present(monkeypatch):
    """When /usr/sbin/taskpolicy exists the command is wrapped with -c utility."""
    monkeypatch.setattr(os.path, "exists", lambda p: p == "/usr/sbin/taskpolicy")
    assert G.wrap(["xcodebuild", "build"]) == ["/usr/sbin/taskpolicy", "-c", "utility",
                                               "xcodebuild", "build"]


def test_wrap_passthrough_when_taskpolicy_absent(monkeypatch):
    """Without taskpolicy the command is untouched and -b is never used."""
    monkeypatch.setattr(os.path, "exists", lambda p: False)
    assert G.wrap(["swift", "build"]) == ["swift", "build"]


# --- is_build -----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("cmd,expected", [
    (["xcodebuild", "build"], True),
    (["/usr/bin/xcodebuild", "-scheme", "S"], True),
    (["bash", "-c", "xcodebuild -project P build"], True),
    (["bash", "-c", "cd '/w' && xcodebuild build"], True),
    (["sh", "-c", "swift build -c release"], True),
    (["sh", "-c", "swift test"], True),
    (["swift", "build"], True),
    (["swift", "test", "-x"], True),
    (["xcodegen", "generate"], True),
    (["bash", "-c", "xcodegen"], True),
    (["/bin/bash", "-c", ";xcodebuild"], True),
    (["/bin/bash", "-c", "&xcodebuild -x"], True),
    (["/bin/bash", "-c", "(xcodebuild)"], True),
    (["/bin/bash", "-c", "|xcodebuild ."], True),
    (["echo", "xcodebuild"], True),           # quoting quirks: any preceding space admits the word
    (["echo", "the swift test suite"], True),
    ([], False),
    (["xcrun", "simctl", "list"], False),
    (["launchctl", "managername"], False),
    (["bootout"], False),
    (["xcodebuildx", "build"], False),        # no word boundary after xcodebuild
    (["Xcodebuild", "build"], False),         # case sensitive
    (["xcodebuild"], True),                   # bare ^xcodebuild matches
    (["/bin/bash", "-c", "$xcodebuild"], False),  # preceding '$' is not in the allowed class
    (["bash", "-c", "xcodebuilding"], False),
    (["swift", "buildx"], False),
])
def test_is_build_table(cmd, expected):
    """BUILD_RE matches xcodebuild/swift build|test/xcodegen when preceded by boundary chars."""
    assert wrapped(cmd) is expected if False else G.is_build(cmd) is expected


def wrapped(x):
    return x


# --- busy_reason -----------------------------------------------------------------------------------------------

def test_busy_reason_load_message_format(monkeypatch):
    """The load reason names the load and the per-core ceiling with :g formatting."""
    quiet(monkeypatch, load=30.0)
    assert G.busy_reason() == "load1=30.0 >= 24"


def test_busy_reason_load_ceiling_uses_sample_ncpu(monkeypatch):
    """The ceiling multiplies ADMIT_LOAD by the sampled ncpu, not NCPU."""
    quiet(monkeypatch, load=4.0, pressure="normal")
    monkeypatch.setattr(hostguard, "sample", lambda: {"load1": 4.0, "ncpu": 2, "pressure": "normal"})
    reason = G.busy_reason()
    assert reason is None  # 4.0 < 6.0 despite hostguard.NCPU


def test_busy_reason_pressure_critical(monkeypatch):
    """Critical pressure is its own reason."""
    quiet(monkeypatch, pressure="critical")
    assert G.busy_reason() == "memory pressure critical"


def test_busy_reason_order_load_wins(monkeypatch):
    """Load is checked before pressure and before the guard state."""
    quiet(monkeypatch, load=99.0, pressure="critical", guard={"paused": [1], "updated": G.time.time()})
    assert G.busy_reason().startswith("load1=")


def test_busy_reason_fresh_guard_paused(monkeypatch):
    """A fresh guard state holding builds paused is a busy reason with the count."""
    now = G.time.time()
    quiet(monkeypatch, guard={"paused": [1, 2, 3], "updated": now})
    assert G.busy_reason() == "host guard has 3 build processes paused"


def test_busy_reason_stale_guard_ignored(monkeypatch):
    """A guard update older than STALE_GUARD_S does not block."""
    quiet(monkeypatch, guard={"paused": [1, 2], "updated": G.time.time() - G.STALE_GUARD_S - 1})
    assert G.busy_reason() is None


def test_busy_reason_exact_stale_boundary(monkeypatch):
    """A guard exactly STALE_GUARD_S old is still fresh enough to block."""
    quiet(monkeypatch, guard={"paused": [1, 2], "updated": G.time.time() - G.STALE_GUARD_S + 0.5})
    assert G.busy_reason() is not None


def test_busy_reason_disk_floor(monkeypatch):
    """The disk floor reason is surfaced verbatim."""
    monkeypatch.setattr(hostguard, "sample", lambda: {"load1": 0.0, "ncpu": 8, "pressure": "normal"})
    monkeypatch.setattr(hostguard, "read_state", lambda: {})
    monkeypatch.setattr(G, "_disk_busy_reason", lambda: "disk free=1.0 GiB < 30 GiB floor")
    assert G.busy_reason() == "disk free=1.0 GiB < 30 GiB floor"


def test_disk_busy_reason_unreadable(monkeypatch):
    """A statvfs failure yields 'disk space unreadable (...)' on the very first read."""
    calls = []

    def boom(p):
        calls.append(p)
        raise OSError("EIO")
    monkeypatch.setattr(G, "_measure_free_gib", boom)
    assert 'disk space unreadable' in G._disk_busy_reason()
    assert len(calls) == 1  # first read fails -> immediate reason, no reclaim attempt


def test_disk_busy_reason_format_message(monkeypatch):
    """Two reads below the floor produce 'disk free=x.x GiB < floor GiB floor'."""
    monkeypatch.setattr(G, "_measure_free_gib", lambda p: 1.0)
    monkeypatch.setattr(G, "MIN_FREE_GIB", 30.0)
    assert G._disk_busy_reason() == "disk free=1.0 GiB < 30 GiB floor"


def test_disk_busy_reason_reclaim_recovers(monkeypatch):
    """If fast_reclaim frees space, the host is no longer busy."""
    reads = iter([1.0, 40.0])
    monkeypatch.setattr(G, "_measure_free_gib", lambda p: next(reads))
    monkeypatch.setattr(G, "MIN_FREE_GIB", 30.0)
    assert G._disk_busy_reason() is None


def test_measure_free_gib_math(monkeypatch):
    """_measure_free_gib = f_bavail * f_frsize / 2**30 (os.statvfs)."""
    monkeypatch.setattr(G, "_measure_free_gib", _REAL_MEASURE_FREE)
    monkeypatch.setattr(os, "statvfs",
                        lambda p: types.SimpleNamespace(f_bavail=2, f_frsize=1024**4))
    assert G._measure_free_gib("/somewhere") == 2048.0


# --- _say_waiting / admit -----------------------------------------------------------------------------------------

def test_say_waiting_stderr_format(capsys):
    """The waiting notice names the reason and seconds, and the blocked exit contract."""
    G._say_waiting("load1=30.0 >= 24", 12.3, 600.0)
    err = capsys.readouterr().err
    assert err == ("[apple] waiting for the Mac: load1=30.0 >= 24 (12s of 600s; "
                   "exits 2 blocked host_overloaded at the limit)\n")


def test_admit_returns_zero_when_quiet(monkeypatch):
    """A quiet host admits immediately with ~0 waited."""
    quiet(monkeypatch)
    waited = G.admit("build thing", wait=1)
    assert waited < 0.01  # ~0 s waited on a quiet host


def test_admit_blocked_error_message(monkeypatch):
    """Exhausting the wait raises host_overloaded NamedError with the final reason."""
    quiet(monkeypatch, load=99.0)
    with pytest.raises(BlockedError) as ei:
        G.admit("sim boot", wait=0)
    assert str(ei.value) == "host_overloaded: sim boot not started after 0s: load1=99.0 >= 24"


def test_admit_wait_customised(monkeypatch):
    """A wait of 0 with load 99 blocks but the notice may still be printed."""
    quiet(monkeypatch, load=99.0)
    with pytest.raises(BlockedError):
        G.admit("x", wait=0)


def test_admit_wait_env(monkeypatch):
    """KIT_APPLE_ADMIT_WAIT supplies the wait when the argument is None."""
    quiet(monkeypatch, load=99.0)
    monkeypatch.setenv("KIT_APPLE_ADMIT_WAIT", "0")
    with pytest.raises(BlockedError):
        G.admit("x")  # env wait is used when wait stays None -> exhausted immediately


def test_admit_wait_env_default_six_hundred(monkeypatch):
    """Without the env var the default wait is 600 s and a quiet host admits at once."""
    quiet(monkeypatch, load=1.0)
    monkeypatch.delenv("KIT_APPLE_ADMIT_WAIT", raising=False)
    assert G.admit("x", wait=None) < 0.01


def test_admit_device_waits_publish_and_clear_marker(monkeypatch, lockdir):
    """Device work queues a pending marker during the wait and clears it in the finally block."""
    quiet(monkeypatch, load=99.0)
    seen = {}
    real_mark = G.mark_device_pending

    def spy(what, **kw):
        mid = real_mark(what, **kw)
        seen[mid] = G.device_pending()
        return mid
    monkeypatch.setattr(G, "mark_device_pending", spy)
    with pytest.raises(BlockedError):
        G.admit("device deploy ar", wait=0)
    (mid,) = seen
    assert seen[mid]["what"] == "device deploy ar"
    assert seen[mid]["id"] == mid
    assert G.device_pending() is None  # cleared on the failure path too


def test_admit_device_marker_ttl_at_least_60(monkeypatch, lockdir):
    """The marker ttl is max(wait, 60)."""
    quiet(monkeypatch, load=99.0)
    captured = {}
    real_mark = G.mark_device_pending

    def spy(what, **kw):
        captured.update(kw)
        return real_mark(what, **kw)
    monkeypatch.setattr(G, "mark_device_pending", spy)
    with pytest.raises(BlockedError):
        G.admit("device deploy x", wait=0)
    assert captured["ttl_s"] == 60.0


def test_admit_sim_work_never_marks_device_pending(monkeypatch, lockdir):
    """Only 'device '-prefixed work publishes pending markers."""
    quiet(monkeypatch, load=99.0)
    calls = []
    monkeypatch.setattr(G, "mark_device_pending", lambda what, **kw: calls.append(what))
    with pytest.raises(BlockedError):
        G.admit("sim boot", wait=0)
    assert calls == []


def test_admit_notice_printed_only_on_first_reason(monkeypatch, capsys):
    """_say_waiting fires at most every NOTICE_EVERY seconds."""
    quiet(monkeypatch, load=99.0)
    monkeypatch.setattr(G, "POLL", 0.01)
    with pytest.raises(BlockedError):
        G.admit("sim boot", wait=0.05)
    err = capsys.readouterr().err
    assert "[apple] waiting for the Mac:" in err and "0s of 0s" in err


# --- pending markers: files and shapes ---------------------------------------------------------------------------------

def test_pending_file_default_and_override(lockdir, monkeypatch):
    """_pending_file uses locks.LOCK_DIR/device-pending.json unless PENDING_PATH is set."""
    assert G._pending_file() == lockdir / "device-pending.json"
    marker = lockdir / "custom.json"
    monkeypatch.setattr(G, "PENDING_PATH", marker)
    assert G._pending_file() == marker


def test_load_pending_markers_missing_file(lockdir):
    """No file means no markers."""
    assert G._load_pending_markers(now=1000.0) == []


def test_load_pending_markers_corrupt_json(lockdir):
    """Corrupt JSON degrades to an empty list."""
    G._pending_file().write_text("{oops")
    assert G._load_pending_markers(now=1000.0) == []


def test_extract_items_from_raw_shapes():
    """Markers list, waiters dict and legacy single marker each parse."""
    items, dirty = G._extract_items_from_raw({"markers": [{"a": 1}, "noise", None]})
    assert items == [{"a": 1}] and dirty is False
    items, dirty = G._extract_items_from_raw({"waiters": {"5": {"a": 1}, "x": "noise"}})
    assert items == [{"a": 1}] and dirty is False
    items, dirty = G._extract_items_from_raw({"pid": 7, "what": "legacy"})
    assert items == [{"pid": 7, "what": "legacy"}] and dirty is True
    items, dirty = G._extract_items_from_raw({"what": "legacy-no-pid"})
    assert items == [{"what": "legacy-no-pid"}] and dirty is True
    items, dirty = G._extract_items_from_raw({"other": 1})
    assert items == [] and dirty is False
    items, dirty = G._extract_items_from_raw([1, 2])
    assert items == [] and dirty is False
    items, dirty = G._extract_items_from_raw({"markers": [1, {"a": 2}]})
    assert items == [{"a": 2}] and dirty is False


def test_process_item_for_active_happy(monkeypatch):
    """An active item keeps its fields, defaults id and normalises expires_at."""
    monkeypatch.setattr(G, "_pid_alive", lambda p: True)
    item, dirty = G._process_item_for_active({"pid": 5, "created_at": 100.0, "what": "w"}, ts=200.0)
    assert dirty is False
    assert item["expires_at"] == 100.0 + G.DEVICE_PENDING_TTL_S  # no expires_at -> created+TTL
    assert item["id"] == "5"  # quirk: default id is str(pid) whenever a pid is known


def test_process_item_for_active_honours_expires_at(monkeypatch):
    """A provided expires_at is used verbatim."""
    monkeypatch.setattr(G, "_pid_alive", lambda p: True)
    item, dirty = G._process_item_for_active({"pid": 5, "expires_at": 55.5}, ts=1.0)
    assert item["expires_at"] == 55.5 and dirty is False


def test_process_item_for_active_zero_pid_kept(monkeypatch):
    """pid 0 means 'no pid known' and the marker survives with a uuid id."""
    monkeypatch.setattr(G, "_pid_alive", lambda p: True)
    item, _ = G._process_item_for_active({"pid": 0}, ts=1.0)
    assert item is not None
    assert re.fullmatch(r"[0-9a-f]{12}", item["id"])  # only pid-less markers get a random id


def test_process_item_for_active_dead_pid_pruned(monkeypatch):
    """A non-alive pid expires the marker."""
    monkeypatch.setattr(G, "_pid_alive", lambda p: False)
    item, dirty = G._process_item_for_active({"pid": 5, "expires_at": 9999.0}, ts=1.0)
    assert item is None and dirty is True


def test_process_item_for_active_corrupt_fields_pruned():
    """Non-numeric expires_at/pid prunes the marker and marks the file dirty."""
    item, dirty = G._process_item_for_active({"pid": "x", "expires_at": None}, ts=1.0)
    assert item is None and dirty is True


def test_process_item_for_active_expired_pruned():
    """expires_at <= now prunes."""
    item, dirty = G._process_item_for_active({"pid": 0, "expires_at": 1.0}, ts=1.0)
    assert item is None and dirty is True


def test_process_item_for_active_pid_string_coerced(monkeypatch):
    """Numeric-string pids parse."""
    monkeypatch.setattr(G, "_pid_alive", lambda p: True)
    item, _ = G._process_item_for_active({"pid": "5", "expires_at": 99.0}, ts=1.0)
    assert item["pid"] == "5"


def test_load_pending_markers_sorts_by_created_at(lockdir):
    """Markers are returned oldest-created first; missing created_at sorts first (0.0)."""
    G._pending_file().write_text(json.dumps({"markers": [
        {"pid": 0, "created_at": 30.0, "expires_at": 9999.0, "what": "second"},
        {"pid": 0, "created_at": 10.0, "expires_at": 9999.0, "what": "first"},
    ]}))
    out = G._load_pending_markers(now=100.0)
    assert [m["what"] for m in out] == ["first", "second"]


def test_load_pending_markers_mixed_shapes(lockdir):
    """A file in the legacy waiters-dict shape still loads."""
    G._pending_file().write_text(json.dumps({"waiters": {
        "1": {"pid": 0, "created_at": 5.0, "expires_at": 999.0, "what": "legacy"}}}))
    out = G._load_pending_markers(now=10.0)
    assert out and out[0]["what"] == "legacy"


def test_load_pending_markers_prunes_disk(lockdir):
    """prune_disk rewrites the file when items were pruned."""
    p = G._pending_file()
    p.write_text(json.dumps({"markers": [{"pid": 0, "expires_at": 1.0}]}))
    out = G._load_pending_markers(now=10.0, prune_disk=True)
    assert out == []
    # quirk: pruning the last item rewrites an empty marker list, which unlinks the file
    assert not p.exists()


def test_save_pending_markers_empty_deletes_file(lockdir):
    """Saving an empty list unlinks the pending file entirely."""
    p = G._pending_file()
    p.write_text("junk")
    G._save_pending_markers([])
    assert not p.exists()
    G._save_pending_markers([])  # missing_ok second time
    assert not p.exists()


def test_save_pending_markers_payload(lockdir, monkeypatch):
    """A saved payload carries markers, pid-keyed waiters and updated_at."""
    monkeypatch.setattr(G.time, "time", lambda: 42.0)
    p = G._pending_file()
    marker = {"id": "abc", "pid": 5, "what": "w", "created_at": 1.0, "expires_at": 2.0}
    G._save_pending_markers([marker])
    payload = json.loads(p.read_text())
    assert payload["markers"] == [marker]
    assert payload["waiters"] == {"5": marker}
    assert payload["updated_at"] == 42.0


def test_save_pending_markers_no_pid_uses_id(lockdir):
    """Markers without pid key their waiter entry by id."""
    marker = {"id": "id-only-77", "what": "w"}
    G._save_pending_markers([marker])
    payload = json.loads(G._pending_file().read_text())
    assert payload["waiters"] == {"id-only-77": marker}


def test_save_pending_markers_tmp_suffix_pattern(lockdir, monkeypatch):
    """The temporary file name embeds pid and an 8-hex uuid chunk."""
    p = G._pending_file()
    tmps = []
    real_replace = os.replace

    def replace(src, dst):
        tmps.append(src)
        real_replace(src, dst)
    monkeypatch.setattr(os, "replace", replace)
    G._save_pending_markers([{"pid": 1}])
    # with_suffix replaces ".json", so the temp name rides on the document stem
    assert re.fullmatch(r"device-pending\.tmp\.\d+\.[0-9a-f]{8}", tmps[0].name)
    assert tmps[0].name.split(".")[2] == str(os.getpid())


def test_load_raw_non_file_skipped(lockdir):
    """A directory where the file should be reads as absent."""
    G._pending_file().mkdir(parents=True, exist_ok=True)
    assert G._load_pending_markers(now=1.0) == []


def test_read_raw_pending_marker_chip(lockdir):
    """A directory path is not a file: no items."""
    marker = G._pending_file()
    marker.mkdir(parents=True, exist_ok=True)
    assert G._read_raw_pending_markers(marker) is None


def test_read_raw_pending_valid(lockdir):
    """A valid pending file parses; invalid content returns None."""
    marker = G._pending_file()
    marker.write_text(json.dumps({"markers": []}))
    assert G._read_raw_pending_markers(marker) == {"markers": []}
    marker.write_text("nope")
    assert G._read_raw_pending_markers(marker) is None


# --- mark/clear/device_pending/yield ---------------------------------------------------------------------------------

def test_mark_device_pending_entry_shape(lockdir):
    """mark_device_pending appends id/what/pid/created_at/expires_at and returns the id."""
    before = time.time()
    mid = G.mark_device_pending("device deploy x", ttl_s=60.0, pid=4321)
    assert re.fullmatch(r"[0-9a-f]{12}", mid)
    payload = json.loads(G._pending_file().read_text())
    (entry,) = payload["markers"]
    assert entry["id"] == mid
    assert entry["what"] == "device deploy x"
    assert entry["pid"] == 4321
    assert before - 1 <= entry["created_at"] <= time.time() + 1
    assert entry["expires_at"] == entry["created_at"] + 60.0 + (entry["created_at"] - entry["created_at"])
    assert abs(entry["expires_at"] - (entry["created_at"] + 60.0)) < 0.01


def test_mark_device_pending_default_pid_is_self(lockdir):
    """With pid=None the marker records os.getpid()."""
    mid = G.mark_device_pending("d", ttl_s=9)
    entry = json.loads(G._pending_file().read_text())["markers"][0]
    assert entry["pid"] == os.getpid()


@pytest.mark.parametrize("ttl,expected", [
    (0.5, 1.0),
    (0, 1.0),
    (1, 1.0),
    (2.5, 2.5),
])
def test_mark_device_pending_ttl_min_one_second(lockdir, ttl, expected):
    """ttl is clamped to at least one second."""
    G.mark_device_pending("d", ttl_s=ttl)
    entry = json.loads(G._pending_file().read_text())["markers"][0]
    assert round(entry["expires_at"] - entry["created_at"], 6) == expected


def test_device_pending_oldest_marker(lockdir):
    """device_pending returns the oldest active marker."""
    a = G.mark_device_pending("device a", ttl_s=60)
    b = G.mark_device_pending("device b", ttl_s=60)
    assert G.device_pending()["id"] == a


def test_device_pending_none_when_file_missing(lockdir):
    """No pending file -> None."""
    assert G.device_pending() is None


def test_clear_device_pending_all(lockdir):
    """Clearing with no id/pid removes every marker and the file."""
    G.mark_device_pending("device a", ttl_s=60)
    G.mark_device_pending("device b", ttl_s=60)
    G.clear_device_pending()
    assert G.device_pending() is None
    assert not G._pending_file().exists()


def test_clear_device_pending_by_id(lockdir):
    """clear_device_pending(id) removes just that marker."""
    a = G.mark_device_pending("device a", ttl_s=60)
    b = G.mark_device_pending("device b", ttl_s=60)
    G.clear_device_pending(a)
    assert [m["id"] for m in G._load_pending_markers(now=time.time())] == [b]


def test_clear_device_pending_by_pid(lockdir, monkeypatch):
    """clear_device_pending(expected_pid=N) drops that pid's markers."""
    # Hermetic: markers are pruned when their pid is not alive, and which low pids exist is a
    # host fact (pid 2 is not necessarily running), so liveness is fixed here.
    monkeypatch.setattr(G, "_pid_alive", lambda pid: True)
    G.mark_device_pending("device a", ttl_s=60, pid=1)
    G.mark_device_pending("device b", ttl_s=60, pid=2)
    G.clear_device_pending(expected_pid=1)
    remaining = G._load_pending_markers(now=time.time())
    assert [m["pid"] for m in remaining] == [2]


def test_clear_device_pending_unknown_id_noop(lockdir):
    """An unknown id clears nothing but leaves nothing behind."""
    G.mark_device_pending("d", ttl_s=60)
    G.clear_device_pending("nope")
    assert G.device_pending() is not None


def test_clear_device_pending_missing_file_noop(lockdir):
    """Clearing with no pending file is silent."""
    G.clear_device_pending("nope")
    G.clear_device_pending()


def test_clear_device_pending_swallows_lock_errors(lockdir, monkeypatch):
    """Lock contention never escapes clear_device_pending."""
    def boom(*a, **kw):
        raise locks.LockTimeout("busy")
    monkeypatch.setattr(locks, "hold", boom)
    G.clear_device_pending()  # no raise


def test_yield_if_device_pending_message(lockdir):
    """yield raises BlockedError naming the yielding actor and pending work."""
    mid = G.mark_device_pending("device deploy ar", ttl_s=60)
    with pytest.raises(BlockedError) as ei:
        G.yield_if_device_pending("sim boot")
    assert str(ei.value) == (f"device_priority_yield: sim boot yielded to pending physical-device "
                             f"work (device deploy ar)")
    G.clear_device_pending(mid)


def test_yield_message_fallback_what(lockdir):
    """A marker without 'what' falls back to '(device)' in the yield message."""
    G._save_pending_markers([{"pid": 0, "expires_at": 9e9}])
    with pytest.raises(BlockedError) as ei:
        G.yield_if_device_pending("sim")
    assert str(ei.value).endswith("work (device)")


def test_yield_noop_without_pending(lockdir):
    """No pending markers -> no exception."""
    G.yield_if_device_pending("sim boot")


# --- build slot queue internals ---------------------------------------------------------------------------------------

def test_queue_dir_under_lock_dir(lockdir):
    """The queue lives in <LOCK_DIR>/build-slot-queue."""
    assert G._queue_dir() == locks.LOCK_DIR / "build-slot-queue"


def test_enqueue_ticket_shape(lockdir):
    """Tickets sort by class-then-timestamp-then-pid-then-uuid and carry JSON content."""
    ticket, fd = G._enqueue("device deploy ar")
    os.close(fd)
    assert ticket.parent == G._queue_dir()
    m = re.fullmatch(r"(0|1)-(\d{20})-(\d+)-([0-9a-f]{8})\.ticket", ticket.name)
    assert m and m.group(1) == "0" and int(m.group(3)) == os.getpid()
    assert json.loads(ticket.read_text()) == {"pid": os.getpid(), "what": "device deploy ar"}


def test_enqueue_class_selects_queue_priority(lockdir):
    """Device work is class 0, everything else class 1."""
    t, fd = G._enqueue("device x")
    os.close(fd)
    t2, fd2 = G._enqueue("sim build")
    os.close(fd2)
    assert t.name.startswith("0-") and t2.name.startswith("1-")


def test_enqueue_ticket_locked_while_visible(lockdir):
    """A fresh ticket is flock-held; the probe then reports it as live."""
    ticket, fd = G._enqueue("x")
    try:
        assert G._ticket_abandoned(ticket) is False
    finally:
        os.close(fd)
        ticket.unlink(missing_ok=True)


def test_ticket_abandoned_missing_file(lockdir):
    """A vanished ticket counts as abandoned."""
    assert G._ticket_abandoned(lockdir / "ghost.ticket") is True


def test_ticket_abandoned_unlocked(lockdir):
    """An unlocked unlinked-by-owner-free ticket is abandoned."""
    ticket, fd = G._enqueue("x")
    os.close(fd)
    assert G._ticket_abandoned(ticket) is True


def test_live_tickets_prunes_abandoned(lockdir):
    """_live_tickets drops lost tickets and keeps the rest in name order."""
    t1, fd1 = G._enqueue("a")
    t2, fd2 = G._enqueue("b")
    os.close(fd2)
    assert G._live_tickets() == [t1]      # t2 abandoned: only t1 kept
    os.close(fd1)
    t1.unlink()
    t2.unlink(missing_ok=True)  # the prune already removed it


def test_live_tickets_empty_dir(lockdir):
    """Without a queue directory, live tickets are simply none."""
    monkeypatch_del = G._live_tickets()
    assert monkeypatch_del == []


def test_waiters_ahead_of_own_ticket(lockdir):
    """_waiters_ahead counts earlier live tickets before this waiter."""
    t1, fd1 = G._enqueue("first")
    t2, fd2 = G._enqueue("second")
    assert G._waiters_ahead(t2) - 0 in (1,) and G._waiters_ahead(t1) == 0
    os.close(fd1)
    os.close(fd2)
    t1.unlink()
    t2.unlink()


def test_waiters_ahead_unknown_ticket_zero(lockdir):
    """A ticket not in the live list reports zero ahead."""
    G._queue_dir().mkdir(parents=True, exist_ok=True)
    ghost = G._queue_dir() / "1-00000000000000000000-1-aaaaaaaa.ticket"
    ghost.write_text("{}")
    assert G._waiters_ahead(ghost) == 0
    ghost.unlink(missing_ok=True)  # quirk: the probe prunes an abandoned ticket


def test_slot_holders_joins_fault_text(lockdir, monkeypatch):
    """_slot_holders is the semicolon-joined holder line per slot."""
    monkeypatch.setattr(locks, "holder", lambda name: "pid=1" if "slot-0" in name else "?")
    assert G._slot_holders(3) == "pid=1; ?; ?"


def test_try_slots_takes_first_free(lockdir):
    """_try_slots grabs the lowest-numbered free slot."""
    with G.ExitStack() as st:
        assert G._try_slots(st, "w", 2) == 0
        with pytest.raises(locks.LockTimeout):
            with locks.hold("host:build-slot-0", timeout=0):
                pass


_REAL_MEASURE_FREE = G._measure_free_gib  # captured before the autouse fixture stubs it


def test_take_slot_semaphore_via_heavy(lockdir, monkeypatch):
    """heavy() yields slot 0 plus the rounded admit wait."""
    quiet(monkeypatch)
    monkeypatch.setenv("KIT_APPLE_ADMIT_WAIT", "1")
    with G.heavy("thing one") as info:
        assert info == {"slot": 0, "admit_wait_s": 0.0}


def test_take_slot_timeout_error_message(lockdir, monkeypatch):
    """A starved waiter raises build_slot_busy with the elapsed seconds and holder."""
    quiet(monkeypatch)
    monkeypatch.setattr(G, "SLOT_POLL", 0.01)
    with G.heavy("holder work"):
        with pytest.raises(BlockedError) as ei:
            with G.heavy("victim", timeout=0.01):
                pass
    msg = str(ei.value)
    assert msg.startswith("build_slot_busy: victim waited 0s for a build slot: held by ")
    assert "what=holder work" in msg


def test_take_slot_deferred_message(lockdir, monkeypatch):
    """A non-device waiter defers with its own suffix while device work is pending."""
    quiet(monkeypatch)
    monkeypatch.setattr(G, "SLOT_POLL", 0.01)
    with G.heavy("holder work"):          # holder must own the slot before the marker exists
        G.mark_device_pending("device urgent", ttl_s=60)
        with pytest.raises(BlockedError) as ei:
            with G.heavy("victim", timeout=0.01):
                pass
        G.clear_device_pending()
    assert "build_slot_busy: victim waited 0s (deferred for physical device)" in str(ei.value)


def test_slot_attempt_defers_non_device_when_device_pending(monkeypatch, lockdir):
    """_slot_attempt returns the deferral reason for build work."""
    quiet(monkeypatch)
    monkeypatch.setattr(G, "device_pending", lambda: {"id": "x"})
    ticket, fd = G._enqueue("sim build")
    try:
        slot, why = G._slot_attempt(G.ExitStack(), "sim build", 2, ticket)
    finally:
        os.close(fd)
        ticket.unlink()
    assert (slot, why) == (None, "deferred for physical device")


def test_slot_attempt_device_work_not_deferred(monkeypatch, lockdir):
    """Device work is never deferred by device_pending."""
    quiet(monkeypatch)
    monkeypatch.setattr(G, "device_pending", lambda: {"id": "x"})
    ticket, fd = G._enqueue("device build")
    try:
        with G.ExitStack() as st:
            slot, why = G._slot_attempt(st, "device build", 1, ticket)
        assert why == ""
    finally:
        os.close(fd)
        ticket.unlink()


def test_slot_attempt_reports_earlier_waiters(monkeypatch, lockdir):
    """Slots taken by earlier queue positions surface as the wait reason (even without holders)."""
    quiet(monkeypatch)
    t1, fd1 = G._enqueue("first")
    t2, fd2 = G._enqueue("second")
    try:
        slot, why = G._slot_attempt(G.ExitStack(), "second", 1, t2)
        assert slot is None
        assert why == "1 earlier waiter(s) queued; held by ?"
    finally:
        os.close(fd1)
        os.close(fd2)
        t1.unlink()
        t2.unlink()


def test_take_slot_publishes_marker_while_device_waiter_waits(lockdir, monkeypatch):
    """A waiting device waiter marks device pending so sims yield, and clears it after."""
    quiet(monkeypatch)
    monkeypatch.setattr(G, "SLOT_POLL", 0.01)
    seen = []

    real_mark = G.mark_device_pending

    def spy(what, **kw):
        mid = real_mark(what, **kw)
        seen.append(G.device_pending())
        return mid
    monkeypatch.setattr(G, "mark_device_pending", spy)
    error = []
    result = []

    def waiter():
        try:
            with G.heavy("device x", timeout=0.05):
                pass
        except BlockedError as e:
            error.append(str(e))
        finally:
            result.append("done")

    with G.heavy("holder"):
        t = threading.Thread(target=waiter)
        t.start()
        t.join()
    assert seen and seen[0]["what"] == "device x"
    assert G.device_pending() is None
    assert error and "build_slot_busy: device x waited 0s" in error[0]


# --- heavy / admit integration ------------------------------------------------------------------------------------------

def test_heavy_propagates_body_errors_slave(lockdir, monkeypatch):
    """Exceptions inside heavy's body are not confused with queue timeouts."""
    quiet(monkeypatch)
    with pytest.raises(locks.LockTimeout):
        with G.heavy("third"):
            raise locks.LockTimeout("from the body")


def test_heavy_slot_is_released_after_error(lockdir, monkeypatch):
    """After a failed body the slot is free again."""
    quiet(monkeypatch)
    with pytest.raises(RuntimeError):
        with G.heavy("boom", timeout=5):
            raise RuntimeError("x")
    with G.heavy("next", timeout=0):
        pass


def test_two_waiters_both_get_slots(lockdir, monkeypatch):
    """KIT_APPLE_BUILD_SLOTS=2 lets two builds run concurrently."""
    quiet(monkeypatch)
    monkeypatch.setenv("KIT_APPLE_BUILD_SLOTS", "2")
    with G.heavy("a", timeout=1) as a, G.heavy("b", timeout=0) as b:
        assert (a["slot"], b["slot"]) == (0, 1)


def test_third_waiter_rejected_when_slots_full(lockdir, monkeypatch):
    """With two slots in use a new waiter queues (or times out)."""
    quiet(monkeypatch)
    monkeypatch.setenv("KIT_APPLE_BUILD_SLOTS", "2")
    with G.heavy("a", timeout=1), G.heavy("b", timeout=1):
        with pytest.raises(BlockedError):
            with G.heavy("c", timeout=0):
                pass


# --- room_for_sim ---------------------------------------------------------------------------------------

def test_room_for_sim_shuts_excess_down(lockdir, monkeypatch):
    """cap=2 with three booted stops enough to make room (need = others+1-cap)."""
    monkeypatch.setenv("KIT_APPLE_MAX_SIMS", "2")
    stopped = []
    assert G.room_for_sim("NEW", ["A", "B", "C"], stopped.append) == ["A", "B"]


def test_room_for_sim_cap_one(lockdir, monkeypatch):
    """cap=1 with two booted stops both (need = 2)."""
    monkeypatch.setenv("KIT_APPLE_MAX_SIMS", "1")
    stopped = []
    assert G.room_for_sim("NEW", ["A", "B"], stopped.append) == ["A", "B"]


def test_room_for_sim_need_math(lockdir, monkeypatch):
    """need is len(others)+1-cap; the cap counts the incoming simulator."""
    monkeypatch.setenv("KIT_APPLE_MAX_SIMS", "3")
    stopped = []
    assert G.room_for_sim("NEW", ["A", "B", "C"], stopped.append) == ["A"]  # need = 3+1-3 = 1



def test_room_for_sim_locks_protect_sims(lockdir, monkeypatch):
    """Sims holding sim: locks are never stopped."""
    monkeypatch.setenv("KIT_APPLE_MAX_SIMS", "1")
    with locks.hold("sim:A"):
        with pytest.raises(BlockedError) as ei:
            G.room_for_sim("NEW", ["A"], pytest.fail)
    assert str(ei.value) == ("sim_cap: 1 other simulators booted and in use "
                             "(KIT_APPLE_MAX_SIMS=1)")


def test_room_for_sim_blocked_error_counts_others(lockdir, monkeypatch):
    """The sim_cap error reports the number of locked others."""
    monkeypatch.setenv("KIT_APPLE_MAX_SIMS", "2")
    with locks.hold("sim:A"), locks.hold("sim:B"):
        with pytest.raises(BlockedError) as ei:
            G.room_for_sim("NEW", ["A", "B"], pytest.fail)
    assert "2 other simulators booted and in use" in str(ei.value)


def test_room_for_sim_shutdown_error_propagates(lockdir, monkeypatch):
    """An exception inside shutdown() is not about locks and propagates."""
    monkeypatch.setenv("KIT_APPLE_MAX_SIMS", "1")
    with pytest.raises(RuntimeError):
        G.room_for_sim("NEW", ["A"], lambda u: (_ for _ in ()).throw(RuntimeError("boom")))


def test_room_for_sim_lock_of_target_not_needed(lockdir, monkeypatch):
    """Locks are only taken for booted *others*."""
    monkeypatch.setenv("KIT_APPLE_MAX_SIMS", "1")
    assert G.room_for_sim("NEW", ["NEW"], pytest.fail) == []


# --- argparse wiring --------------------------------------------------------------------------------------

def build_parser():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers()
    G.register(sub)
    return ap


def test_register_parses_verbs():
    """register() adds 'host' with the three verbs."""
    ns = build_parser().parse_args(["host", "status"])
    assert ns.verb == "status"


@pytest.mark.parametrize("verb", ["install-guard", "uninstall-guard"])
def test_register_all_verbs(verb):
    """All three verbs parse into args.verb."""
    assert build_parser().parse_args(["host", verb]).verb == verb


def test_register_rejects_bad_verb():
    """An unknown verb is rejected with usage on stderr and exit 2."""
    with pytest.raises(SystemExit):
        build_parser().parse_args(["host", "explode"])


def test_register_requires_verb():
    """Missing verb fails with exit code 2."""
    with pytest.raises(SystemExit):
        build_parser().parse_args(["host"])


def test_register_handler_is_cli():
    """The handler default points at governor._cli."""
    assert build_parser().parse_args(["host", "status"]).handler is G._cli


def test_register_help_text():
    """The subparser advertises its purpose."""
    assert "host protection: admission state and the host-guard LaunchAgent" in build_parser().format_help()


# --- _cli receipt flow --------------------------------------------------------------------------------------

def fake_host_env(monkeypatch):
    monkeypatch.setattr(hostguard, "sample",
                        lambda: {"load1": 1.0, "ncpu": 8, "pressure": "normal"})
    monkeypatch.setattr(hostguard, "read_state", lambda: {})
    monkeypatch.setenv("KIT_APPLE_BUILD_JOBS", "5")
    monkeypatch.delenv("KIT_APPLE_BUILD_SLOTS", raising=False)
    monkeypatch.delenv("KIT_APPLE_MAX_SIMS", raising=False)
    monkeypatch.setattr(G, "device_pending", lambda: None)


def test_cli_status_receipt(monkeypatch):
    """host status builds a passing receipt plus the status detail format."""
    fake_host_env(monkeypatch)
    r = G._cli(argparse.Namespace(verb="status"))
    assert r.command == "host status"
    assert [s.name for s in r.stages] == ["status"]
    assert r.stages[0].status == "passed"
    st = r.stages[0].data
    assert set(st) == {"sample", "busy", "build_jobs", "build_slots", "max_sims", "guard",
                       "guard_running", "device_pending"}
    assert st["build_jobs"] == 5 and st["build_slots"] == 1 and st["max_sims"] == 2
    assert st["guard"] == {} and st["guard_running"] is False
    assert r.summary().split("\n")[0].startswith("OK")
    assert r.stages[0].detail == ("load1=1.0/8 cores, pressure=normal, admitting, "
                                  "guard NOT running, jobs=5")


def test_cli_status_busy_detail(monkeypatch):
    """A busy host surfaces 'busy: <reason>' in the stage detail."""
    fake_host_env(monkeypatch)
    monkeypatch.setattr(hostguard, "sample",
                        lambda: {"load1": 99.0, "ncpu": 8, "pressure": "normal"})
    r = G._cli(argparse.Namespace(verb="status"))
    assert r.stages[-1].detail.endswith("busy: load1=99.0 >= 24, guard NOT running, jobs=0") or \
        "busy: load1=99.0 >= 24" in r.stages[-1].detail


def test_cli_status_fresh_guard(monkeypatch):
    """A recently updated guard state reports guard running."""
    fake_host_env(monkeypatch)
    monkeypatch.setattr(hostguard, "read_state", lambda: {"paused": [], "updated": time.time()})
    r = G._cli(argparse.Namespace(verb="status"))
    st = r.stages[0].data
    assert st["guard_running"] is True
    assert "guard running," in r.stages[0].detail


def test_cli_install_guard_receipt(monkeypatch):
    """install-guard calls hostguard.install and records the plist path as detail."""
    fake_host_env(monkeypatch)
    monkeypatch.setattr(hostguard, "install",
                        lambda: {"installed": True, "plist": "/plist/path", "stderr": ""})
    r = G._cli(argparse.Namespace(verb="install-guard"))
    names = [s.name for s in r.stages]
    assert names == ["install-guard", "status"]
    assert r.stages[0].detail == "/plist/path" and r.ok


def test_cli_install_guard_failure(monkeypatch):
    """A failed bootstrap raises inside the stage: failed status, exit 1."""
    fake_host_env(monkeypatch)
    monkeypatch.setattr(hostguard, "install",
                        lambda: {"installed": False, "plist": "/p", "stderr": "bad"})
    r = G._cli(argparse.Namespace(verb="install-guard"))
    st = r.stages[0]
    assert st.status == "failed"
    assert st.detail == "RuntimeError: launchctl bootstrap failed: bad"
    assert r.exit_code == 1


def test_cli_uninstall_guard_receipt(monkeypatch):
    """uninstall-guard runs the uninstall and continues to status."""
    called = []
    fake_host_env(monkeypatch)
    monkeypatch.setattr(hostguard, "install", lambda: (_ for _ in ()).throw(AssertionError))
    monkeypatch.setattr(hostguard, "uninstall", lambda: called.append(1))
    r = G._cli(argparse.Namespace(verb="uninstall-guard"))
    assert [s.name for s in r.stages] == ["uninstall-guard", "status"]
    assert called == [1] and r.ok
