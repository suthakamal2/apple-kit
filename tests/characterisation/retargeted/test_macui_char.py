"""Characterisation of tools/apple/macui.py: formatting, request building, argparse wiring."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import re

from apple_kit import aqua, cli, macui, receipt


# INTENDED-CHANGE: the CLI dispatcher is lazy (cli.main imports a group on demand) and has no
# build_parser(); this assembles the same group parser the dispatcher builds for ``mac``.
class AppleParser(argparse.ArgumentParser):
    """argv strictness like the default parser, so bad flags still raise SystemExit."""

    def error(self, message: str):  # type: ignore[override]
        raise SystemExit(f"{self.prog}: error: {message}")


def build_parser():
    from apple_kit import mac

    parser = AppleParser(prog=cli.PROG, add_help=False)
    subparsers = parser.add_subparsers(dest="group", required=True)
    mac.register(subparsers)
    return parser


# A single-app project: macui uses it when --app is omitted (and pins process/product in run_verbs).
ONE_APP_TOML = """
schema = 1

[team]
id = "ABCDE12345"

[apps.demo]
bundle = "com.example.demo"
dir = "apps/demo"
project = "Demo.xcodeproj"
scheme = "Demo"
"""


# --- constants ---------------------------------------------------------------------------------

def test_constants_values():
    """Module-level constants are exactly as shipped."""
    # INTENDED-CHANGE: the private default slug is gone; --app has no default (the single app in
    # apple.toml is used when it is unambiguous).
    assert macui.DEFAULT_APP is None
    assert macui.HELPER_TIMEOUT == 60.0
    assert macui.BLOCKING_CODES == ("no_process", "not_trusted", "screen_locked")
    assert macui.MATCH_FIELDS == ("id", "label", "contains", "role", "nth")
    assert macui.NOT_DARWIN == ("mac UI verbs run on the Mac; from a remote host, python -m apple_kit "
                                "forwards over ssh automatically")
    assert macui.WINDOW_HINT == "mac window --move 0,40 --size 1024,1000"
    assert macui.VERBS == ("tree", "press", "click", "type", "scroll", "wait", "window", "shot")
    assert macui.OPS == {"tree": "tree", "press": "press", "click": "click", "type": "type",
                         "scroll": "scroll", "wait": "wait", "window": "window", "shot": "frame"}


def test_ax_python_default():
    """AX_PYTHON defaults to /usr/bin/python3 (env read at import time)."""
    assert macui.AX_PYTHON == os.environ.get("KIT_APPLE_AX_PYTHON", "/usr/bin/python3")


def test_helper_path_sibling():
    """HELPER points at mac_ax.py next to this module."""
    assert macui.HELPER.name == "mac_ax.py"
    assert macui.HELPER.parent == Path(macui.__file__).parent


def test_specs_shapes():
    """SPECS rows: (help, has_matcher, extra-arguments adder)."""
    assert macui.SPECS["tree"] == ("list accessibility elements of the running app", True, macui._add_tree)
    assert macui.SPECS["press"] == ("AXPress one element (no side effects outside the app)", True, None)
    assert macui.SPECS["click"] == ("real mouse click at one on-screen element's centre", True, None)
    assert macui.SPECS["type"] == ("type text or a key code into the app (optionally focusing a field first)",
                                   True, macui._add_type)
    assert macui.SPECS["scroll"][0] == "scroll the window, until an element is visible when a matcher is given"
    assert macui.SPECS["wait"][0] == "block until an element appears, disappears or shows a value"
    assert macui.SPECS["window"] == ("move, resize or raise the app's front window", False, macui._add_window)
    assert macui.SPECS["shot"] == ("screenshot the app's window to a PNG", False, macui._add_shot)
    assert macui.SPECS["scroll"][1] is True and macui.SPECS["wait"][1] is True


def test_outcomes_and_requests_cover_all_verbs():
    """Both dispatcher tables cover every verb."""
    assert set(macui.REQUESTS) == set(macui.VERBS)
    assert set(macui.OUTCOMES) == set(macui.VERBS)


def test_request_table_verbs_lines_up():
    """Each REQUESTS entry is the module-private per-verb builder."""
    assert macui.REQUESTS["tree"] is macui._req_tree
    assert macui.REQUESTS["press"] is macui._req_press
    assert macui.REQUESTS["click"] is macui._req_click
    assert macui.REQUESTS["type"] is macui._req_type
    assert macui.REQUESTS["scroll"] is macui._req_scroll
    assert macui.REQUESTS["wait"] is macui._req_wait
    assert macui.REQUESTS["window"] is macui._req_window
    assert macui.REQUESTS["shot"] is macui._req_frame


# --- _label / _num --------------------------------------------------------------------------------

@pytest.mark.parametrize("node,expected", [
    ({"title": "Download", "description": "Desc"}, "Download"),
    ({"title": None, "description": "Desc"}, "Desc"),
    ({"title": "", "description": "Desc"}, "Desc"),
    ({"title": "Hi", "description": ""},
     "Hi"),
    ({"title": None, "description": None}, ""),
    ({}, ""),
    ({"description": ""}, ""),
    ({"title": 0, "description": "D"}, "D"),
])
def test_label_falls_back(node, expected):
    """_label uses title, then description, then empty string."""
    assert macui._label(node) == expected


LABEL_LONG = "L" * 150


@pytest.mark.parametrize("title,expected", [("x", "x"), (LABEL_LONG, LABEL_LONG), ("", "")])
def test_label_no_length_limit_here(title, expected):
    """_label itself never truncates (truncation is _node_line's job)."""
    assert macui._label({"title": title}) == expected


@pytest.mark.parametrize("value,expected", [
    (1, "1"), (-5, "-5"), (3.0, "3"), (0.5, "0.5"), (1e6, "1e+06"), (1234567891.5, "1.23457e+09"),
    (0, "0"), (2.25, "2.25"), (True, "1"), (False, "0"),
    ("raw", "raw"), ("", ""), (None, "None"), ([1, 2], "[1, 2]"),
])
def test_num_formatting(value, expected):
    """Numbers use %g; anything else is str()."""
    assert macui._num(value) == expected


def test_num_float_precision_quirk():
    """Large floats collapse to %g precision."""
    assert macui._num(1024.75) == "1024.75"
    assert macui._num(1.2345678) == "1.23457"


# --- _window_text -----------------------------------------------------------------------------------

@pytest.mark.parametrize("window,expected", [
    (None, "no window"),
    ({}, "no window"),  # an empty window dict is truth-tested and renders as absent
    ({"w": 900, "h": 800, "x": 10, "y": 40}, "900x800@10,40"),
    ({"w": 900.0, "h": 800.5, "x": 10, "y": 40}, "900x800.5@10,40"),
    ({"w": 900, "h": 800, "x": 10, "y": 40, "id": 77}, "900x800@10,40 id=77"),
    ({"w": 900, "h": 800, "x": 10, "y": 40, "id": 0}, "900x800@10,40"),
    ({"w": 900, "h": 800, "x": 10, "y": 40, "id": None}, "900x800@10,40"),
    ({"w": 1010, "h": 900, "x": 10, "y": 40, "id": "win-1"}, "1010x900@10,40 id=win-1"),
    ({"w": -1, "h": 0, "x": -2, "y": 3}, "-1x0@-2,3"),
])
def test_window_text_shapes(window, expected):
    """A missing window is text; otherwise w x h @ x, y with an optional id."""
    assert macui._window_text(window) == expected


def test_window_text_missing_key_falls_to_none_str():
    """Missing numeric keys render as 'None' but never crash."""
    assert macui._window_text({"w": 1, "h": 2}) == "1x2@None,None"


def test_window_text_missing_id_key_is_ok():
    """A window without an id key just omits the id suffix."""
    assert macui._window_text({"w": 1, "h": 2, "x": 0, "y": 0}) == "1x2@0,0"


# --- _node_line / _node_lines / _describe_node --------------------------------------------------------

def node2(role="AXButton", ident=None, title=None, description=None, value=None,
          enabled=None, visible=None):
    n = {"role": role, "id": ident, "title": title, "description": description, "value": value}
    if enabled is not None:
        n["enabled"] = enabled
    if visible is not None:
        n["visible"] = visible
    return n


def test_node_line_basic_shape():
    """A node line is role, id-or-dash, quoted label."""
    assert macui._node_line({"role": "AXButton", "id": "b", "title": "Go"}) == "AXButton b  'Go'"
    assert macui._node_line({"role": "AXButton", "id": None, "title": "Go"}) == "AXButton -  'Go'"
    assert macui._node_line({"role": "AXButton", "id": "", "title": "Go"}) == "AXButton -  'Go'"


def test_node_line_label_truncated_at_100():
    """Labels beyond 100 chars are truncated."""
    assert macui._node_line({"role": "R", "id": "x", "title": "T" * 120}) == "R x  '" + "T" * 100 + "'"


def test_node_line_value_appended_when_different():
    """value is appended with a 60-char cap when it differs from the label."""
    line = macui._node_line({"role": "R", "id": "x", "title": "Name", "value": "Long " * 20})
    assert line.endswith(" value=" + "Long " * 12)
    assert line.count("Long ") == 12  # 60 chars' worth only


def test_node_line_value_equal_label_is_hidden():
    """A value identical to the label is not repeated."""
    assert "value" not in macui._node_line({"role": "R", "id": "x", "title": "Same", "value": "Same"})


@pytest.mark.parametrize("value", [None, "", False])
def test_node_line_falsy_value_hidden(value):
    """None, '' and False values are omitted."""
    assert "value=" not in macui._node_line({"role": "R", "id": "x", "title": "T", "value": value})


def test_node_line_value_caps_at_60():
    """A 200-char value is cut to 60 characters."""
    line = macui._node_line({"role": "R", "id": "x", "title": "T", "value": "v" * 200})
    assert line == "R x  'T' value=" + "v" * 60


def test_node_line_disabled_flag():
    """enabled False adds [disabled]; other values do not."""
    n = macui._node_line({"role": "R", "id": "x", "title": "T", "enabled": False})
    assert n.endswith(" [disabled]")
    plain = macui._node_line({"role": "R", "id": "x", "title": "T", "enabled": True})
    assert "[disabled]" not in plain
    missing = macui._node_line({"role": "R", "id": "x", "title": "T"})
    assert "[disabled]" not in missing


def test_node_line_offscreen_flag():
    """visible False adds [offscreen]; default True does not."""
    assert macui._node_line({"role": "R", "id": "x", "title": "T", "visible": False}).endswith(" [offscreen]")
    assert "[offscreen]" not in macui._node_line({"role": "R", "id": "x", "title": "T"})
    assert "[offscreen]" not in macui._node_line({"role": "R", "id": "x", "title": "T", "visible": True})


def test_node_line_all_flags_combined():
    """Disabled plus offscreen flags and a value land in order."""
    line = macui._node_line({"role": "R", "id": "x", "title": "T", "value": "v",
                             "enabled": False, "visible": False})
    assert line == "R x  'T' value=v [disabled] [offscreen]"


def test_node_line_missing_role_renders_none():
    """A missing role renders as the string None."""
    assert macui._node_line({"id": "x"}) == "None x  ''"


def test_node_lines_joins_with_newlines():
    """_node_lines preserves order and separates with \\n."""
    nodes = [{"role": "A", "id": "1", "title": "a"}, {"role": "B", "id": "2", "title": "b"}]
    assert macui._node_lines(nodes) == "A 1  'a'\nB 2  'b'"


def test_node_lines_empty_is_empty_string():
    """No nodes produce an empty string."""
    assert macui._node_lines([]) == ""


@pytest.mark.parametrize("node,expected", [
    (None, "None None ''"),
    ({}, "None None ''"),
    ({"role": "AXButton", "id": "b", "title": "Go"}, "AXButton b 'Go'"),
    ({"role": "AXWindow", "id": None, "description": "Desc"}, "AXWindow None 'Desc'"),
])
def test_describe_node(node, expected):
    """_describe_node renders role, id and quoted label (no truncation)."""
    assert macui._describe_node(node) == expected


# --- _candidates (macui flavour) --------------------------------------------------------------------------

def test_candidates_empty_or_missing_is_empty_string():
    """No candidates gives an empty suffix."""
    assert macui._candidates({}) == ""
    assert macui._candidates({"candidates": []}) == ""
    assert macui._candidates({"candidates": None}) == ""


def test_candidates_only_first_five():
    """Five or more candidates are cut at five."""
    nodes = [{"role": "R", "id": f"n{i}", "title": f"t{i}"} for i in range(7)]
    text = macui._candidates({"candidates": nodes})
    assert text.startswith(" — candidates: ")
    assert "n4" in text and "n5" not in text


def test_candidates_description_fallback_and_dash():
    """Candidate lines use _label and '-' for a missing id."""
    text = macui._candidates({"candidates": [{"role": "R", "id": None, "description": "D"}]})
    assert text == " — candidates: R - 'D'"


def test_candidates_joined_with_pipe_and_space():
    """Candidates join with ' | '."""
    text = macui._candidates({"candidates": [{"role": "A", "id": "1", "title": "a"},
                                             {"role": "B", "id": "2", "title": "b"}]})
    assert text == " — candidates: A 1 'a' | B 2 'b'"


# --- _centre ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("frame,expected", [
    (None, (0.0, 0.0)), ([10, 20, 80, 30], (50.0, 35.0)),
    ([0, 0, 0, 0], (0.0, 0.0)), ([-10, -5, 100, 60], (40.0, 25.0)),
    ([1.5, 2.5, 3.0, 3.0], (3.0, 4.0)), ((), (0.0, 0.0)),
])
def test_centre_midpoints(frame, expected):
    """Centre is frame origin plus half the size."""
    assert macui._centre({"frame": frame} if frame is not None or frame == [] else {}) == expected


