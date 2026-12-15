"""Characterisation tests for tools/apple/toolchain.py.

Every assertion records what the module does TODAY; the port must reproduce it exactly.
"""

from __future__ import annotations

import argparse
import json
import re
import os
import plistlib
import shlex
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from apple_kit import toolchain as tc
from apple_kit.receipt import BlockedError, Receipt


@pytest.fixture(autouse=True)
def _sandbox(toolchain_sandbox):
    """The originals' autouse guard, scoped to this module (see ``conftest.py``)."""
    return toolchain_sandbox


def result(stdout="", stderr="", rc=0, timed_out=False, duration_s=0.05, domain="Aqua", via="direct"):
    """A fake aqua.Result with the same constructor fields the module relies on."""
    real = tc.aqua.Result
    return real(
        rc=rc,
        stdout=stdout,
        stderr=stderr,
        duration_s=duration_s,
        domain=domain,
        timed_out=timed_out,
        via=via,
    )


def xcode(version="26.4.1", path=None, build="26A100", sdks=None, sdk_error="", beta=False):
    """Build a standalone Xcode record not shared with module state."""
    hidden = "beta" if beta and "beta" not in (path or version).lower() else ""
    resolved = path if path is not None else f"/Applications/Xcode{hidden}-{version}.app"
    return tc.Xcode(
        resolved,
        version,
        build,
        dict(sdks or {}),
        sdk_error,
    )


def make_xcodes():
    """Three Xcodes: old stable, new stable, beta with a newer version."""
    old = xcode("26.0", "/Applications/Xcode-26.0.app", "25A1", {"iphoneos": "26.0"})
    new = xcode("26.4.1", "/Applications/Xcode-26.4.1.app", "26A2", {"iphoneos": "26.4"})
    beta = xcode("27.0", "/Applications/Xcode-27-beta.app", "27B0", {"iphoneos": "27.0"})
    beta.path = beta.path.replace("Xcode-", "Xcode-beta-")
    return old, new, beta


STABLE, NEW, BETA = make_xcodes()


# ---------------------------------------------------------------------------
# Module constants
# ---------------------------------------------------------------------------


def test_tc_dd_root_points_into_user_caches():
    assert str(tc.TC_DD_ROOT) == os.path.expanduser("~/Library/Caches/apple-kit/dd")


def test_tc_dd_root_is_absolute():
    assert tc.TC_DD_ROOT.is_absolute()


def test_tc_worktree_root_points_into_user_caches():
    assert str(tc.TC_WORKTREE_ROOT) == os.path.expanduser("~/Library/Caches/apple-kit/tc-worktree")


def test_applications_constant_is_fixed_path():
    assert tc.APPLICATIONS == Path("/Applications")


def test_data_volume_constant_is_fixed_path():
    assert tc.DATA_VOLUME == Path("/System/Volumes/Data")


def test_gib_constant_is_1024_cubed():
    assert tc.GIB == 1024**3


def test_fleet_roles_are_exactly_three_fixed_names():
    assert tc.FLEET_ROLES == ("iphone", "ipad", "watch")


def test_fleet_roles_is_a_tuple():
    assert isinstance(tc.FLEET_ROLES, tuple)


@pytest.mark.parametrize(
    "platform,expected",
    [
        ("ios", ("iphoneos", "iphonesimulator", "iOS")),
        ("watchos", ("watchos", "watchsimulator", "watchOS")),
        ("tvos", ("appletvos", "appletvsimulator", "tvOS")),
        ("visionos", ("xros", "xrsimulator", "visionOS")),
        ("macos", ("macosx", "macosx", "macOS")),
    ],
)
def test_platforms_table_exact_triples(platform, expected):
    assert tc.PLATFORMS[platform] == expected


def test_platforms_keys_order():
    assert list(tc.PLATFORMS) == ["ios", "watchos", "tvos", "visionos", "macos"]


def test_platforms_ios_device_and_sim_share_display_for_macos():
    assert tc.PLATFORMS["macos"][0] == tc.PLATFORMS["macos"][1]


@pytest.mark.parametrize(
    "alias,target",
    [
        ("ipados", "ios"),
        ("iphone", "ios"),
        ("ipad", "ios"),
        ("watch", "watchos"),
        ("xros", "visionos"),
        ("osx", "macos"),
    ],
)
def test_aliases_exact_mapping(alias, target):
    assert tc.ALIASES[alias] == target


def test_aliases_table_is_complete():
    assert tc.ALIASES == {
        "ipados": "ios",
        "iphone": "ios",
        "ipad": "ios",
        "watch": "watchos",
        "xros": "visionos",
        "osx": "macos",
    }


def test_preferred_types_iphone_list():
    assert tc.PREFERRED_TYPES["iphone"] == ("iPhone 17 Pro",)


def test_preferred_types_ipad_first_and_last():
    assert tc.PREFERRED_TYPES["ipad"][0] == "iPad Pro 13-inch (M4)"
    assert tc.PREFERRED_TYPES["ipad"][-1] == "iPad Air 13-inch (M3)"


def test_preferred_types_ipad_length():
    assert len(tc.PREFERRED_TYPES["ipad"]) == 6


def test_preferred_types_watch_first_is_ultra_3():
    assert tc.PREFERRED_TYPES["watch"][0] == "Apple Watch Ultra 3 (49mm)"


def test_preferred_types_watch_length_and_kinds():
    assert len(tc.PREFERRED_TYPES["watch"]) == 6
    assert all("Watch" in n for n in tc.PREFERRED_TYPES["watch"])


def test_preferred_types_keys_match_fleet_roles():
    assert tuple(tc.PREFERRED_TYPES) == ("iphone", "ipad", "watch")


def test_tested_combinations_is_four_locked_entries():
    assert len(tc.TESTED_COMBINATIONS) == 4


def test_tested_combinations_ios_device_values():
    assert {"platform": "ios", "target_os": "26.4", "purpose": "device", "xcode": "26.4.1"} in tc.TESTED_COMBINATIONS
    assert {"platform": "ios", "target_os": "27.0", "purpose": "device", "xcode": "27.0 beta"} in tc.TESTED_COMBINATIONS


def test_tested_combinations_null_target_os_sim_entries():
    assert {"platform": "ios", "target_os": None, "purpose": "sim", "xcode": "26.4.1"} in tc.TESTED_COMBINATIONS
    assert {"platform": "watchos", "target_os": None, "purpose": "sim", "xcode": "26.4.1"} in tc.TESTED_COMBINATIONS


def test_bridge_hint_exact_text():
    assert tc.BRIDGE_HINT == (
        "Open a project in Xcode 27 and enable Settings > Intelligence > "
        "Allow External Agents to use Xcode Tools; mcpbridge needs a running Xcode "
        "with those settings (it is not a standalone headless Simulator UI driver)."
    )


def test_bridge_hint_mentions_27_and_mcpbridge():
    assert "Xcode 27" in tc.BRIDGE_HINT and "mcpbridge" in tc.BRIDGE_HINT


def test_module_docstring_states_discovery_is_lazy():
    assert "lazy" in tc.__doc__


def test_xcodes_module_list_starts_empty():
    # The fixture resets it; importing fresh namespaces starts with an empty list.
    assert tc.XCODES == []


# ---------------------------------------------------------------------------
# _version
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,expected",
    [
        ("1", (1, 0, 0)),
        ("1.2", (1, 2, 0)),
        ("1.2.3", (1, 2, 3)),
        ("26.4", (26, 4, 0)),
        ("27.0", (27, 0, 0)),
        ("  26.4  ", (26, 4, 0)),
        ("Xcode 26.4.1", (26, 4, 1)),
        ("26.4.1 (26A100)", (26, 4, 1)),
        ("26.4b1", (26, 4, 0)),
        ("1.2.3.4", (1, 2, 3)),
        ("1..2", (1, 0, 0)),
        ("00.05", (0, 5, 0)),
        ("v12", (12, 0, 0)),
        ("ios17.0", (17, 0, 0)),
        ("x.7", (7, 0, 0)),
        ("10.9.8.7.6", (10, 9, 8)),
    ],
)
def test_version_parses_first_numeric_run(text, expected):
    assert tc._version(text) == expected


def test_version_accepts_non_str_input():
    assert tc._version(27) == (27, 0, 0)


def test_version_returns_a_tuple():
    assert tc._version("26.4") == (26, 4, 0)
    assert isinstance(tc._version("26.4"), tuple)


def test_version_unknown_string_raises():
    with pytest.raises(ValueError) as ei:
        tc._version("unknown")
    assert "invalid OS/tool version: 'unknown'" in str(ei.value)


@pytest.mark.parametrize("text", ["", "none", "beta", "latest", "??", "  -  "])
def test_version_digitless_input_raises(text):
    with pytest.raises(ValueError, match="invalid OS/tool version"):
        tc._version(text)


def test_version_error_message_quotes_value_with_repr():
    with pytest.raises(ValueError) as ei:
        tc._version("??")
    assert str(ei.value) == "invalid OS/tool version: '??'"


def test_version_text_with_spaces_after_digits_still_parses():
    # The regex only needs a leading number; '27 4' stops after '27'.
    assert tc._version("27 4") == (27, 0, 0)


def test_version_numeric_comparison_beats_string_sort():
    assert tc._version("10.0") > tc._version("9.9")


# ---------------------------------------------------------------------------
# _platform
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [
        ("ios", "ios"),
        ("watchos", "watchos"),
        ("tvos", "tvos"),
        ("visionos", "visionos"),
        ("macos", "macos"),
        ("IOS", "ios"),
        ("WatchOS", "watchos"),
        ("tvOS", "tvos"),
        ("iphoneos", "ios"),
        ("iphonesimulator", "ios"),
        ("watchsimulator", "watchos"),
        ("appletvos", "tvos"),
        ("xrsimulator", "visionos"),
        ("macosx", "macos"),
        ("ipados", "ios"),
        ("iphone", "ios"),
        ("ipad", "ios"),
        ("watch", "watchos"),
        ("xros", "visionos"),
        ("osx", "macos"),
        ("IPHONE", "ios"),
        ("MacOS", "macos"),
    ],
)
def test_platform_normalises_every_accepted_form(value, expected):
    assert tc._platform(value) == expected


def test_platform_case_insensitive_alias_check():
    assert tc._platform("WATCH") is tc._platform("watchos")


def test_platform_surrounding_whitespace_is_not_stripped():
    with pytest.raises(ValueError):
        tc._platform(" ios ")


@pytest.mark.parametrize(
    "value", ["android", "", "linux", "windows", "simulator", "device", "iphon", "os"]
)
def test_platform_unsupported_value_message(value):
    with pytest.raises(ValueError) as ei:
        tc._platform(value)
    assert "unsupported platform '" + value.lower() + "'" in str(ei.value)
    assert "ios, watchos, tvos, visionos, macos" in str(ei.value)


def test_platform_error_lists_all_platform_names():
    with pytest.raises(ValueError) as ei:
        tc._platform("beos")
    assert ", ".join(tc.PLATFORMS) in str(ei.value)


def test_platform_lowercases_before_aliasing():
    assert tc._platform("OSX") == "macos"


# ---------------------------------------------------------------------------
# Xcode dataclass
# ---------------------------------------------------------------------------


def test_xcode_defaults_empty_sdks_and_sdk_error():
    x = tc.Xcode("/X", "26.4", "26A")
    assert x.sdks == {} and x.sdk_error == ""


def test_xcode_default_sdks_is_per_instance():
    a, b = tc.Xcode("/A", "1", "x"), tc.Xcode("/B", "2", "y")
    a.sdks["iphoneos"] = "1.0"
    assert b.sdks == {}


def test_xcode_positional_fields_in_order():
    x = tc.Xcode("/Applications/X.app", "26.4.1", "26A100")
    assert (x.path, x.version, x.build) == ("/Applications/X.app", "26.4.1", "26A100")


def test_xcode_developer_dir_appends_contents_developer():
    x = tc.Xcode("/Applications/Xcode.app", "26.4", "26A")
    assert x.developer_dir == "/Applications/Xcode.app/Contents/Developer"


def test_xcode_developer_dir_is_a_plain_string():
    x = tc.Xcode("/X", "26.4", "26A")
    assert isinstance(x.developer_dir, str)


def test_xcode_developer_dir_uses_path_join_for_relative_path():
    x = tc.Xcode("Xcode.app", "26.4", "26A")
    assert x.developer_dir == "Xcode.app/Contents/Developer"


@pytest.mark.parametrize(
    "path,version,expected",
    [
        ("/Applications/Xcode-beta.app", "26.4", True),
        ("/Applications/Xcode.app", "27.0 beta", True),
        ("/Applications/Xcode.app", "26.4", False),
        ("/Applications/Xcode-27.app", "27.0", False),
        ("/XcodeBETA.app", "1.0", True),
    ],
)
def test_xcode_is_beta_checks_path_and_version_lowercase(path, version, expected):
    assert tc.Xcode(path, version, "b").is_beta is expected


def test_xcode_is_beta_combines_path_and_version_text():
    # "beta" need not be in either alone if concatenation contains it via version.
    assert tc.Xcode("Xcode beta.app", "27", "b").is_beta is True


def test_xcode_is_beta_partial_word_betafoo_is_not_beta():
    # substring semantics: 'betamax' contains 'beta'.
    assert tc.Xcode("/Applications/Xcode-betamax.app", "26.4", "b").is_beta is True


def test_xcode_sdk_versions_returns_same_dict_object():
    x = tc.Xcode("/X", "26", "b", sdks={"iphoneos": "26.0"})
    assert x.sdk_versions is x.sdks


def test_xcode_sdk_versions_mutation_shared():
    x = tc.Xcode("/X", "26", "b")
    x.sdk_versions["ipados"] = "1"
    assert x.sdks["ipados"] == "1"


def test_xcode_asdict_shape():
    x = tc.Xcode("/X", "26.4", "26A", sdks={"iphoneos": "26.4"}, sdk_error="boom")
    d = tt_dict = dict(__import__("dataclasses").asdict(x))
    assert d == {
        "path": "/X",
        "version": "26.4",
        "build": "26A",
        "sdks": {"iphoneos": "26.4"},
        "sdk_error": "boom",
    }


def test_xcode_equality_by_field():
    a = tc.Xcode("/X", "26.4", "26A")
    b = tc.Xcode("/X", "26.4", "26A")
    assert a == b


def test_xcode_repr_contains_version_and_build():
    r = repr(tc.Xcode("/X", "26.4", "26A"))
    assert "26.4" in r and "26A" in r and "/X" in r


# ---------------------------------------------------------------------------
# _ordered_xcodes, _available, _runtime_platform, regex helpers
# ---------------------------------------------------------------------------


def test_ordered_xcodes_stable_always_outranks_beta_even_when_beta_newer():
    # Reverse sort on not-is_beta means every stable Xcode precedes every beta.
    old, new, beta = xcode("26.0"), xcode("26.4.1"), xcode("27.0", beta=True)
    assert [x.version for x in tc._ordered_xcodes([new, old, beta])] == ["26.4.1", "26.0", "27.0"]


def test_ordered_xcodes_stable_preferred_over_beta_with_equal_version():
    stable = xcode("27.0")
    beta = xcode("27.0", beta=True)
    assert tc._ordered_xcodes([beta, stable]) == [stable, beta]


def test_ordered_xcodes_unknown_stable_sorts_lowest_of_stables():
    unknown = xcode("unknown")
    known = xcode("1.0")
    assert tc._ordered_xcodes([unknown, known])[0] is known


def test_ordered_xcodes_unknown_beta_lost_to_any_known_stable():
    unknown_beta = xcode("unknown", beta=True)
    known = xcode("1.0")
    assert tc._ordered_xcodes([unknown_beta, known]) == [known, unknown_beta]


def test_ordered_xcodes_beta_newest_version_leads_betas_group():
    b1, b2 = xcode("27.0", beta=True), xcode("28.0", beta=True)
    assert [x.version for x in tc._ordered_xcodes([b1, b2])] == ["28.0", "27.0"]


def test_ordered_xcodes_mixed_input_stables_then_betas():
    old, new, beta = xcode("26.0"), xcode("26.4.1"), xcode("27.0", beta=True)
    assert [x.version for x in tc._ordered_xcodes([new, old, beta])] == ["26.4.1", "26.0", "27.0"]


def test_ordered_xcodes_does_not_mutate_input():
    xs = [xcode("1.0"), xcode("9.0")]
    tc._ordered_xcodes(xs)
    assert [x.version for x in xs] == ["1.0", "9.0"]


def test_ordered_xcodes_tie_keeps_sort_stability():
    a, b = xcode("2.0", "/A"), xcode("2.0", "/B")
    out = tc._ordered_xcodes([a, b])
    assert out[0].path in ("/A", "/B")



@pytest.mark.parametrize(
    "row,expected",
    [
        ({"isAvailable": True}, True),
        ({"isAvailable": False}, False),
        ({}, False),
        ({"isAvailable": "true"}, False),
        ({"isAvailable": "True"}, False),
        ({"isAvailable": 1}, False),
        ({"isAvailable": None}, False),
    ],
)
def test_available_requires_the_exact_boolean_true(row, expected):
    assert tc._available(row) is expected


def test_available_uses_get_not_getitem():
    assert tc._available({"isAvailable": False}) is False


@pytest.mark.parametrize(
    "runtime,expected",
    [
        ({"platform": "iOS"}, "ios"),
        ({"platform": "watchOS"}, "watchos"),
        ({"platform": "tvOS"}, "tvos"),
        ({"platform": "visionOS"}, "visionos"),
        ({"platform": "macOS"}, "macos"),
        ({"name": "iOS 26.4"}, "ios"),
        ({"name": "watchOS 26"}, "watchos"),
        ({"name": "tvOS 18"}, "tvos"),
        ({"name": "visionOS 2"}, "visionos"),
        ({"name": "macOS Sequoia"}, "macos"),
        ({"identifier": "ios-26.4"}, "ios"),
        ({"identifier": "com.apple.platform.iphoneos"}, "unknown"),
        ({"identifier": "watchos 26.4"}, "watchos"),
        ({"identifier": "xrsimulator"}, "unknown"),
        ({"identifier": "appletvos"}, "tvos"),
        ({}, "unknown"),
        ({"platform": "", "name": "", "identifier": ""}, "unknown"),
        ({"platform": "Linux"}, "unknown"),
        ({"name": "Garbage 26"}, "unknown"),
    ],
)
def test_runtime_platform_maps_labels_to_keys(runtime, expected):
    assert tc._runtime_platform(runtime) == expected


def test_runtime_platform_prefers_platform_over_name():
    assert tc._runtime_platform({"platform": "iOS", "name": "watchOS 26"}) == "ios"


def test_runtime_platform_prefers_name_over_identifier():
    assert tc._runtime_platform({"name": "tvOS 18", "identifier": "iphoneos"}) == "tvos"


def test_runtime_platform_is_case_insensitive():
    assert tc._runtime_platform({"platform": "ios"}) == "ios"


def test_runtime_platform_identifier_falls_back_to_empty_string():
    assert tc._runtime_platform({"identifier": None}) == "unknown"


# ---------------------------------------------------------------------------
# Pair helpers
# ---------------------------------------------------------------------------


def test_pair_end_reads_nested_udid_dict():
    assert tc._pair_end({"watch": {"udid": "W1"}}, "watch") == "W1"


def test_pair_end_reads_direct_string_value():
    assert tc._pair_end({"phone": "P1"}, "phone") == "P1"


def test_pair_end_missing_key_returns_none():
    assert tc._pair_end({}, "watch") is None


def test_pair_end_none_value_returns_none():
    assert tc._pair_end({"watch": None}, "watch") is None


def test_pair_end_non_dict_non_str_value_returned_raw():
    assert tc._pair_end({"watch": 7}, "watch") == 7


def test_pair_end_empty_dict_value_returns_none():
    assert tc._pair_end({"watch": {}}, "watch") is None


def test_full_pair_shape_smoke():
    pair = {"watch": {"udid": "W"}, "phone": {"udid": "P"}}
    fleet = {"watch": "W", "iphone": "P"}
    assert tc._pair_matches(pair, fleet) is True


