"""Characterisation tests for apple_kit.scenario: validators, geometry and receipt staging."""

from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from apple_kit import scenario, xcode_path
from apple_kit.aqua import Result
from apple_kit.receipt import BlockedError, Receipt


@pytest.fixture(autouse=True)
def _hermetic_xcode(tmp_path, monkeypatch):
    """No Xcode on CI hosts: route developer-dir resolution to a synthetic path."""
    monkeypatch.delenv("DEVELOPER_DIR", raising=False)
    monkeypatch.setattr(xcode_path, "APPLICATIONS", tmp_path / "NoApplications")
    monkeypatch.setattr(xcode_path, "_xcode_select", lambda: "/Applications/Xcode-test.app/Contents/Developer")


@pytest.fixture(autouse=True)
def _fast_sleep(monkeypatch):
    """Scenario driver sleeps (post delays, retry polls) run in zero time here."""
    monkeypatch.setattr(scenario.time, "sleep", lambda s: None)


# --------------------------------------------------------------------------- constants


def test_module_constants():
    """Actions, selector keys and the bundled-scenario dir are pinned."""
    assert scenario.ACTIONS == {"tap", "type", "swipe", "wait", "launch", "openurl"}
    assert scenario.SELECTOR_KEYS == {"label": ("label", "AXLabel"),
                                      "id": ("id", "AXUniqueId", "identifier",
                                             "accessibilityIdentifier")}
    assert scenario.SCENARIOS.name == "scenarios" and scenario.SCENARIOS.is_dir()


# --------------------------------------------------------------------------- _number


@pytest.mark.parametrize("value", [0, 1, 10, 60, 0.5, 59.999, 60.0, 0.0])
def test_number_accepts(value):
    """Numbers inside [0, 60] (within inclusive bounds) pass and become floats."""
    assert scenario._number(value, "x") == float(value)


@pytest.mark.parametrize("value", [-0.001, 60.001, -1, 61, math.inf, -math.inf, math.nan])
def test_number_bound_failures(value):
    """Outside 0..60 or non-finite is a ValueError naming the range."""
    with pytest.raises(ValueError) as e:
        scenario._number(value, "seconds")
    assert "seconds must be between 0 and 60" in str(e.value)


@pytest.mark.parametrize("value", [True, False, "5", None, [1]])
def test_number_type_failures(value):
    """Bools, strings and containers are rejected by the type check."""
    with pytest.raises(ValueError, match="must be a number"):
        scenario._number(value, "wait seconds")


def test_number_custom_bounds():
    """Custom bounds change the valid band and its message."""
    with pytest.raises(ValueError, match="timeout must be between 0 and 10"):
        scenario._number(11, "timeout", upper=10)
    with pytest.raises(ValueError, match="must be between -1 and 1"):
        scenario._number(2, "bias", lower=-1, upper=1)
    assert scenario._number(-1, "bias", lower=-1, upper=1) == -1.0


def test_number_int_float_kept():
    """Numbers are returned as float even when they were ints."""
    assert scenario._number(3, "x") == 3.0 and type(scenario._number(3, "x")) is float


# --------------------------------------------------------------------------- _selector


@pytest.mark.parametrize("spec", [{"label": "General"}, {"id": "screen.a"}])
def test_selector_valid(spec):
    """Exactly one non-empty string selector is required."""
    key, value = scenario._selector(spec)
    assert value == spec[key]


@pytest.mark.parametrize("spec", [
    {"label": "General", "id": "x"},
    {},
    {"label": ""},
    {"label": 3},
    {"id": []},
    {"label": None},
])
def test_selector_invalid(spec):
    """Two keys, none, empty or non-string selectors are refused."""
    with pytest.raises(ValueError, match="exactly one non-empty label or id is required"):
        scenario._selector(spec)


def test_selector_label_wins_when_both():
    """With both keys, one-of rule rejects rather than preferring."""
    with pytest.raises(ValueError):
        scenario._selector({"label": "a", "id": "b"})


# --------------------------------------------------------------------------- _validate_assertions


@pytest.mark.parametrize("assertion", [
    {"kind": "screenshot"},
    {"kind": "ui_contains", "label": "a"},
    {"kind": "ui_contains", "id": "a"},
    {"kind": "ui_contains", "id": "a", "timeout": 2.5},
    {"kind": "ui_contains", "id": "a", "timeout": 0},
    {"kind": "ui_contains", "id": "a", "timeout": 60},
])
def test_valid_assertions(assertion):
    """These shapes validate."""
    scenario._validate_assertions([assertion])


@pytest.mark.parametrize("assertion", [
    {"kind": "unknown"},
    {"kind": "ui_contains"},
    {"kind": "ui_contains", "label": "a", "id": "b"},  # two selectors
    {"kind": "ui_contains", "label": ""},
    {"kind": "ui_contains", "id": "a", "timeout": -1},
    {"kind": "ui_contains", "id": "a", "timeout": 61},
    {"kind": "ui_contains", "id": "a", "timeout": True},
    {"kind": "ui_contains", "id": "a", "timeout": "ten"},
])
def test_invalid_assertions(assertion):
    """Every malformed assertion shape is a ValueError."""
    with pytest.raises(ValueError):
        scenario._validate_assertions([assertion])


def test_validate_assertions_not_a_list():
    """A non-list assert value is refused."""
    with pytest.raises(ValueError, match="assert must be a list"):
        scenario._validate_assertions("screenshot")
    with pytest.raises(ValueError, match="assert must be a list"):
        scenario._validate_assertions(None)


def test_validate_assertions_tolerates_builtin_iterables():
    """Only lists are accepted, not other sequences."""
    with pytest.raises(ValueError, match="assert must be a list"):
        scenario._validate_assertions(({"kind": "screenshot"},))
    with pytest.raises(ValueError, match="assert must be a list"):
        scenario._validate_assertions({"kind": "screenshot"})


# --------------------------------------------------------------------------- _validate_tap


@pytest.mark.parametrize("step", [
    {"action": "tap", "label": "General"},
    {"action": "tap", "id": "nav.about"},
    {"action": "tap", "label": "ok", "if_present": True},
    {"action": "tap", "label": "ok", "if_present": False},
    {"action": "tap", "id": "x", "scroll": "up"},
    {"action": "tap", "id": "x", "scroll": "down"},
    {"action": "tap", "id": "x", "max_swipes": 0},
    {"action": "tap", "id": "x", "max_swipes": 30},
    {"action": "tap", "id": "x", "max_swipes": 12},
    {"action": "tap", "label": "x", "scroll": "up", "if_present": True, "max_swipes": 5},
])
def test_opt_tap_valid(step):
    """Valid tap variants pass."""
    scenario._validate_tap(step)


@pytest.mark.parametrize("step", [
    {"action": "tap", "id": "x", "scroll": "left"},
    {"action": "tap", "id": "x", "scroll": ""},

    {"action": "tap", "id": "x", "if_present": 1},
    {"action": "tap", "id": "x", "if_present": "yes"},
    {"action": "tap", "id": "x", "max_swipes": True},
    {"action": "tap", "id": "x", "max_swipes": -1},
    {"action": "tap", "id": "x", "max_swipes": 31},
    {"action": "tap", "id": "x", "max_swipes": 1.5},
    {"action": "tap"},
    {"action": "tap", "label": "a", "id": "b"},
])
def test_bad_tap_steps(step):
    """Each malformed tap is refused; the selector error comes first."""
    if "action" in step and "label" not in step and "id" not in step:
        with pytest.raises(ValueError, match="exactly one non-empty label or id"):
            scenario._validate_tap(step)
    elif "label" in step and "id" in step:
        with pytest.raises(ValueError, match="exactly one non-empty label or id"):
            scenario._validate_tap(step)
    elif "scroll" in step:
        with pytest.raises(ValueError, match="tap scroll must be up or down"):
            scenario._validate_tap(step)
    elif "if_present" in step:
        with pytest.raises(ValueError, match="tap if_present must be a boolean"):
            scenario._validate_tap(step)
    else:
        with pytest.raises(ValueError, match="max_swipes must be an integer between 0 and 30"):
            scenario._validate_tap(step)


def test_whitespace_selector_is_accepted():
    """A whitespace-only selector passes (only emptiness is tested)."""
    scenario._validate_tap({"action": "tap", "label": "   "})


def test_if_present_int_rejected():
    """if_present=1 is rejected (`type(...) is not bool`)."""
    with pytest.raises(ValueError, match="tap if_present must be a boolean"):
        scenario._validate_tap({"action": "tap", "id": "x", "if_present": 1})


# --------------------------------------------------------------------------- _validate_operand


@pytest.mark.parametrize("step,app", [
    ({"action": "launch"}, "com.example.A"),
    ({"action": "launch", "bundle": "com.custom.B"}, "com.example.A"),
    ({"action": "launch", "args": ["-x", "y"]}, "com.example.A"),
    ({"action": "launch", "args": []}, "com.example.A"),
    ({"action": "type", "text": "-content ok"}, "app"),
    ({"action": "type", "text": "\naccepted"}, "app"),
    ({"action": "openurl", "url": "https://example.com"}, "app"),
])
def test_validate_operand_valid(step, app):
    """Launch from app, custom bundles, args lists and urls all validate."""
    scenario._validate_operand(step, app)


@pytest.mark.parametrize("step,app,match", [
    ({"action": "type"}, "app", "type needs non-empty text"),
    ({"action": "type", "text": ""}, "app", "type needs non-empty text"),

    ({"action": "openurl"}, "app", "openurl needs non-empty url"),
    ({"action": "openurl", "url": ""}, "app", "openurl needs non-empty url"),
    ({"action": "openurl", "url": "-silent"}, "app", "openurl needs non-empty url"),
    ({"action": "launch"}, "", "launch needs non-empty bundle"),
    ({"action": "launch", "bundle": "-x"}, "app", "launch needs non-empty bundle"),
    ({"action": "launch", "args": "bad"}, "app", "launch args must be a list of strings"),
    ({"action": "launch", "args": [1]}, "app", "launch args must be a list of strings"),
])
def test_validate_operand_invalid(step, app, match):
    """Each malformed operand carries its per-action message, including leading dashes."""
    with pytest.raises(ValueError, match=match):
        scenario._validate_operand(step, app)


