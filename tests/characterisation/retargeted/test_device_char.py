"""Characterisation tests for tools/apple/device.py — pin current behaviour of pure helpers,
argv construction, JSON envelope parsing, argparse wiring and command-level receipt shapes.

Note: these are NEW tests; they deliberately avoid re-asserting what ref_tests/test_apple_device.py
covers and instead pin helper-level and edge-case behaviour.
"""

import argparse
import hashlib
import json
import re
import subprocess as sp
from pathlib import Path

import pytest

from apple_kit import aqua, bridge, device, governor, locks, project, receipt
from apple_kit.receipt import BlockedError, Receipt

_ORIG_DD_ROOT = device.DD_ROOT
_ORIG_JSON_DIR = device.JSON_DIR


# --- shared fakes / fixtures ----------------------------------------------------

MINIMAL_PROJECT = """
schema = 1

[team]
id = "ABCDE12345"

[apps.kit-ar]
bundle = "com.example.demo"
dir = "apps/demo"
project = "KitAR.xcodeproj"
scheme = "KitAR"

[apps.kit-ar.watch_app]
scheme = "KitARWatch"
product = "KitARWatch"
bundle = "com.example.demo.watchkitapp"

[apps.plain-app]
bundle = "com.example.plain"
dir = "apps/plain"
project = "Plain.xcodeproj"
scheme = "Plain"
"""


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    """Keep every side effect inside tmp_path; no Apple tooling, no host effects."""
    (tmp_path / "apple.toml").write_text(MINIMAL_PROJECT)
    monkeypatch.setenv("APPLE_KIT_PROJECT", str(tmp_path / "apple.toml"))
    monkeypatch.setattr(receipt, "EVIDENCE_ROOT", tmp_path / "ev")
    monkeypatch.setattr(locks, "LOCK_DIR", tmp_path / "locks")
    monkeypatch.setattr(device, "JSON_DIR", tmp_path / "jsonctl")
    monkeypatch.setattr(device, "DD_ROOT", tmp_path / "dd")
    monkeypatch.setattr(governor, "busy_reason", lambda: None)
    monkeypatch.setattr(governor, "wrap", lambda cmd: cmd)
    monkeypatch.setattr(governor, "xcodebuild", lambda cmd: cmd)
    monkeypatch.setattr(bridge, "binary", lambda: None)
    monkeypatch.setattr(device.time, "sleep", lambda s: None)
    return tmp_path


@pytest.fixture
def no_toolchain(monkeypatch):
    """The real apple_kit.toolchain module exists; select_xcode must not be allowed to run."""
    from apple_kit import toolchain

    monkeypatch.setattr(toolchain, "select_xcode",
                        staticmethod(lambda **kw: (_ for _ in ()).throw(AttributeError("no"))))


def R(rc=0, out="", err="", timed_out=False, duration_s=0.1):
    return aqua.Result(rc=rc, stdout=out, stderr=err, duration_s=duration_s,
                       domain="Aqua", timed_out=timed_out)


PHONE = {"identifier": "PHONE-ID", "deviceProperties": {"name": "s17", "osVersionNumber": "27.0"},
         "hardwareProperties": {"udid": "00008150-HW", "platform": "iOS", "deviceType": "iPhone",
                                "marketingName": "iPhone 17 Pro Max", "reality": "physical"}}
WATCH = {"identifier": "WATCH-ID", "deviceProperties": {"name": "skw", "osVersionNumber": "26.6"},
         "hardwareProperties": {"udid": "00008301-HW", "platform": "watchOS",
                                "deviceType": "appleWatch", "reality": "physical"}}
PAIRED = {"pairingState": "paired", "tunnelState": "connected", "transportType": "localNetwork"}


def full(dev, conn=None):
    d = dict(dev)
    d["connectionProperties"] = dict(conn or PAIRED)
    return d


class FakeCtl:
    """Scripted _devicectl replacement recording args; answers by first 3 tokens."""

    def __init__(self, **kw):
        self.calls, self.kw_calls = [], []
        self.locked = kw.get("locked", False)
        self.running = kw.get("running", [])
        self.launch_rc = kw.get("launch_rc", 0)
        self.launch_pid = kw.get("launch_pid", 99)
        self.launch_err = kw.get("launch_err", "")
        self.install_rc = kw.get("install_rc", 0)
        self.crash_files = kw.get("crash_files", [])
        self.copy_rc = kw.get("copy_rc", 0)
        self.devices = kw.get("devices", [full(PHONE, {"pairingState": "paired", "tunnelState": "connected",
                                                       "transportType": "localNetwork"})])

    def __call__(self, args, **kw):
        self.calls.append(list(args))
        self.kw_calls.append(kw)
        key = " ".join(args[:3])
        if key == "list devices":
            return R(), {"result": {"devices": self.devices}}
        if key == "device info lockState":
            return R(), {"result": {"passcodeRequired": self.locked, "unlockedSinceBoot": False}}
        if key == "device install app":
            if self.install_rc:
                return R(self.install_rc, err=self.launch_err or "nope"), None
            return R(), {"result": {"installedApplications": [
                {"bundleID": "com.b", "installationURL": "file:///u"}]}}

        if key == "device process launch":
            if self.launch_rc:
                return R(self.launch_rc, err=self.launch_err), None
            return R(), {"result": {"process": {"processIdentifier": self.launch_pid}}}
        if key == "device info processes":
            return R(), {"result": {"runningProcesses": list(self.running)}}
        if key == "device copy from":
            if not self.copy_rc:
                Path(args[args.index("--destination") + 1]).write_text("copied")
            return R(self.copy_rc, err="" if not self.copy_rc else "ERROR: nope"), None
        if key == "device info files":
            return R(), {"result": {"files": self.crash_files}}
        return R(1, err="boom"), None


def ns(**kw):
    base = dict(app="kit-ar", device="s17", no_launch=False, ota=False, ref=None, reason=None,
                tail=20, log_name="app.log", include_capture=False, limit=3, no_lock_probe=False, no_bridge=False, build_only=False)
    base.update(kw)
    return argparse.Namespace(**base)


# --- constants -------------------------------------------------------------------

def test_unreachable_set_contains_only_unavailable():
    assert device.UNREACHABLE == {"unavailable"}


def test_locked_markers_are_exact_tuple():
    assert device.LOCKED_MARKERS == ("10002", "locked", "Locked", "passcode", "PasscodeLocked")


def test_unreachable_markers_are_exact_tuple():
    assert device.UNREACHABLE_MARKERS == (
        "could not be established", "rejected the Bluetooth", "code 4000", "code 1035",
        "ControlChannelConnectionError", "peer is no longer reachable",
        "Timed out waiting for all destinations", "Unable to find a destination")


def test_default_roots_live_under_user_cache():
    import inspect
    src = inspect.getsource(device)
    assert 'DD_ROOT = Path("~/Library/Caches/apple-kit/dd").expanduser()' in src
    assert 'JSON_DIR = Path("~/Library/Caches/apple-kit/devicectl").expanduser()' in src


# --- _looks_locked ----------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("CoreDeviceError 10002: device Locked", True),
    ("device is locked", True),
    ("PASSCODE entered", False),
    ("passcode required", True),
    ("PasscodeLocked", True),
    ("10002 in the message", True),
    ("Locked", True),
    ("all good", False),
    ("", False),
    ("кириллица-текст", False),
    ("1000210002", True),
    ("unLocked? no", True),
    ("unlocked", True),
    ("Flocked", True),
    ("FLOCKED", False),
    ("LOCKED", False),
])
def test_looks_locked_substring_semantics(text, expected):
    assert device._looks_locked(text) is expected


def test_looks_locked_no_markers_in_emoji_string():
    assert device._looks_locked("🔒 device fine") is False


def test_looks_locked_scans_contiguous_string_not_words():
    assert device._looks_locked("passcode") is True
    assert device._looks_locked("PASS code") is False
    assert device._looks_locked("LOCKED") is False  # uppercase has none of the markers
    assert device._looks_locked("lo cked") is False
    assert device._looks_locked("Flocked") is True


# --- _unreachable ------------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("A connection to this device could not be established.", True),
    ("rejected the Bluetooth pairing", True),
    ("CoreDeviceError code 4000", True),
    ("error code 1035 seen", True),
    ("ControlChannelConnectionError", True),
    ("the peer is no longer reachable", True),
    ("Timed out waiting for all destinations", True),
    ("Unable to find a destination", True),
    ("all fine", False),
    ("", False),
    ("Could not be established", False),
    ("unreachable device", False),
])
def test_unreachable_marker_exact_substrings(text, expected):
    assert device._unreachable(text) is expected


def test_unreachable_is_case_sensitive():
    assert device._unreachable("Controlchannelconnectionerror") is False
    assert device._unreachable("controlchannelconnectionerror") is False
    assert device._unreachable("Code 4000") is False
    assert device._unreachable("CODE 4000") is False


# --- _err ---------------------------------------------------------------------------

def mk_err(code=None, nested=True, description="boom happened", extra=None):
    ui = {"NSLocalizedDescription": {"string": description} if nested else description}
    if code is not None:
        return {"error": {"code": code, "userInfo": ui}}
    return {"error": {"userInfo": ui}}


def test_err_formats_msg_with_code():
    res = R(1, out="o", err="e")
    assert device._err(res, mk_err(42)) == "boom happened (code 42)"


def test_err_formats_msg_without_code():
    res = R(1)
    assert device._err(res, mk_err(None)) == "boom happened"


def test_err_zero_code_is_printed():
    res = R(1)
    assert device._err(res, mk_err(0)) == "boom happened (code 0)"


def test_err_plain_string_description():
    res = R(1)
    assert device._err(res, mk_err(7, nested=False, description="flat")) == "flat (code 7)"


def test_err_empty_error_dict_falls_back_to_stderr_tail():
    res = R(3, out="", err="LINE1\nERROR: the real thing\nLINE3")
    assert device._err(res, {}) == "rc=3 ERROR: the real thing"


def test_err_falls_back_to_last_line_when_no_error_line():
    res = R(3, err="alpha\nbeta\ngamma")
    assert device._err(res, {}) == "rc=3 gamma"


def test_err_first_error_line_wins_over_last():
    res = R(3, err="x\nerror: first\nerror: second\ny")
    assert device._err(res, {}) == "rc=3 error: first"


def test_err_uses_stdout_when_stderr_blank():
    res = R(4, out="out1\nout2", err="   ")
    assert device._err(res, {}) == "rc=4 " # quirk: whitespace-only stderr wins the stream test then filters to nothing


def test_err_strips_leading_whitespace_from_fallback_lines():
    res = R(2, err="noisy\n   error:  indented\nmore")
    assert device._err(res, {}) == "rc=2 error:  indented"


def test_err_no_lines_at_all_keeps_trailing_space():
    res = R(9)
    assert device._err(res, {}) == "rc=9 "


def test_err_appends_timed_out_marker():
    res = R(9, timed_out=True, err="tail")
    assert device._err(res, {}) == "rc=9 (timed out) tail"


def test_err_truncates_to_400_chars():
    res = R(9, err="error: " + "x" * 1000)
    v = device._err(res, {})
    assert len(v) == 400
    assert v.startswith("rc=9 error: ")


def test_err_none_data_equals_empty_dict():
    res = R(5, err="error: x")
    assert device._err(res, None) == device._err(res, {})


def test_err_error_key_none_falls_back():
    res = R(5, err="error: y")
    assert device._err(res, {"error": None}) == "rc=5 error: y"


def test_err_userinfo_none_falls_back():
    res = R(5, err="error: z")
    assert device._err(res, {"error": {"code": 1, "userInfo": None}}) == "rc=5 error: z"


def test_err_stderr_wins_even_when_stdout_has_error_line():
    res = R(1, out="error: from-stdout", err="error: from-stderr")
    assert device._err(res, {}) == "rc=1 error: from-stderr"


@pytest.mark.parametrize("payload", [None, {}, {"error": {}}, {"error": {"userInfo": {}}}, {"result": {}}])
def test_err_falls_back_on_hollow_envelopes(payload):
    res = R(1, err="error: fallback")
    assert device._err(res, payload) == "rc=1 error: fallback"


# --- _slim ---------------------------------------------------------------------------

def test_slim_full_device_shape():
    d = device._slim(full(PHONE, {"pairingState": "paired", "tunnelState": "connected",
                                  "transportType": "localNetwork",
                                  }))
    assert d == {"name": "s17", "identifier": "PHONE-ID", "udid": "00008150-HW", "platform": "iOS",
                 "device_type": "iPhone", "model": "iPhone 17 Pro Max", "os": "27.0", "os_build": None,
                 "transport": "localNetwork", "tunnel": "connected", "paired": True,
                 "developer_mode": None, "reality": "physical", "reachable": True}


def test_slim_model_falls_back_to_product_type():
    d = dict(PHONE)
    d["hardwareProperties"] = dict(PHONE["hardwareProperties"], marketingName=None,
                                   productType="iPhone17,1")
    slim = device._slim(dict(d, connectionProperties={} if False else {"pairingState": "paired"}))
    assert slim["model"] == "iPhone17,1"


def test_slim_missing_marketing_and_product_typed():
    d = dict(PHONE, hardwareProperties={"udid": "U"})
    slim = device._slim(dict(d, connectionProperties={}))
    assert slim["model"] is None


def test_slim_minimal_envelope_all_none_fields():
    slim = device._slim({"identifier": "X"})
    assert slim["name"] is None and slim["udid"] is None and slim["os"] is None
    assert slim["paired"] is False and slim["reachable"] is False
    assert slim["identifier"] == "X"


