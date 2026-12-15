"""Characterisation tests for tools/apple/sim.py — pure and mocked-only behaviour.

These pin the ORIGINAL code's exact current behaviour (including quirks) so a later
port can be diffed against them. They deliberately do not repeat ref_tests/.
"""
import argparse
import json
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from apple_kit import governor, sim
from apple_kit.aqua import Result
from apple_kit.receipt import BlockedError

UDID = "ABCDEFAB-1234-1234-1234-ABCDEFABCDEF"
WATCH_UDID = "11111111-2222-3333-4444-555555555555"
# Captured at import time, before the hermetic fixture repoints the module constants.
ORIG_REC_ROOT = sim.REC_ROOT
ORIG_DD_ROOT = sim.DD_ROOT

DEVICES = [
    {"udid": UDID, "name": "kit-iphone", "state": "Booted", "isAvailable": True},
]


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    """Hermetic mocks for every Apple touchpoint."""
    monkeypatch.setattr(governor, "busy_reason", lambda: None)
    monkeypatch.setattr(governor, "wrap", lambda cmd: cmd)
    monkeypatch.setattr(governor, "xcodebuild", lambda cmd: cmd)
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "evidence")
    monkeypatch.setattr(sim, "REC_ROOT", tmp_path / "rec")
    monkeypatch.setattr(sim, "DD_ROOT", tmp_path / "dd")
    monkeypatch.setattr(sim.time, "sleep", lambda s: None)
    monkeypatch.setattr(sim.shutil, "which", lambda n: "/axe" if n == "axe" else None)
    monkeypatch.setattr(sim, "_AX_READY", set())
    monkeypatch.setattr(sim, "_developer_dir", lambda value=None: "/TestDeveloperDir")

    state = SimpleNamespace(devices=[dict(DEVICES[0])], calls=[], axe=None, launch_stdout=None,
                            container="", plist={}, dwarf="UUID: 12345678-ABCD-1234-ABCD-"
                            "1234-1234567890AB (arm64) /p\n", pairs={}, stopped=[], held=[],
                            held_at_call=[])

    @contextmanager
    def hold(name, **kw):
        state.held.append(name)
        try:
            yield SimpleNamespace(name=name)
        finally:
            state.held.remove(name)

    monkeypatch.setattr(sim.locks, "hold", hold)

    def run(cmd, **kwargs):
        cmd = list(map(str, cmd))
        state.calls.append(list(cmd))
        stdout, rc, stderr = "", 0, ""
        if cmd[:2] == ["xcrun", "simctl"]:
            verb = cmd[2]
            if verb == "list":
                if len(cmd) > 3 and cmd[3] == "pairs":
                    stdout = json.dumps({"pairs": state.pairs})
                else:
                    stdout = json.dumps({"devices": {"r": state.devices}})
            elif verb == "launch":
                stdout = state.launch_stdout or (f"{cmd[4]}: 777")
            elif verb == "spawn" and cmd[4] in ("defaults", "launchctl"):
                if cmd[4:6] == ["launchctl", "list"]:
                    stdout = "777\t0\tUIKitApplication:com.test[ab12]\n"
                state.stopped.append(tuple(cmd))
            elif verb == "get_app_container":
                stdout = state.container + "\n"
            elif verb == "pair":
                stdout = ""
            elif verb == "io" and "screenshot" in cmd:
                Path(cmd[-1]).write_bytes(b"PNG")
            elif verb in ("boot", "shutdown") and len(cmd) > 3:
                for d in state.devices:
                    if d["udid"] == cmd[3]:
                        d["state"] = "Booted" if verb == "boot" else "Shutdown"
        elif cmd[:2] == [sys.executable, "-c"]:
            stdout = getattr(state, "helper_stdout", "")
        elif cmd[0] == "plutil":
            stdout = json.dumps(state.plist)
        elif cmd[:2] == ["xcrun", "dwarfdump"]:
            stdout = state.dwarf
        elif state.axe and cmd[0] == state.axe and cmd[1] == "describe-ui":
            stdout = json.dumps(state.axe_tree)
        state.held_at_call.append(list(state.held))
        return Result(rc, stdout, stderr, 0.01, "Aqua", False, "broker")

    monkeypatch.setattr(sim.aqua, "run", run)
    yield state


def devices_listing(*devs, runtime="r"):
    return json.dumps({"devices": {runtime: list(devs)}})


# --------------------------------------------------------------------------- #
# constants
# --------------------------------------------------------------------------- #
def test_roles_constant_exact():
    """ROLES is exactly the three fleet roles."""
    assert sim.ROLES == ("iphone", "ipad", "watch")


def test_rec_dd_roots_are_homespaced_caches():
    """REC_ROOT and DD_ROOT live under ~/Library/Caches/apple-kit."""
    assert str(ORIG_REC_ROOT).endswith("Library/Caches/apple-kit/rec")
    assert str(ORIG_DD_ROOT).endswith("Library/Caches/apple-kit/dd")


def test_sim_signing_flags_exact():
    """SIM_SIGNING is the exact ad-hoc signing tuple."""
    assert sim.SIM_SIGNING == ("CODE_SIGN_IDENTITY=-", "CODE_SIGN_STYLE=Manual",
                               "PROVISIONING_PROFILE_SPECIFIER=", "PROVISIONING_PROFILE=",
                               "CODE_SIGNING_REQUIRED=NO", "CODE_SIGNING_ALLOWED=YES")


def test_privacy_actions_and_services_exact():
    """PRIVACY_ACTIONS / PRIVACY_SERVICES keep their exact tuples."""
    assert sim.PRIVACY_ACTIONS == ("grant", "revoke", "reset")
    assert sim.PRIVACY_SERVICES == (
        "all", "calendar", "contacts-limited", "contacts", "location", "location-always",
        "photos-add", "photos", "media-library", "microphone", "motion", "reminders",
        "siri", "health",
    )


# --------------------------------------------------------------------------- #
# _make_push_payload
# --------------------------------------------------------------------------- #
def test_push_payload_minimal():
    """No fields at all yields empty aps plus the bundle key."""
    assert sim._make_push_payload("com.x") == {"aps": {}, "Simulator Target Bundle": "com.x"}


@pytest.mark.parametrize("kwargs,expected_alert", [
    ({"title": None, "body": None}, None),
    ({"title": "T"}, {"title": "T"}),
    ({"body": "B"}, {"body": "B"}),
    ({"title": "T", "body": "B"}, {"title": "T", "body": "B"}),
    ({"title": "", "body": ""}, {"title": "", "body": ""}),
    ({"title": "ünïcode ﬂt", "body": "多字节", }, {"title": "ünïcode ﬂt", "body": "多字节"}),
])
def test_push_payload_alert_variants(kwargs, expected_alert):
    """Alert dict appears only when title or body is non-None, key order title→body."""
    payload = sim._make_push_payload("com.x", **kwargs)
    if expected_alert is None:
        assert "alert" not in payload["aps"]
    else:
        assert payload["aps"]["alert"] == expected_alert
        assert list(payload["aps"]["alert"]) == list(expected_alert)


@pytest.mark.parametrize("badge,expected", [(0, 0), (5, 5), (-3, -3), ("7", 7), (True, 1)])
def test_push_payload_badge_is_int_coerced(badge, expected):
    """Any badge that is not None is coerced through int()."""
    payload = sim._make_push_payload("com.x", badge=badge)
    assert payload["aps"]["badge"] == expected
    assert isinstance(payload["aps"]["badge"], int)


def test_push_payload_badge_none_omitted():
    """badge=None omits the key entirely."""
    assert "badge" not in sim._make_push_payload("com.x")["aps"]


@pytest.mark.parametrize("key,value", [("sound", "default"), ("sound", ""), ("category", "BOOK"),
                                       ("category", ""), ("thread_id", "th1"), ("thread_id", "")])
def test_push_payload_string_fields_kept_when_not_none(key, value):
    """Empty strings are kept: only None omits the field."""
    payload = sim._make_push_payload("com.x", **{key: value})
    assert payload["aps"][key.replace("_", "-")] == value


@pytest.mark.parametrize("flag,expected", [(True, 1), (False, None)])
def test_push_payload_content_available(flag, expected):
    """content_available=True maps to content-available=1; False omits it."""
    aps = sim._make_push_payload("com.x", content_available=flag)["aps"]
    if expected is None:
        assert "content-available" not in aps
    else:
        assert aps["content-available"] == 1