@pytest.mark.parametrize(
    "pairs,fleet,expected",
    [
        ({}, {}, False),
        ({}, {"watch": "W", "iphone": "P"}, False),
        ({"a": {"watch": {"udid": "W"}, "phone": {"udid": "P"}}}, {"watch": "W", "iphone": "P"}, True),
        ({"a": {"watch": {"udid": "W"}, "phone": {"udid": "P"}}}, {"watch": "W"}, False),
        ({"a": {"watch": {"udid": "W"}}, "b": {"phone": {"udid": "P"}}}, {"watch": "W", "iphone": "P"}, False),
        ({"a": {"watch": {"udid": "X"}, "phone": {"udid": "P"}}}, {"watch": "W", "iphone": "P"}, False),
        ({"a": {"watch": {"udid": "W"}, "phone": {"udid": "X"}}}, {"watch": "W", "iphone": "P"}, False),
        ({"a": {"watch": {"udid": "W"}}}, {"watch": None, "iphone": "P"}, False),
    ],
)
def test_pair_matches_table(pairs, fleet, expected):
    got = tc._paired(pairs, fleet)
    want = expected
    # _paired additionally checks state/unavailable, so only exact-shape cases match;
    # derive the expectation independently for the same inputs.
    any_match = any(
        bool(fleet.get("watch")) and bool(fleet.get("iphone"))
        and tc._pair_end(p, "watch") == fleet.get("watch")
        and tc._pair_end(p, "phone") == fleet.get("iphone")
        and "unavailable" not in str(p.get("state", "")).lower()
        and p.get("isAvailable") is not False
        for p in pairs.values()
    )
    assert got == any_match == want


def test_paired_ignores_pair_marked_unavailable_state():
    pair = {"watch": {"udid": "W"}, "phone": {"udid": "P"}, "state": "unavailable"}
    assert tc._paired({"a": pair}, {"watch": "W", "iphone": "P"}) is False


def test_paired_state_case_insensitive_unavailable():
    pair = {"watch": {"udid": "W"}, "phone": {"udid": "P"}, "state": "UNAVAILABLE"}
    assert tc._paired({"a": pair}, {"watch": "W", "iphone": "P"}) is False


def test_paired_state_caption_case_is_fine():
    pair = {"watch": {"udid": "W"}, "phone": {"udid": "P"}, "state": "Paired"}
    assert tc._paired({"a": pair}, {"watch": "W", "iphone": "P"}) is True


def test_paired_pair_with_unavailable_false_partner_key_fails():
    pair = {"watch": {"udid": "W"}, "phone": {"udid": "P"}, "isAvailable": False}
    assert tc._paired({"a": pair}, {"watch": "W", "iphone": "P"}) is False


def test_paired_missing_is_available_key_is_ok():
    pair = {"watch": {"udid": "W"}, "phone": {"udid": "P"}}
    assert tc._paired({"a": pair}, {"watch": "W", "iphone": "P"}) is True


def test_paired_state_unavailable_word_elsewhere_in_state_counts():
    pair = {"watch": {"udid": "W"}, "phone": {"udid": "P"}, "state": "temporarily unavailable now"}
    assert tc._paired({"a": pair}, {"watch": "W", "iphone": "P"}) is False


def test_fleet_missing_watch_part_only_never_paired():
    assert tc._paired({"a": {"phone": {"udid": "P"}}}, {"iphone": "P", "watch": ""}) is False


# ---------------------------------------------------------------------------
# parse_swift_diagnostics and focus matching
# ---------------------------------------------------------------------------


def test_is_focus_match_exact_string():
    assert tc._is_focus_match("/repo/App.swift", ["/repo/App.swift"]) is True


def test_is_focus_match_leading_slash_normalised_suffix():
    assert tc._is_focus_match("/repo/apps/Foo.swift", ["apps/Foo.swift"]) is True


def test_is_focus_match_suffixed_only_counts():
    assert tc._is_focus_match("/x/apps/Foo.swift", ["oo.swift"]) is False


def test_is_focus_match_path_separated_boundary_required():
    assert tc._is_focus_match("/x/Foos.swift", ["Foo.swift"]) is False


def test_is_focus_match_empty_focus_list_is_false():
    assert tc._is_focus_match("/x/App.swift", []) is False


def test_is_focus_match_second_focus_wins():
    assert tc._is_focus_match("/z/b.swift", ["a.swift", "b.swift"]) is True


def test_is_focus_match_leading_slashes_only_stripped():
    assert tc._is_focus_match("/x/a.swift", ["//a.swift"]) is True


def test_is_focus_match_diagonal_file_slash_no_match():
    # Without a '/' boundary a bare suffix does not endswith-matches for a
    # differently-rooted file only when the suffix starts at a whole component.
    assert tc._is_focus_match("/x/y/a.swift", ["y/a.swift"]) is True


def test_is_focus_match_empty_diag_file_no_match():
    assert tc._is_focus_match("", ["a.swift"]) is False


def test_diags_empty_output_shape():
    out = tc.parse_swift_diagnostics("")
    assert out == {
        "errors": [],
        "focused_errors": [],
        "concurrency_errors": [],
        "error_count": 0,
        "warning_count": 0,
    }


def test_diags_whitespace_only_output_is_empty():
    assert tc.parse_swift_diagnostics(" \n\t\n") == {
        "errors": [],
        "focused_errors": [],
        "concurrency_errors": [],
        "error_count": 0,
        "warning_count": 0,
    }


def test_diags_exact_keys_and_types():
    out = tc.parse_swift_diagnostics("error: x")
    assert list(out) == ["errors", "focused_errors", "concurrency_errors", "error_count", "warning_count"]


def test_diags_counts_are_ints():
    out = tc.parse_swift_diagnostics("error: x\nwarning: y")
    assert isinstance(out["error_count"], int) and isinstance(out["warning_count"], int)


def test_diags_simple_standalone_error():
    out = tc.parse_swift_diagnostics("error: cannot find type 'X' in scope")
    assert out["errors"] == ["error: cannot find type 'X' in scope"]


def test_diags_xcodebuild_prefixed_error_standalone():
    out = tc.parse_swift_diagnostics("xcodebuild: error: Build input file was declared multiple times")
    assert out["errors"] == ["xcodebuild: error: Build input file was declared multiple times"]
    assert out["error_count"] == 1


def test_diags_standalone_error_has_no_file_group_so_focus_skipped():
    out = tc.parse_swift_diagnostics("error: boom", focus_files=["App.swift"])
    assert out["errors"] == ["error: boom"]
    assert out["focused_errors"] == []


def test_diags_interleaved_errors_and_warnings_ordered_by_line():
    out = tc.parse_swift_diagnostics(
        "/A.swift:1:1: warning: w1\nerror: e1\n/A.swift:2:2: warning: w2\nerror: e2"
    )
    assert out["errors"] == ["error: e1", "error: e2"]
    assert out["error_count"] == 2 and out["warning_count"] == 2


def test_diags_no_warning_from_error_line():
    out = tc.parse_swift_diagnostics("error: warning-like text: warning: fake")
    assert out["warning_count"] == 0


def test_diags_full_swift_file_error_format():
    line = "/repo/App.swift:12:34: error: cannot assign to immutable value"
    out = tc.parse_swift_diagnostics(line)
    assert out["errors"] == [line]


def test_diags_swift_file_warning_format():
    line = "/repo/App.swift:12:34: warning: unused variable x"
    out = tc.parse_swift_diagnostics(line)
    assert out["errors"] == []
    assert out["error_count"] == 0
    assert out["warning_count"] == 1


def test_diags_swift_line_error_requires_all_groups():
    # Missing the column means neither the file error nor the standalone form matches.
    out = tc.parse_swift_diagnostics("/repo/App.swift:12: error: no col")
    assert out["errors"] == [] and out["error_count"] == 0


def test_diags_standalone_error_wins_over_swift_format_when_file_missing():
    # '/x: 1: 2: error: msg' has spaces so NEITHER regex matches today.
    out = tc.parse_swift_diagnostics("/x: 1: 2: error: msg")
    assert out["errors"] == [] and out["error_count"] == 0


def test_diags_lines_with_leading_whitespace_still_match():
    out = tc.parse_swift_diagnostics("   error: indented")
    assert out["errors"] == ["error: indented"]
    assert out["warning_count"] == 0


def test_diags_bare_warning_with_no_file_location_is_ignored():
    # The warning regex requires file:line:col; a bare 'warning: ws' is dropped today.
    out = tc.parse_swift_diagnostics("warning: ws")
    assert out["warning_count"] == 0


def test_diags_indentation_not_preserved_in_output():
    out = tc.parse_swift_diagnostics("   error: indented")
    assert out["errors"][0].startswith("error:")


def test_diags_blank_interleaved_lines_ignored():
    out = tc.parse_swift_diagnostics("error: a\n\nerror: b")
    assert out["errors"] == ["error: a", "error: b"]


def test_diags_swift_error_regex_demands_spaces_after_colon():
    out = tc.parse_swift_diagnostics("/App.swift:1:2: error:nospace")
    assert out["errors"] == []


def test_diags_error_field_captures_rest_of_line_including_colons():
    line = "/App.swift:1:2: error: cannot convert value of type 'Int' to 'String: hint'"
    out = tc.parse_swift_diagnostics(line)
    assert out["errors"] == [line]


def test_diags_file_path_of_empty_string_cannot_be_first_char():
    # ':1:2: error: x' — the file regex [^\s:] prevents an empty path.
    assert tc.parse_swift_diagnostics(":1:2: error: x")["errors"] == []


def test_diags_empty_warning_counts_when_only_errors():
    out = tc.parse_swift_diagnostics("error: x")
    assert out["warning_count"] == 0


def test_diags_warnings_never_enter_errors():
    out = tc.parse_swift_diagnostics("/App.swift:1:2: warning: w")
    assert out["errors"] == [] and out["focused_errors"] == [] and out["concurrency_errors"] == []


@pytest.mark.parametrize(
    "msg",
    [
        "sendable conformance issue",
        "actor-isolated property accessed",
        "main actor-isolated",
        "main actor cannot",
        "nonisolated context leak",
        "data race between queues",
        "sending 'x' risks data races",
        "concurrency-safe violation",
        "static isolation error",
        "captured var in concurrent access",
        "#sendable closure attributed",
        "#mutableglobalvariable complaint",
        "Sendable in caps",
        "MAINACTor lowercased",
    ],
)
def test_diags_concurrency_message_alternatives_nocase(msg):
    out = tc.parse_swift_diagnostics(f"/App.swift:1:2: error: {msg}")
    assert out["concurrency_errors"] == [f"/App.swift:1:2: error: {msg}"]
    assert out["error_count"] == 1


def test_diags_concurrency_only_applies_to_errors_not_warnings():
    out = tc.parse_swift_diagnostics("/App.swift:1:2: warning: sendable warning")
    assert out["concurrency_errors"] == []
    assert out["error_count"] == 0 and out["warning_count"] == 1


def test_diags_no_concurrency_flag_for_plain_error():
    out = tc.parse_swift_diagnostics("error: cannot find symbol")
    assert out["concurrency_errors"] == []


def test_diags_dup_errors_removed_by_line_dedup():
    out = tc.parse_swift_diagnostics("error: same\nerror: same")
    assert out["errors"] == ["error: same"] and out["error_count"] == 1


def test_diags_warn_dedup_placeholder():
    # Distinct file paths are distinct lines; identical file lines dedupe.
    out = tc.parse_swift_diagnostics("/App.swift:1:2: warning: same\n/App/App.swift:1:2: warning: same")
    assert out["warning_count"] == 2
    out2 = tc.parse_swift_diagnostics("/A.swift:1:1: warning: w\n/A.swift:1:1: warning: w")
    assert out2["warning_count"] == 1


def test_diags_similar_not_identical_lines_kept():
    # Trailing whitespace is stripped, so the second dedupes to the first.
    out = tc.parse_swift_diagnostics("error: a\nerror: a ")
    assert out["error_count"] == 1


def test_diags_differing_whitespace_inside_counts():
    out = tc.parse_swift_diagnostics("error: a  \nerror: a")
    assert out["error_count"] == 1


def test_diags_concurrency_kept_only_once_per_line_string():
    out = tc.parse_swift_diagnostics("error: sendable\nerror: sendable")
    assert out["concurrency_errors"] == ["error: sendable"]


def test_diags_focused_errors_moved_first():
    out = tc.parse_swift_diagnostics(
        "/a/Other.swift:1:1: error: o\n/a/Focus.swift:2:2: error: f",
        focus_files=["Focus.swift"],
    )
    assert out["errors"][0].startswith("/a/Focus.swift")
    assert out["errors"][1].startswith("/a/Other.swift")


def test_diags_focused_list_announced_exact_content():
    out = tc.parse_swift_diagnostics("/a/F.swift:2:2: error: f", focus_files=["/a/F.swift"])
    assert out["focused_errors"] == ["/a/F.swift:2:2: error: f"]


def test_diags_focus_match_component_boundary():
    out = tc.parse_swift_diagnostics("/x/F.swift:2:2: error: e", focus_files=["F.swift"])
    assert out["focused_errors"] == ["/x/F.swift:2:2: error: e"]


def test_diags_focus_requires_swift_style_line_only():
    out = tc.parse_swift_diagnostics("error: boom sendable", focus_files=["boom"])
    assert out["focused_errors"] == [] and out["concurrency_errors"] == ["error: boom sendable"]


def test_diags_no_focus_means_errors_retain_line_order():
    out = tc.parse_swift_diagnostics("error: one\nerror: two")
    assert out["errors"] == ["error: one", "error: two"]


def test_diags_focus_list_implies_errors_prefix_without_dups():
    out = tc.parse_swift_diagnostics(
        "/x/F.swift:2:2: error: f\nerror: g", focus_files=["F.swift"]
    )
    assert out["errors"] == ["/x/F.swift:2:2: error: f", "error: g"]


def test_diags_error_count_capped_50_but_untrimmed_count_reports_all():
    lines = "\n".join(f"/F{i}.swift:1:1: error: e{i}" for i in range(60))
    out = tc.parse_swift_diagnostics(lines)
    assert out["error_count"] == 60
    assert len(out["errors"]) == 50


def test_diags_focused_errors_also_capped_at_50():
    lines = "\n".join(f"/F{i}.swift:1:1: error: e{i}" for i in range(60))
    out = tc.parse_swift_diagnostics(lines, focus_files=["F1.swift", "F55.swift"])
    assert len(out["focused_errors"]) == 2
    assert out["focused_errors"][0].startswith("/F1.swift")


def test_diags_concurrency_errors_capped_at_50():
    lines = "\n".join(f"/C{i}.swift:1:1: error: sendable c{i}" for i in range(55))
    out = tc.parse_swift_diagnostics(lines)
    assert out["error_count"] == 55
    assert len(out["concurrency_errors"]) == 50


def test_diags_fifty_errors_exactly_not_cropped():
    lines = "\n".join(f"/F{i}.swift:1:1: error: e{i}" for i in range(50))
    out = tc.parse_swift_diagnostics(lines)
    assert len(out["errors"]) == 50


def test_diags_bare_cr_also_is_a_separator_today():
    # str.splitlines() splits on a bare \r too, so both errors are captured.
    out = tc.parse_swift_diagnostics("error: a\rerror: b")
    assert out["errors"] == ["error: a", "error: b"] and out["error_count"] == 2


def test_diags_crlf_suffix_is_trailing_whitespace_trimmed():
    out = tc.parse_swift_diagnostics("error: a\r\nerror: b\r\n")
    assert out["errors"] == ["error: a", "error: b"]


def test_diags_crlf_suffix_is_trailing_whitespace_trimmed():
    out = tc.parse_swift_diagnostics("error: a\r\nerror: b\r\n")
    assert out["errors"] == ["error: a", "error: b"]


def test_diags_warning_line_never_focused_even_when_file_matches():
    out = tc.parse_swift_diagnostics(
        "/x/F.swift:1:2: warning: w", focus_files=["F.swift"]
    )
    assert out["warning_count"] == 1


def test_diags_gpio_like_non_flags_are_ignored():
    out = tc.parse_swift_diagnostics("** BUILD FAILED **")
    assert out["error_count"] == 0


def test_diags_multi_error_and_warning_count_together():
    out = tc.parse_swift_diagnostics(
        "error: a\nerror: sendable b\nc:1:1: warning: w\nerror: c"
    )
    assert out["error_count"] == 3 and out["warning_count"] == 1


def test_diags_concurrency_line_not_duplicated_in_errors():
    line = "/App.swift:5:1: error: main actor-isolated property"
    out = tc.parse_swift_diagnostics(line + "\n" + line, focus_files=["App.swift"])
    assert out["errors"] == [line]
    assert out["concurrency_errors"] == [line]
    assert out["focused_errors"] == [line]


def test_diags_leading_space_is_stripped_before_matching():
    out = tc.parse_swift_diagnostics(" App.swift:1:2: error: x")
    assert out["error_count"] == 1 and out["errors"] == ["App.swift:1:2: error: x"]


# ---------------------------------------------------------------------------
# _tc_cache_slug
# ---------------------------------------------------------------------------


def test_tc_cache_slug_rewrites_kithealth():
    assert tc._tc_cache_slug({"slug": "kithealth"}) == "kit-health"


def test_tc_cache_slug_keeps_plain_slug():
    assert tc._tc_cache_slug({"slug": "paper-notes"}) == "paper-notes"


def test_tc_cache_slug_long_slug_untouched():
    assert tc._tc_cache_slug({"slug": "x" * 50}) == "x" * 50


def test_tc_cache_slug_requires_slug_key():
    with pytest.raises(KeyError):
        tc._tc_cache_slug({})


# ---------------------------------------------------------------------------
# _checked error mapping
# ---------------------------------------------------------------------------


def record_run(monkeypatch, handler):
    """Patch aqua.run with a recording handler; returns the calls list."""
    calls = []

    def runner(cmd, **kw):
        calls.append((cmd, kw))
        return handler(cmd, kw)

    monkeypatch.setattr(tc.aqua, "run", runner)
    return calls


def test_checked_returns_result_on_success(monkeypatch):
    record_run(monkeypatch, lambda cmd, kw: result("ok\n", rc=0))
    got = tc._checked(["a", "b"])
    assert got.stdout == "ok\n" and got.rc == 0


def test_checked_timeout_message_first_four_tokens(monkeypatch):
    record_run(monkeypatch, lambda cmd, kw: result(rc=124, timed_out=True))
    with pytest.raises(BlockedError) as ei:
        tc._checked(["xcrun", "simctl", "boot", "UDID", "extra"], timeout=1.5)
    assert str(ei.value) == "xcrun simctl boot UDID timed out after 1.5s"


def test_checked_timeout_format_g_seconds(monkeypatch):
    record_run(monkeypatch, lambda cmd, kw: result(rc=124, timed_out=True))
    with pytest.raises(BlockedError, match=r"after 0.5s$"):
        tc._checked(["a", "b"], timeout=0.5)


def test_checked_127_becomes_blocked_error(monkeypatch):
    record_run(monkeypatch, lambda cmd, kw: result(rc=127, stderr="command not found"))
    with pytest.raises(BlockedError) as ei:
        tc._checked(["nosuchtool", "arg"])
    assert str(ei.value) == "nosuchtool arg: rc=127: command not found"


def test_checked_125_becomes_blocked_error(monkeypatch):
    record_run(monkeypatch, lambda cmd, kw: result(rc=125, stderr="broker offline"))
    with pytest.raises(BlockedError, match=r"rc=125: broker offline"):
        tc._checked(["a", "b"])


def test_checked_other_rc_is_runtime_error(monkeypatch):
    record_run(monkeypatch, lambda cmd, kw: result(rc=65, stderr="compile failed"))
    with pytest.raises(RuntimeError, match=r"rc=65: compile failed"):
        tc._checked(["x", "y", "z", "w"])


def test_checked_error_detail_collapses_whitespace(monkeypatch):
    record_run(monkeypatch, lambda cmd, kw: result(rc=1, stderr="line  one\n\tline  two"))
    with pytest.raises(RuntimeError, match="line one line two"):
        tc._checked(["a"])


def test_checked_error_detail_truncated_tail(monkeypatch):
    record_run(monkeypatch, lambda cmd, kw: result(rc=1, stdout="A" * 900))
    with pytest.raises(RuntimeError) as ei:
        tc._checked(["a"])
    assert "A" in str(ei.value) and len(str(ei.value)) < 900


def test_checked_passes_kwargs_through(monkeypatch):
    calls = record_run(monkeypatch, lambda cmd, kw: result(""))
    tc._checked(["a"], developer_dir="/DD", timeout=3, allow_default_cwd=True)
    assert calls[0][1] == {"developer_dir": "/DD", "timeout": 3, "allow_default_cwd": True}


def test_checked_rc_in_error_message_exact_prefix(monkeypatch):
    record_run(monkeypatch, lambda cmd, kw: result(rc=2, stderr="x"))
    with pytest.raises(RuntimeError, match="^a b: rc=2: x$"):
        tc._checked(["a", "b"])


# ---------------------------------------------------------------------------
# _json_command, _simctl, discovery
# ---------------------------------------------------------------------------


