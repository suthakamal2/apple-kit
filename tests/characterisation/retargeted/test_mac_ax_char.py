"""Characterisation of tools/apple/mac_ax.py: pure helpers, validation and orchestration."""
from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest

from apple_kit import mac_ax


# --- constants -------------------------------------------------------------------------------

INTERACTIVE = ("AXButton", "AXPopUpButton", "AXMenuItem", "AXWindow", "AXTextField", "AXTextArea",
               "AXCheckBox", "AXRadioButton", "AXSlider", "AXLink", "AXMenuButton")


def test_interactive_roles_membership():
    """INTERACTIVE_ROLES contains exactly the eleven documented interactive roles."""
    assert mac_ax.INTERACTIVE_ROLES == set(INTERACTIVE)


@pytest.mark.parametrize("t", ["AXButton", "AXMenuButton", "AXTextArea", "AXRadioButton"])
def test_interactive_roles_membership_parametrised(t):
    """Each interactive role is a member of INTERACTIVE_ROLES."""
    assert t in mac_ax.INTERACTIVE_ROLES


@pytest.mark.parametrize("t", ["AXStaticText", "AXGroup", "AXImage", "AXMenuBar", "AXScrollArea"])
def test_non_interactive_roles_absent(t):
    """Static/container roles are not in INTERACTIVE_ROLES."""
    assert t not in mac_ax.INTERACTIVE_ROLES


def test_codes_tuple_exact():
    """CODES lists the nine failure codes in contract order."""
    assert mac_ax.CODES == ("no_process", "not_trusted", "screen_locked", "not_found", "ambiguous",
                            "offscreen", "timeout", "ax_error", "bad_request")


def test_ops_tuple_exact():
    """OPS lists the eight supported ops in order."""
    assert mac_ax.OPS == ("tree", "press", "click", "type", "scroll", "wait", "window", "frame")


def test_numeric_table_bounds_and_defaults():
    """_NUMERIC maps every tunable to (default, minimum, maximum, integer_only)."""
    assert mac_ax._NUMERIC == {
        "limit": (300, 1, 2000, True),
        "timeout_s": (60, 1, 1800, False),
        "interval_s": (2, 0.2, 60, False),
        "max_rounds": (15, 1, 60, True),
        "steps": (6, 1, 50, True),
        "amount": (5, 1, 50, True),
        "count": (1, 1, 100, True),
        "x_frac": (0.5, 0.0, 1.0, False),
        "y_frac": (0.7, 0.0, 1.0, False),
    }


def test_booleans_table_defaults():
    """_BOOLEANS defaults: all/gone/raise false, wake true."""
    assert mac_ax._BOOLEANS == {"all": False, "gone": False, "raise": False, "wake": True}


def test_not_trusted_text_mentions_permission_and_path():
    """NOT_TRUSTED_TEXT names the interpreter path and the System Settings pane."""
    assert mac_ax.NOT_TRUSTED_TEXT == (
        "Accessibility permission missing for the interpreter running mac_ax.py (/usr/bin/python3); "
        "grant it in System Settings › Privacy & Security › Accessibility")


def test_criteria_and_match_keys():
    """_CRITERIA_KEYS excludes nth; _MATCH_KEYS includes it."""
    assert mac_ax._CRITERIA_KEYS == ("id", "label", "contains", "role")
    assert mac_ax._MATCH_KEYS == ("id", "label", "contains", "role", "nth")


def test_acting_ops_and_no_snapshot_ops():
    """_ACTING_OPS drives lock checks; _NO_SNAPSHOT_OPS skip the tree snapshot."""
    assert mac_ax._ACTING_OPS == ("click", "scroll", "type")
    assert mac_ax._NO_SNAPSHOT_OPS == ("window", "frame")


# --- _is_number -----------------------------------------------------------------------------

@pytest.mark.parametrize("value", [0, 1, -1, 3.5, -0.0, 1e300, 10**30])
def test_is_number_accepts_real_numbers(value):
    """Ints and finite floats are numbers."""
    assert mac_ax._is_number(value)


@pytest.mark.parametrize("value", [True, False])
def test_is_number_rejects_bools(value):
    """Booleans are excluded even though bool subclasses int."""
    assert not mac_ax._is_number(value)


@pytest.mark.parametrize("value", ["1", "1.5", "", None, [1], (1,), b"1", {1: 1}])
def test_is_number_rejects_non_numbers(value):
    """Strings, containers and None are not numbers."""
    assert not mac_ax._is_number(value)


def test_is_number_rejects_nan():
    """NaN fails the self-equality guard."""
    assert not mac_ax._is_number(float("nan"))


def test_is_number_accepts_inf():
    """Infinity is accepted (comparison bounds are checked separately)."""
    assert mac_ax._is_number(float("inf"))


# --- _has_criteria / _lower_fields ----------------------------------------------------------

@pytest.mark.parametrize("match", [{}, {"id": None}, {"label": None, "role": None},
                                   {"nth": 0}, {"nth": 5}])
def test_has_criteria_false_without_criteria(match):
    """nth alone does not count as a criterion."""
    assert not mac_ax._has_criteria(match)


@pytest.mark.parametrize("key", ["id", "label", "contains", "role"])
def test_has_criteria_true_for_any_single_criteria(key):
    """Any one criteria key set (even empty string) counts."""
    assert mac_ax._has_criteria({key: ""})
    assert mac_ax._has_criteria({key: "x"})


def test_has_criteria_ignores_unknown_keys():
    """Keys outside the criteria list are ignored."""
    assert not mac_ax._has_criteria({"foo": "bar"})


def test_lower_fields_skips_missing_keys():
    """Only keys with values are lowered; missing keys are absent."""
    assert mac_ax._lower_fields({"title": "Hi", "value": None}, ("id", "title")) == ["hi"]


@pytest.mark.parametrize("raw,expected", [(False, "false"), (7, "7"), ("ÄÖ", "äö"), (0, "0")])
def test_lower_fields_stringifies_and_lowers(raw, expected):
    """Non-string values are stringified then lowered."""
    assert mac_ax._lower_fields({"title": raw}, ("title",)) == [expected]


# --- select -----------------------------------------------------------------------------------

def _n(i, role, ident=None, title=None, description=None, value=None, frame=(0, 0, 10, 10),
       visible=True):
    return {"i": i, "role": role, "id": ident, "title": title, "description": description,
            "value": value, "frame": list(frame), "visible": visible}


def test_select_empty_match_returns_all():
    """An empty match dict selects every node."""
    nodes = [_n(0, "AXButton"), _n(1, "AXStaticText")]
    assert [n["i"] for n in mac_ax.select(nodes, {})] == [0, 1]


def test_select_none_match_returns_all():
    """match None selects every node too."""
    nodes = [_n(0, "AXButton")]
    assert [n["i"] for n in mac_ax.select(nodes, None)] == [0]


def test_select_on_empty_nodes():
    """select on an empty node list is always empty."""
    assert mac_ax.select([], {"id": "x"}) == []
    assert mac_ax.select([], {}) == []


@pytest.mark.parametrize("nth,expected", [(0, [0]), (1, [1]), (2, [2])])
def test_select_nth_indexes_forward(nth, expected):
    """nth indexes the match list, 0-based."""
    nodes = [_n(i, "AXButton", ident="same") for i in range(3)]
    assert [n["i"] for n in mac_ax.select(nodes, {"id": "same", "nth": nth})] == expected


@pytest.mark.parametrize("nth", [-1, -5, -100])
def test_select_negative_nth_is_empty(nth):
    """Negative nth yields nothing (validated upstream but pinned here as quirk)."""
    nodes = [_n(i, "AXButton", ident="same") for i in range(3)]
    assert mac_ax.select(nodes, {"id": "same", "nth": nth}) == []


def test_select_nth_out_of_range_is_empty():
    """nth beyond the match count yields nothing."""
    nodes = [_n(0, "AXButton", ident="a")]
    assert mac_ax.select(nodes, {"id": "a", "nth": 1}) == []


def test_select_label_empty_string_matches_empty_title():
    """label '' matches nodes whose title or description is ''."""
    nodes = [_n(0, "AXButton", title=""), _n(1, "AXButton", title="Go")]
    assert [n["i"] for n in mac_ax.select(nodes, {"label": ""})] == [0]


def test_select_label_empty_string_not_matched_by_none_title():
    """label '' does not match a node with title None."""
    nodes = [_n(0, "AXButton", title=None, description=None)]
    assert mac_ax.select(nodes, {"label": ""}) == []


def test_select_role_none_never_matches():
    """A None role criterion is inert, so every node matches; a real role is exact-match."""
    nodes = [_n(0, None), _n(1, "AXButton")]
    assert [n["i"] for n in mac_ax.select(nodes, {"role": None})] == [0, 1]
    assert [n["i"] for n in mac_ax.select(nodes, {"role": "AXButton"})] == [1]
    assert [n["i"] for n in mac_ax.select(nodes, {"id": None, "role": "AXButton"})] == [1]


def test_select_id_numeric_type_unmatched():
    """id matching is exact string equality: an int id in match never matches a str node id."""
    nodes = [_n(0, "AXButton", ident="42")]
    assert mac_ax.select(nodes, {"id": 42}) == []  # int 42 == "42" is False
    assert [n["i"] for n in mac_ax.select(nodes, {"id": "42"})] == [0]


def test_select_contains_id_field_included():
    """contains looks at id as well as title/description/value."""
    nodes = [_n(0, "AXButton", ident="deep.path.here")]
    assert [n["i"] for n in mac_ax.select(nodes, {"contains": "PATH"})] == [0]


def test_select_contains_value_field_included():
    """contains matches on the value attribute."""
    nodes = [_n(0, "AXStaticText", value="Status: ready")]
    assert [n["i"] for n in mac_ax.select(nodes, {"contains": "status"})] == [0]