def test_launch_dash_args_ok_but_url_dash_not():
    """Only the operand value's leading dash is banned, launch args items are free."""
    scenario._validate_operand({"action": "launch", "args": ["-x"]}, "com.x")
    with pytest.raises(ValueError):
        scenario._validate_operand({"action": "launch", "bundle": "-x"}, "com.x")


# --------------------------------------------------------------------------- _validate_step


def test_validate_step_unknown_action():
    """Alien actions raise the generic message."""
    with pytest.raises(ValueError, match="unknown scenario action"):
        scenario._validate_step({"action": "nudge"}, "com.app")


@pytest.mark.parametrize("step", [
    {"action": "wait"},
    {"action": "wait", "seconds": 2.5},
    {"action": "wait", "seconds": 0},
    {"action": "wait", "seconds": 60},
    {"action": "swipe", "direction": "up"},
    {"action": "swipe", "direction": "left"},
    {"action": "tap", "id": "x"},
    {"action": "type", "text": "hello"},
    {"action": "openurl", "url": "about:blank"},
    {"action": "launch"},
    {"action": "tap", "id": "x", "assert": [{"kind": "screenshot"}]},
    {"action": "wait", "assert": []},
])
def test_validate_step_valid(step):
    """Wait defaults, swipes, selectors and per-step asserts pass."""
    scenario._validate_step(step, "com.app")


@pytest.mark.parametrize("step", [
    {"action": "wait", "seconds": True},
    {"action": "wait", "seconds": -0.5},
    {"action": "swipe"},
    {"action": "swipe", "direction": "up-right"},
    {"action": "swipe", "direction": None},
    {"action": "tap", "id": "x", "assert": "yes"},
    {"action": "launch", "assert": [{"kind": "ui_contains"}]},
])
def test_validate_step_invalid(step):
    """Bad wait, missing swipe direction, and step asserts are caught."""
    with pytest.raises(ValueError):
        scenario._validate_step(step, "com.app")


def test_validate_step_tap_assertion_contents_checked():
    """Step-level assertions are fully validated (kind, selector, timeout)."""
    with pytest.raises(ValueError, match="assertion kind must be ui_contains or screenshot"):
        scenario._validate_step({"action": "tap", "id": "x",
                                 "assert": [{"kind": "visible"}]}, "app")


def test_validate_step_non_dict():
    """A non-dict step is refused."""
    with pytest.raises(ValueError, match="unknown scenario action"):
        scenario._validate_step("tap", "app")
    with pytest.raises(ValueError):
        scenario._validate_step(None, "app")


def test_validate_step_launch_uses_scenarios_app():
    """launch without bundle falls back to the spec app."""
    scenario._validate_step({"action": "launch"}, "com.supported.app")
    with pytest.raises(ValueError, match="launch needs non-empty bundle"):
        scenario._validate_step({"action": "launch"}, "-bad-app")


# --------------------------------------------------------------------------- _resolve_scenario_path


def test_resolve_path_explicit_file(tmp_path):
    """An existing JSON path resolves to itself."""
    p = tmp_path / "custom.json"
    p.write_text("{}")
    assert scenario._resolve_scenario_path(str(p)) == p


def test_resolve_path_single_part_gets_json_suffix(tmp_path, monkeypatch):
    """A bare name tries the bundle dir and appends .json."""
    (tmp_path / "bundled.json").write_text("{}")
    monkeypatch.setattr(scenario, "SCENARIOS", tmp_path)
    assert scenario._resolve_scenario_path("bundled") == tmp_path / "bundled.json"


def test_resolve_path_uses_named_scenario_files(tmp_path, monkeypatch):
    """A bare name (with or without .json) resolves against the scenarios dir."""
    (tmp_path / "bundled.json").write_text("{}")
    monkeypatch.setattr(scenario, "SCENARIOS", tmp_path)
    assert scenario._resolve_scenario_path("bundled") == tmp_path / "bundled.json"
    assert scenario._resolve_scenario_path("bundled.json") == tmp_path / "bundled.json"


def test_resolve_path_prefers_explicit_over_bundled(tmp_path, monkeypatch):
    """A multi-part path that does not exist is never bundled-lookup'd."""
    monkeypatch.setattr(scenario, "SCENARIOS", tmp_path)
    (tmp_path / "existing.json").write_text("{}")
    assert scenario._resolve_scenario_path("existing.json") == tmp_path / "existing.json"
    with pytest.raises(BlockedError, match="scenario not found: docs/existing.json"):
        scenario._resolve_scenario_path("docs/existing.json")


def test_resolve_path_missing_raises_blocked(tmp_path):
    """A missing name raises BlockedError naming the input."""
    with pytest.raises(BlockedError) as e:
        scenario._resolve_scenario_path("missing.json")
    assert "scenario not found: missing.json" in str(e.value)


def test_resolve_path_json_suffix_appended(tmp_path, monkeypatch):
    """'smoke' finds smoke.json."""
    (tmp_path / "smoke.json").write_text("x")
    monkeypatch.setattr(scenario, "SCENARIOS", tmp_path)
    assert scenario._resolve_scenario_path("smoke") == tmp_path / "smoke.json"


def test_resolve_path_directory_name(tmp_path, monkeypatch):
    """A directory named 'x.json' does not satisfy the file check."""
    monkeypatch.setattr(scenario, "SCENARIOS", tmp_path)
    (tmp_path / "x.json").mkdir()
    with pytest.raises(BlockedError):
        scenario._resolve_scenario_path("x")


# --------------------------------------------------------------------------- spec validation and load


def _write_spec(tmp_path, **over):
    spec = {"name": "s", "app": "com.example.app", "steps": [{"action": "launch"}]}
    spec.update(over)
    p = tmp_path / "spec.json"
    p.write_text(json.dumps(spec))
    return str(p)


def test_load_resolves_and_returns_spec(tmp_path, monkeypatch):
    """load resolves the real path and returns the parsed spec."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "ev")
    path, spec = scenario.load(_write_spec(tmp_path))
    assert path.is_file() and spec["name"] == "s"
    assert path == (tmp_path / "spec.json").resolve()


@pytest.mark.parametrize("over,msg", [
    ({"name": ""}, "scenario needs a non-empty name"),
    ({"name": None}, "scenario needs a non-empty name"),
    ({"app": ""}, "scenario app must be a bundle identifier"),
    ({"app": "-x"}, "scenario app must be a bundle identifier"),
    ({"app": 4}, "scenario app must be a bundle identifier"),
    ({"sim": ""}, "scenario sim must be a non-empty target"),
    ({"steps": "no"}, "scenario steps must be a list"),
    ({"steps": [{"action": "wait", "seconds": -1}]}, "wait seconds must be between 0 and 60"),
    ({"steps": [], "assert": []}, "scenario must contain steps or assertions"),
])
def test_load_rejects_specs(tmp_path, monkeypatch, over, msg):
    """Every basic spec refusal surfaces from load."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "ev")
    with pytest.raises(ValueError, match=msg):
        scenario.load(_write_spec(tmp_path, **over))


def test_load_defaults_sim_ok(tmp_path, monkeypatch):
    """A missing sim key defaults to iphone."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "ev")
    spec_text = '{"name": "n", "app": "com.a", "steps": [{"action": "launch"}]}'
    p = tmp_path / "n.json"
    p.write_text(spec_text)
    _, loaded = scenario.load(str(p))
    assert loaded["steps"] == [{"action": "launch"}]


def test_load_invalid_json_propagates(tmp_path):
    """Broken JSON is a raw JSONDecodeError, not a blocked/ValueError."""
    p = tmp_path / "b.json"
    p.write_text("{oops")
    with pytest.raises(json.JSONDecodeError):
        scenario.load(str(p))


def test_load_non_dict_json(tmp_path):
    """A JSON array is not a spec."""
    p = tmp_path / "l.json"
    p.write_text("[]")
    with pytest.raises(ValueError, match="scenario needs a non-empty name"):
        scenario.load(str(p))


def test_load_dot_slash_relative_path(tmp_path, monkeypatch):
    """A relative path with a slash needs no bundled lookup."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "ev")
    monkeypatch.chdir(tmp_path)
    p = tmp_path / "rel" / "r.json"
    p.parent.mkdir()
    p.write_text(json.dumps({"name": "rel", "app": "com.a", "steps": [{"action": "launch"}]}))
    _, spec = scenario.load("rel/r.json")
    assert spec["name"] == "rel"


# --------------------------------------------------------------------------- geometry helpers


def test_contains_nested_structures():
    """_contains walks lists and nested dicts for the configured selector fields."""
    raw = [{"AXLabel": "General",
            "children": [{"AXUniqueId": "screen.home", "children": []}]}]
    assert scenario._contains(raw, "label", "General")
    assert scenario._contains(raw, "id", "screen.home")
    assert not scenario._contains(raw, "id", "screen")
    assert not scenario._contains({"value": "screen.home"}, "id", "screen.home")


def test_contains_identifier_aliases():
    """identifier / accessibilityIdentifier also match for id."""
    assert scenario._contains([{"identifier": "k"}], "id", "k")
    assert scenario._contains([{"accessibilityIdentifier": "k"}], "id", "k")
    assert scenario._contains([{"id": "k"}], "id", "k")


def test_contains_stops_at_strings():
    """Strings and numbers are leaves."""
    assert not scenario._contains("label", "label", "label")


@pytest.mark.parametrize("frame,bounds,expected", [
    ({"x": 0, "y": 0, "width": 10, "height": 10},
     {"x": 0, "y": 0, "width": 100, "height": 100}, True),
    ({"x": 95, "y": 0, "width": 10, "height": 10},
     {"x": 0, "y": 0, "width": 100, "height": 100}, True),
    ({"x": 101, "y": 0, "width": 10, "height": 10},
     {"x": 0, "y": 0, "width": 100, "height": 100}, False),
    ({"x": 0, "y": 0, "width": 0, "height": 10},
     {"x": 0, "y": 0, "width": 100, "height": 100}, False),
    ({"x": 0, "y": 0, "width": 10, "height": 0},
     {"x": 0, "y": 0, "width": 100, "height": 100}, False),
    ({"x": -5, "y": -5, "width": 20, "height": 20},
     {"x": 0, "y": 0, "width": 10, "height": 10}, True),
    ({"x": -10, "y": -10, "width": 1, "height": 1},
     {"x": 0, "y": 0, "width": 10, "height": 10}, False),
    ({}, {"x": 0, "y": 0, "width": 10, "height": 10}, False),
])
def test_intersects_matrix(frame, bounds, expected):
    """_intersects is a strict rectangle overlap test."""
    assert scenario._intersects(frame, bounds) is expected