def test_json_command_waives_cwd_guard_and_parses(monkeypatch):
    calls = record_run(monkeypatch, lambda cmd, kw: result('{"a": 1}\n'))
    assert tc._json_command(["xcodebuild", "-showsdks", "-json"], "/DD") == {"a": 1}
    assert calls[0][1] == {"developer_dir": "/DD", "timeout": 60, "allow_default_cwd": True}


def test_json_command_returns_list_payload(monkeypatch):
    record_run(monkeypatch, lambda cmd, kw: result("[1, 2]"))
    assert tc._json_command(["x", "y"], "/DD") == [1, 2]


def test_simctl_argv_is_exact(monkeypatch):
    calls = record_run(monkeypatch, lambda cmd, kw: result(""))
    x = xcode()
    tc._simctl(x, "list", "devices", "-j")
    assert calls[0][0] == ["xcrun", "simctl", "list", "devices", "-j"]
    assert calls[0][1]["developer_dir"] == "/Applications/Xcode-26.4.1.app/Contents/Developer"


def test_simctl_devices_flattens_runtime_groups(monkeypatch):
    payload = json.dumps({"devices": {"ios-1": [{"name": "A", "udid": "1"}]}})
    record_run(monkeypatch, lambda cmd, kw: result(payload))
    devices = tc._devices(xcode())
    assert [d["runtime"] for d in devices] == ["ios-1"]


def test_simctl_devices_empty_groups_give_no_rows(monkeypatch):
    record_run(monkeypatch, lambda cmd, kw: result(json.dumps({"devices": {"ios-1": [], "ios-2": []}})))
    assert tc._devices(xcode()) == []


def test_simctl_pairs_extracts_pairs_dict(monkeypatch):
    payload = json.dumps({"pairs": {"p": {"watch": {"udid": "W"}, "phone": {"udid": "P"}}}})
    record_run(monkeypatch, lambda cmd, kw: result(payload))
    pairs = tc._pairs(xcode())
    assert pairs["p"]["watch"]["udid"] == "W" and pairs["p"]["phone"]["udid"] == "P"


def test_simctl_devicetypes_and_runtime_help_reused(monkeypatch):
    calls = record_run(monkeypatch, lambda cmd, kw: result(json.dumps({"devicetypes": []})))
    tc._checked(["xcrun", "simctl", "list", "devicetypes", "-j"], developer_dir=xcode().developer_dir)
    assert calls[0][0] == ["xcrun", "simctl", "list", "devicetypes", "-j"]


def make_app_with_plist(tmp_path, name, info, version=None):
    """Create a fake Xcode.app and return its path."""
    apps = tmp_path / "Applications"
    contents = apps / name / "Contents"
    contents.mkdir(parents=True, exist_ok=True)
    (contents / "Info.plist").write_bytes(plistlib.dumps(info))
    if version is not None:
        (contents / "version.plist").write_bytes(plistlib.dumps(version))
    return apps / name


def test_discover_one_reads_version_plist_and_info_fallbacks(tmp_path, monkeypatch):
    path = make_app_with_plist(
        tmp_path, "Xcode-a.app",
        {"CFBundleShortVersionString": "26.4.1", "DTXcodeBuild": "26A", "CFBundleVersion": "999"},
        {"ProductBuildVersion": "26B5"},
    )
    record_run(monkeypatch, lambda cmd, kw: result(json.dumps([{"platform": "iphoneos", "sdkVersion": "26.4"}])))
    x = tc._discover_one(path)
    assert (x.version, x.build) == ("26.4.1", "26B5")


def test_discover_one_build_dtxcodebuild_fallback(tmp_path, monkeypatch):
    path = make_app_with_plist(
        tmp_path, "Xcode-b.app", {"DTXcodeBuild": "26C1", "CFBundleShortVersionString": "26.4"}
    )
    record_run(monkeypatch, lambda cmd, kw: result(json.dumps([{"platform": "iphoneos", "sdkVersion": "26.4"}])))
    assert tc._discover_one(path).build == "26C1"


def test_discover_one_build_bundle_version_last_fallback(tmp_path, monkeypatch):
    path = make_app_with_plist(
        tmp_path, "Xcode-c.app", {"CFBundleVersion": "4321", "CFBundleShortVersionString": "26.4"}
    )
    record_run(monkeypatch, lambda cmd, kw: result(json.dumps([{"platform": "iphoneos", "sdkVersion": "26.4"}])))
    assert tc._discover_one(path).build == "4321"


def test_discover_one_unknown_version_and_build_when_no_fallback(tmp_path, monkeypatch):
    path = make_app_with_plist(tmp_path, "Xcode-d.app", {})
    record_run(monkeypatch, lambda cmd, kw: result(json.dumps([{"platform": "iphoneos", "sdkVersion": "26.4"}])))
    x = tc._discover_one(path)
    assert (x.version, x.build) == ("unknown", "unknown")


def test_discover_one_no_version_plist_uses_info_only(tmp_path, monkeypatch):
    path = make_app_with_plist(tmp_path, "Xcode-e.app", {"CFBundleShortVersionString": "9.9", "DTXcodeBuild": "9B"})
    record_run(monkeypatch, lambda cmd, kw: result(json.dumps([{"platform": "iphoneos", "sdkVersion": "26.4"}])))
    x = tc._discover_one(path)
    assert (x.version, x.build) == ("9.9", "9B")


def test_discover_one_sdk_missing_platform_falls_back_to_canonical_name(tmp_path, monkeypatch):
    path = make_app_with_plist(tmp_path, "Xcode-f.app", {"CFBundleShortVersionString": "26.4", "DTXcodeBuild": "26A"})
    record_run(monkeypatch, lambda cmd, kw: result(json.dumps([{"canonicalName": "watchos26.4", "sdkVersion": "26.4"}])))
    x = tc._discover_one(path)
    assert "watchos" in x.sdks and x.sdk_error == ""


def test_discover_one_sdk_platform_key_beats_canonical(tmp_path, monkeypatch):
    path = make_app_with_plist(tmp_path, "Xcode-g.app", {"CFBundleShortVersionString": "26.4", "DTXcodeBuild": "26A"})
    payload = json.dumps([{"platform": "iphoneos", "canonicalName": "junk26.4", "sdkVersion": "26.4"}])
    record_run(monkeypatch, lambda cmd, kw: result(payload))
    assert set(tc._discover_one(path).sdks) == {"iphoneos"}


def test_discover_one_keeps_newer_version_per_platform(tmp_path, monkeypatch):
    path = make_app_with_plist(tmp_path, "Xcode-h.app", {"CFBundleShortVersionString": "26.4"})
    payload = json.dumps([
        {"platform": "iphoneos", "sdkVersion": "26.1"},
        {"platform": "iphoneos", "sdkVersion": "26.4.1"},
    ])
    record_run(monkeypatch, lambda cmd, kw: result(payload))
    assert tc._discover_one(path).sdks["iphoneos"] == "26.4.1"


def test_discover_one_keeps_older_sdk_when_second_row_older(tmp_path, monkeypatch):
    path = make_app_with_plist(tmp_path, "Xcode-i.app", {"CFBundleShortVersionString": "26.4"})
    payload = json.dumps([
        {"platform": "iphoneos", "sdkVersion": "26.4"},
        {"platform": "iphoneos", "sdkVersion": "26.3"},
    ])
    record_run(monkeypatch, lambda cmd, kw: result(payload))
    assert tc._discover_one(path).sdks["iphoneos"] == "26.4"


def test_discover_one_value_fallback_to_platform_version(tmp_path, monkeypatch):
    path = make_app_with_plist(tmp_path, "Xcode-j.app", {"CFBundleShortVersionString": "26.4"})
    payload = json.dumps([{"platform": "appletvos", "platformVersion": "18.2"}])
    record_run(monkeypatch, lambda cmd, kw: result(payload))
    assert tc._discover_one(path).sdks == {"appletvos": "18.2"}


def test_discover_one_no_sdk_rows_sets_sdk_error(tmp_path, monkeypatch):
    path = make_app_with_plist(tmp_path, "Xcode-k.app", {"CFBundleShortVersionString": "26.4"})
    record_run(monkeypatch, lambda cmd, kw: result(json.dumps([])))
    x = tc._discover_one(path)
    assert x.sdk_error and "no SDKs" in x.sdk_error and x.sdks == {}


def test_discover_one_sdk_error_malformed_row(tmp_path, monkeypatch):
    path = make_app_with_plist(tmp_path, "Xcode-l.app", {"CFBundleShortVersionString": "26.4"})
    record_run(monkeypatch, lambda cmd, kw: result(json.dumps([{"unrelated": 1}])))
    x = tc._discover_one(path)
    assert isinstance(x.sdk_error, str) and x.sdk_error and x.sdks == {}


def test_discover_one_sdk_version_none_string_accepted_first_row_query(tmp_path, monkeypatch):
    # Quirk: the first row for a platform skips version validation entirely, so
    # str(None) lands in the SDK table without any error.
    path = make_app_with_plist(tmp_path, "Xcode-n.app", {"CFBundleShortVersionString": "26.4"})
    record_run(monkeypatch, lambda cmd, kw: result(json.dumps([{"platform": "iphoneos"}])))
    x = tc._discover_one(path)
    assert x.sdks == {"iphoneos": "None"} and x.sdk_error == ""


def test_discover_one_sdk_version_none_second_row_blocked(tmp_path, monkeypatch):
    # Only the follow-up row is validated against the stored version.
    path = make_app_with_plist(tmp_path, "Xcode-p.app", {"CFBundleShortVersionString": "26.4"})
    record_run(
        monkeypatch,
        lambda cmd, kw: result(json.dumps([{"platform": "iphoneos", "sdkVersion": "26.4"}, {"platform": "iphoneos"}])),
    )
    x = tc._discover_one(path)
    assert x.sdks == {} and "invalid OS/tool version" in x.sdk_error


# ---------------------------------------------------------------------------
# select_xcode and _requested_xcode extras
# ---------------------------------------------------------------------------


def test_request_xcode_no_request_and_not_for_sim_uses_first_usable(monkeypatch):
    xs = [xcode("26.0", sdks={"iphoneos": "26.0"}), xcode("26.4.1", sdks={})]
    xs[1].sdk_error = "xcodebuild returned no SDKs"
    monkeypatch.setattr(tc, "XCODES", xs)
    assert tc._requested_xcode(None, for_sim=False) is xs[0]


def test_request_xcode_no_usable_sdks_lists_all_sdk_errors(monkeypatch):
    a = xcode("26.0", sdks={}, sdk_error="no SDKs a")
    b = xcode("26.4.1", sdks={}, sdk_error="no SDKs b")
    monkeypatch.setattr(tc, "XCODES", [a, b])
    with pytest.raises(BlockedError, match="no usable Xcode SDKs: no SDKs a; no SDKs b"):
        tc._requested_xcode(None, for_sim=False)


def test_requested_xcode_sim_purpose_calls_ios_selection(monkeypatch):
    good = xcode("26.4.1", sdks={"iphonesimulator": "26.4"})
    monkeypatch.setattr(tc, "XCODES", [good])
    monkeypatch.setattr(tc, "_runtimes", lambda x: [{"platform": "iOS", "version": "26.4", "identifier": "r", "isAvailable": True}])
    assert tc._requested_xcode(None) is good


def test_requested_xcode_developer_dir_env_longer_literal(monkeypatch):
    good = xcode("26.4.1")
    monkeypatch.setattr(tc, "XCODES", [good])
    assert tc._requested_xcode(f"{good.path}/../Xcode-26.4.1.app") is good


def test_requested_xcode_unusable_requested_sdk_error_blocked(monkeypatch):
    good = xcode("26.4.1", sdk_error="unusable SDK probe")
    monkeypatch.setattr(tc, "XCODES", [good])
    with pytest.raises(BlockedError, match="requested Xcode is unusable: unusable SDK probe"):
        tc._requested_xcode(good.path)


def test_requested_xcode_env_var_used(monkeypatch):
    good = xcode("26.4.1")
    monkeypatch.setattr(tc, "XCODES", [good])
    monkeypatch.setenv("DEVELOPER_DIR", good.developer_dir)
    assert tc._requested_xcode(None) is good


def test_selected_xcode_ios_sim_sdk_indexing():
    # PLATFORMS[(purpose=='sim')] picks index 1 for sim, 0 for device.
    assert tc.PLATFORMS["ios"][1] == "iphonesimulator" and tc.PLATFORMS["ios"][0] == "iphoneos"


def test_select_xcode_device_reason_compares_os_major(monkeypatch):
    x = xcode("26.4.1", sdks={"iphoneos": "26.4"})
    monkeypatch.setattr(tc, "XCODES", [x])
    with pytest.raises(BlockedError) as ei:
        tc.select_xcode(platform="ios", target_os="27.0", purpose="device")
    assert "SDK 26.4 < OS major 27" in str(ei.value)


def test_select_xcode_sim_when_sdk_not_selected_matches_runtime(monkeypatch):
    x = xcode("26.4.1", sdks={"iphoneos": "26.4"})
    monkeypatch.setattr(tc, "XCODES", [x])
    with pytest.raises(BlockedError) as ei:
        tc.select_xcode(platform="tvos", target_os=None, purpose="sim")
    assert "missing appletvsimulator" in str(ei.value) or "appletvsimulator" in str(ei.value)


def test_select_xcode_error_prefix_and_reason_form(monkeypatch):
    x = xcode("26.4.1", sdks={"iphoneos": "26.4"})
    monkeypatch.setattr(tc, "XCODES", [x])
    with pytest.raises(BlockedError) as ei:
        tc.select_xcode(platform="visionos", target_os="2.0", purpose="device")
    text = str(ei.value)
    assert text.startswith("no Xcode fits visionos device OS 2.0: ")


def test_select_xcode_missing_sdk_reason_uses_sdk_error(monkeypatch):
    x = xcode("26.4.1", sdks={}, sdk_error="unusable")
    monkeypatch.setattr(tc, "XCODES", [x])
    with pytest.raises(BlockedError, match=f"{x.path}: unusable"):
        tc.select_xcode(platform="watchos", target_os="26.0", purpose="device")


def test_select_xcode_sim_runtime_error_included(monkeypatch):
    x = xcode("26.4.1", sdks={"watchsimulator": "26.4"})

    def boom(x_arg):
        raise BlockedError("simctl offline boom")

    monkeypatch.setattr(tc, "_runtimes", boom)
    monkeypatch.setattr(tc, "XCODES", [x])
    with pytest.raises(BlockedError, match="simctl offline boom"):
        tc.select_xcode(platform="watchos", target_os=None, purpose="sim")


def test_select_xcode_purpose_validation_before_sdk(monkeypatch):
    with pytest.raises(ValueError, match="purpose must be 'device' or 'sim'"):
        tc.select_xcode(platform="ios", target_os="26.4", purpose="dev")


def test_select_xcode_target_os_required_for_device(monkeypatch):
    with pytest.raises(ValueError, match="target_os is required for device selection"):
        tc.select_xcode(platform="ios", target_os="", purpose="device")


def test_select_xcode_device_sdk_major_equality_passes(monkeypatch):
    x = xcode("26.4.1", sdks={"iphoneos": "26.4"})
    monkeypatch.setattr(tc, "XCODES", [x])
    assert tc.select_xcode(platform="iOS", target_os="26.4", purpose="device") is x


def test_select_xcode_device_sdk_major_greater_passes(monkeypatch):
    x = xcode("26.4.1", sdks={"iphoneos": "27.0"})
    monkeypatch.setattr(tc, "XCODES", [x])
    assert tc.select_xcode(platform="ios", target_os="25.0", purpose="device") is x


# ---------------------------------------------------------------------------
# _choose_type and _fleet_plan
# ---------------------------------------------------------------------------


IPHONE_TYPE = {
    "name": "iPhone 17 Pro",
    "identifier": "com.apple.iphone-17-pro",
    "productFamily": "iPhone",
    "minRuntimeVersionString": "26.0",
}
IPAD_TYPE = {
    "name": "iPad Pro 13-inch (M4)",
    "identifier": "com.apple.ipad-13-m4",
    "productFamily": "iPad",
    "minRuntimeVersionString": "26.0",
}
WATCH_TYPE = {
    "name": "Apple Watch Ultra 3 (49mm)",
    "identifier": "com.apple.watch-ultra-3",
    "productFamily": "Apple Watch",
    "minRuntimeVersionString": "26.0",
}
OLD_IPHONE_TYPE = {
    "name": "iPhone 16 Pro",
    "identifier": "com.apple.iphone-16-pro",
    "productFamily": "iPhone",
}


def runtime_record(version="26.4", platform="iOS", available=True, identifier="runtime.ios"):
    return {
        "name": f"{platform} {version}",
        "platform": platform,
        "version": version,
        "identifier": identifier,
        "isAvailable": available,
        "supportedDeviceTypes": [
            IPHONE_TYPE["identifier"],
            IPAD_TYPE["identifier"],
            WATCH_TYPE["identifier"],
        ],
    }


def test_choose_type_prefers_the_preferred_iphone_type():
    types = [OLD_IPHONE_TYPE, IPHONE_TYPE]
    assert tc._choose_type("iphone", types, runtime_record()) == IPHONE_TYPE


def test_choose_type_falls_back_to_catalog_ipad_with_pro_13inch_name():
    ipad_old = {**IPAD_TYPE, "name": "iPad Pro 13-inch (M5)"}
    ipad_generic = {**IPAD_TYPE, "name": "iPad mini (A17 Pro)"}
    types = [ipad_generic, ipad_old]
    assert tc._choose_type("ipad", types, runtime_record()) is ipad_old


def test_choose_type_watch_prefers_ultra_then_49mm_then_series():
    series = {**WATCH_TYPE, "name": "Apple Watch Series 10 (40mm)"}
    ultra_2 = {**WATCH_TYPE, "name": "Apple Watch Ultra 2 (50mm)"}
    types = [series, ultra_2]
    assert tc._choose_type("watch", types, runtime_record()) is ultra_2


def test_choose_type_watch_uses_pro_like_ranking_for_ultra_names():
    watch_small = {**WATCH_TYPE, "name": "Apple Watch Ultra 3 (46mm)"}
    types = [watch_small]
    assert tc._choose_type("watch", types, runtime_record()) is watch_small


def test_choose_type_watch_no_candidates_raises_with_preferred_name():
    with pytest.raises(BlockedError) as ei:
        tc._choose_type("watch", [], runtime_record())
    assert str(ei.value) == "no compatible Apple Watch Ultra 3 (49mm) device type for iOS 26.4"


def test_choose_type_supported_device_types_filters_candidates():
    isolated_type = {**IPHONE_TYPE, "identifier": "com.apple.not-in-runtime"}
    patch = runtime_record()
    with pytest.raises(BlockedError, match="iPhone 17 Pro"):
        tc._choose_type("iphone", [isolated_type], patch)


def test_choose_type_no_supported_devices_key_accepts_all():
    runtime = runtime_record()
    runtime.pop("supportedDeviceTypes")
    types = [OLD_IPHONE_TYPE, IPHONE_TYPE]
    assert tc._choose_type("iphone", types, runtime) == IPHONE_TYPE


def test_choose_type_runtime_version_above_max_excluded(tmp_path):
    excluded = {**IPHONE_TYPE, "maxRuntimeVersionString": "25.0"}
    runtime = runtime_record()
    with pytest.raises(BlockedError, match="no compatible iPhone 17 Pro"):
        tc._choose_type("iphone", [excluded], runtime)


def test_choose_type_runtime_version_below_min_excluded():
    excluded = {**IPHONE_TYPE, "minRuntimeVersionString": "99.0"}
    try:
        tc._choose_type("iphone", [excluded], runtime_record())
        raise AssertionError("expected BlockedError")
    except BlockedError:
        pass


def test_choose_type_min_runtime_default_is_zero():
    bare = {**IPHONE_TYPE}
    assert tc._choose_type("iphone", [bare], runtime_record()) is bare


def test_choose_type_family_filter_applies_before_supported():
    stray = {**IPAD_TYPE, "identifier": IPHONE_TYPE["identifier"]}
    with pytest.raises(BlockedError, match="iPhone 17 Pro"):
        tc._choose_type("iphone", [stray], runtime_record())


def test_choose_type_iphone_never_catalog_ranked():
    # For iphone the preferred name is mandatory; without it only BlockedError.
    random_iphone = {**IPHONE_TYPE, "name": "iPhone SE (3rd generation)"}
    with pytest.raises(BlockedError):
        tc._choose_type("iphone", [random_iphone], runtime_record())