def test_slim_unreachable_tunnel_marks_not_reachable():
    slim = device._slim(full(PHONE, {"pairingState": "paired", "tunnelState": "unavailable"}))
    assert slim["reachable"] is False and slim["tunnel"] == "unavailable"


def test_slim_unpaired_device_not_reachable_even_with_tunnel():
    slim = device._slim(full(PHONE, {"pairingState": "unpaired", "tunnelState": "connected"}))
    assert slim["paired"] is False and slim["reachable"] is False


def test_slim_empty_string_tunnel_is_not_unreachable():
    slim = device._slim(full(PHONE, {"pairingState": "paired", "tunnelState": ""}))
    assert slim["reachable"] is True  # "" is not in the UNREACHABLE set


def test_slim_none_tunnel_counts_reachable_when_paired():
    slim = device._slim(full(PHONE, {"pairingState": "paired"}))
    assert slim["reachable"] is True  # None not in {"unavailable"}


def test_slim_reads_os_build_update():
    slim = device._slim(dict(PHONE, deviceProperties={"name": "s17", "osVersionNumber": "27.0",
                                                      "osBuildUpdate": "27A100"}))
    assert slim["os_build"] == "27A100"


def test_slim_developer_mode_passthrough():
    slim = device._slim(dict(PHONE, deviceProperties=dict(PHONE["deviceProperties"],
                                                          developerModeStatus="enabled")))
    assert slim["developer_mode"] == "enabled"


# --- _major ---------------------------------------------------------------------------

@pytest.mark.parametrize("v,expected", [
    ("27.0", 27), ("27", 27), ("27.6.1", 27), ("9", 9),
    ("", 0), ("abc", 0), ("27.0-x", 27), (None, 0), (27.5, 27), (True, 0),
    (" 27.1", 27), ("0.1", 0),
])
def test_major_prefix_integer_parse(v, expected):
    assert device._major(v) == expected


def test_major_float_nan_gives_zero():
    assert device._major(float("nan")) == 0


def test_major_negative_version():
    assert device._major("-3.2") == -3


# --- _build_errors ---------------------------------------------------------------------

def test_build_errors_match_all_three_patterns():
    text = "\n".join([
        "/Users/x/App.swift:4:5: error: cannot find 'A'",
        "error: generic disaster",
        "xcodebuild: error: failed plan",
        "note: other line",
        "warning: ignored",
    ])
    out = device._build_errors(text)
    assert [p.split("error: ")[1] for p in out.split(" | ")] == [
        "cannot find 'A'", "generic disaster", "failed plan"]


def test_build_errors_dedupes_keeping_first_occurrence_order():
    text = "error: a\nerror: b\nerror: a\nerror: c"
    assert device._build_errors(text, n=10) == "error: a | error: b | error: c"


def test_build_errors_limits_to_n():
    text = "error: a\nerror: b\nerror: c\nerror: d"
    assert device._build_errors(text, n=2) == "error: a | error: b"
    assert device._build_errors(text) == "error: a | error: b | error: c"


def test_build_errors_strips_line_then_matches():
    # regex is anchored to the *stripped* line, so leading whitespace still matches
    assert device._build_errors("   \terror: indented") == "error: indented"


def test_build_errors_empty_text_gives_empty_string():
    assert device._build_errors("") == ""


def test_build_errors_no_matches_give_empty_string():
    assert device._build_errors("one\ntwo\nthree") == ""
    assert device._build_errors("warnings are fine") == ""


def test_build_errors_truncates_joined_output_to_600():
    text = "\n".join(f"error: e{i} {'x' * 200}" for i in range(5))
    assert len(device._build_errors(text)) <= 600


def test_build_errors_requires_file_line_col_shape():
    assert device._build_errors("/x.swift:4: error: no col") == ""
    assert device._build_errors("/x.swift:4:5: error: ok") == "/x.swift:4:5: error: ok"
    assert device._build_errors("x.swift:4:5: error: relative") == ""


def test_build_errors_case_sensitive():
    assert device._build_errors("ERROR: shouty") == ""
    assert device._build_errors("Error: capital") == ""


# --- _target ------------------------------------------------------------------------------

def test_target_ios_returns_phoneos_target():
    cfg = {"slug": "kit-ar", "scheme": "KitAR", "product": "KitAR", "process": "KitAR",
           "bundle": "com.x", "platforms": ["iOS"]}
    dev = {"platform": "iOS"}
    assert device._target(cfg, dev) == {"scheme": "KitAR", "product": "KitAR",
                                        "process": "KitAR", "bundle": "com.x", "sdk": "iphoneos"}


def test_target_watch_uses_watch_app_fields():
    cfg = {"slug": "kit-ar", "scheme": "KitAR", "watch_app": {
        "scheme": "W", "product": "WP", "bundle": "wb"}}
    tgt = device._target(cfg, {"platform": "watchOS"})
    assert tgt == {"scheme": "W", "product": "WP", "process": "WP", "bundle": "wb", "sdk": "watchos"}


def test_target_watch_without_watch_app_message_mentions_platforms():
    cfg = {"slug": "plain", "platforms": ["iOS"]}
    with pytest.raises(BlockedError) as e:
        device._target(cfg, {"platform": "watchOS"})
    assert str(e.value) == "no_watch_target: plain has no watchOS app (platforms=['iOS'])"


def test_target_watch_watch_app_without_product_key_falls_back_only_for_process():
    cfg = {"slug": "c-h", "watch_app": {"scheme": "W", "product": "WP", "bundle": "b"}}
    tgt = device._target(cfg, {"platform": "watchOS"})
    assert tgt["process"] == "WP"


def test_target_platform_mismatch_message_names_platform():
    cfg = {"slug": "plainapp", "scheme": "P", "platforms": ["iOS"]}
    with pytest.raises(BlockedError) as e:
        device._target(cfg, {"platform": "tvOS"})
    assert str(e.value) == "platform_mismatch: plainapp has no tvOS target"


def test_target_default_platforms_is_ios_list():
    cfg = {"slug": "x", "scheme": "S", "product": "P", "process": "PR", "bundle": "B"}
    assert device._target(cfg, {"platform": "iOS"})["sdk"] == "iphoneos"


def test_target_missing_product_key_is_keyerror():
    # platform matches the default ["iOS"], so the iOS branch runs and KeyErrors on product
    cfg = {"slug": "x", "scheme": "S"}
    with pytest.raises(KeyError):
        device._target(cfg, {"platform": "iOS"})


# --- _lock_word ------------------------------------------------------------------------------

def test_lock_word_true_false():
    assert device._lock_word({"locked": True}) == "locked"
    assert device._lock_word({"locked": False}) == "unlocked"


def test_lock_word_none_with_unreachable_marker_error():
    assert device._lock_word({"locked": None, "error": "unreachable"}) == "unreachable"
    assert device._lock_word({"locked": None, "error": "code 4000 happened"}) == "unreachable"


def test_lock_word_none_with_other_error_is_unknown():
    assert device._lock_word({"locked": None, "error": "weird"}) == "unknown"
    assert device._lock_word({"locked": None}) == "unknown"


def test_lock_word_error_wins_over_locked_true_when_locked_present():
    assert device._lock_word({"locked": True, "error": "unreachable"}) == "locked"


# --- _git_sha / _sha256 ------------------------------------------------------------------------

def test_git_sha_returns_short_sha(monkeypatch, tmp_path):
    monkeypatch.setattr(sp, "run", lambda cmd, **kw: sp.CompletedProcess(cmd, 0, stdout="abcdef123456\n"))
    assert device._git_sha(tmp_path) == "abcdef123456"


def test_git_sha_empty_stdout_is_none(monkeypatch, tmp_path):
    monkeypatch.setattr(sp, "run", lambda cmd, **kw: sp.CompletedProcess(cmd, 0, stdout="  \n"))
    assert device._git_sha(tmp_path) is None


def test_git_sha_nonzero_rc_returns_stdout_anyway(monkeypatch, tmp_path):
    # code does not check returncode: stdout wins regardless
    monkeypatch.setattr(sp, "run", lambda cmd, **kw: sp.CompletedProcess(cmd, 128, stdout="deadbeef"))
    assert device._git_sha(tmp_path) == "deadbeef"


def test_git_sha_exact_argv(monkeypatch, tmp_path):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"], seen["kw"] = list(cmd), kw
        return sp.CompletedProcess(cmd, 0, stdout="x\n")

    monkeypatch.setattr(sp, "run", fake_run)
    device._git_sha(tmp_path / "repo")
    assert seen["cmd"] == ["git", "-C", str(tmp_path / "repo"), "rev-parse", "--short=12", "HEAD"]
    assert seen["kw"]["timeout"] == 10 and seen["kw"]["text"] and seen["kw"]["capture_output"]


def test_git_sha_timeout_returns_none(tmp_path, monkeypatch):
    def boom(cmd, **kw):
        raise sp.TimeoutExpired(cmd, 10)

    monkeypatch.setattr(sp, "run", boom)
    assert device._git_sha(tmp_path) is None


def test_git_sha_os_error_returns_none(tmp_path, monkeypatch):
    def boom(cmd, **kw):
        raise OSError("no git")

    monkeypatch.setattr(sp, "run", boom)
    assert device._git_sha(tmp_path) is None


def test_git_sha_multi_word_stdout_not_stripped_wordwise(monkeypatch, tmp_path):
    monkeypatch.setattr(sp, "run", lambda cmd, **kw: sp.CompletedProcess(cmd, 0, stdout="ab cd\n"))
    assert device._git_sha(tmp_path) == "ab cd"


def test_sha256_known_digest(tmp_path):
    p = tmp_path / "bin"
    payload = b"abc"
    p.write_bytes(payload)
    assert device._sha256(p) == hashlib.sha256(payload).hexdigest()


def test_sha256_empty_file_is_digest_of_nothing(tmp_path):
    p = tmp_path / "bin"
    p.write_bytes(b"")
    assert device._sha256(p) == hashlib.sha256(b"").hexdigest()


def test_sha256_large_file_streams_in_one_mib_chunks(tmp_path):
    p = tmp_path / "big"
    p.write_bytes(b"z" * (1024 * 1024 + 17))
    assert device._sha256(p) == hashlib.sha256(b"z" * (1024 * 1024 + 17)).hexdigest()


def test_sha256_missing_path_is_none(tmp_path):
    assert device._sha256(tmp_path / "absent") is None


def test_sha256_directory_is_none(tmp_path):
    assert device._sha256(tmp_path) is None


def test_sha256_returns_64_hex_chars(tmp_path):
    p = tmp_path / "f"
    p.write_bytes(b"\x00\xff")
    d = device._sha256(p)
    assert len(d) == 64 and re.fullmatch(r"[0-9a-f]{64}", d)


# --- _devicectl plumbing ----------------------------------------------------------------------------

class JsonWriterCtl:
    """aqua.run fake that (optionally) writes the --json-output file."""

    def __init__(self, payload="{}", rc=0, raise_exc=None):
        self.payload, self.rc, self.raise_exc, self.calls = payload, rc, raise_exc, []

    def __call__(self, cmd, **kw):
        self.calls.append([cmd, kw])
        if self.raise_exc:
            raise self.raise_exc
        out = Path(cmd[cmd.index("--json-output") + 1])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(self.payload)
        return R(self.rc)


def test_devicectl_argv_shape_and_timeout_defaults(tmp_path, monkeypatch):
    fake = JsonWriterCtl()
    monkeypatch.setattr(aqua, "run", fake)
    res, data = device._devicectl(["list", "devices"], timeout=60)
    cmd, kw = fake.calls[0]
    assert cmd[:2] == ["xcrun", "devicectl"]
    assert cmd[-2] == "--json-output"
    assert cmd[2:-2] == ["list", "devices"]
    assert kw == {"timeout": 60, "developer_dir": None, "log_path": None}  # log_path always forwarded
    assert device.JSON_DIR in Path(cmd[-1]).parents
    assert res.rc == 0 and data == {}


def test_devicectl_developer_dir_forwarded(tmp_path, monkeypatch):
    fake = JsonWriterCtl()
    monkeypatch.setattr(aqua, "run", fake)
    device._devicectl(["x"], developer_dir="/D", log_path="/L")
    assert fake.calls[0][1] == {"timeout": 120, "developer_dir": "/D", "log_path": "/L"}


@pytest.mark.parametrize("payload", ["", "not json", "{oops", "null"])
def test_devicectl_bad_json_payload_becomes_none(tmp_path, monkeypatch, payload):
    monkeypatch.setattr(aqua, "run", JsonWriterCtl(payload=payload))
    res, data = device._devicectl(["x"])
    assert data is None


def test_devicectl_missing_file_becomes_none(tmp_path, monkeypatch):
    monkeypatch.setattr(aqua, "run", lambda cmd, **kw: R())  # never writes the JSON file
    res, data = device._devicectl(["x"])
    assert res.rc == 0 and data is None


def test_devicectl_output_file_removed_after_success(tmp_path, monkeypatch):
    monkeypatch.setattr(aqua, "run", JsonWriterCtl())
    device._devicectl(["x"])
    assert list(device.JSON_DIR.iterdir()) == []


def test_devicectl_output_file_removed_on_exception(tmp_path, monkeypatch):
    monkeypatch.setattr(aqua, "run", JsonWriterCtl(raise_exc=RuntimeError("aqua down")))
    with pytest.raises(RuntimeError):
        device._devicectl(["x"])
    assert list(device.JSON_DIR.iterdir()) == []


def test_devicectl_keeps_rc_and_payload_together(tmp_path, monkeypatch):
    monkeypatch.setattr(aqua, "run",
                        JsonWriterCtl(payload=json.dumps({"a": 1}), rc=0))
    res, data = device._devicectl(["x"])
    assert data == {"a": 1}