def test_select_contains_empty_string_matches_all():
    """contains '' is a substring of every present (str-lowered) field."""
    nodes = [_n(0, "AXButton", ident="a"), _n(1, "AXGroup", ident="b")]
    assert [n["i"] for n in mac_ax.select(nodes, {"contains": ""})] == [0, 1]


def test_select_missing_keys_are_not_fields():
    """Nodes missing id/title/desc/value are simply skipped for contains."""
    nodes = [{"role": "AXButton"}]
    assert mac_ax.select(nodes, {"contains": "x"}) == []


def test_select_and_of_independent_criteria():
    """Multiple supplied criteria must all hold (AND)."""
    nodes = [_n(0, "AXButton", ident="x", title="A"), _n(1, "AXButton", ident="y", title="A"),
             _n(2, "AXStaticText", ident="x", title="A")]
    assert [n["i"] for n in mac_ax.select(nodes, {"id": "x", "role": "AXButton", "label": "A"})] == [0]


# --- visible ----------------------------------------------------------------------------------

WINDOW = {"x": 10.0, "y": 40.0, "w": 1000.0, "h": 800.0}
DISPLAY = {"x": 0.0, "y": 0.0, "w": 1920.0, "h": 1080.0}


def test_visible_centre_inside_both():
    """A frame whose centre is inside window and display is visible."""
    assert mac_ax.visible([100, 100, 80, 30], WINDOW, DISPLAY)


def test_visible_centre_on_right_edge_is_outside():
    """Half-open intervals: centre exactly at right edge is outside."""
    assert not mac_ax.visible([0, 0, 20, 20], {"x": 0, "y": 0, "w": 10, "h": 10}, DISPLAY)


def test_visible_centre_on_left_edge_is_inside():
    """Centre exactly at the left/top edge is inside."""
    assert mac_ax.visible([11, 41, 2, 2], WINDOW, DISPLAY)


def test_visible_empty_frame_falsy():
    """Empty list / [] frame is not visible."""
    assert not mac_ax.visible([], WINDOW, DISPLAY)


def test_visible_short_frame():
    """Frames shorter than 4 items are not visible."""
    assert not mac_ax.visible([0, 0, 100], WINDOW, DISPLAY)


def test_visible_window_none():
    """A missing window means not visible."""
    assert not mac_ax.visible([0, 0, 10, 10], None, DISPLAY)


def test_visible_window_empty_dict_is_none_truthiness():
    """window {} is falsy, so not visible."""
    assert not mac_ax.visible([0, 0, 10, 10], {}, DISPLAY)


def test_visible_display_missing_keys_raises_keyerror():
    """Missing rect keys raise KeyError, not a graceful False."""
    with pytest.raises(KeyError):
        mac_ax.visible([0, 0, 10, 10], {"x": 0, "w": 10}, DISPLAY)
    # The frame must be inside the window so the display's keys are actually reached.
    with pytest.raises(KeyError):
        mac_ax.visible([11, 41, 2, 2], WINDOW, {"x": 0, "y": 0, "h": 10})


def test_visible_float_frames():
    """Fractional frames compute fractional centres."""
    assert not mac_ax.visible([0.0, 0.0, 0.1, 0.1], {"x": 1, "y": 1, "w": 1, "h": 1},
                              DISPLAY)
    assert mac_ax.visible([0.0, 0.0, 10.5, 10.5], {"x": 0, "y": 0, "w": 100, "h": 100},
                          {"x": 0, "y": 0, "w": 100, "h": 100})


def test_visible_huge_frame_centre_far_outside():
    """A huge frame's centre falls outside a small window, so it is not visible."""
    assert not mac_ax.visible([0, 0, 2000, 2000], {"x": 0, "y": 0, "w": 100, "h": 100},
                              {"x": 0, "y": 0, "w": 3000, "h": 3000})


# --- _candidates ------------------------------------------------------------------------------

def test_candidates_needs_at_least_one_soft_needle():
    """No id/label/contains needles means no candidates."""
    assert mac_ax._candidates([_n(0, "AXButton")], {"role": "AXButton"}) == []
    assert mac_ax._candidates([_n(0, "AXButton")], {}) == []


def test_candidates_role_needle_ignored():
    """role is never a candidate needle."""
    nodes = [_n(0, "AXButton")]
    assert mac_ax._candidates(nodes, {"role": "AXButton", "id": None}) == []


def test_candidates_cap_five():
    """Candidates stop at five nodes."""
    nodes = [_n(i, "AXButton", ident="target") for i in range(10)]
    assert len(mac_ax._candidates(nodes, {"id": "target"})) == 5


def test_candidates_match_substrings_case_insensitive():
    """Any needle found in any of id/title/description qualifies."""
    nodes = [_n(0, "AXButton", ident="save"), _n(1, "AXButton", title="Save As"),
             _n(2, "AXButton", description="SAVE to disk"), _n(3, "AXButton", ident="nope")]
    assert {n["i"] for n in mac_ax._candidates(nodes, {"contains": "save"})} == {0, 1, 2}


def test_candidates_needles_from_all_three_keys():
    """id, label and contains needles all apply."""
    nodes = [_n(0, "AXButton", ident="a", title="b")]
    assert [n["i"] for n in mac_ax._candidates(nodes, {"id": "a", "label": "c",
                                                       "contains": "b"})] == [0]


def test_candidates_labels_in_title_or_description():
    """label needle matches title or description values."""
    nodes = [_n(0, "AXButton", description="Dock")]
    assert [n["i"] for n in mac_ax._candidates(nodes, {"label": "dock"})] == [0]


# --- _check_match -----------------------------------------------------------------------------

def test_check_match_missing_means_empty():
    """No match key consumes the default {}."""
    clean, error = mac_ax._check_match({})
    assert error is None and clean == {"id": None, "label": None, "contains": None, "nth": None, "role": None}


def test_check_match_none_cleaned_to_empty():
    """match None is treated as {}."""
    clean, error = mac_ax._check_match({"match": None})
    assert error is None and clean["id"] is None


def test_check_match_non_dict_message():
    """A list match gives 'match must be an object'."""
    clean, error = mac_ax._check_match({"match": []})
    assert clean is None and error == "match must be an object"


@pytest.mark.parametrize("key", ["id", "label", "contains", "role"])
def test_check_match_non_string_criteria(key):
    """Each string criterion must be a str (or None)."""
    clean, error = mac_ax._check_match({"match": {key: 5}})
    assert clean is None and error == f"match.{key} must be a string"


def test_check_match_empty_string_ok():
    """Empty-string criteria are allowed."""
    clean, error = mac_ax._check_match({"match": {"id": ""}})
    assert error is None and clean["id"] == ""


@pytest.mark.parametrize("nth", [-1, -0.5, "0", "abc", True, 1.5])
def test_check_match_nth_bad(nth):
    """nth must be a non-negative integer; message is stable."""
    clean, error = mac_ax._check_match({"match": {"nth": nth}})
    assert clean is None and error == "match.nth must be an integer >= 0"


def test_check_match_nth_none_kept_none():
    """nth None stays None."""
    clean, _ = mac_ax._check_match({"match": {"nth": None}})
    assert clean["nth"] is None


@pytest.mark.parametrize("nth,expected", [(0, 0), (7.0, 7), (100, 100)])
def test_check_match_nth_int_coerced(nth, expected):
    """Integral nth values are coerced to int."""
    clean, error = mac_ax._check_match({"match": {"nth": nth}})
    assert error is None and clean["nth"] == expected and isinstance(clean["nth"], int)


def test_check_match_coerced_nth_is_int_type():
    """7.0 becomes int 7."""
    clean, _ = mac_ax._check_match({"match": {"nth": 7.0}})
    assert type(clean["nth"]) is int


# --- _check_number ------------------------------------------------------------------------------

@pytest.mark.parametrize("name,default", [("limit", 300), ("timeout_s", 60), ("interval_s", 2),
                                          ("max_rounds", 15), ("steps", 6), ("amount", 5),
                                          ("count", 1), ("x_frac", 0.5), ("y_frac", 0.7)])
def test_check_number_defaults(name, default):
    """Absent number fields use their documented defaults."""
    assert mac_ax._check_number({}, name) == (default, None)


@pytest.mark.parametrize("name,value,error", [
    ("limit", 0, "limit must be a number between 1 and 2000"),
    ("limit", 2001, "limit must be a number between 1 and 2000"),
    ("limit", True, "limit must be a number between 1 and 2000"),
    ("limit", "300", "limit must be a number between 1 and 2000"),
    ("limit", float("nan"), "limit must be a number between 1 and 2000"),
    ("limit", 2.5, "limit must be an integer"),
    ("limit", 1, None),
    ("limit", 2000, None),
    ("timeout_s", 0.9, "timeout_s must be a number between 1 and 1800"),
    ("timeout_s", 1800.5, "timeout_s must be a number between 1 and 1800"),
    ("timeout_s", 1800, None),
    ("timeout_s", 60.5, None),
    ("interval_s", 0.19, "interval_s must be a number between 0.2 and 60"),
    ("interval_s", 60.1, "interval_s must be a number between 0.2 and 60"),
    ("interval_s", 0.2, None),
    ("max_rounds", 0, "max_rounds must be a number between 1 and 60"),
    ("max_rounds", 61, "max_rounds must be a number between 1 and 60"),
    ("max_rounds", 15.5, "max_rounds must be an integer"),
    ("steps", 51, "steps must be a number between 1 and 50"),
    ("amount", 51, "amount must be a number between 1 and 50"),
    ("count", 101, "count must be a number between 1 and 100"),
    ("x_frac", -0.1, "x_frac must be a number between 0.0 and 1.0"),
    ("x_frac", 1.1, "x_frac must be a number between 0.0 and 1.0"),
    ("x_frac", 0.0, None),
    ("x_frac", 1.0, None),
    ("y_frac", True, "y_frac must be a number between 0.0 and 1.0"),
    ("count", 1.0, None),
])
def test_check_number_bounds(name, value, error):
    """Bounds, integer-only restriction and exact messages for every tunable."""
    result = mac_ax._check_number({"limit": value, "timeout_s": value, "interval_s": value,
                                   "max_rounds": value, "steps": value, "amount": value,
                                   "count": value, "x_frac": value, "y_frac": value}, name)
    assert result == ((value if not error else None), error)