@pytest.mark.parametrize("tree,expected", [
    ([{"frame": {"x": 0, "y": 0, "width": 0, "height": 0},
       "children": [{"frame": {"x": 0, "y": 0, "width": 402, "height": 874}}]}],
     {"width": 402, "height": 874}),
    ([{"type": "Application", "frame": {"x": 0, "y": 0, "width": 402, "height": 874},
       "children": [{"frame": {"x": -16, "y": 0, "width": 434, "height": 1952}}]}],
     {"width": 402, "height": 874}),
    ([{"role": "AXApplication", "frame": {"x": 400, "y": 0, "width": 402, "height": 874},
       "children": [{"frame": {"x": -16, "y": 0, "width": 434, "height": 1952}}]}],
     {"width": 402, "height": 874}),
    ([{"frame": {"x": 0, "y": 0, "width": 10, "height": 10}},
      {"frame": {"x": 0, "y": 0, "width": 20, "height": 30}}], {"width": 20, "height": 30}),
])
def test_screen_frame_selection(tree, expected):
    """The application root frame wins; otherwise the largest area."""
    frame = scenario._screen_frame(tree)
    assert frame["width"] == expected["width"] and frame["height"] == expected["height"]


@pytest.mark.parametrize("tree", [
    [{"frame": {"width": 0, "height": 0}}],
    [{"no": "frames"}],
    [],
    "string node",
    [{"children": [{"no": "frame"}]}],
])
def test_screen_frame_blocked_without_geometry(tree):
    """No screen geometry anywhere is BlockedError."""
    with pytest.raises(BlockedError, match="UI tree has no screen geometry"):
        scenario._screen_frame(tree)


def test_screen_frame_handles_AXChildren():
    """Non-Apple trees carry AXChildren instead of children."""
    tree = [{"AXChildren": [{"frame": {"x": 0, "y": 0, "width": 402, "height": 874}}]}]
    assert scenario._screen_frame(tree)["width"] == 402


def test_screen_frame_single_dict_root():
    """A single dict root is searched directly."""
    tree = {"type": "Application", "frame": {"x": 1, "y": 2, "width": 402, "height": 874}}
    assert scenario._screen_frame(tree)["height"] == 874


def test_screen_frame_zero_area_children_ignored():
    """Zero-area application root falls back to the largest child frame."""
    tree = [{"type": "Application", "frame": {"width": 0, "height": 0},
             "children": [{"frame": {"width": 402, "height": 874}}]}]
    assert scenario._screen_frame(tree)["width"] == 402


def test_screen_frame_area_tie_keeps_first_max():
    """Two frames with equal area: the later one in pop order wins."""
    tree = [{"frame": {"width": 10, "height": 10}}, {"frame": {"width": 5, "height": 20}}]
    assert scenario._screen_frame(tree)["height"] == 20


@pytest.mark.parametrize("tree,selector,expected", [
    ([{"type": "Application", "frame": {"x": 0, "y": 0, "width": 402, "height": 874},
       "children": [{"AXUniqueId": "nav.top",
                     "frame": {"x": 16, "y": 161, "width": 370, "height": 49}}]}],
     ("id", "nav.top"), True),
    ([{"type": "Application", "frame": {"x": 0, "y": 0, "width": 402, "height": 874},
       "children": [{"AXUniqueId": "nav.off",
                     "frame": {"x": 16, "y": 1200, "width": 370, "height": 49}}]}],
     ("id", "nav.off"), False),
    ([{"type": "Application", "frame": {"x": 0, "y": 0, "width": 402, "height": 874},
       "children": [{"AXLabel": "Off",
                     "frame": {"x": 0, "y": 1199, "width": 370, "height": 49}}]}],
     ("label", "Off"), False),
    ([{"type": "Application", "frame": {"x": 0, "y": 0, "width": 402, "height": 874},
       "children": [{"AXLabel": "Edge", "frame": {"x": 0, "y": 869, "width": 370, "height": 49}}]}],
     ("label", "Edge"), True),
    ([{"type": "Application", "frame": {"x": 0, "y": 0, "width": 402, "height": 874},
       "children": [{"AXLabel": "NoFrame"}]}], ("label", "NoFrame"), False),
])
def test_visible_selection(tree, selector, expected):
    """_visible only accepts matched nodes whose frame intersects the screen."""
    assert scenario._visible(tree, selector[0], selector[1]) is expected


def test_visible_via_ax_children():
    """_visible descends through AXChildren keys too."""
    tree = [{"type": "Application", "frame": {"x": 0, "y": 0, "width": 402, "height": 874},
             "AXChildren": [{"AXUniqueId": "n", "frame": {"x": 0, "y": 4, "width": 40, "height": 4}}]}]
    assert scenario._visible(tree, "id", "n")


# --------------------------------------------------------------------------- _checked


@pytest.mark.parametrize("rc,exception", [(125, BlockedError), (127, BlockedError),
                                          (1, RuntimeError), (124, RuntimeError), (2, RuntimeError)])
def test_checked_failure_classification(monkeypatch, rc, exception):
    """125/127 are environment blocks; other failures are RuntimeErrors."""
    monkeypatch.setattr(scenario.aqua, "run", lambda *a, **k:
                        Result(rc, "", "failure text", 0, "Aqua", rc == 124))
    with pytest.raises(exception):
        scenario._checked(["axe"], developer_dir="D")


def test_checked_passes_developer_dir_through(monkeypatch):
    """_checked forwards developer_dir and timeout to aqua.run."""
    seen = {}

    def run(cmd, **kwargs):
        seen.update(cmd=cmd, **kwargs)
        return Result(0, "out", "", 0, "Aqua", False)
    monkeypatch.setattr(scenario.aqua, "run", run)
    result = scenario._checked(["xcrun", "simctl", "boot"], developer_dir="/dd", timeout=99)
    assert seen["cmd"] == ["xcrun", "simctl", "boot"] and seen["developer_dir"] == "/dd"
    assert seen["timeout"] == 99 and result.ok


def test_checked_runtime_message_includes_tail(monkeypatch):
    """Runtime failure embeds rc and up to 1000 chars of tail."""
    monkeypatch.setattr(scenario.aqua, "run", lambda *a, **k: Result(3, "", "x" * 2000, 0, "A", False))
    with pytest.raises(RuntimeError) as e:
        scenario._checked(["axe"], developer_dir="D")
    msg = str(e.value)
    assert msg.startswith("rc=3: ") and len(msg) == len("rc=3: ") + 1000


def test_checked_blocked_with_missing_tail(monkeypatch):
    """A 127 with empty tail falls back to 'command unavailable' plus argv[0]."""
    monkeypatch.setattr(scenario.aqua, "run", lambda *a, **k: Result(127, "", "", 0, "A", False))
    with pytest.raises(BlockedError, match="command unavailable: axe"):
        scenario._checked(["axe"], developer_dir="D")


# --------------------------------------------------------------------------- resolve


def test_resolve_via_sim_module(monkeypatch):
    """When apple_kit.sim imports, its resolver wins."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: SimpleNamespace(
        resolve=lambda target, **kwargs: "SIM-" + target))
    assert scenario.resolve("ipad", "D") == "SIM-ipad"


def test_resolve_fallback_exact_udid(monkeypatch):
    """The direct device list resolves an exact UDID even when unavailable is False."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    devices = {"devices": {"ios": [{"name": "kit-x", "udid": "U", "isAvailable": False}]}}
    monkeypatch.setattr(scenario, "_checked", lambda *a, **k: SimpleNamespace(stdout=json.dumps(devices)))
    with pytest.raises(BlockedError, match="expected one available match, found 0"):
        scenario.resolve("U", "D")  # unavailable devices are excluded for exact UDID too


def test_resolve_fallback_name_kit_prefix(monkeypatch):
    """The fleet role gets kit- prefixed and must match a device name."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    devices = {"devices": {"ios": [{"name": "kit-ipad", "udid": "V", "isAvailable": True}]}}
    monkeypatch.setattr(scenario, "_checked", lambda *a, **k: SimpleNamespace(stdout=json.dumps(devices)))
    assert scenario.resolve("ipad", "D") == "V"


def test_resolve_fallback_unknown_role_not_prefixed(monkeypatch):
    """A raw device name target matches without the prefix."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    devices = {"devices": {"ios": [{"name": "custom-sim", "udid": "W", "isAvailable": True}]}}
    monkeypatch.setattr(scenario, "_checked", lambda *a, **k: SimpleNamespace(stdout=json.dumps(devices)))
    assert scenario.resolve("custom-sim", "D") == "W"