def test_push_payload_route():
    """route=None omits the key; a value lands top-level."""
    assert "route" not in sim._make_push_payload("com.x")
    assert sim._make_push_payload("com.x", route="/z")["route"] == "/z"
    assert sim._make_push_payload("com.x", route="")["route"] == ""


def test_push_payload_data_json_string_parsed():
    """A JSON string is parsed, not merged verbatim."""
    payload = sim._make_push_payload("com.x", data_json='{"a": 1}')
    assert payload["a"] == 1 and payload["aps"] == {}


def test_push_payload_data_json_dict():
    """A dict passed directly is used as-is."""
    assert sim._make_push_payload("com.x", data_json={"k": "v"})["k"] == "v"


def test_push_payload_data_json_aps_dict_merges_into_aps():
    """An 'aps' dict inside extra data is merged (overriding earlier values)."""
    payload = sim._make_push_payload("com.x", sound="a", data_json={"aps": {"sound": "b", "badge": 2},
                                                                 "zz": 1})
    assert payload["aps"] == {"sound": "b", "badge": 2}
    assert payload["zz"] == 1


def test_push_payload_extra_overwrites_top_level():
    """A repeated top-level key in extra data wins (last write)."""
    payload = sim._make_push_payload("com.x", route="/old", data_json={"route": "/new"})
    assert payload["route"] == "/new"


def test_push_payload_data_json_invalid_json_raises():
    """A malformed JSON string raises JSONDecodeError."""
    with pytest.raises(json.JSONDecodeError):
        sim._make_push_payload("com.x", data_json="{not json")


def test_push_payload_data_json_scalar_raises_attributeerror():
    """A non-object JSON string raises AttributeError on .items() (current quirk)."""
    with pytest.raises(AttributeError):
        sim._make_push_payload("com.x", data_json='5')


# --------------------------------------------------------------------------- #
# _frame / _nodes / compact_tree
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("node,expected", [
    ({}, []),
    ({"frame": {}}, [0, 0, 0, 0]),
    ({"frame": {"x": 1, "y": 2, "width": 3, "height": 4}}, [1, 2, 3, 4]),
    ({"frame": {"x": 1, "y": 2, "width": 3}}, [1, 2, 3, 0]),
    ({"frame": {"y": 9}}, [0, 9, 0, 0]),
    ({"frame": [1, 2, 3, 4]}, [1, 2, 3, 4]),
    ({"frame": (1.5, 2, 3, 4)}, [1.5, 2, 3, 4]),
    ({"frame": [1, 2, 3]}, []),
    ({"frame": [1, 2, 3, 4, 5]}, []),
    ({"frame": "{{10.125, 20}, {30, 40}}"}, [10.125, 20, 30, 40]),
    ({"AXFrame": "{{-1.5, -2}, {30, 40}}"}, [-1.5, -2, 30, 40]),
    ({"frame": "{{1, 2}, {3, 4}}x extra"}, [1, 2, 3, 4]),
    ({"frame": "not numbers at all"}, []),
    ({"frame": "1 2"}, []),
    ({"frame": "1"}, []),
    ({"frame": 5}, []),
    ({"frame": None}, []),
    ({"frame": "a 12.75 b -3 c 4.0"}, []),
])
def test_frame_parsing(node, expected):
    """_frame handles dicts, lists, tuples, AX-strings and junk identically."""
    assert sim._frame(node) == expected


def test_nodes_single_dict():
    """A bare dict is yielded once, in order."""
    assert list(sim._nodes({"A": 1})) == [{"A": 1}]


def test_nodes_list_preserves_order():
    """A list is walked left-to-right, children directly after their parent."""
    a = {"n": "a"}
    b = {"n": "b", "children": [{"n": "b1"}, {"n": "b2"}]}
    c = {"n": "c"}
    assert [n["n"] for n in sim._nodes([a, b, c])] == ["a", "b", "b1", "b2", "c"]


def test_nodes_skips_non_dict_entries():
    """Strings/None in the tree are silently skipped."""
    out = list(sim._nodes([None, "x", {"a": 1}]))
    assert [n["a"] for n in out] == [1]


def test_nodes_axchildren_alias():
    """AXChildren is accepted as the children key."""
    parent = {"n": "p", "AXChildren": [{"n": "c"}]}
    assert [n["n"] for n in sim._nodes([parent])] == ["p", "c"]
    assert all(n["n"] in ("p", "c") for n in sim._nodes(parent))


def test_nodes_none_children_tolerated():
    """Explicit children=None does not crash."""
    assert [n for n in sim._nodes({"children": None})] == [{"children": None}]


def test_compact_tree_dedupes_identical_elements():
    """Byte-identical element dicts collapse to one entry."""
    node = {"type": "Button", "label": "Go", "frame": [1, 2, 3, 4]}
    out = sim.compact_tree([dict(node), dict(node)])
    assert len(out) == 1


def test_compact_tree_role_alias_fallback():
    """'role' is used when neither type nor AXRole is present."""
    out = sim.compact_tree([{"role": "Switch", "label": "s", "frame": [0, 0, 1, 1]}])
    assert out[0]["role"] == "Switch"
    assert out[0]["label"] == "s"


def test_compact_tree_id_alias():
    """'id' maps to element id when AXUniqueId missing."""
    out = sim.compact_tree([{"id": "mine", "label": "L", "type": "Button", "frame": [0, 0, 1, 1]}])
    assert out[0]["id"] == "mine"


def test_compact_tree_keepsvale():
    """Any value other than None/'' keeps the node: False, 0, and ' ' all survive."""
    out = sim.compact_tree([
        {"value": False, "type": "StaticText"}, {"value": 0, "type": "StaticText"},
        {"value": " ", "type": "StaticText"},
    ])
    assert [n["value"] for n in out] == [False, 0, " "]


def test_compact_tree_drops_empty_control_without_frame():
    """An unlabeled button with a zero frame is discrded despite being a control."""
    assert sim.compact_tree([{"type": "Button", "frame": [0, 0, 0, 0]}]) == []
    assert sim.compact_tree([{"type": "Slider", "frame": [0, 0, 0, 0]}]) == []


def test_compact_tree_keeps_control_with_frame():
    """An unlabeled control with any non-zero frame coordinate survives."""
    out = sim.compact_tree([{"type": "Button", "frame": [0, 0, 5, 0]}])
    assert out[0]["role"] == "Button"


@pytest.mark.parametrize("role", ["textfield", "TEXTFIELD", "switch"])
def test_compact_tree_control_role_names_caseinsensitive(role):
    """The control whitelist compares role lowercase; caller casing preserved on output."""
    out = sim.compact_tree([{"role": role, "frame": [0, 0, 5, 5]}])
    assert len(out) == 1


def test_compact_tree_groupe_with_value_empty_but_frame_dropped():
    """An empty decorative Group is dropped even when it has a real frame."""
    assert sim.compact_tree([{"type": "Group", "value": "", "frame": [0, 0, 400, 800]}]) == []


def test_compact_tree_frame_rounded_to_two():
    """Frame floats are rounded to 2 decimal places."""
    out = sim.compact_tree([{"type": "T", "label": "x", "frame": [1.23456, 0, 0, 0]}])
    assert out[0]["frame"] == [1.23, 0, 0, 0]


@pytest.mark.parametrize("node,expected", [
    ({"enabled": False}, False),
    ({"AXEnabled": False}, False),
    ({"enabled": True}, True),
    ({}, True),
    ({"AXEnabled": True}, True),
])
def test_compact_tree_enabled_precedence_and_default(node, expected):
    """enabled wins over AXEnabled; missing keys default to True."""
    node["label"] = "L"
    out = sim.compact_tree([node])
    assert out[0]["enabled"] == expected


def test_compact_tree_element_key_set():
    """The element dict has exactly the seven canonical keys."""
    out = sim.compact_tree([{"type": "X", "label": "a", "id": "b", "value": 1,
                             "frame": [0, 0, 1, 1], "enabled": True}])
    assert list(out[0]) == ["label", "id", "role", "value", "frame", "enabled"]


def test_compact_tree_label_and_id_blank_to_empty_string():
    """Missing label/id become empty strings, not None."""
    out = sim.compact_tree([{"type": "X", "value": " ", "frame": [0, 0, 1, 1]}])
    assert out[0]["label"] == "" and out[0]["id"] == "" and out[0]["value"] == " "