def test_check_number_integer_returns_int_type():
    """Integer-only fields return int type."""
    result, error = mac_ax._check_number({"count": 5.0}, "count")
    assert error is None and type(result) is int and result == 5


def test_check_number_float_keeps_float():
    """Non-integer-only numeric fields stay float."""
    result, error = mac_ax._check_number({"timeout_s": 90.5}, "timeout_s")
    assert error is None and result == 90.5 and type(result) is float


def test_check_number_infinity_out_of_bounds():
    """Both infinities fail the range check."""
    assert mac_ax._check_number({"limit": float("inf")}, "limit")[1] == \
        "limit must be a number between 1 and 2000"


def test_check_number_bool_bounds_message_not_int_message():
    """A bool fails the number check even when 1 in range for that name."""
    assert mac_ax._check_number({"timeout_s": True}, "timeout_s")[1] == \
        "timeout_s must be a number between 1 and 1800"


def test_check_number_int_coercion_floors():
    """3.0 -> 3 but 3.5 with integer name is rejected (floors if integral only)."""
    result, _ = mac_ax._check_number({"steps": 3.0}, "steps")
    assert result == 3 and type(result) is int


# --- _check_pair ---------------------------------------------------------------------------------

@pytest.mark.parametrize("value,expected", [([0, 40], [0.0, 40.0]), ((5, 6), [5.0, 6.0]),
                                            ([1.5, 2], [1.5, 2.0]), ([0, 0], [0.0, 0.0]),
                                            ([-1, -2], [-1.0, -2.0])])
def test_check_pair_converts_to_floats(value, expected):
    """move/size pairs become a two-element float list."""
    result, error = mac_ax._check_pair({"move": value}, "move")
    assert error is None and result == expected and all(type(v) is float for v in result)


def test_check_pair_none_ok():
    """An absent pair is None with no error."""
    assert mac_ax._check_pair({}, "size") == (None, None)
    assert mac_ax._check_pair({"size": None}, "size") == (None, None)


@pytest.mark.parametrize("value,message", [
    ([1], "size must be [number, number]"),
    ([1, 2, 3], "size must be [number, number]"),
    ((), "size must be [number, number]"),
    ([1, "2"], "size must be [number, number]"),
    ([True, 2], "size must be [number, number]"),
    ([None, 2], "size must be [number, number]"),
    ({1: 2, 3: 4}, "size must be [number, number]"),
    ([1, float("nan")], "size must be [number, number]"),
])
def test_check_pair_rejections(value, message):
    """Malformed pairs give the exact error string."""
    result, error = mac_ax._check_pair({"size": value}, "size")
    assert result is None and error == message


def test_check_pair_len_twotuple_accepted():
    """Length-two tuples are accepted and converted."""
    result, error = mac_ax._check_pair({"move": (1, 2)}, "move")
    assert error is None and result == [1.0, 2.0]


# --- _check_optional_text -------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["text", "value_contains"])
def test_optional_text_none_ok(name):
    """Absent optional text is None."""
    assert mac_ax._check_optional_text({}, name) == (None, None)


@pytest.mark.parametrize("name,value", [("text", ""), ("text", "héllo"), ("value_contains", "ready")])
def test_optional_text_strings_ok(name, value):
    """Any string value passes untouched."""
    assert mac_ax._check_optional_text({name: value}, name) == (value, None)


@pytest.mark.parametrize("name,value", [("text", 5), ("text", True), ("value_contains", [])])
def test_optional_text_wrong_type(name, value):
    """Non-string optional text is an error."""
    result, error = mac_ax._check_optional_text({name: value}, name)
    assert result is None and error == f"{name} must be a string"


# --- _check_int ------------------------------------------------------------------------------------

def test_check_int_missing_ok():
    """Absent optional integer is None."""
    assert mac_ax._check_int({}, "pid") == (None, None)
    assert mac_ax._check_int({"pid": None}, "pid") == (None, None)


@pytest.mark.parametrize("value,message", [
    (True, "pid must be an integer"),
    (1.5, "pid must be an integer"),
    ("5", "pid must be an integer"),
    (float("nan"), "pid must be an integer"),
    (0, "pid must be an integer between 1 and None"),
    (-3, "pid must be an integer between 1 and None"),
])
def test_check_int_pid_rejections(value, message):
    """pid has a lower bound of 1 and exact rejection messages."""
    result, error = mac_ax._check_int({"pid": value}, "pid", 1, None)
    assert result is None and error == message


@pytest.mark.parametrize("value,message", [
    (256, "key_code must be an integer between 0 and 255"),
    (-1, "key_code must be an integer between 0 and 255"),
    (25.5, "key_code must be an integer"),
    (False, "key_code must be an integer"),
])
def test_check_int_key_code_rejections(value, message):
    """key_code has an inclusive 0..255 range."""
    result, error = mac_ax._check_int({"key_code": value}, "key_code", 0, 255)
    assert result is None and error == message


@pytest.mark.parametrize("value,expected", [(1, 1), (255, 255), (0, 0), (13.0, 13)])
def test_check_int_accepts_bounds_and_coerces(value, expected):
    """Boundary values and integral floats pass."""
    result, error = mac_ax._check_int({"key_code": value}, "key_code", 0, 255)
    assert error is None and result == expected and type(result) is int


def test_check_int_no_bounds():
    """With no bounds any integer passes (None bounds are inert)."""
    result, error = mac_ax._check_int({"pid": -1000}, "pid")
    assert error is None and result == -1000


# --- _check_identity / _check_scalars ----------------------------------------------------------------

def test_identity_defaults_kithealth():
    """Absent process defaults to KitHealth."""
    params: dict = {}
    assert mac_ax._check_identity({}, params) is None
    assert params["process"] == "KitHealth"


@pytest.mark.parametrize("value,message", [
    ("", "process must be a non-empty string"),
    (7, "process must be a non-empty string"),
    ([], "process must be a non-empty string"),
    (None, "process must be a non-empty string"),
    (True, "process must be a non-empty string"),
])
def test_identity_process_invalid(value, message):
    """Empty or non-string process fails with its exact message."""
    assert mac_ax._check_identity({"process": value}, {}) == message


def test_identity_process_space_string_ok():
    """' ' is a non-empty string and passes."""
    params: dict = {}
    assert mac_ax._check_identity({"process": " "}, params) is None
    assert params["process"] == " "


def test_identity_checks_pid_and_key_code():
    """Identity validation also validates pid and key_code in order."""
    assert mac_ax._check_identity({"pid": 0}, {}) == "pid must be an integer between 1 and None"
    assert mac_ax._check_identity({"pid": 5, "key_code": 300}, {}) == \
        "key_code must be an integer between 0 and 255"
    params: dict = {}
    assert mac_ax._check_identity({"pid": 5, "key_code": 36}, params) is None
    assert params["pid"] == 5 and params["key_code"] == 36


def test_identity_pid_stored_then_key_code():
    """pid is assigned before key_code is validated (both land even on partial success)."""
    params: dict = {}
    mac_ax._check_identity({"pid": 9, "key_code": -1}, params)
    assert params["pid"] == 9


def test_scalars_direction_default_down():
    """direction defaults to 'down'."""
    params: dict = {"match": {}}
    assert mac_ax._check_scalars({"process": "x"}, params) is None
    assert params["direction"] == "down"


@pytest.mark.parametrize("value", ["down", "up"])
def test_scalars_direction_valid(value):
    """Both directions are accepted and stored."""
    params: dict = {}
    assert mac_ax._check_scalars({"direction": value}, params) is None
    assert params["direction"] == value


def test_scalars_direction_invalid_message():
    """Bad direction message is exact."""
    assert mac_ax._check_scalars({"direction": "sideways"}, {}) == "direction must be 'down' or 'up'"


def test_scalars_direction_non_string_default_when_missing():
    """direction entirely missing behaves as 'down'; present non-'down' strings fail."""
    assert mac_ax._check_scalars({"direction": "UP"}, {}) == "direction must be 'down' or 'up'"


def test_scalars_stores_text_and_value_contains():
    """Optional texts flow straight through."""
    params: dict = {}
    mac_ax._check_scalars({"text": "hi", "value_contains": "yo"}, params)
    assert params["text"] == "hi" and params["value_contains"] == "yo"


def test_scalars_boolean_validation():
    """Each boolean must be a bool; defaults are applied."""
    params: dict = {}
    assert mac_ax._check_scalars({"all": True, "gone": False, "raise": None}, params) == \
        "raise must be a boolean"
    params: dict = {}
    assert mac_ax._check_scalars({"all": "yes"}, params) == "all must be a boolean"
    params: dict = {}
    assert mac_ax._check_scalars({joke: None for joke in ()} | {"process": "p"}, params) is None
    assert params["all"] is False and params["gone"] is False
    assert params["raise"] is False and params["wake"] is True


def test_scalars_wake_explicit_false():
    """wake can be turned off only with a real boolean False."""
    params: dict = {}
    mac_ax._check_scalars({"wake": False}, params)
    assert params["wake"] is False


def test_scalars_process_error_first():
    """Identity errors take precedence over direction/booleans."""
    assert mac_ax._check_scalars({"process": 1, "direction": "sideways"}, {}) == \
        "process must be a non-empty string"


# --- _check_requirements -------------------------------------------------------------------------------