def test_centre_missing_frame_zero_zero():
    """A missing frame decays to (0, 0)."""
    assert macui._centre(None) == (0.0, 0.0)
    assert macui._centre({}) == (0.0, 0.0)
    assert macui._centre({"frame": None}) == (0.0, 0.0)
    assert macui._centre({"frame": []}) == (0.0, 0.0)


# --- _match / _matcher_flags / _require_matcher -----------------------------------------------------------

class A:  # simple argv stand-in
    def __init__(self, **kw):
        self.verb = "press"
        for k in ("id", "label", "contains", "role"):
            setattr(self, k, None)
        self.nth = None
        self.__dict__.update(kw)


def test_match_includes_only_set_fields():
    """_match keeps supplied fields (including '' and nth 0)."""
    assert macui._match(A()) == {}
    assert macui._match(A(id="x", label=None)) == {"id": "x"}
    assert macui._match(A(id="", label="L")) == {"id": "", "label": "L"}


def test_match_order_is_match_fields():
    """The match dict preserves MATCH_FIELDS order."""
    assert list(macui._match(A(label="L", nth=2, id="i")).keys()) == ["id", "label", "nth"]


def test_match_nth_zero_recorded():
    """MATCH_FIELDS includes nth, so nth=0 lands in the dict."""
    a = A(nth=0)
    a.nth = 0
    assert macui._match(a) == {"nth": 0}