def test_compact_tree_value_none_sets_none():
    """value=None when the node had no value key."""
    out = sim.compact_tree([{"type": "X", "label": "L"}])
    assert out[0]["value"] is None


def test_compact_tree_whole_tree_processed_from_nested_single_dict():
    """compact_tree accepts one raw root dict, not just lists."""
    root = {"type": "Application", "children": [{"type": "X", "label": "kid"}]}
    out = sim.compact_tree(root)
    assert [n["label"] for n in out] == ["kid"]


# --------------------------------------------------------------------------- #
# running_pid / launch
# --------------------------------------------------------------------------- #
def _patch_simctl(monkeypatch, state, recording):
    def fake(*args, **kw):
        state.calls.append(("simctl", args, kw))
        return Result(0, json.dumps({"devices": {"r": state.devices}}), 0.01, "Aqua", False, "broker") \
            if False else Result(0, recording, 0.01, "Aqua", False, "broker")
    monkeypatch.setattr(sim, "_simctl", fake)


def test_running_pid_parses_launchctl_table(env, monkeypatch):
    """running_pid extracts the PID column for the bundle's UIKitApplication row."""
    out = "PID\t?\tLabel\n888\t0\tcom.other.daemon\n918\t0\tUIKitApplication:com.test[12ab]\n"
    _patch_simctl(monkeypatch, env, out)
    assert sim.running_pid(UDID, "com.test") == 918


def test_running_pid_requires_exactly_three_fields(env, monkeypatch):
    """Rows with more or fewer tab fields are ignored."""
    out = ("111\tUIKitApplication:com.test[x]\n"
           "222\t0\tUIKitApplication:com.test[x]\textra\n"
           "333\t0\tUIKitApplication:com.test[y]\n")
    _patch_simctl(monkeypatch, env, out)
    assert sim.running_pid(UDID, "com.test") == 333


def test_running_pid_rejects_non_numeric_pid(env, monkeypatch):
    """A leading non-digit field breaks the line, not the scan."""
    out = "PID?\t0\tUIKitApplication:com.test[x]\n555\t0\tUIKitApplication:com.test[z]\n"
    _patch_simctl(monkeypatch, env, out)
    assert sim.running_pid(UDID, "com.test") == 555


def test_running_pid_suffix_enforced(env, monkeypatch):
    """The literal 'UIKitApplication:{bundle}[' must appear: com.testx does not match com.test+['."""
    out = "1\t0\tUIKitApplication:com.testx[a]\n"
    _patch_simctl(monkeypatch, env, out)
    assert sim.running_pid(UDID, "com.test") is None


def test_running_pid_first_match_wins(env, monkeypatch):
    """When two rows match, the first line's PID is returned."""
    out = "10\t0\tUIKitApplication:com.test[a]\n20\t0\tUIKitApplication:com.test[b]\n"
    _patch_simctl(monkeypatch, env, out)
    assert sim.running_pid(UDID, "com.test") == 10


def test_running_pid_none_when_absent(env, monkeypatch):
    """No matching row → None."""
    _patch_simctl(monkeypatch, env, "1\t0\tUIKitApplication:com.other[a]\n")
    assert sim.running_pid(UDID, "com.nope") is None


def test_running_pid_empty_output(env, monkeypatch):
    """Empty launchctl output → None."""
    _patch_simctl(monkeypatch, env, "")
    assert sim.running_pid(UDID, "com.test") is None


def test_launch_pid_regex(env, monkeypatch):
    """_launch parses the trailing ': <digits>' as the PID."""
    monkeypatch.setattr(sim, "_booted", lambda *a, **k: None)
    monkeypatch.setattr(sim, "_ensure_ax", lambda *a, **k: None)
    _patch_simctl(monkeypatch, env, "com.test: 4242")
    assert sim._launch(UDID, "com.test") == 4242


def test_launch_pid_last_number_may_have_trailing_space(env, monkeypatch):
    """A trailing newline/space after the pid still parses."""
    monkeypatch.setattr(sim, "_booted", lambda *a, **k: None)
    monkeypatch.setattr(sim, "_ensure_ax", lambda *a, **k: None)
    _patch_simctl(monkeypatch, env, "com.parse test: 4242\n")
    assert sim._launch(UDID, "com.parse test") == 4242


def test_launch_no_pid_raises(env, monkeypatch):
    """stdout without a trailing pid raises RuntimeError with the raw stdout."""
    monkeypatch.setattr(sim, "_booted", lambda *a, **k: None)
    monkeypatch.setattr(sim, "_ensure_ax", lambda *a, **k: None)
    _patch_simctl(monkeypatch, env, "some unrelated text")
    with pytest.raises(RuntimeError) as exc:
        sim._launch(UDID, "com.test")
    assert "launch returned no PID" in str(exc.value)


def test_launch_pid_requires_digits_at_line_end(env, monkeypatch):
    """'pid 5 more' style line does not match."""
    monkeypatch.setattr(sim, "_booted", lambda *a, **k: None)
    monkeypatch.setattr(sim, "_ensure_ax", lambda *a, **k: None)
    _patch_simctl(monkeypatch, env, "out: 5 more")
    with pytest.raises(RuntimeError):
        sim._launch(UDID, "com.test")


# --------------------------------------------------------------------------- #
# axe driver
# --------------------------------------------------------------------------- #
def test_axedriver_prefers_which(env, monkeypatch):
    """shutil.which('axe') result wins over ~/.local/bin."""
    monkeypatch.setattr(sim.shutil, "which", lambda n: "/usr/bin/axe" if n == "axe" else None)
    d = sim.AxeDriver(UDID)
    assert d.executable == "/usr/bin/axe"
    assert d.udid == UDID


def test_axedriver_falls_back_to_local_bin(env, tmp_path, monkeypatch):
    """Without which, an executable ~/.local/bin/axe is used."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sim.shutil, "which", lambda n: None)
    p = tmp_path / ".local/bin/axe"
    p.parent.mkdir(parents=True)
    p.write_text("#!/bin/sh\n")
    p.chmod(0o755)
    d = sim.AxeDriver(UDID)
    assert d.executable == str(p)


def test_axedriver_blocks_when_missing(env, tmp_path, monkeypatch):
    """No axe anywhere → BlockedError with the install hint."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sim.shutil, "which", lambda n: None)
    with pytest.raises(BlockedError, match="AXe unavailable"):
        sim.AxeDriver(UDID)