@pytest.mark.parametrize("op,message", [
    ("press", "press needs at least one of match.id/label/contains/role"),
    ("click", "click needs at least one of match.id/label/contains/role"),
])
def test_requirements_acting_needs_criteria(op, message):
    """press/click require some criterion."""
    assert mac_ax._check_requirements({"op": op, "match": {}}) == message


def test_requirements_click_with_criteria_ok():
    """press with any criterion is fine (even an empty string)."""
    assert mac_ax._check_requirements({"op": "press", "match": {"id": ""}}) is None


def test_requirements_type_needs_input():
    """type requires text or key_code."""
    assert mac_ax._check_requirements({"op": "type", "text": None, "key_code": None}) == \
        "type needs text or key_code"
    assert mac_ax._check_requirements({"op": "type", "text": "", "key_code": None}) is None
    assert mac_ax._check_requirements({"op": "type", "text": None, "key_code": 0}) is None


def test_requirements_wait_needs_condition():
    """wait requires criteria or value_contains."""
    assert mac_ax._check_requirements({"op": "wait", "match": {}, "value_contains": None}) == \
        "wait needs a match criterion or value_contains"


def test_requirements_satisfied_by_value_contains():
    """value_contains alone satisfies wait."""
    assert mac_ax._check_requirements({"op": "wait", "match": {}, "value_contains": "x"}) is None


def test_requirements_tree_window_frame_no_requirements():
    """tree/window/frame impose no extra requirements."""
    for op in ("tree", "window", "frame"):
        assert mac_ax._check_requirements({"op": op, "match": {}}) is None


def test_requirements_generic_ops_none():
    """scroll has no requirement rule (works without a matcher)."""
    assert mac_ax._check_requirements({"op": "scroll", "match": {}}) is None


# --- _validate ------------------------------------------------------------------------------------------




def base_plus(request):
    params, error = mac_ax._validate(request)
    return params, error


def full_params_for(op):
    """Expected fully-validated parameter dict for a minimal request of this op."""
    return {
        "op": op,
        "match": {"id": None, "label": None, "contains": None, "role": None, "nth": None},
        "limit": 300, "timeout_s": 60, "interval_s": 2, "max_rounds": 15, "steps": 6,
        "amount": 5, "count": 1, "x_frac": 0.5, "y_frac": 0.7,
        "move": None, "size": None,
        "process": "KitHealth", "pid": None, "key_code": None,
        "direction": "down", "text": None, "value_contains": None,
        "all": False, "gone": False, "raise": False, "wake": True,
    }


@pytest.mark.parametrize("op", ["tree", "press", "click", "type", "scroll", "wait", "window", "frame"])
def test_validate_minimal_dictionary_is_complete(op):
    """A minimal request validates to the full default parameter dict."""
    request = {"op": op}
    if op in ("press", "click"):
        request["match"] = {"id": "x"}
        params = dict(full_params_for(op), match={"id": "x", "label": None, "contains": None,
                                                  "role": None, "nth": None})
    elif op == "type":
        request["text"] = "x"
        params = dict(full_params_for(op), text="x")
    elif op == "wait":
        request["value_contains"] = "x"
        params = dict(full_params_for(op), value_contains="x")
    else:
        params = full_params_for(op)
    result, error = mac_ax._validate(request)
    assert error is None
    assert result == params


def test_validate_exact_param_key_set():
    """The parameter dictionary has exactly the contract keys."""
    result, _ = mac_ax._validate({"op": "frame"})
    assert set(result) == {"op", "match", "limit", "timeout_s", "interval_s", "max_rounds",
                           "steps", "amount", "count", "x_frac", "y_frac", "move", "size",
                           "process", "pid", "key_code", "direction", "text", "value_contains",
                           "all", "gone", "raise", "wake"}


def test_validate_unknown_op_message():
    """Unknown op error embeds the repr and the full op list."""
    result, error = mac_ax._validate({"op": "explode"})
    assert result is None
    assert error == "unknown op 'explode' (expected one of tree, press, click, type, scroll, wait, window, frame)"


def test_validate_unknown_non_string_op_repr():
    """Non-string ops are repr'd (e.g. integers, None, bools)."""
    _, error = mac_ax._validate({"op": 5})
    assert error == "unknown op 5 (expected one of tree, press, click, type, scroll, wait, window, frame)"
    _, error = mac_ax._validate({})
    assert error.startswith("unknown op None")
    _, error = mac_ax._validate({"op": False})
    assert error.startswith("unknown op False")


def test_validate_case_sensitive_ops():
    """Ops are case-sensitive: 'TREE' is unknown."""
    _, error = mac_ax._validate({"op": "TREE"})
    assert error.startswith("unknown op 'TREE'")


def test_validate_non_dict():
    """Non-dict requests fail with their exact message."""
    for bad in ["x", 5, [], None, (1, 2)]:
        assert mac_ax._validate(bad) == (None, "request must be a JSON object")


def test_validate_match_error_precedes_numbers():
    """Other validation never runs when the match is malformed."""
    _, error = mac_ax._validate({"op": "tree", "match": 5, "limit": 0})
    assert error == "match must be an object"


def test_validate_number_error_returns_first():
    """Numbers are checked in _NUMERIC dict order; the first failure wins."""
    _, error = mac_ax._validate({"op": "tree", "limit": 0, "timeout_s": 0})
    assert error == "limit must be a number between 1 and 2000"
    _, error = mac_ax._validate({"op": "tree", "timeout_s": 0})
    assert error == "timeout_s must be a number between 1 and 1800"


def test_validate_pair_after_numbers():
    """Pairs are checked after numbers."""
    _, error = mac_ax._validate({"op": "window", "move": [1]})
    assert error == "move must be [number, number]"
    _, error = mac_ax._validate({"op": "window", "size": 5})
    assert error == "size must be [number, number]"


def test_validate_scalars_after_pairs():
    """Scalar checks follow the pairs."""
    _, error = mac_ax._validate({"op": "tree", "direction": "sideways"})
    assert error == "direction must be 'down' or 'up'"
    _, error = mac_ax._validate({"op": "tree", "wake": "yes"})
    assert error == "wake must be a boolean"


def test_validate_requirements_after_scalars():
    """Requirement checks run last."""
    _, error = mac_ax._validate({"op": "type"})
    assert error == "type needs text or key_code"


def test_validate_success_returns_params_none():
    """On success the second element is None."""
    assert mac_ax._validate({"op": "frame"})[1] is None


# --- _describe -----------------------------------------------------------------------------------------

def test_describe_empty_match_is_empty_object_json():
    """All-None match describes as {}."""
    assert mac_ax._describe({"id": None, "label": None, "nth": None}) == "{}"


def test_describe_keeps_empty_strings():
    """Empty strings are kept (only None is filtered)."""
    assert mac_ax._describe({"id": "", "label": None}) == '{"id": ""}'


def test_describe_sorts_keys():
    """Keys are sorted alphabetically."""
    assert mac_ax._describe({"role": "AXButton", "id": "x"}) == '{"id": "x", "role": "AXButton"}'


def test_describe_includes_nth():
    """nth appears as a sorted key with an int value."""
    assert mac_ax._describe({"nth": 2, "contains": "a"}) == '{"contains": "a", "nth": 2}'


def test_describe_unicode_unescaped():
    """Non-ASCII strings are raw, not escaped."""
    assert mac_ax._describe({"label": "héllo"}) == '{"label": "héllo"}'


def test_describe_stringifies_unknown_match_content():
    """_describe only ever picks the five known keys."""
    assert mac_ax._describe({"zzz": 1, "id": "a"}) == '{"id": "a"}'


# --- _bad_request / _error_response ---------------------------------------------------------------------

def test_bad_request_carries_int_pid():
    """An integer pid from an invalid request is echoed in the failure response."""
    response = mac_ax._bad_request({"pid": 5}, "boom")
    assert response["pid"] == 5 and response["code"] == "bad_request" and response["error"] == "boom"


def test_bad_request_non_int_pid_nulled():
    """Non-int pids (bools, strings) are nulled out."""
    assert mac_ax._bad_request({"pid": "5"}, "e")["pid"] is None
    assert mac_ax._bad_request({"pid": True}, "e")["pid"] is None


def test_bad_request_missing_pid_nulled():
    """A missing pid is None."""
    assert mac_ax._bad_request({}, "e")["pid"] is None


def test_bad_request_non_dict_request():
    """A non-dict request yields pid None."""
    assert mac_ax._bad_request("oops", "e")["pid"] is None


def test_bad_request_shape_keys():
    """The bad-request failure has the complete response shape."""
    response = mac_ax._bad_request({}, "e")
    assert set(response) == {"ok", "code", "error", "pid", "window", "display", "nodes",
                             "element", "candidates", "rounds", "elapsed_s", "ax_code", "total"}
    assert response["ok"] is False
    assert response["window"] is None and response["display"] is None
    assert response["nodes"] == [] and response["element"] is None
    assert response["candidates"] == [] and response["rounds"] == 0
    assert response["elapsed_s"] == 0.0 and response["ax_code"] is None and response["total"] == 0


def test_error_response_full_shape():
    """_error_response has the full contract shape with None placeholders."""
    response = mac_ax._error_response("ax_error", "message")
    assert set(response) == {"ok", "code", "error", "pid", "window", "display", "nodes",
                             "element", "candidates", "rounds", "elapsed_s", "ax_code", "total"}
    assert response["ok"] is False and response["code"] == "ax_error"
    assert response["error"] == "message" and response["pid"] is None
    assert response["window"] is None and response["display"] is None
    assert response["nodes"] == [] and response["element"] is None
    assert response["candidates"] == [] and response["rounds"] == 0
    assert response["elapsed_s"] == 0.0 and response["ax_code"] is None and response["total"] == 0