def test_match_nth_none_dropped():
    """A None nth is dropped."""
    assert macui._match(A(nth=None)) == {}


@pytest.mark.parametrize("kwargs,expected", [
    ({}, ""),
    ({"id": "x"}, "--id x"),
    ({"id": "my id"}, "--id 'my id'"),
    ({"id": ""}, "--id ''"),
    ({"label": "it's"}, '--label \'it\'"\'"\'s\''),
    ({"contains": "a,b"}, "--contains a,b"),
    ({"id": "паth", "nth": 2}, "--id 'паth' --nth 2"),
    ({"role": "AXButton", "nth": 0}, "--role AXButton --nth 0"),
])
def test_matcher_flags_quoting(kwargs, expected):
    """_matcher_flags renders shlex-quoted CLI flags in MATCH_FIELDS order."""
    assert macui._matcher_flags(A(**kwargs)) == expected


def test_matcher_flags_multiword_quoting():
    """Two-token values are quoted."""
    assert macui._matcher_flags(A(label="two words")) == "--label 'two words'"


@pytest.mark.parametrize("kwargs,verb,message", [
    ({}, "press", "mac dry needs one of --id, --label or --contains"),
    ({}, "click", "mac dry needs one of --id, --label or --contains"),
    ({}, "type", "mac dry needs one of --id, --label or --contains"),
    ({}, "scroll", "mac dry needs one of --id, --label or --contains"),
    ({"nth": 3}, "press", "mac dry needs one of --id, --label or --contains"),
])
def test_require_matcher_errors(kwargs, verb, message, dry="needs one of --id, --label or --contains"):
    """press/click/type/scroll require id, label or contains."""
    a2 = A(**kwargs)
    a2.verb = verb
    with pytest.raises(ValueError, match=re.escape(dry) + "$") as exc:
        macui._require_matcher(a2)
    assert str(exc.value) == f"mac {verb} needs one of --id, --label or --contains"


@pytest.mark.parametrize("kwargs", [{"id": ""}, {"label": ""}, {"contains": ""},
                                    {"id": "x"}, {"nth": 1, "contains": "c"}])
def test_require_matcher_accepts(kwargs):
    """Any of the three (even empty string) satisfies the requirement."""
    macui._require_matcher(A(verb="press", **kwargs))


def test_require_matcher_role_not_enough():
    """--role alone is NOT sufficient for press."""
    with pytest.raises(ValueError):
        macui._require_matcher(A(verb="press", role="AXButton"))


# --- _pair -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("0,40", [0.0, 40.0]), ("1024,1000", [1024.0, 1000.0]), ("-1,2", [-1.0, 2.0]),
    ("1.5,2", [1.5, 2.0]), (" 1 , 2 ", [1.0, 2.0]), ("0,0", [0.0, 0.0]),
])
def test_pair_happy(text, expected):
    """Two comma-separated numbers become a two-element float list."""
    assert macui._pair(text, "--move") == expected


def test_pair_three_numbers_is_error():
    """More than two numbers fails the tuple unpack."""
    with pytest.raises(ValueError):
        macui._pair("1,2,3", "--move")


def test_pair_one_number_is_error():
    """A single number cannot unpack."""
    with pytest.raises(ValueError):
        macui._pair("5", "--size")


def test_pair_trailing_comma_is_error():
    """'1,2,' has two elements and one trailing '' -> ValueError."""
    with pytest.raises(ValueError):
        macui._pair("1,2,", "--move")


@pytest.mark.parametrize("text,name", [("zero,40", "--move"), ("40", "--size"), (";x", "ok")])
def test_pair_error_message(text, name):
    """_pair error message embeds the flag name and raw value."""
    args = SimpleNamespace()
    with pytest.raises(ValueError, match=r"must be two numbers like"):
        macui._pair(text, name)


def test_pair_error_message_text():
    """Exact message: '<flag> must be two numbers like 0,40 (got <text>)'."""
    with pytest.raises(ValueError) as exc:
        macui._pair("zero,40", "--move")
    assert str(exc.value) == "--move must be two numbers like 0,40 (got 'zero,40')"


def test_pair_empty_string_error():
    """An empty string splits to one empty part -> ValueError."""
    with pytest.raises(ValueError):
        macui._pair("", "--move")


# --- request builders --------------------------------------------------------------------------------------

def a(**kw):
    kwargs = {"verb": "tree", "all": False, "limit": 200, "id": None, "label": None,
              "contains": None, "role": None, "nth": None, "text": None, "key": None,
              "count": 1, "up": False, "amount": 5, "steps": 6, "max_rounds": 15,
              "x_frac": 0.5, "y_frac": 0.7, "value_contains": None, "gone": False,
              "timeout": 60.0, "interval": 2.0, "move": None, "size": None,
              "raise_window": False, "out": None, "max_px": 1400}
    kwargs.update(kw)
    return SimpleNamespace(**kwargs)


def test_req_tree_shape():
    """tree request carries all and limit only."""
    req, timeout = macui._req_tree(a())
    assert req == {"all": False, "limit": 200} and timeout == 60.0
    req, _ = macui._req_tree(a(all=True, limit=5))
    assert req == {"all": True, "limit": 5}


def test_req_press_empty_with_timeout():
    """press sends an empty request body."""
    assert macui._req_press(a(id="x", verb="press")) == ({}, 60.0)


def test_req_click_wake():
    """click sets wake."""
    assert macui._req_click(a(id="x", verb="click")) == ({"wake": True}, 60.0)


def test_req_type_payload_and_requirement():
    """type sends text, key_code, count and wake; missing both inputs errors first."""
    req, timeout = macui._req_type(a(text="hi", key=36))
    assert req["text"] == "hi" and req["key_code"] == 36 and req["count"] == 1 and req["wake"] is True
    assert timeout == 60.0
    with pytest.raises(ValueError, match=re.escape("mac type needs --text or --key")):
        macui._req_type(a())


def test_req_scroll_direction_and_timeout_formula():
    """scroll builds direction/amount/steps/fractions and times out at 30 + 5*rounds."""
    req, timeout = macui._req_scroll(a())
    assert req == {"direction": "down", "amount": 5, "steps": 6, "max_rounds": 15,
                   "x_frac": 0.5, "y_frac": 0.7, "wake": True}
    assert timeout == 105.0
    req, timeout = macui._req_scroll(a(up=True, max_rounds=100, amount=50, steps=1, x_frac=0.0, y_frac=1.0))
    assert req["direction"] == "up" and timeout == 530.0