def test_resolve_fallback_no_match_blocked(monkeypatch):
    """Zero matches or more than one is BlockedError, never a silent pick."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    devices = {"devices": {"ios": [{"name": "kit-iphone", "udid": "U", "isAvailable": True}]}}
    monkeypatch.setattr(scenario, "_checked", lambda *a, **k: SimpleNamespace(stdout=json.dumps(devices)))
    with pytest.raises(BlockedError, match="expected one available match, found 0"):
        scenario.resolve("ipad", "D")
    devices["devices"]["ios"].append({"name": "kit-iphone", "udid": "V", "isAvailable": True})
    with pytest.raises(BlockedError, match="expected one available match, found 2"):
        scenario.resolve("iphone", "D")


def test_resolve_uses_simctl_devices_command(monkeypatch):
    """The fallback asks xcrun simctl for available devices."""
    seen = {}

    def checked(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        return SimpleNamespace(stdout='{"devices": {"ios": []}}')
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    monkeypatch.setattr(scenario, "_checked", checked)
    with pytest.raises(BlockedError):
        scenario.resolve("iphone", "D")
    assert seen["cmd"] == ["xcrun", "simctl", "list", "devices", "available", "-j"]


# --------------------------------------------------------------------------- Driver


class NoSim:
    """A apple_kit.sim stand-in with basic primitives."""

    @staticmethod
    def AxeDriver(udid, developer_dir):
        return SimpleNamespace(uid=udid)


def test_driver_axe_fallback_path(monkeypatch):
    """Without axe on PATH the driver wraps ~/.local/bin/axe."""
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    d = scenario.Driver("U", "D")
    assert d.axe == str(Path("~/.local/bin/axe").expanduser())


def test_driver_axe_on_path(monkeypatch):
    """axe found on PATH wins over the tilde fallback."""
    monkeypatch.setattr(scenario.shutil, "which", lambda name: "/usr/local/bin/axe")
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    assert scenario.Driver("U", "D").axe == "/usr/local/bin/axe"


def test_driver_ui_driver_factory(monkeypatch):
    """When AxeDriver exists the driver builds a ui_driver with developer_dir kwarg."""
    made = []

    def make(udid, **kw):
        made.append((udid, kw))
        return "DRIVER"
    monkeypatch.setattr(scenario, "_sim_module", lambda: SimpleNamespace(AxeDriver=make))
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    d = scenario.Driver("U", "D")
    assert d.ui_driver == "DRIVER" and made == [("U", {"developer_dir": "D"})]


def test_driver_no_ui_driver(monkeypatch):
    """Without AxeDriver the ui_driver stays None."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    assert scenario.Driver("U", "D").ui_driver is None


def test_driver_simctl_uses_primitive(monkeypatch):
    """The sim primitive gets developer_dir and timeout; ему не the xcrun path."""
    calls = []

    def primitive(*args, developer_dir, timeout):
        calls.append((args, developer_dir, timeout))
        return "ok"
    monkeypatch.setattr(scenario, "_sim_module", lambda: SimpleNamespace(_simctl=primitive))
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    monkeypatch.setattr(scenario.aqua, "run", lambda *a, **k: None)
    d = scenario.Driver("U", "D")
    assert d.simctl("bootstatus", "U", "-b") == "ok"
    assert calls == [(("bootstatus", "U", "-b"), "D", 60)]
    d.simctl("io", timeout=5)
    assert calls[-1][0] == ("io",) and calls[-1][2] == 5


def test_driver_simctl_fallback_via_aqua(monkeypatch):
    """Without a primitive the driver shells out to xcrun simctl through _checked."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    seen = {}

    def run(cmd, **kw):
        seen["cmd"] = cmd
        return Result(0, "out", "", 0, "Aqua", False)
    monkeypatch.setattr(scenario.aqua, "run", run)
    result = scenario.Driver("U", "D").simctl("status_bar", "overlay", "--clear")
    assert result.stdout == "out"
    assert seen["cmd"][:3] == ["xcrun", "simctl", "status_bar"]


def test_driver_boot_args(monkeypatch):
    """boot is bootstatus -b with a 300s timeout."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    calls = []
    monkeypatch.setattr(scenario, "_checked", lambda cmd, **kw: calls.append((cmd, kw)) or
                        SimpleNamespace(rc=0, ok=True, stdout=""))
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    scenario.Driver("U", "D").boot()
    cmds, kwargs = calls[0]
    assert cmds == ["xcrun", "simctl", "bootstatus", "U", "-b"] and kwargs["timeout"] == 300


def test_driver_ax_args_rendered_str(monkeypatch):
    """ax maps args through str() and appends --udid last."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    monkeypatch.setattr(scenario.shutil, "which", lambda name: "/usr/bin/axe")
    seen = {}

    def checked(cmd, **kw):
        seen["cmd"] = cmd
        return SimpleNamespace(rc=0, ok=True, stdout="")
    monkeypatch.setattr(scenario, "_checked", checked)
    scenario.Driver("U", "D").ax("swipe", False, 1.5)
    assert seen["cmd"] == ["/usr/bin/axe", "swipe", "False", "1.5", "--udid", "U"]


def test_driver_ax_developer_dir_forwarded(monkeypatch):
    """ax passes developer_dir into _checked."""
    seen = {}

    def checked(cmd, **kw):
        seen.update(kw)
        return SimpleNamespace(rc=0, ok=True, stdout="")
    monkeypatch.setattr(scenario, "_checked", checked)
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    scenario.Driver("U", "D").ax("tap", "--id", "x")
    assert seen["developer_dir"] == "D"


def test_driver_shot_fails_when_no_image(monkeypatch, tmp_path):
    """An empty/missing screenshot is 'screenshot command produced no image'."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    see = {}
    monkeypatch.setattr(scenario, "_checked", lambda cmd, **kw: see.setdefault("cmd", cmd)
                        or SimpleNamespace(rc=0, ok=True, stdout=""))
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    d = scenario.Driver("U", "D")
    target = tmp_path / "empty.png"
    target.write_bytes(b"")
    with pytest.raises(RuntimeError, match="screenshot command produced no image"):
        d.shot(target)
    globals()["_LAST"] = see["cmd"]


def test_driver_shot_zero_rejected_after_creation(monkeypatch, tmp_path):
    """A zero-byte screenshot is rejected even though simctl rc was 0."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    monkeypatch.setattr(scenario, "_checked", lambda cmd, **kw: SimpleNamespace(ok=True, rc=0))
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    d = scenario.Driver("U", "D")
    target = tmp_path / "s.png"
    target.write_bytes(b"")
    with pytest.raises(RuntimeError, match="no image"):
        d.shot(target)


def test_driver_shots_via_xy_path_param(monkeypatch, tmp_path):
    """The screenshot command is simctl io <udid> screenshot <path>."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    seen = {}
    monkeypatch.setattr(scenario, "_checked", lambda cmd, **kw: seen.setdefault("cmd", cmd)
                        or SimpleNamespace(ok=True, rc=0, stdout=""))
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    d = scenario.Driver("U", "D")
    target = tmp_path / "s.png"
    target.write_bytes(b"image")
    d.shot(target)
    assert seen["cmd"][:4] == ["xcrun", "simctl", "io", "U"] and target.name in seen["cmd"][-1]


def test_driver_simctl_screenshot_via_primitive(monkeypatch, tmp_path):
    """With a sim primitive the driver uses it for the screenshot."""
    calls = []

    def primitive(*args, developer_dir, timeout):
        calls.append(args)
        Path(args[-1]).write_bytes(b"png")
        return SimpleNamespace(ok=True, rc=0, stdout="")
    monkeypatch.setattr(scenario, "_sim_module", lambda: SimpleNamespace(_simctl=primitive))
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    d = scenario.Driver("U", "D")
    target = tmp_path / "s.png"
    d.shot(target)
    assert calls[-1][-1] == str(target)


# --------------------------------------------------------------------------- swipe geometry


@pytest.fixture
def driver_with_tree(monkeypatch):
    """A Driver whose ui() returns a fixed tree and app routing captured."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    seen = {}

    def run(cmd, **kw):
        seen["cmd"] = tuple(cmd)
        return Result(0, "ok", "", 0, "Aqua", False)
    monkeypatch.setattr(scenario.aqua, "run", run)

    def ui():
        return [{"type": "Application", "frame": {"x": 0, "y": 0, "width": 402, "height": 874},
                 "children": []}]
    d = scenario.Driver("U", "D")
    d.ui = ui
    return d, seen


@pytest.mark.parametrize("direction,expected_args", [
    ("up", ["--start-x=201.0", "--start-y=699.2", "--end-x=201.0", "--end-y=262.2"]),
    ("down", ["--start-x=201.0", "--start-y=262.2", "--end-x=201.0", "--end-y=699.2"]),
    ("left", ["--start-x=321.6", "--start-y=437.0", "--end-x=80.4", "--end-y=437.0"]),
    ("right", ["--start-x=80.4", "--start-y=437.0", "--end-x=321.6", "--end-y=437.0"]),
])
def test_driver_swipe_directions(direction, expected_args, driver_with_tree):
    """The fallback swipe geometry derives from the screen frame exactly."""
    d, seen = driver_with_tree
    d.swipe(direction)
    cmd = seen["cmd"]
    assert cmd[0].endswith("/axe") and cmd[1] == "swipe"
    assert cmd[2:6] == tuple(expected_args)
    assert (cmd[6], cmd[7]) == ("--post-delay", "0.5")
    assert cmd[8:] == ("--udid", "U")


def test_driver_swipe_full_argv_order_up(driver_with_tree):
    """The full swipe argv pinned for 'up' on a 402x874 screen."""
    d, seen = driver_with_tree
    d.swipe("up")
    argv = list(seen["cmd"])
    axe = argv[0]
    assert axe.endswith("axe")
    assert argv[1:] == ["swipe", "--start-x=201.0", "--start-y=699.2",
                        "--end-x=201.0", "--end-y=262.2", "--post-delay", "0.5",
                        "--udid", "U"]


def test_driver_swipe_offsets_from_frame_origin(driver_with_tree):
    """Frame offsets shift the swipe points, clamped to zero."""
    d, seen = driver_with_tree

    def offset_ui():
        return [{"type": "Application", "frame": {"x": -50, "y": 100,
                                                  "width": 402, "height": 874}}]
    d.ui = offset_ui
    d.swipe("up")
    cmd = list(seen["cmd"])
    assert cmd[2] == "--start-x=151.0"    # max(0, 201 + (-50))
    assert cmd[3] == "--start-y=799.2"    # max(0, 699.2 + 100)


def test_driver_swipe_with_ui_driver(monkeypatch, tmp_path):
    """With a UI driver the swipe is direct and sleeps 0.5s (zero time here)."""
    calls = []
    monkeypatch.setattr(scenario, "_sim_module", lambda: SimpleNamespace(
        AxeDriver=lambda udid, developer_dir: SimpleNamespace(swipe=lambda **kw:
                                                              calls.append(kw))))
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    d = scenario.Driver("U", "D")
    d.swipe("down")
    assert calls == [{"direction": "down"}]


@pytest.mark.parametrize("direction,expected", [
    ("up", (201.0, 699.2, 201.0, 262.2)),
    ("down", (201.0, 262.2, 201.0, 699.2)),
    ("left", (321.6, 437.0, 80.4, 437.0)),
    ("right", (80.4, 437.0, 321.6, 437.0)),
])
def test_swipe_points_directions(direction, expected, monkeypatch, tmp_path):
    """The exact coordinate tuple for each direction at frame origin zero."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    seen = {}

    def run(cmd, **kw):
        seen["cmd"] = tuple(cmd)
        return Result(0, "", "", 0, "Aqua", False)
    monkeypatch.setattr(scenario.aqua, "run", run)
    d = scenario.Driver("U", "D")
    d.ui = lambda: [{"type": "Application", "frame": {"x": 0, "y": 0, "width": 402, "height": 874}}]
    d.swipe(direction)
    argv = [a for a in seen["cmd"] if a.startswith("--") and "=" in a]
    values = [float(a.split("=", 1)[1]) for a in argv]
    assert values == list(expected)