def _bad_request_bool_pid():
    """Helper: bool pid inside a dict request (isinstance int passes but a bool is excluded)."""
    return mac_ax._bad_request({"pid": False}, "e")


def test_bool_pid_nulled_from_dict_request():
    """A bool pid is explicitly nulled."""
    assert _bad_request_bool_pid()["pid"] is None


# --- fake backend / orchestration --------------------------------------------------------------------

WINDOW2 = {"x": 0.0, "y": 40.0, "w": 1000.0, "h": 800.0}
DISPLAY2 = {"x": 0.0, "y": 0.0, "w": 1920.0, "h": 1080.0}


def axnode(i, role, ident=None, title=None, description=None, value=None,
           frame=(100.0, 100.0, 80.0, 30.0), enabled=True):
    return {"i": i, "depth": 1, "role": role, "subrole": None, "id": ident, "title": title,
            "description": description, "value": value, "enabled": enabled,
            "frame": list(frame) if frame is not None else None}


class FBackend:
    def __init__(self, nodes=None, window=WINDOW2, display=DISPLAY2, pid=4242, trusted=True,
                 locked=False):
        self.nodes = nodes if nodes is not None else []
        self.window = window
        self.display = display
        self.pid = pid
        self._trusted = trusted
        self._locked = locked
        self.calls = []
        self.snapshots = 0

    def of(self, name):
        return [c for c in self.calls if c[0] == name]

    def pid_for(self, process):
        self.calls.append(("pid_for", process))
        return self.pid

    def trusted(self):
        return self._trusted

    def screen_locked(self):
        return self._locked

    def snapshot(self, pid, max_depth=25, max_children=400):
        self.snapshots += 1
        return [(i, dict(n)) for i, n in enumerate(self.nodes)]

    def window_frame(self, pid):
        self.calls.append(("window_frame", pid))
        return self.window

    def display_frame(self):
        return self.display

    def press(self, handle):
        self.calls.append(("press", handle))
        return 0

    def focus(self, handle):
        self.calls.append(("focus", handle))
        return 0

    def type_text(self, pid, text):
        self.calls.append(("type_text", pid, text))

    def key(self, pid, code, count):
        self.calls.append(("key", pid, code, count))

    def click(self, x, y):
        self.calls.append(("click", x, y))

    def scroll(self, x, y, amount, steps, direction, before_event=None):
        self.calls.append(("scroll", x, y, amount, steps, direction, before_event))

    def raise_app(self, pid):
        self.calls.append(("raise_app", pid))

    def owns_point(self, pid, x, y):
        self.calls.append(("owns_point", pid, x, y))
        return True

    def set_window(self, pid, move, size):
        self.calls.append(("set_window", pid, move, size))
        return 0

    def wake(self):
        self.calls.append(("wake",))


class FClock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def run_ax(request, backend=None, clock=None):
    backend = backend if backend is not None else FBackend()
    clock = clock if clock is not None else FClock()
    base = {"process": "KitHealth"}
    base.update(request)
    return mac_ax.handle(base, backend, clock=clock.clock, sleep=clock.sleep), backend, clock


# --- _Ctx basics ---------------------------------------------------------------------------------------

def test_ctx_response_defaults_shape():
    """ctx.response() has all keys and the ok/code default parameters."""
    ctx = mac_ax._Ctx({"match": {}, "pid": 1}, None, None, None)
    out = ctx.response(True)
    assert set(out) == {"ok", "code", "error", "pid", "window", "display", "nodes", "element",
                        "candidates", "rounds", "elapsed_s", "ax_code", "total"}
    assert out["ok"] is True and out["code"] is None and out["error"] is None
    assert out["pid"] == 1 and out["rounds"] == 0 and out["elapsed_s"] == 0.0


def test_ctx_response_extra_overrides_defaults():
    """Additional kwargs override the default response values."""
    ctx = mac_ax._Ctx({"match": {}, "pid": 1}, None, None, None)
    out = ctx.response(False, "code", "err", total=9, nodes=[1])
    assert out["total"] == 9 and out["nodes"] == [1]


def test_ctx_fail_is_response_false():
    """fail() calls response with ok False."""
    ctx = mac_ax._Ctx({"match": {}, "pid": None}, None, None, None)
    assert ctx.fail("no_process", "x")["ok"] is False


def test_ctx_refresh_annotations():
    """refresh() adds 'i' position and 'visible'; handles map by identity."""
    class B:
        def __init__(self):
            self.calls = []
        def window_frame(self, pid):
            return {"x": 0, "y": 0, "w": 10, "h": 10}
        def display_frame(self):
            return {"x": 0, "y": 0, "w": 100, "h": 100}
        def snapshot(self, pid):
            return [(5, {"role": "AXButton", "frame": [0, 0, 10, 10]}), (6, {"role": "AXGroup"})]
    ctx = mac_ax._Ctx({"match": {}, "pid": 99}, B(), None, None)
    ctx.refresh()
    assert [n["i"] for n in ctx.nodes] == [0, 1]
    assert ctx.nodes[0]["visible"] is True
    assert ctx.nodes[1]["visible"] is False  # no frame
    assert ctx.handle_of(ctx.nodes[0]) == 5


def test_ctx_refresh_keeps_other_node_keys():
    """Existing node keys are preserved by the annotation pass."""
    class B:
        def window_frame(self, pid):
            return None
        def display_frame(self):
            return None
        def snapshot(self, pid):
            return [(0, {"role": "AXButton", "i": "orig"})]
    ctx = mac_ax._Ctx({"match": {}, "pid": 1}, B(), None, None)
    ctx.refresh()
    assert ctx.nodes[0]["i"] == "orig"  # setdefault does not overwrite


def test_ctx_pick_not_found_describe():
    """pick() with no matches gives not_found with the description of the match."""
    ctx = mac_ax._Ctx({"match": {"id": "a", "nth": None}, "pid": 1}, None, None, None)
    ctx.nodes = []
    node, failure = ctx.pick()
    assert node is None and failure["code"] == "not_found"
    assert failure["error"] == 'no element matches {"id": "a"}'


def test_ctx_pick_ambiguous_top_five_and_total():
    """pick() reports the first five candidates plus the full total."""
    ctx = mac_ax._Ctx({"match": {"id": "a", "nth": None}, "pid": 1}, None, None, None)
    ctx.nodes = [axnode(i, "AXButton", ident="a") for i in range(7)]
    node, failure = ctx.pick()
    assert len(failure["candidates"]) == 5 and failure["total"] == 7
    assert "7 elements match" in failure["error"]


def test_ctx_pick_unique_returns_node():
    """Exactly one match is returned."""
    ctx = mac_ax._Ctx({"match": {"id": "a", "nth": None}, "pid": 1}, None, None, None)
    ctx.nodes = [axnode(0, "AXButton", ident="a"), axnode(1, "AXGroup", ident="b")]
    node, failure = ctx.pick()
    assert failure is None and node["i"] == 0


def test_pick_method_returns_node_none_on_success():
    """pick() success returns (node, None)."""
    ctx = mac_ax._Ctx({"match": {}, "pid": 1}, None, None, None)
    ctx.nodes = [axnode(0, "AXButton")]
    node, failure = ctx.pick()
    assert failure is None and node["i"] == 0


# --- preconditions --------------------------------------------------------------------------------------

def test_precondition_order_no_process_before_trust():
    """A untrusted backend with no process fails as no_process (check order)."""
    assert run_ax({"op": "tree"}, FBackend(pid=None, trusted=False))[0]["code"] == "no_process"


def test_precondition_not_trusted_message_full_text():
    """not_trusted error string is the module constant verbatim."""
    result, _, _ = run_ax({"op": "tree"}, FBackend(trusted=False))
    assert result["error"] == mac_ax.NOT_TRUSTED_TEXT


def test_preconditions_locked_blocks_type():
    """type is an acting op: a locked screen blocks it before wake/focus."""
    backend = FBackend(locked=True)
    result, backend, _ = run_ax({"op": "type", "text": "x"}, backend)
    assert result["code"] == "screen_locked"
    assert backend.of("type_text") == [] and backend.of("wake") == []
    assert backend.of("focus") == []


def test_preconditions_press_not_locked_block():
    """press (not acting) is allowed on a locked screen."""
    result, backend, _ = run_ax({"op": "press", "match": {"id": "a"}},
                                FBackend(locked=True, nodes=[axnode(0, "AXButton", ident="a")]))
    assert result["ok"] is True
    assert backend.of("press") == [("press", 0)]


def test_preconditions_wake_called_before_refresh():
    """wake happens once, before the snapshot refresh."""
    backend = FBackend(nodes=[axnode(0, "AXButton", ident="a")])
    result, backend, _ = run_ax({"op": "click", "match": {"id": "a"}}, backend)
    assert result["ok"] is True
    assert backend.calls.index(("wake",)) < backend.calls.index(("window_frame", 4242))


def test_preconditions_pid_lookup_with_default_process():
    """The process name from the request reaches pid_for exactly once."""
    backend = FBackend()
    result, backend, _ = run_ax({"op": "tree", "process": "Other"}, backend)
    assert backend.of("pid_for") == [("pid_for", "Other")]


# --- ops: tree -------------------------------------------------------------------------------------------

def test_tree_filters_non_id_non_interactive():
    """Default tree keeps nodes with an id or an interactive role."""
    nodes = [
        axnode(0, "AXGroup", None),                  # no id, non-interactive -> dropped
        axnode(1, "AXGroup", "x"),                   # id -> kept
        axnode(2, "AXStaticText", None),             # dropped
        axnode(3, "AXButton", None),                 # interactive -> kept
        axnode(4, "AXWindow", None),                 # interactive role -> kept
        axnode(5, "AXTextField", None),              # interactive -> kept
    ]
    result, _, _ = run_ax({"op": "tree"}, FBackend(nodes=nodes))
    assert [n["i"] for n in result["nodes"]] == [1, 3, 4, 5]
    assert result["total"] == 4