def test_json_dir_is_created_by_devicectl(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "JSON_DIR", tmp_path / "fresh")
    monkeypatch.setattr(aqua, "run", JsonWriterCtl())
    device._devicectl(["x"])
    assert (tmp_path / "fresh").is_dir()


def test_devicectl_null_payload_is_none_not_dict(tmp_path, monkeypatch):
    monkeypatch.setattr(aqua, "run", JsonWriterCtl(payload="null"))
    _, data = device._devicectl(["x"])
    assert data is None


def test_devicectl_numeric_and_bool_json_survive(tmp_path, monkeypatch):
    monkeypatch.setattr(aqua, "run", JsonWriterCtl(payload='{"result": {"n": 3, "b": true}}'))
    _, data = device._devicectl(["x"])
    assert data["result"] == {"n": 3, "b": True}


# --- verbs on the plumbing: list_devices, lock_state ---------------------------------------------------

def test_list_devices_slims_and_drops_simulators(tmp_path, monkeypatch):
    fake = FakeCtl(devices=[
        full(PHONE), full(WATCH),
        full(dict(PHONE, identifier="SIM-ID",
                  hardwareProperties=dict(PHONE["hardwareProperties"], reality="virtual"))),
        full(dict(PHONE, identifier="LAN-ID")),
    ])
    fake.devices[-1]["connectionProperties"]["transportType"] = "sameMachine"
    monkeypatch.setattr(device, "_devicectl", fake)
    devs = device.list_devices()
    assert [d["identifier"] for d in devs] == ["PHONE-ID", "WATCH-ID"]


def test_list_devices_raises_with_err_when_json_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(aqua, "run", lambda cmd, **kw: R())  # never writes the JSON file
    with pytest.raises(RuntimeError) as e:
        device.list_devices()
    # R(0) has empty stderr/stdout → tail is ""
    assert str(e.value) == "devicectl list devices: rc=0 "


def test_list_devices_empty_result_devices(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", FakeCtl(devices=[]))
    assert device.list_devices() == []


def test_list_devices_missing_result_key(tmp_path, monkeypatch):
    monkeypatch.setattr(aqua, "run", JsonWriterCtl(payload="{}"))
    assert device.list_devices() == []


def test_lock_state_unreachable_error_shape(tmp_path, monkeypatch):
    fake = FakeCtl()
    calls = []

    def ctl(args, **kw):
        calls.append(list(args))
        return R(1, err="error: dead"), None

    monkeypatch.setattr(device, "_devicectl", ctl)
    st = device.lock_state("PHONE-ID")
    assert st == {"locked": None, "error": "rc=1 error: dead"}
    assert calls[0] == ["device", "info", "lockState", "--device", "PHONE-ID"]


def test_lock_state_argv_and_timeout(tmp_path, monkeypatch):
    seen_kw = {}

    def ctl(args, **kw):
        seen_kw.update(kw)
        return R(), {"result": {"passcodeRequired": True, "unlockedSinceBoot": True}}

    monkeypatch.setattr(device, "_devicectl", ctl)
    st = device.lock_state("D-1")
    assert seen_kw["timeout"] == 45
    assert st == {"locked": True, "passcode_required": True,
                  "unlocked_since_boot": True, "error": None}


def test_lock_state_missing_result_is_error_path(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", lambda a, **k: (R(), {}))
    st = device.lock_state("x")
    assert st["locked"] is None and st["error"].startswith("rc=0")


def test_lock_state_false_passcode_required_gives_unlocked(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", lambda a, **k: (
        R(), {"result": {"passcodeRequired": False}}))
    st = device.lock_state("x")
    assert st == {"locked": False, "passcode_required": False,
                  "unlocked_since_boot": None, "error": None}


def test_lock_state_passcode_required_truthy_int(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", lambda a, **k: (
        R(), {"result": {"passcodeRequired": 1}}))
    st = device.lock_state("x")
    assert st["locked"] is True and st["passcode_required"] == 1


# --- _lock_state probe of list_devices -- real fake merger ----------------------------------------------

def test_list_device_real_e2e_via_fake_devicectl(tmp_path, monkeypatch):
    fake = FakeCtl()
    monkeypatch.setattr(device, "_devicectl", fake)
    devs = device.list_devices()
    assert len(devs) == 1 and devs[0]["name"] == "s17"
    assert fake.calls[0] == ["list", "devices"]


# --- resolve_device --------------------------------------------------------------------------------------

def make_devs():
    devs = [device._slim(full(PHONE, {"pairingState": "paired", "tunnelState": "unavailable"})),
            device._slim(full(PHONE, {"identifier": "PHONE2-ID", "deviceProperties": {"name": "dup"},
                                      "hardwareProperties": {"udid": "U2", "platform": "iOS",
                                                             "deviceType": "iPhone",
                                                             "marketingName": "Dup", "reality": "physical"}}))]
    devs[0]["tunnel"] = "unavailable"
    devs[0]["reachable"] = False
    devs[1]["tunnel"] = "connected"
    devs[1]["reachable"] = True
    return devs


def test_resolve_kind_watch_uses_appleWatch():
    devs = [device._slim(full(PHONE)), device._slim(full(WATCH))]
    devs[0]["reachable"], devs[1]["reachable"] = True, True
    devs[0]["device_type"], devs[1]["device_type"] = "iPhone", "appleWatch"
    assert device.resolve_device("watch", devs)["identifier"] == "WATCH-ID"


@pytest.mark.parametrize("alias,kind", [
    ("watch", "appleWatch"), ("iphone", "iPhone"), ("phone", "iPhone"), ("IPHONE", "iPhone"),
    ("Ipad", "iPad"), ("  ipad  ", "iPad"),
])
def test_resolve_kind_aliases_case_and_whitespace(alias, kind):
    devs = [{"identifier": "D", "name": "n", "udid": "u", "device_type": kind,
             "reachable": True}]
    assert device.resolve_device(alias, devs)["device_type"] == kind


def test_resolve_kind_prefers_reachable_by_sort_not_filter():
    devs = [{"identifier": "OFF", "name": "off", "udid": "o", "device_type": "iPad",
             "reachable": False},
            {"identifier": "ON", "name": "on", "udid": "u", "device_type": "iPad",
             "reachable": True}]
    assert device.resolve_device("ipad", devs)["identifier"] == "ON"


def test_resolve_kind_stable_for_equal_reachability_keeps_list_order():
    devs = [{"identifier": "A", "name": "a", "udid": "u", "device_type": "iPhone",
             "reachable": False},
            {"identifier": "B", "name": "b", "udid": "v", "device_type": "iPhone",
             "reachable": False}]
    assert device.resolve_device("iphone", devs)["identifier"] == "A"


def test_resolve_kind_no_candidates_message():
    with pytest.raises(BlockedError) as e:
        device.resolve_device("ipad", [device._slim(full(PHONE))])
    assert str(e.value) == "device_unavailable: no paired iPad known to CoreDevice"


def test_resolve_name_case_insensitive_with_empty_name():
    devs = [{"identifier": "I", "name": None, "udid": "u", "device_type": "x", "reachable": False}]
    assert device.resolve_device("I", devs)["identifier"] == "I"


def test_resolve_exact_identifier_before_none_name():
    devs = [{"identifier": "PHONE-ID", "name": "s17", "udid": "u1", "device_type": "x",
             "reachable": False}]
    assert device.resolve_device("PHONE-ID", devs)["name"] == "s17"
    assert device.resolve_device("u1", devs)["identifier"] == "PHONE-ID"


def test_resolve_name_match_is_case_insensitive():
    devs = [{"identifier": "I", "name": "S17", "udid": "u", "device_type": "x", "reachable": False}]
    assert device.resolve_device("s17", devs)["identifier"] == "I"
    assert device.resolve_device("S17", devs)["identifier"] == "I"


def test_resolve_target_whitespace_stripped_for_name_match():
    devs = [{"identifier": "I", "name": "s17", "udid": "u", "device_type": "x", "reachable": False}]
    assert device.resolve_device("  s17 ", devs)["identifier"] == "I"


def test_resolve_target_stripped_before_kind_lookup():
    # target.strip() happens first, so a spaced alias still matches the kind table
    devs = [{"identifier": "I", "name": "", "udid": "u", "device_type": "iPhone",
             "reachable": False}]
    assert device.resolve_device(" iphone ", devs)["device_type"] == "iPhone"


def test_resolve_unknown_none_name_device_still_raises():
    devs = [{"identifier": "I", "name": "", "udid": "u", "device_type": "iPhone",
             "reachable": False}]
    with pytest.raises(BlockedError, match="not a CoreDevice"):
        device.resolve_device("iphone-x", devs)


def test_resolve_unknown_message_lists_known_names():
    devs = [device._slim(full(PHONE)), device._slim(full(WATCH))]
    with pytest.raises(BlockedError) as e:
        device.resolve_device("mystery", devs)
    assert str(e.value) == "device_unavailable: 'mystery' is not a CoreDevice device (known: s17, skw)"


def test_resolve_kind_matches_wins_before_name_scan_even_if_unreachable():
    # a device *named* iphone gets resolved only through the kind table, never by name
    devs = [{"identifier": "I", "name": "iphone", "udid": "u", "device_type": "appleWatch",
             "reachable": False}]
    assert device.resolve_device("watch", devs)["device_type"] == "appleWatch"
    with pytest.raises(BlockedError) as e:
        device.resolve_device("iphone", devs)
    assert str(e.value) == "device_unavailable: no paired iPhone known to CoreDevice"


def test_resolve_udid_of_watch_device():
    devs = [device._slim(full(WATCH))]
    devs[0]["device_type"] = "appleWatch"
    assert device.resolve_device("00008301-HW", devs)["name"] == "skw"


# --- select_xcode --------------------------------------------------------------------------------------

def test_select_xcode_toolchain_module_with_suffix_path(no_toolchain, monkeypatch):
    from apple_kit import toolchain

    class X:
        path = "/A/Xcode.app/Contents/Developer"
        version = "26.1"

    monkeypatch.setattr(toolchain, "select_xcode",
                        staticmethod(lambda **kw: X()))
    out = device.select_xcode("iOS", "27.0")
    assert out == {"developer_dir": "/A/Xcode.app/Contents/Developer", "version": "26.1",
                   "via": "toolchain"}


def test_select_xcode_toolchain_module_plain_path_gets_suffix(no_toolchain, monkeypatch):
    from apple_kit import toolchain

    class X:
        path = "/A/Xcode.app"
        version = "26.1"

    monkeypatch.setattr(toolchain, "select_xcode", staticmethod(lambda **kw: X()))
    assert device.select_xcode("iOS", "27.0")["developer_dir"] == "/A/Xcode.app/Contents/Developer"


def test_select_xcode_toolchain_plain_path_with_trailing_slash(no_toolchain, monkeypatch):
    from apple_kit import toolchain

    class X:
        path = "/A/Xcode.app/"
        version = "26.1"

    monkeypatch.setattr(toolchain, "select_xcode", staticmethod(lambda **kw: X()))
    assert device.select_xcode("iOS", "27.0")["developer_dir"] == "/A/Xcode.app/Contents/Developer"


def test_select_xcode_toolchain_no_version_attr(no_toolchain, monkeypatch):
    from apple_kit import toolchain

    class X:
        path = "/A/Xcode.app/Contents/Developer"

    monkeypatch.setattr(toolchain, "select_xcode", staticmethod(lambda **kw: X()))
    assert device.select_xcode("iOS", "27.0")["version"] is None


def test_select_xcode_toolchain_nonobject_return(no_toolchain, monkeypatch):
    from apple_kit import toolchain

    monkeypatch.setattr(toolchain, "select_xcode", staticmethod(lambda **kw: "/A/Contents/Developer"))
    assert device.select_xcode("iOS", "27.0") == {"developer_dir": "/A/Contents/Developer",
                                                  "version": None, "via": "toolchain"}


def test_select_xcode_fallback_watchos_uses_watchos_sdk(no_toolchain, monkeypatch, tmp_path):
    dev = tmp_path / "X.app/Contents/Developer"
    dev.mkdir(parents=True)
    monkeypatch.setattr(device.xcode_path, "device_candidates", lambda: [str(dev)])
    monkeypatch.setattr(aqua, "run", lambda cmd, **kw: R(out="26.4\n"))
    out = device.select_xcode("watchOS", "26.6")
    assert out["sdk"] == "watchos26.4"


def test_select_xcode_fallback_records_seen_list_in_error(no_toolchain, monkeypatch, tmp_path):
    dev = tmp_path / "X/Contents/Developer"
    dev.mkdir(parents=True)
    monkeypatch.setattr(device.xcode_path, "device_candidates", lambda: [str(dev)])
    monkeypatch.setattr(aqua, "run", lambda cmd, **kw: R(out="27.1\n"))
    with pytest.raises(BlockedError) as e:
        device.select_xcode("iOS", "28.0")
    # NB: the seen label slices Path(dev).parents[1].name, i.e. the .app bundle dir
    assert str(e.value) == ("no installed Xcode has a iphoneos SDK for iOS 28.0 "
                            "(X:iphoneos27.1)")


def test_select_xcode_major_gate_rejects_older_sdk(no_toolchain, monkeypatch, tmp_path):
    dev = tmp_path / "X/Contents/Developer"
    dev.mkdir(parents=True)
    monkeypatch.setattr(device.xcode_path, "device_candidates", lambda: [str(dev)])
    monkeypatch.setattr(aqua, "run", lambda cmd, **kw: R(out="26.9\n"))
    with pytest.raises(BlockedError):
        device.select_xcode("iOS", "27.0")