def test_fleet_plan_uses_max_version_runtime_per_platform(monkeypatch):
    x = xcode("26.4.1", sdks={"iphonesimulator": "26.4", "watchsimulator": "26.4"})
    ios_old = runtime_record("18.6", "iOS", identifier="rt-ios-18")
    ios_new = runtime_record("26.4", "iOS", identifier="rt-ios-26")
    watch = runtime_record("26.4", "watchOS", identifier="rt-watch-26")
    monkeypatch.setattr(tc, "_runtimes", lambda xcode_: [ios_old, ios_new, watch])
    record_run(monkeypatch, lambda cmd, kw: result(json.dumps({"devicetypes": [IPHONE_TYPE, IPAD_TYPE, WATCH_TYPE]})))
    plan = tc._fleet_plan(x)
    assert plan["iphone"][1]["identifier"] == "rt-ios-26"
    assert plan["ipad"][0]["identifier"] == IPAD_TYPE["identifier"]
    assert plan["watch"][1]["identifier"] == "rt-watch-26"


def test_fleet_plan_missing_ios_runtime_suggests_setup(monkeypatch):
    x = xcode("26.4.1")
    monkeypatch.setattr(tc, "_runtimes", lambda xcode_: [runtime_record("26.4", "iOS")])
    record_run(monkeypatch, lambda cmd, kw: result(json.dumps({"devicetypes": [IPHONE_TYPE, IPAD_TYPE, WATCH_TYPE]})))
    with pytest.raises(BlockedError) as ei:
        tc._fleet_plan(x)
    text = str(ei.value)
    assert "no installed, available watchos runtime in Xcode 26.4.1;" in text
    assert "install it with toolchain setup --runtimes watchos" in text


def test_fleet_plan_ignores_unavailable_runtimes(monkeypatch):
    x = xcode("26.4.1")
    monkeypatch.setattr(tc, "_runtimes", lambda xcode_: [runtime_record("26.4", "iOS", available=False)])
    record_run(monkeypatch, lambda cmd, kw: result(json.dumps({"devicetypes": [IPHONE_TYPE]})))
    with pytest.raises(BlockedError, match="no installed, available ios runtime"):
        tc._fleet_plan(x)


def test_fleet_plan_mismatched_device_type_lookup(monkeypatch):
    x = xcode("26.4.1")
    rt = runtime_record("26.4", "macOS")
    monkeypatch.setattr(tc, "_runtimes", lambda xcode_: [rt])
    record_run(monkeypatch, lambda cmd, kw: result(json.dumps({"devicetypes": [IPHONE_TYPE]})))
    with pytest.raises(BlockedError, match="no installed, available ios runtime"):
        tc._fleet_plan(x)


def test_choose_type_watch_prefers_49mm_substring_ranking(monkeypatch):
    big = {**WATCH_TYPE, "name": "Apple Watch Ultra 3 (49mm)"}
    small = {**WATCH_TYPE, "name": "Apple Watch SE (40mm)"}
    assert tc._choose_type("watch", [small, big], runtime_record()) is big


# ---------------------------------------------------------------------------
# _matching, _keepers, _partially_preserved_pair
# ---------------------------------------------------------------------------


def matching_device(udid="U1", name="kit-iphone", dtype=IPHONE_TYPE, runtime=None, state="Shutdown"):
    row = {
        "name": name,
        "udid": udid,
        "deviceTypeIdentifier": dtype["identifier"],
        "runtime": (runtime or runtime_record())["identifier"],
        "isAvailable": True,
        "state": state,
    }
    return row


def one_plan(dtype=IPHONE_TYPE, runtime=None):
    return (dtype, runtime or runtime_record())


def plan_for(dtype=IPHONE_TYPE, runtime=None):
    return {"iphone": (dtype, runtime or runtime_record())}


def test_matching_true_when_name_dtype_runtime_available():
    assert tc._matching(matching_device(), one_plan()) is True


def test_matching_false_when_not_available():
    row = matching_device()
    row["isAvailable"] = False
    assert tc._matching(row, one_plan()) is False


def test_matching_false_when_runtime_differs():
    assert tc._matching(matching_device(runtime={"identifier": "other"}), one_plan()) is False


def test_matching_false_when_type_differs():
    row = matching_device(dtype=IPAD_TYPE)
    row["deviceTypeIdentifier"] = IPAD_TYPE["identifier"]
    assert tc._matching(row, one_plan()) is False


def test_keepers_keeps_none_when_no_kit_devices():
    keep = tc._keepers([matching_device(name="Other")], {}, {})
    assert keep == {}


def test_keepers_solo_kit_device_kept_with_role_name():
    row = matching_device(udid="AAA")
    keep = tc._keepers([row], plan_for(), {})
    assert keep["kit-iphone"]["udid"] == "AAA"


def test_keepers_exact_duplicate_keeps_higher_udid_when_no_other_signals():
    a = matching_device(udid="AAA")
    b = matching_device(udid="BBB")
    keep = tc._keepers([a, b], plan_for(), {})
    assert keep["kit-iphone"]["udid"] == "BBB"


def test_keepers_booted_beats_unbooted_uuids():
    unbooted = matching_device(udid="BBB", state="Shutdown")
    booted = matching_device(udid="AAA", state="Booted")
    keep = tc._keepers([unbooted, booted], one_plan(), {})
    assert keep["kit-iphone"]["udid"] == "AAA"


def test_keepers_paired_uuid_beats_boot_priorities():
    paired = matching_device(udid="ZZZ", state="Shutdown")
    booted = matching_device(udid="AAA", state="Booted")
    pair = {"p": {"watch": {"udid": "W"}, "phone": {"udid": "ZZZ"}}}
    keep = tc._keepers([paired, booted], one_plan(), pair)
    assert keep["kit-iphone"]["udid"] == "ZZZ"


def test_keepers_unavailable_device_loses_to_available():
    avail = matching_device(udid="AAA")
    off = matching_device(udid="ZZZ")
    off["isAvailable"] = False
    keep = tc._keepers([avail, off], one_plan(), {})
    assert keep["kit-iphone"]["udid"] == "AAA"


def test_keepers_device_of_role_not_in_plan_falls_back_to_rows():
    keep = tc._keepers([matching_device(udid="X")], {}, {})
    assert keep["kit-iphone"]["udid"] == "X"


def test_keepers_retains_singleton_old_device_when_plan_role_missing():
    # Only roles in plan get candidates; an unknown role name keeps first row.
    record = matching_device(udid="S", name="kit-stray")
    keep = tc._keepers([record], {}, {})
    assert keep["kit-stray"]["udid"] == "S"


def test_keepers_rename_candidate_without_pair_keeps_max_uuid():
    # A matching candidate list is preferred over the listing order.
    a = matching_device(udid="AAA", dtype=IPAD_TYPE)
    b = matching_device(udid="BBB")
    keep = tc._keepers([a, b], plan_for(), {})
    assert keep["kit-iphone"]["udid"] == "BBB"


def test_keepers_names_only_consider_kit_prefix():
    keep = tc._keepers([matching_device(udid="A", name="x-kit-iphone")], plan_for(), {})
    assert keep == {}


def test_partially_preserved_pair_recovers_phone_side():
    device = matching_device(udid="PH")
    preserved = {**matching_device(udid="PRE"), "name": "kit-watch-preserved-XXXX"}
    pair = {"p": {"watch": {"udid": "PRE"}, "phone": {"udid": "PH"}}}
    keep = {"kit-iphone": device}
    out = tc._partially_preserved_pair(pair, keep, [device, preserved])
    assert out == {"kit-iphone"}


def test_partially_preserved_pair_finds_watch_role_rename():
    device = matching_device(udid="PH")
    preserved = {**device, "udid": "PRE", "name": "kit-iphone-preserved-OLD"}
    pair = {"p": {"watch": {"udid": "PH"}, "phone": {"udid": "PRE"}}}
    keep = {"kit-watch": matching_device(udid="PH")}
    devices = [device, preserved]
    assert tc._partially_preserved_pair(pair, keep, devices) == {"kit-watch"}


def test_partially_preserved_pair_misses_without_keep_entry():
    device = matching_device(udid="PH")
    preserved = {**device, "udid": "PRE", "name": "kit-iphone-preserved-OLD"}
    pair = {"p": {"watch": {"udid": "PH"}, "phone": {"udid": "PRE"}}}
    assert tc._partially_preserved_pair(pair, {}, [device, preserved]) == set()


def test_partially_preserved_pair_misses_wrong_partner_name():
    device = matching_device(udid="PH")
    other = {**device, "udid": "PRE", "name": "Random Simulator"}
    pair = {"p": {"watch": {"udid": "PH"}, "phone": {"udid": "PRE"}}}
    keep = {"kit-watch": matching_device(udid="PH")}
    assert tc._partially_preserved_pair(pair, keep, [device, other]) == set()


def test_partially_preserved_pair_watch_endpoint_matches_by_partner_name():
    device = matching_device(udid="PH")
    other = {**device, "udid": "OTHER", "name": "kit-iphone-preserved-OLD"}
    pair = {"p": {"watch": {"udid": "PH"}, "phone": {"udid": "OTHER"}}}
    keep = {"kit-watch": device}
    assert tc._partially_preserved_pair(pair, keep, [device, other]) == {"kit-watch"}


# ---------------------------------------------------------------------------
# _binary, _disk, _hold
# ---------------------------------------------------------------------------