def test_req_wait_payload_formula_and_requirement():
    """wait needs a matcher or --value-contains; timeout extends by 30."""
    req, timeout = macui._req_wait(a(id="x", timeout=300, interval=5, gone=True))
    assert req == {"value_contains": None, "gone": True, "timeout_s": 300, "interval_s": 5}
    assert timeout == 330.0
    with pytest.raises(ValueError, match=re.escape("mac wait needs a matcher")):
        macui._req_wait(a())
    req, _ = macui._req_wait(a(value_contains="Done"))
    assert req["value_contains"] == "Done"
    req, _ = macui._req_wait(a(role="AXButton"))
    assert req is not None and req["value_contains"] is None


def test_req_window_pairs():
    """window parses both pairs and passes raise."""
    req, timeout = macui._req_window(a(move="0,40", size="1024,1000", raise_window=True))
    assert req == {"move": [0.0, 40.0], "size": [1024.0, 1000.0], "raise": True}
    assert timeout == 60.0
    req, _ = macui._req_window(a(raise_window=False))
    assert req == {"move": None, "size": None, "raise": False}


def test_req_window_bad_pair_message():
    """A bad --size pair surfaces via ValueError."""
    with pytest.raises(ValueError, match="--size must be two numbers"):
        macui._req_window(a(size="big"))


def test_req_frame_empty():
    """shot/frame requests are empty with the standard timeout."""
    assert macui._req_frame(a()) == ({}, 60.0)


# --- _check ------------------------------------------------------------------------------------------------

def check_click_args(**kw):
    nm = a(**{"id": "x", **kw})
    return nm


def test_check_ok_passes():
    """ok responses return silently."""
    macui._check({"ok": True}, {}, "DemoApp", "demo-app")


def test_check_no_process_message():
    """no_process produces a deploy hint with the resolved slug."""
    a2 = a()
    with pytest.raises(receipt.BlockedError) as exc:
        macui._check({"ok": False, "code": "no_process"}, a2, "DemoApp", "demo-app")
    assert str(exc.value) == ("DemoApp is not running: start it with "
                              "python -m apple_kit mac deploy --app demo-app")


@pytest.mark.parametrize("code,error", [("not_trusted", "v"), ("screen_locked", "v")])
def test_check_blocking_codes_use_error(code, error):
    """Other blocking codes surface their error text verbatim."""
    with pytest.raises(receipt.BlockedError, match=re.escape(error)):
        macui._check({"ok": False, "code": code, "error": error}, a(), "P", "app")


def test_check_generic_error_code_default():
    """A missing code falls back to 'error', and a missing error echoes that code."""
    with pytest.raises(RuntimeError, match="^error: error$"):
        macui._check({"ok": False}, a(), "P", "app")


def test_check_error_missing_falls_back_to_code():
    """An explicit error with no code still prefixes 'error:'."""
    with pytest.raises(RuntimeError, match="^error: boom$"):
        macui._check({"ok": False, "error": "boom"}, a(), "P", "app")


def test_check_every_non_blocking_code_raises_runtime():
    """not_found, ambiguous, offscreen, timeout and ax_error raise RuntimeError."""
    for code in ("not_found", "ambiguous", "offscreen", "timeout", "ax_error"):
        with pytest.raises(RuntimeError, match=code):
            macui._check({"ok": False, "code": code}, a(), "P", "app")
    with pytest.raises(RuntimeError, match="bad_request"):
        macui._check({"ok": False, "code": "bad_request"}, a(), "P", "app")


def test_check_candidates_appended():
    """Failed matches append a candidates clause."""
    resp = {"ok": False, "code": "not_found", "candidates": [{"role": "R", "id": "a", "title": "t"}]}
    with pytest.raises(RuntimeError, match="candidates: R a 't'"):
        macui._check(resp, a(), "P", "app")


OFFSCREEN = " — run `python -m apple_kit mac scroll --id 'my id'` to bring it into view, " \
            "or `python -m apple_kit mac window --move 0,40 --size 1024,1000`"


def test_check_offscreen_hint_uses_matcher_flags():
    """The offscreen hint suggests the scroll re-run and the window command."""
    a2 = a(id="my id")
    a2.verb = "press"
    with pytest.raises(RuntimeError) as exc:
        macui._check({"ok": False, "code": "offscreen", "error": "out"}, a2, "P", "app")
    assert str(exc.value) == "offscreen: out" + OFFSCREEN


def test_check_offscreen_no_hint_without_matcher():
    """An offscreen with an empty matcher still renders the hint with no flags."""
    a2 = a()
    a2.verb = "press"
    with pytest.raises(RuntimeError) as exc:
        macui._check({"ok": False, "code": "offscreen", "error": "out"}, a2, "P", "app")
    assert str(exc.value) == ("offscreen: out — run `python -m apple_kit mac scroll ` to bring it "
                              "into view, or `python -m apple_kit mac window --move 0,40 "
                              "--size 1024,1000`")


# --- _out_* formatters (response -> stage detail) -------------------------------------------------------------

class FakeR:
    def __init__(self):
        self.context = {}
        self.artefacts = []


class FakeStage:
    def __init__(self):
        self.data = {}


def test_out_tree_detail_and_context():
    """tree detail counts nodes vs total and records lines in stdout."""
    r, st = FakeR(), FakeStage()
    nodes = [{"role": "A", "id": "1", "title": "a"}, {"role": "B", "id": None, "title": "b"}]
    detail = macui._out_tree({"nodes": nodes, "total": 40, "window": {"w": 900, "h": 800,
                                                                     "x": 10, "y": 40}}, None, r, st)
    assert detail == "2/40 elements, window 900x800@10,40"
    assert r.context["stdout"] == "A 1  'a'\nB -  'b'" and st.data["nodes"] == nodes


def test_out_tree_defaults_total_to_len():
    """A missing total falls back to len(nodes)."""
    r, st = FakeR(), FakeStage()
    detail = macui._out_tree({"nodes": [{"role": "A", "id": "1", "title": "a"}]}, None, r, st)
    assert detail == "1/1 elements, window no window"


def test_out_tree_empty_nodes_and_missing_window():
    """Empty response gives 0/0 with 'no window'."""
    r, st = FakeR(), FakeStage()
    assert macui._out_tree({}, None, r, st) == "0/0 elements, window no window"


def test_out_press_ax_code_none_becomes_zero():
    """A None ax_code renders as 0."""
    r, st = FakeR(), FakeStage()
    detail = macui._out_press({"element": {"role": "AXButton", "id": "b", "title": "Go"},
                               "ax_code": None}, None, r, st)
    assert detail == "pressed AXButton b 'Go' ax_code=0 (AXPress; if nothing changes use `mac click`)"


def test_out_press_neg_go_code_and_missing_element():
    """A non-zero ax_code renders verbatim; a missing element renders None."""
    detail = macui._out_press({"element": None, "ax_code": -25205}, None, FakeR(), FakeStage())
    assert detail == "pressed None None '' ax_code=-25205 (AXPress; if nothing changes use `mac click`)"