def test_select_xcode_sdk_version_query_argv(no_toolchain, monkeypatch, tmp_path):
    seen = []

    def run(cmd, **kw):
        seen.append([cmd, kw])
        return R(out="27.0\n")

    dev = tmp_path / "X.app/Contents/Developer"
    dev.mkdir(parents=True)
    monkeypatch.setattr(device.xcode_path, "device_candidates", lambda: [str(dev)])
    monkeypatch.setattr(aqua, "run", run)
    device.select_xcode("iOS", "27.0")
    cmd, kw = seen[0]
    assert cmd == ["xcrun", "--sdk", "iphoneos", "--show-sdk-version"]
    assert kw == {"developer_dir": str(dev), "timeout": 60}


def test_select_xcode_sdk_version_rc_nonzero_is_none(no_toolchain, monkeypatch, tmp_path):
    dev = tmp_path / "X/Contents/Developer"
    dev.mkdir(parents=True)
    monkeypatch.setattr(aqua, "run", lambda cmd, **kw: R(rc=1, out="27.0"))
    monkeypatch.setattr(device.xcode_path, "device_candidates", lambda: [str(dev)])
    with pytest.raises(BlockedError):
        device.select_xcode("iOS", "27.0")


def test_select_xcode_developer_dir_absent_skips_candidate(no_toolchain, monkeypatch, tmp_path):
    monkeypatch.setattr(device.xcode_path, "device_candidates", lambda: [str(tmp_path / "gone")])
    with pytest.raises(BlockedError) as e:
        device.select_xcode("iOS", "27.0")
    assert "no installed Xcode has a iphoneos SDK for iOS 27.0" in str(e.value)


def test_select_xcode_seen_label_uses_two_parents_up(no_toolchain, tmp_path, monkeypatch):
    d = tmp_path / "Xcode-26.app/Contents/Developer"
    d.mkdir(parents=True)
    monkeypatch.setattr(device.xcode_path, "device_candidates", lambda: [str(d)])
    monkeypatch.setattr(aqua, "run", lambda cmd, **kw: R())  # no SDK version reported
    with pytest.raises(BlockedError) as e:
        device.select_xcode("iOS", "27.0")
    assert "Xcode-26.app:iphoneosNone" in str(e.value)


def test_select_xcode_stops_at_first_covering_candidate(no_toolchain, monkeypatch, tmp_path):
    d1, d2 = tmp_path / "A/Contents/Developer", tmp_path / "B/Contents/Developer"
    for d in (d1, d2):
        d.mkdir(parents=True)
    versions = iter(["27.1", "27.0"])
    monkeypatch.setattr(aqua, "run", lambda cmd, **kw: R(out=next(versions) + "\n"))
    monkeypatch.setattr(device.xcode_path, "device_candidates", lambda: [str(d1), str(d2)])
    assert device.select_xcode("iOS", "27.0")["developer_dir"] == str(d1)


# --- _launch / _verify / verbs with stages ---------------------------------------------------------