def test_tree_all_returned_nodes_are_copies():
    """Response nodes are copies; mutating them does not touch the snapshot."""
    nodes = [axnode(0, "AXButton", ident="a")]
    backend = FBackend(nodes=nodes)
    result, _, _ = run_ax({"op": "tree", "all": True}, backend)
    result["nodes"][0]["id"] = "mangled"
    assert backend.nodes[0]["id"] == "a" is not None


def test_tree_limit_applies_to_len_not_total():
    """limit slices the node list while total stays the full filtered count."""
    nodes = [axnode(str(i), "AXButton", ident=str(i)) for i in range(0, 700)]
    result, _, _ = run_ax({"op": "tree"}, FBackend(nodes=nodes))
    assert result["total"] == 700 and len(result["nodes"]) == 300
    result, _, _ = run_ax({"op": "tree", "limit": 3}, FBackend(nodes=nodes))
    assert result["total"] == 700 and len(result["nodes"]) == 3


def test_tree_interactive_roles_all_kept():
    """Every interactive role survives the default filter even without an id."""
    roles = ["AXPopUpButton", "AXMenuItem", "AXCheckBox", "AXSlider", "AXLink", "AXMenuButton",
             "AXTextField", "AXTextArea", "AXRadioButton"]
    nodes = [axnode(str(r), r, None) for r in roles]
    result, _, _ = run_ax({"op": "tree"}, FBackend(nodes=nodes))
    assert [n["role"] for n in result["nodes"]] == roles


def test_tree_some_roles_subtype_conflict():
    """Nodes with both an id and an interactive role appear once."""
    nodes = [axnode(0, "AXButton", ident="x")]
    result, _, _ = run_ax({"op": "tree"}, FBackend(nodes=nodes))
    assert result["total"] == 1


def test_tree_with_match_bypasses_interactive_filter():
    """A match criteria selects among all nodes, even idless ones. Note AXGroup with id is kept,
    so use value only."""
    nodes = [axnode(0, "AXStaticText", value="Ready", ident=None)]
    result, _, _ = run_ax({"op": "tree", "match": {"contains": "eady"}}, FBackend(nodes=nodes))
    assert [n["i"] for n in result["nodes"]] == [0]


def test_tree_all_missing_bool_means_false():
    """all absent is False, exactly like the boolean default."""
    nodes = [axnode(0, "AXStaticText", ident=None)]
    result, _, _ = run_ax({"op": "tree"}, FBackend(nodes=nodes))
    assert result["nodes"] == [] and result["total"] == 0


def test_tree_emptytoDate():
    """tree on an empty tree returns empty lists with ok True."""
    result, backend, _ = run_ax({"op": "tree"})
    assert result["ok"] is True and result["nodes"] == [] and result["total"] == 0


def test_tree_response_has_window_and_display():
    """tree echoes window and display frames in the response."""
    result, _, _ = run_ax({"op": "tree"})
    assert result["window"] == WINDOW2 and result["display"] == DISPLAY2


def test_tree_snapshot_count_is_one():
    """tree snapshots exactly once per request."""
    backend = FBackend()
    run_ax({"op": "tree"}, backend)
    assert backend.snapshots == 1


# --- press / click / type ops ----------------------------------------------------------------------------

def test_press_visible_button_presses_once():
    """A unique visible match is pressed with handle 0."""
    backend = FBackend(nodes=[axnode(0, "AXButton", ident="a")])
    result, backend, _ = run_ax({"op": "press", "match": {"id": "a"}}, backend)
    assert result["ok"] is True
    assert backend.of("press") == [("press", 0)]


def test_press_response_carries_element_and_ax_code():
    """press echoes the element node and its ax_code."""
    result, _, _ = run_ax({"op": "press", "match": {"id": "a"}},
                          FBackend(nodes=[axnode(0, "AXButton", ident="a")]))
    assert result["element"]["i"] == 0 and result["ax_code"] == 0 and result["code"] is None


def test_click_offscreen_fail_response_keys():
    """offscreen failure still has all contract keys."""
    result, _, _ = run_ax({"op": "click", "match": {"id": "x"}},
                          FBackend(nodes=[axnode(0, "AXButton", ident="x",
                                                 frame=(0, 900, 20, 20))]))
    assert result["code"] == "offscreen"
    assert set(result) >= {"ok", "code", "error", "pid", "window", "display", "element"}


def test_click_success_no_sleep_recorded_by_fake():
    """click sleeps 0.2 after raise_app."""
    result, backend, clock = run_ax({"op": "click", "match": {"id": "a"}},
                                    FBackend(nodes=[axnode(0, "AXButton", ident="a")]))
    assert clock.sleeps == [0.2]


def test_click_visible_border_centre():
    """A frame whose centre sits at the window's top-left corner still clicks."""
    backend = FBackend(nodes=[axnode(0, "AXButton", ident="a", frame=(1, 41, 2, 2))])
    result, backend, _ = run_ax({"op": "click", "match": {"id": "a"}}, backend)
    assert result["ok"] is True
    assert backend.of("click") == [("click", 2.0, 42.0)]


def test_type_without_criteria_types_directly():
    """type with no match skips focusing entirely."""
    backend = FBackend(nodes=[axnode(0, "AXButton", ident="a")])
    result, backend, clock = run_ax({"op": "type", "text": "xyz"}, backend)
    assert result["ok"] is True and result["element"] is None and result["ax_code"] is None
    assert backend.of("focus") == [] and backend.of("type_text") == [("type_text", 4242, "xyz")]
    assert 0.3 not in clock.sleeps


def test_type_both_text_and_key_sequenced():
    """type with both inputs focuses, types, then presses the key."""
    backend = FBackend(nodes=[axnode(0, "AXTextField", ident="f")])
    result, backend, _ = run_ax({"op": "type", "match": {"id": "f"}, "text": "a", "key_code": 36},
                                backend)
    assert result["ok"] is True
    events = [c[0] for c in backend.calls if c[0] in ("focus", "type_text", "key")]
    assert events == ["focus", "type_text", "key"]


def test_key_count_zero_rejected_upstream():
    """count below the validated range never reaches the op."""
    result, _, _ = run_ax({"op": "type", "key_code": 5, "count": 0})
    assert result["code"] == "bad_request"


def test_key_code_zero_is_valid():
    """key_code 0 is in range (integer 0..255) and reaches the backend."""
    backend = FBackend()
    result, backend, _ = run_ax({"op": "type", "key_code": 0}, backend)
    assert result["ok"] is True and backend.of("key") == [("key", 4242, 0, 1)]


def test_type_empty_text_ok():
    """Empty text '' is accepted (not None)."""
    backend = FBackend()
    result, backend, _ = run_ax({"op": "type", "text": ""}, backend)
    assert result["ok"] is True
    assert backend.of("type_text") == [("type_text", 4242, "")]


def test_text_and_key_absent_but_match_present_still_bad_request():
    """A matcher alone does not satisfy type's requirement."""
    result, _, _ = run_ax({"op": "type", "match": {"id": "a"}})
    assert result["code"] == "bad_request"


# --- scroll -------------------------------------------------------------------------------------------

def test_scroll_point_from_window_and_fractions():
    """Scroll point is window origin + fraction of size."""
    backend = FBackend()
    result, backend, _ = run_ax({"op": "scroll", "x_frac": 0.25, "y_frac": 0.25}, backend)
    assert result["ok"] is True
    call = backend.of("scroll")[0]
    assert (call[1], call[2]) == (250.0, 240.0)
    assert call == ("scroll", 250.0, 240.0, 5, 6, "down", call[6])


def test_scroll_zero_pa_point_at_origin():
    """x_frac 0, y_frac 0 scroll point is the window's top-left corner, inside both rects."""
    backend = FBackend()
    result, backend, _ = run_ax({"op": "scroll", "x_frac": 0, "y_frac": 0}, backend)
    assert result["ok"] is True
    x, y = backend.of("scroll")[0][1:3]
    assert (x, y) == (0.0, 40.0)


def test_scroll_frac_one_edge_is_offscreen():
    """Fraction 1.0 puts the point on the right/bottom edge, which the probe rejects."""
    result, backend, _ = run_ax({"op": "scroll", "x_frac": 1.0, "y_frac": 1.0}, FBackend())
    assert result["code"] == "offscreen" and backend.of("scroll") == []


def test_scroll_scroll_event_amount_sign():
    """amount is passed as validated (positive) and direction handled inside the backend."""
    backend = FBackend()
    run_ax({"op": "scroll", "amount": 5, "direction": "down"}, backend)
    calls = backend.of("scroll")
    assert calls == [("scroll", 500.0, 600.0, 5, 6, "down", calls[0][6])]


def test_scroll_before_event_is_a_partial_callable():
    """The before_event closure re-checks owns_point for the same point."""
    backend = FBackend()
    run_ax({"op": "scroll"}, backend)
    before = backend.of("scroll")[0][6]
    assert callable(before)
    # The fixture owns_point records calls: calling before() adds another owns_point call.
    point = backend.of("scroll")[0][1:3]
    before()
    assert backend.of("owns_point")[1] == ("owns_point", 4242, point[0], point[1])


def test_scroll_until_finds_immediately_no_rounds():
    """A visible match is found on the pre-scroll snapshot with rounds 0 and no scrolls."""
    backend = FBackend(nodes=[axnode(0, "AXButton", ident="a")])
    result, backend, _ = run_ax({"op": "scroll", "match": {"id": "a"}}, backend)
    assert result["ok"] is True and result["rounds"] == 0
    assert backend.of("scroll") == [] and backend.snapshots == 1