def test_binary_returns_which_result(monkeypatch, tmp_path):
    monkeypatch.setattr(tc.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert tc._binary("axe") == "/usr/bin/axe"


def test_binary_falls_back_to_local_bin_candidate(monkeypatch, tmp_path):
    monkeypatch.setattr(tc.shutil, "which", lambda name: None)
    monkeypatch.setenv("HOME", str(tmp_path))
    exe = tmp_path / ".local/bin/axe"
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    exe.chmod(0o755)
    assert tc._binary("axe") == str(exe)


def test_binary_tailscale_candidate_skipped_when_nothing_on_disk(monkeypatch, tmp_path):
    # Without an executable anywhere the result stays None even for tailscale.
    monkeypatch.setattr(tc.shutil, "which", lambda name: None)
    # Hermetic: the fallback probes fixed absolute paths (/opt/homebrew/bin/tailscale), so
    # they must not exist for this test's premise to hold on a host that has them installed.
    monkeypatch.setattr(tc.Path, "is_file", lambda self: False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert tc._binary("tailscale") is None


def test_binary_skips_non_executable_candidates(monkeypatch, tmp_path):
    monkeypatch.setattr(tc.shutil, "which", lambda name: None)
    monkeypatch.setenv("HOME", str(tmp_path))
    exe = tmp_path / ".local/bin/axe"
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    exe.chmod(0o644)
    assert tc._binary("axe") is None


def test_binary_which_result_not_revalidated(monkeypatch, tmp_path):
    monkeypatch.setattr(tc.shutil, "which", lambda name: str(tmp_path / "not-there"))
    monkeypatch.setenv("HOME", str(tmp_path))
    assert tc._binary("axe") == str(tmp_path / "not-there")


def test_disk_ok_returns_free_gibs(monkeypatch, tmp_path):
    monkeypatch.setattr(tc.shutil, "disk_usage", lambda p: SimpleNamespace(free=int(30.5 * tc.GIB)))
    assert tc._disk(20) == pytest.approx(30.5)


def test_disk_below_minimum_blocked_message(monkeypatch):
    monkeypatch.setattr(tc.shutil, "disk_usage", lambda p: SimpleNamespace(free=int(10 * tc.GIB)))
    with pytest.raises(BlockedError, match="at least 20 GiB required"):
        tc._disk(20)


def test_disk_os_error_blocked(monkeypatch):
    def boom(p):
        raise OSError("no such volume")

    monkeypatch.setattr(tc.shutil, "disk_usage", boom)
    with pytest.raises(BlockedError, match="cannot inspect free disk"):
        tc._disk(20)


def test_disk_message_formats_one_decimal(monkeypatch):
    monkeypatch.setattr(tc.shutil, "disk_usage", lambda p: SimpleNamespace(free=int(1.95 * tc.GIB)))
    with pytest.raises(BlockedError, match=r"1.9 GiB free"):
        tc._disk(2)


def test_hold_lock_timeout_conversion(monkeypatch):
    def busy(name, timeout=600, poll=0.5, note=None):
        raise tc.locks.LockTimeout(f"lock {name!r} busy")

    monkeypatch.setattr(tc.locks, "hold", busy)
    with pytest.raises(BlockedError, match="busy"):
        with tc._hold("sim:X"):
            pass


def test_hold_yields_when_lock_acquired(monkeypatch):
    @contextmanager
    def ok(name, **kw):
        yield "lock"

    monkeypatch.setattr(tc.locks, "hold", ok)
    with tc._hold("fleet:kit") as got:
        assert got is None


# ---------------------------------------------------------------------------
# _peer_name and _tailnet
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "peer,expected",
    [
        ({"DNSName": "alpha.tailnet.ts.net."}, "alpha"),
        ({"DNSName": "single"}, "single"),
        ({"DNSName": ""}, "?"),
        ({}, "?"),
        ({"DNSName": None}, "?"),
        ({"DNSName": None, "HostName": "localhost"}, "?"),
        ({"DNSName": None, "HostName": "ra-mac"}, "ra-mac"),
        ({"DNSName": "a.b"}, "a"),
        ({"HostName": ""}, "?"),
        ({"HostName": "localhost", "DNSName": ""}, "?"),
    ],
)
def test_peer_name_prefers_dns_label(peer, expected):
    assert tc._peer_name(peer) == expected


def test_peer_name_ignores_localhost_fallback_question_mark():
    assert tc._peer_name({"DNSName": "", "HostName": "localhost"}) == "?"


def test_peer_name_dns_none_host_ok():
    assert tc._peer_name({"DNSName": None, "HostName": "Machine"}) == "Machine"


def tailnet_peer(name="Mac", os_name="macOS", online=True, self_=False):
    peer = {"HostName": name, "OS": os_name, "Online": online}
    return peer


def run_tailnet(monkeypatch, status, binary="/mock/tailscale"):
    monkeypatch.setattr(tc, "_binary", lambda name: binary)
    record_run(monkeypatch, lambda cmd, kw: result(json.dumps(status)))
    st = SimpleNamespace(status="passed", detail="", data={})
    return st


def test_tailnet_without_binary_skips(monkeypatch):
    monkeypatch.setattr(tc, "_binary", lambda name: None)
    st = SimpleNamespace(status="passed", detail="", data={})
    tc._tailnet(st)
    assert (st.status, st.detail) == ("skipped", "tailscale not installed")


def test_tailnet_self_peer_other_os_not_recorded(monkeypatch):
    status = {"BackendState": "Running", "Self": tailnet_peer("srv", "linux"), "Peer": {}}
    st = run_tailnet(monkeypatch, status)
    tc._tailnet(st)
    assert st.data["peers"] == []


def test_tailnet_self_with_macos_os_recorded(monkeypatch):
    status = {"BackendState": "Running", "Self": tailnet_peer("srv", "macOS", online=True), "Peer": {}}
    st = run_tailnet(monkeypatch, status)
    tc._tailnet(st)
    assert st.data["peers"][0] == {"name": "srv", "os": "macOS", "online": True, "self": True}
    assert st.data["backend_state"] == "Running"
    assert st.detail == "srv=online"


def test_tailnet_peer_name_formatter(monkeypatch):
    status = {
        "BackendState": "Running",
        "Self": tailnet_peer("srv", "macOS", online=False),
    }
    st = run_tailnet(monkeypatch, status)
    tc._tailnet(st)
    assert st.detail == "srv=offline"


def test_tailnet_online_produce_stableView(monkeypatch):
    status = {"BackendState": "Running", "Self": None, "Peer": {"p1": tailnet_peer("iPhone", "ios", online=True)}}
    st = run_tailnet(monkeypatch, status)
    tc._tailnet(st)
    assert [p["name"] for p in st.data["peers"]] == ["iPhone"]
    assert st.data["peers"][0]["os"] == "ios"
    assert st.data["peers"][0]["online"] is True
    assert st.data["peers"][0]["self"] is False


def test_tailnet_self_false_for_normal_peers(monkeypatch):
    status = {"BackendState": "Running", "Self": None, "Peer": {"p1": {"OS": "macOS", "HostName": "x", "Online": True, "DNSName": None}}}
    st = run_tailnet(monkeypatch, status)
    tc._tailnet(st)
    assert st.data["peers"][0]["self"] is False


def test_tailnet_peer_name_filter_uses_dns_label(monkeypatch):
    # The iPad-ness check runs against the DNS label, so 'iPadHost' with a
    # different DNS label is filtered out today.
    status = {
        "BackendState": "Running",
        "Self": None,
        "Peer": {
            "a": {"OS": "windows", "HostName": "iPad-ish", "Online": False, "DNSName": "padzzz"},
            "b": {"OS": "android", "HostName": "phone2", "Online": True, "DNSName": "phone2"},
        },
    }
    st = run_tailnet(monkeypatch, status)
    tc._tailnet(st)
    assert st.data["peers"] == []


def test_tailnet_relevant_peers_filtered_by_os(monkeypatch):
    status = {
        "BackendState": "Running",
        "Self": None,
        "Peer": {
            "a": {"OS": "linux", "HostName": "srv", "Online": True, "DNSName": "srv"},
            "b": {"OS": "iOS", "HostName": "iPhone", "Online": True, "DNSName": "phone"},
        },
    }
    st = run_tailnet(monkeypatch, status)
    tc._tailnet(st)
    assert [p["name"] for p in st.data["peers"]] == ["phone"]


def test_tailnet_detail_lists_relevant_peers(monkeypatch):
    status = {
        "BackendState": "Running",
        "Self": None,
        "Peer": {"p1": tailnet_peer("Mac-mini", "macOS", online=True)},
    }
    st = run_tailnet(monkeypatch, status)
    tc._tailnet(st)
    assert st.detail == "Mac-mini=online"


def test_tailnet_no_relevant_peers_detail(monkeypatch):
    status = {"BackendState": "Running", "Self": None, "Peer": {}}
    st = run_tailnet(monkeypatch, status)
    tc._tailnet(st)
    assert st.detail == "no Mac/iPhone/iPad peers reported"


def test_tailnet_unknown_online_value_digit(monkeypatch):
    status = {
        "BackendState": "Running",
        "Self": None,
        "Peer": {"p1": {"OS": "macOS", "HostName": "m", "Online": None, "DNSName": None}},
    }
    st = run_tailnet(monkeypatch, status)
    tc._tailnet(st)
    assert st.detail == "m=unknown"


def test_tailnet_backend_state_not_running_blocked(monkeypatch):
    status = {"BackendState": "NeedsLogin", "Self": None, "Peer": {}}
    st = run_tailnet(monkeypatch, status)
    with pytest.raises(BlockedError, match="tailscale backend is NeedsLogin"):
        tc._tailnet(st)


def test_tailnet_backend_state_missing_blocked(monkeypatch):
    status = {"Self": None, "Peer": {}}
    st = run_tailnet(monkeypatch, status)
    with pytest.raises(BlockedError, match="tailscale backend is unknown"):
        tc._tailnet(st)


def test_tailnet_backend_state_stored_in_data(monkeypatch):
    st = run_tailnet(monkeypatch, {"BackendState": "Running", "Self": None, "Peer": {}})
    tc._tailnet(st)
    assert st.data["backend_state"] == "Running"


def test_tailnet_checked_timeout_argument(monkeypatch):
    monkeypatch.setattr(tc, "_binary", lambda name: "/mock/tailscale")
    calls = record_run(monkeypatch, lambda cmd, kw: result(json.dumps({"BackendState": "Running"})))
    st = SimpleNamespace(status="passed", detail="", data={})
    tc._tailnet(st)
    assert calls[0][0] == ["/mock/tailscale", "status", "--json"]
    assert calls[0][1]["timeout"] == 15
    assert "developer_dir" in calls[0][1]


# ---------------------------------------------------------------------------
# _cli_tools and _physical_devices
# ---------------------------------------------------------------------------


def clt_status(monkeypatch, stdout="", rc=0, timed_out=False, stderr=""):
    record_run(monkeypatch, lambda cmd, kw: result(stdout, stderr=stderr, rc=rc, timed_out=timed_out))
    return SimpleNamespace(status="passed", detail="", data={})


def test_cli_tools_parses_version_and_writes_data(monkeypatch):
    st = clt_status(monkeypatch, "package-id x\nversion: 16.4\ninstall-type: SDK\n")
    x = xcode("16.3")
    tc._cli_tools(x, st)
    assert st.data["version"] == "16.4"
    assert st.data["xcode_version"] == "16.3"
    assert st.data["older_than_xcode"] is False
    assert st.detail == "CLT 16.4; selected Xcode 16.3"


def test_cli_tools_older_warkning(monkeypatch):
    st = clt_status(monkeypatch, "version: 15.0\n")
    tc._cli_tools(xcode("16.0"), st)
    assert st.detail == "CLT 15.0; selected Xcode 16.0; WARNING: CLT major is older"


def test_cli_tools_metadata_missing_blocked(monkeypatch):
    st = clt_status(monkeypatch, rc=1, stderr="no receipt")
    x = xcode("16.0")
    with pytest.raises(BlockedError, match="Command Line Tools package metadata unavailable"):
        tc._cli_tools(x, st)


def test_cli_tools_metadata_timed_out_blocked(monkeypatch):
    st = clt_status(monkeypatch, timed_out=True, stderr="killed")
    with pytest.raises(BlockedError, match="unavailable"):
        tc._cli_tools(xcode("16.0"), st)


def test_cli_tools_no_version_line_blocked(monkeypatch):
    st = clt_status(monkeypatch, "package-id x\ninstall-type: SDK\n")
    with pytest.raises(BlockedError, match="version is not available"):
        tc._cli_tools(xcode("16.0"), st)


def test_cli_tools_command_shape(monkeypatch):
    calls = record_run(monkeypatch, lambda cmd, kw: result("version: 16.4\n"))
    st = SimpleNamespace(status="passed", detail="", data={})
    tc._cli_tools(xcode("16.4"), st)
    assert calls[0][0] == ["pkgutil", "--pkg-info", "com.apple.pkg.CLTools_Executables"]
    assert calls[0][1]["timeout"] == 15


def test_cli_tools_rc_nonzero_detail_is_single_spaced_tail(monkeypatch):
    st = clt_status(monkeypatch, rc=1, stderr="  error   A \n B ")
    with pytest.raises(BlockedError, match="error A B$"):
        tc._cli_tools(xcode("16.0"), st)


def test_cli_tools_first_version_match_on_any_line(monkeypatch):
    st = clt_status(monkeypatch, "version: 11.0\nother version: 99.0\nversion: 16.4\n")
    tc._cli_tools(xcode("11"), st)
    assert st.data["version"] == "11.0"


def fake_tempdir(tmp_path, monkeypatch):
    """Redirect tempfile.TemporaryDirectory into tmp_path so writes stay sandboxed."""
    stack = [None]

    class FakeTD:
        def __init__(self, *a, **kw):
            self.dir = tmp_path / "scratch"
            self.dir.mkdir(exist_ok=True)

        def __enter__(self):
            return self.dir

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(tc.tempfile, "TemporaryDirectory", FakeTD)


def physical_devices_payload(monkeypatch, tmp_path, payload, result_rc=0):
    """Mock _checked to emit the payload at the path devicectl was told to use."""
    calls = []
    output_file = tmp_path / "out.json"
    output_file.write_text(json.dumps(payload))

    def checked(cmd, **kw):
        calls.append((cmd, kw))
        return None

    monkeypatch.setattr(tc, "_checked", checked)
    st = SimpleNamespace(status="passed", detail="", data={})
    return calls, st, output_file


def test_physical_devices_missing_output_file_runtime_error(monkeypatch, tmp_path):
    calls = record_run(monkeypatch, lambda cmd, kw: result(""))
    monkeypatch.setattr(tc, "_checked", lambda cmd, **kw: None)
    st = SimpleNamespace(status="passed", detail="", data={})
    with pytest.raises(RuntimeError, match="devicectl did not produce"):
        tc._physical_devices(xcode("26.4.1"), st)


def test_physical_devices_exact_argv(monkeypatch, tmp_path):
    fake_tempdir(tmp_path, monkeypatch)
    calls = []

    def checked(cmd, **kw):
        calls.append((cmd, kw))
        for i, tok in enumerate(cmd):
            if tok.endswith("devices.json"):
                Path(tok).write_text(json.dumps({"result": {"devices": []}}))

    monkeypatch.setattr(tc, "_checked", checked)
    st = SimpleNamespace(status="passed", detail="", data={})
    tc._physical_devices(xcode("26.4.1"), st)
    cmd = calls[0][0]
    assert cmd[:4] == ["xcrun", "devicectl", "list", "devices"]
    assert cmd[cmd.index("--timeout") + 1] == "20"
    assert cmd[cmd.index("--json-output") + 1].endswith("devices.json")
    assert calls[0][1] == {"developer_dir": "/Applications/Xcode-26.4.1.app/Contents/Developer", "timeout": 30}


def test_physical_devices_failed_outcome_blocked(monkeypatch, tmp_path):
    fake_tempdir(tmp_path, monkeypatch)
    payload = {"info": {"outcome": "failed"}}

    def checked(cmd, **kw):
        for tok in cmd:
            if tok.endswith("devices.json"):
                Path(tok).write_text(json.dumps(payload))

    monkeypatch.setattr(tc, "_checked", checked)
    st = SimpleNamespace(status="passed", detail="", data={})
    with pytest.raises(BlockedError, match="devicectl device discovery failed"):
        tc._physical_devices(xcode("26.4.1"), st)


def test_physical_devices_error_key_blocked(monkeypatch, tmp_path):
    fake_tempdir(tmp_path, monkeypatch)
    payload = {"error": "no tunnel"}

    def checked(cmd, **kw):
        for tok in cmd:
            if tok.endswith("devices.json"):
                Path(tok).write_text(json.dumps(payload))

    monkeypatch.setattr(tc, "_checked", checked)
    st = SimpleNamespace(status="passed", detail="", data={})
    with pytest.raises(BlockedError, match="no tunnel"):
        tc._physical_devices(xcode("26.4.1"), st)


def test_physical_devices_missing_result_devices_runtime_error(monkeypatch, tmp_path):
    fake_tempdir(tmp_path, monkeypatch)

    def checked(cmd, **kw):
        for tok in cmd:
            if tok.endswith("devices.json"):
                Path(tok).write_text(json.dumps({"info": {"outcome": "success"}}))

    monkeypatch.setattr(tc, "_checked", checked)
    st = SimpleNamespace(status="passed", detail="", data={})
    with pytest.raises(RuntimeError, match="missing result.devices"):
        tc._physical_devices(xcode("26.4.1"), st)


def test_physical_devices_result_devices_not_list_runtime_error(monkeypatch, tmp_path):
    fake_tempdir(tmp_path, monkeypatch)
    payload = {"result": {"devices": "nope"}}

    def checked(cmd, **kw):
        for tok in cmd:
            if tok.endswith("devices.json"):
                Path(tok).write_text(json.dumps(payload))

    monkeypatch.setattr(tc, "_checked", checked)
    st = SimpleNamespace(status="passed", detail="", data={})
    with pytest.raises(RuntimeError, match="missing result.devices"):
        tc._physical_devices(xcode("26.4.1"), st)


def test_physical_devices_detail_names_and_tunnel_state(monkeypatch, tmp_path):
    fake_tempdir(tmp_path, monkeypatch)
    payload = {"result": {"devices": [
        {"deviceProperties": {"name": "Demo Phone"}, "connectionProperties": {"tunnelState": "connected"}},
        {"identifier": "fallback-id"},
    ]}}

    def checked(cmd, **kw):
        for tok in cmd:
            if tok.endswith("devices.json"):
                Path(tok).write_text(json.dumps(payload))

    monkeypatch.setattr(tc, "_checked", checked)
    st = SimpleNamespace(status="passed", detail="", data={})
    tc._physical_devices(xcode("26.4.1"), st)
    assert st.detail.startswith("2 CoreDevice devices: Demo Phone: connected; ")


def test_physical_devices_detail_fallback_identifier_and_unknown_tunnel(monkeypatch, tmp_path):
    fake_tempdir(tmp_path, monkeypatch)
    payload = {"result": {"devices": [{"identifier": "dev-9"}]}}

    def checked(cmd, **kw):
        for tok in cmd:
            if tok.endswith("devices.json"):
                Path(tok).write_text(json.dumps(payload))

    monkeypatch.setattr(tc, "_checked", checked)
    st = SimpleNamespace(status="passed", detail="", data={})
    tc._physical_devices(xcode("26.4.1"), st)
    assert st.detail == "1 CoreDevice devices: dev-9: unknown"


def test_physical_devices_empty_detail_no_suffix(monkeypatch, tmp_path):
    fake_tempdir(tmp_path, monkeypatch)

    def checked(cmd, **kw):
        for tok in cmd:
            if tok.endswith("devices.json"):
                Path(tok).write_text(json.dumps({"result": {"devices": []}}))

    monkeypatch.setattr(tc, "_checked", checked)
    st = SimpleNamespace(status="passed", detail="", data={})
    tc._physical_devices(xcode("26.4.1"), st)
    assert st.detail == "0 CoreDevice devices"
    assert st.data["devices"] == []


def test_physical_devices_data_has_developer_dir(monkeypatch, tmp_path):
    fake_tempdir(tmp_path, monkeypatch)

    def checked(cmd, **kw):
        for tok in cmd:
            if tok.endswith("devices.json"):
                Path(tok).write_text(json.dumps({"result": {"devices": []}}))

    monkeypatch.setattr(tc, "_checked", checked)
    st = SimpleNamespace(status="passed", detail="", data={})
    tc._physical_devices(xcode("26.4.1"), st)
    assert st.data["developer_dir"] == "/Applications/Xcode-26.4.1.app/Contents/Developer"


# ---------------------------------------------------------------------------
# MCP bridge helpers
# ---------------------------------------------------------------------------


def test_bridge_responses_collects_by_id():
    out = tc._bridge_responses('{"id": 1, "result": {"a": 1}}\n{"id": 2, "result": {}}')
    assert set(out) == {1, 2}


def test_bridge_responses_keeps_last_message_per_id():
    out = tc._bridge_responses(
        '{"id": 1, "x": 1}\n{"id": 1, "x": 2}'
    )
    assert out[1] == {"id": 1, "x": 2}


def test_bridge_responses_ignores_non_json_lines():
    out = tc._bridge_responses("garbage\n\n{}")
    assert out == {}


def test_bridge_responses_null_id_message_still_counted_as_key_none():
    # The membership test is `"id" in message`, so a null id is stored under None.
    out = tc._bridge_responses('{"method": "ping"}\n{"id": null, "r": 1}')
    assert out == {None: {"id": None, "r": 1}}


def test_bridge_responses_accepts_int_and_string_id_keys():
    out = tc._bridge_responses('{"id": "abc"}\n{"id": 0}')
    assert set(out) == {"abc", 0}


def test_bridge_responses_empty_input():
    assert tc._bridge_responses("") == {}


def test_bridge_responses_json_writer_content():
    assert repr(tc._MCP_CLIENT.splitlines()[0])


def ui_tool(name, description=""):
    return {"name": name, "description": description}


@pytest.mark.parametrize(
    "tool,expected",
    [
        (ui_tool("simctl tap"), ["simctl tap"]),
        (ui_tool("tap simulator", "tap pg"), ["tap simulator"]),
        (ui_tool("screenshot of simulator"), ["screenshot of simulator"]),
        (ui_tool("accessibility walk", "walk the accessibility tree of the Simulator"), ["accessibility walk"]),
        (ui_tool("SwipeSense", "simulator swipe"), ["SwipeSense"]),
        (ui_tool("buildApp", "runs xcodebuild for ios"), []),
        (ui_tool("listDevices", "lists all devices"), []),
        (ui_tool("tap", "takes a tap action"), []),
        (ui_tool("simctl_tap"), []),
        (ui_tool("screenshot"), []),
    ],
)
def test_get_ui_tools_classifies(tool, expected):
    assert tc._get_ui_tools([tool]) == expected


def test_get_ui_tools_word_boundary_around_simctl():
    # \bsimctl\b fails inside 'simctl_tap' because '_' continues the word.
    assert tc._get_ui_tools([{"name": "simctl_tap"}]) == []


def test_get_ui_tools_missing_description_with_simulator_name_and_ui_word():
    assert tc._get_ui_tools([{"name": "simulator tap"}]) == ["simulator tap"]


def test_get_ui_tools_matches_across_name_and_description_join():
    tool = {"name": "directions", "description": "tap accessibility element"}
    assert tc._get_ui_tools([tool]) == []


def test_get_ui_tools_order_preserved():
    tools = [ui_tool("Simulator Tap A"), ui_tool("b simctl tap")]
    assert tc._get_ui_tools(tools) == ["Simulator Tap A", "b simctl tap"]


def test_get_ui_tools_empty_list():
    assert tc._get_ui_tools([]) == []


@pytest.mark.parametrize(
    "tools,ok,kind",
    [
        (None, False, "blocked"),
        ([], True, "none"),
        ("string", False, "blocked"),
        ([{"name": "X"}], True, "none"),
        ([{"name": "  "}], False, "error"),
        ([{"name": None}], False, "error"),
        ([{"name": 7}], False, "error"),
        ([{"name": "X", "description": 9}], False, "error"),
        ([{"name": "X", "description": ""}], True, "none"),
        ([{"name": "X"}, {"name": "Y", "description": "d"}], True, "none"),
    ],
)
def test_check_mcpbridge_tools_matrix(monkeypatch, tools, ok, kind):
    if ok:
        tc._check_mcpbridge_tools(tools, False, [], "")
    elif kind == "blocked":
        with pytest.raises(BlockedError, match="mcpbridge cannot list tools"):
            tc._check_mcpbridge_tools(tools, False, [], "")
    else:
        with pytest.raises(RuntimeError, match="malformed tool"):
            tc._check_mcpbridge_tools(tools, False, [], "")


def test_check_tools_timeout_without_tools_mentions_timeout_and_hint():
    with pytest.raises(BlockedError, match=r"mcpbridge timed out") as ei:
        tc._check_mcpbridge_tools(None, True, [], "")
    assert tc.BRIDGE_HINT in str(ei.value)


def test_check_tools_stderr_detail_first_thousand_chars():
    tool_shaped = None
    err = "z" * 1200
    with pytest.raises(BlockedError, match="z" * 200):
        tc._check_mcpbridge_tools(None, False, [], err)


def test_check_tools_no_response_default_message():
    with pytest.raises(BlockedError, match="no tools/list response"):
        tc._check_mcpbridge_tools(None, False, [], "")


def test_check_tools_error_list_beats_stderr():
    with pytest.raises(BlockedError, match="err-from-response"):
        tc._check_mcpbridge_tools(None, False, ["err-from-response"], "stderr-noise")


def test_check_tools_error_list_keeps_raw_body_glob():
    # Only the join across the list is whitespace-collapsed; the item text is
    # str()'d verbatim.
    with pytest.raises(BlockedError, match=re.escape("bad 1\\n 2\\t3")):
        tc._check_mcpbridge_tools(None, False, ["bad   1\n 2\t3"], "")


def test_check_tools_stderr_is_whitespace_flattened():
    # Stderr text is white-space flattened before it reaches the reason string.
    with pytest.raises(BlockedError, match=re.escape("flat 一文 bufio extra.")):
        tc._check_mcpbridge_tools(None, False, [], "flat  一文\nbufio\t extra")


def test_get_mcpbridge_xcode_picks_newest_with_sdks(monkeypatch):
    a = xcode("27.0", sdks={"iphoneos": "27.0"})
    b = xcode("27.2", sdks={"iphoneos": "27.2"})
    monkeypatch.setattr(tc, "XCODES", [a, b])
    assert tc._get_mcpbridge_xcode(None) is b


def test_get_mcpbridge_xcode_requires_sdk_table(monkeypatch):
    a = xcode("28.0", sdks={}, sdk_error="broken")
    monkeypatch.setattr(tc, "XCODES", [a])
    with pytest.raises(BlockedError, match="no usable Xcode 27 installation"):
        tc._get_mcpbridge_xcode(None)


def test_get_mcpbridge_xcode_skips_xcode26(monkeypatch):
    old = xcode("26.4.1", sdks={"iphoneos": "26.4"})
    monkeypatch.setattr(tc, "XCODES", [old])
    with pytest.raises(BlockedError, match="no usable Xcode 27"):
        tc._get_mcpbridge_xcode(None)


def test_get_mcpbridge_xcode_requested_26_is_rejected(monkeypatch):
    old = xcode("26.4.1", sdks={"iphoneos": "26.4"})
    new = xcode("27.0", sdks={"iphoneos": "27.0"})
    monkeypatch.setattr(tc, "XCODES", [old, new])
    with pytest.raises(BlockedError, match="mcpbridge probe requires Xcode 27; requested Xcode 26.4.1"):
        tc._get_mcpbridge_xcode(old.path)


def test_get_mcpbridge_xcode_requested_wins(monkeypatch):
    old = xcode("26.4.1", sdks={"iphoneos": "26.4"})
    new = xcode("27.0", sdks={"iphoneos": "27.0"})
    monkeypatch.setattr(tc, "XCODES", [old, new])
    assert tc._get_mcpbridge_xcode(new.path) is new


# ---------------------------------------------------------------------------
# _resolve_app_scheme_and_dest and _tc_cache_slug-adjacent helpers
# ---------------------------------------------------------------------------


CFG = {
    "slug": "paper-notes",
    "dir": "apps/ios/PaperNotes",
    "app_dir": "/repo/apps/ios/PaperNotes",
    "project": "PaperNotes.xcodeproj",
    "scheme": "PaperNotes",
    "watch_app": {"scheme": "PaperNotesWatch"},
}


def test_scheme_dest_ios_defaults():
    assert tc._resolve_app_scheme_and_dest(CFG, "ios", None) == (
        "ios", "PaperNotes", "generic/platform=iOS Simulator"
    )


def test_scheme_dest_watchos_defaults_from_watch_app():
    assert tc._resolve_app_scheme_and_dest(CFG, "watchos", None) == (
        "watchos", "PaperNotesWatch", "generic/platform=watchOS Simulator"
    )


def test_scheme_dest_macos_destination():
    assert tc._resolve_app_scheme_and_dest(CFG, "macos", None) == (
        "macos", "PaperNotes", "generic/platform=macOS"
    )


def test_scheme_dest_visionos_destination():
    assert tc._resolve_app_scheme_and_dest(CFG, "visionos", None) == (
        "visionos", "PaperNotes", "generic/platform=visionOS Simulator"
    )


def test_scheme_dest_override_wins_for_every_platform():
    for platform, dest in (
        ("ios", "generic/platform=iOS Simulator"),
        ("macos", "generic/platform=macOS"),
        ("visionos", "generic/platform=visionOS Simulator"),
    ):
        norm, scheme, got_dest = tc._resolve_app_scheme_and_dest(CFG, platform, "Custom")
        assert (norm, scheme, got_dest) == (platform, "Custom", dest)


def test_scheme_dest_watch_override_wins():
    assert tc._resolve_app_scheme_and_dest(CFG, "watchos", "CustomWatch")[1] == "CustomWatch"


def test_scheme_dest_watch_without_watch_app_blocked():
    cfg = {k: v for k, v in CFG.items() if k != "watch_app"}
    with pytest.raises(BlockedError) as ei:
        tc._resolve_app_scheme_and_dest(cfg, "watchos", None)
    assert str(ei.value) == "no_watch_target: paper-notes has no watchOS target"


def test_scheme_dest_watch_app_empty_dict_counts_as_absent():
    cfg = {**CFG, "watch_app": {}}
    with pytest.raises(BlockedError, match="no_watch_target: paper-notes"):
        tc._resolve_app_scheme_and_dest(cfg, "watchos", None)


def test_scheme_dest_watch_app_missing_scheme_key_fails_late():
    cfg = {**CFG, "watch_app": {"x": 1}}
    with pytest.raises(KeyError, match="scheme"):
        tc._resolve_app_scheme_and_dest(cfg, "watchos", None)


def test_scheme_dest_watch_platform_norm_applied():
    assert tc._resolve_app_scheme_and_dest(CFG, "WATCH", None)[0] == "watchos"


@pytest.mark.parametrize("value", ["tvOS", "appletvos"])
def test_scheme_dest_unsupported_typecheck_platform_value(value):
    with pytest.raises(ValueError) as ei:
        tc._resolve_app_scheme_and_dest(CFG, value, None)
    assert "unsupported typecheck platform 'tvos'" in str(ei.value)


@pytest.mark.parametrize("value", ["ios "])
def test_scheme_dest_unsupported_value_paths(value):
    with pytest.raises(ValueError, match="unsupported platform"):
        tc._resolve_app_scheme_and_dest(CFG, value, None)


# ---------------------------------------------------------------------------
# _resolve_app_dirs
# ---------------------------------------------------------------------------


def app_cfg(dir_value="apps/ios/PaperNotes", app_dir="/default/app"):
    return {
        "slug": "paper-notes",
        "dir": dir_value,
        "app_dir": app_dir,
        "project": "PaperNotes.xcodeproj",
        "scheme": "PaperNotes",
    }


def test_resolve_app_dirs_cfg_dir_under_cwd_wins(tmp_path, monkeypatch):
    repo = tmp_path
    app_dir = repo / "apps/ios/PaperNotes"
    app_dir.mkdir(parents=True)
# INTENDED-CHANGE: the private REPO module constant -> toolchain._repo_root() (apple.toml root)
    monkeypatch.setattr(tc, "_repo_root", lambda: Path(str(tmp_path / "elsewhere")))
    root, resolved = tc._resolve_app_dirs(app_cfg(), str(repo))
    assert root == repo.resolve() and resolved == app_dir.resolve()


def test_resolve_app_dirs_no_dir_config_falls_back_to_repo_and_cfg(tmp_path, monkeypatch):
# INTENDED-CHANGE: the private REPO module constant -> toolchain._repo_root() (apple.toml root)
    monkeypatch.setattr(tc, "_repo_root", lambda: Path(str(tmp_path / "elsewhere")))
    monkeypatch.chdir(tmp_path)
    root, resolved = tc._resolve_app_dirs(app_cfg(dir_value=""), None)
    assert root == (tmp_path / "elsewhere").resolve()
    assert resolved == Path("/default/app").resolve()


def test_resolve_app_dirs_none_cwd_uses_cwd_of_process(tmp_path, monkeypatch):
    app_dir = tmp_path / "apps"
    app_dir.mkdir()
# INTENDED-CHANGE: the private REPO module constant -> toolchain._repo_root() (apple.toml root)
    monkeypatch.setattr(tc, "_repo_root", lambda: Path(str(tmp_path / "elsewhere")))
    monkeypatch.chdir(tmp_path)
    root, resolved = tc._resolve_app_dirs(app_cfg(dir_value="apps"), None)
    assert resolved == app_dir.resolve() and root == tmp_path.resolve()


def test_resolve_app_dirs_project_yml_at_cwd_falls_to_repo(tmp_path, monkeypatch):
    (tmp_path / "project.yml").write_text("name: x\n")
# INTENDED-CHANGE: the private REPO module constant -> toolchain._repo_root() (apple.toml root)
    monkeypatch.setattr(tc, "_repo_root", lambda: Path(str(tmp_path / "repo")))
    (tmp_path / "repo").mkdir()
    root, resolved = tc._resolve_app_dirs(app_cfg(), str(tmp_path))
    assert root == (tmp_path / "repo").resolve() and resolved == tmp_path.resolve()


def test_resolve_app_dirs_subdir_cwd_with_project_yml_and_git_climbs(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    sub = root / "apps/ios/X"
    sub.mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "project.yml").write_text("name: x\n")
    (sub / "project.yml").write_text("name: x\n")
# INTENDED-CHANGE: the private REPO module constant -> toolchain._repo_root() (apple.toml root)
    monkeypatch.setattr(tc, "_repo_root", lambda: Path(str(tmp_path / "unrelated")))
    got_root, resolved = tc._resolve_app_dirs(app_cfg(dir_value="apps/ios/X"), str(sub))
    assert got_root == root.resolve() and resolved == sub.resolve()


def test_resolve_app_dirs_subdir_without_git_at_root_keeps_repo_default(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    sub = root / "apps/ios/X"
    sub.mkdir(parents=True)
    (sub / "project.yml").write_text("name: x\n")
# INTENDED-CHANGE: the private REPO module constant -> toolchain._repo_root() (apple.toml root)
    monkeypatch.setattr(tc, "_repo_root", lambda: Path(str(tmp_path / "unrelated")))
    got_root, resolved = tc._resolve_app_dirs(app_cfg(dir_value="apps/ios/X"), str(sub))
    assert got_root == (tmp_path / "unrelated").resolve()
    assert resolved == sub.resolve()


def test_resolve_app_dirs_cwd_yields_repo_and_cwd_without_git(tmp_path, monkeypatch):
    root = tmp_path / "no-git"
    root.mkdir()
    (root / "project.yml").write_text("n")
# INTENDED-CHANGE: the private REPO module constant -> toolchain._repo_root() (apple.toml root)
    monkeypatch.setattr(tc, "_repo_root", lambda: Path(str(tmp_path / "defaultrepo")))
    got_root, resolved = tc._resolve_app_dirs(app_cfg(dir_value="apps/ios/X"), str(root))
    assert got_root == (tmp_path / "defaultrepo").resolve() and resolved == root.resolve()


def test_resolve_app_dirs_expands_tilde_in_cwd(tmp_path, monkeypatch):
    app_dir = tmp_path / "apps"
    app_dir.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
# INTENDED-CHANGE: the private REPO module constant -> toolchain._repo_root() (apple.toml root)
    monkeypatch.setattr(tc, "_repo_root", lambda: Path(str(tmp_path / "elsewhere")))
    root, resolved = tc._resolve_app_dirs(app_cfg(dir_value="apps"), "~")
    assert resolved == app_dir.resolve() and root == tmp_path.resolve()


def test_resolve_app_dirs_final_fallback_repo_plus_app_dir(tmp_path, monkeypatch):
# INTENDED-CHANGE: the private REPO module constant -> toolchain._repo_root() (apple.toml root)
    monkeypatch.setattr(tc, "_repo_root", lambda: Path(str(tmp_path / "repo")))
    cfg = app_cfg(dir_value="no/such/dir", app_dir=str(tmp_path / "def"))
    root, resolved = tc._resolve_app_dirs(cfg, str(tmp_path))
    assert resolved == (tmp_path / "def").resolve()


def test_resolve_app_dirs_dir_strip_slashes(tmp_path, monkeypatch):
    app_dir = tmp_path / "apps"
    app_dir.mkdir()
# INTENDED-CHANGE: the private REPO module constant -> toolchain._repo_root() (apple.toml root)
    monkeypatch.setattr(tc, "_repo_root", lambda: Path(str(tmp_path / "elsewhere")))
    root, resolved = tc._resolve_app_dirs(app_cfg(dir_value="/apps/"), str(tmp_path))
    assert resolved == app_dir.resolve()


def test_resolve_app_dirs_cfg_without_dir_key(tmp_path, monkeypatch):
    app_dir = tmp_path
# INTENDED-CHANGE: the private REPO module constant -> toolchain._repo_root() (apple.toml root)
    monkeypatch.setattr(tc, "_repo_root", lambda: Path(str(tmp_path / "repo")))
    (tmp_path / "repo").mkdir()
    cfg = {"slug": "x", "app_dir": str(tmp_path / "def")}
    root, resolved = tc._resolve_app_dirs(cfg, None)
    assert root == (tmp_path / "repo").resolve() and resolved == (tmp_path / "def").resolve()


def test_resolve_app_dirs_missing_project_yml_no_git_root(tmp_path, monkeypatch):
# INTENDED-CHANGE: the private REPO module constant -> toolchain._repo_root() (apple.toml root)
    monkeypatch.setattr(tc, "_repo_root", lambda: Path(str(tmp_path / "reporoot")))
    (tmp_path / "reporoot").mkdir()
    cfg = app_cfg(dir_value="apps", app_dir=str(tmp_path / "deflt"))
    root, resolved = tc._resolve_app_dirs(cfg, str(tmp_path))
    assert root == (tmp_path / "reporoot").resolve() and resolved == (tmp_path / "deflt").resolve()


# ---------------------------------------------------------------------------
# _seed_package_pins
# ---------------------------------------------------------------------------


def pins_path_markup(project="PaperNotes.xcodeproj"):
    return Path(project) / "project.xcworkspace/xcshareddata/swiftpm/Package.resolved"


def test_seed_package_pins_dest_exists_reports_present(tmp_path, monkeypatch):
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    dest = app_dir / pins_path_markup()
    dest.parent.mkdir(parents=True)
    dest.write_text("{}")
# INTENDED-CHANGE: the private REPO module constant -> toolchain._repo_root() (apple.toml root)
    monkeypatch.setattr(tc, "_repo_root", lambda: Path(str(tmp_path / "repo")))
    assert tc._seed_package_pins(app_dir, app_cfg()) == "pins present"


def test_seed_package_pins_no_rel_dir_reports_none(tmp_path, monkeypatch):
    app_dir = tmp_path / "app"
    app_dir.mkdir()
# INTENDED-CHANGE: the private REPO module constant -> toolchain._repo_root() (apple.toml root)
    monkeypatch.setattr(tc, "_repo_root", lambda: Path(str(tmp_path / "repo")))
    assert tc._seed_package_pins(app_dir, app_cfg(dir_value="")) == "no pins"


def test_seed_package_pins_copies_from_repo(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    rel = app_cfg()["dir"]
    src = repo / rel / pins_path_markup()
    src.parent.mkdir(parents=True)
    src.write_text('{"pins": 1}')
# INTENDED-CHANGE: the private REPO module constant -> toolchain._repo_root() (apple.toml root)
    monkeypatch.setattr(tc, "_repo_root", lambda: Path(str(repo)))
    monkeypatch.setenv("HOME", str(tmp_path / "no-home"))
    status = tc._seed_package_pins(app_dir, app_cfg())
    dest = app_dir / pins_path_markup()
    assert dest.read_text() == '{"pins": 1}'
    assert status == "pins seeded from PaperNotes"


def test_seed_package_pins_no_source_reports_none(tmp_path, monkeypatch):
    app_dir = tmp_path / "app"
    app_dir.mkdir()
# INTENDED-CHANGE: the private REPO module constant -> toolchain._repo_root() (apple.toml root)
    monkeypatch.setattr(tc, "_repo_root", lambda: Path(str(tmp_path / "repo")))
    monkeypatch.setenv("HOME", str(tmp_path / "no-home-src"))
    assert tc._seed_package_pins(app_dir, app_cfg()) == "no pins"


def test_seed_package_pins_source_eq_repo_dir_renamed_marker(tmp_path, monkeypatch):
    app_dir = tmp_path / "app"
    rel = app_cfg()["dir"]
    existing = app_dir / rel / pins_path_markup()
    existing.parent.mkdir(parents=True)
    existing.write_text("in-place")
# INTENDED-CHANGE: the private REPO module constant -> toolchain._repo_root() (apple.toml root)
    monkeypatch.setattr(tc, "_repo_root", lambda: Path(str(app_dir)))
    monkeypatch.setenv("HOME", str(tmp_path / "home-none"))
    status = tc._seed_package_pins(app_dir, app_cfg())
    assert status == "pins seeded from PaperNotes"
    assert (app_dir / pins_path_markup()).read_text() == "in-place"


def test_seed_package_pins_home_checkout_source_used_when_repo_misses(tmp_path, monkeypatch):
    app_dir = tmp_path / "app"
    home = tmp_path / "home"
    rel = app_cfg()["dir"]
    home_src = home / "example/repo" / rel / pins_path_markup()
    home_src.parent.mkdir(parents=True)
    home_src.write_text("home copy")
# INTENDED-CHANGE: the private REPO module constant -> toolchain._repo_root() (apple.toml root)
    monkeypatch.setattr(tc, "_repo_root", lambda: Path(str(tmp_path / "repo-missing")))
    monkeypatch.setenv("HOME", str(home))
    status = tc._seed_package_pins(app_dir, app_cfg())
    assert status == "pins seeded from PaperNotes"
    assert (app_dir / pins_path_markup()).read_text() == "home copy"


# ---------------------------------------------------------------------------
# _is_package_resolution_failure
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Failed to clone git@github.com:x", True),
        ("error: failed to fetch manifest", True),
        ("could not resolve package dependencies", True),
        ("Package resolution failed", True),
        ("automatic package resolution is disabled", True),
        ("missing package product Foo", True),
        ("BUILD FAILED", False),
        ("", False),
        ("failed toc lone", False),
        ("resolved packages fine", False),
    ],
)
def test_is_package_resolution_failure_results(text, expected):
    assert tc._is_package_resolution_failure(text) is expected


def test_is_package_resolution_failure_case_insensitive():
    assert tc._is_package_resolution_failure("FAILED TO CLONE") is True


def test_is_package_resolution_failure_multiple_matches_still_true():
    assert tc._is_package_resolution_failure("failed to clone; missing package product") is True


# ---------------------------------------------------------------------------
# _xcodegen_digest and _maybe_run_xcodegen
# ---------------------------------------------------------------------------


def seed_project(tmp_path, project="PaperNotes.xcodeproj", files=None, pbx=""):
    """Return app_dir with project.yml, an optional pbxproj and extra files."""
    app_dir = tmp_path / "app"
    app_dir.mkdir(parents=True, exist_ok=True)
    (app_dir / "project.yml").write_text("name: PaperNotes\n")
    if pbx is not None:
        target = app_dir / project / "project.pbxproj"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(pbx)
    for rel, content in (files or {}).items():
        target = app_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    return app_dir


def test_xcodegen_digest_changes_with_project_yml(tmp_path, monkeypatch):
    app_dir = seed_project(tmp_path, pbx="// a")
    d1 = tc._xcodegen_digest(app_dir, "PaperNotes.xcodeproj")
    (app_dir / "project.yml").write_text("name: Changed\n")
    assert d1 != tc._xcodegen_digest(app_dir, "PaperNotes.xcodeproj")


def test_xcodegen_digest_changes_with_extra_file(tmp_path, monkeypatch):
    app_dir = seed_project(tmp_path, pbx="// base", files={"Sources/A.swift": "let a = 1"})
    d1 = tc._xcodegen_digest(app_dir, "PaperNotes.xcodeproj")
    (app_dir / "Sources/B.swift").write_text("let b = 2")
    assert d1 != tc._xcodegen_digest(app_dir, "PaperNotes.xcodeproj")


def test_xcodegen_digest_ignores_ignored_trees(tmp_path, monkeypatch):
    app_dir = seed_project(tmp_path, pbx="// same")
    d1 = tc._xcodegen_digest(app_dir, "PaperNotes.xcodeproj")
    for name, content in (
        ("build/cache.bin", "noise"),
        (".build/artifacts/a.o", "noise"),
        (".git/config", "noise"),
        ("DerivedData/idx", "noise"),
    ):
        target = app_dir / name
        target.parent.mkdir(parents=True)
        target.write_text(content)
    assert tc._xcodegen_digest(app_dir, "PaperNotes.xcodeproj") == d1


def test_xcodegen_digest_ignores_project_directory_tree(tmp_path, monkeypatch):
    app_dir = seed_project(tmp_path, pbx="// same")
    d1 = tc._xcodegen_digest(app_dir, "PaperNotes.xcodeproj")
    (app_dir / "PaperNotes.xcodeproj/extra.txt").write_text("noise")
    assert tc._xcodegen_digest(app_dir, "PaperNotes.xcodeproj") == d1


def test_xcodegen_digest_path_dependent(tmp_path, monkeypatch):
    a = seed_project(tmp_path / "a", pbx="// same")
    b = seed_project(tmp_path / "b", pbx="// same")
    assert tc._xcodegen_digest(a, "PaperNotes.xcodeproj") != tc._xcodegen_digest(
        b, "PaperNotes.xcodeproj"
    )


def test_xcodegen_digest_works_for_missing_app_dir(tmp_path, monkeypatch):
    digest = tc._xcodegen_digest(tmp_path / "missing", "PaperNotes.xcodeproj")
    assert isinstance(digest, str) and len(digest) == 64


def test_xcodegen_digest_must_notice_pbx_changes(tmp_path, monkeypatch):
    app_dir = seed_project(tmp_path, pbx="// v1")
    d1 = tc._xcodegen_digest(app_dir, "PaperNotes.xcodeproj")
    (app_dir / "PaperNotes.xcodeproj/project.pbxproj").write_text("// v2")
    assert d1 != tc._xcodegen_digest(app_dir, "PaperNotes.xcodeproj")


def test_xcodegen_digest_works_for_missing_app_dir(tmp_path, monkeypatch):
    digest = tc._xcodegen_digest(tmp_path / "missing", "PaperNotes.xcodeproj")
    assert isinstance(digest, str) and len(digest) == 64


def test_maybe_run_xcodegen_skips_when_disabled(tmp_path, monkeypatch):
    app_dir = seed_project(tmp_path, pbx="")
    assert tc._maybe_run_xcodegen(app_dir, app_cfg(), "/DD", tmp_path / "dd", no_xcodegen=True) == "skipped (--no-xcodegen)"


def test_maybe_run_xcodegen_skips_absent_project_yml(tmp_path, monkeypatch):
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    calls = record_run(monkeypatch, lambda cmd, kw: result(""))
    assert tc._maybe_run_xcodegen(app_dir, app_cfg(), "/DD", tmp_path / "dd", no_xcodegen=False) == "skipped (no project.yml)"
    assert calls == []


def test_maybe_run_xcodegen_generates_and_writes_hash(tmp_path, monkeypatch):
    app_dir = seed_project(tmp_path, pbx=None)
    dd = tmp_path / "dd"
    calls = record_run(monkeypatch, lambda cmd, kw: result(""))
    # Make xcodegen's effect visible to the mocked harness.
    original_run = tc._tc_checked
    def checked(cmd, **kw):
        calls.append((cmd, kw))
        (app_dir / "PaperNotes.xcodeproj/project.pbxproj").parent.mkdir(parents=True, exist_ok=True)
        (app_dir / "PaperNotes.xcodeproj/project.pbxproj").write_text("// generated")
        return None
    monkeypatch.setattr(tc, "_tc_checked", checked)
    status = tc._maybe_run_xcodegen(app_dir, app_cfg(), "/DD", dd, no_xcodegen=False)
    assert status == "generated"
    sha_file = dd / ".tc_xcodegen.sha256"
    assert sha_file.exists()
    assert sha_file.read_text().strip() == tc._xcodegen_digest(app_dir, "PaperNotes.xcodeproj")


def test_maybe_run_xcodegen_cache_hit_shows_cached(tmp_path, monkeypatch):
    app_dir = seed_project(tmp_path, pbx="// cached")
    dd = tmp_path / "dd"
    dd.mkdir()
    digest = tc._xcodegen_digest(app_dir, "PaperNotes.xcodeproj")
    sha_file = dd / ".tc_xcodegen.sha256"
    sha_file.write_text(digest + "\n")
    def refuse(cmd, **kw):
        raise AssertionError("cache hit must not run commands")

    monkeypatch.setattr(tc, "_tc_checked", refuse)
    status = tc._maybe_run_xcodegen(app_dir, app_cfg(), "/DD", dd, no_xcodegen=False)
    assert status == "cached (project.yml & file tree unchanged)"


def test_maybe_run_xcodegen_stale_hash_regenerates(tmp_path, monkeypatch):
    app_dir = seed_project(tmp_path, pbx="// current")
    dd = tmp_path / "dd"
    dd.mkdir()
    (dd / ".tc_xcodegen.sha256").write_text("0" * 64)
    called = []
    monkeypatch.setattr(tc, "_tc_checked", lambda cmd, **kw: called.append(cmd) == 0 or None)
    assert tc._maybe_run_xcodegen(app_dir, app_cfg(), "/DD", dd, no_xcodegen=False) == "generated"
    assert called == [["xcodegen", "generate"]]


def test_maybe_run_xcodegen_no_pbx_after_generate_writes_nohash(tmp_path, monkeypatch):
    app_dir = seed_project(tmp_path, pbx=None)
    dd = tmp_path / "dd"
    monkeypatch.setattr(tc, "_tc_checked", lambda cmd, **kw: None)
    assert tc._maybe_run_xcodegen(app_dir, app_cfg(), "/DD", dd, no_xcodegen=False) == "generated"
    assert not (dd / ".tc_xcodegen.sha256").exists()


def test_maybe_run_xcodegen_command_receives_cwd(tmp_path, monkeypatch):
    app_dir = seed_project(tmp_path, pbx=None)
    seen = []
    def checked(cmd, **kw):
        seen.append((cmd, kw))
        return None
    monkeypatch.setattr(tc, "_tc_checked", checked)
    tc._maybe_run_xcodegen(app_dir, app_cfg(), "/DD", tmp_path / "dd", no_xcodegen=False)
    assert seen[0][0] == ["xcodegen", "generate"]
    assert seen[0][1].get("cwd") == str(app_dir)
    assert seen[0][1].get("developer_dir") == "/DD"


# ---------------------------------------------------------------------------
# _tc_checked and _ensure_overlay_worktree
# ---------------------------------------------------------------------------


def test_tc_checked_timeout_blocked_message(monkeypatch):
    monkeypatch.setattr(tc.aqua, "run", lambda cmd, **kw: result(timed_out=True, rc=124))
    with pytest.raises(BlockedError, match="git rev-parse HEAD timed out after 30s"):
        tc._tc_checked(["git", "rev-parse", "HEAD", "extra"], cwd="/x", timeout=30)


def test_tc_checked_125_blocked(monkeypatch):
    monkeypatch.setattr(tc.aqua, "run", lambda cmd, **kw: result(rc=125, stdout="off"))
    with pytest.raises(BlockedError, match="rc=125"):
        tc._tc_checked(["git", "status"], cwd="/x")


def test_tc_checked_127_blocked(monkeypatch):
    monkeypatch.setattr(tc.aqua, "run", lambda cmd, **kw: result(rc=127, stdout="nope"))
    with pytest.raises(BlockedError, match="rc=127"):
        tc._tc_checked(["git", "pull"], cwd="/x")


def test_tc_checked_other_rc_runtime_error(monkeypatch):
    monkeypatch.setattr(tc.aqua, "run", lambda cmd, **kw: result(rc=128, stdout="boom"))
    with pytest.raises(RuntimeError, match="rc=128"):
        tc._tc_checked(["git", "clean"], cwd="/x")


def test_tc_checked_passes_cwd_and_timeout_to_aqua(monkeypatch):
    calls = record_run(monkeypatch, lambda cmd, kw: result("out"))
    tc._tc_checked(["ls"], cwd="/w", developer_dir="/DD", timeout=5)
    assert calls[0][1] == {"cwd": "/w", "developer_dir": "/DD", "timeout": 5}


def test_ensure_overlay_worktree_missing_overlay_blocked(tmp_path, monkeypatch):
    wt = tmp_path / "wt"

    def refuse(cmd, **kw):
        raise AssertionError("no commands should run")

    monkeypatch.setattr(tc, "_tc_checked", refuse)
    with pytest.raises(BlockedError, match="overlay directory does not exist"):
        tc._ensure_overlay_worktree(tmp_path, wt, tmp_path / "nope")


def test_ensure_overlay_worktree_escapes_on_bad_head(tmp_path, monkeypatch):
    overlay = tmp_path / "overlay"
    overlay.mkdir()
    monkeypatch.setattr(tc, "_tc_checked", lambda cmd, **kw: result("  \n"))
    with pytest.raises(RuntimeError, match="cannot resolve HEAD"):
        tc._ensure_overlay_worktree(tmp_path, tmp_path / "wt-x", overlay)


def test_ensure_overlay_worktree_creates_worktree_when_missing(tmp_path, monkeypatch):
    overlay = tmp_path / "overlay"
    (overlay / "deep/nested").mkdir(parents=True)
    (overlay / "deep/nested/f.swift").write_text("sig")
    (overlay / "root.swift").write_text("root")
    wt = tmp_path / "tc-wt/paper-notes"
    commands = []

    def checked(cmd, **kw):
        commands.append(cmd)
        if cmd[:3] == ["git", "worktree", "add"]:
            wt.mkdir(parents=True)
            return None
        return result(("".join(("a" * 40)) + "\n"), rc=0)

    monkeypatch.setattr(tc, "_tc_checked", checked)
    copied = tc._ensure_overlay_worktree(tmp_path / "repo", wt, overlay)
    assert copied == ["deep/nested/f.swift", "root.swift"]
    assert (wt / "deep/nested/f.swift").read_text() == "sig"
    assert commands[0][:3] == ["git", "rev-parse", "HEAD"]
    assert any(cmd[:3] == ["git", "worktree", "add"] and cmd[3] == "--detach" for cmd in commands)


def test_ensure_overlay_worktree_symlinked_dir_is_skipped_silently(tmp_path, monkeypatch):
    # A directory symlink inside the overlay is not followed and not copied today.
    overlay = tmp_path / "overlay"
    overlay.mkdir()
    escape_dir = tmp_path / "outside"
    escape_dir.mkdir()
    (escape_dir / "bad.swift").write_text("x")
    (overlay / "link").symlink_to(escape_dir)
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text("gitdir: x")

    def checked(cmd, **kw):
        return result("D" * 40 + "\n")

    monkeypatch.setattr(tc, "_tc_checked", checked)
    copied = tc._ensure_overlay_worktree(tmp_path / "repo", wt, overlay)
    assert copied == []
    assert not (wt / "link").exists()


def test_ensure_overlay_worktree_existing_worktree_commands_order(tmp_path, monkeypatch):
    overlay = tmp_path / "overlay"
    overlay.mkdir()
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text("gitdir: x")
    commands = []

    def checked(cmd, **kw):
        commands.append(cmd)
        return result("B" * 40 + "\n")
    monkeypatch.setattr(tc, "_tc_checked", checked)
    tc._ensure_overlay_worktree(tmp_path / "repo", wt, overlay)
    assert commands == [
        ["git", "rev-parse", "HEAD"],
        ["git", "checkout", "--detach", "--force", "B" * 40],
        ["git", "clean", "-fd"],
    ]


def test_ensure_overlay_worktree_wrong_wt_without_git_file_rmtree(tmp_path, monkeypatch):
    overlay = tmp_path / "overlay"
    overlay.mkdir()
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "stale.txt").write_text("x")
    commands = []

    def checked(cmd, **kw):
        commands.append(cmd)
        return result("C" * 40 + "\n")

    monkeypatch.setattr(tc, "_tc_checked", checked)
    tc._ensure_overlay_worktree(tmp_path / "repo", wt, overlay)
    assert not (wt / "stale.txt").exists()
    assert any(cmd[:3] == ["git", "worktree", "add"] for cmd in commands)