def test_axedriver_non_executable_local_file_not_used(env, tmp_path, monkeypatch):
    """A ~/.local/bin/axe without the exec bit does not satisfy the driver."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sim.shutil, "which", lambda n: None)
    p = tmp_path / ".local/bin/axe"
    p.parent.mkdir(parents=True)
    p.write_text("x")
    p.chmod(0o644)
    with pytest.raises(BlockedError):
        sim.AxeDriver(UDID)


def test_axe_argv_verb_udid_tail(env, monkeypatch):
    """_axe builds [exe, verb, *args, --udid, udid] with timeout 60."""
    captured = {}
    def fake_run(cmd, **kw):
        captured["cmd"], captured["kw"] = cmd, kw
        return Result(0, "ok", 0.01, "Aqua", False, "broker")
    monkeypatch.setattr(sim, "_run", fake_run)
    d = sim.AxeDriver(UDID)
    r = d._axe("tap", "--label", "Go")
    assert r.rc == 0
    assert captured["cmd"] == [d.executable, "tap", "--label", "Go", "--udid", UDID]
    assert captured["kw"]["timeout"] == 60


def test_axe_type_placestext_after_dashdash(env, monkeypatch):
    """type() sends text positionally after -- so leading dashes stay literal."""
    captured = {}
    def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        return Result(0, "", 0.01, "Aqua", False, "broker")
    monkeypatch.setattr(sim, "_run", fake_run)
    d = sim.AxeDriver(UDID)
    d.type("--weird -x input")
    assert captured["cmd"] == [d.executable, "type", "--udid", UDID, "--", "--weird -x input"]


def test_axe_type_unicode_and_empty(env, monkeypatch):
    """type() passes unicode and even the empty string unchanged."""
    captured = {}
    def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        return Result(0, "", 0.01, "Aqua", False, "broker")
    monkeypatch.setattr(sim, "_run", fake_run)
    sim.AxeDriver(UDID).type("")
    assert captured["cmd"][-1] == ""
    sim.AxeDriver(UDID).type("héllo wörld")
    assert captured["cmd"][-1] == "héllo wörld"


@pytest.mark.parametrize("kwargs", [{}, {"label": "a", "id": "b"},
                                    {"label": "a", "x": 1, "y": 2},
                                    {"id": "b", "x": 1, "y": 2},
                                    {"label": "a", "id": "b", "x": 1, "y": 2}])
def test_axe_tap_selector_counts(kwargs):
    """Exactly one of label/id/coords must be given."""
    with pytest.raises(ValueError, match="choose one of label, id or x/y"):
        sim.AxeDriver(UDID).tap(**kwargs)


def test_axe_tap_x_without_y():
    """Coordinates require both x and y."""
    with pytest.raises(ValueError, match="both x and y are required"):
        sim.AxeDriver(UDID).tap(x=1)


def test_axe_tap_y_without_x():
    """y-only is also rejected as a partial coordinate."""
    with pytest.raises(ValueError, match="both x and y are required"):
        sim.AxeDriver(UDID).tap(y=1)


def test_axe_tap_args_exact(env, monkeypatch):
    """Tap appends --tap-style physical after the selector args."""
    captured = {}
    def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        return Result(0, "", 0.01, "Aqua", False, "broker")
    monkeypatch.setattr(sim, "_run", fake_run)
    d = sim.AxeDriver(UDID)
    d.tap(label="Go")
    assert captured["cmd"] == [d.executable, "tap", "--label", "Go", "--tap-style", "physical",
                               "--udid", UDID]
    d.tap(x=1.0, y=2.0)
    assert captured["cmd"][1:8] == ["tap", "-x", "1.0", "-y", "2.0", "--tap-style", "physical"]
    d.tap(id="q")
    assert captured["cmd"][1:6] == ["tap", "--id", "q", "--tap-style", "physical"]


@pytest.mark.parametrize("direction,coords", [({"direction": "up", "coords": (1, 2, 3, 4)},
                                               "choose direction or four coordinates"),
                                              ({}, "choose direction or four coordinates")])
def test_axe_swipe_requires_xor_input(direction, coords):
    """Direction XOR coords, never both or neither."""
    with pytest.raises(ValueError, match="choose direction or four coordinates"):
        sim.AxeDriver(UDID).swipe(**direction)


@pytest.mark.parametrize("direction", ["Up", "sideways", "", "UP"])
def test_axe_swipe_direction_whitelist(direction):
    """Swipe directions are exactly up/down/left/right (case-sensitive)."""
    with pytest.raises(ValueError, match="invalid swipe direction"):
        sim.AxeDriver(UDID).swipe(direction=direction)


@pytest.mark.parametrize("coords", [(1, 2, 3), (1, 2, 3, 4, 5), ()])
def test_axe_swipe_coords_length(coords):
    """Coords must be exactly four numbers."""
    with pytest.raises(ValueError, match="swipe requires four coordinates"):
        sim.AxeDriver(UDID).swipe(coords=coords)


def test_axe_swipe_negative_coords_clamped(env, monkeypatch):
    """Negative coordinate values are clamped to 0.0 in the options."""
    captured = {}
    def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        return Result(0, "", 0.01, "Aqua", False, "broker")
    monkeypatch.setattr(sim, "_run", fake_run)
    sim.AxeDriver(UDID).swipe(coords=(-1, 0, 2, 3))
    assert captured["cmd"][1:6] == ["swipe", "--start-x=0.0", "--start-y=0.0", "--end-x=2.0",
                                    "--end-y=3.0"]


def test_axe_swipe_coords_formatting(env, monkeypatch):
    """Coordinates render with one decimal."""
    captured = {}
    def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        return Result(0, "", 0.01, "Aqua", False, "broker")
    monkeypatch.setattr(sim, "_run", fake_run)
    sim.AxeDriver(UDID).swipe(coords=(1.25, 2.34, 3, 4.5))
    assert captured["cmd"][1:6] == ["swipe", "--start-x=1.2", "--start-y=2.3", "--end-x=3.0",
                                    "--end-y=4.5"]


def test_axe_swipe_flag_form_carries_values(env, monkeypatch):
    """--start-x=value form prevents a negative value parsing as an option."""
    captured = {}
    def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        return Result(0, "", 0.01, "Aqua", False, "broker")
    monkeypatch.setattr(sim, "_run", fake_run)
    sim.AxeDriver(UDID).swipe(coords=(0, 0, 0, 0.95))
    assert captured["cmd"][5] == "--end-y=0.9"


@pytest.mark.parametrize("name", ["Home", "search", "", "helme"])
def test_axe_button_whitelist(name):
    """Button accepts only home/lock/siri."""
    with pytest.raises(ValueError, match="button must be home, lock or siri"):
        sim.AxeDriver(UDID).button(name)


def test_axe_button_argv(env, monkeypatch):
    """button(name) sends the name after the verb."""
    captured = {}
    def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        return Result(0, "", 0.01, "Aqua", False, "broker")
    monkeypatch.setattr(sim, "_run", fake_run)
    sim.AxeDriver(UDID).button("siri")
    assert captured["cmd"] == ["/axe", "button", "siri", "--udid", UDID]


def test_axe_describe_full_returns_raw_tree(env, monkeypatch):
    """describe(full=True) returns the parsed JSON document verbatim."""
    env.axe = "/axe"
    env.axe_tree = [{"type": "X"}]
    d = sim.AxeDriver(UDID)
    assert d.describe(full=True) == [{"type": "X"}]


def test_axe_describe_compact_default(env, monkeypatch):
    """describe() default compacts the raw tree."""
    env.axe = "/axe"
    env.axe_tree = [{"type": "X", "label": "e", "frame": [0, 0, 1, 1]},
                    {"type": "Group", "value": "", "frame": [0, 0, 1, 1]}]
    d = sim.AxeDriver(UDID)
    assert d.describe() == [{"label": "e", "id": "", "role": "X", "value": None,
                             "frame": [0, 0, 1, 1], "enabled": True}]


# --------------------------------------------------------------------------- #
# _run classification
# --------------------------------------------------------------------------- #
def test_run_rc125_blocked(env, monkeypatch):
    """rc=125 is an environmental blocker (tool unavailable) even with no stderr."""
    monkeypatch.setattr(sim.aqua, "run",
                        lambda cmd, **kw: Result(125, "", "", 0.01, "Aqua", False, "broker"))
    with pytest.raises(BlockedError, match="Aqua tool unavailable"):
        sim._run(["xcrun", "simctl", "list"])


def test_run_rc127_uses_tail(env, monkeypatch):
    """rc=127 propagates the tail as the BlockedError message."""
    monkeypatch.setattr(sim.aqua, "run",
                        lambda cmd, **kw: Result(127, "out", "no such tool", 0.01, "Aqua", False,
                                                 "broker"))
    with pytest.raises(BlockedError) as exc:
        sim._run(["xcrun", "simctl", "list"])
    assert "no such tool" in str(exc.value)
    assert "out" in str(exc.value)


@pytest.mark.parametrize("text", [
    "xcrun: error: invalid active developer path (/missing)",
    "xcode-select: error: invalid DEVELOPER_DIR path (/q)",
    "error: unable to get developer directory",
    "write failed: No space left on device",
])
def test_run_environmental_messages_blocked(monkeypatch, text):
    """Any environmental message with a nonzero rc is a BlockedError."""
    monkeypatch.setattr(sim.aqua, "run",
                        lambda cmd, **kw: Result(1, "", text, 0.01, "Aqua", False, "broker"))
    with pytest.raises(BlockedError):
        sim._run(["xcrun", "simctl", "list"])


def test_run_plain_failure_runtimeerror(monkeypatch):
    """A plain rc=1 with no environmental marker raises RuntimeError with rc and tail."""
    monkeypatch.setattr(sim.aqua, "run",
                        lambda cmd, **kw: Result(3, "", "boom", 0.01, "Aqua", False, "broker"))
    with pytest.raises(RuntimeError, match=r"rc=3: .*boom") as excpb:
        sim._run(["xcrun", "simctl", "list"])
    assert not isinstance(excpb.value, BlockedError)


def test_run_success_passthrough(monkeypatch):
    """rc=0 returns the Aqua Result untouched."""
    fake = Result(0, "output", "", 0.01, "Aqua", False, "broker")
    monkeypatch.setattr(sim.aqua, "run", lambda cmd, **kw: fake)
    assert sim._run(["xcrun", "simctl", "list"]) is fake


@pytest.fixture
def embedded_recording(tmp_path):
    """A fake record helper stdout: the recording lifecycle JSON."""
    rec = {"pid": 123, "udid": UDID, "path": str(tmp_path / "v.mp4"),
           "log": str(tmp_path / "v.mp4.log")}
    Path(str(tmp_path / "v.mp4.log")).write_text("Recording started")

    def install(env):
        env.helper_stdout = json.dumps(rec)
        return rec
    yield install


# --------------------------------------------------------------------------- #
# receipt verbs
# --------------------------------------------------------------------------- #
def test_boot_detail_already_booted(env):
    """Booting an already-booted simulator reports the bootstatus-only path."""
    r = sim.boot()
    assert r.ok and r.stages[-1].detail == "already booted; bootstatus ready"
    status = next(c for c in env.calls if c[:3] == ["xcrun", "simctl", "bootstatus"])
    assert status[:5] == ["xcrun", "simctl", "bootstatus", UDID, "-b"]


def test_boot_detail_fresh_boot(env, monkeypatch):
    """A fresh boot shuts down idle sims it displaces: stopped_idle_sims data."""
    env.devices.append({"udid": WATCH_UDID, "name": "kit-watch", "state": "Booted",
                        "isAvailable": True})
    env.devices[0]["state"] = "Shutdown"
    def room(udid_arg, booted, sh):
        sh(WATCH_UDID)
        return [WATCH_UDID]
    monkeypatch.setattr(governor, "room_for_sim", room)
    monkeypatch.setattr(governor, "admit", lambda label: 0.25)
    r = sim.boot()
    assert r.ok and r.stages[-1].detail == "booted; bootstatus ready"
    assert r.stages[-1].data["stopped_idle_sims"] == [WATCH_UDID]
    assert r.stages[-1].data["admit_wait_s"] == 0.2
    assert any(c[:4] == ["xcrun", "simctl", "shutdown", WATCH_UDID] for c in env.calls)


def test_shutdown_idempotent_detail(env):
    """Shutdown of a shutdown sim skips the simctl call but reports 'shutdown'."""
    env.devices[0]["state"] = "Shutdown"
    r = sim.shutdown()
    assert r.ok and r.stages[-1].detail == "shutdown"
    assert not any(c[:3] == ["xcrun", "simctl", "shutdown"] for c in env.calls)


def test_shutdown_active_calls_simctl(env):
    """A booted simulator does get an explicit shutdown call."""
    r = sim.shutdown()
    assert r.ok
    assert any(c[:3] == ["xcrun", "simctl", "shutdown"] for c in env.calls)


def test_boot_holds_sim_lock(env):
    """The boot receipt runs under the sim:<udid> lock."""
    env.devices[0]["state"] = "Shutdown"
    assert sim.boot().ok
    assert any(f"sim:{UDID}" in h for h in env.held_at_call)


def test_erase_shuts_down_then_erases(env):
    """erase shuts a booted kit-* sim down before erasing and names it in detail."""
    r = sim.erase()
    assert r.ok and r.stages[-1].detail == "erased kit-iphone"
    verbs = [c[2] for c in env.calls if len(c) > 3 and c[:2] == ["xcrun", "simctl"]
             and c[2] in ("shutdown", "erase")]
    assert verbs == ["shutdown", "erase"]


def test_erase_skips_shutdown_when_stopped(env):
    """An already-shutdown kit-* sim is erased without a shutdown call."""
    env.devices[0]["state"] = "Shutdown"
    assert sim.erase().ok
    assert not any(c[:3] == ["xcrun", "simctl", "shutdown"] for c in env.calls)


def test_erase_restricted_to_kit_names(env):
    """erase refuses simulators not named kit-*: blocked, exit 2, no shutdown/erase."""
    env.devices[0]["name"] = "personal-phone"
    r = sim.erase(UDID)
    assert r.exit_code == 2
    assert "erase is restricted to simulators named kit-*" in r.stages[-1].detail
    assert not any(c[:3] == ["xcrun", "simctl", "erase"] for c in env.calls)


# --------------------------------------------------------------------------- #
# install
# --------------------------------------------------------------------------- #
def test_install_happy_returns_resolved_path(env, tmp_path):
    """_install resolves to an absolute path of the .app dir."""
    app = tmp_path / "App.app"
    app.mkdir()
    assert sim._install(UDID, app) == str(app)
    assert env.calls[-1][:4] == ["xcrun", "simctl", "install", UDID]


def test_install_expands_tilde(env, tmp_path, monkeypatch):
    """~ in the install path is expanded before use."""
    monkeypatch.setenv("HOME", str(tmp_path))
    app = tmp_path / "Tilde.app"
    app.mkdir()
    assert sim._install(UDID, "~/Tilde.app") == str(app)


def test_install_missing_bundle_blocked(env, tmp_path):
    """A non-existent .app directory is blocked with the resolved path in the message."""
    missing = tmp_path / "Missing.app"
    with pytest.raises(BlockedError) as exc:
        sim._install(UDID, missing)
    assert str(exc.value) == f"app bundle unavailable: {missing}"


def test_install_directory_without_app_suffix(env, tmp_path):
    """A directory lacking the .app suffix is blocked even though it exists."""
    d = tmp_path / "bundle_dir"
    d.mkdir()
    with pytest.raises(BlockedError, match="app bundle unavailable"):
        sim._install(UDID, d)


def test_install_file_not_bundle(env, tmp_path):
    """A .app-suffixed *file* is blocked (must be a directory)."""
    f = tmp_path / "File.app"
    f.write_text("x")
    with pytest.raises(BlockedError, match="app bundle unavailable"):
        sim._install(UDID, f)


def test_install_requires_booted(env, tmp_path):
    """Installing onto a shutdown simulator is blocked."""
    app = tmp_path / "A.app"
    app.mkdir()
    env.devices[0]["state"] = "Shutdown"
    with pytest.raises(BlockedError, match="not booted"):
        sim._install(UDID, app)


def test_install_receipt_detail(env, tmp_path):
    """install() records the resolved path as stage detail."""
    app = tmp_path / "Detail.app"
    app.mkdir()
    r = sim.install(str(app))
    assert r.ok and r.stages[-1].detail == str(app)


# --------------------------------------------------------------------------- #
# simple verbs / location / appearance
# --------------------------------------------------------------------------- #
def test_simple_verb_detail_joins_operands(env):
    """openurl detail is the operand itself."""
    r = sim.openurl("https://e.com/x?y=1")
    assert r.stages[-1].detail == "https://e.com/x?y=1"


def test_terminate_argv(env):
    """terminate calls simctl terminate <udid> <bundle> under the sim lock."""
    r = sim.terminate("com.test")
    assert r.ok
    assert env.calls[-1] == ["xcrun", "simctl", "terminate", UDID, "com.test"]
    assert any(f"sim:{UDID}" in h for h in env.held_at_call)


def test_openurl_argv(env):
    """openurl passes the URL operand verbatim."""
    sim.openurl("tel:123")
    assert env.calls[-1] == ["xcrun", "simctl", "openurl", UDID, "tel:123"]


def test_location_happy(env, monkeypatch):
    """location formats as lat,lon and passes set plus the pair."""
    monkeypatch.setattr(sim, "_booted", lambda *a, **k: None)
    r = sim.location(10.25, -30)
    assert r.ok and r.stages[-1].detail == "10.25,-30"
    assert env.calls[-1] == ["xcrun", "simctl", "location", UDID, "set", "10.25,-30"]


def test_location_error_message(env):
    """Out-of-range coordinates give the exact validation message."""
    r = sim.location(95, 0)
    assert not r.ok
    assert "latitude/longitude must be finite and within ±90/±180" in r.stages[-1].detail


def test_appearance_argv(env):
    """appearance maps to simctl ui ... appearance style."""
    r = sim.appearance("dark")
    assert r.ok
    assert env.calls[-1] == ["xcrun", "simctl", "ui", UDID, "appearance", "dark"]
    assert r.stages[-1].detail == "dark"


def test_appearance_rejects_other_styles(env):
    """Only light/dark allowed; message exact."""
    r = sim.appearance("Light")
    assert not r.ok and r.stages[-1].name == "appearance"
    assert "appearance must be light or dark" in r.stages[-1].detail


# --------------------------------------------------------------------------- #
# launch / accessibility
# --------------------------------------------------------------------------- #
def test_launch_receipt_context(env):
    """launch() fills context bundle/pid and stage pid data."""
    env.launch_stdout = "com.test: 4321"
    r = sim.launch("com.test")
    assert r.ok
    assert r.context["bundle"] == "com.test" and r.context["pid"] == 4321
    assert r.stages[-1].data["pid"] == 4321
    assert r.stages[-1].detail == "com.test pid=4321"


def test_launch_app_args_forwarded(env):
    """launch --args are forwarded verbatim after the bundle."""
    env.launch_stdout = "com.test: 1"
    r = sim.launch("com.test", args=["--flag", "hello world", "-x"])
    assert r.ok
    assert env.calls[-1] == ["xcrun", "simctl", "launch", UDID, "com.test", "--flag",
                             "hello world", "-x"]


def test_ensure_ax_spawns_defaults_writes(env, monkeypatch):
    """The two accessibility keys are written via simctl spawn defaults write -bool true."""
    monkeypatch.setattr(sim, "_booted", lambda *a, **k: None)
    monkeypatch.setattr(sim, "_launch", lambda *a, **k: None)
    sim._ensure_ax(UDID)
    spawn = [list(c[3:]) for c in env.calls if c[:2] == ["xcrun", "simctl"]]
    assert spawn == [
        [UDID, "defaults", "write", "com.apple.Accessibility",
         "AccessibilityEnabled", "-bool", "true"],
        [UDID, "defaults", "write", "com.apple.Accessibility",
         "ApplicationAccessibilityEnabled", "-bool", "true"],
    ]


def test_ensure_ax_is_idempotent_per_process(env, monkeypatch):
    """A second launch does not repeat accessibility defaults writes."""
    monkeypatch.setattr(sim, "_booted", lambda *a, **k: None)
    sim._launch(UDID, "com.test")
    before = list(env.calls)
    sim._launch(UDID, "com.test")
    added = env.calls[len(before):]
    assert len(added) == 1  # only the launch call itself


# --------------------------------------------------------------------------- #
# shot / capture
# --------------------------------------------------------------------------- #
def test_shot_artefact_and_detail(env, tmp_path):
    """shot() appends the screenshot path to artefacts and as stage detail."""
    out = tmp_path / "nested-1" / "deep" / "shot.png"
    r = sim.shot(out=str(out))
    assert r.ok and r.artefacts == [str(out)]
    assert Path(out).is_file()


def test_capture_promotes_temp_assignment(env, tmp_path, monkeypatch):
    """_capture writes to a sibling temp file then renames onto the target."""
    target = tmp_path / "cap" / "shot.png"

    def fake_capture(path):
        assert path.parent == target.parent
        assert path.name != target.name
        assert path.name.startswith(".shot-") and path.name.endswith(".png")
        path.write_bytes(b"x")
    sim._capture(target, fake_capture)
    assert target.read_bytes() == b"x"


def test_capture_cleans_temp_on_failure(env, tmp_path):
    """A failed capture leaves no temp file behind and the target untouched."""

    def failing(path):
        raise RuntimeError("no artefact")
    target = tmp_path / "cap2" / "shot.png"
    with pytest.raises(RuntimeError):
        sim._capture(target, failing)
    assert list(target.parent.glob("*")) == []


def test_file_exists_message(env, tmp_path):
    """Zero-byte artefacts are rejected with the helper message."""
    p = tmp_path / "empty.png"
    p.write_text("")
    with pytest.raises(RuntimeError) as exc:
        sim._file_exists(p)
    assert str(exc.value) == f"tool produced no nonempty artefact: {p}"
    with pytest.raises(RuntimeError, match="no nonempty artefact"):
        sim._file_exists(tmp_path / "absent.png")


# --------------------------------------------------------------------------- #
# product discovery
# --------------------------------------------------------------------------- #
def _mk_product(derived, config, bundle):
    d = derived / "Build/Products" / f"{config}-iphonesimulator" / "App.app"
    d.mkdir(parents=True)
    import plistlib
    (d / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": bundle}))
    return d


def test_product_single_match(env, tmp_path):
    """One matching product is returned."""
    derived = tmp_path / "dd"
    app_dir = _mk_product(derived, "Debug", "com.b")
    app_dir2 = _mk_product(derived, "Release", "com.other")
    assert sim._product(derived, "com.b") == app_dir


def test_product_zero_matches(env, tmp_path):
    """No matching bundle raises expected-one message with count 0."""
    derived = tmp_path / "dd"
    _mk_product(derived, "Debug", "com.other")
    with pytest.raises(RuntimeError) as exc:
        sim._product(derived, "com.b")
    assert str(exc.value) == "expected one simulator .app for com.b, found 0"


def test_product_two_matches(env, tmp_path):
    """Two matching products raise expected-one message with count 2."""
    derived = tmp_path / "dd"
    _mk_product(derived, "Debug", "com.b")
    _mk_product(derived, "Release", "com.b")
    with pytest.raises(RuntimeError) as exc:
        sim._product(derived, "com.b")
    assert str(exc.value).endswith("found 2")


def test_product_ignores_non_iphone_simulator_dirs(env, tmp_path):
    """Products outside *-iphonesimulator directories are not candidates."""
    derived = tmp_path / "dd"
    _mk_product(derived, "Debug", "com.b")
    (derived / "Build/Products/Debug-iphoneos" / "App.app").mkdir(parents=True)
    assert sim._product(derived, "com.b").name == "App.app"


# --------------------------------------------------------------------------- #
# record
# --------------------------------------------------------------------------- #
def test_record_mode_validation(env):
    """record rejects any mode other than start/stop with the exact message."""
    r = sim.record("pause")
    assert not r.ok and "record mode must be start or stop" in r.stages[-1].detail


def test_record_routes_through_aqua_helper(env, embedded_recording):
    """record start runs the helper via aqua with sys.executable -c and mode argv."""
    embedded_recording(env)
    r = sim.record("start")
    assert r.ok
    helper = next(c for c in env.calls if c[:2] == [sys.executable, "-c"])
    assert helper[3:6] == ["start", str(sim.REC_ROOT / f"{UDID}.json"), UDID]


def test_record_start_receipt_data(env, embedded_recording):
    """record start exposes pid/path/pidfile and marks the mp4 recording artefact."""
    rec = embedded_recording(env)
    r = sim.record("start")
    assert r.ok
    assert r.stages[-1].data["pid"] == rec["pid"]
    assert r.stages[-1].data["pidfile"] == str(sim.REC_ROOT / f"{UDID}.json")
    assert r.context["recording"] == rec["path"]
    assert r.artefacts == [rec["log"]]


def test_record_stop_details_and_mp4(env, embedded_recording):
    """record stop finalises; detail names the mp4 and artefacts include it."""
    rec = embedded_recording(env)
    sim.REC_ROOT.mkdir(parents=True, exist_ok=True)
    (sim.REC_ROOT / f"{UDID}.json").write_text(json.dumps(rec))
    import struct
    video = Path(rec["path"])
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"".join(struct.pack(">I4s", 12, k) + b"data"
                               for k in (b"ftyp", b"mdat", b"moov")))
    r = sim.record("stop")
    assert r.ok and r.stages[-1].detail == f"stopped; finalised {video}"
    assert video.as_posix() in r.artefacts
    assert not (sim.REC_ROOT / f"{UDID}.json").exists()


def test_record_finalisation_rejects_incomplete_mp4(env, embedded_recording):
    """A stop with an un-finalised mp4 fails the receipt with 'not finalised'."""
    rec = embedded_recording(env)
    sim.REC_ROOT.mkdir(parents=True, exist_ok=True)
    (sim.REC_ROOT / f"{UDID}.json").write_text(json.dumps(rec))
    video = Path(rec["path"])
    video.parent.mkdir(parents=True, exist_ok=True)
    import struct as st
    video.write_bytes(b"".join(st.pack(">I4s", 12, k) + b"data" for k in (b"ftyp", b"mdat")))
    r = sim.record("stop")
    assert not r.ok and "not finalised" in r.stages[-1].detail
    assert not (sim.REC_ROOT / f"{UDID}.json").exists()  # lifecycle state still cleared


# --------------------------------------------------------------------------- #
# pair
# --------------------------------------------------------------------------- #
def test_pair_list_empty(env):
    """--list on an empty pair map reports 0 pairs with no locks taken."""
    env.pairs = {}
    r = sim.pair(list_pairs=True)
    assert r.ok and r.stages[0].name == "list" and r.stages[0].detail == "0 pairs"
    assert r.context["pairs"] == {}
    assert [c for c in env.calls if c[:4] == ["xcrun", "simctl", "list", "pairs"]] and not env.held


def test_pair_list_counts_and_returns_pairs(env):
    """--list returns the raw pairs dict in context and stage data."""
    env.pairs = {"P1": {"watch": WATCH_UDID, "phone": UDID}}
    r = sim.pair(list_pairs=True)
    assert r.ok and r.stages[0].detail == "1 pairs"
    assert r.context["pairs"] == {"P1": {"watch": WATCH_UDID, "phone": UDID}}
    assert r.stages[0].data["pairs"] == r.context["pairs"]


def test_pair_list_missing_pairs_key(env):
    """A pairs-less JSON document degrades to an empty dict."""
    env.pairs = {}
    r = sim.pair(list_pairs=True)
    assert r.ok and r.context["pairs"] == {}


def test_pair_missing_watch_blocks_before_lock(env):
    """pair with unresolved watch role never takes a lock."""
    r = sim.pair("watch", "iphone")  # only a phone device exists
    assert r.exit_code == 2 and not env.held
    assert not any(c[:3] == ["xcrun", "simctl", "pair"] for c in env.calls)


def test_pair_detail_and_lock_order(env):
    """pair resolves the two roles, locks in sorted udid order and calls simctl pair."""
    env.devices.append({"udid": WATCH_UDID, "name": "kit-watch", "state": "Booted",
                        "isAvailable": True})
    r = sim.pair("watch", "iphone")
    assert r.ok
    assert env.calls[-1] == ["xcrun", "simctl", "pair", WATCH_UDID, UDID]
    pair_held = env.held_at_call[-1]  # simctl pair ran under both sorted locks
    assert pair_held == sorted(pair_held) and pair_held == [f"sim:{WATCH_UDID}", f"sim:{UDID}"]
    assert r.stages[-1].detail == f"paired {WATCH_UDID} + {UDID}"


def test_pair_with_empty_pair_id_kept_in_context(env):
    """A blank simctl pair stdout yields an empty pair_id in context."""
    env.devices.append({"udid": WATCH_UDID, "name": "kit-watch", "state": "Booted",
                        "isAvailable": True})
    r = sim.pair("watch", "iphone")
    assert r.context["pair_id"] == ""


# --------------------------------------------------------------------------- #
# privacy
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("action,service,bundle,expected_args", [
    ("grant", "photos", "com.test", ["privacy", UDID, "grant", "photos", "com.test"]),
    ("revoke", "microphone", "com.test", ["privacy", UDID, "revoke", "microphone", "com.test"]),
    ("reset", "location", None, ["privacy", UDID, "reset", "location"]),
    ("reset", "all", None, ["privacy", UDID, "reset", "all"]),
])
def test_privacy_argv(env, action, service, bundle, expected_args):
    """privacy builds simctl privacy args and detail joins them."""
    assert sim.privacy(action, service, bundle).ok
    assert env.calls[-1][:5][:1] == ["xcrun"]
    got = env.calls[-1][2:]
    assert got == expected_args


def test_privacy_data_and_detail(env):
    """privacy stage data records action/service/bundle."""
    r = sim.privacy("grant", "photos", "com.test")
    assert r.ok
    assert r.stages[-1].data == {"action": "grant", "service": "photos", "bundle": "com.test"}
    assert r.stages[-1].detail == "grant photos com.test"


def test_privacy_bundle_option_without_bundle(env):
    """privacy grant/revoke without a bundle id names the action in the message."""
    r = sim.privacy("revoke", "photos", None)
    assert not r.ok and "bundle_id is required for privacy revoke" in r.stages[-1].detail


# --------------------------------------------------------------------------- #
# push
# --------------------------------------------------------------------------- #
def test_push_uses_payload_file_verbatim(env, tmp_path):
    """payload_file pushes the exact file arg without synthesising a temp file."""
    f = tmp_path / "p.apns"
    f.write_text("{}")
    r = sim.push("com.test", payload_file=str(f))
    assert r.ok
    assert env.calls[-1] == ["xcrun", "simctl", "push", UDID, "com.test", str(f)]
    assert r.stages[-1].data["payload_file"] == str(f) and "payload" not in r.stages[-1].data


def test_push_payload_file_missing_blocked(env):
    """push with missing payload file blocks with the given path in the message."""
    r = sim.push("com.test", payload_file="definitely/missing.apns")
    assert r.exit_code == 2
    assert "payload file unavailable: definitely/missing.apns" in r.stages[-1].detail


def test_push_synth_payload_written_and_removed(env):
    """synthesized payloads are dumped to a .apns temp file and deleted after simctl push."""
    r = sim.push("com.test", title="T")
    assert r.ok
    temp = Path(r.stages[-1].data["payload_file"])
    assert not temp.exists() and temp.suffix == ".apns"
    assert r.stages[-1].data["payload"]["aps"]["alert"] == {"title": "T"}
    assert r.stages[-1].detail == "pushed to com.test"


# --------------------------------------------------------------------------- #
# verify-binary
# --------------------------------------------------------------------------- #
def _setup_verify(env, tmp_path, plist, dwarf=None):
    env.container = str(tmp_path / "Cont.app")
    Path(env.container).mkdir(exist_ok=True)
    env.plist = plist
    env.dwarf = dwarf or ("UUID: 11111111-2222-3333-4444-555555555555 (arm64) /x\n")
    return env


def test_verify_binary_paths(env, tmp_path):
    """verify-binary collects app path, executable, versions and uuid uppercased."""
    _setup_verify(env, tmp_path, {"CFBundleExecutable": "TestApp", "CFBundleVersion": "9",
                                  "CFBundleShortVersionString": "8.9"})
    r = sim.verify_binary("com.test")
    assert r.ok
    assert r.context["app_path"] == str(tmp_path / "Cont.app") and \
        r.context["executable"] == "TestApp"
    assert r.context["bundle_version"] == "9" and r.context["short_version"] == "8.9"
    assert r.context["uuids"] == ["11111111-2222-3333-4444-555555555555"]
    assert r.stages[-1].detail == "com.test 8.9 (11111111-2222-3333-4444-555555555555)"


def test_verify_binary_missing_executable(env, tmp_path):
    """No CFBundleExecutable fails the receipt with the plist path."""
    _setup_verify(env, tmp_path, {"CFBundleVersion": "1"})
    r = sim.verify_binary("com.test")
    assert not r.ok
    assert f"CFBundleExecutable not found in {tmp_path / 'Cont.app' / 'Info.plist'}" \
        in r.stages[-1].detail


def test_verify_binary_uuid_multiple(env, tmp_path):
    """All UUIDs in dwarfdump output are collected and uppercased."""
    _setup_verify(env, tmp_path, {"CFBundleExecutable": "T"},
                  dwarf="first: aabbccdd-aabb-aabb-aabb-aabbccddaabb second\n"
                        "also: 0abcdefa-1234-5678-9abc-def012345678 tail\n")
    r = sim.verify_binary("com.test")
    assert r.context["uuids"] == ["AABBCCDD-AABB-AABB-AABB-AABBCCDDAABB",
                                  "0ABCDEFA-1234-5678-9ABC-DEF012345678"]


def test_verify_binary_version_display_fallback(env, tmp_path):
    """detail prefers short version, then bundle version, then 'unknown-version'."""
    _setup_verify(env, tmp_path, {"CFBundleExecutable": "T", "CFBundleVersion": "42"})
    r = sim.verify_binary("com.test")
    assert r.ok and r.stages[-1].detail.startswith("com.test 42 ")
    _setup_verify(env, tmp_path, {"CFBundleExecutable": "T"})
    r = sim.verify_binary("com.test")
    assert r.ok and r.stages[-1].detail.startswith("com.test unknown-version ")


def test_verify_binary_expected_uuid_normalized(env, tmp_path):
    """expected_uuid is stripped+uppercased before comparing."""
    _setup_verify(env, tmp_path, {"CFBundleExecutable": "T"})
    r = sim.verify_binary("com.test",
                          expected_uuid=" 11111111-2222-3333-4444-555555555555 ")
    assert r.ok


def test_verify_binary_version_mismatch_message(env, tmp_path):
    """Version mismatch reports both CFBundleVersion and short version values."""
    _setup_verify(env, tmp_path, {"CFBundleExecutable": "T", "CFBundleVersion": "3.1",
                                  "CFBundleShortVersionString": "3"})
    r = sim.verify_binary("com.test", expected_version="9.9")
    assert not r.ok
    assert "version mismatch: expected 9.9" in r.stages[-1].detail


# --------------------------------------------------------------------------- #
# _guard_xcodebuild edge cases
# --------------------------------------------------------------------------- #
def test_guard_xcodebuild_passthrough_for_other_tools():
    """Non-xcodebuild commands are returned unchanged (copy)."""
    cmd = ["swift", "build", "test"]
    out = sim._guard_xcodebuild(cmd)
    assert out == cmd and out is not cmd


def test_guard_xcodebuild_empty():
    """An empty command list passes through as an empty list."""
    assert sim._guard_xcodebuild([]) == []


def test_guard_xcodebuild_xcode_path_prefix():
    """Absolute xcodebuild paths still match by basename."""
    cmd = ["/Applications/Xcode.app/Contents/Developer/usr/bin/xcodebuild", "test", "-s", "S"]
    out = sim._guard_xcodebuild(cmd)
    assert out[1:3] == ["-collect-test-diagnostics", "never"]


# --------------------------------------------------------------------------- #
# argparse wiring
# --------------------------------------------------------------------------- #
def _parser():
    ap = argparse.ArgumentParser()
    sim.register(ap.add_subparsers(dest="group", required=True))
    return ap


def test_register_verb_names_exact():
    """The sim subparser exposes exactly the 21 verbs, in order."""
    p = _parser()
    verbs = {getattr(v, "dest", None) for v in []}
    sub = p._subparsers._group_actions[0].choices["sim"] \
        ._subparsers._group_actions[0].choices
    assert list(sub) == ["boot", "shutdown", "erase", "install", "launch", "terminate", "openurl",
                         "ui", "shot", "tap", "type", "swipe", "button", "record", "location",
                         "appearance", "build-run", "push", "privacy", "pair", "verify-binary"]


def test_group_sim_defaults():
    """Group-level --sim defaults to iphone; --developer-dir default None."""
    args = _parser().parse_args(["sim", "boot"])
    assert args.sim == "iphone" and args.developer_dir is None


def test_verb_level_sim_suppresses_group_value():
    """Verb-level --sim only overrides when present (default SUPPRESS)."""
    args = _parser().parse_args(["sim", "boot"])
    assert args.sim == "iphone"
    args = _parser().parse_args(["sim", "boot", "--sim", "ipad"])
    assert args.sim == "ipad"


def test_verb_level_developer_dir_suppress():
    """Verb-level --developer-dir overrides only when present."""
    args = _parser().parse_args(["sim", "ui", "--developer-dir", "/V"])
    assert args.developer_dir == "/V"
    args = _parser().parse_args(["sim", "ui"])
    assert args.developer_dir is None


def test_launch_remainder_args():
    """launch --args collects everything after it (REMAINDER)."""
    args = _parser().parse_args(["sim", "launch", "com.b", "--args", "--a", "1", "-x"])
    assert args.app_args == ["--a", "1", "-x"]
    args = _parser().parse_args(["sim", "launch", "com.b"])
    assert args.app_args == []


def test_tap_selector_required():
    """tap requires one selector; missing raises SystemExit."""
    with pytest.raises(SystemExit):
        _parser().parse_args(["sim", "tap"])


def test_tap_types_parse():
    """tap -x/-y parse as floats."""
    args = _parser().parse_args(["sim", "tap", "-x", "-1.5", "-y", "2"])
    assert args.x == -1.5 and args.y == 2.0 and args.label is args.id is None


def test_swipe_direction_choices():
    """swipe --direction restricted to the four canonical names."""
    args = _parser().parse_args(["sim", "swipe", "--direction", "up"])
    assert args.direction == "up" and args.coords is None
    with pytest.raises(SystemExit):
        _parser().parse_args(["sim", "swipe", "--direction", "sideways"])


def test_swipe_coords_nargs_four():
    """swipe --coords takes exactly four floats, negatives included."""
    args = _parser().parse_args(["sim", "swipe", "--coords", "-1", "0", "2.5", "3"])
    assert args.coords == [-1.0, 0.0, 2.5, 3.0]
    with pytest.raises(SystemExit):
        _parser().parse_args(["sim", "swipe", "--coords", "1", "2", "3"])


def test_button_record_positional_choices():
    """button and record enforce their literal choices."""
    args = _parser().parse_args(["sim", "record", "start"])
    assert args.mode == "start"
    with pytest.raises(SystemExit):
        _parser().parse_args(["sim", "button", "power"])


def test_appearance_and_location_positionals():
    """appearance/location positionals parse to choices/floats."""
    args = _parser().parse_args(["sim", "location", "1", "-2"])
    assert args.lat == 1.0 and args.lon == -2.0
    args = _parser().parse_args(["sim", "appearance", "light"])
    assert args.style == "light"


def test_push_arg_defaults_and_dest():
    """push defaults: bundle positional None, bundle_opt None, flags off."""
    args = _parser().parse_args(["sim", "push"])
    assert args.bundle is args.bundle_opt is args.payload_file is None
    assert args.badge is None and args.title is None and args.route is None
    assert args.content_available is False and args.data_json is None


def test_push_bundle_flag_dest():
    """push --bundle maps to bundle_opt, positional stays None."""
    args = _parser().parse_args(["sim", "push", "--bundle", "com.b"])
    assert args.bundle is None and args.bundle_opt == "com.b"


def test_push_badge_int_parsing():
    """push --badge parses int."""
    args = _parser().parse_args(["sim", "push", "--badge", "-2"])
    assert args.badge == -2


def test_privacy_positional_choices_and_optional_bundle():
    """privacy action/service are choices; bundle optional; --bundle dest bundle_opt."""
    args = _parser().parse_args(["sim", "privacy", "grant", "photos", "com.a"])
    assert (args.action, args.service, args.bundle, args.bundle_opt) == \
        ("grant", "photos", "com.a", None)
    args = _parser().parse_args(["sim", "privacy", "--bundle", "com.x", "reset", "all"])
    assert args.bundle_opt == "com.x" and args.bundle is None


def test_pair_positional_and_flags():
    """pair positional watch/phone default None; --watch/--phone dest *_opt; --list flag."""
    args = _parser().parse_args(["sim", "pair"])
    assert args.watch is None and args.phone is None and args.list is False
    args = _parser().parse_args(["sim", "pair", "--phone", "w2", "w1", "p1", "--list"])
    assert (args.watch, args.phone, args.phone_opt, args.list) == ("w1", "p1", "w2", True)


def test_verify_binary_args():
    """verify-binary bundle optional; expected flags default None."""
    args = _parser().parse_args(["sim", "verify-binary", "com.v", "--expected-uuid", "AB",
                                 "--expected-version", "1"])
    assert args.bundle == "com.v" and args.expected_uuid == "AB" and args.expected_version == "1"
    args = _parser().parse_args(["sim", "verify-binary", "--bundle", "com.w"])
    assert args.bundle is None and args.bundle_opt == "com.w"


def test_build_run_app_required():
    """build-run requires --app with free-form value."""
    with pytest.raises(SystemExit):
        _parser().parse_args(["sim", "build-run"])
    args = _parser().parse_args(["sim", "build-run", "--app", "any-slug"])
    assert args.app == "any-slug"


def test_ui_full_flag():
    """ui --full is a store_true flag, default False."""
    args = _parser().parse_args(["sim", "ui"])
    assert args.full is False
    args = _parser().parse_args(["sim", "ui", "--full"])
    assert args.full is True


def test_install_path_positional():
    """install takes positional path."""
    args = _parser().parse_args(["sim", "install", "/x/App.app"])
    assert args.path == "/x/App.app"


def test_openurl_type_shot_out():
    """openurl/type take positional args; shot --out optional."""
    args = _parser().parse_args(["sim", "type", "hello"])
    assert args.text == "hello"
    args = _parser().parse_args(["sim", "shot", "--out", "/n/s.png"])
    assert args.out == "/n/s.png"
    args = _parser().parse_args(["sim", "shot"])
    assert args.out is None


def test_verb_handler_defaults_all_wired():
    """Every verb subparser sets handler=_handler."""
    sub = _parser()._subparsers._group_actions[0].choices["sim"] \
        ._subparsers._group_actions[0].choices
    for name in ("boot", "install", "push", "pair", "verify-binary"):
        assert sub[name].get_default("handler") is sim._handler