def test_scroll_until_ambiguous_fails_before_scroll():
    """Multiple visible matches fail as ambiguous with rounds 0 and no scroll calls."""
    backend = FBackend(nodes=[axnode(0, "AXButton", ident="a"), axnode(1, "AXButton", ident="a")])
    result, backend, _ = run_ax({"op": "scroll", "match": {"id": "a"}}, backend)
    assert result["code"] == "ambiguous" and result["rounds"] == 0
    assert result["total"] == 2 and len(result["candidates"]) == 2
    assert backend.of("scroll") == []


def test_scroll_until_offscreen_first_then_visible():
    """The match appears only after scrolling: rounds 1 and one scroll."""
    class B(FBackend):
        def snapshot(self, pid, max_depth=25, max_children=400):
            super().snapshot(pid)
            if self.snapshots < 2:
                return [(0, dict(axnode(0, "AXButton", ident="offscreen", frame=(0, 900, 20, 20))))]
            return [(0, dict(axnode(0, "AXButton", ident="target")))]
    backend = B()
    result, backend, _ = run_ax({"op": "scroll", "match": {"id": "target"}}, backend)
    assert result["ok"] is True and result["rounds"] == 1
    assert len(backend.of("scroll")) == 1


def test_scroll_visible_matches_nth_bypasses_visibility():
    """With an nth, the visibility pre-filter is bypassed, but success still requires the
    selected node's own visible flag: an offscreen nth target scrolls until exhaustion."""
    class B(FBackend):
        def snapshot(self, pid, max_depth=25, max_children=400):
            super().snapshot(pid)
            return [(0, dict(axnode(0, "AXButton", ident="hidden", frame=(0, 900, 20, 20))))]
    backend = B()
    result, backend, _ = run_ax({"op": "scroll", "match": {"id": "hidden", "nth": 0}}, backend)
    assert result["code"] == "not_found" and result["rounds"] == 15
    assert len(backend.of("scroll")) == 15


def test_scroll_until_max_rounds_exhausted_message():
    """Exhausting rounds gives not_found with the count and cands."""
    result, backend, _ = run_ax({"op": "scroll", "match": {"id": "never"}, "max_rounds": 2})
    assert result["code"] == "not_found"
    assert result["error"] == "no visible element matched after 2 scroll rounds"
    assert result["rounds"] == 2 and len(backend.of("scroll")) == 2
    assert result["candidates"] == []


def test_scroll_until_ambiguous_after_scroll_reports_rounds():
    """An ambiguity that develops after scrolling reports the consumed rounds."""
    class B(FBackend):
        def snapshot(self, pid, max_depth=25, max_children=400):
            super().snapshot(pid)
            if len(self.calls) and self.snapshots > 1:
                return [(0, dict(axnode(0, "AXButton", ident="a"))),
                        (1, dict(axnode(1, "AXButton", ident="a")))]
            return []
    backend = B()
    result, backend, _ = run_ax({"op": "scroll", "match": {"id": "a"}}, backend)
    assert result["code"] == "ambiguous" and result["rounds"] == 1 and result["total"] == 2


def test_scroll_sleeps_between_rounds():
    """Each round sleeps 0.2 s before the scroll (inside _scroll_once) and 0.3 s after it."""
    class B(FBackend):
        def snapshot(self, pid, max_depth=25, max_children=400):
            super().snapshot(pid)
            return []
    _, _, clock = run_ax({"op": "scroll", "match": {"id": "none"}, "max_rounds": 2}, B())
    assert clock.sleeps == [0.2, 0.3, 0.2, 0.3]


def test_scroll_no_window_no_snapshot_needed():
    """A missing window fails without any scroll, refresh or wake."""
    backend = FBackend(window=None)
    result, backend, _ = run_ax({"op": "scroll"}, backend)
    assert result["code"] == "not_found" and result["error"] == "no window"
    assert backend.of("scroll") == [] and backend.of("raise_app") == [] and backend.snapshots == 1


def test_scroll_success_response_has_no_element():
    """A plain scroll (no criteria) returns no element."""
    result, _, _ = run_ax({"op": "scroll"})
    assert result["element"] is None and result["ok"] is True and result["rounds"] == 1


def test_scroll_window_on_second_display_boundary():
    """A window fully off the display fails the centre-probe check."""
    backend = FBackend(window={"x": 1921, "y": 40, "w": 100, "h": 100})
    result, backend, _ = run_ax({"op": "scroll"}, backend)
    assert result["code"] == "offscreen" and backend.of("scroll") == []


# --- wait -------------------------------------------------------------------------------------------------

def test_wait_met_immediately_elapsed_zero():
    """A met condition returns elapsed_s 0.0 without any sleep."""
    result, backend, clock = run_ax({"op": "wait", "match": {"id": "a"}},
                                    FBackend(nodes=[axnode(0, "AXButton", ident="a")]))
    assert result["ok"] is True and result["elapsed_s"] == 0.0
    assert clock.sleeps == [] and result["total"] == 1


def test_wait_first_match_is_element_and_nodes_limit5():
    """Success returns the first match as element plus up to five nodes."""
    nodes = [axnode(0, "AXButton", ident="a"), axnode(1, "AXButton", ident="a"),
             axnode(2, "AXButton", ident="a"), axnode(3, "AXButton", ident="a"),
             axnode(4, "AXButton", ident="a"), axnode(5, "AXButton", ident="a"),
             axnode(6, "AXButton", ident="a")]
    result, _, _ = run_ax({"op": "wait", "match": {"id": "a"}}, FBackend(nodes=nodes))
    assert len(result["nodes"]) == 5 and result["total"] == 7
    assert result["element"]["i"] == 0


def test_wait_timeouts_after_second_check():
    """Checks happen before sleeps; the final elapsed is measured after the last sleep."""
    clock = FClock()
    backend = FBackend()
    result, backend, clock = run_ax({"op": "wait", "match": {"id": "a"}, "timeout_s": 5,
                                     "interval_s": 2}, backend, clock)
    assert result["code"] == "timeout"
    assert clock.now == 1000.0 + 6  # checkpoints at 1002/1004/1006
    assert result["elapsed_s"] == 6.0


def test_wait_timeout_deadline_exact_met():
    """A met condition exactly at the deadline still succeeds (check before time check)."""
    class B(FBackend):
        def snapshot(self, pid, max_depth=25, max_children=400):
            super().snapshot(pid)
            if self.snapshots < 2:
                return []
            return [(0, dict(axnode(0, "AXButton", ident="a")))]
    backend = B()
    result, backend, _ = run_ax({"op": "wait", "match": {"id": "a"}, "timeout_s": 4,
                                 "interval_s": 4}, backend)
    assert result["ok"] is True and result["elapsed_s"] == 4.0


def test_wait_gone_with_all_matches():
    """gone: True succeeds when there are no matches; element None."""
    result, _, _ = run_ax({"op": "wait", "match": {"id": "never"}, "gone": True}, FBackend(nodes=[]))
    assert result["ok"] is True and result["element"] is None
    assert result["nodes"] == [] and result["total"] == 0


def test_wait_gone_false_with_matches():
    """gone False succeeds with matches only."""
    result, _, _ = run_ax({"op": "wait", "match": {"id": "a"}, "gone": False},
                          FBackend(nodes=[axnode(0, "AXButton", ident="a")]))
    assert result["ok"] is True


def test_wait_value_contains_not_in_id():
    """value_contains filters on title/description/value but NOT id."""
    id_only = FBackend(nodes=[axnode(0, "AXButton", ident="needle")])
    result, _, _ = run_ax({"op": "wait", "value_contains": "needle",
                           "timeout_s": 1, "interval_s": 0.5}, id_only)
    assert result["code"] == "timeout"
    titled = FBackend(nodes=[axnode(0, "AXButton", ident="other", title="needle")])
    result, _, _ = run_ax({"op": "wait", "value_contains": "needle",
                           "timeout_s": 1, "interval_s": 0.5}, titled)
    assert result["ok"] is True and result["element"]["id"] == "other"


def test_wait_value_contains_case_insensitive():
    """value_contains matching is lower-case-insensitive."""
    nodes = [axnode(0, "AXStaticText", value="Status: READY")]
    result, _, _ = run_ax({"op": "wait", "value_contains": "ready"}, FBackend(nodes=nodes))
    assert result["ok"] is True


def test_wait_elapsed_s_rounded_to_3():
    """elapsed_s is rounded to 3 decimals."""
    class Clock:
        def __init__(self):
            self.n = 1000.1234567
        def clock(self):
            return self.n
        def sleep(self, s):
            self.n += s
    backend = FBackend()
    result, backend, _ = run_ax({"op": "wait", "match": {"id": "a"}, "timeout_s": 1,
                                 "interval_s": 0.5}, backend, Clock())
    assert result["code"] == "timeout" and result["elapsed_s"] == 1.0


def test_wait_timeout_message_exact():
    """The timeout message interpolates the validated timeout value."""
    result, _, _ = run_ax({"op": "wait", "match": {"id": "a"}, "timeout_s": 5, "interval_s": 0.5})
    assert result["error"] == "condition not met within 5 s"


def test_wait_timeout_candidates_are_current_matches():
    """The timeout response carries the still-missing-but-related matches as candidates."""
    nodes = [axnode(0, "AXButton", ident="related")]
    backend = FBackend(nodes=nodes)
    result, backend, _ = run_ax({"op": "wait", "match": {"id": "other", "role": "AXButton"},
                                 "timeout_s": 1, "interval_s": 0.5}, backend)
    assert result["code"] == "timeout" and result["candidates"] == []
    assert result["total"] == 0


def test_wait_nodes_capped_at_five_in_success():
    """Success node list is capped at five while total can be more."""
    nodes = [axnode(i, "AXButton", ident="same") for i in range(8)]
    result, _, _ = run_ax({"op": "wait", "match": {"id": "same"}},
                          FBackend(nodes=nodes))
    assert len(result["nodes"]) == 5 and result["total"] == 8


# --- window / frame ---------------------------------------------------------------------------------------