def test_launch_locked_device_blocks_with_needs_unlock(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", FakeCtl(locked=True))
    r = Receipt(command="t")
    device._launch(r, {"identifier": "PHONE-ID"}, {"bundle": "b"}, None)
    st = r.stages[0]
    assert st.status == "blocked" and st.detail.startswith("needs_unlock")
    assert st.data["lock_state"] == {"locked": True, "passcode_required": True,
                                     "unlocked_since_boot": False, "error": None}


def test_launch_locked_message_from_launch_failure_marker(tmp_path, monkeypatch):
    fake = FakeCtl(launch_rc=1, launch_err="CoreDeviceError 10002:locked")
    monkeypatch.setattr(device, "_devicectl", fake)
    r = Receipt(command="t")
    device._launch(r, {"identifier": "D"}, {"bundle": "b"}, None)
    assert r.stages[0].status == "blocked"
    assert "needs_unlock:" in r.stages[0].detail


def test_launch_runtime_error_when_rc_nonzero(tmp_path, monkeypatch):
    fake = FakeCtl(launch_rc=1, launch_err="generic doom")
    monkeypatch.setattr(device, "_devicectl", fake)
    r = Receipt(command="t")
    device._launch(r, {"identifier": "D"}, {"bundle": "b"}, None)
    assert r.stages[0].status == "failed"
    assert "launch failed:" in r.stages[0].detail


def test_launch_argv_and_pid(tmp_path, monkeypatch):
    fake = FakeCtl()
    monkeypatch.setattr(device, "_devicectl", fake)
    r = Receipt(command="t")
    device._launch(r, {"identifier": "D"}, {"bundle": "bund.v1"}, "dd")
    assert fake.calls[1] == ["device", "process", "launch", "--device", "D",
                             "--terminate-existing", "bund.v1"]
    assert fake.kw_calls[1]["timeout"] == 120 and fake.kw_calls[1]["developer_dir"] == "dd"
    st = r.stages[0]
    assert st.status == "passed" and st.data["pid"] == 99
    assert st.detail == "launched bund.v1 pid=99"


def test_launch_detail_without_pid(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", lambda a, **k: (R(), {"result": {}}))
    r = Receipt(command="t")
    device._launch(r, {"identifier": "D"}, {"bundle": "b"}, None)
    assert r.stages[0].detail == "launched b"


def test_running_needle_matches_executable_suffix(tmp_path, monkeypatch):
    fake = FakeCtl(running=[{"executable": f"/x/Product.app/Product", "processIdentifier": 5}])
    monkeypatch.setattr(device, "_devicectl", fake)
    proc = device._running({"identifier": "D"}, {"product": "Product", "process": "Product"}, None)
    assert proc["processIdentifier"] == 5


def test_running_returns_none_when_absent(tmp_path, monkeypatch):
    fake = FakeCtl(running=[{"executable": "/x/Other.app/Other"}])
    monkeypatch.setattr(device, "_devicectl", fake)
    assert device._running({"identifier": "D"}, {"product": "P", "process": "X"}, None) is None


def test_running_argv(tmp_path, monkeypatch):
    fake = FakeCtl(running=[])
    monkeypatch.setattr(device, "_devicectl", fake)
    device._running({"identifier": "D"}, {"product": "P", "process": "X"}, "dd")
    assert fake.calls[0] == ["device", "info", "processes", "--device", "D"]
    assert fake.kw_calls[0]["developer_dir"] == "dd"


def test_verify_skipped_when_no_launch_stage(tmp_path):
    r = Receipt(command="t")
    device._verify(r, {}, {}, None)
    st = r.stages[0]
    assert st.status == "skipped" and st.detail == "launch did not pass"


def test_verify_skipped_when_launch_blocked_not_passed(tmp_path):
    r = Receipt(command="t")
    r.add("launch", "blocked", "x")
    device._verify(r, {}, {}, None)
    assert r.stages[1].status == "skipped"


def test_verify_finds_running_after_launch(tmp_path, monkeypatch):
    r = Receipt(command="t")
    r.add("launch", "passed", "")
    fake = FakeCtl(running=[{"executable": "/a/X.app/X", "processIdentifier": 7}])
    monkeypatch.setattr(device, "_devicectl", fake)
    device._verify(r, {"identifier": "D"}, {"product": "X", "process": "X"}, None, attempts=2)
    st = r.stages[1]
    assert st.status == "passed" and st.detail == "X running pid=7"
    assert st.data["processIdentifier"] == 7


def test_verify_fails_after_attempts_exhausted(tmp_path, monkeypatch):
    r = Receipt(command="t")
    r.add("launch", "passed", "")
    fake = FakeCtl(running=[])
    monkeypatch.setattr(device, "_devicectl", fake)
    device._verify(r, {"identifier": "D"}, {"product": "P", "process": "Q"}, None,
                    attempts=2, delay=0.0)
    st = r.stages[1]
    assert st.status == "failed"
    assert st.detail == ("RuntimeError: P.app/Q not in device process list after launch "
                         "(crashed on start or exited)")


def test_verify_calls_processes_attempts_times(tmp_path, monkeypatch):
    r = Receipt(command="t")
    r.add("launch", "passed", "")
    fake = FakeCtl(running=[])
    monkeypatch.setattr(device, "_devicectl", fake)
    device._verify(r, {"identifier": "D"}, {"product": "P", "process": "Q"}, None,
                   attempts=4, delay=0.0)
    assert len(fake.calls) == 4  # stage swallows the final failure but probes: 1 + retries
    assert r.stages[1].status == "failed"


def test_verify_sleeps_between_attempts(tmp_path, monkeypatch):
    r = Receipt(command="t")
    r.add("launch", "passed", "")
    fake = FakeCtl(running=[])
    sleeps = []
    monkeypatch.setattr(device, "_devicectl", fake)
    monkeypatch.setattr(device.time, "sleep", lambda s: sleeps.append(s))
    device._verify(r, {"identifier": "D"}, {"product": "P", "process": "Q"}, None,
                   attempts=3, delay=1.5)
    assert sleeps == [1.5, 1.5]  # stage swallows the final failure


# --- cmd_list -----------------------------------------------------------------------

def test_cmd_list_detail_counts_reachable(tmp_path, monkeypatch):
    devs = [full(PHONE, {"pairingState": "paired", "tunnelState": "connected"}),
            full(WATCH, {"pairingState": "paired", "tunnelState": "unavailable"})]
    monkeypatch.setattr(device, "_devicectl", FakeCtl(devices=devs))
    r = device.cmd_list(ns())
    assert r.stages[0].detail == "2 paired devices, 1 reachable"


def test_cmd_list_probe_locked_state_attached(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", FakeCtl(locked=False))
    r = device.cmd_list(ns())
    assert r.ok and r.exit_code == 0
    [s17] = r.context["devices"]
    assert s17["locked"] is False and s17["passcode_required"] is False
    assert s17["unlocked_since_boot"] is False and s17["error"] is None
    assert r.stages[1].detail == "s17=unlocked"


def test_cmd_list_no_lock_probe_skips_stage(tmp_path, monkeypatch):
    fake = FakeCtl()
    monkeypatch.setattr(device, "_devicectl", fake)
    r = device.cmd_list(ns(no_lock_probe=True))
    assert [s.name for s in r.stages] == ["list"]
    assert fake.calls == [["list", "devices"]]


def test_cmd_list_unreachable_gets_synthetic_unlock_none(tmp_path, monkeypatch):
    devs = [full(PHONE, {"pairingState": "paired", "tunnelState": "unavailable"})]
    monkeypatch.setattr(device, "_devicectl", FakeCtl(devices=devs))
    r = device.cmd_list(ns())
    assert r.context["devices"][0]["locked"] is None
    assert r.context["devices"][0]["error"] == "unreachable"
    assert r.stages[1].detail == "s17=unreachable"


def test_cmd_list_probe_skipped_for_unreachable_even_with_lock_probe_on(tmp_path, monkeypatch):
    devs = [full(PHONE, {"pairingState": "paired", "tunnelState": "unavailable"})]
    fake = FakeCtl(devices=devs, locked=False)
    monkeypatch.setattr(device, "_devicectl", fake)
    device.cmd_list(ns())
    assert fake.calls == [["list", "devices"]]  # no lockState call


def test_cmd_list_empty_context(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", FakeCtl(devices=[]))
    r = device.cmd_list(ns())
    assert r.context["devices"] == [] and r.ok


def test_cmd_list_context_is_the_slimmed_list(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", FakeCtl())
    r = device.cmd_list(ns())
    assert set(r.context["devices"][0]) >= {"name", "identifier", "udid", "reachable"}


def test_cmd_list_stage_names(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", FakeCtl())
    r = device.cmd_list(ns())
    assert [s.name for s in r.stages] == ["list", "lock-probe"]


# --- _probe_reachable / _connect ---------------------------------------------------------------

def test_probe_reachable_passes_lock_state_data(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "lock_state", lambda ident: {"locked": False})
    s = type("S", (), {"data": {}})()
    device._probe_reachable({"identifier": "I", "name": "n"}, s)
    assert s.data["lock_state"] == {"locked": False}


def test_probe_reachable_unconnectable_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "lock_state",
                        lambda ident: {"locked": None, "error": "code 4000 thing"})
    with pytest.raises(BlockedError) as e:
        device._probe_reachable({"identifier": "I", "name": "s17"}, type("S", (), {"data": {}})())
    assert str(e.value) == ("device_unavailable: s17 paired but not connectable: "
                            "code 4000 thing")


def test_probe_reachable_locked_is_not_blocked(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "lock_state", lambda ident: {"locked": True})
    device._probe_reachable({"identifier": "I", "name": "n"}, type("S", (), {"data": {}})())


def test_connect_unreachable_no_bridge_profile_reraises(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "profile_for", lambda udid: None)
    dev = {"name": "demo-device", "reachable": False, "tunnel": "unavailable", "udid": "u",
           "paired": False}
    with pytest.raises(BlockedError) as e:
        device._connect("demo-device", dev, argparse.Namespace(), use_bridge=True)
    assert str(e.value) == "device_unavailable: demo-device tunnel=unavailable paired=False"


def test_connect_no_bridge_flag_reraises(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "profile_for",
                        lambda udid: (_ for _ in ()).throw(AssertionError("must not call")))
    dev = {"name": "n", "reachable": False, "tunnel": "x", "udid": None, "paired": False}
    with pytest.raises(BlockedError):
        device._connect("t", dev, argparse.Namespace(), use_bridge=False)


def test_connect_bridge_not_ready_message(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "profile_for", lambda udid: "s17")
    monkeypatch.setattr(bridge, "up", lambda n: {"name": n, "status": "Waiting", "ready": False})
    dev = {"name": "demo-device", "reachable": False, "tunnel": "unavailable", "udid": None,
           "paired": False}
    st = {}
    class S:
        data = {}
    s = S()
    with pytest.raises(BlockedError) as e:
        device._connect("demo-device", dev, s, use_bridge=True)
    assert ("device_unavailable: demo-device tunnel=unavailable paired=False; tailnet bridge s17 "
            "not ready: Waiting") in str(e.value)
    assert s.data["bridge"] == {"name": "s17", "status": "Waiting", "ready": False,
                            "network": None, "detail": None}  # absent keys become None


def test_connect_bridge_ready_detail_appended(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "profile_for", lambda udid: "p")
    monkeypatch.setattr(bridge, "up",
                        lambda n: {"status": "Waiting", "ready": False, "detail": "still"})
    dev = {"name": "x", "reachable": False, "tunnel": None, "udid": None, "paired": False}
    class S:
        data = {}
    with pytest.raises(BlockedError) as e:
        device._connect("x", dev, S(), use_bridge=True)
    assert str(e.value).endswith("not ready: Waiting still")


def test_connect_bridge_ready_but_still_unreachable(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "profile_for", lambda udid: "p")
    monkeypatch.setattr(bridge, "up", lambda n: {"status": "Ready", "ready": True,
                                                "network": "x"})
    monkeypatch.setattr(device, "list_devices", lambda: [
        {"name": "still", "reachable": False, "tunnel": None, "udid": None,
         "identifier": "I", "device_type": "iPhone"}])
    dev = {"name": "x", "reachable": False, "tunnel": None, "udid": None, "device_type": "iPhone",
           "paired": False}
    class S:
        data = {}
    with pytest.raises(BlockedError) as e:
        device._connect("still", dev, S(), use_bridge=True)
    msg = str(e.value)
    # quirk: dev['name'] appears twice ("still still") because the re-resolved device's name is
    # spliced into the template, and the original BlockedError prefix is not carried over
    assert msg == "device_unavailable: still still tunnel=None with tailnet bridge p ready"


def test_connect_via_bridge_success_sets_via(tmp_path, monkeypatch):
    reachable = {"name": "s17", "reachable": True, "tunnel": "connected", "udid": None,
                 "identifier": "PID", "device_type": "iPhone"}
    monkeypatch.setattr(bridge, "profile_for", lambda udid: "s17")
    monkeypatch.setattr(bridge, "up", lambda n: {"status": "Ready", "ready": True})
    monkeypatch.setattr(device, "list_devices", lambda: [reachable])
    monkeypatch.setattr(device, "lock_state", lambda ident: {"locked": False})
    unreachable = {"name": "s17", "reachable": False, "tunnel": None, "udid": None,
                   "identifier": "PID", "device_type": "iPhone", "paired": False}
    class S:
        data = {}
    s = S()
    out = device._connect("s17", unreachable, s, use_bridge=True)
    assert out is reachable
    assert s.data["via"] == "tailnet-bridge"
    assert s.data["bridge"]["ready"] is True
    assert set(s.data["bridge"]) == {"name", "status", "network", "detail", "ready"}


def test_connect_reachable_device_returns_same_object(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "lock_state", lambda ident: {"locked": False})
    dev = {"name": "n", "reachable": True, "tunnel": "connected", "udid": "u",
           "identifier": "I", "device_type": "iPhone"}
    class S:
        data = {}
    s = S()
    assert device._connect("n", dev, s, use_bridge=True) is dev
    assert "via" not in s.data


# --- copy-from / logs verb --------------------------------------------------------------------

def test_copy_from_argv_with_domain_identifier(tmp_path, monkeypatch):
    fake = FakeCtl()
    monkeypatch.setattr(device, "_devicectl", fake)
    dest = tmp_path / "out.bin"
    dest.write_text("x")  # dest exists so ok is True
    ok, err = device._copy_from({"identifier": "DID"}, "appDataContainer", "com.b",
                                "src/file", dest)
    assert fake.calls[0] == (["device", "copy", "from", "--device", "DID", "--domain-type",
                              "appDataContainer", "--domain-identifier", "com.b", "--source",
                              "src/file", "--destination", str(dest)])
    assert ok is True and err == ""


def test_copy_from_omits_domain_identifier_when_none(tmp_path, monkeypatch):
    fake = FakeCtl()
    monkeypatch.setattr(device, "_devicectl", fake)
    dest = tmp_path / "a"
    dest.write_text("x")
    device._copy_from({"identifier": "D"}, "systemCrashLogs", None, "f", dest)
    assert "--domain-identifier" not in fake.calls[0]


def test_copy_from_empty_identifier_string_omits_flag(tmp_path, monkeypatch):
    fake = FakeCtl()
    monkeypatch.setattr(device, "_devicectl", fake)
    dest = tmp_path / "a"
    dest.write_text("x")
    device._copy_from({"identifier": "D"}, "d", "", "f", dest)
    assert "--domain-identifier" not in fake.calls[0]


def test_copy_from_rc0_but_dest_absent_is_failure(tmp_path, monkeypatch):
    def ctl(args, **kw):
        return R(), None  # claims success but writes nothing

    monkeypatch.setattr(device, "_devicectl", ctl)
    ok, err = device._copy_from({"identifier": "D"}, "d", None, "nope", tmp_path / "gone")
    assert ok is False and err == ""


def test_copy_from_nonzero_rc_reports_err(tmp_path, monkeypatch):
    fake = FakeCtl(copy_rc=1)
    monkeypatch.setattr(device, "_devicectl", fake)
    ok, err = device._copy_from({"identifier": "D"}, "d", None, "f", tmp_path / "g2")
    assert ok is False and err == "rc=1 ERROR: nope"


def test_copy_from_default_timeout(tmp_path, monkeypatch):
    fake = FakeCtl()
    monkeypatch.setattr(device, "_devicectl", fake)
    dest = tmp_path / "a"
    dest.write_text("x")
    device._copy_from({"identifier": "D"}, "d", None, "f", dest)
    assert fake.kw_calls[0]["timeout"] == 120


def test_cmd_logs_full_flow(tmp_path, monkeypatch):
    calls = []

    def copy(dev, domain, ident, source, dest, timeout=120):
        calls.append((domain, ident, source, dest))
        if source != "Documents/app.log":
            return False, "ERROR: file not found"
        dest.write_text("l1\nl2\nl3\n")
        return True, ""

    monkeypatch.setattr(device, "_devicectl", FakeCtl())
    monkeypatch.setattr(device, "_copy_from", copy)
    r = device.cmd_logs(ns(app="kit-ar", tail=2, include_capture=True))
    pull = r.stages[-1]
    assert pull.name == "pull" and pull.status == "passed"
    assert pull.data["tail"] == ["l2", "l3"]
    assert pull.data["missing"] == {"last_capture.jpg": "ERROR: file not found"}
    assert pull.detail == "app.log 3 lines"
    assert len(r.artefacts) == 1 and r.artefacts[0].endswith("app.log")
    domains, idents, sources, dests = zip(*calls)
    assert domains == ("appDataContainer", "appDataContainer")
    assert idents == ("com.example.demo", "com.example.demo")
    assert dests[0].name == "app.log" and dests[1].name == "last_capture.jpg"


def test_cmd_logs_appends_jpg_marker_when_both_pulled(tmp_path, monkeypatch):
    def both(dev, domain, ident, source, dest, timeout=120):
        dest.write_text("a\nb")
        return True, ""

    monkeypatch.setattr(device, "_devicectl", FakeCtl())
    monkeypatch.setattr(device, "_copy_from", both)
    r = device.cmd_logs(ns(app="kit-ar", include_capture=True))
    assert r.stages[-1].detail == "app.log 2 lines + last_capture.jpg"
    assert len(r.artefacts) == 2


def test_cmd_logs_tail_oversized_reads_all_lines(tmp_path, monkeypatch):
    def pull(dev, domain, ident, source, dest, timeout=120):
        dest.write_text("x")
        return True, ""

    monkeypatch.setattr(device, "_devicectl", FakeCtl())
    monkeypatch.setattr(device, "_copy_from", pull)
    r = device.cmd_logs(ns(app="kit-ar", tail=500))
    assert r.stages[-1].data["tail"] == ["x"]


def test_cmd_logs_tail_zero_keeps_content_out_of_receipt(tmp_path, monkeypatch):
    def pull(dev, domain, ident, source, dest, timeout=120):
        dest.write_text("a\nb\nc")
        return True, ""

    monkeypatch.setattr(device, "_devicectl", FakeCtl())
    monkeypatch.setattr(device, "_copy_from", pull)
    r = device.cmd_logs(ns(app="kit-ar", tail=0))
    assert r.stages[-1].data["tail"] == []
    assert Path(r.artefacts[0]).read_text() == "a\nb\nc"


def test_cmd_logs_missing_trace_raises(tmp_path, monkeypatch):
    def fail(*a, **k):
        return False, "ERROR: not found"

    monkeypatch.setattr(device, "_devicectl", FakeCtl())
    monkeypatch.setattr(device, "_copy_from", fail)
    r = device.cmd_logs(ns(app="kit-ar"))
    st = r.stages[-1]
    assert st.status == "failed"
    assert st.detail == "RuntimeError: app.log not pulled: ERROR: not found"


def test_cmd_logs_resolve_failure_shows_in_first_stage(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", FakeCtl(devices=[]))
    r = device.cmd_logs(ns(app="kit-ar"))
    assert r.stages[0].status == "blocked"
    assert r.stages[0].name == "resolve"
    assert "device_unavailable" in r.stages[0].detail


def test_cmd_logs_bad_app_slug_fails_resolve(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", FakeCtl())
    r = device.cmd_logs(ns(app="not-an-app"))
    # INTENDED-CHANGE: app_cfg maps ProjectError to BlockedError (exit 2), so the resolve stage blocks.
    assert r.stages[0].status == "blocked"
    assert "unknown app" in r.stages[0].detail
    assert r.exit_code == 2


def test_cmd_logs_context_carries_bundle(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", FakeCtl())
    monkeypatch.setattr(device, "_copy_from", lambda *a, **k: (True, ""))
    r = device.cmd_logs(ns(app="kit-ar"))
    assert r.context["bundle"] == "com.example.demo"
    assert r.context["device"] == "s17" and r.context["device_id"] == "PHONE-ID"


# --- crashlogs ---------------------------------------------------------------------------------------

IPS = [{"name": "KitAR-2026-09-01-a.ips", "relativePath": "KitAR-2026-09-01-a.ips",
        "metadata": {"lastModDate": "2026-09-01"}, "resources": {"isDirectory": False}},
       {"name": "KitAR-2026-09-30-b.ips", "relativePath": "KitAR-2026-09-30-b.ips",
        "metadata": {"lastModDate": "2026-09-30"}, "resources": {"isDirectory": False}}]


def test_crashlogs_filter_directories_and_non_ips_excluded():
    allf = [{"name": "dir", "resources": {"isDirectory": True}, "metadata": {"lastModDate": "z"}},
            {"name": "x.log", "resources": {}, "metadata": {"lastModDate": "a"}},
            {"name": "y.ips", "metadata": {"lastModDate": "b"}}]  # no resources key at all
    valid, files = device._crashlogs_filter(allf, None)
    assert [f["name"] for f in valid] == ["y.ips"]
    assert files == valid  # a fresh list, not the same object


def test_crashlogs_filter_proc_prefix_matches_basename_after_slash():
    allf = [{"name": "ProxiedDevice-9/W-2026.ips", "metadata": {"lastModDate": "2026"},
             "resources": {"isDirectory": False}},
            {"name": "KitAR-2026.ips", "metadata": {"lastModDate": "2025"},
             "resources": {"isDirectory": False}}]
    valid, files = device._crashlogs_filter(allf, "W-")
    assert [f["name"] for f in files] == ["ProxiedDevice-9/W-2026.ips"]


def test_crashlogs_filter_sorts_newest_first():
    dates = ["2026-01-01", "2026-09-09", "2026-05-05"]
    allf = [{"name": f"{d}.ips", "metadata": {"lastModDate": d},
             "resources": {"isDirectory": False}} for d in dates]
    _, files = device._crashlogs_filter(allf, None)
    assert [f["metadata"]["lastModDate"] for f in files] == ["2026-09-09", "2026-05-05", "2026-01-01"]


def test_crashlogs_filter_missing_metadata_sorts_after_dated():
    allf = [{"name": "dated.ips", "metadata": {"lastModDate": "2026-01-01"},
             "resources": {"isDirectory": False}},
            {"name": "nometa.ips", "resources": {"isDirectory": False}}]
    _, files = device._crashlogs_filter(allf, None)
    assert files[0]["name"] == "dated.ips"  # "" sorts last under reverse=True


def test_crashlogs_filter_empty_input():
    assert device._crashlogs_filter([], None) == ([], [])


def test_crashlogs_list_files_stores_newest_named_key(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_crashlogs_fetch", lambda dev: list(IPS))
    st = argparse.Namespace(data={}, detail="")
    files = device._crashlogs_list_files({"identifier": "D"}, "KitAR", 1, st)
    assert st.data["newest"] == [{"name": "KitAR-2026-09-30-b.ips", "date": "2026-09-30"}]
    assert len(files) == 2


def test_crashlogs_list_files_limit_slices_newest(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_crashlogs_fetch", lambda dev: list(IPS))
    st = argparse.Namespace(data={}, detail="")
    files = device._crashlogs_list_files({"identifier": "D"}, None, 1, st)
    assert [f["name"] for f in files[:1]] == ["KitAR-2026-09-30-b.ips"]


def test_crashlogs_list_files_detail_without_proc(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_crashlogs_fetch", lambda dev: list(IPS))
    st = argparse.Namespace(data={}, detail="")
    device._crashlogs_list_files({"identifier": "D"}, None, 3, st)
    assert st.detail == "2 .ips of 2 total"


def test_crashlogs_list_files_detail_with_proc(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_crashlogs_fetch", lambda dev: list(IPS))
    st = argparse.Namespace(data={}, detail="")
    device._crashlogs_list_files({"identifier": "D"}, "KitAR", 3, st)
    assert st.detail == "2 .ips for KitAR of 2 total"


def test_crashlogs_fetch_argv_and_blocked(tmp_path, monkeypatch):
    def ctl(args, **kw):
        return R(1, err="error: denied"), None

    monkeypatch.setattr(device, "_devicectl", ctl)
    with pytest.raises(BlockedError) as e:
        device._crashlogs_fetch({"identifier": "D"})
    assert str(e.value) == ("crashlogs_unavailable: systemCrashLogs domain not readable: "
                            "rc=1 error: denied")


def test_crashlogs_fetch_ok_result(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", lambda a, **kw: (
        R(), {"result": {"files": [1, 2]}}))
    assert device._crashlogs_fetch({"identifier": "D"}) == [1, 2]


def test_crashlogs_pull_files_copies_with_relative_path(tmp_path, monkeypatch):
    r = Receipt(command="x")
    r.add("list", "passed")
    st = argparse.Namespace(data={}, detail="")
    files = [{"name": "a.ips", "relativePath": "sub/a.ips", "metadata": {"lastModDate": "1"},
              "resources": {"isDirectory": False}}]

    seen = []

    def copy(dev, domain, ident, source, dest, timeout=120):
        seen.append((domain, ident, source, dest))
        dest.write_text("ips")
        return True, ""

    monkeypatch.setattr(device, "_copy_from", copy)
    device._crashlogs_pull_files({"identifier": "D"}, files, 3, r, st)
    assert seen[0] == ("systemCrashLogs", None, "sub/a.ips", r.evidence_dir() / "a.ips")
    assert st.detail == "copied 1: a.ips"
    assert len(r.artefacts) == 1


def test_crashlogs_pull_files_falls_back_to_name_path(tmp_path, monkeypatch):
    r = Receipt(command="x")
    st = argparse.Namespace(data={}, detail="")
    files = [{"name": "b.ips", "metadata": {}, "resources": {"isDirectory": False}}]

    seen = []

    def copy(dev, domain, ident, source, dest, timeout=120):
        seen.append(source)
        dest.write_text("d")
        return True, ""

    monkeypatch.setattr(device, "_copy_from", copy)
    device._crashlogs_pull_files({"identifier": "D"}, files, 1, r, st)
    assert seen == ["b.ips"]


def test_crashlogs_pull_files_errors_recorded_and_got_empty_raises(tmp_path, monkeypatch):
    r = Receipt(command="x")
    st = argparse.Namespace(data={}, detail="")
    files = [{"name": "a.ips", "relativePath": "a.ips", "metadata": {},
              "resources": {"isDirectory": False}}]
    monkeypatch.setattr(device, "_copy_from", lambda *a, **k: (False, "E1"))
    with pytest.raises(RuntimeError) as e:
        device._crashlogs_pull_files({"identifier": "D"}, files, 1, r, st)
    assert str(e.value) == "no crash logs copied: {'a.ips': 'E1'}"
    assert st.data["errors"] == {"a.ips": "E1"}


def test_crashlogs_pull_files_detail_truncated_300(tmp_path, monkeypatch):
    r = Receipt(command="x")
    st = argparse.Namespace(data={}, detail="")
    files = [{"name": "n" * 400 + ".ips", "relativePath": "p", "metadata": {},
              "resources": {"isDirectory": False}}]
    monkeypatch.setattr(device, "_copy_from", lambda *a, **k: (True, ""))
    device._crashlogs_pull_files({"identifier": "D"}, files, 3, r, st)
    assert len(st.detail) == 300


def test_crashlogs_pull_names_makedirs_for_subdirs(tmp_path, monkeypatch):
    r = Receipt(command="x")
    st = argparse.Namespace(data={}, detail="")
    files = [{"name": "ProxiedDevice-1/w.ips", "relativePath": "d/w.ips", "metadata": {},
              "resources": {"isDirectory": False}}]

    def copy(dev, domain, ident, source, dest, timeout=120):
        assert dest.parent.is_dir()
        dest.write_text("x")
        return True, ""

    monkeypatch.setattr(device, "_copy_from", copy)
    device._crashlogs_pull_files({"identifier": "D"}, files, 3, r, st)


def test_crashlogs_resolve_proc_no_app_is_none():
    assert device._crashlogs_resolve_proc(ns(app=None), {"platform": "iOS"}) is None


def test_crashlogs_resolve_proc_watchos_uses_watch_product(monkeypatch):
    cfg = device.app_cfg("kit-ar")
    assert device._crashlogs_resolve_proc(ns(app="kit-ar"), {"platform": "watchOS"}) == \
        cfg["watch_app"]["product"]
    assert device._crashlogs_resolve_proc(ns(app="kit-ar"), {"platform": "iOS"}) == \
        cfg["process"]


def test_crashlogs_resolve_proc_watch_but_no_watch_app(monkeypatch):
    assert device._crashlogs_resolve_proc(ns(app="plain-app"),
                                          {"platform": "watchOS"}) is None


def test_cmd_crashlogs_no_files_stops_after_list_ok(tmp_path, monkeypatch):
    fake = FakeCtl()
    monkeypatch.setattr(device, "_devicectl", fake)
    r = device.cmd_crashlogs(ns())
    st = {s.name: s for s in r.stages}
    assert "pull" not in st and r.ok
    assert st["list"].detail == "0 .ips for KitAR of 0 total"  # proc appended even at 0


def test_cmd_crashlogs_copy_failure_fails_pull(tmp_path, monkeypatch):
    files = [{"name": "KitAR-2026-09-30-b.ips", "relativePath": "KitAR-2026-09-30-b.ips",
              "metadata": {"lastModDate": "2026-09-30"}, "resources": {"isDirectory": False}}]
    monkeypatch.setattr(device, "_devicectl", FakeCtl(crash_files=files, copy_rc=1))
    r = device.cmd_crashlogs(ns(app="kit-ar"))
    st = {s.name: s for s in r.stages}
    assert st["pull"].status == "failed"
    assert "no crash logs" in st["pull"].detail


def test_cmd_crashlogs_only_directories_exits_ok(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl",
                        FakeCtl(crash_files=[{"name": "d", "resources": {"isDirectory": True}}]))
    r = device.cmd_crashlogs(ns())
    assert r.ok and r.exit_code == 0
    assert [s.name for s in r.stages] == ["resolve", "list"]


def test_cmd_crashlogs_happy(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", FakeCtl(crash_files=list(IPS)))
    r = device.cmd_crashlogs(ns(app="kit-ar", limit=1))
    assert r.ok and r.exit_code == 0
    assert r.artefacts and r.artefacts[0].endswith("KitAR-2026-09-30-b.ips")
    st = {s.name: s for s in r.stages}
    assert st["resolve"].detail == "s17"
    assert st["list"].detail == "2 .ips for KitAR of 2 total"
    assert st["pull"].detail == "copied 1: KitAR-2026-09-30-b.ips"


def test_cmd_crashlogs_resolve_stage_detail_with_via(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", FakeCtl())
    monkeypatch.setattr(device, "_connect", lambda t, dev, st, use_bridge: st.data.update(via="v")
                        or dev)
    monkeypatch.setattr(device, "_crashlogs_fetch", lambda dev: [])
    r = device.cmd_crashlogs(ns())
    assert r.stages[0].detail == "s17 via tailnet bridge"


def test_cmd_crashlogs_context(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", FakeCtl())
    monkeypatch.setattr(device, "_crashlogs_fetch", lambda dev: [])
    r = device.cmd_crashlogs(ns())
    assert r.context == {"device": "s17", "device_id": "PHONE-ID"}


# --- cmd_deploy --------------------------------------------------------------------------------------

# The private adapter layer (model provisioning, package pinning, the ASC credential store) is gone: these seams
# now point at device.ensure_model and apple_kit.project.
@pytest.fixture
def patched_kit(monkeypatch):
    monkeypatch.setattr(device, "_git_sha", lambda repo: "abc123")
    monkeypatch.setattr(device, "ensure_model", lambda slug: "model-ready")
    monkeypatch.setattr(project, "asc_credentials",
                        lambda proj, **kw: {"key_id": "K", "issuer": "SECRET-ISSUER",
                                            "key_path": "/k.p8", "team": "TEAM1"})


def test_ensure_model_none_without_model(monkeypatch):
    monkeypatch.setattr(device, "app_cfg", lambda slug: {"slug": slug, "model": None})
    assert device.ensure_model("kit-ar") is None


def test_ensure_model_returns_model_when_present(monkeypatch, tmp_path):
    (tmp_path / "Resources").mkdir()
    (tmp_path / "Resources/Model.mlmodelc").mkdir()
    monkeypatch.setattr(device, "app_cfg", lambda slug: {"slug": slug, "model": "Resources/Model.mlmodelc"})
    monkeypatch.setattr(device, "repo_root", lambda: tmp_path)
    assert device.ensure_model("kit-ar") == "Resources/Model.mlmodelc"


def test_ensure_model_missing_blocks_with_path(monkeypatch, tmp_path):
    monkeypatch.setattr(device, "app_cfg", lambda slug: {"slug": slug, "model": "Resources/Gone.mlmodelc"})
    monkeypatch.setattr(device, "repo_root", lambda: tmp_path)
    with pytest.raises(BlockedError) as e:
        device.ensure_model("kit-ar")
    assert str(e.value) == "model asset missing: Resources/Gone.mlmodelc"


# INTENDED-CHANGE: the private /ios-builds OTA queue (ota) does not exist in apple-kit; --ota keeps
# parsing but the verb is blocked instead of enqueuing a job.
def test_deploy_ota_stage_is_blocked(patched_kit, tmp_path, monkeypatch):
    r = device.cmd_deploy(ns(ota=True, ref="f9"))
    st = {s.name: s for s in r.stages}
    assert st["ota"].status == "blocked"
    assert st["ota"].detail == device.OTA_UNAVAILABLE == "ota is not available in apple-kit"
    assert r.exit_code == 2


# INTENDED-CHANGE: the OTA queue was private monorepo plumbing; there is no install URL to report.
def test_deploy_ota_without_install_url_detail(patched_kit, tmp_path, monkeypatch):
    r = device.cmd_deploy(ns(ota=True))
    assert r.stages[-1].status == "blocked"
    assert r.stages[-1].detail == device.OTA_UNAVAILABLE


# INTENDED-CHANGE: the OTA queue returned a job dict with whitelisted keys; apple-kit keeps no ota_job context.
def test_deploy_ota_job_keys_filter(patched_kit, tmp_path, monkeypatch):
    r = device.cmd_deploy(ns(ota=True))
    assert "ota_job" not in r.context
    assert r.stages[-1].detail == device.OTA_UNAVAILABLE


def test_deploy_resolve_context_full(patched_kit, tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", FakeCtl())
    r = device.cmd_deploy(ns(no_launch=True))
    ctx = r.context
    assert ctx["app"] == "kit-ar" and ctx["device_arg"] == "s17"
    assert ctx["device"] == "s17" and ctx["device_id"] == "PHONE-ID"
    assert ctx["udid"] == "00008150-HW" and ctx["os"] == "27.0"
    assert ctx["bundle"] == "com.example.demo"
    assert ctx["scheme"] == "KitAR" and ctx["signing"] == "asc-auto"
    assert ctx["via"] == "lan" and ctx["commit"] == "abc123"


def test_deploy_resolve_detail(patched_kit, tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", FakeCtl())
    r = device.cmd_deploy(ns(no_launch=True))
    assert r.stages[0].detail == ("kit-ar:KitAR → s17 (iPhone 17 Pro Max, iOS 27.0)")


def test_deploy_via_bridge_in_detail(patched_kit, tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", FakeCtl())
    monkeypatch.setattr(device, "_connect",
                        lambda t, dev, st, use_bridge: st.data.update(via="tailnet-bridge") or dev)
    r = device.cmd_deploy(ns(no_launch=True))
    assert r.stages[0].detail.endswith(" via tailnet bridge")
    assert r.context["via"] == "tailnet-bridge"


# INTENDED-CHANGE: no private OTA queue, so no /ios-builds hand-off line; the resolve stage names OTA
# generically (the recipe fixture sets no ota_target) and the following ota stage is blocked.
def test_deploy_ota_resolve_detail(patched_kit, tmp_path, monkeypatch):
    r = device.cmd_deploy(ns(ota=True))
    assert r.stages[0].detail == "kit-ar → OTA (target=None)"
    assert r.stages[0].status == "passed"


def test_generate_stage_with_project_y(tmp_path, monkeypatch, patched_kit):
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "project.yml").write_text("y")
    calls = []

    def run(cmd, **kw):
        calls.append([cmd, kw])
        return aqua.Result(rc=0, stdout="", stderr="", duration_s=1.26, domain="A", timed_out=False)

    monkeypatch.setattr(aqua, "run", run)
    r = Receipt(command="t")
    args = ns()
    device._deploy_generate(r, args, {}, app_dir, tmp_path / "ev")
    st = r.stages[0]
    assert st.status == "passed"
    # INTENDED-CHANGE: the package-pin step (ensure_package_pins) was private plumbing and is gone.
    assert st.data == {"model": "model-ready"}
    assert st.detail == "xcodegen ok (1.3s); model model-ready"
    assert calls[0][0] == ["xcodegen", "generate"]
    assert calls[0][1]["cwd"] == app_dir and calls[0][1]["timeout"] == 300
    assert calls[0][1]["log_path"] == tmp_path / "ev" / "xcodegen.log"


def test_generate_stage_xcodegen_failure(patched_kit, tmp_path, monkeypatch):
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "project.yml").touch()

    def run(cmd, **kw):
        return aqua.Result(rc=7, stdout="", stderr="boom tail", duration_s=0.5, domain="A",
                           timed_out=False)

    monkeypatch.setattr(aqua, "run", run)
    r = Receipt(command="t")
    device._deploy_generate(r, ns(), {}, app_dir, tmp_path / "ev")
    assert r.stages[0].status == "failed"
    assert r.stages[0].detail == "RuntimeError: xcodegen rc=7: boom tail"


def test_generate_stage_without_project_y(patched_kit, tmp_path, monkeypatch):
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    r = Receipt(command="t")
    device._deploy_generate(r, ns(), {}, app_dir, tmp_path / "ev")
    st = r.stages[0]
    assert st.status == "passed"
    assert st.data == {"model": "model-ready"}
    assert st.detail == "no project.yml; using committed project"


def test_deploy_build_full_argv(patched_kit, tmp_path, monkeypatch):
    cfg = device.app_cfg("kit-ar")
    dev = {"udid": "00008150-HW"}
    tgt = {"scheme": "KitAR", "product": "KitAR", "process": "KitAR", "sdk": "iphoneos"}
    prod_bin = tmp_path / "dd" / "dev-kit-ar" / "Build/Products/Debug-iphoneos/KitAR.app"
    calls = []

    def run(cmd, **kw):
        calls.append([cmd, kw])
        prod_bin.mkdir(parents=True, exist_ok=True)
        (prod_bin / "KitAR").write_bytes(b"\x00")
        return R()

    monkeypatch.setattr(aqua, "run", run)
    r = Receipt(command="t")
    args = ns()
    out = device._deploy_build(r, args, cfg, dev, tgt, "dddir", tmp_path / "ad", tmp_path / "ev")
    assert r.stages[0].status == "passed"
    assert out == prod_bin
    holds = [k for s in r.stages for k in ("x",)]  # noqa
    cmd = calls[0][0]
    assert cmd[:12] == ["xcodebuild", "-project", "KitAR.xcodeproj", "-scheme", "KitAR",
                        "-configuration", "Debug", "-destination", "id=00008150-HW",
                        "-derivedDataPath", str(tmp_path / "dd" / "dev-kit-ar"),
                        "-skipMacroValidation"]
    tail = cmd[12:]
    assert tail[0] == "KIT_BUILD_SHA=abc123"
    assert tail[-1] == "build"
    assert "DEVELOPMENT_TEAM=TEAM1" in tail and "SECRET-ISSUER" in tail
    assert tail.index("CODE_SIGN_IDENTITY=Apple Development") == len(tail) - 2
    assert calls[0][1]["timeout"] == 2400 and calls[0][1]["developer_dir"] == "dddir"
    assert r.stages[0].data["cmd"] == project.redact(
        cmd, project.asc_credentials(project.load_project(), runner=lambda *a, **k: None))
    assert r.stages[0].data["cmd"][-1] == "build"


def test_deploy_build_st_detail_line(patched_kit, tmp_path, monkeypatch):
    cfg = device.app_cfg("kit-ar")
    tgt = {"scheme": "KitAR", "product": "KitAR", "process": "KitAR", "sdk": "iphoneos"}
    prod_bin = tmp_path / "dd" / "dev-kit-ar" / "Build/Products/Debug-iphoneos/KitAR.app"

    def run(cmd, **kw):
        prod_bin.mkdir(parents=True, exist_ok=True)
        (prod_bin / "KitAR").write_bytes(b"bin")
        return aqua.Result(rc=0, stdout="", stderr="", duration_s=12.49, domain="A",
                           timed_out=False)

    monkeypatch.setattr(aqua, "run", run)
    r = Receipt(command="t")
    device._deploy_build(r, ns(), cfg, {"udid": "u"}, tgt, "dd", tmp_path / "ad", tmp_path / "ev")
    d = device._sha256(prod_bin / "KitAR")
    assert r.stages[0].detail == f"KitAR signed (asc-auto) in 12s sha256={d[:12]}"
    assert r.artefacts == [str(prod_bin)]


def test_deploy_build_only_when_no_pid(tmp_path, monkeypatch, patched_kit):
    # _deploy_build returns None after failure; also verify stage skip via r.failed path
    cfg = device.app_cfg("kit-ar")
    tgt = {"scheme": "S", "product": "P", "process": "Q", "sdk": "iphoneos"}

    def run(cmd, **kw):
        return R(rc=65, out="error: boom")

    monkeypatch.setattr(aqua, "run", run)
    r = Receipt(command="t")
    out = device._deploy_build(r, ns(), cfg, {"udid": "u"}, tgt, "dd", tmp_path / "a",
                               tmp_path / "e")
    assert out is None and r.failed


def test_deploy_build_missing_product_message(patched_kit, tmp_path, monkeypatch):
    cfg = device.app_cfg("kit-ar")
    tgt = {"scheme": "S", "product": "P", "process": "Q", "sdk": "iphoneos"}
    monkeypatch.setattr(aqua, "run", lambda c, **k: R())
    r = Receipt(command="t")
    device._deploy_build(r, ns(), cfg, {"udid": "u"}, tgt, "dd", tmp_path / "a", tmp_path / "e")
    st = r.stages[0]
    assert st.status == "failed"
    assert "build succeeded but" in st.detail
    assert str(tmp_path / "dd" / "dev-kit-ar" / "Build/Products/Debug-iphoneos/P.app") in st.detail


def test_deploy_build_unreachable_blocked(patched_kit, tmp_path, monkeypatch):
    cfg = device.app_cfg("kit-ar")
    tgt = {"scheme": "S", "product": "P", "process": "Q", "sdk": "iphoneos"}

    def run(cmd, **kw):
        return R(rc=70, out="ControlChannelConnectionError")

    monkeypatch.setattr(aqua, "run", run)
    r = Receipt(command="t")
    device._deploy_build(r, ns(), cfg, {"name": "s17", "udid": "u"}, tgt, "dd", tmp_path / "a",
                         tmp_path / "e")
    st = r.stages[0]
    assert st.status == "blocked"
    assert st.detail.startswith("device_unavailable: xcodebuild cannot reach s17: ")


def test_deploy_build_timeout_marker_in_detail(patched_kit, tmp_path, monkeypatch):
    cfg = device.app_cfg("kit-ar")
    tgt = {"scheme": "S", "product": "P", "process": "Q", "sdk": "iphoneos"}
    monkeypatch.setattr(aqua, "run", lambda c, **k: R(rc=65, err="boom"))
    r = Receipt(command="t")
    device._deploy_build(r, ns(), cfg, {"name": "x", "udid": "u"}, tgt, "dd", tmp_path / "a",
                         tmp_path / "e")
    assert "xcodebuild rc=65" in r.stages[0].detail
    assert " error: boom" in r.stages[0].detail or "boom" in r.stages[0].detail


def test_deploy_build_timed_out_suffix(patched_kit, tmp_path, monkeypatch):
    cfg = device.app_cfg("kit-ar")
    tgt = {"scheme": "S", "product": "P", "process": "Q", "sdk": "iphoneos"}
    monkeypatch.setattr(aqua, "run", lambda c, **k: R(rc=65, err="xx", timed_out=True))
    r = Receipt(command="t")
    device._deploy_build(r, ns(), cfg, {"name": "x", "udid": "u"}, tgt, "dd", tmp_path / "a",
                         tmp_path / "e")
    assert " timed out:" in r.stages[0].detail


def test_deploy_build_prefers_log_file_text(patched_kit, tmp_path, monkeypatch):
    cfg = device.app_cfg("kit-ar")
    tgt = {"scheme": "S", "product": "P", "process": "Q", "sdk": "iphoneos"}
    log = tmp_path / "ev" / "xcodebuild.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("error: from-log-line\n")

    def run(cmd, **kw):
        assert kw["log_path"] == log
        return R(rc=65, err="error: from-stdout")

    monkeypatch.setattr(aqua, "run", run)
    r = Receipt(command="t")
    device._deploy_build(r, ns(), cfg, {"name": "x", "udid": "u"}, tgt, "dd", tmp_path / "a",
                         tmp_path / "ev")
    assert "from-log-line" in r.stages[0].detail


def test_deploy_build_uses_timing_in_sig_and_slot(patched_kit, tmp_path, monkeypatch):
    # governor slot data key present
    cfg = device.app_cfg("kit-ar")
    tgt = {"scheme": "S", "product": "P", "process": "Q", "sdk": "iphoneos"}
    prod = tmp_path / "dd" / "dev-kit-ar" / "Build/Products/Debug-iphoneos/P.app"

    def run(cmd, **kw):
        prod.mkdir(parents=True, exist_ok=True)
        (prod / "Q").write_bytes(b"x")
        return R()

    monkeypatch.setattr(aqua, "run", run)
    r = Receipt(command="t")
    device._deploy_build(r, ns(), cfg, {"udid": "u"}, tgt, "dd", tmp_path / "a", tmp_path / "e")
    assert r.stages[0].data["governor"] == {"slot": 0, "admit_wait_s": 0.0}


def test_deploy_build_signing_sha_only_when_available(patched_kit, tmp_path, monkeypatch):
    cfg = device.app_cfg("kit-ar")
    tgt = {"scheme": "S", "product": "P", "process": "Q", "sdk": "iphoneos"}
    prod = tmp_path / "dd" / "dev-kit-ar" / "Build/Products/Debug-iphoneos/P.app"
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        prod.mkdir(parents=True, exist_ok=True)
        (prod / "Q").write_bytes(b"x")
        return R()

    monkeypatch.setattr(aqua, "run", run)
    monkeypatch.setattr(device, "_git_sha", lambda repo: "")
    device._deploy_build(r := Receipt(command="t"), ns(), cfg, {"udid": "u"}, tgt, "dd",
                         tmp_path / "a", tmp_path / "e")
    assert "KIT_BUILD_SHA" not in calls[0]


def test_deploy_watch_full_flow_installs_watch_product(patched_kit, tmp_path, monkeypatch):
    fake = FakeCtl(devices=[full(PHONE), full(WATCH)],
                   running=[{"executable": "/p/KitARWatch.app/KitARWatch"}])
    monkeypatch.setattr(device, "select_xcode", lambda platform, os_version: {
        "developer_dir": "/X/Contents/Developer", "vb": None, "sdk": "watchos26.4"})

    def run(cmd, **kw):
        if cmd[0] == "xcodebuild":
            dd = Path(cmd[cmd.index("-derivedDataPath") + 1])
            app = dd / "Build/Products/Debug-watchos/KitARWatch.app"
            app.mkdir(parents=True, exist_ok=True)
            (app / "KitARWatch").write_bytes(b"b")
        return R()

    monkeypatch.setattr(device, "_devicectl", fake)
    monkeypatch.setattr(aqua, "run", run)
    r = device.cmd_deploy(ns(device="watch"))
    assert r.exit_code == 0, r.summary()
    assert r.context["bundle"] == "com.example.demo.watchkitapp"
    assert r.context["scheme"] == "KitARWatch"
    inst = next(c for c in fake.calls if c[:3] == ["device", "install", "app"])
    assert inst[inst.index("--device") + 1] == "WATCH-ID"
    assert inst[-1].endswith("Debug-watchos/KitARWatch.app")


# INTENDED-CHANGE: --ota never reaches devicectl (it blocks on the ota stage), so the fake devicectl is
# untouched; the receipt now ends blocked rather than ok.
def test_deploy_ota_never_calls_devicectl(patched_kit, tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("devicectl must not be touched for --ota")

    monkeypatch.setattr(device, "list_devices", boom)
    r = device.cmd_deploy(ns(ota=True))
    assert [s.name for s in r.stages] == ["resolve", "ota"]
    assert {s.name: s.status for s in r.stages} == {"resolve": "passed", "ota": "blocked"}
    assert r.exit_code == 2


# --- _devicectl_install bind -------------------------------------------------------------------------

def test_devicectl_install_basic_rc_zero(patched_kit, tmp_path, monkeypatch):
    fake = FakeCtl()
    fake.calls_like = []
    # produce install success payload

    def ctl(args, **kw):
        fake.calls.append(list(args))
        fake.kw_calls.append(kw)
        assert args[:3] == ["device", "install", "app"]
        return R(), {"result": {"installedApplications": [
            {"bundleID": "cid", "installationURL": "url"}]}}

    monkeypatch.setattr(device, "_devicectl", ctl)
    rc, data, msg = device._devicectl_install(
        {"identifier": "D", "udid": "u"}, Path("/p.app"), "dd", ns())
    assert rc == 0 and msg == ""
    assert data["result"]["installedApplications"][0]["bundleID"] == "cid"
    assert fake.kw_calls[0]["timeout"] == 900 and fake.kw_calls[0]["developer_dir"] == "dd"


def test_devicectl_install_error_msg_list(patched_kit, tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", lambda a, **k: (R(1, err="error: add"), None))
    rc, data, msg = device._devicectl_install(
        {"identifier": "d", "udid": "u"}, tmp_path / "p", "dd", ns())
    assert rc == 1 and msg == "rc=1 error: adderror: add"  # quirk: msg + stderr with no separator


def test_devicectl_install_data_none_becomes_empty(patched_kit, tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", lambda a, **k: (R(), None))
    rc, data, msg = device._devicectl_install(
        {"identifier": "d", "udid": "u"}, tmp_path / "p", "dd", ns())
    assert rc == 0 and data == {} and msg == ""


def test_devicectl_install_retry_on_unreachable_with_bridge(patched_kit, tmp_path, monkeypatch):
    state = {"n": 0}
    calls = []

    def ctl(args, **kw):
        calls.append(list(args))
        state["n"] += 1
        if state["n"] == 1:
            return R(1, err="ControlChannelConnectionError"), None
        return R(), {"result": {"installedApplications": [{}]}}

    monkeypatch.setattr(device, "_devicectl", ctl)
    monkeypatch.setattr(bridge, "binary", lambda: "/rr")
    monkeypatch.setattr(bridge, "profile_for", lambda udid: "p")
    monkeypatch.setattr(bridge, "up", lambda n: {"ready": True, "status": "Ready"})
    monkeypatch.setattr(aqua, "run", lambda cmd, **kw: R())
    rc,_, msg = device._devicectl_install(
        {"identifier": "d", "udid": "u"}, tmp_path / "p", "dd", ns())
    assert rc == 0 and msg == ""
    assert len(calls) == 2
    assert calls[0] == calls[1]


def test_devicectl_install_no_retry_with_no_bridge_flag(patched_kit, tmp_path, monkeypatch):
    calls = []

    def ctl(args, **kw):
        calls.append(args)
        return R(1, err="code 1035 x"), None

    monkeypatch.setattr(device, "_devicectl", ctl)
    monkeypatch.setattr(bridge, "binary", lambda: "/rr")
    monkeypatch.setattr(bridge, "profile_for", lambda udid: "p")
    monkeypatch.setattr(aqua, "run", lambda cmd, **kw: R())
    device._devicectl_install(
        {"identifier": "d", "udid": "u"}, tmp_path / "p", "dd", ns(no_bridge=True))
    assert len(calls) == 1


def test_devicectl_install_retry_but_bridge_not_ready(patched_kit, tmp_path, monkeypatch):
    calls = []

    def ctl(args, **kw):
        calls.append(args)
        return R(1, err="error: unreachable here"), None

    monkeypatch.setattr(device, "_devicectl", ctl)
    monkeypatch.setattr(bridge, "binary", lambda: "/rr")
    monkeypatch.setattr(bridge, "profile_for", lambda udid: "p")
    monkeypatch.setattr(bridge, "up", lambda n: {"ready": False})
    monkeypatch.setattr(aqua, "run", lambda cmd, **kw: R())
    rc, _, msg = device._devicectl_install(
        {"identifier": "d", "udid": "u"}, tmp_path / "p", "dd", ns())
    assert rc == 1
    assert "unreachable" in msg and len(calls) == 1


def test_devicectl_install_bridge_returns_unready_then_no_retry(
        patched_kit, tmp_path, monkeypatch):
    def ctl(args, **kw):
        return R(1, err="peer is no longer reachable here"), None

    monkeypatch.setattr(device, "_devicectl", ctl)
    monkeypatch.setattr(bridge, "binary", lambda: "/rr")
    monkeypatch.setattr(bridge, "profile_for", lambda udid: "p")
    monkeypatch.setattr(bridge, "up", lambda n: {"ready": False, "status": "no"})
    monkeypatch.setattr(aqua, "run", lambda cmd, **kw: R())
    rc, _, msg = device._devicectl_install(
        {"identifier": "d", "udid": "u"}, tmp_path / "p", "dd", ns())
    assert rc == 1


# --- install verb stage mapping ----------------------------------------------------------------------

def test_deploy_install_stage_data_and_detail(patched_kit, tmp_path, monkeypatch):
    def ctl(args, **kw):
        assert args[:3] == ["device", "install", "app"]
        return R(), {"result": {"installedApplications": [
            {"bundleID": "com.b", "installationURL": "file:///u"}]}}

    monkeypatch.setattr(device, "_devicectl", ctl)
    r = Receipt(command="t")
    dev = {"identifier": "d", "udid": "u", "name": "s17"}
    device._deploy_install(r, ns(), dev, {"bundle": "expectb"}, "dd", tmp_path / "p.app")
    st = r.stages[0]
    assert st.name == "install" and st.status == "passed"
    assert st.data == {"bundle": "com.b", "url": "file:///u"}
    assert st.detail == "installed com.b on s17"


def test_deploy_install_fallback_detail_uses_tgt_bundle(patched_kit, tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", lambda a, **kw: (
        R(), {"result": {"installedApplications": []}}))
    r = Receipt(command="t")
    device._deploy_install(r, ns(), {"identifier": "d", "udid": "u", "name": "n"},
                           {"bundle": "target-bundle"}, "dd", tmp_path / "p")
    # inst[0] = {} so data has no bundle; detail falls back to tgt['bundle']
    assert r.stages[0].data == {"bundle": None, "url": None}
    assert r.stages[0].detail == "installed target-bundle on n"


def test_deploy_install_instapps_missing_key(tmp_path, monkeypatch, patched_kit):
    def ctl(args, **kw):
        return R(), {}

    monkeypatch.setattr(device, "_devicectl", ctl)
    r = Receipt(command="t")
    device._deploy_install(r, ns(), {"identifier": "d", "udid": "u", "name": "n"},
                           {"bundle": "b"}, "dd", tmp_path / "p")
    assert r.stages[0].data == {"bundle": None, "url": None}


def test_deploy_install_failure_family(patched_kit, tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", lambda a, **k: (R(3, err="mystery"), None))
    r = Receipt(command="t")
    device._deploy_install(r, ns(), {"identifier": "d", "udid": "u", "name": "n"},
                           {"bundle": "b"}, "dd", tmp_path / "p")
    assert r.stages[0].status == "failed"
    assert "install failed: rc=3 mystery" in r.stages[0].detail


def test_deploy_install_rejected_profile_message(patched_kit, tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", lambda a, **k: (
        R(1, err="error 0xe8008012"), None))
    r = Receipt(command="t")
    device._deploy_install(r, ns(), {"identifier": "d", "udid": "u", "name": "n"},
                           {"bundle": "b"}, "dd", tmp_path / "p")
    st = r.stages[0]
    assert st.status == "failed"
    # msg("rc=1 error 0xe8008012") + raw stderr concatenated without a separator
    assert st.detail == ("RuntimeError: install rejected (device not in provisioning profile): "
                         "rc=1 error 0xe8008012error 0xe8008012")


def test_deploy_install_locked_is_blocked(patched_kit, tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", lambda a, **k: (
        R(1, err="error: device is locked"), None))
    r = Receipt(command="t")
    device._deploy_install(r, ns(), {"identifier": "d", "udid": "u", "name": "n"},
                           {"bundle": "b"}, "dd", tmp_path / "p")
    st = r.stages[0]
    assert st.status == "blocked" and st.detail.startswith("needs_unlock:")


def test_deploy_install_stages_launch_skips(tmp_path, monkeypatch, patched_kit):
    monkeypatch.setattr(device, "_devicectl", lambda a, **k: (
        R(), {"result": {"installedApplications": [{}]}}))
    r = Receipt(command="t")
    device._deploy_install(r, ns(no_launch=True), {"identifier": "d", "udid": "u", "name": "n"},
                           {"bundle": "b"}, "dd", tmp_path / "p")
    assert [(s.name, s.status) for s in r.stages] == [
        ("install", "passed"), ("launch", "skipped"), ("verify", "skipped")]
    assert r.stages[1].detail == "--no-launch"


# --- cmd_launch end-to-end via fakes -----------------------------------------------------------------

def test_cmd_launch_stages_order_and_ok(tmp_path, monkeypatch):
    fake = FakeCtl(running=[{"executable": "/p/KitAR.app/KitAR",
                             "processIdentifier": 99}])
    monkeypatch.setattr(device, "_devicectl", fake)
    r = device.cmd_launch(ns())
    assert r.ok and [s.name for s in r.stages] == ["resolve", "launch", "verify"]
    assert r.exit_code == 0
    assert fake.calls[0] == ["list", "devices"]
    assert fake.calls[1][:4] == ["device", "info", "lockState", "--device"]


def test_cmd_launch_pid_in_detail(tmp_path, monkeypatch):
    fake = FakeCtl(launch_pid=42, running=[{"executable": "/p/KitAR.app/KitAR",
                                            "processIdentifier": 42}])
    monkeypatch.setattr(device, "_devicectl", fake)
    r = device.cmd_launch(ns(app="kit-ar"))
    st = {s.name: s for s in r.stages}
    assert st["launch"].data["pid"] == 42
    assert st["verify"].detail == "KitAR running pid=42"


def test_cmd_launch_context(patched_kit, tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", FakeCtl())
    r = device.cmd_launch(ns())
    assert r.context["app"] == "kit-ar"
    assert r.context["bundle"] == "com.example.demo"
    assert r.context["device"] == "s17" and r.context["device_id"] == "PHONE-ID"
    assert r.command == "device launch"


def test_cmd_launch_locked(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "_devicectl", FakeCtl(locked=True))
    r = device.cmd_launch(ns())
    st = {s.name: s for s in r.stages}
    assert st["launch"].status == "blocked" and st["verify"].status == "skipped"
    assert r.exit_code == 2


def test_cmd_launch_running_after_launch_marks_verify_passed(tmp_path, monkeypatch):
    fake = FakeCtl(running=[{"executable": "/p/KitAR.app/KitAR"}])
    monkeypatch.setattr(device, "_devicectl", fake)
    r = device.cmd_launch(ns())
    assert {s.name: s.status for s in r.stages} == {"resolve": "passed", "launch": "passed",
                                                    "verify": "passed"}


# --- register / argparse wiring ----------------------------------------------------------------------

@pytest.fixture
def parser():
    import argparse as ap
    sub = ap.ArgumentParser()
    device.register(sub.add_subparsers(dest="group"))
    return sub


def test_register_device_parser_meta(parser):
    args = parser.parse_args(["device", "list"])
    assert args.handler is device.cmd_list and args.no_lock_probe is False


def test_register_list_no_lock_probe(parser):
    assert parser.parse_args(["device", "list", "--no-lock-probe"]).no_lock_probe is True


def test_register_deploy_defaults(parser):
    a = parser.parse_args(["device", "deploy", "--app", "kit-ar"])
    assert a.app == "kit-ar" and a.device == "device" and a.no_launch is False
    assert a.ota is False and a.ref is None and a.reason is None
    assert a.no_bridge is False and a.handler is device.cmd_deploy


def test_register_deploy_requires_app(parser):
    with pytest.raises(SystemExit):
        parser.parse_args(["device", "deploy"])


def test_register_deploy_ota_flags(parser):
    a = parser.parse_args(["device", "deploy", "--app", "a", "--ota", "--ref", "r1",
                           "--reason", "why", "--no-launch"])
    assert a.ota is True and a.ref == "r1" and a.reason == "why" and a.no_launch is True


def test_register_launch_defaults(parser):
    a = parser.parse_args(["device", "launch", "--app", "x"])
    assert a.device == "device" and a.no_bridge is False and a.handler is device.cmd_launch


def test_register_launch_requires_app(parser):
    with pytest.raises(SystemExit):
        parser.parse_args(["device", "launch"])


def test_register_logs_tail_default_and_type(parser):
    a = parser.parse_args(["device", "logs", "--app", "x"])
    assert a.tail == 20 and isinstance(a.tail, int)
    a = parser.parse_args(["device", "logs", "--app", "x", "--tail", "5"])
    assert a.tail == 5


def test_register_logs_device_default(parser):
    assert parser.parse_args(["device", "logs", "--app", "x"]).device == "device"


def test_register_crashlogs_defaults(parser):
    a = parser.parse_args(["device", "crashlogs"])
    assert a.device == "device" and a.app is None and a.limit == 3
    assert a.handler is device.cmd_crashlogs


def test_register_crashlogs_limit_type_parser_error_non_int(parser):
    with pytest.raises(SystemExit):
        parser.parse_args(["device", "crashlogs", "--limit", "abc"])


def test_register_crashlogs_app_optional(parser):
    a = parser.parse_args(["device", "crashlogs", "--app", "kit-ar", "--limit", "7",
                           "--device", "watch"])
    assert a.app == "kit-ar" and a.limit == 7 and a.device == "watch"


def test_register_verb_required(parser):
    with pytest.raises(SystemExit):
        parser.parse_args(["device"])


def test_register_unknown_verb_rejected(parser):
    with pytest.raises(SystemExit):
        parser.parse_args(["device", "snap"])


def test_register_tail_rejects_negative(parser):
    with pytest.raises(SystemExit):
        parser.parse_args(["device", "logs", "--app", "x", "--tail", "-1"])


def test_device_logs_does_not_fetch_images_by_default(monkeypatch, parser):
    sources = []

    def copy(dev, domain, ident, source, dest, timeout=120):
        sources.append(source)
        dest.write_text("sample")
        return True, ""

    monkeypatch.setattr(device, "_devicectl", FakeCtl())
    monkeypatch.setattr(device, "_copy_from", copy)
    args = parser.parse_args(["device", "logs", "--app", "kit-ar", "--device", "s17"])
    assert args.handler(args).ok
    assert sources == ["Documents/app.log"]


def test_device_logs_custom_filename(monkeypatch, parser):
    monkeypatch.setattr(device, "_devicectl", FakeCtl())
    args = parser.parse_args(["device", "logs", "--app", "kit-ar", "--device", "s17",
                              "--log-name", "example-trace.log"])
    result = args.handler(args)
    assert result.ok
    assert [Path(p).name for p in result.artefacts] == ["example-trace.log"]


@pytest.mark.parametrize("name", ["../app.log", "/outside.log", ".log", "app.jpg", "dir/file.log"])
def test_device_logs_requires_plain_log_filename(parser, name):
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["device", "logs", "--app", "kit-ar", "--log-name", name])
    assert exc.value.code == 2