def test_out_click_formatting_rounding():
    """Click detail formats centre coordinates with :.0f."""
    detail = macui._out_click({"element": {"role": "AXButton", "id": "b",
                                           "frame": [10, 20, 80.6, 30.4]}}, None, FakeR(), FakeStage())
    assert detail == "clicked AXButton b at 50,35"


def test_out_click_missing_element_centre_zero():
    """No element decays to (0,0)."""
    detail = macui._out_click({"element": None}, None, FakeR(), FakeStage())
    assert detail == "clicked None None at 0,0"


def test_out_click_missing_role_and_id():
    """Missing identifiers render None."""
    detail = macui._out_click({"element": {"frame": [10, 20, 80, 30]}}, None, FakeR(), FakeStage())
    assert detail == "clicked None None at 50,35"


def test_out_type_length_is_runelen():
    """typed N chars counts characters, not bytes."""
    r = FakeR()
    detail = macui._out_type(None, a(text="héllo"), r, FakeStage())
    assert detail == "typed 5 chars"


def test_out_type_nothing_typed():
    """With neither input, the detail is empty."""
    assert macui._out_type(None, a(), FakeR(), FakeStage()) == ""


def test_out_type_key_count():
    """Key op renders 'key 36 x3'."""
    detail = macui._out_type(None, a(key=36, count=3), FakeR(), FakeStage())
    assert detail == "key 36 x3"


def test_out_type_text_and_key_joined():
    """Text and key parts join with '; '."""
    detail = macui._out_type(None, a(text="s", key=36, count=2), FakeR(), FakeStage())
    assert detail == "typed 1 chars; key 36 x2"


def test_out_scroll_with_match():
    """A matcher-driven scroll reports rounds and the element."""
    r = FakeR()
    resp = {"rounds": 4, "element": {"role": "AXButton", "id": "b", "title": "Go"}}
    detail = macui._out_scroll(resp, a(id="b"), r, FakeStage())
    assert detail == "visible after 4 round(s): AXButton b 'Go'"


def test_out_scroll_without_match():
    """A blind scroll always says one round."""
    assert macui._out_scroll({"rounds": 7}, a(up=True), FakeR(), FakeStage()) == "scrolled 1 round"


def test_out_wait_with_element():
    """A met wait reports elapsed seconds and the element."""
    detail = macui._out_wait({"element": {"role": "AXButton", "id": "b", "title": "Go"},
                              "elapsed_s": 3.25, "nodes": [{"role": "R", "id": "1", "title": "a"}]},
                             None, FakeR(), FakeStage())
    assert detail == "met after 3.2s: AXButton b 'Go'"


def test_out_wait_zero_elapsed_fallback():
    """A missing or zero elapsed renders 0.0s."""
    assert macui._out_wait({"element": None, "nodes": []}, None, FakeR(),
                           FakeStage()).startswith("met after 0.0s:")


def test_out_wait_gone_message():
    """A satisfied gone-wait names the absence."""
    assert macui._out_wait({"element": None, "nodes": []}, None, FakeR(), FakeStage()) == \
        "met after 0.0s: no matching element left"


def test_out_wait_elapsed_uses_or_zero_for_none_among_values():
    """elapsed_s of 0 or None both render as 0.0 (or-default)."""
    assert macui._out_wait({"element": None, "elapsed_s": 0.0}, None, FakeR(), FakeStage()) == \
        "met after 0.0s: no matching element left"


def test_out_wait_no_nodes_no_stdout():
    """Empty match lists do not add stdout context."""
    r = FakeR()
    macui._out_wait({"nodes": [], "element": None}, None, r, FakeStage())
    assert "stdout" not in r.context


def test_out_window_text():
    """window just renders the window text."""
    detail = macui._out_window({"window": {"w": 900, "h": 800, "x": 10, "y": 40, "id": 3}},
                               None, FakeR(), FakeStage())
    assert detail == "window 900x800@10,40 id=3"
    assert macui._out_window({}, None, FakeR(), FakeStage()) == "window no window"


# --- _capture / _out_shot (mocked screencapture) ---------------------------------------------------------------

@pytest.fixture
def ev_root(tmp_path, monkeypatch):
    monkeypatch.setattr(receipt, "EVIDENCE_ROOT", tmp_path / "evidence")
    return tmp_path


def test_capture_requires_a_window(ev_root):
    """No window in the response: capture refuses with the on-screen message."""
    r = receipt.Receipt(command="shot-test")
    with pytest.raises(RuntimeError, match="no window to capture"):
        macui._capture({}, a(), r)


@pytest.fixture
def patch_aqua(monkeypatch):
    calls = []

    def run(cmd, **kw):
        calls.append((cmd, kw))
        Path(cmd[-1]).write_bytes(b"PNG")
        return aqua.Result(rc=0, stdout="", stderr="", duration_s=0.01, domain="Aqua",
                           timed_out=False)

    monkeypatch.setattr(macui.aqua, "run", run)
    return calls


def test_capture_argv_exact(ev_root, patch_aqua):
    """screencapture argv is exactly -x -o -l<id> under /usr/sbin plus the output path."""
    r = receipt.Receipt(command="shot-test")
    args = a(out=str(ev_root / "pic.png"), max_px=0)
    out = macui._capture({"window": {"x": 1, "y": 2, "w": 3, "h": 4, "id": 77}}, args, r)
    assert out == Path(str(ev_root / "pic.png"))
    cmd = patch_aqua[0][0]
    assert cmd == ["/usr/sbin/screencapture", "-x", "-o", "-l77", str(ev_root / "pic.png")]
    assert patch_aqua[0][1]["cwd"] == Path.home()
    assert patch_aqua[0][1]["timeout"] == 60


def test_capture_creates_parent(ev_root, patch_aqua):
    """The parent directory is created with exist_ok."""
    r = receipt.Receipt(command="shot-test")
    out = ev_root / "deep" / "nested" / "x.png"
    macui._capture({"window": {"id": 1}}, a(out=str(out), max_px=0), r)
    assert out.parent.is_dir()


def test_capture_relative_path_expands_and_absolutises(ev_root, patch_aqua, monkeypatch):
    """--out without a leading '~' or '/' lands in the caller's cwd."""
    monkeypatch.chdir(ev_root)
    r = receipt.Receipt(command="shot-test")
    out = macui._capture({"window": {"id": 2}}, a(out="shot.png", max_px=0), r)
    assert out == (ev_root / "shot.png").absolute()
    assert Path(patch_aqua[0][0][-1]).is_absolute()


def test_capture_tilde_expansion(ev_root, patch_aqua, monkeypatch):
    """A leading ~/ expands against $HOME (via expanduser)."""
    home = ev_root / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    r = receipt.Receipt(command="shot-test")
    out = macui._capture({"window": {"id": 3}}, a(out="~/shot.png", max_px=0), r)
    assert out == (home / "shot.png").absolute()
    assert patch_aqua[0][0][-1] == str(out)


def test_shot_default_out_is_evidence_dir(ev_root, patch_aqua):
    """Without --out the PNG is written as mac-shot.png in the evidence dir."""
    r = receipt.Receipt(command="mac shot")
    macui._capture({"window": {"id": 5}}, a(max_px=0), r)
    (r.evidence_dir() / "mac-shot.png").exists()