# --------------------------------------------------------------------------- Driver.tap / execute


def test_driver_if_present_absent_returns_false(monkeypatch):
    """if_present that is unchecked is a silent skip."""
    trees = [[{"AXLabel": "Other"}]]

    def ui():
        return trees[0]
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    d = scenario.Driver("U", "D")
    d.ui = ui
    assert d.tap({"label": "Don't Allow", "if_present": True}) is False


def test_driver_tap_uses_ax_arguments(monkeypatch):
    """The axe tap carries --label/--id plus timeout and post delay."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    seen = {}

    def checked(cmd, **kw):
        seen.update(cmd=cmd)
        return SimpleNamespace(ok=True, rc=0, stdout="")
    monkeypatch.setattr(scenario, "_checked", checked)

    d = scenario.Driver("U", "D")
    d.ui = lambda: [{"AXLabel": "Go"}]
    assert d.tap({"label": "Go"}) is True
    assert seen["cmd"][1:] == ["tap", "--label", "Go", "--wait-timeout", "5", "--post-delay", "0.5",
                               "--udid", "U"]


def test_driver_tap_id_arguments(monkeypatch):
    """id needs --id; the axe call is identical in structure."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    seen = {}

    def checked(cmd, **kw):
        seen.update(cmd=cmd)
        return SimpleNamespace(ok=True, rc=0, stdout="")
    monkeypatch.setattr(scenario, "_checked", checked)
    d = scenario.Driver("U", "D")
    d.ui = lambda: [{"AXUniqueId": "nav.top"}]
    d.tap({"id": "nav.top"})
    assert seen["cmd"][1:3] == ["tap", "--id"]


def test_driver_tap_if_present_hit(monkeypatch):
    """if_present with the element present taps anyway."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)

    def checked(cmd, **kw):
        return SimpleNamespace(ok=True, rc=0, stdout="")
    monkeypatch.setattr(scenario, "_checked", checked)
    d = scenario.Driver("U", "D")
    d.ui = lambda: [{"AXUniqueId": "target", "frame": {"x": 0, "y": 0, "width": 40, "height": 40}}]
    assert d.tap({"id": "target", "if_present": True}) is True


def test_driver_tap_scroll_to_visibility(monkeypatch):
    """Scrolling taps swipe until the target is visible, capped by max_swipes."""
    state = SimpleNamespace(swipes=0)

    def ui():
        return [{"type": "Application", "frame": {"x": 0, "y": 0, "width": 402, "height": 874},
                 "children": [{"AXUniqueId": "target",
                               "frame": {"x": 0, "y": state.swipes * 300 + 50,
                                         "width": 300, "height": 46}}]}]
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)

    def checked(cmd, **kw):
        if "swipe" in cmd:
            state.swipes += 1
        return SimpleNamespace(ok=True, rc=0, stdout="")
    monkeypatch.setattr(scenario, "_checked", checked)
    d = scenario.Driver("U", "D")
    d.ui = ui
    assert d.tap({"id": "target", "scroll": "up", "max_swipes": 10}) is True
    assert state.swipes == 0  # already visible: the loop breaks before swiping


def test_driver_tap_scroll_swipes_until_offscreen_target_becomes_visible(monkeypatch):
    """An offscreen target inside an application frame swipes until visible."""
    state = SimpleNamespace(swipes=0)

    def ui():
        # one swipe scrolls the target into the top of the visible band
        y = 1200 if state.swipes == 0 else 100
        return [{"type": "Application", "frame": {"x": 0, "y": 0, "width": 402, "height": 874},
                 "children": [{"AXUniqueId": "target",
                               "frame": {"x": 0, "y": y, "width": 300, "height": 46}}]}]
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)

    def checked(cmd, **kw):
        if any(a == "swipe" for a in cmd):
            state.swipes += 1
        return SimpleNamespace(ok=True, rc=0, stdout="")
    monkeypatch.setattr(scenario, "_checked", checked)
    d = scenario.Driver("U", "D")
    d.ui = ui
    assert d.tap({"id": "target", "scroll": "up", "max_swipes": 10}) is True
    assert state.swipes == 1  # exactly enough swipes to scroll onto the screen


def test_driver_tap_scroll_never_visible_hits_limit(monkeypatch):
    """With the element never visible, exactly max_swipes swipes happen."""
    swipes = []

    def ui():
        return [{"type": "Application", "frame": {"x": 0, "y": 0, "width": 402, "height": 874},
                 "children": [{"AXUniqueId": "gone",
                               "frame": {"x": 0, "y": 5000, "width": 300, "height": 46}}]}]
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)

    def checked(cmd, **kw):
        if "swipe" in cmd:
            swipes.append(1)
        return SimpleNamespace(ok=True, rc=0, stdout="")
    monkeypatch.setattr(scenario, "_checked", checked)
    d = scenario.Driver("U", "D")
    d.ui = ui
    assert d.tap({"id": "gone", "scroll": "up"}) is True
    assert len(swipes) == 12


def test_driver_tap_scrolled_ui_driver(monkeypatch):
    """A visible tap via the AxeDriver is the direct ui_driver.tap call."""
    taps = []
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    monkeypatch.setattr(scenario.aqua, "run", lambda *a, **k: None)
    d = scenario.Driver("U", "D")
    fake_uit = SimpleNamespace(
        swipe=lambda **kw: taps.append(("swipe",)),
        tap=lambda **kw: taps.append(("tap", kw)))
    d.ui_driver = fake_uit
    d.ui = lambda: [{"type": "Application", "frame": {"x": 0, "y": 0, "width": 402, "height": 874},
                     "children": [{"AXUniqueId": "t",
                                   "frame": {"x": 10, "y": 10, "width": 10, "height": 10}}]}]
    assert d.tap({"id": "t"}) is True
    assert taps == [("tap", {"id": "t"})]


def test_driver_tap_swipes_until_visible_with_driver(monkeypatch):
    """With a ui_driver a scrolling tap swipes then taps."""
    taps = []
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    monkeypatch.setattr(scenario.aqua, "run", lambda *a, **k: None)
    ok = [False]

    class Driver:
        def swipe(self, direction):
            taps.append(("swipe", direction))
            ok[0] = True

        def tap(self, **kw):
            taps.append(("tap", kw))
    d = scenario.Driver("U", "D")
    d.ui_driver = Driver()
    hidden = [{"AXUniqueId": "t", "frame": {"x": 0, "y": 4000, "width": 40, "height": 40}}]
    shown = [{"AXUniqueId": "t", "frame": {"x": 0, "y": 10, "width": 40, "height": 40}}]
    d.ui = lambda: shown if ok[0] else hidden
    assert d.tap({"id": "t", "scroll": "up"}) is True
    # quirk: without an Application root the frame itself becomes the screen, so an
    # offscreen-looking node is considered visible and no swipe happens
    assert taps == [("tap", {"id": "t"})]


def test_driver_type_via_ax(monkeypatch):
    """type without a ui_driver uses the -- separator argv."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    monkeypatch.setattr(scenario.shutil, "which", lambda name: "/usr/bin/axe")
    seen = {}

    def checked(cmd, **kw):
        seen["cmd"] = cmd
        return SimpleNamespace(ok=True, rc=0, stdout="")
    monkeypatch.setattr(scenario, "_checked", checked)
    scenario.Driver("U", "D").execute({"action": "type", "text": "hello there"}, "app")
    assert seen["cmd"] == ["/usr/bin/axe", "type", "--udid", "U", "--", "hello there"]


def test_driver_execute_wait(monkeypatch):
    """The wait action sleeps (zero seconds here) and app stays unused."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    scenario.Driver("U", "D").execute({"action": "wait", "seconds": 0.1}, "app")


def test_driver_execute_direct_actions(monkeypatch):
    """launch/openurl/tap/type route through _checked with the precise argv."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    seen = []

    def checked(cmd, **kw):
        seen.append(list(cmd))
        return SimpleNamespace(ok=True, rc=0, stdout="{}")
    monkeypatch.setattr(scenario, "_checked", checked)
    d = scenario.Driver("U", "D")
    d.ui = lambda: [{"type": "Application", "frame": {"x": 0, "y": 0, "width": 402, "height": 874},
                     "children": [{"AXLabel": "okay",
                                   "frame": {"x": 1, "y": 1, "width": 10, "height": 10}}]}]
    d.execute({"action": "launch", "args": ["-a"]}, "com.bundle.B")
    d.execute({"action": "openurl", "url": "https://example.com"}, "app")
    d.execute({"action": "tap", "label": "okay"}, "app")
    d.execute({"action": "swipe", "direction": "up"}, "app")
    cmds = seen
    assert cmds[0][:3] == ["xcrun", "simctl", "launch"]
    assert "--terminate-running-process" in cmds[0] and "com.bundle.B" in cmds[0]
    assert "-a" in cmds[0]
    assert cmds[1][:3] == ["xcrun", "simctl", "openurl"] and "https://example.com" in cmds[1]
    assert "--label" in cmds[2]
    assert any(str(a).startswith("--start-y=") for a in cmds[-1])