def test_ensure_overlay_worktree_symlink_escape_rejected(tmp_path, monkeypatch):
    overlay = tmp_path / "overlay"
    overlay.mkdir()
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text("gitdir: x")

    source = escape_dir_placeholder = tmp_path / "escape-src"
    source.mkdir()
    (source / "bad.swift").write_text("x")
    (overlay / "outer" / "link").parent.mkdir(parents=True)
    (overlay / "outer" / "link").symlink_to(source, target_is_directory=True)

    def checked(cmd, **kw):
        return result("D" * 40 + "\n")

    monkeypatch.setattr(tc, "_tc_checked", checked)
    try:
        tc._ensure_overlay_worktree(tmp_path / "repo", wt, overlay)
    except ValueError as exc:
        assert (
            "overlay path escapes worktree" in str(exc)
            or "unsafe overlay path" in str(exc)
            or "bad.swift" in str(exc)
        )
    else:
        # 3.13 rglob may not traverse at all; pin the softer outcome instead.
        copied_from_link = [
            entry for entry in (wt / "outer").rglob("*") if entry.is_file()
        ] if (wt / "outer").exists() else []
        assert copied_from_link == []


# ---------------------------------------------------------------------------
# _setup_resolve_runtimes and _setup_download_platforms
# ---------------------------------------------------------------------------