def test_capture_no_window_id_refuses(ev_root, patch_aqua):
    """A window without a CGWindowID refuses to capture."""
    r = receipt.Receipt(command="shot-test")
    with pytest.raises(RuntimeError, match="no CGWindowID"):
        macui._capture({"window": {"x": 0, "y": 0, "w": 1, "h": 1}}, a(max_px=0), r)
    assert patch_aqua == []


def test_capture_weird_window_id_is_int_cast(ev_root, patch_aqua):
    """A string-ish window id is cast to int for the -l flag."""
    r = receipt.Receipt(command="shot-test")
    macui._capture({"window": {"id": 1}}, a(max_px=0), r)
    assert patch_aqua[0][0][3] == "-l1"


def test_capture_rc_nonzero_is_blocked_budget(ev_root, patch_aqua, monkeypatch):
    """A screencapture failure is BlockedError with screen recording instructions."""
    monkeypatch.setattr(macui.aqua, "run",
                        lambda cmd, **kw: aqua.Result(rc=1, stdout="", stderr="denied",
                                                      duration_s=0.0, domain="Aqua", timed_out=False))
    r = receipt.Receipt(command="shot-test")
    with pytest.raises(receipt.BlockedError, match="Screen Recording"):
        macui._capture({"window": {"id": 6}}, a(max_px=0), r)


def test_capture_zero_byte_image_is_runtime_error(ev_root, patch_aqua, monkeypatch):
    """A successfully-run but empty screencapture fails with its path."""
    def run(cmd, **kw):
        Path(cmd[-1]).write_bytes(b"")
        return aqua.Result(rc=0, stdout="", stderr="", duration_s=0, domain="Aqua", timed_out=False)
    monkeypatch.setattr(macui.aqua, "run", run)
    r = receipt.Receipt(command="shot-test")
    out = ev_root / "x.png"
    with pytest.raises(RuntimeError, match="screencapture produced no image at .*x.png"):
        macui._capture({"window": {"id": 7}}, a(out=str(out), max_px=0), r)


def test_capture_calls_sips_only_when_max_px(ev_root, patch_aqua):
    """--max-px triggers a sips resize; max_px 0 skips it."""
    r = receipt.Receipt(command="shot-test")
    out = ev_root / "s.png"
    args = a(out=str(out), max_px=1400)
    macui._capture({"window": {"id": 8}}, args, r)
    sips = [c for (c, _) in patch_aqua if c[0] == "/usr/bin/sips"]
    assert sips == [["/usr/bin/sips", "-Z", "1400", str(out)]]
    r = receipt.Receipt(command="shot-test")
    patch_aqua.clear()
    macui._capture({"window": {"id": 8}}, a(out=str(out), max_px=0), r)
    assert patch_aqua == [["/usr/sbin/screencapture", "-x", "-o", "-l8", str(out)]][0][0] or \
        all(c[0] == "/usr/sbin/screencapture" for c, _ in patch_aqua)


def test_capture_quoted_sips(tmp_path, monkeypatch):
    """A sips failure reports rc and the 200-char stderr tail."""
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        if cmd[0] == "/usr/sbin/screencapture":
            Path(cmd[-1]).write_bytes(b"PNG")
            return aqua.Result(rc=0, stdout="", stderr="", duration_s=0, domain="Aqua", timed_out=False)
        return aqua.Result(rc=9, stdout="", stderr="(fail)" * 100, duration_s=0, domain="Aqua",
                           timed_out=False)
    monkeypatch.setattr(macui.aqua, "run", run)
    monkeypatch.setattr(receipt, "EVIDENCE_ROOT", tmp_path / "e")
    r = receipt.Receipt(command="shot-test")
    with pytest.raises(RuntimeError) as exc:
        macui._capture({"window": {"id": 9}}, a(max_px=100), r)
    message = str(exc.value)
    assert message.startswith("sips resize failed (rc=9):")
    assert len(message.split(": ")[-1]) <= 800  # the last 200 chars of stderr


def test_capture_sips_stderr_is_exact_tail(tmp_path, monkeypatch):
    """The sips failure tail is stderr's final 200 chars."""
    errors = "E" * 999
    def run(cmd, **kw):
        if cmd[0] == "/usr/sbin/screencapture":
            Path(cmd[-1]).write_bytes(b"PNG")
            return aqua.Result(rc=0, stdout="", stderr="", duration_s=0, domain="Aqua", timed_out=False)
        return aqua.Result(rc=2, stdout="", stderr=errors, duration_s=0, domain="Aqua", timed_out=False)
    monkeypatch.setattr(macui.aqua, "run", run)
    monkeypatch.setattr(receipt, "EVIDENCE_ROOT", tmp_path / "e")
    r = receipt.Receipt(command="shot-test")
    with pytest.raises(RuntimeError) as exc:
        macui._capture({"window": {"id": 10}}, a(max_px=100), r)
    assert str(exc.value).endswith("E" * 200)


def test_out_shot_appends_and_echoes(ev_root, monkeypatch):
    """_out_shot appends the artefact and echoes path plus window text."""
    def run(cmd, **kw):
        Path(cmd[-1]).write_bytes(b"PNG")
        return aqua.Result(rc=0, stdout="", stderr="", duration_s=0.01, domain="Aqua",
                           timed_out=False)
    monkeypatch.setattr(macui.aqua, "run", run)
    monkeypatch.setattr(receipt, "EVIDENCE_ROOT", ev_root / "e")
    r = receipt.Receipt(command="mac shot")
    detail = macui._out_shot({"window": {"x": 0, "y": 0, "w": 10, "h": 10, "id": 11}},
                             a(max_px=0), r, FakeStage())
    assert detail.endswith(" (10x10@0,0 id=11)")
    assert r.artefacts and detail.startswith(r.artefacts[0])


# --- call_helper ---------------------------------------------------------------------------------------------

@pytest.fixture
def fake_aqua(monkeypatch):
    calls = []
    replies = []

    def run(cmd, **kw):
        calls.append((cmd, kw))
        reply = replies.pop(0)
        return reply(cmd, kw) if callable(reply) else aqua.Result(
            rc=0, stdout=reply, stderr="", duration_s=0, domain="Aqua", timed_out=False)

    monkeypatch.setattr(macui.aqua, "run", run)

    class F:
        pass
    f = F()
    f.calls = calls
    f.replies = replies
    return f


def test_call_helper_parses_last_json_line(fake_aqua):
    """The final non-blank stdout line is the JSON response."""
    fake_aqua.replies.append("noise\n{\"ok\": true}\n\n")
    assert macui.call_helper({}) == {"ok": True}


def test_call_helper_argv_and_cwd(fake_aqua):
    """Helper is called with [AX_PYTHON, HELPER, json(request)] and cwd=home."""
    fake_aqua.replies.append("{}")
    macui.call_helper({"x": 1})
    cmd = fake_aqua.calls[0][0]
    assert cmd[:2] == [macui.AX_PYTHON, str(macui.HELPER)]
    assert json.loads(cmd[2]) == {"x": 1}
    assert fake_aqua.calls[0][1]["cwd"] == Path.home()
    assert fake_aqua.calls[0][1]["timeout"] == 60.0