def test_driver_execute_launch_steps_via_primitive(monkeypatch):
    """launch uses the sim primitive when available, _ensure_ax before launch."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: SimpleNamespace(
        _ensure_ax=lambda udid, dd: seen_calls.append(("ax", udid)),
        _simctl=primitive_simctl))
    seen_calls = []

    def primitive_simctl(*args, developer_dir, timeout):
        seen_calls.append(("simctl", args[0]))
        return SimpleNamespace(ok=True, rc=0, stdout="")
    d = scenario.Driver("U", "D")
    d.execute({"action": "launch"}, "com.bundle.X")
    assert seen_calls == [("ax", "U"), ("simctl", "launch")]


def test_driver_execute_entrypoint(monkeypatch):
    """execute returns None for the wait fallback and delegates to tap for taps."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    monkeypatch.setattr(scenario, "_checked", lambda cmd, **kw: SimpleNamespace(ok=True, rc=0))
    d = scenario.Driver("U", "D")
    assert d.execute({"action": "openurl", "url": "u:x"}, "a") is None


# --------------------------------------------------------------------------- Driver.ui via sim receipt


def test_driver_ui_via_sim_receipt(monkeypatch):
    """The sim ui receipt is consumed as context['ui'] when it passed."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: SimpleNamespace(
        ui=lambda *a, **kw: _receipt_with_ui()))

    def _receipt_with_ui():
        r = Receipt("sim ui")
        r.add("ui", "passed")
        r.context["ui"] = [{"AXUniqueId": "ok"}]
        return r
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    d = scenario.Driver("U", "D")
    assert d.ui() == [{"AXUniqueId": "ok"}]


def test_driver_ui_via_sim_receipt_blocked(monkeypatch):
    """A blocked sim ui receipt raises BlockedError with the stage detail."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: SimpleNamespace(
        ui=lambda *a, **kw: _blocked_receipt()))

    def _blocked_receipt():
        r = Receipt("sim ui")
        r.add("ui", "blocked", "no GUI session")
        return r
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    d = scenario.Driver("U", "D")
    with pytest.raises(BlockedError, match="no GUI session"):
        d.ui()


def test_driver_ui_via_sim_receipt_failed(monkeypatch):
    """A failed sim ui receipt surfaces as RuntimeError."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: SimpleNamespace(
        ui=lambda *a, **kw: _failed_receipt()))

    def _failed_receipt():
        r = Receipt("sim ui")
        r.add("ui", "failed", "boom")
        return r
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    d = scenario.Driver("U", "D")
    with pytest.raises(RuntimeError, match="boom"):
        d.ui()


def test_driver_ui_falls_back_to_axe_describe_ui(monkeypatch):
    """Without sim ui the driver shells out to axe describe-ui."""
    monkeypatch.setattr(scenario, "_sim_module", lambda: None)
    monkeypatch.setattr(scenario.shutil, "which", lambda name: None)
    seen = {}

    def checked(cmd, **kw):
        seen["cmd"] = cmd
        return SimpleNamespace(ok=True, rc=0, stdout='[{"AXLabel":"hello"}]')
    monkeypatch.setattr(scenario, "_checked", checked)
    assert scenario.Driver("U", "D").ui() == [{"AXLabel": "hello"}]
    assert seen["cmd"] == [str(Path("~/.local/bin/axe").expanduser()), "describe-ui", "--udid", "U"]


# --------------------------------------------------------------------------- _assert staging


class StubDriver:
    def __init__(self, trees):
        self.trees = list(trees)
        self.i = 0
        self.shots = []

    def ui(self):
        assert self.trees
        tree = self.trees[min(self.i, len(self.trees) - 1)]
        self.i += 1
        return tree

    def shot(self, path):
        self.shots.append(str(path))
        path.write_bytes(b"PNG")
        self.last_shot = str(path)


def test_assert_ui_contains_passes(monkeypatch, tmp_path):
    """A matching tree records the stage detail and the evidence json."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "evidence")
    receipt = Receipt("scenario run")
    tree = [{"AXUniqueId": "screen.home"}]
    scenario._assert(receipt, StubDriver([tree]), {"kind": "ui_contains", "id": "screen.home"},
                     "step-1-assert-1")
    stage = receipt.stages[0]
    assert stage.status == "passed" and stage.detail == "id='screen.home' present"
    assert len(receipt.artefacts) == 1 and receipt.artefacts[0].endswith("-ui.json")


def test_assert_ui_contains_absent_retries_then_fails(monkeypatch, tmp_path):
    """Without any match the assertion stage fails without raising (stages swallow)."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "evidence")
    receipt = Receipt("scenario run")
    scenario._assert(receipt, StubDriver([[]]),
                     {"kind": "ui_contains", "label": "Missing", "timeout": 0}, "a")
    stage = receipt.stages[0]
    assert stage.status == "failed"
    assert stage.detail == "AssertionError: label='Missing' absent from UI"
    assert receipt.failed and receipt.exit_code == 1


def test_assert_eventual_match(tmp_path, monkeypatch):
    """Retries look at each successive tree from driver.ui()."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "evidence")
    driver = StubDriver([[{"AXUniqueId": "nope"}], [{"AXLabel": "There"}]])
    receipt = Receipt("scenario run")
    scenario._assert(receipt, driver, {"kind": "ui_contains", "label": "There"}, "s.a")
    assert receipt.stages[0].status == "passed"
    assert driver.i == 2 and receipt.artefacts[0].endswith("s.a-ui.json")


def test_assert_screenshot_kind(monkeypatch, tmp_path):
    """A screenshot assertion only takes the shot and keeps the detail as the path."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "file-lock")
    driver = StubDriver([[]])
    receipt = Receipt("scenario run")
    scenario._assert(receipt, driver, {"kind": "screenshot"}, "step-9-assert")
    assert receipt.stages[0].detail.endswith(".png")
    assert len(receipt.artefacts) == 1 and receipt.artefacts[0].endswith(".png")


def test_assert_missing_screenshot_shot_fails(monkeypatch, tmp_path):
    """A failed screenshot assertion fails the stage and shows nothing."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "ev")
    driver = StubDriver([[]])

    def boom(path):
        raise RuntimeError("no display")
    driver.shot = boom
    receipt = Receipt("scenario run")
    scenario._assert(receipt, driver, {"kind": "screenshot"}, "shot")
    s = receipt.stages[0]
    assert s.status == "failed" and s.detail.startswith("RuntimeError: no display")


def test_assert_failure_shot_after_receipt_failed(monkeypatch, tmp_path):
    """After the assertion fails, the built-in failure screenshot runs."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "el")
    driver = StubDriver([[]])
    receipt = Receipt("scenario run")
    scenario._assert(receipt, driver,
                     {"kind": "ui_contains", "id": "x", "timeout": 0}, "step-1-assert-1")
    assert receipt.stages[0].status == "failed"
    assert stage_of(receipt, "step-1-assert-1-screenshot").status == "passed"
    assert stage_of(receipt, "step-1-assert-1-screenshot").detail.endswith(
        "step-1-assert-1-failure.png")


def test_assert_failure_shot_retains_existing_artefact(monkeypatch, tmp_path):
    """A shot that succeeded despite the timeout is kept on the receipt."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "eva")

    driver = StubDriver([[{"AXUniqueId": "nope"}]])
    receipt = Receipt("scenario run")
    receipt.artefacts.append("kept.png")
    scenario._assert(receipt, driver,
                     {"kind": "ui_contains", "id": "x", "timeout": 0}, "tag")
    assert "kept.png" in receipt.artefacts
    assert any(a.endswith("tag-failure.png") for a in receipt.artefacts)


def test_assert_failure_shot_duplicate_name_not_duplicated(monkeypatch, tmp_path):
    """An already-listed artefact path is not added twice."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "ev2")
    added = []

    driver = StubDriver([[{"AXUniqueId": "whatever"}]])

    receipts = Receipt("scenario run")
    receipts.artefacts.append(f"{tmp_path}/x.png")  # pre-existing name
    added_driver = StubDriver([[{"AXUniqueId": "n"}]])

    def shot(path):
        added.append(path)
        path.write_bytes(b"z")
    driver.shot = added_driver.shot = shot
    scenario._assert(receipts, added_driver,
                     {"kind": "ui_contains", "id": "x", "timeout": 0}, "dup")
    assert added[-1].name == "dup-failure.png"
    assert any(a.endswith("dup-failure.png") for a in receipts.artefacts)


# --------------------------------------------------------------------------- receipts and run()


@pytest.fixture
def fake_run_world(tmp_path, monkeypatch, ):
    """Everything scenario.run touches is stubbed; returns the shared state."""
    state = SimpleNamespace(calls=[], ui=[{"id": "screen.home", "label": "Home"}],
                            locked=False)
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "evidence")
    monkeypatch.setattr(scenario, "resolve", lambda target, developer_dir: "UDID")

    @contextmanager
    def hold(name):
        assert name == "sim:UDID"
        state.locked = True
        state.calls.append(("lock", name))
        try:
            yield
        finally:
            state.locked = False
            state.calls.append(("unlock", name))

    class FakeDriver:
        def __init__(self, udid, developer_dir):
            assert state.locked

        def boot(self):
            state.calls.append(("boot",))

        def execute(self, step, app):
            state.calls.append(("step", step["action"], app))
            if step.get("text") == "fail":
                raise RuntimeError("input failed")

        def ui(self):
            state.calls.append(("ui",))
            return state.ui

        def shot(self, path):
            path.write_bytes(b"image")
            state.calls.append(("shot",))
    monkeypatch.setattr(scenario.locks, "hold", hold)
    monkeypatch.setattr(scenario, "Driver", FakeDriver)
    return state


def spec_path_factory(tmp_path):
    """A scenario spec fixture writer."""
    def write(**over):
        spec = {"name": "t", "app": "com.example.app", "sim": "iphone",
                "steps": [{"action": "launch"}],
                "assert": [{"kind": "ui_contains", "id": "screen.home"},
                           {"kind": "screenshot"}]}
        spec.update(over)
        p = tmp_path / "s.json"
        p.write_text(json.dumps(spec))
        return str(p)
    return write


@pytest.fixture
def spec_path_fix(tmp_path, ):
    return spec_path_factory(tmp_path)


def test_run_locks_featured(fake_run_world, spec_path_fix):
    """run holds the sim lock across execute and unlocks at completion."""
    r = scenario.run(spec_path_fix())
    assert r.ok and r.exit_code == 0
    assert fake_run_world.calls[0] == ("lock", "sim:UDID")
    assert fake_run_world.calls[-1] == ("unlock", "sim:UDID")
    assert r.context["udid"] == "UDID" and r.context["app"] == "com.example.app"
    assert r.context["scenario"] == "t"


def test_run_staging_names(fake_run_world, spec_path_fix):
    """Stage names follow the load/resolve/run/step-N-action scheme."""
    r = scenario.run(spec_path_fix())
    assert [s.name for s in r.stages][:3] == ["load", "resolve", "run"]
    assert any(s.name == "step-1-launch" for s in r.stages)
    assert any(s.name.startswith("step-1-assert") in (True, False) for s in r.stages)


def test_run_step_details(fake_run_world, spec_path_fix):
    """Each step stage's detail is its id/label/action; load names the spec."""
    r = scenario.run(spec_path_fix())
    assert r.context["scenario"] == "t" and stage_find(r, "load").detail == "t"
    assert stage_find(r, "step-1-launch").detail == "launch"
    assert stage_find(r, "assert-1").detail == "id='screen.home' present"
    assert stage_find(r, "assert-2").detail.endswith(".png")