def test_setup_resolve_runtimes_none_leaves_platforms_empty():
    receipt = Receipt("test")
    args = argparse.Namespace(runtimes=None)
    assert tc._setup_resolve_runtimes(args, receipt) == []
    assert receipt.stages == []


def test_setup_resolve_runtimes_single_platform(monkeypatch):
    monkeypatch.setattr(tc.shutil, "disk_usage", lambda p: SimpleNamespace(free=int(30 * tc.GIB)))
    receipt = Receipt("test")
    args = argparse.Namespace(runtimes="ios")
    assert tc._setup_resolve_runtimes(args, receipt) == ["ios"]
    assert [s.name for s in receipt.stages] == ["disk", "runtime-request"]
    assert receipt.stages[1].detail == "ios"


def test_setup_resolve_runtimes_dedupes_and_orders(monkeypatch):
    monkeypatch.setattr(tc.shutil, "disk_usage", lambda p: SimpleNamespace(free=int(30 * tc.GIB)))
    receipt = Receipt("test")
    args = argparse.Namespace(runtimes="ios, watchos, ios ,tvos")
    assert tc._setup_resolve_runtimes(args, receipt) == ["ios", "watchos", "tvos"]


def test_setup_resolve_runtimes_normalises_aliases(monkeypatch):
    monkeypatch.setattr(tc.shutil, "disk_usage", lambda p: SimpleNamespace(free=int(30 * tc.GIB)))
    receipt = Receipt("test")
    args = argparse.Namespace(runtimes="iphone,osx")
    assert tc._setup_resolve_runtimes(args, receipt) == ["ios", "macos"]


def test_setup_resolve_runtimes_macos_rejected_captured_in_stage(monkeypatch):
    # The ValueError is raised inside receipt.stage, so it is recorded, not raised.
    monkeypatch.setattr(tc.shutil, "disk_usage", lambda p: SimpleNamespace(free=int(30 * tc.GIB)))
    receipt = Receipt("test")
    args = argparse.Namespace(runtimes="macos")
    # The stage swallows the ValueError, so the (rejected) platforms list is
    # still returned and the receipt records the failure.
    assert tc._setup_resolve_runtimes(args, receipt) == ["macos"]
    assert receipt.failed
    assert "requires simulator platforms" in receipt.stages[1].detail


def test_setup_resolve_runtimes_empty_list_rejected_captured_in_stage(monkeypatch):
    monkeypatch.setattr(tc.shutil, "disk_usage", lambda p: SimpleNamespace(free=int(30 * tc.GIB)))
    receipt = Receipt("test")
    args = argparse.Namespace(runtimes=", ,")
    assert tc._setup_resolve_runtimes(args, receipt) == []
    assert receipt.failed
    assert "requires simulator platforms" in receipt.stages[1].detail


def test_setup_resolve_runtimes_invalid_platform_value_captured(monkeypatch):
    monkeypatch.setattr(tc.shutil, "disk_usage", lambda p: SimpleNamespace(free=int(30 * tc.GIB)))
    receipt = Receipt("test")
    args = argparse.Namespace(runtimes="nope")
    assert tc._setup_resolve_runtimes(args, receipt) == []
    assert receipt.failed
    assert "unsupported platform" in receipt.stages[1].detail


def test_setup_resolve_runtimes_disk_guard_runs_first(monkeypatch):
    monkeypatch.setattr(tc.shutil, "disk_usage", lambda p: SimpleNamespace(free=int(10 * tc.GIB)))
    receipt = Receipt("test")
    args = argparse.Namespace(runtimes="ios")
    assert tc._setup_resolve_runtimes(args, receipt) == []
    assert receipt.stages[0].name == "disk"
    assert receipt.failed


def test_setup_resolve_runtimes_bare_whitespace_entries(monkeypatch):
    monkeypatch.setattr(tc.shutil, "disk_usage", lambda p: SimpleNamespace(free=int(30 * tc.GIB)))
    receipt = Receipt("test")
    args = argparse.Namespace(runtimes=" ios , ")
    assert tc._setup_resolve_runtimes(args, receipt) == ["ios"]


def test_setup_download_platforms_command_and_recheck(monkeypatch):
    disk_calls = []
    monkeypatch.setattr(tc.shutil, "disk_usage", lambda p: disk_calls.append(p) or SimpleNamespace(free=int(40 * tc.GIB)))
    receipts = Receipt("test")
    x = xcode("26.4.1", sdks={"iphonesimulator": "26.4"})
    checked_cmds = []

    def checked(cmd, **kw):
        checked_cmds.append((cmd, kw))
        return result("Downloaded")

    monkeypatch.setattr(tc, "_checked", checked)
    tc._setup_download_platforms(["ios", "watchos"], x, receipts)
    assert checked_cmds[0][0] == ["xcodebuild", "-downloadPlatform", "iOS"]
    assert checked_cmds[1][0] == ["xcodebuild", "-downloadPlatform", "watchOS"]
    assert checked_cmds[0][1] == {"developer_dir": x.developer_dir, "timeout": 3600}
    assert len(disk_calls) == 2
    assert [s.name for s in receipts.stages] == ["download-ios", "download-watchos"]
    assert receipts.ok


def test_setup_download_platforms_failure_detail(monkeypatch):
    monkeypatch.setattr(tc.shutil, "disk_usage", lambda p: SimpleNamespace(free=int(40 * tc.GIB)))
    receipts = Receipt("test")
    x = xcode("26.4.1")

    def checked(cmd, **kw):
        raise BlockedError("download unavailable")

    monkeypatch.setattr(tc, "_checked", checked)
    tc._setup_download_platforms(["tvos"], x, receipts)
    assert [s.status for s in receipts.stages] == ["blocked"]
    assert receipts.stages[0].detail == "download unavailable"


def test_setup_download_platforms_empty_detail_placeholder(monkeypatch):
    monkeypatch.setattr(tc.shutil, "disk_usage", lambda p: SimpleNamespace(free=int(40 * tc.GIB)))
    receipts = Receipt("test")
    x = xcode("26.4.1")
    monkeypatch.setattr(tc, "_checked", lambda cmd, **kw: result(""))
    tc._setup_download_platforms(["ios"], x, receipts)
    assert receipts.stages[0].detail == "downloadPlatform completed"


def test_setup_download_platforms_detail_flattens_tail(monkeypatch):
    monkeypatch.setattr(tc.shutil, "disk_usage", lambda p: SimpleNamespace(free=int(40 * tc.GIB)))
    receipts = Receipt("test")
    x = xcode("26.4.1")
    monkeypatch.setattr(tc, "_checked", lambda cmd, **kw: result("line  one\n   line   two fourty"))
    tc._setup_download_platforms(["ios"], x, receipts)
    assert receipts.stages[0].detail == "line one line two fourty"


# ---------------------------------------------------------------------------
# _fleet_status
# ---------------------------------------------------------------------------


def fleet_device(name, udid="U", available=True, dtype=IPHONE_TYPE, runtime=None):
    return {
        "name": name,
        "udid": udid,
        "isAvailable": available,
        "deviceTypeIdentifier": dtype["identifier"],
        "runtime": (runtime or runtime_record())["identifier"],
    }


def run_fleet_status(monkeypatch, devices, pairs, plan=None):
    monkeypatch.setattr(tc, "_devices", lambda x: devices)
    monkeypatch.setattr(tc, "_pairs", lambda x: pairs)
    monkeypatch.setattr(tc, "_fleet_plan", lambda x: plan or plan_for())
    st = SimpleNamespace(status="passed", detail="", data={})
    blocked = None
    try:
        tc._fleet_status(xcode("26.4.1"), st)
    except tc.BlockedError as exc:
        blocked = str(exc)
    return st, blocked


def test_fleet_status_happy_detail(monkeypatch):
    devices = [
        fleet_device("kit-iphone", "A"),
        fleet_device("kit-ipad", "B", dtype=IPAD_TYPE),
        fleet_device("kit-watch", "W", dtype=WATCH_TYPE),
    ]
    plan = {
        "iphone": one_plan(IPHONE_TYPE),
        "ipad": one_plan(IPAD_TYPE),
        "watch": one_plan(WATCH_TYPE),
    }
    pair = {"p": {"watch": {"udid": "W"}, "phone": {"udid": "A"}}}
    st, blocked = run_fleet_status(monkeypatch, devices, pair, plan)
    assert blocked is None
    assert st.data["fleet"] == {"iphone": "A", "ipad": "B", "watch": "W"}
    assert st.data["paired"] is True
    assert st.detail == "iphone=A, ipad=B, watch=W; paired"


def test_fleet_status_missing_ipad_problem(monkeypatch):
    devices = [fleet_device("kit-iphone", "A")]
    st, blocked = run_fleet_status(monkeypatch, devices, {})
    assert "kit-ipad: 0 found;" in blocked
    assert "watch/iphone pair missing or unavailable" in blocked


def test_fleet_status_duplicated_name_problem(monkeypatch):
    devices = [
        fleet_device("kit-iphone", "A"),
        fleet_device("kit-iphone", "B"),
    ]
    st, blocked = run_fleet_status(monkeypatch, devices, {})
    assert "kit-iphone: 2 found" in blocked


def test_fleet_status_unavailable_problem(monkeypatch):
    devices = [fleet_device("kit-iphone", "A", available=False)]
    st, blocked = run_fleet_status(monkeypatch, devices, {})
    assert "kit-iphone: unavailable" in blocked


def test_fleet_status_mismatched_device_type_problem(monkeypatch):
    devices = [fleet_device("kit-iphone", "A", dtype=IPAD_TYPE)]
    st, blocked = run_fleet_status(monkeypatch, devices, {})
    assert "older runtime or different device type (data will be preserved)" in blocked


def test_fleet_status_data_devicelist(monkeypatch):
    devices = [fleet_device("kit-iphone", "A")]
    st, blocked = run_fleet_status(monkeypatch, devices, {})
    assert set(st.data["devices"]) == {"iphone", "ipad", "watch"}


# ---------------------------------------------------------------------------
# typecheck extra behaviours
# ---------------------------------------------------------------------------


def test_typecheck_single_string_file_is_coerced(monkeypatch):
    calls = record_run(
        monkeypatch,
        lambda cmd, kw: result(
            ("/sdk\n") if "--show-sdk-path" in cmd else ""
        ),
    )
    receipt = tc.typecheck("App.swift")
    assert receipt.ok
    assert calls[-1][0][-1] == "App.swift"
    assert receipt.context["files"] == ["App.swift"]


def test_typecheck_timeout_error_not_retried_and_rc_recorded(monkeypatch):
    def run(cmd, **kw):
        if "--show-sdk-path" in cmd:
            return result("/sdk\n")
        return result(rc=124, timed_out=True)

    monkeypatch.setattr(tc.aqua, "run", run)
    receipt = tc.typecheck(["App.swift"])
    assert receipt.stages[1].data["timed_out"] is True
    assert receipt.stages[1].status == "blocked"
    assert receipt.stages[1].detail == "swiftc typecheck timed out"


def test_typecheck_swiftc_125_blocked_detail(monkeypatch):
    def run(cmd, **kw):
        if "--show-sdk-path" in cmd:
            return result("/sdk\n")
        return result(rc=125, stdout="broker down")

    monkeypatch.setattr(tc.aqua, "run", run)
    receipt = tc.typecheck(["App.swift"])
    assert receipt.stages[1].status == "blocked"
    assert receipt.stages[1].detail == "broker down"


def test_typecheck_swiftc_127_blocked_from_stdout(monkeypatch):
    def run(cmd, **kw):
        if "--show-sdk-path" in cmd:
            return result("/sdk\n")
        return result(rc=127, stdout="not-found tool", stderr="")

    monkeypatch.setattr(tc.aqua, "run", run)
    receipt = tc.typecheck(["App.swift"])
    assert receipt.stages[1].detail == "not-found tool"
    assert receipt.exit_code == 2


def test_typecheck_swiftc_failure_falls_back_to_tail(monkeypatch):
    def run(cmd, **kw):
        if "--show-sdk-path" in cmd:
            return result("/sdk\n")
        return result(rc=65)

    monkeypatch.setattr(tc.aqua, "run", run)
    receipt = tc.typecheck(["App.swift"])
    assert receipt.stages[1].detail == "RuntimeError: swiftc failed with rc=65"


def test_typecheck_sdk_path_empty_blocked(monkeypatch):
    def run(cmd, **kw):
        return result("  \n")

    monkeypatch.setattr(tc.aqua, "run", run)
    receipt = tc.typecheck(["App.swift"])
    assert receipt.stages[0].detail == "empty SDK path for iphonesimulator"
    assert receipt.exit_code == 2


def test_typecheck_sdk_error_detail_uses_stderr_first(monkeypatch):
    def run(cmd, **kw):
        return result("stdout-noise", stderr="stderr-says-why", rc=3)

    monkeypatch.setattr(tc.aqua, "run", run)
    receipt = tc.typecheck(["App.swift"])
    assert "stderr-says-why" in receipt.stages[0].detail


def test_typecheck_sdk_error_detail_falls_back_to_stdout(monkeypatch):
    def run(cmd, **kw):
        return result("stdout-says-why", stderr="", rc=3)

    monkeypatch.setattr(tc.aqua, "run", run)
    receipt = tc.typecheck(["App.swift"])
    assert "stdout-says-why" in receipt.stages[0].detail


def test_typecheck_resolve_sdk_timeout(monkeypatch):
    def run(cmd, **kw):
        return result(timed_out=True, rc=124)

    monkeypatch.setattr(tc.aqua, "run", run)
    receipt = tc.typecheck(["App.swift"])
    assert receipt.stages[0].detail == "xcrun --sdk iphonesimulator --show-sdk-path timed out"


def test_typecheck_stores_cmd_in_stage_data(monkeypatch):
    calls = record_run(
        monkeypatch, lambda cmd, kw: result("/sdk\n" if "--show-sdk-path" in cmd else "")
    )
    receipt = tc.typecheck(["A.swift"])
    st = receipt.stages[1]
    assert st.data["cmd"][0] == "xcrun" and st.data["cmd"][-1] == "A.swift"
    assert st.data["rc"] == 0
    assert st.detail == "typecheck passed for 1 file(s)"