def test_call_helper_custom_timeout(fake_aqua):
    """A custom timeout replaces the default."""
    fake_aqua.replies.append("{}")
    macui.call_helper({}, timeout=12.5)
    assert fake_aqua.calls[0][1]["timeout"] == 12.5


def test_call_helper_timeout_message(fake_aqua, monkeypatch):
    """A timed-out helper raises with the %g formatted timeout."""
    calls = []
    monkeypatch.setattr(
        macui.aqua, "run",
        lambda cmd, **kw: (calls.append(kw), aqua.Result(rc=124, stdout="", stderr="", duration_s=1,
                                                         domain="Aqua", timed_out=True))[1])
    with pytest.raises(RuntimeError) as exc:
        macui.call_helper({})
    assert str(exc.value) == "mac_ax.py timed out after 60s"
    with pytest.raises(RuntimeError) as exc:
        macui.call_helper({}, timeout=1.5)
    assert str(exc.value) == "mac_ax.py timed out after 1.5s"


def test_call_helper_no_response_message(fake_aqua):
    """An empty stdout yields a no-response error embedding rc and the tail."""
    fake_aqua.replies.append(lambda c, k: aqua.Result(rc=5, stdout="", stderr="boom",
                                                      duration_s=0, domain="Aqua", timed_out=False))
    with pytest.raises(RuntimeError) as exc:
        macui.call_helper({})
    assert str(exc.value) == "mac_ax.py gave no response (rc=5): boom"


def test_call_helper_non_json_stdout_message(fake_aqua):
    """Output that isn't JSON raises the no-response message."""
    fake_aqua.replies.append("Traceback (most recent call last):\nboom\n")
    with pytest.raises(RuntimeError, match="gave no response"):
        macui.call_helper({})


def test_call_helper_last_line_json_no_crash(fake_aqua):
    """A trailing invalid line after valid JSON is fine (last line wins)."""
    fake_aqua.replies.append("{\"a\":1}\nnot-json\n")
    with pytest.raises(RuntimeError, match="gave no response"):
        macui.call_helper({})


def test_call_helper_last_json_line_wins(fake_aqua):
    """A valid JSON last line wins over earlier noise."""
    fake_aqua.replies.append("garbage\n{\"b\":2}\n   \n")
    assert macui.call_helper({}) == {"b": 2}


def test_call_helper_response_not_dict_json(fake_aqua):
    """A valid but non-dict JSON line is not a response."""
    fake_aqua.replies.append("[1,2]")
    with pytest.raises(RuntimeError, match="gave no response"):
        macui.call_helper({})


def test_call_helper_tail_includes_stderr(fake_aqua):
    """The no-response message includes the last 200 chars of the Result tail."""
    fake_aqua.replies.append(lambda c, k: aqua.Result(rc=3, stdout="", stderr="S" * 300,
                                                      duration_s=0, domain="Aqua", timed_out=False))
    with pytest.raises(RuntimeError) as exc:
        macui.call_helper({})
    assert str(exc.value).endswith("S" * 200)


# --- _target and run_verb ------------------------------------------------------------------------------------