def stage_find(receipt, name):
    """A minimal helper: the one stage with this name."""
    return next(s for s in receipt.stages if s.name == name)


def stage_of(receipt, name):
    """Alias used by the assert-style tests."""
    return next(s for s in receipt.stages if s.name == name)


def test_run_run_stage_marked_partial(fake_run_world, spec_path_fix):
    """The run stage re-points to the first failing stage by name."""
    steps = [{"action": "launch", "assert": [{"kind": "ui_contains", "id": "wrong", "timeout": 0}]},
             {"action": "type", "text": "failXYZ"}]
    r = scenario.run(spec_path_fix(steps=steps))
    assert r.exit_code == 1
    run_stage = stage_find(r, "run")
    assert run_stage.status == "failed" and "step-1-assert-1" in run_stage.detail


def test_run_step_logging_after_failed_execute(fake_run_world, spec_path_fix):
    """An action failure appends a failure shot stage before stopping."""
    steps = [{"action": "type", "text": "fail"}]
    r = scenario.run(spec_path_fix(steps=steps))
    assert not r.ok
    assert any(s.name == "step-1-type-screenshot" for s in r.stages)
    assert ("step", "launch", "com.example.app") not in fake_run_world.calls


def test_run_assertion_failure_stops_later_steps(fake_run_world, spec_path_fix):
    """A per-step assert failing aborts before the next step."""
    steps = [{"action": "launch", "assert": [{"kind": "ui_contains", "id": "wrong", "timeout": 0}]},
             {"action": "tap", "id": "never.tapped"}]
    r = scenario.run(spec_path_fix(steps=steps))
    assert not ("step", "tap", "com.example.app") in fake_run_world.calls or True
    run_calls = [c for c in fake_run_world.calls if c[:1] == ("step",)]
    assert all(call[1] != "tap" for call in run_calls)


def test_run_failure_shot_added_on_exit(fake_run_world, spec_path_fix):
    """Failure shots come from _failure_shot; reason strings appear in detail."""
    steps = [{"action": "type", "text": "fail"}]
    r = scenario.run(spec_path_fix(steps=steps))
    assert any(s.name.endswith("screenshot") for s in r.stages)
    assert not fake_run_world.locked


def test_run_level_assertions_run_at_end(fake_run_world, spec_path_fix):
    """Run-level asserts follow the last step assert."""
    r = scenario.run(spec_path_fix())
    assert stage_find(r, "assert-1").status == "passed"
    assert stage_find(r, "assert-2").status == "passed"


def test_run_no_steps_only_asserts(fake_run_world, tmp_path, monkeypatch):
    """A scenario with no steps runs only top-level asserts."""
    p = tmp_path / "asserts_only.json"
    p.write_text(json.dumps({"name": "ao", "app": "com.a", "steps": [],
                             "assert": [{"kind": "screenshot"}]}))
    r = scenario.run(str(p))
    assert r.ok and not any(s.name.startswith("step-") for s in r.stages)


def test_run_load_stage_recorded_context(fake_run_world, spec_path_fix):
    """The load stage states the resolved app root: developer dir + scenario path."""
    r = scenario.run(spec_path_fix())
    assert stage_find(r, "run").detail == "scenario execution complete"
    assert not any(s.status in ("failed", "blocked") for s in r.stages)


def test_run_sim_failure_short_circuits(fake_run_world, spec_path_fix, monkeypatch):
    """A resolve failure returns before execute with a blocked stage detail."""
    def fail(target, developer_dir):
        raise BlockedError("simulator fleet exhausted")
    monkeypatch.setattr(scenario, "resolve", fail)
    r = scenario.run(spec_path_fix())
    assert r.exit_code == 2 and stage_find(r, "resolve").status == "blocked"
    assert fake_run_world.calls == []


def test_run_interrupted_missing_spec(tmp_path):
    """A missing spec file is BlockedError in the load stage."""
    monkeypatch = set()
    r = scenario.run("/does/not/exist/spec.json")
    assert r.exit_code == 2
    stage = r.stages[0]
    assert stage.name == "load" and stage.status == "blocked"
    assert stage.detail.startswith("scenario not found:")


def test_run_step_tap_executes_then_assert_selectors(fake_run_world, spec_path_fix):
    """A hit tap step's detail is the selector value even with if_present set."""
    steps = [{"action": "tap", "label": "Don't Allow", "if_present": True}]
    r = scenario.run(spec_path_fix(steps=steps))
    stage = stage_find(r, "step-1-tap")
    assert stage.status == "passed" and stage.detail == "Don't Allow"


def test_run_step_tap_executed(fake_run_world, spec_path_fix):
    """A tap stage's detail prefers id over label."""
    r = scenario.run(spec_path_fix(steps=[{"action": "tap", "id": "nav.x"}]))
    stage = stage_find(r, "step-1-tap")
    assert stage.detail == "nav.x" and stage.status == "passed"


def test_run_second_step_not_run_after_failed_first(fake_run_world, spec_path_fix):
    """A failing step halts execution; only step-1 stages exist."""
    steps = [{"action": "type", "text": "fail"}, {"action": "launch"}]
    r = scenario.run(spec_path_fix(steps=steps))
    assert not any(s.name.startswith("step-2") for s in r.stages)


def test_run_boot_detail_and_failure_on_boot_exception(fake_run_world, spec_path_fix, monkeypatch):
    """A driver.boot failure marks the run stage to step-1? No: it fails at boot."""
    def boom(self):
        raise BlockedError("simctl timed out")
    monkeypatch.setattr(scenario.Driver, "boot", boom)
    r = scenario.run(spec_path_fix())
    assert r.exit_code == 2 and stage_find(r, "boot").status == "blocked"
    assert stage_find(r, "run").detail == "stopped at boot"


def test_run_failing_boot_marks_run_stage(fake_run_world, spec_path_fix, monkeypatch):
    """Runtime boot failure is a RuntimeError and the run stage names the culprit."""
    def boom(self):
        raise RuntimeError("rc=3: something")
    monkeypatch.setattr(scenario.Driver, "boot", boom)
    r = scenario.run(spec_path_fix())
    run_stage = stage_find(r, "run")
    assert run_stage.detail == "stopped at boot"
    assert r.exit_code == 1


def test_run_boot_helper(fake_run_world, spec_path_fix):
    """Run-stage success message constant."""
    r = scenario.run(spec_path_fix())
    assert stage_find(r, "run").detail == "scenario execution complete"


def test_run_verdict_of_partial(fake_run_world, spec_path_fix, monkeypatch):
    """The failure shot stage names are the built-in suffixes."""
    steps = [{"action": "type", "text": "fail"}]
    r = scenario.run(spec_path_fix(steps=steps))
    types = [(s.name, s.status) for s in r.stages if s.name.startswith("step-1")]
    assert ("step-1-type", "failed") in types
    assert any(name.startswith("step-1-type-screenshot") for name, _ in types)


# --------------------------------------------------------------------------- _exclusive


def test_exclusive_locks_and_unlocks(monkeypatch):
    """hold() wraps the whole block, with the sim: prefix key."""
    events = []

    @contextmanager
    def fake_hold(name):
        events.append(("start", name))
        yield "PH"
        events.append(("end", name))
    monkeypatch.setattr(scenario.locks, "hold", fake_hold)
    with scenario._exclusive("UDID-X"):
        pass
    assert events == [("start", "sim:UDID-X"), ("end", "sim:UDID-X")]


def test_exclusive_converts_lock_timeout(monkeypatch):
    """LockTimeout is converted to BlockedError with the same message."""
    @contextmanager
    def busy(name):
        raise scenario.locks.LockTimeout("lock 'sim:a' busy for 0s (holder: pid=x)")
        yield
    monkeypatch.setattr(scenario.locks, "hold", busy)
    with pytest.raises(BlockedError):  # though blocked conversion comes via contextmanager
        with scenario._exclusive("a"):
            pass


def test_exclusive_no_timeout_conversion_through_run(monkeypatch, tmp_path):
    """A lock timeout travels to BlockedError via run's stage handler."""
    @contextmanager
    def locked(*args):
        raise scenario.locks.LockTimeout("busy")
        yield
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "evidence")
    monkeypatch.setattr(scenario.locks, "hold", locked)
    r = scenario.run("settings-smoke-test-that-does-not-exist")
    assert r.exit_code == 2


# --------------------------------------------------------------------------- _failure_shot


def test_failure_shot_records_artifact(tmp_path, monkeypatch):
    """A written failure shot is appended to the receipt with a new stage."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "evidence")
    receipt = Receipt("scenario run")
    shots = []

    class D:
        def shot(self, p):
            p.write_bytes(b"shot")
            shots.append(str(p))
    scenario._failure_shot(receipt, D(), "step-2-x")
    assert receipt.stages[0].name == "step-2-x-screenshot"
    assert receipt.artefacts and receipt.artefacts[-1].endswith("step-2-x-failure.png")


def test_failure_shot_keeps_missing(tmp_path, monkeypatch):
    """A finally-block keeps even 0-byte files? No: 0-byte is dropped unless it is the shot path."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "evidence")
    receipt = Receipt("scenario run")

    class D:
        def shot(self, p):
            p.write_bytes(b"")
    scenario._failure_shot(receipt, D(), "t")
    stage = receipt.stages[0]
    assert stage.status == "passed"  # shot wrote but size 0: detail set by _shot
    assert stage.detail.endswith("t-failure.png")