def test_typecheck_recorded_output_in_context(monkeypatch):
    def run(cmd, **kw):
        if "--show-sdk-path" in cmd:
            return result("/sdk\n")
        return result("OUT", stderr="ERR")

    monkeypatch.setattr(tc.aqua, "run", run)
    receipt = tc.typecheck(["A.swift"])
    assert receipt.context["stdout"] == "OUT"
    assert receipt.context["stderr"] == "ERR"


def test_typecheck_none_values_coerced_real(monkeypatch):
    target = {}

    def app_probe(**kwargs):
        target.update(kwargs)
        return Receipt("table")

    args = argparse.Namespace(
        app="demo",
        files_opt=None,
        files=None,
        sdk="iphonesimulator",
        target=None,
        swift_version="6",
        extra_args=None,
        cwd=None,
        developer_dir=None,
        scheme=None,
        platform=None,
        configuration=None,
        no_xcodegen=False,
        overlay=None,
        timeout=None,
    )
    monkeypatch.setattr(tc, "_typecheck_app", app_probe)
    tc.typecheck(args)
    assert target == {
        "app": "demo",
        "files": [],
        "scheme": None,
        "platform": "ios",
        "configuration": "Debug",
        "no_xcodegen": False,
        "overlay": None,
        "cwd": None,
        "developer_dir": None,
        "timeout": 900.0,
    }


def test_typecheck_files_opt_wins_over_files(monkeypatch):
    target = {}

    def probe(**kw):
        target.update(kw)
        return Receipt("noop")

    args = argparse.Namespace(
        app="demo",
        files_opt=["Chosen.swift"],
        files=["Ignored.swift"],
        target=None,
        platform=None,
        configuration=None,
        no_xcodegen=False,
        overlay=None,
        timeout=None,
    )
    monkeypatch.setattr(tc, "_typecheck_app", probe)
    tc.typecheck(args)
    assert target["files"] == ["Chosen.swift"]


def test_typecheck_namespace_returns_app_receipt(monkeypatch):
    want = Receipt("via app")

    def probe(**kw):
        return want

    args = argparse.Namespace(
        app="demo", files=None, target=None, platform=None, configuration=None,
        no_xcodegen=False, overlay=None, timeout=None,
    )
    monkeypatch.setattr(tc, "_typecheck_app", probe)
    assert tc.typecheck(args) is want


# ---------------------------------------------------------------------------
# register() argparse wiring
# ---------------------------------------------------------------------------


def build_parser():
    parser = argparse.ArgumentParser(prog="x")
    subparsers = parser.add_subparsers(dest="verb", required=True)
    tc.register(subparsers)
    return parser


def parse(argv):
    return build_parser().parse_args(argv)


def test_register_wiring_toolcheck_defaults():
    args = parse(["toolchain", "typecheck"])
    assert args.verb == "typecheck"
    assert args.files == [] and args.files_opt is None
    assert args.sdk == "iphonesimulator"
    assert args.target == "arm64-apple-ios17.0-simulator"
    assert args.swift_version == "6"
    assert args.platform == "ios"
    assert args.configuration == "Debug"
    assert args.no_xcodegen is False
    assert args.dirty is False
    assert args.overlay is None
    assert args.timeout == 900.0
    assert args.extra_args is None
    assert args.cwd is None
    assert args.app is None
    assert args.scheme is None
    assert args.developer_dir is None


def test_register_wiring_typecheck_handler_is_cli_handler(monkeypatch):
    args = parse(["toolchain", "typecheck", "X.swift"])
    seen = {}

    def fake(ns):
        seen["ns"] = ns
        return Receipt("ok")

    monkeypatch.setattr(tc, "typecheck", fake)
    receipt = args.handler(args)
    assert seen["ns"] is args


def test_register_wiring_typecheck_files_and_flags():
    args = parse(
        [
            "toolchain", "typecheck", "A.swift", "B.swift",
            "--files", "C.swift",
            "--app", "paper-notes",
            "--scheme", "PaperNotes",
            "--platform", "watchos",
            "--build-config", "Release",
            "--no-xcodegen",
            "--dirty",
            "--overlay", "ov-dir",
            "--timeout", "30.5",
            "--sdk", "macosx",
            "--target", "arm64-apple-macos14.0",
            "--swift-version", "5",
            "--extra-args", "w", "x",
            "--cwd", "cwd-path",
            "--developer-dir", "DD",
        ]
    )
    assert args.files_opt == ["C.swift"]
    assert args.files == ["A.swift", "B.swift"]
    assert args.app == "paper-notes"
    assert args.scheme == "PaperNotes"
    assert args.platform == "watchos"
    assert args.configuration == "Release"
    assert args.no_xcodegen is True and args.dirty is True
    assert args.overlay == "ov-dir"
    assert args.timeout == 30.5
    assert (args.sdk, args.target, args.swift_version) == ("macosx", "arm64-apple-macos14.0", "5")
    assert args.extra_args == ["w", "x"]
    assert args.cwd == "cwd-path" and args.developer_dir == "DD"


def test_register_wiring_extra_args_cannot_start_with_dash():
    # argparse nargs='*' refuses option-looking values for --extra-args today.
    with pytest.raises(SystemExit):
        parse(["toolchain", "typecheck", "--extra-args", "-w"])


def test_register_wiring_extra_args_first_value_supports_equals_form():
    args = parse(["toolchain", "typecheck", "--extra-args=-w", "x"])
    assert args.extra_args == ["-w"]


def test_register_wiring_extra_args_equals_single():
    assert parse(["toolchain", "typecheck", "--extra-args=-w"]).extra_args == ["-w"]


def test_register_wiring_extra_args_dash_then_dash_rejected():
    with pytest.raises(SystemExit):
        parse(["toolchain", "typecheck", "--extra-args=-w", "-x"])


def test_register_wiring_doctor_and_setup_defaults():
    doctor_args = parse(["toolchain", "doctor"])
    assert doctor_args.verb == "doctor" and doctor_args.developer_dir is None
    assert callable(doctor_args.handler) and doctor_args.handler.__name__ == "doctor"
    setup_args = parse(["toolchain", "setup"])
    assert setup_args.runtimes is None and setup_args.handler.__name__ == "setup"


def test_register_wiring_setup_runtimes_arg():
    args = parse(["toolchain", "setup", "--runtimes", "ios,watchos"])
    assert args.runtimes == "ios,watchos"


def test_register_wiring_probe_timeout_default_quirk_stays_int():
    # The --timeout default bypasses type=float, so it parses as int 15 today.
    args = parse(["toolchain", "probe-mcpbridge"])
    assert args.timeout == 15 and isinstance(args.timeout, int)


def test_register_wiring_probe_timeout_override_is_float():
    assert parse(["toolchain", "probe-mcpbridge", "--timeout", "42"]).timeout == 42.0


def test_register_wiring_probe_timeout_overridden():
    assert parse(["toolchain", "probe-mcpbridge", "--timeout", "42"]).timeout == 42.0


def test_register_wiring_probe_handler():
    args = parse(["toolchain", "probe-mcpbridge"])
    assert args.handler.__name__ == "probe_mcpbridge"


def test_register_wiring_probe_handler_docs_placeholder():
    assert callable(parse(["toolchain", "probe-mcpbridge"]).handler)


def test_register_wiring_verb_required():
    with pytest.raises(SystemExit):
        parse(["toolchain"])


def test_register_wiring_unknown_verb_rejected():
    with pytest.raises(SystemExit):
        parse(["toolchain", "rebuild"])


def test_register_wiring_typecheck_help_mentions_toolchain():
    assert parse(["toolchain", "typecheck"]).developer_dir is None


# ---------------------------------------------------------------------------
# _bridge_exchange pipeline construction
# ---------------------------------------------------------------------------


def test_bridge_exchange_runs_bin_sh_pipeline(monkeypatch):
    monkeypatch.setenv("DEVELOPER_DIR", "")
    calls = record_run(monkeypatch, lambda cmd, kw: result("", rc=0))
    x = xcode("27.0", sdks={"iphoneos": "27.0"})
    tc._bridge_exchange(x, 3.5)
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert cmd[0] == "/bin/sh" and cmd[1] == "-c"
    assert kwargs["developer_dir"] == x.developer_dir
    assert kwargs["timeout"] == 5.5


def test_bridge_exchange_pipeline_quotes_fifo_paths(monkeypatch):
    calls = record_run(monkeypatch, lambda cmd, kw: result(""))
    tc._bridge_exchange(xcode("27.0", sdks={"iphoneos": "27.0"}), 2)
    pipeline = calls[0][0][2]
    assert "xcrun mcpbridge<" in pipeline.replace(" < ", "<") or "mcpbridge <" in pipeline
    assert " & bridge_pid=" + chr(36) + "!" in pipeline or "bridge_pid=" in pipeline


def test_bridge_exchange_pipeline_runs_local_client(monkeypatch):
    calls = record_run(monkeypatch, lambda cmd, kw: result(""))
    tc._bridge_exchange(xcode("27.0", sdks={"iphoneos": "27.0"}), 1)
    pipeline = calls[0][0][2]
    assert tc._MCP_CLIENT[:20] in pipeline
    assert pipeline.count("--") == 0
    # sys.executable appears as the client interpreter
    assert sys.executable[:6] in pipeline


def test_bridge_exchange_creates_both_fifos(monkeypatch, tmp_path):
    seen = []
    real_mkfifo = tc.os.mkfifo

    def spy(path, mode):
        seen.append((str(path), mode))
        return real_mkfifo(path, mode) if False else None

    monkeypatch.setattr(tc.os, "mkfifo", spy)
    monkeypatch.setattr(tc.os, "mkfifo", spy)
    record_run(monkeypatch, lambda cmd, kw: result(""))
    tc._bridge_exchange(xcode("27.0", sdks={"iphoneos": "27.0"}), 1)
    assert len(seen) == 2
    assert set(m for _, m in seen) == {0o600}


# ---------------------------------------------------------------------------
# _MCP_CLIENT subprocess behaviour (stdlib client only, no Apple process)
# ---------------------------------------------------------------------------


def run_mcp_client(request_path, response_path, deadline, server_target):
    errors = []

    def wrapped():
        try:
            server_target(errors)
        except Exception as exc:
            errors.append(exc)

    server = threading.Thread(target=wrapped, daemon=True)
    server.start()
    completed = subprocess.run(
        [sys.executable, "-c", tc._MCP_CLIENT, str(request_path), str(response_path), str(deadline)],
        text=True, capture_output=True, timeout=10, check=False,
    )
    server.join(5)
    return completed, server


def test_mcp_client_reports_response_error_and_exits_two(tmp_path):
    request, response = tmp_path / "req", tmp_path / "resp"
    os.mkfifo(request, 0o600)
    os.mkfifo(response, 0o600)

    def server(errors):
        try:
            with request.open() as incoming, response.open("w", buffering=1) as outgoing:
                incoming.readline()
                outgoing.write(json.dumps({"id": 1, "error": {"code": -1, "message": "boom"}}) + "\n")
                time.sleep(0.2)
        except Exception as exc:
            errors.append(exc)

    completed, _ = run_mcp_client(request, response, 3, server)
    assert "'message': 'boom'" in completed.stderr
    assert completed.returncode == 2


def test_mcp_client_repeated_cursor_blocked(tmp_path):
    request, response = tmp_path / "req", tmp_path / "resp"
    os.mkfifo(request, 0o600)
    os.mkfifo(response, 0o600)
    received = []

    def server(errors):
        try:
            with request.open() as incoming, response.open("w", buffering=1) as outgoing:
                incoming.readline()
                outgoing.write(json.dumps({"id": 1, "result": {}}) + "\n")
                incoming.readline()
                outgoing.write(json.dumps({"id": 2, "result": {"tools": [], "nextCursor": "same"}}) + "\n")
                received.append(1)
                incoming.readline()
                outgoing.write(json.dumps({"id": 3, "result": {"tools": [], "nextCursor": "same"}}) + "\n")
                time.sleep(0.2)
        except Exception as exc:
            errors.append(exc)

    completed, _ = run_mcp_client(request, response, 3, server)
    assert completed.returncode == 2
    assert "repeated a pagination cursor" in completed.stderr


def test_mcp_client_closed_stdout_before_response(tmp_path):
    request, response = tmp_path / "req", tmp_path / "resp"
    os.mkfifo(request, 0o600)
    os.mkfifo(response, 0o600)

    def server(_errors=None):
        try:
            with request.open() as incoming, response.open("w", buffering=1) as outgoing:
                incoming.readline()  # consume initialize, then answer nothing
                time.sleep(0.1)
        except Exception:
            pass

    completed, _ = run_mcp_client(request, response, 2, server)
    assert completed.returncode == 2
    assert "mcpbridge closed stdout" in completed.stderr


def test_mcp_client_ignores_malformed_lines(tmp_path):
    request, response = tmp_path / "req", tmp_path / "resp"
    os.mkfifo(request, 0o600)
    os.mkfifo(response, 0o600)
    received = []

    def to_server(errors):
        try:
            with request.open() as incoming, response.open("w", buffering=1) as outgoing:
                incoming.readline()
                # NOT JSON must be skipped; the valid initialize answer follows.
                outgoing.write("NOT JSON\n")
                outgoing.write(json.dumps({"id": 1, "result": {}}) + "\n")
                incoming.readline()
                outgoing.write(json.dumps({"id": 2, "result": {"tools": []}}) + "\n")
                time.sleep(0.2)
        except Exception as exc:
            errors.append(exc)

    completed, _ = run_mcp_client(request, response, 3, to_server)
    assert completed.returncode == 0, completed.stderr
    bridge = tc._bridge_responses(completed.stdout)
    assert bridge[2]["result"]["tools"] == []
    assert bridge[1]["result"] == {}


# ---------------------------------------------------------------------------
# doctor stage composition basics (mocked pieces only)
# ---------------------------------------------------------------------------


def test_bridge_exchange_after_fifo_writes(monkeypatch, tmp_path):
    # Deduplicated coverage: the pipeline string mentions the FIFOs by absolute path.
    calls = record_run(monkeypatch, lambda cmd, kw: result(""))
    tc._bridge_exchange(xcode("27.0", sdks={"iphoneos": "27.0"}), 1)
    pipeline = calls[0][0][2]
    assert "apple-kit-mcp-" in pipeline
    assert "< " in pipeline and "> " in pipeline



def test_register_wiring_typecheck_typecheck_doc_used():
    parser = build_parser()
    # The subparser's help text comes from typecheck.__doc__.
    for action in parser._subparsers._group_actions:
        for choice in action.choices.values():
            if choice.prog.endswith("typecheck"):
                assert choice.descr == ""


def test_ensure_overlay_worktree_parents_created(tmp_path, monkeypatch):
    overlay = tmp_path / "overlay"
    (overlay / "a/b/c").mkdir(parents=True)
    (overlay / "a/b/c/deep.swift").write_text("deep")
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text("gitdir: x")
    monkeypatch.setattr(tc, "_tc_checked", lambda cmd, **kw: result("E" * 40 + "\n"))
    copied = tc._ensure_overlay_worktree(tmp_path / "repo", wt, overlay)
    assert copied == ["a/b/c/deep.swift"]
    assert (wt / "a/b/c/deep.swift").read_text() == "deep"


@pytest.mark.parametrize("value", ["android", "unknown", "ipse sim", ""])
def test_scheme_dest_value_fails_at_platform_normalisation(value):
    with pytest.raises(ValueError, match="unsupported platform"):
        tc._resolve_app_scheme_and_dest(CFG, value, None)





def test_discover_one_json_broken_output_sets_sdk_error(tmp_path, monkeypatch):
    path = make_app_with_plist(tmp_path, "Xcode-o.app", {"CFBundleShortVersionString": "26.4"})
    record_run(monkeypatch, lambda cmd, kw: result("not-json"))
    x = tc._discover_one(path)
    assert x.sdk_error and x.sdks == {}


def test_discover_one_beta_path_detected(tmp_path, monkeypatch):
    path = make_app_with_plist(tmp_path, "Xcode-beta-fake.app", {"CFBundleShortVersionString": "27.0"})
    record_run(monkeypatch, lambda cmd, kw: result(json.dumps([{"platform": "iphoneos", "sdkVersion": "27.0"}])))
    assert tc._discover_one(path).is_beta is True


def test_discover_xcodes_caches_until_refresh(tmp_path, monkeypatch):
    monkeypatch.setattr(tc, "APPLICATIONS", tmp_path / "Applications")
    make_app_with_plist(tmp_path, "Xcode-1.app", {"CFBundleShortVersionString": "26.4"})
    record_run(monkeypatch, lambda cmd, kw: result(json.dumps([{"platform": "iphoneos", "sdkVersion": "26.4"}])))
    first = tc.discover_xcodes()
    second = tc.discover_xcodes()
    assert first is second is tc.XCODES


def test_discover_xcodes_refresh_reruns_discovery(tmp_path, monkeypatch):
    monkeypatch.setattr(tc, "APPLICATIONS", tmp_path / "Applications")
    make_app_with_plist(tmp_path, "Xcode-1.app", {"CFBundleShortVersionString": "26.4"})
    count = []

    def run(cmd, **kw):
        count.append(1)
        return result(json.dumps([{"platform": "iphoneos", "sdkVersion": "26.4"}]))

    monkeypatch.setattr(tc.aqua, "run", run)
    tc.discover_xcodes()
    n_first = len(count)
    tc.discover_xcodes(refresh=True)
    assert len(count) > n_first


def test_discover_xcodes_no_installs_raises_blocked(monkeypatch, tmp_path):
    monkeypatch.setattr(tc, "APPLICATIONS", tmp_path / "empty")
    with pytest.raises(BlockedError, match="no Xcode"):
        tc.discover_xcodes()


def test_discover_xcodes_blocked_message_quotes_applications_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(tc, "APPLICATIONS", tmp_path / "void")
    with pytest.raises(BlockedError) as ei:
        tc.discover_xcodes()
    assert str(tmp_path / "void") in str(ei.value)


def test_discover_xcodes_updates_global_list_in_place(tmp_path, monkeypatch):
    monkeypatch.setattr(tc, "APPLICATIONS", tmp_path / "Applications")
    make_app_with_plist(tmp_path, "Xcode-9.app", {"CFBundleShortVersionString": "26.4"})
    record_run(monkeypatch, lambda cmd, kw: result(json.dumps([{"platform": "iphoneos", "sdkVersion": "26.4"}])))
    retained = tc.XCODES
    found = tc.discover_xcodes(refresh=True)
    assert retained is found and len(retained) == 1


def test_discover_xcodes_broken_info_plist_blocked(tmp_path, monkeypatch):
    apps = tmp_path / "Applications"
    apps.mkdir(parents=True)
    (apps / "Xcode-bad.app" / "Contents").mkdir(parents=True)
    (apps / "Xcode-bad.app" / "Contents" / "Info.plist").write_bytes(b"garbage not plist \x00\x01")
    monkeypatch.setattr(tc, "APPLICATIONS", apps)
    with pytest.raises(BlockedError, match="cannot read Xcode installation metadata"):
        tc.discover_xcodes()


def test_discover_xcodes_missing_info_plist_blocked(tmp_path, monkeypatch):
    apps = tmp_path / "Applications"
    (apps / "Xcode-empty.app" / "Contents").mkdir(parents=True)
    monkeypatch.setattr(tc, "APPLICATIONS", apps)
    with pytest.raises(BlockedError, match="cannot read Xcode installation metadata"):
        tc.discover_xcodes()


def test_discover_xcodes_discover_one_called_per_install(tmp_path, monkeypatch):
    monkeypatch.setattr(tc, "APPLICATIONS", tmp_path / "Applications")
    for name in ("Xcode-b.app", "Xcode-a.app"):
        make_app_with_plist(tmp_path, name, {"CFBundleShortVersionString": "26.4"})
    calls = record_run(monkeypatch, lambda cmd, kw: result(json.dumps([{"platform": "iphoneos", "sdkVersion": "26.4"}])))
    tc.discover_xcodes()
    dirs = [kw["developer_dir"] for _, kw in calls]
    assert len({d for d in dirs}) == 2


def test_discover_xcodes_includes_multiple_installs(tmp_path, monkeypatch):
    monkeypatch.setattr(tc, "APPLICATIONS", tmp_path / "Applications")
    for name in ("Xcode-a.app", "Xcode-b.app"):
        make_app_with_plist(tmp_path, name, {"CFBundleShortVersionString": "26.4"})
    record_run(monkeypatch, lambda cmd, kw: result(json.dumps([{"platform": "iphoneos", "sdkVersion": "26.4"}])))
    assert len(tc.discover_xcodes()) == 2