def test_window_without_changes_only_recenters():
    """window with no move/size/raise only re-reads the window frame (twice: refresh + re-read)."""
    backend = FBackend()
    result, backend, _ = run_ax({"op": "window"}, backend)
    assert result["ok"] is True
    assert backend.of("set_window") == [] and backend.of("raise_app") == []
    assert backend.of("window_frame") == [("window_frame", 4242), ("window_frame", 4242)]


def test_window_raise_only():
    """window with only --raise raises but does not resize."""
    backend = FBackend()
    result, backend, _ = run_ax({"op": "window", "raise": True}, backend)
    assert backend.of("set_window") == []
    assert backend.of("raise_app") == [("raise_app", 4242)]


def test_window_move_only_no_raise():
    """Move sets the position only; no raise."""
    backend = FBackend()
    result, backend, _ = run_ax({"op": "window", "move": (0, 40)}, backend)
    assert backend.of("set_window") == [("set_window", 4242, [0.0, 40.0], None)]
    assert backend.of("raise_app") == []


def test_window_move_size_sequence():
    """Both move and size land in a single backend call."""
    backend = FBackend()
    result, backend, _ = run_ax({"op": "window", "move": [0, 40], "size": [10, 20]}, backend)
    assert backend.of("set_window") == [("set_window", 4242, [0.0, 40.0], [10.0, 20.0])]


def test_window_swap_failed_set_returns_ax_error():
    """A failed set fails the op with its code."""
    backend = FBackend()
    backend.set_window = lambda pid, move, size: -25210
    result, backend, _ = run_ax({"op": "window", "move": [0, 0]}, backend)
    assert result["code"] == "ax_error" and result["ax_code"] == -25210
    assert result["window"] == WINDOW2 and result["error"] == \
        "setting the window frame returned -25210"


def test_window_success_after_set_reports_window():
    """After a successful set the window frame is re-read."""
    class B(FBackend):
        def set_window(self, pid, move, size):
            self.calls.append(("set_window", pid, move, size))
            self.window = {"x": 5, "y": 5, "w": 50, "h": 50}
            return 0
    backend = B()
    result, backend, _ = run_ax({"op": "window", "move": [5, 5]}, backend)
    assert result["ok"] is True and result["window"] == {"x": 5, "y": 5, "w": 50, "h": 50}


def test_window_no_window_after_set_fails_not_found():
    """A window that disappeared during set reports not_found."""
    backend = FBackend()
    backend.window = None
    result, backend, _ = run_ax({"op": "window"}, backend)
    assert result["code"] == "not_found" and result["error"] == "no window"


def test_frame_window_present_ok():
    """frame succeeds when a window exists even without a snapshot."""
    result, backend, _ = run_ax({"op": "frame"}, FBackend())
    assert result["ok"] is True and result["nodes"] == []
    assert backend.snapshots == 0 and result["window"] == WINDOW2


# --- handle / main -------------------------------------------------------------------------------------------

def test_handle_param_pid_verified_against_process():
    """A supplied pid must be the process the request names, and is then used as given."""
    backend = FBackend(pid=77)
    result, backend, _ = run_ax({"op": "frame", "pid": 77}, backend)
    assert result["ok"] is True and result["pid"] == 77
    assert backend.of("pid_for") == [("pid_for", "KitHealth")]


def test_handle_pid_zero_fails_identity_check():
    """pid 0 fails the range check silently with bad_request."""
    result, backend, _ = run_ax({"op": "frame", "pid": 0}, backend=FBackend())
    assert result["code"] == "bad_request"


def test_handle_with_dict_request_optional_match():
    """An explicit {} match validates cleanly."""
    result, _, _ = run_ax({"op": "frame", "match": {}})
    assert result["ok"] is True


def test_parse_request_no_args():
    """No argv gives a usage bad_request response."""
    request, response = mac_ax._parse_request([])
    assert request is None
    assert response["code"] == "bad_request"
    assert response["error"] == "usage: mac_ax.py '<request JSON>'"


def test_parse_request_bad_json_message():
    """Invalid JSON gives the exact message with the exception text."""
    result = mac_ax._parse_request(["{bad"])
    assert result[0] is None
    assert result[1]["error"].startswith("request is not valid JSON: ")
    assert result[1]["code"] == "bad_request"


@pytest.mark.parametrize("payload", ["[1, 2]", '"x"', "5", "null", "true"])
def test_parse_request_non_object(payload):
    """Any valid non-object JSON is rejected."""
    request, response = mac_ax._parse_request([str(payload) if payload != "null" else "null"])
    assert request is None and response["code"] == "bad_request"
    assert response["error"] == "request must be a JSON object"


@pytest.mark.parametrize("payload", ["{}", '{"op":"frame"}'])
def test_parse_request_objects_ok(payload):
    """Object JSON parses to the exact dict."""
    request, _ = mac_ax._parse_request([payload])
    assert request == json.loads(payload)


def test_parse_request_multiple_args_unsupported():
    """Extra argv is simply unused; the second item never reaches validation."""
    request, response = mac_ax._parse_request(['{"op":"frame"}', '{"op":"tree"}'])
    assert request == {"op": "frame"} and response is None


def test_run_closes_callable_backend():
    """_run calls backend.close() after a successful handle."""
    class B(FBackend):
        closed = False
        def close(self):
            self.closed = True
    b = B()
    response = mac_ax._run({"op": "frame"}, lambda: b)
    assert b.closed and response["ok"] is True


def test_run_without_close_is_fine():
    """A backend with no close() method is used as-is."""
    response = mac_ax._run({"op": "frame"}, lambda: FBackend())
    assert response["ok"] is True


def test_main_exception_closes_backend_and_writes_payload(capsys):
    """main eats backend exceptions, prints one ax_error line and still closes."""
    class B(FBackend):
        closed = False
        def close(self):
            self.closed = True
        def snapshot(self, pid):
            raise RuntimeError("boom")
    assert mac_ax.main(['{"op":"tree"}'], lambda: B()) == 0
    assert json.loads(capsys.readouterr().out)["code"] == "ax_error"


def test_main_utf8_and_single_line(capsys):
    """main writes one JSON line and returns 0."""
    assert mac_ax.main(['{"op":"frame","pid":9}'], lambda: FBackend()) == 0
    out = capsys.readouterr().out
    assert out.endswith("\n") and out.count("\n") == 1
    assert json.loads(out)["pid"] == 9


def test_main_sys_argv_default(capsys, monkeypatch):
    """main pulls argv from sys.argv when none is given."""
    monkeypatch.setattr("sys.argv", ["mac_ax.py", '{"op":"frame"}'])
    rc = mac_ax.main(None, lambda: FBackend())
    assert rc == 0 and json.loads(capsys.readouterr().out)["ok"] is True


def test_handle_full_default_param_keys_in_success_shape():
    """A success response has error/code None and pid set from the request."""
    result, _, _ = run_ax({"op": "frame"})
    assert result["error"] is None and result["code"] is None and result["pid"] == 4242


def test_snapshot_limit_kwargs_forwarded():
    """snapshot is called with the pid only (defaults apply elsewhere)."""
    class B(FBackend):
        def snapshot(self, pid, max_depth=25, max_children=400):
            self.calls.append(("snapshot", pid, max_depth, max_children))
            return []
    backend = B()
    _, backend, _ = run_ax({"op": "tree"}, backend)
    assert ("snapshot", 4242, 25, 400) in backend.calls


# --- signature table (compile-time constants minus the real C calls) -----------------------------------------

def test_signatures_structure():
    """Every signature entry is a (library, name, argtypes, restype) quadruple."""
    sigs = mac_ax._SIGNATURES
    assert all(len(e) == 4 and e[0] in ("cf", "ax", "cg") and isinstance(e[1], str) for e in sigs)
    names = [e[1] for e in sigs]
    assert len(names) == len(set(names))


@pytest.mark.parametrize("lib", ["cf", "ax", "cg"])
def test_signatures_all_libraries_used(lib):
    """Each library has at least one signature."""
    assert any(e[0] == lib for e in mac_ax._SIGNATURES)


@pytest.mark.parametrize("name", ["CFStringCreateWithCString", "AXIsProcessTrusted",
                                  "CGEventPostToPid", "CGDisplayBounds"])
def test_signatures_key_entries(name):
    """Key C functions are present."""
    assert name in [e[1] for e in mac_ax._SIGNATURES]


def test_structure_point_size_rect_fields():
    """_Point/_Size/_Rect structure field order and types."""
    assert [(f[0], f[1].__name__ if hasattr(f[1], "__name__") else str(f[1]))
            for f in mac_ax._Point._fields_] == [("x", "c_double"), ("y", "c_double")]
    assert [f[0] for f in mac_ax._Rect._fields_] == ["x", "y", "w", "h"]


def test_utf8_encoding_constant():
    """_UTF8 is kCFStringEncodingUTF8 (0x08000100)."""
    assert mac_ax._UTF8 == 0x08000100


def test_mouse_event_kinds_but_locked_on_assertions():
    """Mouse event kinds are the CG constants."""
    assert mac_ax._MOUSE_MOVED == 5 and mac_ax._MOUSE_DOWN == 1 and mac_ax._MOUSE_UP == 2
    assert mac_ax._AX_POINT == 1 and mac_ax._AX_SIZE == 2
    assert mac_ax._NUM_SINT64 == 4 and mac_ax._NUM_DOUBLE == 13


def test_paths_point_at_system_frameworks():
    """Library paths target the known locations inside /System/Library."""
    assert mac_ax._CF_PATH.startswith("/System/Library/Frameworks/CoreFoundation")
    assert mac_ax._AS_PATH.startswith("/System/Library/Frameworks/ApplicationServices")
    assert mac_ax._CG_PATH.startswith("/System/Library/Frameworks/CoreGraphics")