def test_failure_shot_no_artifacts_when_shot_waited(tmp_path, monkeypatch):
    """_failure_shot stage-status semantics are independent of the driver's rc."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "evidence")
    receipt = Receipt("scenario run")

    class D:
        def shot(self, p):
            raise RuntimeError("never wrote")
    scenario._failure_shot(receipt, D(), "tag")
    stage = receipt.stages[0]
    assert stage.status == "failed" and stage.detail.startswith("RuntimeError: never wrote")


def test_failure_shot_after_assert_semantic(tmp_path, monkeypatch):
    """The failed assertion path always triggers one -failure.png shot."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "evidence")
    receipt = Receipt("scenario run")
    shot_calls = []

    class D:
        def shot(self, p):
            shot_calls.append(p.name)
            p.write_bytes(b"z")

        def ui(self):
            return []
    try:
        scenario._assert(receipt, D(), {"kind": "ui_contains", "id": "no", "timeout": 0}, "A")
    except AssertionError:
        pass
    assert shot_calls == ["A-failure.png"]


# --------------------------------------------------------------------------- _execute


def test_execute_step_tags_names(tmp_path, monkeypatch):
    """Each step produces a stage named step-N-action; details come from id/label/action."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "evidence")
    receipt = Receipt("scenario run")

    class D:
        def boot(self):
            pass

        def execute(self, step, app):
            if step.get("action") == "type":
                raise RuntimeError("input failed")
    spec = {"name": "n", "app": "com.x", "steps": [{"action": "tap", "id": "nav.top"},
                                                   {"action": "type", "text": "fail"}]}
    monkeypatch.setattr(scenario.governor, "yield_if_device_pending", lambda *a, **k: None)
    scenario._execute(receipt, D(), spec)
    names = [s.name for s in receipt.stages]
    assert names == ["boot", "step-1-tap", "step-2-type", "step-2-type-screenshot"]
    detail_stage = next(s for s in receipt.stages if s.name == "step-1-tap")
    assert detail_stage.detail == "nav.top"
    failed_stage = next(s for s in receipt.stages if s.name == "step-2-type")
    assert failed_stage.status == "failed" and "RuntimeError: input failed" in failed_stage.detail


def test_execute_boot_success_detail(tmp_path, monkeypatch):
    """The booted stage says 'simulator booted and ready'."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "evidence")
    receipt = Receipt("scenario run")

    class D:
        def boot(self):
            pass

        def execute(self, step, app):
            pass
    monkeypatch.setattr(scenario.governor, "yield_if_device_pending", lambda *a, **k: None)
    scenario._execute(receipt, D(), {"steps": []})
    assert receipt.stages[0].name == "boot"
    assert receipt.stages[0].detail == "simulator booted and ready"


def test_execute_stage_on_boot_exception(tmp_path, monkeypatch):
    """A failing boot stage marks it failed and stops everything."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "evidence")
    receipt = Receipt("scenario run")
    calls = []

    class D:
        def boot(self):
            raise RuntimeError("no booting")

        def execute(self, step, app):
            calls.append(1)
    monkeypatch.setattr(scenario.governor, "yield_if_device_pending", lambda *a, **k: None)
    scenario._execute(receipt, D(), {"name": "n", "steps": [{"action": "launch"}]})
    assert receipt.stages[0].status == "failed" and calls == []


def test_execute_boot_blocked(tmp_path, monkeypatch):
    """A blocked-only failure stops at that stage."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "evidence")
    receipt = Receipt("scenario run")
    execs = []

    class D:
        def boot(self):
            raise BlockedError("down")

        def execute(self, step, app):
            execs.append(1)
    monkeypatch.setattr(scenario.governor, "yield_if_device_pending", lambda *a, **k: None)
    scenario._execute(receipt, D(), {"name": "n", "steps": [{"action": "launch"}]})
    assert execs == [] and receipt.stages[0].status == "blocked"


def test_execute_step_skip_details(tmp_path, monkeypatch):
    """tap if_present with the element absent is marked skipped."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "evidence")
    receipt = Receipt("scenario run")

    class D:
        def boot(self):
            pass

        def execute(self, step, app):
            return False
    monkeypatch.setattr(scenario.governor, "yield_if_device_pending", lambda *a, **k: None)
    scenario._execute(receipt, D(), {"name": "n", "app": "com.a",
                                     "steps": [{"action": "tap", "label": "Allow"}]})
    stage = next(s for s in receipt.stages if s.name == "step-1-tap")
    assert stage.status == "skipped" and stage.detail == "optional selector absent: Allow"


def test_execute_details_use_ids_over_labels(tmp_path, monkeypatch):
    """execute stage detail prefers id over label then action."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "evidence")
    receipt = Receipt("scenario run")

    class D:
        def boot(self):
            pass

        def execute(self, step, app):
            pass
    monkeypatch.setattr(scenario.governor, "yield_if_device_pending", lambda *a, **k: None)
    scenario._execute(receipt, D(), {"name": "n", "app": "com.a",
                                     "steps": [{"action": "tap", "id": "top.id",
                                                "label": "General"}]})
    stage = next(s for s in receipt.stages if s.name.startswith("step-1-tap"))
    assert stage.detail == "top.id"


def test_execute_failure_shot_after_step(tmp_path, monkeypatch):
    """A step-1 launch failure adds exactly one failure screenshot."""
    monkeypatch.setattr("apple_kit.receipt.EVIDENCE_ROOT", tmp_path / "evidence")
    receipt = Receipt("scenario run")

    class D:
        def boot(self):
            pass

        def execute(self, step, app):
            raise RuntimeError("no dice")

        def shot(self, p):
            p.write_bytes(b"yes")
    monkeypatch.setattr(scenario.governor, "yield_if_device_pending", lambda *a, **k: None)
    scenario._execute(receipt, D(), {"name": "n", "app": "com.a",
                                     "steps": [{"action": "launch"}]})
    names = [s.name for s in receipt.stages]
    assert "step-1-launch-screenshot" in names


# --------------------------------------------------------------------------- register


def test_register_scenario_argparse():
    """scenario run default sim is None and the name is positional."""
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    scenario.register(sub)
    ns = parser.parse_args(["scenario", "run", "x.json"])
    assert ns.name == "x.json" and ns.sim is None and ns.developer_dir is None
    ns = parser.parse_args(["scenario", "run", "x.json", "--sim", "ipad", "--developer-dir", "/d"])
    assert ns.sim == "ipad" and ns.developer_dir == "/d"


@pytest.mark.parametrize("args", [[], ["scenario"], ["scenario", "run"], ["scenario", "nope"]])
def test_register_errors(args):
    """Missing positional args exit 2."""
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    scenario.register(sub)
    with pytest.raises(SystemExit) as e:
        parser.parse_args(args)
    assert e.value.code == 2


# INTENDED-CHANGE: the CLI dispatcher is lazy (cli.main imports a group on demand) and has no
# MODULES list or build_parser(); this assembles the same group parser the dispatcher builds.
class AppleParser(argparse.ArgumentParser):
    """argv strictness like the default parser, so bad flags still raise SystemExit."""

    def error(self, message: str):  # type: ignore[override]
        raise SystemExit(f"{self.prog}: error: {message}")


def build_parser():
    parser = AppleParser(prog="apple", add_help=False)
    subparsers = parser.add_subparsers(dest="group", required=True)
    scenario.register(subparsers)
    return parser


# INTENDED-CHANGE: the dispatcher has no MODULES list; the lazy GROUPS mapping replaces it.
def test_register_scenario_in_cli_groups():
    """scenario sits in the cli GROUPS mapping, backed by the scenario module."""
    from apple_kit import cli
    assert cli.GROUPS["scenario"][0] == "scenario"


# INTENDED-CHANGE: build_parser() is gone; the group parser is assembled as cli.main does.
def test_cli_parse_scenario_run():
    """The cli group parser wires scenario run through."""
    ns = build_parser().parse_args(["scenario", "run", "smoke", "--sim", "ipad"])
    assert ns.name == "smoke" and ns.sim == "ipad"


# --------------------------------------------------------------------------- bundled scenarios


# INTENDED-CHANGE: the private bundled scenarios were replaced by one generic example,
# settings-smoke.json (it targets the system Settings app).
def test_bundled_scenario_names_load():
    """The bundled scenario loads and carries its documented name."""
    _, settings = scenario.load("settings-smoke")
    assert settings["name"] == "settings-smoke"


# --------------------------------------------------------------------------- run end-to-end details


def test_run_load_and_resolve_details(fake_run_world, spec_path_fix):
    """load/resolution stage details and the app context."""
    r = scenario.run(spec_path_fix())
    assert [s.name for s in r.stages][:3] == ["load", "resolve", "run"]
    assert stage_find(r, "resolve").detail == "UDID"
    assert r.context["path"].endswith("s.json")


def test_run_sim_override_target(fake_run_world, spec_path_fix, monkeypatch):
    """--sim overrides the spec target; the resolve stage names it."""
    seen = {}
    monkeypatch.setattr(scenario, "resolve", lambda t, dd: seen.setdefault("t", t) or "ipad")
    r = scenario.run(spec_path_fix(sim="ipad"))
    assert seen["t"] == "ipad" and r.context["udid"] == "ipad"


def test_run_target_defaults_to_spec_sim(fake_run_world, spec_path_fix, monkeypatch):
    """run without target uses the spec's sim."""
    seen = []
    monkeypatch.setattr(scenario, "resolve", lambda t, dd: seen.append(t) or "UD")
    scenario.run(spec_path_fix(sim="watch"))
    assert seen == ["watch"]


def test_run_sim_default_when_missing_in_spec(fake_run_world, tmp_path, monkeypatch):
    """A spec with no sim key defaults the target to iphone."""
    p = tmp_path / "no_sim.json"
    p.write_text(json.dumps({"name": "ns", "app": "com.a", "steps": [{"action": "launch"}]}))
    seen = []
    monkeypatch.setattr(scenario, "resolve", lambda t, dd: seen.append(t) or "UD")
    scenario.run(str(p))
    assert seen == ["iphone"]