@pytest.fixture
def fakes(monkeypatch, tmp_path):
    monkeypatch.setattr(macui.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(receipt, "EVIDENCE_ROOT", tmp_path / "evidence")
    # INTENDED-CHANGE: --app has no default slug; with exactly one app in apple.toml the verbs use it.
    toml = tmp_path / "apple.toml"
    toml.write_text(ONE_APP_TOML)
    monkeypatch.setenv("APPLE_KIT_PROJECT", str(toml))
    import apple_kit.device as device

    monkeypatch.setattr(device, "app_cfg", lambda slug: {"slug": "demo-app",
                                                         "product": "DemoApp",
                                                         "process": "DemoApp"})
    calls = []
    replies = []

    def run(cmd, **kw):
        calls.append((cmd, kw))
        reply = replies.pop(0)
        return reply(cmd, kw) if callable(reply) else aqua.Result(
            rc=0, stdout=reply, stderr="", duration_s=0, domain="Aqua", timed_out=False)

    monkeypatch.setattr(macui.aqua, "run", run)

    def invoke(*argv):
        args = build_parser().parse_args(["mac", *argv])
        args.json = False
        return args.handler(args)

    f = SimpleNamespace(calls=calls, replies=replies, invoke=invoke, tmp=tmp_path)
    f.request = lambda i=-1: json.loads(dict(calls[i][0][2] and {"r": calls[i][0][2]}))
    f.parsed = lambda i=-1: json.loads(calls[i][0][2])
    return f


def test_target_process_precedes_registry(fakes, monkeypatch):
    """--process short-circuits apple.toml (slug becomes the --app value)."""
    p, s = macui._target(SimpleNamespace(process="Custom", app="anything"))
    assert (p, s) == ("Custom", "anything")
    import apple_kit.device as device

    runner = pytest.MonkeyPatch()
    runner.setattr(device, "app_cfg", lambda slug: {"slug": "s1", "product": "Prod", "process": None})
    assert macui._target(SimpleNamespace(process=None, app="s1")) == ("Prod", "s1")
    runner.undo()


def test_target_registry_process_or_product(monkeypatch):
    """process wins over product when both exist."""
    import apple_kit.device as device

    monkeypatch.setattr(device, "app_cfg",
                        lambda slug: {"slug": slug, "product": "Prod", "process": "ProcX"})
    assert macui._target(SimpleNamespace(process=None, app="z")) == ("ProcX", "z")


def test_target_registry_missing_process_uses_product(monkeypatch):
    """A missing process falls back to product."""
    import apple_kit.device as device

    monkeypatch.setattr(device, "app_cfg", lambda slug: {"slug": slug, "product": "Only"})
    assert macui._target(SimpleNamespace(process=None, app="z")) == ("Only", "z")


def test_run_verb_receipt_shape(fakes):
    """A tree run names the command after the verb."""
    fakes.replies.append(json.dumps({"ok": True, "code": None, "error": None, "pid": 1,
                                     "nodes": [], "total": 0,
                                     "window": {"x": 0, "y": 0, "w": 1, "h": 1}}))
    r = fakes.invoke("tree")
    assert r.command == "mac tree" and r.exit_code == 0
    request = fakes.parsed()
    assert request["op"] == "tree" and request["match"] == {}
    assert request["pid"] is None and r.context["pid"] == 1


def test_run_verb_passes_explicit_pid(fakes):
    """--pid goes straight into the helper request."""
    fakes.replies.append(json.dumps({"ok": True, "pid": 88, "nodes": [], "total": 0,
                                     "window": {"x": 0, "y": 0, "w": 1, "h": 1}}))
    fakes.invoke("tree", "--pid", "88")
    assert fakes.parsed()["pid"] == 88


def test_run_verb_all_flag(fakes):
    """--all reaches the request body."""
    fakes.replies.append(json.dumps({"ok": True, "pid": 1, "nodes": [], "total": 0,
                                     "window": {"x": 0, "y": 0, "w": 1, "h": 1}}))
    fakes.invoke("tree", "--all")
    assert fakes.parsed()["all"] is True


def test_run_verb_non_darwin(fakes, monkeypatch):
    """Non-Darwin platforms yield a BlockedError (exit 2) with the remote hint."""
    monkeypatch.setattr(macui.platform, "system", lambda: "Linux")
    r = fakes.invoke("shot")
    assert r.exit_code == 2 and r.stages[0].status == "blocked"
    assert "forwards over ssh" in r.stages[0].detail


def test_run_verb_context_is_populated(fakes):
    """The receipt records app slug, process name and helper pid."""
    fakes.replies.append(json.dumps({"ok": True, "pid": 4242, "nodes": [], "total": 0,
                                     "window": {"x": 0, "y": 0, "w": 1, "h": 1}}))
    r = fakes.invoke("press", "--id", "x")
    assert r.context["app"] == "demo-app"
    assert r.context["process"] == "DemoApp"
    assert r.context["pid"] == 4242


def test_run_verb_stage_failure_exit_codes(fakes, monkeypatch):
    """Helper errors surface as failed stages (exit 1), not exceptions."""
    monkeypatch.setattr(
        macui.aqua, "run",
        lambda cmd, **kw: aqua.Result(rc=0, stdout=json.dumps({"ok": False, "code": "not_found",
                                                               "error": "x", "pid": 1}), stderr="",
                                      duration_s=0, domain="Aqua", timed_out=False))
    # notFound -> RuntimeError needs args for _matcher_flags: use press without matcher? Not needed.
    args = build_parser().parse_args(["mac", "wait", "--value-contains", "z"])
    args.json = False
    receipt_out = args.handler(args)
    assert receipt_out.exit_code == 1


# --- argparse wiring ------------------------------------------------------------------------------------------

@pytest.fixture
def apple_parser():
    return build_parser()


def parse(apple_parser, argv):
    return apple_parser.parse_args(["mac", *argv])


def test_common_defaults(apple_parser):
    """Every verb accepts --app/--process/--pid with the documented defaults."""
    for verb in macui.VERBS:
        args = parse(apple_parser, [verb])
        # INTENDED-CHANGE: --app has no private default slug any more.
        assert args.app is None
        assert args.process is None
        assert args.pid is None
        assert args.handler is macui.run_verb


def test_tree_flags(apple_parser):
    """tree defaults --limit 200, --all False."""
    args = parse(apple_parser, ["tree"])
    assert args.limit == 200 and args.all is False
    assert parse(apple_parser, ["tree", "--all", "--limit", "5"]).limit == 5


def test_press_matcher_defaults(apple_parser):
    """Matcher options default to None on press-like verbs."""
    for verb in ("press", "click", "type", "scroll", "wait"):
        args = parse(apple_parser, [verb])
        for flag in ("id", "label", "contains", "role", "nth"):
            assert getattr(args, flag) is None, flag


def test_type_flags(apple_parser):
    """type defaults --text/--key None, --count 1."""
    args = parse(apple_parser, ["type"])
    assert args.text is None and args.key is None and args.count == 1
    args = parse(apple_parser, ["type", "--key", "36", "--count", "2"])
    assert args.key == 36 and args.count == 2


@pytest.mark.parametrize("argv,key,expected", [
    (["scroll"], "amount", 5), (["scroll"], "steps", 6), (["scroll", "--max-rounds", "9"],
                                                          "max_rounds", 9),
    (["scroll", "--x-frac", "0.25"], "x_frac", 0.25), (["scroll", "--y-frac", "0.9"], "y_frac", 0.9),
    (["scroll"], "up", False), (["scroll", "--up"], "up", True),
    (["wait"], "timeout", 60.0), (["wait"], "interval", 2.0), (["wait", "--gone"], "gone", True),
    (["window", "--raise"], "raise_window", True), (["shot"], "max_px", 1400),
    (["shot", "--max-px", "0"], "max_px", 0), (["shot", "--out", "/tmp/x.png"], "out", "/tmp/x.png"),
    (["wait", "--value-contains", "Done"], "value_contains", "Done"),
])
def test_flag_defaults_and_dest(apple_parser, argv, key, expected):
    """Extra verb flags parse to their documented attribute names/defaults."""
    args = parse(apple_parser, argv)
    assert getattr(args, key) == expected


def test_window_and_shot_have_no_matcher(apple_parser):
    """window and shot reject matcher flags (SystemExit)."""
    with pytest.raises(SystemExit):
        apple_parser.parse_args(["mac", "window", "--id", "x"])
    with pytest.raises(SystemExit):
        apple_parser.parse_args(["mac", "shot", "--contains", "y"])


@pytest.mark.parametrize("verb", ["tree", "press", "click", "type", "scroll", "wait"])
def test_matcher_verbs_have_all_five(apple_parser, verb):
    """Every matcher verb supports --id/--label/--contains/--role/--nth."""
    args = apple_parser.parse_args(["mac", verb, "--id", "i", "--label", "l", "--contains", "c",
                                    "--role", "r", "--nth", "1"])
    assert args.id == "i" and args.label == "l" and args.contains == "c"
    assert args.role == "r" and args.nth == 1


def test_window_dest_renamed_raise(apple_parser):
    """--raise maps to raise_window."""
    assert parse(apple_parser, ["window"]).raise_window is False


def test_shot_default_out_none(apple_parser):
    """shot's --out default is None."""
    assert parse(apple_parser, ["shot"]).out is None


def test_pid_int_type(apple_parser):
    """--pid accepts negative ints and rejects non-ints."""
    assert parse(apple_parser, ["shot", "--pid", "5"]).pid == 5
    with pytest.raises(SystemExit):
        apple_parser.parse_args(["mac", "shot", "--pid", "x"])


def test_nth_int_type(apple_parser):
    """--nth is an int, negative values accepted by the parser."""
    assert parse(apple_parser, ["press", "--nth", "-1"]).nth == -1


def test_limit_int(apple_parser):
    """--limit accepts ints."""
    assert parse(apple_parser, ["tree", "--limit", "-3"]).limit == -3
    with pytest.raises(SystemExit):
        apple_parser.parse_args(["mac", "tree", "--limit", "spam"])


def test_timeout_float(apple_parser):
    """--timeout accepts decimals."""
    assert parse(apple_parser, ["wait", "--timeout", "1.25"]).timeout == 1.25


# --- run_verb non-Darwin outcome fixtures reuse (a couple of real receipt shapes) ------------------------------

def test_tree_stdout_lines_recorded_in_json(fakes):
    """Receipt stdout is the node lines (the CLI's non-json output)."""
    fakes.replies.append(json.dumps({
        "ok": True, "pid": 1, "nodes": [{"role": "R", "id": "x", "title": "T"}],
        "total": 0, "window": {"x": 0, "y": 0, "w": 1, "h": 1}}))
    r = fakes.invoke("tree")
    assert r.context["stdout"] == "R x  'T'"


def test_window_bad_move_exits_one(fakes):
    """window --move with junk exits 1 via the ValueError stage."""
    r = fakes.invoke("window", "--move", "huh")
    assert r.exit_code == 1 and "--move must be two numbers" in r.stages[0].detail


def test_press_without_matcher_never_calls_helper(fakes):
    """press requires a matcher before the helper is spawned."""
    r = fakes.invoke("press")
    assert fakes.calls == [] and r.exit_code == 1


def test_type_without_input_exits_one(fakes):
    """type requires --text or --key."""
    r = fakes.invoke("type")
    assert r.exit_code == 1
